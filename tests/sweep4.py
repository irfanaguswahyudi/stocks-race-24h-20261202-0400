#!/usr/bin/env python3
"""Sweep 4: FINAL architecture candidate.
- RIDE (up regime, price > EMA(L)): first entry when r60 > 0 (any bar, not just
  fresh cross); re-entry only on a fresh r60>0 cross. Tranche F%, one add of
  F/2 on +80bp. Staged exits: 1/3 at 100bp trail, 1/3 at 200bp trail, rest at
  cross-down / 400bp stop / 480-bar hold.
- SCALP (down regime, price < EMA(L)): entry on fresh r30 cross > +30bp,
  8% tranche; exit +60bp target / 80bp trail / 150bp stop / 45-bar hold.
- Guards: max 4 positions, no entries last 120 bars, fill budget 40.
"""
import sys
sys.path.insert(0, __file__.rsplit('/', 1)[0])
from sim import load_bars, Pool, value, BPS, FEE_BPS, SLIP_BPS, START_CASH, MIN_NOTIONAL
from sweep3 import SM, EMA, R60, R30, BARS, SYMS, N

def backtest4(p):
    L = p['L']
    cash = START_CASH
    pos = {}
    pending = []
    filled = 0
    fees = 0
    eq_curve = []
    mid_eq = None
    th1 = th2 = 0
    rejected = 0
    entered = {s: False for s in SYMS}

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
            if h['sleeve'] == 'ride':
                if seq - h['entry_bar'] >= 480 or sm <= h['avg'] * (1 - 400 / 10000):
                    orders.append({'side': 'sell', 'symbol': s, 'qty': h['qty'], 'sleeve': 'ride'})
                    continue
                if h['stage'] == 0 and h['peak'] is not None and sm <= h['peak'] * (1 - 100 / 10000):
                    q = h['qty'] // 3
                    if value(q, BARS[s][seq]['c']) >= MIN_NOTIONAL:
                        orders.append({'side': 'sell', 'symbol': s, 'qty': q, 'sleeve': 'ride'})
                        h['stage'] = 1
                    continue
                if h['stage'] == 1 and h['peak'] is not None and sm <= h['peak'] * (1 - 200 / 10000):
                    q = h['qty'] // 2
                    if value(q, BARS[s][seq]['c']) >= MIN_NOTIONAL:
                        orders.append({'side': 'sell', 'symbol': s, 'qty': q, 'sleeve': 'ride'})
                        h['stage'] = 2
                    continue
                # cross-down exits the rest
                from sweep3 import EMA as _E
                e12 = _E and None
                # EMA12/48 cross-down check via sweep module data
                from sweep import EMA12, EMA48
                if EMA12[s][seq] is not None and EMA48[s][seq] is not None and seq > 0 \
                        and EMA12[s][seq - 1] is not None and EMA48[s][seq - 1] is not None \
                        and EMA12[s][seq - 1] >= EMA48[s][seq - 1] and EMA12[s][seq] < EMA48[s][seq]:
                    orders.append({'side': 'sell', 'symbol': s, 'qty': h['qty'], 'sleeve': 'ride'})
                    continue
            else:  # scalp
                if seq - h['entry_bar'] >= 45 or sm <= h['avg'] * (1 - 150 / 10000):
                    orders.append({'side': 'sell', 'symbol': s, 'qty': h['qty'], 'sleeve': 'scalp'})
                    continue
                if sm >= h['avg'] * (1 + 60 / 10000):
                    orders.append({'side': 'sell', 'symbol': s, 'qty': h['qty'], 'sleeve': 'scalp'})
                    continue
                if h['peak'] is not None and sm <= h['peak'] * (1 - 80 / 10000):
                    orders.append({'side': 'sell', 'symbol': s, 'qty': h['qty'], 'sleeve': 'scalp'})
                    continue
        # --- entries ---
        if seq < N - 120 and filled < 40:
            for s in SYMS:
                sm = SM[s][seq]
                e = EMA[L][s][seq]
                h = pos.get(s)
                if h is not None:
                    if h['sleeve'] == 'ride' and h['adds'] < 1 \
                            and sm >= h['avg'] * (1 + 80 / 10000) \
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
                up = e is not None and sm > e
                fresh60 = (r60 is not None and r60 > 0 and (seq == 0 or R60[s][seq - 1] is None or R60[s][seq - 1] <= 0))
                ride_ok = (r60 is not None and r60 > 0 and up and (not entered[s] or fresh60))
                scalp_ok = (p['scalp_on'] and not up and r30 is not None and r30 > 30 / 10000
                            and (seq == 0 or R30[s][seq - 1] is None or R30[s][seq - 1] <= 30 / 10000))
                if ride_ok:
                    entered[s] = True
                    amt = min(eq * p['tranche'] // 10000,
                              cash - sum(o.get('notional', 0) for o in orders if o['side'] == 'buy'),
                              eq * 5000 // 10000)
                    if amt >= MIN_NOTIONAL:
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
    res = []
    for L in (60, 120):
        for tranche in (2000, 2500):
            for scalp_on in (False, True):
                p = dict(L=L, tranche=tranche, scalp_on=scalp_on)
                r = backtest4(p)
                res.append((r['pnl'], p, r))
    res.sort(key=lambda x: -x[0])
    for pnl, p, r in res:
        print(f"PnL {pnl:+7.2f} H1 {r['pnl_h1']:+7.2f} H2 {r['pnl_h2']:+7.2f} tr {r['trades']:3d} "
              f"(H1 {r['th1']:2d} H2 {r['th2']:2d}) dd {r['maxdd']*100:4.2f}% fees ${r['fees']:5.2f} rej {r['rejected']} | "
              f"L={p['L']} tranche={p['tranche']} scalp={p['scalp_on']}")
