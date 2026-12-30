"""A pretend Alpaca (paper account, calendar, candles) driven by recorded prices, for replaying the multi-strategy bot."""
import pandas as pd

from multi_bot import MIN
from multi_engine import Refused, iso


class FakeBroker:
    def __init__(self, sessions, cash=50_000.0, slip=1e-4):
        self.ses, self.cash, self.slip, self.cal = sessions, cash, slip, {}
        self.pos, self.avg, self.px, self.orders, self.n, self.now = {}, {}, {}, {}, 0, None
        self.max_gross, self.max_total, self.short_cal, self.number = 0.0, 0.0, True, "PA1"
        self.no_short, self.refuse = set(), set()

    def sessions(self, now):
        k = now.date()
        if k not in self.cal:
            self.cal = {k: [s for s in self.ses if now - pd.Timedelta(days=60 if self.short_cal else 410) < s[0] < now + pd.Timedelta(days=10)]}
        return self.cal[k]

    def is_open(self):
        return any(a <= self.now < b for a, b in self.sessions(self.now))

    def can_short(self, sym):
        return sym not in self.no_short

    def equity(self):
        return self.cash + sum(q * self.px[s] for s, q in self.pos.items())

    def account(self):
        return {"equity": self.equity()}

    def open_sides(self, sym):
        return {o["side"] for o in self.orders.values() if o["symbol"] == sym and o["status"] == "accepted"}

    def submit(self, sym, side, qty, cid, ref=None):
        assert qty == int(qty) and qty > 0, (sym, qty)
        assert -side not in self.open_sides(sym), f"wash trade: {sym}"
        assert not any(o["cid"] == cid for o in self.orders.values()), f"order id used twice: {cid}"
        held = self.pos.get(sym, 0)
        going = sum(o["qty"] for o in self.orders.values() if o["symbol"] == sym and o["status"] == "accepted" and o["side"] == side)
        if held * side < 0 and qty + going > abs(held):
            raise Refused(f"insufficient qty available for order (requested: {qty}, available: {abs(held) - going})")
        if sym in self.refuse:
            raise Refused("refused for the test")
        self.n += 1
        oid = f"o{self.n}"
        self.orders[oid] = {"oid": oid, "cid": cid, "symbol": sym, "side": side, "qty": qty, "status": "accepted",
                            "filled_qty": 0, "filled_avg_price": None, "filled_at": None, "submitted_at": iso(self.now)}
        if self.is_open():
            self._fill(self.orders[oid], ref if cid.split("-")[4] in "TX" else self.px[sym])
        return oid

    def _fill(self, o, price):
        s, q, p = o["symbol"], o["side"] * o["qty"], price * (1 + o["side"] * self.slip)
        old = self.pos.get(s, 0)
        self.cash -= q * p
        self.pos[s] = old + q
        if old == 0 or old * q > 0:
            self.avg[s] = (abs(old) * self.avg.get(s, 0) + abs(q) * p) / (abs(old) + abs(q))
        if self.pos[s] == 0:
            del self.pos[s]
        o.update(status="filled", filled_qty=o["qty"], filled_avg_price=p, filled_at=iso(self.now))

    def open_market(self, now, opens):
        """Fills what waited for the open."""
        self.now = now
        self.px.update(opens)
        for o in self.orders.values():
            if o["status"] == "accepted":
                self._fill(o, opens[o["symbol"]])

    def order(self, oid):
        return dict(self.orders[oid])

    def find(self, cid):
        return next((dict(o) for o in self.orders.values() if o["cid"] == cid), None)

    def account_number(self):
        return self.number

    def last_prices(self):
        return {s: self.px[s] for s in self.pos}

    def total(self):
        """Everything held (idle-money ETF included) as a share of the account: above 1 = borrowed money."""
        return sum(abs(q) * self.px[s] for s, q in self.pos.items()) / self.equity()

    def cancel(self, oid):
        if self.orders[oid]["status"] == "accepted":
            self.orders[oid]["status"] = "canceled"

    def my_orders(self, since):
        return [dict(o) for o in self.orders.values()]

    def signed_positions(self):
        return dict(self.pos)

    def position(self, sym):
        return self.pos.get(sym, 0)

    def avg_price(self, sym):
        return self.avg[sym]

    def history(self):
        return []


class FakeData:
    """hours: {sym: 1-hour candles with 'end'}; days: {sym: daily candles}. prices() returns the whole coming candle's
    open / high / low, so stops and targets fill where the backtest filled them."""

    def __init__(self, hours, days):
        self.h, self.dd = hours, days

    def hourly(self, syms, sessions, now, days=90):
        out = {}
        for s in syms:
            if s in self.h:
                x = self.h[s]
                n = x["end"].searchsorted(now, side="right")
                out[s] = x.iloc[max(0, n - 2000):n]
        return out

    def prices(self, syms, now, since=None):
        out = {}
        for s in syms:
            x = self.h.get(s)
            if x is not None:
                i = x.index.searchsorted(now, side="right") - 1
                if i >= 0 and now < x["end"].iloc[i]:
                    r = x.iloc[i]
                    out[s] = (r["open"], r["high"], r["low"])
                    continue
            d = self.dd.get(s)
            if d is not None:
                day = pd.Timestamp(now.tz_convert("America/New_York").date())
                if day in d.index:
                    p = float(d.at[day, "open"])
                    out[s] = (p, p, p)
        return out

    def daily(self, syms, now):
        ny = now.tz_convert("America/New_York")
        day = pd.Timestamp(ny.date())
        cut = day if ny.hour >= 17 else day - pd.Timedelta(days=1)
        return {s: self.dd[s][self.dd[s].index <= cut].tail(420) for s in syms if s in self.dd}


def replay(runner, broker, hours, days, start, end, each_day=None):
    """Runs every trading day between two dates through Runner.step. Returns the equity at each close."""
    curve = {}
    for op, cl in broker.ses:
        if not start <= op < end:
            continue
        day = pd.Timestamp(op.tz_convert("America/New_York").date())
        opens = {s: float(d.at[day, "open"]) for s, d in days.items() if day in d.index}
        opens.update({s: float(x.at[op, "open"]) for s, x in hours.items() if op in x.index})
        broker.open_market(op + pd.Timedelta(seconds=1), opens)
        t = op
        while t < cl:
            for s, x in hours.items():
                if t in x.index:
                    broker.px[s] = float(x.at[t, "open"])
            for sec in (16, 26):                                 # decide on the last candle, then live through this one
                broker.now = t + pd.Timedelta(seconds=sec)
                runner.step(broker.now)
                broker.max_total = max(broker.max_total, broker.total())
            if t == op:
                broker.now = op + 30 * MIN + pd.Timedelta(seconds=30)
                runner.step(broker.now)
            t += pd.Timedelta(hours=1)
        for s, d in days.items():
            if day in d.index:
                broker.px[s] = float(d.at[day, "close"])
        curve[day] = broker.equity()
        g = sum(abs(q) * broker.px[s] for s, q in broker.pos.items() if s != "BOXX") / broker.equity()
        broker.max_gross = max(broker.max_gross, g)
        for at in (cl + pd.Timedelta(seconds=10), cl + 21 * MIN,
                   (cl.tz_convert("America/New_York").normalize() + pd.Timedelta(hours=19, minutes=6)).tz_convert("UTC")):
            broker.now = at
            runner.step(at)
        if each_day:
            runner = each_day(day, runner) or runner
    return pd.Series(curve)
