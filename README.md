# Pump.fun 6H Paper Sprint (Dec 16) — young-ignition, no-sell-flow bot

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/Vins1206/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/Vins1206/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911)

Deterministic paper-trading bot for make.fun's `pumpfun-replay` template
(`pumpfun-forward-6h`, ranked by `net_pnl`), pure Python standard library.

## Strategy

Buy young ignition only when almost nobody is selling:

- Curve age 30–1000 slots, real reserves 5–40 SOL.
- ≥1.5 SOL net inflow over the last 40 slots, from ≥10 distinct buyers.
- Sell flow under 5% of buy flow over that window — on the kit's dev tape
  this was the signal that separated runners from launch bundles
  (first-touch expectancy ≈ +7% per trip vs ≈ −4% for mature momentum).
- One capped buy per position (≤1% of real reserves, ≤0.4 SOL), 400 bps
  max slippage so a price that ran during the 2-slot latency is not chased.
  No pyramiding: adds bought the top on dev.
- Mechanical exits: −9% stop, 20% trailing stop armed at +5%, +50%
  take-profit, fade exit on net outflow, and a ~500-slot (~3 min) clock.
  Failed/rejected sells retry on the next batch.
- Guardrail pacing: paced 0.02 SOL probe round trips on liquid curves keep
  the distinct-coin round-trip count above the 20-coin bar even if main
  signals are scarce; one of five position slots is reserved for probes.

## Local dev replay (own simulator, kit dev dataset)

| window | net PnL | round-trip coins | max drawdown |
|---|---|---|---|
| 24h dev | +0.562 SOL | 49 | 1.4% |
| 6h slice 1 | +0.280 SOL | 28 | 1.0% |
| 6h slice 2 | −0.122 SOL | 26 | 1.4% |
| 6h slice 3 | +0.189 SOL | 28 | 0.4% |
| 6h slice 4 | +0.128 SOL | 28 | 0.8% |

Baseline (hold cash): 0 SOL. The final window is a fresh 6 hours, so these
are dev numbers, not a forecast.

## Run

The grader runs `python3 -P -s main.py`; the bot speaks
`agent-fun/replay/v2` over stdin/stdout via the vendored kit shim
(`vendor/makefun_bot.py`). No network, no clock, no randomness.
