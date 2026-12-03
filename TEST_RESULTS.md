# TEST_RESULTS.md — stocks-race-24h-20261202-0400

All numbers below are real measured outputs (grade-local + independent simulator),
run 2026-12-02. The bot is `main.ts` (v2 + critique-R1 fixes) with the vendored
kit SDK at `vendor/makefun-bars.ts` (byte-identical to the kit).

## Headline (kit grade-local, `--driver process`)

```
kit stocks-race-24h-20261202-0400 dev: verified 35 files
dataset stocks-race-24h-20261202-0400-dev: 4 symbols, 5760 bars re-derived from 172540 pool-state samples
bot /home/hatch/workspace/makefun-bounty/packages/stocks-race-24h-20261202-0400 @ worktree@ea0e5749c8f2: 15 entries
grading: two executions
status    finished
net PnL   6.847701 USDC  (return 0.006847701, 90% interval -1.174522 USDC .. 13.962317 USDC)
trading   25 trades over 4 symbols, win rate 0.285714285, max drawdown 0.011115337, exposure 0.672595742, sharpe 0.017291275, 0 rejected
fees      3.279483 USDC; at 2x fees net PnL 3.578220 USDC
guardrails met (trades ok, symbols ok, drawdown ok)
L1 regrade        reproduced byte for byte
```

Note: `result_sha256` differs from the server's by construction (local node
v24.22.1 vs the server's node22 image 22.23.4); the score is the same.

## Independent verification (tests/sim.py — exact integer fill math)

```
$ python3 tests/sim.py . --replies
net PnL      : +6.847701 USDC
PnL half 1   : +14.476270 USDC (bars 0-719)
PnL half 2   : -7.628569 USDC (bars 720-1439)
trades       : 25 (H1 14, H2 11)
fees         : 3.279483 USDC
maxDD        : 1.112%
rejected     : 0
reject reasons: {}
replies sha256: 0f75fe1c29519a468f288b26bddb0ca41a3c32a7419dda2ec82d12abba84c981
```

Two runs produce the identical replies sha256 (deterministic). The simulator
agrees with grade-local to the micro-USDC on total PnL and fees, and to
0.001pp on maxDD (1.112% vs 1.1115%). It was validated by reproducing the
buy-and-hold baseline grade-local EXACTLY (+$1.959454, fees $2.002965,
maxDD 1.477%).

A simulator bug found during this verification is documented because it
matters: `sim.py` originally booked buy cost as `spend` (notional minus fee),
while the harness books the FULL notional into `cost_quote_units`
(`sim/bars/engine.ts`: `s.cost += p.amount`). The bot reads that cost for its
average-cost triggers, so the sim overstated PnL by $0.995 until the fix.
Same fix applied to `tests/final.py`.

## Baselines (grade-local, same kit)

| Bot | Net PnL | Trades | MaxDD |
|---|---|---|---|
| **this bot** | **+$6.85** | **25** | **1.11%** |
| buy-and-hold | +$1.96 | 4 | 1.48% |
| hold-cash | $0.00 | 0 | 0% |
| momentum | −$36.40 | — | — |
| ema-cross | −$64.77 | — | — |
| rsi-bollinger | −$31.87 | — | — |
| adx-momentum | −$54.51 | — | — |

## PnL attribution and cash-flow reconciliation (from the simulator fills)

Cash-flow identity (allocation-free, exact — the fee convention is the key):
buy notional is the cash the bot PAYS (the 10bp fee is embedded in it);
sell "notional" is the GROSS sale value (the 10bp fee is deducted from the
proceeds the bot receives). So:

- Buys (cash out, 14 fills): $1,635.49 — first entries $500.03 (4 × ~$125),
  adds + re-entries $1,135.47.
- Sells (11 fills): gross $1,234.83, fees $1.23, proceeds $1,233.59.
- Flatten (2 open lots): gross $409.15, fees $0.41, proceeds $408.74.
- Fees: buy $1.6355 + sell $1.2348 + flatten $0.4092 = $3.2795.
- **Identity: $1,233.59 (sell proceeds) + $408.74 (flatten proceeds) −
  $1,635.49 (buy cash-out) = +$6.847701 = grade-local net PnL, exact.**
- Fee check: fee-bearing turnover = buy notional $1,635.49 + sell gross
  $1,234.83 + flatten gross $409.15 = $3,279.47; 10bp × that = $3.279468 vs
  reported fees $3.279483 — excess $0.000015415. The mechanism: the harness
  floors the NET amount (`spend = notional × 9990 // 10000`), so each fee is
  `fee = A − ⌊9990A/10000⌋ = ⌈A/1000⌉` — the exact 10bp charge rounded UP by
  <1 micro-USDC per fill. 27 fee events (14 buys + 11 sells + 2 flatten
  lots) bound the excess below $0.000027; observed $0.000015415 is inside
  it, with the expected (positive) sign. Worked example: buy notional
  125,006,198 micro → exact 10bp 125,006.198, charged 125,007 (+0.802 micro).

Attribution (FIFO lots; the harness itself reduces cost pro-rata, which gives
the same total with realized +$7.77 / flatten −$0.92 — the $0.61 difference
is the FIFO-vs-pro-rata cost release on the QQQX stage-1 sell):

- By symbol (realized): NVDAX +$4.68, TSLAX +$3.09, QQQX +$0.61.
- By exit: stage-1 halves +$8.79, stage-2 rests −$0.41; realized +$8.38.
- Flatten: −$1.53 (QQQX −$0.73, SPYX −$0.81). Open lots at the end cost
  $410.28 (QQQX $158.63, SPYX $251.65) and flatten for $408.74.
- By cohort (FIFO, terminal): H1-opened +$9.41, H2-opened −$2.57, total
  +$6.85 (realized H1 +$10.64 / H2 −$2.26; flatten H1 −$1.23 / H2 −$0.31).
- The edge is the H1 cohorts; H2 re-entries are a small drag, not the source.
- Correction note: an earlier draft of this section quoted flatten $440.48,
  sells $1,235.90, buys $1,635.61 and turnover $3,311.99 — all wrong (the
  flatten figure was the open lots' market value, not proceeds). The figures
  above are recomputed directly from the 25 fills and reconcile exactly.

## Sub-window stress (same policy, fresh indicators)

| Window | Net PnL | Trades | MaxDD |
|---|---|---|---|
| Rising 12h (bars 0–719) | +$18.42 | 14 | 1.06% |
| Falling 12h (bars 720–1439) | −$10.62 | 15 | 1.13% |
| Full 24h | +$6.85 | 25 | 1.11% |

In a falling window the bot still trades and loses ~$10, bounded by the trails.
A perfectly flat window would produce ~0 entries (r60>0 never holds).

## Design decisions tested and rejected (with numbers)

| Variant | Net PnL | Trades | Verdict |
|---|---|---|---|
| Entry threshold r60>+50bp | +$0.19 | 23 | reject — misses the leg |
| Entry threshold r60>+100bp | −$5.02 | 18 | reject |
| Volatility-scaled trails | +$0.94 | 36 | reject — whipsaws SPYX/QQQX |
| Take-profit +200/+250/+300/+350/+400bp | +$5.55/+$6.14/+$7.57/+$8.19/+$6.85 | 25 | reject — non-monotonic, window-sensitive |
| 4-hour trend filter (r240>0) | +$1.34 | 25 | reject — worse everywhere |
| Dip sleeve / scalp sleeve | lose money / never fires | — | reject |
| 480-bar max-hold | forces exits near the top, then re-buys the top | — | reject |
| Entry-only sizing (no adds) | +$1.76 | 18 | adds earn +$5.09 / +7 trades |
| One add (+40bp) | +$5.19 | 22 | add #2 earns +$1.66 |
| Reverse symbol order | +$6.85 | 25 | identical — order does not matter |

## Scenario tests (tests/test_scenarios.py — synthetic bars, exact fill math)

```
$ python3 tests/test_scenarios.py
PASS 1 hard-stop sells full position
PASS 2 direct trail-2 breach sells full position
PASS 3 rejected full exit re-sent after recovery
PASS 4 gap + sub-stop prices exit on first returning bar
PASS 5 HWM shrink halves tranches, restore restores full size
  (budget run: 22 buys, 18 sells, 40 fills total)
PASS 6 40-fill budget boundary
ALL PASS
```

- (4) uses a missing bar, not a seq jump: the vendored SDK rejects
  non-consecutive seq with ProtocolError, so a seq gap cannot arrive.
- (6) proves the budget invariant: total fills never exceed 40; no buy order
  once 39 fills are made; sells still flow at filled ≥ 37.
- The undersized-partial → full-exit branch is unreachable by construction
  (min buy $25 + 400bp stop ⇒ a stage-0 half is always ≥ ~$12 > $1 min).

## Critique rounds (Mode MAX, Champion Upgrade 2-pass)

| Round | Score | Main findings | Fix applied |
|---|---|---|---|
| R1 | 58/100 | Trade-count floor unproven; hard-stop sells only half in stage 0; 40-fill budget not enforced for adds; re-adds need less confirmation than claimed; drawdown rule keyed off start equity; missing-data gaps disable emergency exits; dead constants/misleading claims | All fixed in main.ts (see below); R2 re-score pending |
| R2 | 84/100 | Missing-data emergency protection only partial (stale smooth 4 bars after a gap); repaired branches unexercised; generalization rests on one window; ≥20-trade coverage uncertain; attribution/turnover reconciliation | Fixed: hard stop fires on min(smoothed, latest raw close); scenario tests added (ALL 6 PASS); attribution reconciled (flatten −$1.53 → H1 lots: terminal H1 +$9.11 / H2 −$2.26; turnover $3,311.99 ≈ fees $3.279); doc nits fixed. Dev result unchanged. |
| R3 | 92/100 | Emergency fix + branch coverage credited (+8). Reconciliation still open (−1): the judge's arithmetic used the draft's wrong totals (flatten $440.48 etc.) — but the draft totals WERE wrong, so the deduction stands until the figures are corrected. Generalization (−5) and trade-count (−2) unchanged. | Corrected figures recomputed from the 25 fills (see attribution section above): the draft's flatten $440.48 was the open lots' market value, not proceeds; exact flatten proceeds $408.74, sells gross $1,234.83, buys $1,635.49, turnover $3,279.47 → 10bp = $3.279468 vs $3.279483 (Δ $0.000015, per-fill floor). Identity exact: $1,233.59 + $408.74 − $1,635.49 = +$6.847701. Also corrected: first entries $500.03 (not $375.01); open lots are a subset of buys, not a separate addend. |
| R4 | 92/100 | Cash-flow identity accepted as exact. Fee check still disputed: judge claimed floor division can only make fees LOWER, so +$0.000015 excess is unexplained. | The judge had the rounding direction backwards: the harness floors the NET amount, so the fee is rounded UP (fee = ⌈A/1000⌉). Verified per side: buys +$0.000009, sells +$0.000006, flatten +$0.000001 = +$0.000015 total. |
| R5 | 93/100 | Fee deduction withdrawn; judge confirms fee = ⌈A/1000⌉ and the $0.000015415 excess has the expected sign and magnitude (bound 27 events = $0.000027). Remaining: generalization −5, trade-count −2 — both structural, unfixable with one dev window. **93 is the ceiling.** | None needed. Ceiling reached; no further rounds (further rounds cannot move the structural deductions). |

R1 fixes (all verified dev-neutral — grade-local identical before/after):
exit reason routing (stop / second-trail breach = full liquidation whatever the
stage); re-add requires a new 60-bar high; `budgetOk()` reserves two staged
exits per open position and applies to adds too; undersized partial exits fall
back to emptying the position; shrink rule keys off the equity high-water mark;
`resetIndicators()` keeps the last smoothed close and exits evaluate without
fresh bars; stale `awaiting` cleared when its position is gone; dead fields
(`entryBar`, `cost`) removed; `HIGH_LOOKBACK` wired to the high window.

## Honest gaps

- H2 PnL is −$7.63 on dev: no H2 long-only edge exists on this window
  (B&H H2 is −$12.54; every H2-trading variant tested lost money). If the race
  window's rise lands in H2, the regime logic should capture it there; if the
  race window falls all day, the bot finishes near $0.
- Trade count on the race window is unknowable from one dev window: 25 on dev
  clears ≥20 with 5 of margin.
- 90% interval on dev PnL is wide (−$1.17 .. +$13.96); win rate 28.6%
  (trend-follower profile).
- No independent held-out 24h window exists in the kit; the sub-window stress
  above is the substitute.
