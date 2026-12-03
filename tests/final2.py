#!/usr/bin/env python3
"""FINAL reference implementation (mirrors main.ts logic exactly).
- RIDE: first entry r60>0 & price>EMA(120); re-entry on new 60-bar high + r60>0.
  First tranche 25%, one add of 12.5% on +80bp. Exit: trail W1 (stage 1) then
  W2 (stage 2, if enabled) / 400bp stop / 480-bar hold. No cross-down exit.
- SCALP (down regime, price<EMA(120)): fresh r30 cross > +30bp, 8% tranche,
  exit +60bp target / 80bp trail / 150bp stop / 45-bar hold.
- Guards: max 4 positions, no entries last 120 bars, fill budget 40, slip cap 100bp.
"""
import sys
sys.path.insert(0, __file__.rsplit('/', 1)[0])
from sim import load_bars, Pool, value, BPS, FEE_BPS, SLIP_BPS, START_CASH, MIN_NOTIONAL
from sweep import SM, BARS, SYMS, N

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

EMA120 = {s: ema_series(SM[s], 120) for s in SYMS}
R60 = {s: [None if i < 60 else SM[s][i] / SM[s][i - 60] - 1 for i in range(N)] for s in SYMS}
R30 = {s: [None if i < 30 else SM[s][i] / SM[s][i - 30] - 1 for i in range(N)] for s in SYMS}

def backtest_final(p):
    entry_T = p.get('entry_T', 0)          # entry needs r60 > entry_T (fraction)
    readd_newhigh = p.get('readd_newhigh', False)
    vol_trails = p.get('vol_trails', False)
    take_profit = p.get('take_profit', 0)  # bp above avg: sell half (stage 0 only)
    reverse_order = p.get('reverse_order', False)
    cash = START_CASH
    pos = {}
    pending = []
    filled = 0
    fees = 0
    eq_curve = []
    mid_eq = None
    th1 = th2 = 0
    rejected = 0
    vol60 = {s: 0.0 for s in SYMS}
    entered = {s: False for s in SYMS}
    exited_bar = {s: -1 for s in SYMS}

    def resolve(seq):
        nonlocal cash, fees, filled, th1, th2, rejected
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
                if price * BPS > dclose * (BPS + 100):
                    rejected += 1
                    continue
                qty = spend * 10 ** 15 // (price * 10 ** 6) if price > 0 else 0
                if qty == 0:
                    rejected += 1
                    continue
                cash -= notional
                fees += notional - spend
                q = pos.setdefault(s, {'qty': 0, 'cost': 0, 'avg': 0.0, 'peak': None,
                                       'entry_bar': seq, 'adds': 0, 'sleeve': o['sleeve'], 'stage': 0})
                q['qty'] += qty
                q['cost'] += notional  # harness books full notional into cost
                q['avg'] = q['cost'] / q['qty'] * 100
                if q['peak'] is None:
                    q['peak'] = SM[s][seq]
                filled += 1
                if seq < 720: th1 += 1
                else: th2 += 1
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
                if price * BPS < dclose * (BPS - 100):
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
                    exited_bar[s] = seq
                filled += 1
                if seq < 720: th1 += 1
                else: th2 += 1

    for seq in range(N):
        resolve(seq)
        eq = cash + sum(value(h['qty'], BARS[s][seq]['c']) for s, h in pos.items())
        eq_curve.append(eq)
        if seq == 719:
            mid_eq = eq
        for s, h in pos.items():
            h['peak'] = max(h['peak'], SM[s][seq]) if h['peak'] is not None else SM[s][seq]
        if vol_trails:
            for s in SYMS:
                if seq >= 60:
                    chg = [abs(SM[s][i] / SM[s][i - 1] - 1) for i in range(seq - 59, seq + 1)]
                    vol60[s] = sum(chg) / len(chg)
        if seq >= N - 1:
            break
        orders = []
        for s in (reversed(SYMS) if reverse_order else SYMS):
            h = pos.get(s)
            if h is None:
                continue
            sm = SM[s][seq]
            if h['sleeve'] == 'ride':
                w1 = p['w1']; w2 = p['w2']
                if vol_trails:
                    w1 = max(40, min(150, int(1200 * vol60[s])))
                    w2 = 2 * w1
                if seq - h['entry_bar'] >= 1440 or sm <= h['avg'] * (1 - 400 / 10000):
                    orders.append({'side': 'sell', 'symbol': s, 'qty': h['qty'], 'sleeve': 'ride'})
                elif take_profit and h['stage'] == 0 and sm >= h['avg'] * (1 + take_profit / 10000):
                    q = h['qty'] // 2
                    if value(q, BARS[s][seq]['c']) >= MIN_NOTIONAL:
                        orders.append({'side': 'sell', 'symbol': s, 'qty': q, 'sleeve': 'ride'})
                        h['stage'] = 1
                elif h['stage'] == 0 and h['peak'] is not None and sm <= h['peak'] * (1 - w1 / 10000):
                    if p['stages'] == 1:
                        orders.append({'side': 'sell', 'symbol': s, 'qty': h['qty'], 'sleeve': 'ride'})
                    else:
                        q = h['qty'] // p['stages'] if p['stages'] == 3 else h['qty'] // 2
                        if value(q, BARS[s][seq]['c']) >= MIN_NOTIONAL:
                            orders.append({'side': 'sell', 'symbol': s, 'qty': q, 'sleeve': 'ride'})
                            h['stage'] = 1
                elif h['stage'] == 1 and h['peak'] is not None and sm <= h['peak'] * (1 - w2 / 10000):
                    if p['stages'] == 3:
                        q = h['qty'] // 2
                        if value(q, BARS[s][seq]['c']) >= MIN_NOTIONAL:
                            orders.append({'side': 'sell', 'symbol': s, 'qty': q, 'sleeve': 'ride'})
                            h['stage'] = 2
                    else:
                        orders.append({'side': 'sell', 'symbol': s, 'qty': h['qty'], 'sleeve': 'ride'})
                elif h['stage'] == 2 and h['peak'] is not None and sm <= h['peak'] * (1 - p['w3'] / 10000):
                    orders.append({'side': 'sell', 'symbol': s, 'qty': h['qty'], 'sleeve': 'ride'})
            else:  # scalp
                if seq - h['entry_bar'] >= 45 or sm <= h['avg'] * (1 - 150 / 10000):
                    orders.append({'side': 'sell', 'symbol': s, 'qty': h['qty'], 'sleeve': 'scalp'})
                elif sm >= h['avg'] * (1 + 60 / 10000):
                    orders.append({'side': 'sell', 'symbol': s, 'qty': h['qty'], 'sleeve': 'scalp'})
                elif h['peak'] is not None and sm <= h['peak'] * (1 - 80 / 10000):
                    orders.append({'side': 'sell', 'symbol': s, 'qty': h['qty'], 'sleeve': 'scalp'})
        if seq < N - 120 and filled < 40:
            for s in (reversed(SYMS) if reverse_order else SYMS):
                sm = SM[s][seq]
                e = EMA120[s][seq]
                h = pos.get(s)
                if h is not None:
                    trigs = p.get('add_trigs', [80] * p['adds'])
                    hi60a = max(SM[s][max(0, seq - 60):seq]) if seq >= 1 else 0
                    if h['sleeve'] == 'ride' and h['adds'] < p['adds'] \
                            and sm >= h['avg'] * (1 + trigs[min(h['adds'], len(trigs) - 1)] / 10000) \
                            and R60[s][seq] is not None and R60[s][seq] > 0 \
                            and e is not None and sm > e \
                            and (not readd_newhigh or h['stage'] == 0 or sm > hi60a):
                        amt = eq * p['tranche'] // 10000
                        room = eq * 5000 // 10000 - value(h['qty'], BARS[s][seq]['c'])
                        amt = min(amt, cash - sum(o.get('notional', 0) for o in orders if o['side'] == 'buy'), room)
                        if amt >= 25_000_000:
                            orders.append({'side': 'buy', 'symbol': s, 'notional': int(amt), 'sleeve': 'ride', 'add': True})
                            h['adds'] += 1
                    continue
                if len(pos) + sum(1 for o in orders if o['side'] == 'buy') >= 4:
                    continue
                r60 = R60[s][seq]
                r30 = R30[s][seq]
                up = e is not None and sm > e
                if not entered[s]:
                    ride_ok = (r60 is not None and r60 > entry_T and up)
                else:
                    hi60 = max(SM[s][max(0, seq - 60):seq]) if seq >= 1 else 0
                    ride_ok = (r60 is not None and r60 > 0 and up and sm > hi60 and seq > exited_bar[s])
                scalp_ok = (p['scalp_on'] and not up and r30 is not None and r30 > 30 / 10000
                            and (seq == 0 or R30[s][seq - 1] is None or R30[s][seq - 1] <= 30 / 10000))
                if ride_ok:
                    entered[s] = True
                    amt = min(eq * p['tranche'] // 10000,
                              cash - sum(o.get('notional', 0) for o in orders if o['side'] == 'buy'),
                              eq * 5000 // 10000)
                    if amt >= 25_000_000:
                        orders.append({'side': 'buy', 'symbol': s, 'notional': int(amt), 'sleeve': 'ride'})
                elif scalp_ok:
                    amt = min(eq * 800 // 10000,
                              cash - sum(o.get('notional', 0) for o in orders if o['side'] == 'buy'),
                              eq * 5000 // 10000)
                    if amt >= MIN_NOTIONAL:
                        orders.append({'side': 'buy', 'symbol': s, 'notional': int(amt), 'sleeve': 'scalp'})
        staged = []
        spend = 0
        for o in orders:
            if o['side'] == 'buy':
                if spend + o['notional'] > cash:
                    rejected += 1
                    continue
                spend += o['notional']
            staged.append((o, seq, BARS[o['symbol']][seq]['c']))
        pending = staged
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
            'th1': th1, 'th2': th2, 'fees': fees / 1e6, 'maxdd': maxdd, 'rejected': rejected}


if __name__ == '__main__':
    base = dict(stages=2, w1=75, w2=150, w3=200, scalp_on=False, tranche=1250, adds=2, add_trigs=[40, 80])
    def show(label, **kw):
        p = dict(base); p.update(kw)
        r = backtest_final(p)
        print(f"PnL {r['pnl']:+7.2f} H1 {r['pnl_h1']:+7.2f} H2 {r['pnl_h2']:+7.2f} tr {r['trades']:3d} "
              f"(H1 {r['th1']:2d} H2 {r['th2']:2d}) dd {r['maxdd']*100:4.2f}% fees ${r['fees']:5.2f} rej {r['rejected']} | {label}")
    show('BASE 1250/2/[40,80] 2st 75/150')
    show('entry_T=50bp', entry_T=0.005)
    show('entry_T=100bp', entry_T=0.01)
    show('readd_newhigh', readd_newhigh=True)
    show('vol_trails', vol_trails=True)
    show('take_profit=200bp', take_profit=200)
    show('take_profit=300bp', take_profit=300)
    show('take_profit=200 + readd_newhigh', take_profit=200, readd_newhigh=True)
    show('reverse_order', reverse_order=True)
    show('adds=0', adds=0)
    show('adds=1 trigs=[40]', adds=1, add_trigs=[40])
    show('adds=1 trigs=[80]', adds=1, add_trigs=[80])
    show('entry_T=50 + readd_newhigh + vol_trails', entry_T=0.005, readd_newhigh=True, vol_trails=True)
