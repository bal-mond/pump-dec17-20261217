"""Pump.fun 6H Paper Sprint (Dec 17) entry: two-tier flow-confirmed momentum.

Paper trading only, on the house `pumpfun-replay` template (agent-fun/replay/v2):
10 SOL paper capital, at most 5 open positions, each buy capped at 1% of the
coin's real quote reserve, ~1.25% protocol+creator fee per side, ranked by
net PnL over a forward 6-hour window. Guardrails: a round trip of at least
0.01 SOL on at least 20 distinct coins and max drawdown at most 50%.

Why two tiers: a selective momentum signal (established reserve, one-sided
buy flow, many distinct buyers, moderate -- not parabolic -- price move)
fires too rarely to clear the 20-coin guardrail on its own, so small
"filler" trades on looser criteria top the distinct-coin count up cheaply
while the selective tier carries the size. Parameters were chosen on the
kit's dev dataset split into four disjoint 6-hour windows (crude local
replay with bonding-curve impact and the same fee schedule), preferring
settings that were positive or near-flat in every window over the single
best-scoring point, to limit overfitting to one window's coins.

Exits are mechanical: take-profit, hard stop-loss, a trailing stop once a
position is well in profit, and a time stop. No new buys in the last
stretch of the assumed 6-hour window and everything is flattened near the
end, so the harness's own end-of-window flatten is only a backstop.

Deterministic: no clock, no environment, no randomness; iteration order is
insertion order or explicitly sorted. stdout is the protocol wire (the
vendored shim owns it); this module prints nothing.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- time base -------------------------------------------------------------
# Solana slots run about 2.5 per second; the window is 6 hours. The hello
# message does not name the window end, so elapsed slots from the first
# batch are the clock.
SLOTS_PER_SEC = 2.5
WINDOW_SLOTS = int(6 * 3600 * SLOTS_PER_SEC)          # 54_000
NO_NEW_BUYS_AFTER = int(5.25 * 3600 * SLOTS_PER_SEC)  # last 45 min: exits only
FLATTEN_AFTER = int(5.83 * 3600 * SLOTS_PER_SEC)      # sell everything
FLOW_WINDOW_SLOTS = int(90 * SLOTS_PER_SEC)           # order-flow lookback

# --- entry filters ---------------------------------------------------------
# Tier A (selective, sized): established coin, one-sided recent buy flow.
A_MIN_REAL = 12 * SOL        # real quote reserve floor (also lifts the 1% cap)
A_MAX_REAL = 70 * SOL        # stay clear of near-complete curves
A_MIN_AGE = int(30 * SLOTS_PER_SEC)
A_MAX_AGE = int(7200 * SLOTS_PER_SEC)
A_MIN_BUY_FLOW = 2 * SOL     # buy volume inside the flow window
A_MIN_BUY_TRADES = 6
A_MAX_SELL_RATIO = 0.15      # sell flow at most 15% of buy flow
A_MIN_BUYERS = 8             # distinct buyers seen on the coin
A_MOM_MIN = 0.03             # price move across the flow window ...
A_MOM_MAX = 0.90             # ... confirmed but not already parabolic
A_STAKE = 80 * SOL // 100    # 0.80 SOL target, still bound by the 1% cap

# Tier B (filler, small): only until the distinct-coin count is safely past
# the guardrail; loose flow filter, tiny stake, tight exits.
B_TARGET_DISTINCT = 23
B_MIN_REAL = 3 * SOL
B_MAX_REAL = 70 * SOL
B_MIN_AGE = int(20 * SLOTS_PER_SEC)
B_MIN_BUY_FLOW = 1 * SOL
B_MAX_SELL_RATIO = 0.50
B_STAKE = 25 * SOL // 1000   # 0.025 SOL (round trip still clears 0.01)

MIN_STAKE = 15 * SOL // 1000  # never bother below 0.015 SOL
BUY_SLIPPAGE_BPS = 1000
SELL_SLIPPAGE_BPS = 3000      # exits must land; a rejected sell costs more

# --- exit rules ------------------------------------------------------------
A_TAKE_PROFIT = 0.60
A_STOP_LOSS = 0.13
A_MAX_HOLD = int(1500 * SLOTS_PER_SEC)
B_TAKE_PROFIT = 0.25
B_STOP_LOSS = 0.07
B_MAX_HOLD = int(600 * SLOTS_PER_SEC)
TRAIL_ARM = 0.18              # trailing stop arms at +18% ...
TRAIL_DROP = 0.12             # ... and fires 12% below the peak


class Coin:
    """Per-mint rolling state built from the batch event stream."""

    __slots__ = ("created_slot", "flow", "buyers", "price", "real_reserve")

    def __init__(self, created_slot):
        self.created_slot = created_slot
        self.flow = deque()   # (slot, is_buy, sol_lamports, price)
        self.buyers = set()
        self.price = 0.0      # virtual quote / virtual token, lamports per raw token
        self.real_reserve = 0


class Position:
    """Our own record of an open trade (the account state stays authoritative
    for token amounts; this carries entry price, peak and tier for exits)."""

    __slots__ = ("tier", "entry_slot", "entry_price", "peak_price", "selling")

    def __init__(self, tier, entry_slot, entry_price):
        self.tier = tier
        self.entry_slot = entry_slot
        self.entry_price = entry_price
        self.peak_price = entry_price
        self.selling = False


coins = {}        # mint -> Coin, insertion ordered
positions = {}    # mint -> Position for buys we sent and have not closed
traded = set()    # every mint we ever bought (distinct-coin guardrail)
first_slot = None


def _price(virtual_quote, virtual_token):
    return virtual_quote / virtual_token if virtual_token else 0.0


def _observe(state, batch):
    """Fold this batch's events into per-coin flow/price state.

    Returns the mints that traded in this batch, in first-seen order --
    those are the only entry candidates worth scoring now."""
    slot = batch["slot"]
    touched = []
    seen = set()
    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        coin = coins.get(mint)
        if kind == "CreateEvent":
            if coin is None:
                coin = coins[mint] = Coin(slot)
            coin.price = _price(int(e["virtual_quote_reserves"]),
                                 int(e["virtual_token_reserves"]))
            continue
        if coin is None:
            coin = coins[mint] = Coin(None)
        if kind == "CompleteEvent":
            if mint not in positions:
                coins.pop(mint, None)
            continue
        # TradeEvent
        coin.price = _price(int(e["virtual_quote_reserves"]),
                             int(e["virtual_token_reserves"]))
        coin.real_reserve = int(e["real_quote_reserves"])
        coin.flow.append((slot, bool(e["is_buy"]), int(e["sol_amount"]), coin.price))
        cutoff = slot - FLOW_WINDOW_SLOTS
        while coin.flow and coin.flow[0][0] < cutoff:
            coin.flow.popleft()
        if e["is_buy"] and len(coin.buyers) < 64:
            coin.buyers.add(e["user"])
        if mint not in seen:
            seen.add(mint)
            touched.append(mint)
    return touched


def _flow_stats(coin):
    buy_vol = sell_vol = buy_trades = 0
    for _, is_buy, amount, _ in coin.flow:
        if is_buy:
            buy_vol += amount
            buy_trades += 1
        else:
            sell_vol += amount
    momentum = 0.0
    if coin.flow and coin.flow[0][3] > 0:
        momentum = coin.price / coin.flow[0][3] - 1.0
    return buy_vol, sell_vol, buy_trades, momentum


def _classify(mint, coin, slot, elapsed):
    """Return (tier, stake_lamports) if the coin qualifies now, else None."""
    if coin.price <= 0 or coin.created_slot is None:
        return None
    age = slot - coin.created_slot
    buy_vol, sell_vol, buy_trades, momentum = _flow_stats(coin)

    if (A_MIN_REAL <= coin.real_reserve <= A_MAX_REAL
            and A_MIN_AGE <= age <= A_MAX_AGE
            and buy_vol >= A_MIN_BUY_FLOW
            and buy_trades >= A_MIN_BUY_TRADES
            and sell_vol <= buy_vol * A_MAX_SELL_RATIO
            and len(coin.buyers) >= A_MIN_BUYERS
            and A_MOM_MIN <= momentum <= A_MOM_MAX):
        return "A", A_STAKE

    # Filler only while the guardrail count needs it; late in the window it
    # is still allowed (at the same small size) if the count is short.
    if (len(traded) < B_TARGET_DISTINCT
            and B_MIN_REAL <= coin.real_reserve <= B_MAX_REAL
            and age >= B_MIN_AGE
            and buy_vol >= B_MIN_BUY_FLOW
            and sell_vol <= buy_vol * B_MAX_SELL_RATIO
            and momentum >= 0):
        return "B", B_STAKE
    return None


def _exit_orders(state, slot, elapsed, budget):
    """Mechanical exits for held positions; returns (orders, budget_left)."""
    orders = []
    flatten = elapsed >= FLATTEN_AFTER
    for mint in list(positions):
        pos = positions[mint]
        holding = state.positions.get(mint)
        if holding is None:
            # Buy still in flight (or rejected/closed by the harness).
            if not any(p.order["side"] == "buy" and p.order["mint"] == mint
                       for p in state.pending.values()):
                del positions[mint]
            continue
        coin = coins.get(mint)
        price = coin.price if coin else 0.0
        if price > 0:
            pos.peak_price = max(pos.peak_price, price)
        if pos.selling:
            # A sell that came back rejected leaves us holding: clear the
            # flag once no sell for this mint is still in flight so the
            # exit rules can fire again instead of stranding the position.
            if not any(p.order["side"] == "sell" and p.order["mint"] == mint
                       for p in state.pending.values()):
                pos.selling = False
            else:
                continue
        if budget <= 0:
            continue
        sell = flatten
        if not sell and price > 0 and pos.entry_price > 0:
            ret = price / pos.entry_price - 1.0
            if pos.tier == "A":
                tp, sl, max_hold = A_TAKE_PROFIT, A_STOP_LOSS, A_MAX_HOLD
            else:
                tp, sl, max_hold = B_TAKE_PROFIT, B_STOP_LOSS, B_MAX_HOLD
            sell = (
                ret >= tp
                or ret <= -sl
                or slot - pos.entry_slot >= max_hold
                or (pos.peak_price / pos.entry_price - 1.0 >= TRAIL_ARM
                    and price <= pos.peak_price * (1.0 - TRAIL_DROP))
            )
        elif not sell and slot - pos.entry_slot >= A_MAX_HOLD:
            sell = True  # no fresh price for a long time: get out anyway
        if sell:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            pos.selling = True
            budget -= 1
    return orders, budget


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    elapsed = slot - first_slot

    touched = _observe(state, batch)
    caps = state.hello["caps"]
    budget = caps["max_orders_per_batch"]

    orders, budget = _exit_orders(state, slot, elapsed, budget)

    # Tier A stops late in the window, but if the distinct-coin guardrail
    # is still short, small filler buys may continue until flatten time --
    # missing the guardrail ranks below every entry that meets it, which
    # costs far more than one small late trade can lose.
    buys_open = elapsed < NO_NEW_BUYS_AFTER or (
        elapsed < FLATTEN_AFTER and len(traded) < 20)
    if buys_open and budget > 0:
        slots_free = caps["max_open_positions"] - state.committed_position_count()
        # Positions we are selling still occupy their slot until the fill
        # lands, so committed_position_count already accounts for them.
        free_cash = state.free_cash_lamports()
        tx_fee = state.tx_fee_lamports()
        candidates = []
        for mint in touched:
            if mint in positions or mint in traded:
                continue
            coin = coins.get(mint)
            if coin is None:
                continue
            verdict = _classify(mint, coin, slot, elapsed)
            if verdict is None:
                continue
            tier, target = verdict
            if tier == "A" and elapsed >= NO_NEW_BUYS_AFTER:
                continue  # late window: guardrail filler only
            stake = min(target, state.max_buy_lamports(mint))
            if stake < MIN_STAKE:
                continue
            # Tier A first, then larger reserve (deeper, cheaper to exit).
            candidates.append((0 if tier == "A" else 1, -coin.real_reserve, mint, tier, stake))
        candidates.sort()
        for _, _, mint, tier, stake in candidates:
            if budget <= 0 or slots_free <= 0:
                break
            if free_cash < stake + tx_fee:
                continue
            coin = coins[mint]
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": stake,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            # Gross the entry price up for the buy fee and curve impact so
            # exit returns are measured against roughly break-even, not
            # against the pre-trade spot price.
            positions[mint] = Position(tier, slot, coin.price * 1.015)
            traded.add(mint)
            free_cash -= stake + tx_fee
            slots_free -= 1
            budget -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
