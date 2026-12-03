#!/usr/bin/env python3
"""Parameter sweep for the stocks-race bot, using the exact fill math from sim.py.

Strategy family (causal, hourly-scale momentum + dip-bounce):
- trend entry: fresh cross of 60-bar return above T bp AND close above EMA(120)
- trend add: +A bp above avg cost, trend still on, max N adds
- trend exit: trail W bp below peak close, or hard stop S bp, or max-hold bars
- dip entry: close D bp below EMA(30), 240-bar return > 0, last 3 closes flat
- dip exit: +G bp target, trail W2 bp, stop S2 bp, max-hold bars
- guards: max 4 positions, no entries in last 120 bars, fill budget 40
"""
import sys, itertools, statistics
sys.path.insert(0, __file__.rsplit('/', 1)[0])
from sim import load_bars, Pool, value, BPS, FEE_BPS, SLIP_BPS, START_CASH, MIN_NOTIONAL

BARS = load_bars()
SYMS = ["NVDAX", "QQQX", "SPYX", "TSLAX"]
N = 1440


def ema_series(xs, span):
    out = []
    k = 2 / (span + 1)
    v = None
    ssum = 0.0
    for i, x in enumerate(xs):
        if v is None:
            ssum += x
            if i + 1 == span:
                v = ssum / span
            out.append(v)
        else:
            v += k * (x - v)
            out.append(v)
    return out


def median5(xs):
    out = []
    for i in range(len(xs)):
        w = sorted(xs[max(0, i - 4):i + 1])
        out.append(w[len(w) // 2])
    return out


CLOSES = {s: [b['c'] / 1e7 for b in BARS[s]] for s in SYMS}
SM = {s: median5(CLOSES[s]) for s in SYMS}
EMA120 = {s: ema_series(SM[s], 120) for s in SYMS}
EMA30 = {s: ema_series(SM[s], 30) for s in SYMS}
EMA12 = {s: ema_series(SM[s], 12) for s in SYMS}
EMA48 = {s: ema_series(SM[s], 48) for s in SYMS}


def backtest(p):
    """p: dict of params. Returns dict of metrics."""
    # precompute per-symbol signals
    sig = {}
    for s in SYMS:
        sm = SM[s]
        r60 = [None] * N
        r240 = [None] * N
        for i in range(N):
            if i >= 60:
                r60[i] = sm[i] / sm[i - 60] - 1
            if i >= 240:
                r240[i] = sm[i] / sm[i - 240] - 1
        sig[s] = (r60, r240)

    cash = START_CASH
    pos = {}  # s -> dict(qty, cost, avg, peak, entry_bar, adds, sleeve)
    pending = []  # (order dict, decided_bar, decided_close)
    filled = 0
    fees = 0
    eq_curve = []
    mid_eq = None
    trades_h1 = trades_h2 = 0
    rejected = 0

    def resolve(seq):
        nonlocal cash, fees, filled, trades_h1, trades_h2, rejected
        fills = []
        pools = {}
        for (o, dbar, dclose) in pending:
            s = o['symbol']
            bar = BARS[s][seq]
            op, depth = bar['o'], bar['o_depth']
            if s not in pools:
                pools[s] = Pool.of(depth)
            if o['side'] == 'buy':
                notional = o['notional']
                spend = notional * (BPS - FEE_BPS) // BPS
                (num, den), after = pools[s].buy(spend)
                pools[s] = after
                price = op * (BPS + SLIP_BPS) * num // (BPS * den)
                if price * BPS > dclose * (BPS + p['slip_cap']):
                    rejected += 1
                    continue
                qty = spend * 10 ** 15 // (price * 10 ** 6) if price > 0 else 0
                if qty == 0:
                    rejected += 1
                    continue
                cash -= notional
                fees += notional - spend
                q = pos.setdefault(s, {'qty': 0, 'cost': 0, 'avg': 0.0, 'peak': None,
                                       'entry_bar': seq, 'adds': 0, 'sleeve': o['sleeve']})
                q['qty'] += qty
                q['cost'] += spend
                q['avg'] = q['cost'] / q['qty'] * 100  # USDC (cost micro-USDC / raw qty -> x1e9 price units /1e7)
                if q['peak'] is None:
                    q['peak'] = SM[s][seq]
                filled += 1
                if seq < 720:
                    trades_h1 += 1
                else:
                    trades_h2 += 1
            else:
                qty = o['qty']
                h = pos.get(s)
                if h is None or qty > h['qty']:
                    rejected += 1
                    continue
                val = value(qty, op)
                (num, den), after = pools[s].sell(val)
                pools[s] = after
                slipped = op * (BPS - SLIP_BPS) * den // (BPS * num)
                price = max(1, slipped)
                if price * BPS < dclose * (BPS - p['slip_cap']):
                    rejected += 1
                    continue
                gross = value(qty, price)
                proceeds = gross * (BPS - FEE_BPS) // BPS
                cash += proceeds
                fees += gross - proceeds
                h['cost'] -= h['cost'] * qty // h['qty']
                h['qty'] -= qty
                if h['qty'] == 0:
                    del pos[s]
                filled += 1
                if seq < 720:
                    trades_h1 += 1
                else:
                    trades_h2 += 1
        return

    for seq in range(N):
        resolve(seq)
        # equity mark
        eq = cash + sum(value(h['qty'], BARS[s][seq]['c']) for s, h in pos.items())
        eq_curve.append(eq)
        if seq == 719:
            mid_eq = eq
        # update peaks
        for s, h in pos.items():
            h['peak'] = max(h['peak'], SM[s][seq]) if h['peak'] is not None else SM[s][seq]
        if seq >= N - 1:
            break
        # --- decisions for this batch (fills at seq+1 open) ---
        orders = []
        # exits first
        for s in SYMS:
            h = pos.get(s)
            if h is None:
                continue
            sm = SM[s][seq]
            is_trend = h['sleeve'] == 'trend'
            max_hold = p['trend_hold'] if is_trend else p['dip_hold']
            trail = p['trail'] if is_trend else p['dip_trail']
            stop = p['stop'] if is_trend else p['dip_stop']
            do_exit = False
            if seq - h['entry_bar'] >= max_hold:
                do_exit = True
            elif is_trend and EMA12[s][seq] is not None and EMA48[s][seq] is not None and \
                    EMA12[s][seq - 1] is not None and EMA48[s][seq - 1] is not None and \
                    EMA12[s][seq - 1] >= EMA48[s][seq - 1] and EMA12[s][seq] < EMA48[s][seq]:
                do_exit = True
            elif sm <= h['avg'] * (1 - stop / 10000):
                do_exit = True
            elif h['peak'] is not None and sm <= h['peak'] * (1 - trail / 10000):
                do_exit = True
            elif not is_trend and sm >= h['avg'] * (1 + p['dip_target'] / 10000):
                do_exit = True
            if do_exit:
                orders.append({'side': 'sell', 'symbol': s, 'qty': h['qty'], 'sleeve': h['sleeve']})
        # entries
        if seq < N - 120 and filled < p['max_filled']:
            cands = []
            for s in SYMS:
                if s in pos or any(o['symbol'] == s and o['side'] == 'buy' for o, _, _ in pending):
                    # allow add-ons below
                    pass
                r60, r240 = sig[s]
                sm = SM[s][seq]
                h = pos.get(s)
                if h is not None and h['sleeve'] == 'trend' and h['adds'] < p['max_adds'] \
                        and sm >= h['avg'] * (1 + p['add_trig'] / 10000) \
                        and r60[seq] is not None and r60[seq] > p['T'] / 10000 \
                        and EMA120[s][seq] is not None and sm > EMA120[s][seq]:
                    cands.append((1, s, 'add'))
                    continue
                if h is not None:
                    continue
                if len(pos) + sum(1 for o in orders if o['side'] == 'buy') >= p['max_pos']:
                    continue
                trend_ok = (r60[seq] is not None and r60[seq] > p['T'] / 10000
                            and (seq == 0 or (r60[seq - 1] is not None and r60[seq - 1] <= p['T'] / 10000))
                            and EMA120[s][seq] is not None and sm > EMA120[s][seq])
                dip_ok = False
                if p['dip_on'] and EMA30[s][seq] is not None and r240[seq] is not None and r240[seq] > 0:
                    if sm <= EMA30[s][seq] * (1 - p['dip_disc'] / 10000):
                        if seq >= 2 and sm >= SM[s][seq - 1] >= SM[s][seq - 2]:
                            dip_ok = True
                if trend_ok:
                    cands.append((0, s, 'trend'))
                elif dip_ok:
                    cands.append((2, s, 'dip'))
            cands.sort()
            for _, s, kind in cands:
                if len(orders) >= 16:
                    break
                if kind in ('trend', 'dip') and len(pos) + sum(1 for o in orders if o['side'] == 'buy') >= p['max_pos']:
                    continue
                tranche = p['tranche'] if kind == 'trend' else p['dip_tranche']
                if kind == 'add':
                    tranche = p['tranche']
                target = eq * tranche // 10000
                room = eq * (p['trend_cap'] if kind != 'dip' else 5000) // 10000 - value(pos.get(s, {'qty': 0})['qty'], BARS[s][seq]['c'])
                amt = min(target, cash - sum(o.get('notional', 0) for o in orders if o['side'] == 'buy'), room)
                if amt < MIN_NOTIONAL:
                    continue
                orders.append({'side': 'buy', 'symbol': s, 'notional': int(amt), 'sleeve': kind if kind != 'add' else 'trend'})
        # decision-time checks (cash, weight) then stage as pending
        spend = 0
        staged = []
        for o in orders:
            if o['side'] == 'buy':
                if spend + o['notional'] > cash:
                    rejected += 1
                    continue
                spend += o['notional']
                staged.append((o, seq, BARS[o['symbol']][seq]['c']))
            else:
                staged.append((o, seq, BARS[o['symbol']][seq]['c']))
        pending = staged
    # flatten at end
    for s, h in list(pos.items()):
        bar = BARS[s][N - 1]
        (num, den), _ = Pool.of(bar['c_depth']).sell(value(h['qty'], bar['c']))
        slipped = bar['c'] * (BPS - SLIP_BPS) * den // (BPS * num)
        price = max(1, slipped)
        gross = value(h['qty'], price)
        proceeds = gross * (BPS - FEE_BPS) // BPS
        cash += proceeds
        fees += gross - proceeds
    pnl = (cash - START_CASH) / 1e6
    pnl_h1 = (mid_eq - START_CASH) / 1e6
    pnl_h2 = (cash - mid_eq) / 1e6
    peak = START_CASH
    maxdd = 0.0
    for e in eq_curve:
        peak = max(peak, e)
        maxdd = max(maxdd, (peak - e) / peak)
    return {'pnl': pnl, 'pnl_h1': pnl_h1, 'pnl_h2': pnl_h2, 'trades': filled,
            'trades_h1': trades_h1, 'trades_h2': trades_h2, 'fees': fees / 1e6,
            'maxdd': maxdd, 'rejected': rejected}


BASE = dict(T=60, trail=100, stop=300, trend_hold=480, max_adds=1, add_trig=80,
            tranche=1200, trend_cap=3600, dip_tranche=800, dip_on=True, dip_disc=60,
            dip_target=100, dip_trail=100, dip_stop=200, dip_hold=120,
            max_pos=4, max_filled=40, slip_cap=100)

if __name__ == '__main__':
    import json
    results = []
    grid = []
    for T in (40, 60, 100):
        for trail in (80, 100, 150, 250):
            for tranche in (1200, 2500):
                for max_adds in (0, 1):
                    for dip_on in (True, False):
                        p = dict(BASE, T=T, trail=trail, tranche=tranche, max_adds=max_adds, dip_on=dip_on)
                        grid.append(p)
    for p in grid:
        r = backtest(p)
        results.append((r['pnl'], p, r))
    results.sort(key=lambda x: -x[0])
    for pnl, p, r in results[:15]:
        print(f"PnL {pnl:+7.2f} H1 {r['pnl_h1']:+7.2f} H2 {r['pnl_h2']:+7.2f} tr {r['trades']:3d} "
              f"(H1 {r['trades_h1']:2d} H2 {r['trades_h2']:2d}) dd {r['maxdd']*100:4.2f}% fees ${r['fees']:5.2f} "
              f"| T={p['T']} trail={p['trail']} tranche={p['tranche']} adds={p['max_adds']} dip={p['dip_on']}")
