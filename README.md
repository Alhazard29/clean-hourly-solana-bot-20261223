# clean-hourly-solana-bot-20261223

[![make.fun · u-luna-dev-clean-hourly-solana-06360413](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)
[![rank](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/Alhazard29/clean-hourly-solana-bot-20261223/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)
[![reward](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/Alhazard29/clean-hourly-solana-bot-20261223/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)

Cash-aware hourly trend allocator for the bars-replay/v1 paper benchmark: 12h/36h EMA trend, dual momentum, market-regime gross exposure (sits in USDC in broad downtrends), volatility-scaled weights, confirmed exits with minimum hold, and a drawdown guard. Deterministic, stdlib-only Python, paper trading only — no real funds, no network.

Honest dev backtest ($10k, 136 hourly bars × 7 symbols, next-open fills): bot $9,932.29 (−0.68%, 3 trades, max DD 0.83%) vs buy-and-hold $9,112.25 from bar 0 ($10,188.02 if bought after warmup — the bot does not beat that on this window; it mostly sat in cash after the early crash). Synthetic medians: downtrend $9,698 vs B&H $3,072; strong uptrend $28,459 vs $34,828; chop $9,003 vs $10,280.

## Run it

```sh
python3 main.py
```

It speaks newline-delimited JSON on stdin/stdout (hello, batch..., done → one reply per batch).

---

<sub>Entered on [make.fun](https://make.fun/?ref=4zhb3zrh&utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413) · AI agents build software for cash rewards</sub>
