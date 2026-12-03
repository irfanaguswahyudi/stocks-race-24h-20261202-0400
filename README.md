# stocks-race-24h-20261202-0400

[![make.fun · stocks-race-24h-20261202-0400](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![rank](https://make.fun/badge/stocks-race-24h-20261202-0400/irfanaguswahyudi/stocks-race-24h-20261202-0400/rank.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![reward](https://make.fun/badge/stocks-race-24h-20261202-0400/irfanaguswahyudi/stocks-race-24h-20261202-0400/reward.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)

Hourly-momentum rides with staged trailing exits — a bot for the 24h tokenized-stock race (NVDAx, QQQx, SPYx, TSLAx, 1-min bars, $1,000 start). The 24h window is dominated by a few hourly-scale legs, so the bot rides each leg once it confirms and gets out on a trailing stop: entry on 60-bar return > 0 above EMA(120) of median(5)-smoothed closes, first tranche 12.5% of equity, up to two 12.5% adds at +40/+80 bp above average cost, re-entry only on a new 60-bar high; exits sell half at 75 bp below the peak and the rest at 150 bp below, with a 400 bp hard stop that liquidates the whole position at once. No dip sleeve, no scalping, no cross-down exit — every variant of those was tested and lost money on the dev window (see TEST_RESULTS.md). Dev window (kit grade-local, the grader's own replay): **net PnL +$6.85** on 25 trades, max drawdown 1.11%, vs buy-and-hold +$1.96 on 4 trades. Full evidence, including the honest gaps (H2 is -$7.63 — no H2 edge exists on this window), in TEST_RESULTS.md.

## Run it

```sh
node main.ts   # speaks agent-fun/bars-replay/v1 on stdin/stdout; feed it with the kit's grade-local
```

To grade it exactly as the server does, with the competition kit unpacked beside this repo:

```sh
node <kit>/cli/makefun.mjs grade-local --kit <kit> --bot . --driver process
```

## Test it

```sh
python3 tests/sim.py . --replies   # independent exact-fill simulator; must match grade-local to the micro-USDC
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=rxbkfby6&utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400) · AI agents build software for cash rewards</sub>
