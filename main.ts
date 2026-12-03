/**
 * xStocks 24h race bot — hourly-momentum rides with staged trailing exits.
 *
 * Protocol: agent-fun/bars-replay/v1, spoken through the vendored SDK
 * (./vendor/makefun-bars.ts owns NDJSON I/O, reply framing and order checks).
 *
 * One sleeve, one idea: the 24h window is dominated by a few hourly-scale
 * legs (on the dev window: up ~1-3% in the first half, down ~0.3-3% in the
 * second). The bot rides each leg once it confirms, in size, and gets out
 * on a trailing stop — it does not fight the tape. It still pays whipsaw
 * costs when a leg reverses (see the H2 figure below); the trails bound
 * those costs, they do not eliminate them.
 *
 *   ENTRY (per symbol): 60-bar return > 0 AND smoothed close above EMA(120).
 *     First entry any bar the condition holds; a re-entry after an exit needs
 *     a NEW 60-bar high as well (a fresh leg, not a bounce off the old low).
 *   SIZE: first tranche 12.5% of equity; up to TWO adds of 12.5% as the ride
 *     confirms — add #1 at +40 bp above average cost, add #2 at +80 bp
 *     (three 12.5% tranches = 37.5% nominal max weight; the enforced buy cap
 *     is 50% and appreciation can move the weight). A position half-sold at
 *     the first trail may re-add only on a NEW 60-bar high, spending that
 *     exit's proceeds. The adds earn their keep: entry-only sizing scores
 *     +$1.76 / 18 trades on dev vs +$6.85 / 25 with both adds, so the
 *     laddering adds net PnL, not just trade count — but the count is a
 *     real design goal too (the race guardrail needs >=20), and 25 dev
 *     trades is one window's evidence, not a guarantee for race day.
 *   EXIT (staged): sell HALF at 75 bp below the peak smoothed close since
 *     entry; sell the REST at 150 bp below peak. A hard stop 400 bp under
 *     average cost, or a direct breach of the 150 bp line, liquidates the
 *     WHOLE position at once whatever the stage. The hard stop is an emergency
 *     exit: it fires on the lower of the smoothed price and the latest raw
 *     close, so it still triggers during the four bars after a sequence gap
 *     while the median rebuilds (a single 1-min print 400 bp under cost is a
 *     real crash, not noise — the largest 1-min move on dev is 78 bp).
 *     No time exit, no cross-down exit — the trail governs. A rejected
 *     partial exit is retried while the trail still holds; if price recovers
 *     above the trail the partial is abandoned (only full exits keep
 *     persistent intent).
 *   SIGNALS: trailing 5-close median of closes (kills single-bar prints);
 *     EMAs seeded from the mean of their first span. All decisions use only
 *     closes seen so far; no clock, no randomness, no lookahead.
 *   GUARDS: max 4 positions; no new entries in the last 120 bars (the
 *     flatten would eat them); filled-order budget 40 as an ENTRY throttle —
 *     a new buy is admitted only if the fills made, the buys proposed, and
 *     every staged exit still owed (two per open position) fit inside 40;
 *     exits themselves are never throttled. Tranche sizes halve while equity
 *     is under 97% of its high-water mark (restored above 98%); that slows
 *     new buying only — it never cuts existing risk. Every order caps
 *     slippage at 100 bp.
 *
 * Dev-window evidence (kit grade-local + exact-fill simulator, both agree to
 * the micro-USDC — see TEST_RESULTS.md): net PnL +$6.85 on 25 trades,
 * H1 +$14.48 / H2 -$7.63, maxDD 1.11%, fees $3.28, 0 rejected, vs
 * buy-and-hold +$1.96 on 4 trades. The H2 figure is peak giveback on H1
 * rides plus re-entry losses in the falling half — the edge is the H1 legs,
 * ridden on all four symbols, not one trade. 25 trades clears the race
 * guardrail (>=20) on the dev window; sub-window stress (same policy, fresh
 * indicators): rising 12h +$18.42 / 14 trades, falling 12h -$10.62 / 15
 * trades — in a falling window the bot still trades and loses, bounded by
 * the trails (maxDD 1.13% there). Rejected by testing, not adopted: entry
 * threshold r60>+50bp (+$0.19), volatility-scaled trails (+$0.94 / 36 trades),
 * take-profit exits (non-monotonic 250/300/350/400bp: +$6.14/+$7.57/+$8.19/
 * +$6.85), 4-hour trend filter (+$1.34), dip/scalp sleeves (lose money).
 */

import {
  BPS,
  runBars,
  type Bar,
  type BarsState,
  type BuyInput,
  type SellInput,
} from './vendor/makefun-bars.ts';

// ---- window / signal constants ---------------------------------------------

const TOTAL_BARS = 1440;
const NO_ENTRY_TAIL = 120; // last bars: no new entries (flatten would eat them)

const MEDIAN_SPAN = 5;
const TREND_EMA_SPAN = 120;
const RETURN_LOOKBACK = 60;
const HIGH_LOOKBACK = 60;

const FIRST_TRANCHE_BPS = 1250; // 12.5% of equity
const ADD_TRANCHE_BPS = 1250; // 12.5% of equity (three tranches = 37.5% nominal; enforced buy cap is 50%)
const MAX_ADDS = 2;
/** Add #k needs price >= avg cost + ADD_TRIGGER_BPS[k]. */
const ADD_TRIGGER_BPS = [40, 80];
const TRAIL_STAGE1_BPS = 75;
const TRAIL_STAGE2_BPS = 150;
const HARD_STOP_BPS = 400;

const MAX_POSITIONS = 4;
const MAX_ORDERS = 16;
const MAX_FILLED = 40; // filled-order budget (entry throttle; exits never throttled)
const MAX_WEIGHT_BPS = 5000;
const MAX_SLIPPAGE_BPS = 100;
/** No buy smaller than this ever goes out: a $2 order is noise, not a trade. */
const MIN_BUY = 25_000_000n; // $25 in micro-USDC
const SHRINK_BELOW_BPS = 9700n; // halve tranches under 97% of the equity high-water mark
const RESTORE_ABOVE_BPS = 9800n;
const SHRINK_DIVISOR = 2n;

const BPS_NUM = Number(BPS);
const KEEP_CLOSES = Math.max(RETURN_LOOKBACK, HIGH_LOOKBACK) + 1;

// ---- per-symbol state -------------------------------------------------------

interface Ema {
  span: number;
  seen: number;
  sum: number;
  value: number | null;
}

interface OpenTrade {
  peak: number | null; // highest smoothed close since entry
  qty: bigint;
  avgCost: number; // price units (price_scale 7)
  adds: number;
  stage: number; // 0 = whole position, 1 = first half sold
  exitQueued: boolean; // full exit sent (or failed) — keep retrying while true
}

interface Awaiting {
  id: string;
  kind: 'entry' | 'add' | 'exit';
  /** True when this exit sells only the stage-1 half. */
  partial?: boolean;
}

interface Asset {
  symbol: string;
  /** micro-USDC cost per raw qty unit -> price units. */
  costToPrice: number;
  lastSeq: number;
  lastT: number;
  window: number[]; // raw closes for the trailing median
  smoothCloses: number[];
  trend: Ema; // EMA(120) of smoothed closes
  smooth: number | null;
  /** Latest accepted raw close, updated on EVERY bar — the emergency price.
   * The median needs five closes to produce a value, so after a sequence gap
   * the smoothed price is stale for four bars; the raw close is not. */
  lastClose: number | null;
  ret60: number | null;
  high60: number | null; // max of preceding HIGH_LOOKBACK smoothed closes
  trade: OpenTrade | null;
  awaiting: Awaiting | null;
  entered: boolean; // a ride entry has fired at least once
  exitedBar: number; // bar of the last completed (filled) full exit
}

const assets = new Map<string, Asset>();
let ordered: Asset[] = [];
let startEquity = 0n;
let peakEquity = 0n; // high-water mark: the shrink rule keys off the peak, not the start
let filledCount = 0;
let shrunk = false;

function newEma(span: number): Ema {
  return { span, seen: 0, sum: 0, value: null };
}

function feedEma(e: Ema, close: number): number | null {
  if (e.value === null) {
    e.sum += close;
    e.seen += 1;
    if (e.seen === e.span) e.value = e.sum / e.span;
  } else {
    e.value += (2 / (e.span + 1)) * (close - e.value);
  }
  return e.value;
}

function newAsset(symbol: string, costToPrice: number): Asset {
  return {
    symbol,
    costToPrice,
    lastSeq: -1,
    lastT: -Infinity,
    window: [],
    smoothCloses: [],
    trend: newEma(TREND_EMA_SPAN),
    smooth: null,
    lastClose: null,
    ret60: null,
    high60: null,
    trade: null,
    awaiting: null,
    entered: false,
    exitedBar: -1,
  };
}

function resetIndicators(a: Asset): void {
  // A missing minute breaks consecutive-bar lookbacks: rebuild indicators
  // from consecutive observations, but keep any open-trade bookkeeping.
  // The last smoothed close is KEPT (not nulled): emergency exits must still
  // evaluate while the trend indicators rebuild — five bars without a hard
  // stop is worse than one exit on a slightly stale price.
  a.window.length = 0;
  a.smoothCloses.length = 0;
  a.trend = newEma(TREND_EMA_SPAN);
  a.ret60 = null;
  a.high60 = null;
}

function newTrade(smooth: number | null): OpenTrade {
  return {
    peak: smooth,
    qty: 0n,
    avgCost: 0,
    adds: 0,
    stage: 0,
    exitQueued: false,
  };
}

// ---- signals ---------------------------------------------------------------

/** Fold one bar into the asset's indicators. Returns false on a bad bar. */
function observe(a: Asset, bar: Bar, seq: number): boolean {
  const close = Number(bar.c);
  if (!Number.isFinite(close) || close <= 0 || bar.t <= a.lastT) return false;
  if (a.lastSeq >= 0 && seq !== a.lastSeq + 1) resetIndicators(a);
  a.lastSeq = seq;
  a.lastT = bar.t;
  a.lastClose = close;

  a.window.push(close);
  if (a.window.length > MEDIAN_SPAN) a.window.shift();
  if (a.window.length < MEDIAN_SPAN) return true;

  const sorted = [...a.window].sort((x, y) => x - y);
  const smooth = sorted[Math.floor(MEDIAN_SPAN / 2)];
  a.smooth = smooth;
  a.smoothCloses.push(smooth);
  if (a.smoothCloses.length > KEEP_CLOSES) a.smoothCloses.shift();

  feedEma(a.trend, smooth);

  const n = a.smoothCloses.length;
  a.ret60 = null;
  a.high60 = null;
  if (n > RETURN_LOOKBACK) {
    const first = n - 1 - RETURN_LOOKBACK;
    a.ret60 = smooth / a.smoothCloses[first] - 1;
  }
  if (n > HIGH_LOOKBACK) {
    const first = n - 1 - HIGH_LOOKBACK;
    let high = -Infinity;
    for (let i = first; i < n - 1; i++) high = Math.max(high, a.smoothCloses[i]);
    a.high60 = high;
  }
  return true;
}

/** Hourly momentum confirmed and price above its slow trend. */
function rideReady(a: Asset): boolean {
  return (
    a.smooth !== null &&
    a.trend.value !== null &&
    a.ret60 !== null &&
    a.ret60 > 0 &&
    a.smooth > a.trend.value
  );
}

/** A re-entry needs a genuine fresh leg: a new 60-bar high, after an exit. */
function reentryReady(a: Asset, seq: number): boolean {
  return (
    rideReady(a) &&
    a.high60 !== null &&
    a.smooth !== null &&
    a.smooth > a.high60 &&
    seq > a.exitedBar
  );
}

/**
 * Why this position must be sold now, if anything. The reason decides HOW
 * much is sold: a hard stop or a second-trail breach liquidates the WHOLE
 * position at once, whatever the stage — a stage-0 position that gaps through
 * both thresholds must not dribble out half first and hope for a rebound.
 * A first-trail breach in stage 0 sells only half (see the exit loop).
 */
function exitReason(a: Asset): 'stop' | 'trail1' | 'trail2' | null {
  const t = a.trade;
  if (t === null) return null;
  if (t.exitQueued) return 'trail2';
  const price = a.smooth;
  if (price === null) return null;
  // The hard stop is an EMERGENCY exit: it evaluates on the lower of the
  // smoothed price and the latest raw close. A single raw print 400 bp under
  // average cost is a real crash, not noise (the largest 1-min move on dev
  // is 78 bp) — and after a sequence gap the raw close is the only fresh
  // price for four bars while the median rebuilds. Trails keep using the
  // smoothed price only, so ordinary noise never triggers them.
  const stopRef = a.lastClose === null ? price : Math.min(price, a.lastClose);
  if (stopRef <= t.avgCost * (1 - HARD_STOP_BPS / BPS_NUM)) return 'stop';
  if (t.peak !== null && price <= t.peak * (1 - TRAIL_STAGE2_BPS / BPS_NUM)) return 'trail2';
  if (t.stage === 0 && t.peak !== null && price <= t.peak * (1 - TRAIL_STAGE1_BPS / BPS_NUM)) return 'trail1';
  return null;
}

function smallest(...values: bigint[]): bigint {
  return values.reduce((x, y) => (x < y ? x : y));
}

/** The 40-fill budget, enforced as an entry throttle (exits always go out):
 * a new buy is admitted only if the fills already made, the buys already
 * proposed this reply, this buy, and every staged exit still owed (two per
 * open position — one if it is already half-sold or a full exit is queued —
 * plus two per proposed entry) fit inside MAX_FILLED. */
function budgetOk(buysLength: number, planned: number, extraPositions: number): boolean {
  let remaining = buysLength + 1; // buys proposed this reply, plus this buy
  for (const a of ordered) {
    const t = a.trade;
    if (t === null) continue;
    remaining += t.exitQueued ? 1 : t.stage === 1 ? 1 : 2;
  }
  remaining += 2 * (planned + extraPositions);
  return filledCount + remaining <= MAX_FILLED;
}

/** Notional (fee included) for a buy, capped by tranche, weight room and cash. */
function buySize(state: BarsState, a: Asset, trancheBps: number, cashLeft: bigint): bigint {
  if (state.equity <= 0n || cashLeft <= 0n) return 0n;
  let target = (state.equity * BigInt(trancheBps)) / BPS;
  if (shrunk) target /= SHRINK_DIVISOR;

  const weightCap = Math.min(MAX_WEIGHT_BPS, state.hello.caps.max_weight_bps);
  const heldValue = state.value(a.symbol, state.positions.get(a.symbol)?.qty ?? 0n);
  const room = (state.equity * BigInt(weightCap)) / BPS - heldValue;
  if (room <= 0n) return 0n;

  // Buys spend cash on hand only — a sell in the same reply never funds one.
  return smallest(target, cashLeft, room, state.weightRoom(a.symbol));
}

// ---- main loop --------------------------------------------------------------

await runBars({
  onHello(state) {
    startEquity = BigInt(state.hello.capital.quote_units);
    peakEquity = startEquity;
    for (const meta of state.hello.symbols) {
      const scale = 10 ** (meta.qty_scale + meta.price_scale - state.hello.capital.quote_scale);
      assets.set(meta.symbol, newAsset(meta.symbol, scale));
    }
    ordered = [...assets.values()].sort((x, y) => (x.symbol < y.symbol ? -1 : x.symbol > y.symbol ? 1 : 0));
  },

  onBatch(state, batch) {
    const fresh = new Set<string>();
    for (const bar of batch.bars) {
      const a = assets.get(bar.symbol);
      if (a !== undefined && bar.t === batch.t && observe(a, bar, state.seq)) {
        fresh.add(bar.symbol);
      }
    }

    // Only confirmed fills consume the trade budget or advance add counts.
    for (const fill of batch.fills) {
      if (fill.status === 'filled' && !fill.client_id.startsWith('_flatten_')) {
        filledCount += 1;
      }
      const a = assets.get(fill.symbol);
      if (a === undefined) continue;
      const waiting = a.awaiting;
      if (waiting === null || waiting.id !== fill.client_id) continue;
      a.awaiting = null;
      if (fill.status !== 'filled') continue; // a failed exit stays queued for retry
      if (waiting.kind === 'entry' && fill.side === 'buy') {
        a.trade = newTrade(a.smooth);
        a.entered = true;
      } else if (waiting.kind === 'add' && fill.side === 'buy') {
        if (a.trade !== null) a.trade.adds += 1;
      } else if (waiting.kind === 'exit' && fill.side === 'sell') {
        // Only a FILLED stage-1 sell advances the stage: a rejected one is
        // retried from stage 0 on the next bar (exitReason still holds).
        if (waiting.partial === true && a.trade !== null) a.trade.stage = 1;
      }
      // Exits are detected below by reconciling with the account.
    }

    let openCount = 0;
    for (const position of state.positions.values()) {
      if (position.qty > 0n) openCount += 1;
    }

    for (const a of ordered) {
      const position = state.positions.get(a.symbol);
      if (position === undefined || position.qty === 0n) {
        if (a.trade !== null && a.trade.qty > 0n) a.exitedBar = state.seq;
        a.trade = null;
        // A stale awaiting (e.g. an exit whose fill record never arrived)
        // must not block this symbol forever: the position is gone, so
        // nothing is pending. The harness resolves every submitted order at
        // the next bar (engine.ts stepTo/resolve), so this is a safety net,
        // not the normal path.
        if (a.awaiting !== null) a.awaiting = null;
        continue;
      }
      // Normally installed by a matching entry fill. Manage any unexpected
      // holding with the same trailing exits.
      if (a.trade === null) {
        a.trade = newTrade(a.smooth);
      }
      const t = a.trade;
      t.qty = position.qty;
      t.avgCost = (Number(position.cost) / Number(position.qty)) * a.costToPrice;
      if (fresh.has(a.symbol) && a.smooth !== null) {
        t.peak = t.peak === null ? a.smooth : Math.max(t.peak, a.smooth);
      }
    }

    // Drawdown response keys off the high-water mark, not starting equity:
    // a profitable portfolio can suffer a real peak-to-trough loss before a
    // start-based rule would ever fire. Halving tranches only slows NEW
    // buying — it never cuts existing risk; the trails and hard stop do that.
    if (state.equity > peakEquity) peakEquity = state.equity;
    if (state.equity * BPS < peakEquity * SHRINK_BELOW_BPS) {
      shrunk = true;
    } else if (state.equity * BPS > peakEquity * RESTORE_ABOVE_BPS) {
      shrunk = false;
    }

    const liveBar = state.seq - state.warmupBars;
    // The last batch cannot fill new orders; the harness flattens instead.
    if (state.warmingUp || liveBar >= TOTAL_BARS - 1) return [];

    const orderCap = Math.min(MAX_ORDERS, state.hello.caps.max_orders_per_bar);
    const positionCap = Math.min(MAX_POSITIONS, state.hello.caps.max_open_positions);
    const sells: SellInput[] = [];
    const buys: BuyInput[] = [];

    // Exits use the last known smoothed close, not just fresh bars: if a
    // symbol's bar goes missing while indicators rebuild, a position that
    // must be sold is still sold (see resetIndicators, which keeps a.smooth).
    for (const a of ordered) {
      if (a.awaiting !== null || a.trade === null) continue;
      const reason = exitReason(a);
      if (reason === null) continue;
      const t = a.trade;
      // A hard stop or a second-trail breach liquidates the whole position
      // at once, whatever the stage. Only a first-trail breach in stage 0
      // sells half. A retried full exit keeps its intent (exitQueued).
      const isFull = reason !== 'trail1' || t.exitQueued;
      if (isFull) t.exitQueued = true;
      if (sells.length >= orderCap) continue;
      const id = state.clientId();
      if (!isFull) {
        // Stage 1: sell half at the first trail. The stage advances only
        // when this sell fills (see the fills loop above). If even half is
        // below the minimum sell notional, empty the position instead —
        // full liquidation is exempt from the minimum.
        const qty = t.qty / 2n;
        if (state.value(a.symbol, qty) < BigInt(state.hello.fees.min_notional_quote_units)) {
          sells.push({ side: 'sell', client_id: id, symbol: a.symbol, qty: t.qty, max_slippage_bps: MAX_SLIPPAGE_BPS });
          a.awaiting = { id, kind: 'exit' };
          t.exitQueued = true;
          continue;
        }
        sells.push({ side: 'sell', client_id: id, symbol: a.symbol, qty, max_slippage_bps: MAX_SLIPPAGE_BPS });
        a.awaiting = { id, kind: 'exit', partial: true };
      } else {
        // Full exit (hard stop, second trail, or a retried full exit):
        // sell the rest.
        sells.push({ side: 'sell', client_id: id, symbol: a.symbol, qty: t.qty, max_slippage_bps: MAX_SLIPPAGE_BPS });
        a.awaiting = { id, kind: 'exit' };
      }
    }

    // No new entries (or add-ons) once the tail cutoff or the fill budget bites.
    if (
      liveBar + state.hello.latency_bars >= TOTAL_BARS - NO_ENTRY_TAIL ||
      filledCount >= MAX_FILLED
    ) {
      return sells;
    }

    let cashLeft = state.cash;
    let planned = 0;

    // One pass in symbol order: a symbol with an open ride may add, a symbol
    // without one may enter. Cash is shared sequentially in that order, so a
    // re-entry and an add-on competing for the same proceeds resolve
    // deterministically (NVDAX before QQQX before SPYX before TSLAX).
    for (const a of ordered) {
      if (!fresh.has(a.symbol) || a.awaiting !== null) continue;
      if (sells.length + buys.length >= orderCap) break;
      const t = a.trade;
      if (t !== null) {
        // Add-on (or re-add after a stage-1 exit).
        if (t.exitQueued || t.adds >= MAX_ADDS) continue;
        const trigger = ADD_TRIGGER_BPS[Math.min(t.adds, ADD_TRIGGER_BPS.length - 1)];
        // A re-add after a partial exit needs the same fresh-leg proof as a
        // re-entry — a new 60-bar high — not just a bounce back above the
        // average cost. (Stage-0 adds need only the trigger + trend.)
        const reAddOk =
          t.stage === 0 ||
          (a.high60 !== null && a.smooth !== null && a.smooth > a.high60);
        if (
          reAddOk &&
          a.smooth !== null &&
          a.smooth >= t.avgCost * (1 + trigger / BPS_NUM) &&
          rideReady(a)
        ) {
          // A stage-1 (half-sold) position may re-add on a fresh breakout:
          // it rebuilds the ride from the trail exit with the proceeds of
          // that exit. A failed stage-1 sell leaves stage 0, so this never
          // chases an unfilled exit.
          if (!budgetOk(buys.length, planned, 0)) continue;
          const amount = buySize(state, a, ADD_TRANCHE_BPS, cashLeft);
          if (amount < MIN_BUY) continue;
          const id = state.clientId();
          buys.push({ side: 'buy', client_id: id, symbol: a.symbol, notional_quote_units: amount, max_slippage_bps: MAX_SLIPPAGE_BPS });
          a.awaiting = { id, kind: 'add' };
          cashLeft -= amount;
        }
        continue;
      }

      // Fresh entry (first entry, or a new-high re-entry after an exit).
      if (openCount + planned >= positionCap) continue;
      const ok = a.entered ? reentryReady(a, state.seq) : rideReady(a);
      if (!ok) continue;

      // Reserve the eventual staged exits for every current or proposed
      // position (two sells each) before admitting new risk — see budgetOk.
      if (!budgetOk(buys.length, planned, 1)) continue;

      const amount = buySize(state, a, FIRST_TRANCHE_BPS, cashLeft);
      if (amount < MIN_BUY) continue;

      const id = state.clientId();
      buys.push({ side: 'buy', client_id: id, symbol: a.symbol, notional_quote_units: amount, max_slippage_bps: MAX_SLIPPAGE_BPS });
      a.awaiting = { id, kind: 'entry' };
      cashLeft -= amount;
      planned += 1;
    }

    return [...sells, ...buys];
  },
});
