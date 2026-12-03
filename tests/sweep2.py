#!/usr/bin/env python3
"""Sweep 2: 'one big ride' family — enter early on hourly momentum, ride with a
trailing stop, pyramid in tranches; plus optional re-entry after exit.
Reuses sim.py fill math. Entry modes:
  early  : r60 > 0 and price > EMA(120), any bar (not just fresh cross)
  fresh  : r60 freshly crosses above T
  fixed  : buy at a fixed bar (sanity / upper bound only — NOT causal-safe as a
           rule; used only to size the opportunity, never shipped)
Exit: trail W bp below peak smoothed close, hard stop S, max-hold H bars.
Tranche plan: first tranche F% of equity, up to A adds of F% when price rises
G bp above avg cost and trend still on. Re-entry allowed after a full exit
if entry signal still true (reenter=True) or not (False).
"""
import sys
sys.path.insert(0, __file__.rsplit('/', 1)[0])
from sim import load_bars, Pool, value, BPS, FEE_BPS, SLIP_BPS, START_CASH, MIN_NOTIONAL
from sweep import CLOSES, SM, EMA120, EMA12, EMA48, BARS, SYMS, N

def backtest2(p):
    r60 = {}
    for s in SYMS:
        sm = SM[s]
        r60[s] = [None if i < 60 else sm[i] / sm[i - 60] - 1 for i in range(N)]
    cash = START_CASH
    pos = {}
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
                                       'entry_bar': seq, 'adds': 0})
                q['qty'] += qty
                q['cost'] += spend
                q['avg'] = q['cost'] / q['qty'] * 100  # USDC (cost micro-USDC / raw qty -> x1e9 price units /1e7)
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

    entered = {s: False for s in SYMS}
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
        for s in SYMS:
            h = pos.get(s)
            if h is None:
                continue
            sm = SM[s][seq]
            do_exit = False
            if seq - h['entry_bar'] >= p['hold']:
                do_exit = True
            elif sm <= h['avg'] * (1 - p['stop'] / 10000):
                do_exit = True
            elif h['peak'] is not None and sm <= h['peak'] * (1 - p['trail'] / 10000):
                do_exit = True
            elif p['xdown'] and EMA12[s][seq] is not None and EMA48[s][seq] is not None and \
                    EMA12[s][seq - 1] is not None and EMA48[s][seq - 1] is not None and \
                    EMA12[s][seq - 1] >= EMA48[s][seq - 1] and EMA12[s][seq] < EMA48[s][seq]:
                do_exit = True
            if do_exit:
                orders.append({'side': 'sell', 'symbol': s, 'qty': h['qty']})
        if seq < N - 120 and filled < 40:
            for s in SYMS:
                sm = SM[s][seq]
                r = r60[s][seq]
                h = pos.get(s)
                if h is not None:
                    if h['adds'] < p['adds'] and sm >= h['avg'] * (1 + p['add_trig'] / 10000) \
                            and r is not None and r > 0 and EMA120[s][seq] is not None and sm > EMA120[s][seq]:
                        orders.append({'side': 'buy', 'symbol': s, 'notional': 0, 'add': True})
                    continue
                if len(pos) + sum(1 for o in orders if o['side'] == 'buy') >= 4:
                    continue
                if p['mode'] == 'fixed':
                    go = (seq == p['fixed_bar'])
                elif p['mode'] == 'early':
                    go = (r is not None and r > 0 and EMA120[s][seq] is not None and sm > EMA120[s][seq]
                          and (p['reenter'] or not entered[s]))
                else:  # fresh
                    go = (r is not None and r > p['T'] / 10000
                          and (seq == 0 or (r60[s][seq - 1] is not None and r60[s][seq - 1] <= p['T'] / 10000))
                          and EMA120[s][seq] is not None and sm > EMA120[s][seq])
                if go:
                    entered[s] = True
                    orders.append({'side': 'buy', 'symbol': s, 'notional': 0, 'add': False})
        # size buys
        staged = []
        spend = 0
        for o in orders:
            if o['side'] == 'buy':
                s = o['symbol']
                h = pos.get(s)
                tranche = eq * p['tranche'] // 10000
                room = eq * 5000 // 10000 - value(h['qty'] if h else 0, BARS[s][seq]['c'])
                amt = min(tranche, cash - spend, room)
                if amt < MIN_NOTIONAL:
                    rejected += 1
                    continue
                spend += amt
                o['notional'] = int(amt)
                if o.get('add') and h is not None:
                    h['adds'] += 1
                staged.append((o, seq, BARS[o['symbol']][seq]['c']))
            else:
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
    for mode in ('early', 'fresh'):
        for T in (0, 60, 100):
            for trail in (75, 100, 150, 250):
                for tranche in (1200, 2500):
                    for adds in (0, 1, 3):
                        for reenter in (False, True):
                            for xdown in (False, True):
                                p = dict(mode=mode, T=T, trail=trail, stop=400, hold=1440,
                                         tranche=tranche, adds=adds, add_trig=80, reenter=reenter,
                                         xdown=xdown, fixed_bar=120)
                                r = backtest2(p)
                                res.append((r['pnl'], p, r))
    res.sort(key=lambda x: -x[0])
    for pnl, p, r in res[:20]:
        print(f"PnL {pnl:+7.2f} H1 {r['pnl_h1']:+7.2f} H2 {r['pnl_h2']:+7.2f} tr {r['trades']:3d} "
              f"(H1 {r['th1']:2d} H2 {r['th2']:2d}) dd {r['maxdd']*100:4.2f}% fees ${r['fees']:5.2f} | "
              f"{p['mode']} T={p['T']} trail={p['trail']} tr={p['tranche']} adds={p['adds']} re={p['reenter']} xd={p['xdown']}")
