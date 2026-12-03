#!/usr/bin/env python3
"""Scenario tests for the repaired risk branches (critique R2 finding #2).

Drives main.ts as a subprocess over NDJSON with SYNTHETIC bars (not the kit
dataset), reusing tests/sim.py's exact integer fill math (Pool, buy_fill,
sell_fill, value). Each scenario asserts one repaired behaviour directly:

  1. stage-0 hard stop sells the WHOLE position (not half).
  2. a direct second-trail breach sells the WHOLE position.
  3. a rejected full exit stays queued and is re-sent after price recovers.
  4. a sequence gap followed by sub-stop prices exits on the FIRST returning bar.
  5. high-water-mark shrink halves tranches; restoration restores full size.
  6. the 40-fill budget: no buy fills after the 40th fill; sells still go out.

Usage: python3 tests/test_scenarios.py
Exits nonzero on any failure.
"""
import json
import subprocess
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sim import Pool, buy_fill, sell_fill, value, MINTS, BPS, FEE_BPS, SLIP_BPS

SYMBOLS = ["NVDAX", "QQQX", "SPYX", "TSLAX"]
PX = 10 ** 7            # price units per $1
START_CASH = 1_000_000_000
DEPTH = ["738529373368"]  # single-hop depth, like the real bars
FIRST_CLOSE = 1_700_000_000_000


def px(dollars):
    return int(round(dollars * PX))


class Driver:
    """Minimal bars-replay harness for synthetic bars."""

    def __init__(self, bot_dir):
        self.proc = subprocess.Popen(
            ["node", "main.ts"], cwd=bot_dir, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
        self.seq = -1
        self.cash = START_CASH
        self.pos = {}   # sym -> {"qty": int, "cost": int}
        self.last_closes = {s: px(100.0) for s in SYMBOLS}
        self.pending = []  # (order, decided_seq, decided_close)
        self.fills = []    # all fills, in order
        self.replies = []  # (seq, orders)
        self.equity_peak = START_CASH
        hello = {"type": "hello", "protocol": "agent-fun/bars-replay/v1",
                 "seed": "17909255225455412382",
                 "symbols": [{"symbol": s, "mint": MINTS[s],
                              "price_scale": 7, "qty_scale": 8} for s in SYMBOLS],
                 "capital": {"quote": "USDC", "quote_scale": 6,
                             "quote_units": str(START_CASH)},
                 "bar_interval": "1m", "first_close_ms": FIRST_CLOSE,
                 "caps": {"max_open_positions": 10, "max_orders_per_bar": 16,
                          "max_weight_bps": 5000, "shorts": False, "leverage": False},
                 "fees": {"fee_bps": FEE_BPS, "slippage_bps": SLIP_BPS,
                          "min_notional_quote_units": str(1_000_000)},
                 "latency_bars": 1}
        self._send(hello)

    def _send(self, msg):
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def _recv(self):
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError("bot exited early; stderr: " + self.proc.stderr.read()[-2000:])
        return json.loads(line)

    def step(self, closes, opens=None, skip=()):
        """Advance one bar. closes/opens: {sym: price_units}. skip: symbols
        absent from this batch's bars (a missing bar, not a seq jump — the
        SDK enforces consecutive seq, so a gap can only arrive this way)."""
        self.seq += 1
        opens = opens or closes
        t = FIRST_CLOSE + self.seq * 60000
        for s, c in closes.items():
            self.last_closes[s] = c
        # resolve pending orders at this bar's open
        fills = []
        pools = {}
        for order, dseq, dclose in self.pending:
            sym = order["symbol"]
            op = opens[sym]
            if sym not in pools:
                pools[sym] = Pool.of([int(x) for x in DEPTH])
            if order["side"] == "buy":
                notional = int(order["notional_quote_units"])
                price, spend, fee, qty, after = buy_fill(notional, op, [int(x) for x in DEPTH])
                # NOTE: buy_fill builds a fresh pool per call; for scenario
                # purposes (one order per symbol per bar) this matches.
                pools[sym] = after
                if price * BPS > dclose * (BPS + int(order["max_slippage_bps"])):
                    fills.append({**order, "status": "rejected", "reason": "max_slippage",
                                  "decided_bar": dseq, "fill_bar": self.seq})
                    continue
                if qty == 0:
                    fills.append({**order, "status": "rejected", "reason": "zero_amount",
                                  "decided_bar": dseq, "fill_bar": self.seq})
                    continue
                self.cash -= notional
                p = self.pos.setdefault(sym, {"qty": 0, "cost": 0})
                p["qty"] += qty
                p["cost"] += notional  # harness books full notional into cost
                fills.append({**order, "status": "filled", "reason": None,
                              "decided_bar": dseq, "fill_bar": self.seq,
                              "price": price, "qty": qty, "notional": notional,
                              "fee": notional - spend})
            else:
                qty = int(order["qty"])
                held = self.pos.get(sym, {"qty": 0, "cost": 0})
                if qty > held["qty"]:
                    fills.append({**order, "status": "rejected", "reason": "insufficient_position",
                                  "decided_bar": dseq, "fill_bar": self.seq})
                    continue
                val = value(qty, op)
                (num, den), after = pools[sym].sell(val)
                pools[sym] = after
                slipped = op * (BPS - SLIP_BPS) * den // (BPS * num)
                price = max(1, slipped)
                if price * BPS < dclose * (BPS - int(order["max_slippage_bps"])):
                    fills.append({**order, "status": "rejected", "reason": "max_slippage",
                                  "decided_bar": dseq, "fill_bar": self.seq})
                    continue
                gross = value(qty, price)
                proceeds = gross * (BPS - FEE_BPS) // BPS
                self.cash += proceeds
                held["cost"] -= held["cost"] * qty // held["qty"] if held["qty"] else 0
                held["qty"] -= qty
                if held["qty"] == 0:
                    del self.pos[sym]
                fills.append({**order, "status": "filled", "reason": None,
                              "decided_bar": dseq, "fill_bar": self.seq,
                              "price": price, "qty": qty, "notional": gross,
                              "fee": gross - proceeds})
        self.fills.extend(fills)
        self.pending = []
        # account snapshot (missing symbols valued at their last close)
        positions = [{"symbol": s, "qty": str(p["qty"]),
                      "cost_quote_units": str(p["cost"])} for s, p in self.pos.items()]
        equity = self.cash + sum(value(p["qty"], self.last_closes[s]) for s, p in self.pos.items())
        self.equity_peak = max(self.equity_peak, equity)
        batch = {"type": "batch", "seq": self.seq, "t": t,
                 "bars": [{"symbol": s, "t": t, "o": str(opens[s]), "h": str(max(opens[s], closes[s])),
                           "l": str(min(opens[s], closes[s])), "c": str(closes[s]), "v": "0",
                           "o_depth": DEPTH, "c_depth": DEPTH} for s in SYMBOLS if s not in skip],
                 "fills": [{"client_id": f.get("client_id", "?"), "symbol": f["symbol"],
                            "side": f["side"], "status": f["status"], "reason": f["reason"],
                            "decided_bar": f["decided_bar"], "fill_bar": f["fill_bar"],
                            "price": str(f.get("price", 0)), "qty": str(f.get("qty", 0)),
                            "notional_quote_units": str(f.get("notional", 0)),
                            "fee_quote_units": str(f.get("fee", 0))} for f in fills],
                 "account": {"cash_quote_units": str(self.cash), "positions": positions,
                             "equity_quote_units": str(equity)}}
        self._send(batch)
        reply = self._recv()
        assert reply["type"] == "reply" and reply["seq"] == self.seq, f"bad reply {reply}"
        orders = reply.get("orders", [])
        self.replies.append((self.seq, orders))
        for o in orders:
            self.pending.append((o, self.seq, closes[o["symbol"]]))
        return orders

    def equity_now(self):
        return self.cash + sum(value(p["qty"], self.last_closes[s])
                               for s, p in self.pos.items())

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=10)
        except Exception:
            self.proc.kill()


def flat(closes, n, driver):
    for _ in range(n):
        driver.step(closes)


def rise(driver, sym, start, step_bp, n):
    """Rise one symbol step_bp per bar for n bars; others hold their last close.
    Returns last close. (Others must NOT reset to $100: that would be a crash.)"""
    c = start
    for _ in range(n):
        c *= (1 + step_bp / 10000)
        closes = {s: driver.last_closes[s] for s in SYMBOLS}
        closes[sym] = px(c)
        driver.step(closes)
    return c


def filled(drv, sym=None, side=None):
    return [f for f in drv.fills if f["status"] == "filled"
            and (sym is None or f["symbol"] == sym)
            and (side is None or f["side"] == side)]


def run_scenario(name, fn):
    bot_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    drv = Driver(bot_dir)
    try:
        fn(drv)
        print(f"PASS {name}")
        return True
    except AssertionError as e:
        print(f"FAIL {name}: {e}")
        return False
    finally:
        drv.close()


# ---------------------------------------------------------------- scenarios

def s_hard_stop_full_sell(drv):
    # flat 130 bars, then NVDAX rises +30bp/bar for 25 bars -> entry + adds
    flat({s: px(100.0) for s in SYMBOLS}, 130, drv)
    rise(drv, "NVDAX", 100.0, 30, 25)
    buys = filled(drv, "NVDAX", "buy")
    assert len(buys) >= 1, f"no entry filled, fills={drv.fills}"
    held = drv.pos["NVDAX"]["qty"]
    assert held > 0, "no NVDAX position"
    # crash one bar to $95: raw close 95 vs avg ~101 -> -6% < -4% stop
    drv.step({s: px(100.0) for s in SYMBOLS} | {"NVDAX": px(95.0)})
    # the reply to the crash bar must carry a FULL sell of the whole position
    seq, orders = drv.replies[-1]
    sells = [o for o in orders if o["side"] == "sell" and o["symbol"] == "NVDAX"]
    assert len(sells) == 1, f"expected 1 NVDAX sell, got {sells}"
    assert int(sells[0]["qty"]) == held, \
        f"hard stop sold {sells[0]['qty']} of {held} held (must be FULL)"
    # next bar: the sell fills, position closes, no further NVDAX sell
    drv.step({s: px(100.0) for s in SYMBOLS} | {"NVDAX": px(95.0)})
    assert "NVDAX" not in drv.pos, "NVDAX position should be closed"
    assert len(filled(drv, "NVDAX", "sell")) == 1, "exactly one NVDAX sell fill expected"


def s_trail2_full_sell(drv):
    flat({s: px(100.0) for s in SYMBOLS}, 130, drv)
    peak = rise(drv, "NVDAX", 100.0, 30, 25)  # ~107.8
    held = drv.pos["NVDAX"]["qty"]
    assert held > 0, "no NVDAX position"
    # drop to $103 for 3 bars: median falls to 103, peak ~107.8, 150bp line ~106.2
    for _ in range(3):
        drv.step({s: px(100.0) for s in SYMBOLS} | {"NVDAX": px(103.0)})
    seq, orders = drv.replies[-1]
    sells = [o for o in orders if o["side"] == "sell" and o["symbol"] == "NVDAX"]
    assert len(sells) == 1, f"expected 1 NVDAX sell, got {sells}"
    assert int(sells[0]["qty"]) == held, \
        f"trail-2 breach sold {sells[0]['qty']} of {held} held (must be FULL, not half)"


def s_rejected_full_exit_retry(drv):
    flat({s: px(100.0) for s in SYMBOLS}, 130, drv)
    rise(drv, "NVDAX", 100.0, 30, 25)
    held = drv.pos["NVDAX"]["qty"]
    assert held > 0, "no NVDAX position"
    # crash bar: close 95 -> full sell decided (decision close 95)
    drv.step({s: px(100.0) for s in SYMBOLS} | {"NVDAX": px(95.0)})
    sells = [o for o in drv.replies[-1][1] if o["side"] == "sell" and o["symbol"] == "NVDAX"]
    assert len(sells) == 1 and int(sells[0]["qty"]) == held, "expected full sell on crash bar"
    # next bar opens at 92 (gap down >100bp below decision close 95) -> fill REJECTED,
    # and the close recovers to 98 (above the ~96.96 stop line)
    orders = drv.step({s: px(100.0) for s in SYMBOLS} | {"NVDAX": px(98.0)},
                      opens={s: px(100.0) for s in SYMBOLS} | {"NVDAX": px(92.0)})
    rej = [f for f in drv.fills if f["status"] == "rejected" and f["symbol"] == "NVDAX"]
    assert len(rej) == 1 and rej[0]["reason"] == "max_slippage", f"expected 1 rejected sell, got {rej}"
    # despite the recovery above the stop, the full exit must be re-sent (exitQueued)
    sells = [o for o in orders if o["side"] == "sell" and o["symbol"] == "NVDAX"]
    assert len(sells) == 1, f"expected re-sent full sell after recovery, got {sells}"
    assert int(sells[0]["qty"]) == held, "re-sent sell must be the full position"


def s_gap_substop_immediate_exit(drv):
    flat({s: px(100.0) for s in SYMBOLS}, 130, drv)
    rise(drv, "NVDAX", 100.0, 30, 25)
    held = drv.pos["NVDAX"]["qty"]
    assert held > 0, "no NVDAX position"
    # NVDAX's bar goes missing for 5 batches (seq stays consecutive — the SDK
    # enforces that; a gap can only arrive as a missing bar), then returns at
    # $90, below the ~96.96 stop. The bot must exit on the FIRST returning
    # bar, not after the median rebuilds (raw-close emergency path).
    for _ in range(5):
        drv.step({s: px(100.0) for s in SYMBOLS}, skip=("NVDAX",))
    orders = drv.step({s: px(100.0) for s in SYMBOLS} | {"NVDAX": px(90.0)})
    sells = [o for o in orders if o["side"] == "sell" and o["symbol"] == "NVDAX"]
    assert len(sells) == 1, f"expected immediate sell on first post-gap bar, got {sells}"
    assert int(sells[0]["qty"]) == held, "post-gap exit must be the full position"


def s_hwm_shrink_restore(drv):
    flat({s: px(100.0) for s in SYMBOLS}, 130, drv)
    # NVDAX and QQQX ride up (+30bp x 25 bars each): entry + 2 adds each,
    # ~$375 positions. SPYX/TSLAX stay flat (never enter).
    rise(drv, "NVDAX", 100.0, 30, 25)
    rise(drv, "QQQX", 100.0, 30, 25)
    assert len(drv.pos) == 2, f"expected 2 positions, got {list(drv.pos)}"
    peak = drv.equity_peak
    assert peak > START_CASH, "peak equity should exceed start after the rises"
    # NVDAX crashes -15% in one bar: hard stop fires, equity falls under 97% of peak
    crash_close = drv.last_closes["NVDAX"] * 0.85
    closes = {s: drv.last_closes[s] for s in SYMBOLS}
    closes["NVDAX"] = int(crash_close)
    drv.step(closes)
    sells = [o for o in drv.replies[-1][1] if o["side"] == "sell" and o["symbol"] == "NVDAX"]
    assert len(sells) == 1 and int(sells[0]["qty"]) == drv.pos["NVDAX"]["qty"], \
        "expected full NVDAX sell on crash"
    drv.step(closes)  # fill lands, position closes
    assert "NVDAX" not in drv.pos, "NVDAX should be closed after the crash"
    eq = drv.equity_now()
    assert eq * 10000 < peak * 9700, \
        f"equity ${eq/1e6:.2f} not below 97% of peak ${peak/1e6:.2f} — shrink not triggered"
    # NVDAX rallies back above its old 60-bar high: the re-entry buy must be
    # a SHRUNK tranche (~6.25% of equity, ~$60, not ~$125). The rally is
    # +30bp/bar (a +120bp/bar rally would trip the 100bp slippage cap and
    # every re-entry would be correctly rejected instead of filling).
    start = drv.last_closes["NVDAX"] / PX
    rise(drv, "NVDAX", start, 30, 60)
    reentries = [f for f in drv.fills if f["status"] == "filled" and f["side"] == "buy"
                 and f["symbol"] == "NVDAX" and f["fill_bar"] > 180]
    assert reentries, "no NVDAX re-entry buy after the crash"
    for f in reentries:
        assert f["notional"] < 80_000_000, \
            f"re-entry buy ${f['notional']/1e6:.2f} not shrunk (expect ~$60)"
    # QQQX keeps riding +30bp x 40 bars: equity recovers above 98% of peak
    rise(drv, "QQQX", drv.last_closes["QQQX"] / PX, 30, 40)
    eq2 = drv.equity_now()
    assert eq2 * 10000 > peak * 9800, \
        f"equity ${eq2/1e6:.2f} did not recover above 98% of peak ${peak/1e6:.2f}"
    # SPYX now rises for the first time: its entry must be a FULL tranche (~$125)
    n_before = len([f for f in drv.fills if f["status"] == "filled" and f["side"] == "buy"])
    rise(drv, "SPYX", 100.0, 30, 15)
    entries = [f for f in drv.fills if f["status"] == "filled" and f["side"] == "buy"
               and f["symbol"] == "SPYX"]
    assert entries, "no SPYX entry after the recovery"
    for f in entries:
        assert f["notional"] > 100_000_000, \
            f"SPYX entry ${f['notional']/1e6:.2f} still shrunk after restore (expect ~$125)"
    assert len([f for f in drv.fills if f["status"] == "filled" and f["side"] == "buy"]) > n_before


def s_budget_boundary(drv):
    # Random-walk series (seeded) with enough volatility to make the bot want
    # far more than 40 fills in 1440 bars. Buys must stop once the 40-fill
    # budget (with reserved exits) is exhausted; sells must still go out after.
    import random
    rng = random.Random(20261202)
    closes = {s: 100.0 for s in SYMBOLS}
    for _ in range(1440):
        for s in SYMBOLS:
            closes[s] *= 1 + rng.gauss(0.001, 0.008)
        drv.step({s: px(c) for s, c in closes.items()})
        if drv.seq >= 1439:
            break
    buy_fills = [f for f in drv.fills if f["status"] == "filled" and f["side"] == "buy"]
    sell_fills = [f for f in drv.fills if f["status"] == "filled" and f["side"] == "sell"]
    n_filled = len([f for f in drv.fills if f["status"] == "filled"])
    print(f"  (budget run: {len(buy_fills)} buys, {len(sell_fills)} sells, {n_filled} fills total)")
    assert buy_fills and sell_fills, "expected both buys and sells in the many-leg run"
    # (a) The budget invariant: the fills made, plus every staged exit still
    # owed, never exceed 40 — so TOTAL fills over the run are <= 40. The
    # reserve means the 40th fill is always an exit, never a buy that strands
    # an open position without its exits.
    assert n_filled <= 40, f"{n_filled} fills > 40 (budget violated)"
    # (b) Exits are never throttled, buys are: the sharp bound from budgetOk
    # is that no buy of either kind can be admitted once 39 fills are made
    # (an entry needs filled+3 <= 40, an add filled+2 <= 40 — the minima when
    # nothing else is owed). Sells must still flow at high filled counts.
    filled_so_far = 0
    cutoff = None
    for seq, orders in drv.replies:
        filled_so_far = len([f for f in drv.fills if f["status"] == "filled"
                             and f["fill_bar"] <= seq])
        if filled_so_far >= 39:
            cutoff = seq
            break
    assert cutoff is not None, "run never reached 39 fills; boundary untested"
    later = [(s, o) for s, o in drv.replies if s >= cutoff]
    later_buys = [o for _, os in later for o in os if o["side"] == "buy"]
    assert not later_buys, f"{len(later_buys)} buy orders sent after 39 fills (budget violated)"
    sell_high = [(s, o) for s, o in drv.replies
                 if len([f for f in drv.fills if f["status"] == "filled"
                         and f["fill_bar"] <= s]) >= 37
                 for o in o if o["side"] == "sell"]
    assert sell_high, "no sell orders sent at filled>=37 (exits must never be throttled)"


if __name__ == "__main__":
    ok = True
    ok &= run_scenario("1 hard-stop sells full position", s_hard_stop_full_sell)
    ok &= run_scenario("2 direct trail-2 breach sells full position", s_trail2_full_sell)
    ok &= run_scenario("3 rejected full exit re-sent after recovery", s_rejected_full_exit_retry)
    ok &= run_scenario("4 gap + sub-stop prices exit on first returning bar", s_gap_substop_immediate_exit)
    ok &= run_scenario("5 HWM shrink halves tranches, restore restores full size", s_hwm_shrink_restore)
    ok &= run_scenario("6 40-fill budget boundary", s_budget_boundary)
    print("ALL PASS" if ok else "FAILURES PRESENT")
    sys.exit(0 if ok else 1)
