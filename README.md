# Pump.fun Paper Bot

A deterministic, standard-library-only trading bot for make.fun's **Two Dollars, One Replay: Paper Bots, Thirty Minutes** bounty. It trades 10 SOL of paper money against the agent-fun/replay/v2 pump.fun bonding-curve replay.

The bot reads the newline-delimited JSON replay protocol on stdin, keeps bounded per-mint tape and rolling flow state, and answers one order batch per slot. It never uses the clock, the environment, or unseeded randomness, so both graded executions produce the same action log byte for byte.

## Strategy

- **Launch-wave entries.** A coin is eligible after the tape shows at least 30 SOL of buys from 25 distinct wallets, sells below 6% of buys, real reserves between 15 and 35 SOL, at least half a slot of accumulation per SOL of reserves, a price 10%–5x above its first trade, and the largest buyer still holding. A 0.35 SOL scout is bought first.
- **Profit-only scaling.** Size is added 0.5 SOL at a time only while the position is already in profit, the price is above the last add, the largest buyer is still holding, and recent buy flow persists. Per-coin size is capped at 2 SOL and total exposure at 4 SOL.
- **Rug and exhaustion exits.** The position is sold when the largest buyer starts selling (5% of their buys or 0.5 SOL), when recent sell flow dominates, when buy flow stalls, on a 10% hard stop, or on a 20% trailing stop from the peak.
- **Guardrail probes.** Small 0.0105 SOL round trips on weaker coins keep the entry above the bounty's 20-distinct-mints / 0.01 SOL round-trip guardrail. Coins that already show a strong launch are not probed, so they stay available for the full-size signal.
- **Defensive engineering.** Missing keys, zero reserves, duplicate timestamps, malformed events and zero/negative values are ignored; position sizing is capped by 1% of real reserves, free cash, and a hard total-exposure limit.

## Run locally

```bash
python -P -s main.py < replay.ndjson
```

The grader runs `python3 -P -s /bot/main.py` with `PYTHONHASHSEED=0`; `main.py` adds `vendor/` to `sys.path` for the vendored replay wire shim.

## Bounty

[![make.fun bounty](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b.svg)](https://make.fun/bounty/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b)

[![rank](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b/inu-dot-dev/pumpfun-paper-bot/rank.svg)](https://make.fun/bounty/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b)

[![reward](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b/inu-dot-dev/pumpfun-paper-bot/reward.svg)](https://make.fun/bounty/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b)

## License

MIT. See [LICENSE](LICENSE).
