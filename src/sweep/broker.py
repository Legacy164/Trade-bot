"""Broker adapters. AlpacaBroker talks to Alpaca PAPER trading only. FakeBroker simulates fills for tests and
--dry-run, and enforces the same rules Alpaca does (no short sales, quantity held by an open order cannot be
sold until that order is cancelled)."""
from __future__ import annotations

import logging
import math
import time

import config as C

log = logging.getLogger("sweepbot")


def _down(x, inc):
    return round(math.floor(x / inc) * inc, 10)


class AlpacaBroker:
    def __init__(self, key, secret):
        if C.PAPER_ONLY is not True:
            raise SystemExit("PAPER_ONLY must be True. This bot is not built for live money.")
        from alpaca.trading.client import TradingClient
        self.c = TradingClient(key, secret, paper=True)
        acct = self.c.get_account()
        if not str(acct.account_number).startswith("PA"):
            raise SystemExit(f"Account {acct.account_number} does not look like a paper account. Stopping.")
        self._assets = {}
        log.info("connected to Alpaca PAPER account %s, equity $%s", acct.account_number, acct.equity)

    def on_bar(self, sym, t, row):
        pass

    def account(self):
        a = self.c.get_account()
        return {"equity": float(a.equity), "buying_power": float(a.non_marginable_buying_power)}

    def asset(self, sym):
        if sym not in self._assets:
            a = self.c.get_asset(sym.replace("/", ""))
            self._assets[sym] = {"min_trade_increment": float(a.min_trade_increment),
                                 "min_order_size": float(a.min_order_size)}
        return self._assets[sym]

    def _wait(self, oid, done=("filled", "canceled", "expired", "rejected"), timeout=15):
        t0 = time.time()
        while True:
            o = self.c.get_order_by_id(oid)
            st = o.status.value if hasattr(o.status, "value") else str(o.status)
            if st in done or time.time() - t0 > timeout:
                return o, st
            time.sleep(0.5)

    def market_order(self, sym, side, qty):
        from alpaca.trading.enums import OrderSide, TimeInForce
        from alpaca.trading.requests import MarketOrderRequest
        o = self.c.submit_order(MarketOrderRequest(symbol=sym, qty=qty, time_in_force=TimeInForce.GTC,
                                                   side=OrderSide.BUY if side == "buy" else OrderSide.SELL))
        o, st = self._wait(o.id)
        if st != "filled":
            if float(o.filled_qty or 0) > 0:
                self.c.cancel_order_by_id(o.id)
            else:
                raise RuntimeError(f"market {side} {sym} not filled: {st}")
        return float(o.filled_qty), float(o.filled_avg_price)

    def protect(self, sym, qty, stop):
        from alpaca.trading.enums import OrderSide, TimeInForce
        from alpaca.trading.requests import StopLimitOrderRequest
        o = self.c.submit_order(StopLimitOrderRequest(
            symbol=sym, qty=qty, side=OrderSide.SELL, time_in_force=TimeInForce.GTC,
            stop_price=_down(stop, 0.01), limit_price=_down(stop * (1 - C.PROTECT_LIMIT_OFFSET), 0.01)))
        return str(o.id)

    def replace_protect(self, sym, oid, qty, stop):
        from alpaca.trading.requests import ReplaceOrderRequest
        o = self.c.replace_order_by_id(oid, ReplaceOrderRequest(
            stop_price=_down(stop, 0.01), limit_price=_down(stop * (1 - C.PROTECT_LIMIT_OFFSET), 0.01)))
        return str(o.id)

    def order(self, oid):
        o = self.c.get_order_by_id(oid)
        st = o.status.value if hasattr(o.status, "value") else str(o.status)
        return {"status": st, "filled_avg_price": float(o.filled_avg_price) if o.filled_avg_price else None}

    def cancel(self, oid):
        try:
            self.c.cancel_order_by_id(oid)
        except Exception as e:                       # already filled or gone
            log.info("cancel %s: %s", oid, e)
        o, st = self._wait(oid, timeout=10)
        return {"status": st, "filled_avg_price": float(o.filled_avg_price) if o.filled_avg_price else None}

    def position_qty(self, sym):
        try:
            return float(self.c.get_open_position(sym.replace("/", "")).qty)
        except Exception:
            return 0.0

    def all_positions(self):
        return {p.symbol: float(p.qty) for p in self.c.get_all_positions()}


class FakeBroker:
    """Paper-of-paper: fills market orders at the last 1m close +/- slippage; stop-limit sells fill when a bar
    trades through the stop (at the stop, or the bar's open if it gapped below, unless below the limit)."""

    def __init__(self, cash=50_000.0, slip_frac=0.0002):
        self.cash, self.slip = cash, slip_frac
        self.pos, self.last, self.orders, self.n, self.fills = {}, {}, {}, 0, []

    def on_bar(self, sym, t, row):
        self.last[sym] = float(row["close"])
        for oid, o in self.orders.items():
            if o["sym"] == sym and o["status"] == "new" and row["low"] <= o["stop"]:
                px = o["stop"] if row["open"] > o["stop"] else float(row["open"])
                if px >= o["limit"]:
                    self._fill(sym, "sell", o["qty"], px)
                    o.update(status="filled", filled_avg_price=px)

    def _fill(self, sym, side, qty, px):
        sgn = 1 if side == "buy" else -1
        self.pos[sym] = round(self.pos.get(sym, 0.0) + sgn * qty, 12)
        self.cash -= sgn * qty * px
        self.fills.append((sym, side, qty, px))

    def account(self):
        eq = self.cash + sum(q * self.last.get(s, 0) for s, q in self.pos.items())
        return {"equity": eq, "buying_power": self.cash}

    def asset(self, sym):
        return {"min_trade_increment": 1e-9, "min_order_size": 0.0001}

    def market_order(self, sym, side, qty):
        if side == "sell":
            reserved = sum(o["qty"] for o in self.orders.values() if o["sym"] == sym and o["status"] == "new")
            if qty > self.pos.get(sym, 0.0) - reserved + 1e-12:
                raise RuntimeError("insufficient qty available (no short sales; open orders hold quantity)")
        elif qty * self.last[sym] > self.cash + 1e-6:
            raise RuntimeError("insufficient buying power")
        px = self.last[sym] * (1 + self.slip if side == "buy" else 1 - self.slip)
        self._fill(sym, side, qty, px)
        return qty, px

    def protect(self, sym, qty, stop):
        self.n += 1
        oid = f"o{self.n}"
        self.orders[oid] = dict(sym=sym, qty=qty, stop=_down(stop, 0.01),
                                limit=_down(stop * (1 - C.PROTECT_LIMIT_OFFSET), 0.01), status="new",
                                filled_avg_price=None)
        return oid

    def replace_protect(self, sym, oid, qty, stop):
        o = self.orders[oid]
        if o["status"] != "new":
            raise RuntimeError(f"order {oid} is {o['status']}")
        o["status"] = "replaced"
        return self.protect(sym, qty, stop)

    def order(self, oid):
        o = self.orders[oid]
        return {"status": o["status"], "filled_avg_price": o["filled_avg_price"]}

    def cancel(self, oid):
        o = self.orders[oid]
        if o["status"] == "new":
            o["status"] = "canceled"
        return self.order(oid)

    def position_qty(self, sym):
        return self.pos.get(sym, 0.0)

    def all_positions(self):
        return {s.replace("/", ""): q for s, q in self.pos.items() if q}
