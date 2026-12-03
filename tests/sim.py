#!/usr/bin/env python3
"""Independent bars-replay simulator for stocks-race-24h-20261202-0400.

Re-implements the kit harness fill math exactly (integer arithmetic, from
harness-src/sim/bars/engine.ts: BarsPool, barsBuyFill, barsSellFill) and drives
the bot as a subprocess over NDJSON, so per-half PnL / trade counts can be
measured independently of grade-local. Cross-check: total net PnL must match
grade-local to the micro-USDC.

Usage: python3 sim.py <bot-dir> [--bars N] [--seed S]
"""
import gzip, json, math, subprocess, sys, os

KIT = os.path.expanduser("~/workspace/makefun-bounty/kits/stocks-race-24h-20261202-0400-kit")
SYMBOLS = ["NVDAX", "QQQX", "SPYX", "TSLAX"]
MINTS = {"NVDAX": "Xsc9qvGR1efVDFGLrVsmkzv3qi45LTBjeUKSPmx9qEh",
         "QQQX": "Xs8S1uUs1zvS2p7iwtsG3b6fkhpvmwz4GYU3gWAmWHZ",
         "SPYX": "XsoCS1TfEyfFhfvj8EtZ528L3CaKBDBRqRapnBbDF2W",
         "TSLAX": "XsDoVfqeBukxuZHWhdvWHBhgEHjGNst4MLodqsJHzoB"}
BPS = 10000
FEE_BPS = 10
SLIP_BPS = 5
QUOTE_SCALE = 6
PRICE_SCALE = 7
QTY_SCALE = 8
START_CASH = 1_000_000_000  # micro-USDC
MIN_NOTIONAL = 1_000_000
MAX_WEIGHT_BPS = 5000
MAX_POSITIONS = 10
MAX_ORDERS = 16


def value(qty, price):
    return qty * price * 10**QUOTE_SCALE // 10**(QTY_SCALE + PRICE_SCALE)


class Pool:
    """Exact port of BarsPool (single-hop pools here)."""

    def __init__(self, yn, yd, kn, kd):
        self.yn, self.yd, self.kn, self.kd = yn, yd, kn, kd
        self.unit = 10**6

    @staticmethod
    def of(depth):
        d = [x * 10**QUOTE_SCALE for x in depth]
        prod = math.prod(d)
        s = sum(math.prod(d[:i] + d[i+1:]) for i in range(len(d)))
        g = math.gcd(prod, s)
        yn, yd = prod // g, s // g
        return Pool(yn, yd, yn * yn, yd * yd)

    def buy(self, spend):
        yn2 = self.yn + spend * self.unit * self.yd
        num = self.yn * yn2 * self.kd
        den = self.yd * self.yd * self.kn
        return (num, den), Pool(yn2, self.yd, self.kn, self.kd)

    def sell(self, val):
        t = self.kn * self.yd + val * self.unit * self.yn * self.kd
        num = t * self.yd
        den = self.kd * self.yn * self.yn
        return (num, den), Pool(self.kn * self.yn, t, self.kn, self.kd)


def buy_fill(notional, open_px, depth):
    spend = notional * (BPS - FEE_BPS) // BPS
    (num, den), after = Pool.of(depth).buy(spend)
    price = open_px * (BPS + SLIP_BPS) * num // (BPS * den)
    qty = spend * 10**(QTY_SCALE + PRICE_SCALE) // (price * 10**QUOTE_SCALE) if price > 0 else 0
    return price, spend, notional - spend, qty, after


def sell_fill(qty, open_px, depth):
    (num, den), after = Pool.of(depth).sell(value(qty, open_px))
    slipped = open_px * (BPS - SLIP_BPS) * den // (BPS * num)
    price = max(1, slipped)
    gross = value(qty, price)
    proceeds = gross * (BPS - FEE_BPS) // BPS
    return price, gross, gross - proceeds, proceeds, after


def load_bars():
    bars = {}
    for s in SYMBOLS:
        rows = []
        with gzip.open(f"{KIT}/dataset/bars/{s}.ndjson.gz", "rt") as f:
            for line in f:
                d = json.loads(line)
                rows.append({"symbol": s, "t": d["t"], "o": int(d["o"]), "h": int(d["h"]),
                             "l": int(d["l"]), "c": int(d["c"]), "v": d.get("v"),
                             "o_depth": [int(x) for x in d["o_depth"]],
                             "c_depth": [int(x) for x in d["c_depth"]]})
        bars[s] = rows
    return bars


def run(bot_dir, max_bars=1440, seed="17909255225455412382", collect_replies=False):
    bars = load_bars()
    n = min(max_bars, len(bars["NVDAX"]))
    first_close = bars["NVDAX"][0]["t"]
    hello = {"type": "hello", "protocol": "agent-fun/bars-replay/v1", "seed": seed,
             "symbols": [{"symbol": s, "mint": MINTS[s], "price_scale": PRICE_SCALE, "qty_scale": QTY_SCALE} for s in SYMBOLS],
             "capital": {"quote": "USDC", "quote_scale": QUOTE_SCALE, "quote_units": str(START_CASH)},
             "bar_interval": "1m", "first_close_ms": first_close,
             "caps": {"max_open_positions": MAX_POSITIONS, "max_orders_per_bar": MAX_ORDERS,
                      "max_weight_bps": MAX_WEIGHT_BPS, "shorts": False, "leverage": False},
             "fees": {"fee_bps": FEE_BPS, "slippage_bps": SLIP_BPS, "min_notional_quote_units": str(MIN_NOTIONAL)},
             "latency_bars": 1}
    proc = subprocess.Popen(["node", "main.ts"], cwd=bot_dir, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
    replies = []

    def send(msg):
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()

    def recv():
        line = proc.stdout.readline()
        if not line:
            raise RuntimeError("bot exited early; stderr: " + proc.stderr.read()[-2000:])
        replies.append(line)
        return json.loads(line)

    send(hello)
    cash = START_CASH
    pos = {}  # symbol -> {"qty": int, "cost": int}
    pending = []  # orders decided on previous batch: (order, decided_seq, decided_close)
    latest_close = {}
    fills_log = []
    equity_curve = []
    rejected = []
    trades_h1 = trades_h2 = 0
    fees_total = 0
    mid_equity = None

    for seq in range(n):
        t = first_close + seq * 60000
        batch_bars = [bars[s][seq] for s in SYMBOLS]
        # resolve pending orders at this bar's open
        fills = []
        pools = {}
        for order, dseq, dclose in pending:
            sym = order["symbol"]
            bar = bars[sym][seq]
            op, o_depth = bar["o"], bar["o_depth"]
            if sym not in pools:
                pools[sym] = Pool.of(o_depth)
            # NOTE: pool state must advance per fill at same open; approximate with fresh pool
            # per fill using the shared Pool object per symbol (carry `after`).
            if order["side"] == "buy":
                notional = int(order["notional_quote_units"])
                spend = notional * (BPS - FEE_BPS) // BPS
                (num, den), after = pools[sym].buy(spend)
                pools[sym] = after
                price = op * (BPS + SLIP_BPS) * num // (BPS * den)
                # max_slippage vs decision close
                if price * BPS > dclose * (BPS + int(order["max_slippage_bps"])):
                    fills.append({**order, "status": "rejected", "reason": "max_slippage", "decided_bar": dseq, "fill_bar": seq})
                    continue
                qty = spend * 10**(QTY_SCALE + PRICE_SCALE) // (price * 10**QUOTE_SCALE) if price > 0 else 0
                if qty == 0:
                    fills.append({**order, "status": "rejected", "reason": "zero_amount", "decided_bar": dseq, "fill_bar": seq})
                    continue
                cash -= notional
                fees_total += notional - spend
                p = pos.setdefault(sym, {"qty": 0, "cost": 0})
                p["qty"] += qty
                # Harness books the FULL notional (fee included) into cost
                # (engine.ts resolve: s.cost += p.amount); the bot reads
                # cost_quote_units for avg cost, so this must match.
                p["cost"] += notional
                fills.append({**order, "status": "filled", "reason": None, "decided_bar": dseq, "fill_bar": seq,
                              "price": price, "qty": qty, "notional": notional, "fee": notional - spend})
                if seq < 720:
                    trades_h1 += 1
                else:
                    trades_h2 += 1
            else:
                qty = int(order["qty"])
                held = pos.get(sym, {"qty": 0, "cost": 0})
                if qty > held["qty"]:
                    fills.append({**order, "status": "rejected", "reason": "insufficient_position", "decided_bar": dseq, "fill_bar": seq})
                    continue
                val = value(qty, op)
                (num, den), after = pools[sym].sell(val)
                pools[sym] = after
                slipped = op * (BPS - SLIP_BPS) * den // (BPS * num)
                price = max(1, slipped)
                if price * BPS < dclose * (BPS - int(order["max_slippage_bps"])):
                    fills.append({**order, "status": "rejected", "reason": "max_slippage", "decided_bar": dseq, "fill_bar": seq})
                    continue
                gross = value(qty, price)
                proceeds = gross * (BPS - FEE_BPS) // BPS
                cash += proceeds
                fees_total += gross - proceeds
                # reduce cost pro-rata
                held["cost"] -= held["cost"] * qty // held["qty"] if held["qty"] else 0
                held["qty"] -= qty
                if held["qty"] == 0:
                    del pos[sym]
                fills.append({**order, "status": "filled", "reason": None, "decided_bar": dseq, "fill_bar": seq,
                              "price": price, "qty": qty, "notional": gross, "fee": gross - proceeds})
                if seq < 720:
                    trades_h1 += 1
                else:
                    trades_h2 += 1
        fills_log.extend(fills)
        for f in fills:
            if f["status"] == "rejected":
                rejected.append(f)
        # account snapshot
        positions = [{"symbol": s, "qty": str(p["qty"]), "cost_quote_units": str(p["cost"])} for s, p in pos.items()]
        equity = cash + sum(value(p["qty"], bars[s][seq]["c"]) for s, p in pos.items())
        equity_curve.append(equity)
        if seq == 719:
            mid_equity = equity
        for b in batch_bars:
            latest_close[b["symbol"]] = b["c"]
        batch = {"type": "batch", "seq": seq, "t": t,
                 "bars": [{**b, "o": str(b["o"]), "h": str(b["h"]), "l": str(b["l"]), "c": str(b["c"]),
                           "v": b["v"], "o_depth": [str(x) for x in b["o_depth"]],
                           "c_depth": [str(x) for x in b["c_depth"]]} for b in batch_bars],
                 "fills": [{"client_id": f.get("client_id", "?"), "symbol": f["symbol"], "side": f["side"],
                            "status": f["status"], "reason": f["reason"], "decided_bar": f["decided_bar"],
                            "fill_bar": f["fill_bar"], "price": str(f.get("price", 0)), "qty": str(f.get("qty", 0)),
                            "notional_quote_units": str(f.get("notional", 0)), "fee_quote_units": str(f.get("fee", 0))}
                           for f in fills],
                 "account": {"cash_quote_units": str(cash), "positions": positions, "equity_quote_units": str(equity)}}
        send(batch)
        reply = recv()
        assert reply["type"] == "reply" and reply["seq"] == seq, f"bad reply seq {reply}"
        orders = reply.get("orders", [])
        if len(orders) > MAX_ORDERS:
            raise RuntimeError(f"too many orders: {len(orders)}")
        # decision-time checks
        new_pending = []
        buy_spend = 0
        open_syms = set(pos.keys())
        for i, o in enumerate(orders):
            sym = o["symbol"]
            if seq == n - 1:
                rejected.append({**o, "status": "rejected", "reason": "after_end", "decided_bar": seq, "fill_bar": seq + 1})
                continue
            if o["side"] == "buy":
                notional = int(o["notional_quote_units"])
                if notional < MIN_NOTIONAL:
                    rejected.append({**o, "status": "rejected", "reason": "below_min_notional", "decided_bar": seq, "fill_bar": seq + 1})
                    continue
                if buy_spend + notional > cash:
                    rejected.append({**o, "status": "rejected", "reason": "insufficient_cash", "decided_bar": seq, "fill_bar": seq + 1})
                    continue
                if sym not in open_syms and len(open_syms) >= MAX_POSITIONS:
                    rejected.append({**o, "status": "rejected", "reason": "max_open_positions", "decided_bar": seq, "fill_bar": seq + 1})
                    continue
                cur_val = value(pos.get(sym, {"qty": 0})["qty"], latest_close[sym])
                if cur_val + notional > equity * MAX_WEIGHT_BPS // BPS:
                    rejected.append({**o, "status": "rejected", "reason": "max_weight", "decided_bar": seq, "fill_bar": seq + 1})
                    continue
                buy_spend += notional
                open_syms.add(sym)
                new_pending.append((o, seq, latest_close[sym]))
            else:
                qty = int(o["qty"])
                held = pos.get(sym, {"qty": 0})
                if qty > held["qty"]:
                    rejected.append({**o, "status": "rejected", "reason": "insufficient_position", "decided_bar": seq, "fill_bar": seq + 1})
                    continue
                if qty < held["qty"] and value(qty, latest_close[sym]) < MIN_NOTIONAL:
                    rejected.append({**o, "status": "rejected", "reason": "below_min_notional", "decided_bar": seq, "fill_bar": seq + 1})
                    continue
                new_pending.append((o, seq, latest_close[sym]))
        pending = new_pending
    # flatten at end: sell all at last close vs c_depth
    flat_fees = 0
    for sym, p in list(pos.items()):
        bar = bars[sym][n - 1]
        price, gross, fee, proceeds, _ = sell_fill(p["qty"], bar["c"], bar["c_depth"])
        cash += proceeds
        flat_fees += fee
    fees_total += flat_fees
    # The harness marks one final equity point AFTER the flatten (its equity
    # curve has seq == batches); the flatten cost deepens the final trough,
    # so the post-flatten cash belongs in the curve for maxDD parity.
    equity_curve.append(cash)
    proc.stdin.close()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
    # done message is not sent by this simulator; bot exits on stdin EOF (readline ends -> ProtocolError?)
    peak = max(equity_curve)
    trough_dd = max((peak - e) / START_CASH for e in equity_curve) if equity_curve else 0
    # maxDD properly: peak-to-trough over running peak
    run_peak = START_CASH
    maxdd = 0.0
    for e in equity_curve:
        run_peak = max(run_peak, e)
        maxdd = max(maxdd, (run_peak - e) / run_peak)
    pnl_total = (cash - START_CASH) / 1e6
    pnl_h1 = (mid_equity - START_CASH) / 1e6 if mid_equity else None
    pnl_h2 = (cash - mid_equity) / 1e6 if mid_equity else None
    return {"pnl": pnl_total, "pnl_h1": pnl_h1, "pnl_h2": pnl_h2, "trades": trades_h1 + trades_h2,
            "trades_h1": trades_h1, "trades_h2": trades_h2, "fees": fees_total / 1e6,
            "maxdd": maxdd, "rejected": len(rejected), "reasons": {},
            "replies": replies if collect_replies else None,
            "fills": fills_log, "equity_curve": equity_curve,
            "reject_list": rejected}


if __name__ == "__main__":
    bot_dir = sys.argv[1]
    collect = "--replies" in sys.argv
    r = run(bot_dir, collect_replies=collect)
    print(f"net PnL      : {r['pnl']:+.6f} USDC")
    print(f"PnL half 1   : {r['pnl_h1']:+.6f} USDC (bars 0-719)")
    print(f"PnL half 2   : {r['pnl_h2']:+.6f} USDC (bars 720-1439)")
    print(f"trades       : {r['trades']} (H1 {r['trades_h1']}, H2 {r['trades_h2']})")
    print(f"fees         : {r['fees']:.6f} USDC")
    print(f"maxDD        : {r['maxdd']*100:.3f}%")
    print(f"rejected     : {r['rejected']}")
    from collections import Counter
    print("reject reasons:", dict(Counter((x.get('reason') for x in r['reject_list']))))
    if collect:
        import hashlib
        h = hashlib.sha256("\n".join(r["replies"]).encode()).hexdigest()
        print("replies sha256:", h)
        with open(os.path.join(bot_dir, "..", "sim-replies.txt"), "w") as f:
            f.write("\n".join(r["replies"]))
