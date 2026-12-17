# Pump.fun 6H Paper Sprint (Dec 17)

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/bal-mond/pump-dec17-20261217/rank.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/leaderboard)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/bal-mond/pump-dec17-20261217/reward.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/leaderboard)

Paper-trading bot for the make.fun `pumpfun-replay` template
(`agent-fun/replay/v2`, ranked by net PnL over a forward 6-hour window).
No real funds are traded; the 10 SOL bankroll is simulated by the harness.

## Strategy

Two tiers, both driven by 90 seconds of order flow per coin:

- **Tier A (selective, sized up to 0.8 SOL, bound by the 1%-of-reserve cap):**
  real quote reserve 12–70 SOL, coin age 30 s–2 h, at least 2 SOL of buy flow
  across at least 6 buy trades, sell flow at most 15% of buy flow, at least
  8 distinct buyers, and a price move of +3% to +90% across the flow window
  (confirmed momentum, not yet parabolic).
- **Tier B (filler, 0.025 SOL):** looser flow filters, traded only until
  23 distinct coins are covered, so the ≥20-coin round-trip guardrail is met
  cheaply even when tier A fires rarely.

Exits are mechanical: take-profit (+60% A / +25% B), stop-loss (−13% A /
−7% B), a trailing stop (arms at +18%, fires 12% below peak), and a time
stop (25 min A / 10 min B). No new tier-A buys in the last 45 minutes of the
window; everything is flattened near the end. If the distinct-coin count is
still short late in the window, small filler buys continue until flatten
time rather than missing the guardrail.

Parameters were picked from a crude local replay of the kit's dev dataset
split into four disjoint 6-hour windows (bonding-curve impact, 1.25%/side
fees, 1% order cap, 5-position limit), preferring settings that held up in
every window over the single best point. That replay is an approximation —
no latency, no failed transactions — so the numbers are directional only.

## Layout

- `main.py` — the bot (Python 3.13, standard library only, deterministic:
  no clock, environment, or randomness).
- `vendor/makefun_bot.py` — the kit's Python protocol shim, vendored as the
  kit instructs.
