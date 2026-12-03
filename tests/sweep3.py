#!/usr/bin/env python3
"""Sweep 3: final-design candidate.
- RIDE: entry r60 > 0 AND price > EMA(L); tranche F% + 1 add of F/2 on +80bp;
  exit in 2 stages: sell 1/2 at trail W1 below peak, rest at trail W2 (or
  cross-down / max-hold). Re-entry allowed on a fresh r60>0 cross.
- BOUNCE (optional): when price < EMA(L) (down regime), entry on r30 > B bp,
  small tranche, exit on +target / trail / short hold.
- Guards: max 4 positions, no entries last 120 bars, fill budget 40.
All signals on median(5) smoothed closes; fills exact per sim.py.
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

EMA = {L: {s: ema_series(SM[s], L) for s in SYMS} for L in (30, 60, 120)}
R60 = {s: [None if i < 60 else SM[s][i] / SM[s][i - 60] - 1 for i in range(N)] for s in SYMS}
R30 = {s: [None if i < 30 else SM[s][i] / SM[s][i - 30] - 1 for i in range(N)] for s in SYMS}

def backtest3(p):
    L = p['L']
    cash = START_CASH
    pos = {}  # s -> {qty,cost,avg,peak,entry_bar,adds,sleeve,stage}
    pending = []
    filled = 0
    fees = 0
    eq_curve = []
    mid_eq = None
    th1 = th2 = 0
    rejected = 0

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
                q['cost'] += spend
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
        if seq >= N - 1:
            break
        orders = []
        # --- exits ---
        for s in SYMS:
            h = pos.get(s)
            if h is None:
                continue
            sm = SM[s][seq]
            is_ride = h['sleeve'] == 'ride'
            max_hold = p['ride_hold'] if is_ride else p['bounce_hold']
            stop = p['stop']
            if seq - h['entry_bar'] >= max_hold:
                orders.append({'side': 'sell', 'symbol': s, 'qty': h['qty'], 'sleeve': h['sleeve']})
                continue
            if sm <= h['avg'] * (1 - stop / 10000):
                orders.append({'side': 'sell', 'symbol': s, 'qty': h['qty'], 'sleeve': h['sleeve']})
                continue
            if is_ride:
                if h['stage'] == 0 and h['peak'] is not None and sm <= h['peak'] * (1 - p['w1'] / 10000):
                    q = h['qty'] // 2
                    if value(q, BARS[s][seq]['c']) >= MIN_NOTIONAL:
                        orders.append({'side': 'sell', 'symbol': s, 'qty': q, 'sleeve': 'ride'})
                        h['stage'] = 1
                        continue
                if h['peak'] is not None and sm <= h['peak'] * (1 - p['w2'] / 10000):
                    orders.append({'side': 'sell', 'symbol': s, 'qty': h['qty'], 'sleeve': 'ride'})
                    continue
            else:
                if sm >= h['avg'] * (1 + p['bounce_target'] / 10000):
                    orders.append({'side': 'sell', 'symbol': s, 'qty': h['qty'], 'sleeve': 'bounce'})
                    continue
                if h['peak'] is not None and sm <= h['peak'] * (1 - p['bounce_trail'] / 10000):
                    orders.append({'side': 'sell', 'symbol': s, 'qty': h['qty'], 'sleeve': 'bounce'})
                    continue
        # --- entries ---
        if seq < N - 120 and filled < 40:
            for s in SYMS:
                sm = SM[s][seq]
                e = EMA[L][s][seq]
                h = pos.get(s)
                if h is not None:
                    if h['sleeve'] == 'ride' and h['adds'] < p['adds'] \
                            and sm >= h['avg'] * (1 + p['add_trig'] / 10000) \
                            and R60[s][seq] is not None and R60[s][seq] > 0 \
                            and e is not None and sm > e:
                        amt = eq * p['tranche'] // 2 // 10000
                        room = eq * 5000 // 10000 - value(h['qty'], BARS[s][seq]['c'])
                        amt = min(amt, cash - sum(o.get('notional', 0) for o in orders if o['side'] == 'buy'), room)
                        if amt >= MIN_NOTIONAL:
                            orders.append({'side': 'buy', 'symbol': s, 'notional': int(amt), 'sleeve': 'ride', 'add': True})
                            h['adds'] += 1
                    continue
                if len(pos) + sum(1 for o in orders if o['side'] == 'buy') >= 4:
                    continue
                r60 = R60[s][seq]
                r30 = R30[s][seq]
                ride_ok = (r60 is not None and r60 > 0 and e is not None and sm > e
                           and (seq == 0 or R60[s][seq - 1] is None or R60[s][seq - 1] <= 0))
                bounce_ok = (p['bounce_on'] and r30 is not None and r30 > p['bounce_B'] / 10000
                             and e is not None and sm < e)
                if ride_ok:
                    amt = eq * p['tranche'] // 10000
                    room = eq * 5000 // 10000
                    amt = min(amt, cash - sum(o.get('notional', 0) for o in orders if o['side'] == 'buy'), room)
                    if amt >= MIN_NOTIONAL:
                        orders.append({'side': 'buy', 'symbol': s, 'notional': int(amt), 'sleeve': 'ride'})
                elif bounce_ok:
                    amt = eq * p['bounce_tranche'] // 10000
                    amt = min(amt, cash - sum(o.get('notional', 0) for o in orders if o['side'] == 'buy'), eq * 5000 // 10000)
                    if amt >= MIN_NOTIONAL:
                        orders.append({'side': 'buy', 'symbol': s, 'notional': int(amt), 'sleeve': 'bounce'})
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
    res = []
    for L in (30, 60, 120):
        for tranche in (1200, 2500):
            for w1, w2 in ((100, 200), (75, 150), (150, 300)):
                for adds in (0, 1):
                    for bounce_on in (False, True):
                        p = dict(L=L, tranche=tranche, w1=w1, w2=w2, adds=adds, add_trig=80,
                                 stop=400, ride_hold=480, bounce_on=bounce_on, bounce_B=40,
                                 bounce_tranche=800, bounce_target=80, bounce_trail=100, bounce_hold=60)
                        r = backtest3(p)
                        res.append((r['pnl'], p, r))
    res.sort(key=lambda x: -x[0])
    for pnl, p, r in res[:20]:
        print(f"PnL {pnl:+7.2f} H1 {r['pnl_h1']:+7.2f} H2 {r['pnl_h2']:+7.2f} tr {r['trades']:3d} "
              f"(H1 {r['th1']:2d} H2 {r['th2']:2d}) dd {r['maxdd']*100:4.2f}% fees ${r['fees']:5.2f} | "
              f"L={p['L']} tr={p['tranche']} w1={p['w1']} w2={p['w2']} adds={p['adds']} bounce={p['bounce_on']}")
