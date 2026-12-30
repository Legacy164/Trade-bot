"""The multi-strategy bot: three strategies in one Alpaca PAPER account (engine: multi_engine.py).

    python src/multi_bot.py

New York time, on trading days:
  every 10 s  while the market is open: fills, stops and targets of the 1-hour trades
  each hour   (10:30, 11:30 ... 15:30, 16:00) the 1-hour strategy looks at the candle that just closed
  10:00       idle money goes into a T-bill-like ETF (PARK_CASH=off to switch off)
  16:20       daily report on Telegram
  19:05       the daily strategies decide on the official close; their orders fill at the next open
Every order and fill, every signal that was not traded and why, warnings and errors go to Telegram.
"""
import logging
import os
import signal
import time

import pandas as pd

import config as C
from daily_bot import (NY, START_RETRY_SECONDS, AlpacaDailyBroker, AlpacaDailyData, _stop_on_sigterm, ev, handle_command,
                       setup_logging)
from strategy import fade
from multi_engine import DAILY, FADE, NAMES, SPLITS, Engine, Refused, iso

log = logging.getLogger("dailybot")
MIN = pd.Timedelta(minutes=1)
SETTLE = pd.Timedelta(seconds=15)                                # after a full hour: time for Alpaca to finish the candle
STOP_FILE = "STOP_DAILY"


def http_code(e):
    return getattr(e, "status_code", None) if type(e).__name__ == "APIError" else None


# ------------------------------------------------------------------ Alpaca
class Broker(AlpacaDailyBroker):
    def __init__(self, key, secret):
        super().__init__(key, secret)
        self._short, self._sessions, self._day, self._retry = {}, [], None, None

    def sessions(self, now):
        """[(open, close)] in UTC from 410 days back to 10 days ahead, from Alpaca's calendar (holidays, half days). Read
        once a day; if that fails, yesterday's copy (it reaches 9 more days) is used and it is tried again later."""
        day = now.tz_convert(NY).date()
        if self._day != day and not (self._sessions and self._retry is not None and now < self._retry):
            from alpaca.trading.requests import GetCalendarRequest
            try:
                cal = self.c.get_calendar(GetCalendarRequest(start=(now - pd.Timedelta(days=410)).date(),
                                                             end=(now + pd.Timedelta(days=10)).date()))
            except Exception as e:
                if not self._sessions:
                    raise
                self._retry = now + 5 * MIN
                log.warning("the market calendar could not be read (%s); using the saved one", e)
                return self._sessions
            utc = lambda t: pd.Timestamp(t).tz_localize(NY).tz_convert("UTC") if pd.Timestamp(t).tzinfo is None else pd.Timestamp(t).tz_convert("UTC")
            self._sessions, self._day = [(utc(x.open), utc(x.close)) for x in cal], day
        return self._sessions

    def is_open(self):
        now = pd.Timestamp.now(tz="UTC")
        return any(a <= now < b for a, b in self.sessions(now))

    def can_short(self, sym):
        day = pd.Timestamp.now(tz=NY).date()
        if self._short.get(sym, (None,))[0] != day:              # asked once a day
            a = self.c.get_asset(sym)
            self._short[sym] = (day, bool(a.shortable and a.easy_to_borrow))
        return self._short[sym][1]

    def submit(self, sym, side, qty, cid, ref=None):
        """Market DAY order. Sent after the close it waits for the next open. If the id was used already (a crash right
        after sending, or a second copy of the bot), the existing order is followed instead of sending another one."""
        from alpaca.trading.enums import OrderSide, TimeInForce
        from alpaca.trading.requests import MarketOrderRequest
        try:
            o = self.c.submit_order(MarketOrderRequest(symbol=sym, qty=qty, time_in_force=TimeInForce.DAY, client_order_id=cid,
                                                       side=OrderSide.BUY if side > 0 else OrderSide.SELL))
        except Exception as e:
            if "client_order_id" not in str(e):
                code = http_code(e)
                if code is not None and 400 <= code < 500 and code not in (408, 429):
                    raise Refused(str(e)) from None
                raise
            o = self.c.get_order_by_client_id(cid)
            log.warning("%s: this order had been sent before; following it. If this repeats, the bot is running twice.", sym)
        return str(o.id)

    @staticmethod
    def _plain(o):
        v = lambda x: x.value if hasattr(x, "value") else str(x)
        return {"oid": str(o.id), "cid": o.client_order_id, "symbol": o.symbol, "side": 1 if v(o.side) == "buy" else -1,
                "status": v(o.status), "qty": float(o.qty or 0), "filled_qty": float(o.filled_qty or 0),
                "filled_avg_price": float(o.filled_avg_price) if o.filled_avg_price else None,
                "filled_at": iso(o.filled_at) if o.filled_at else None, "submitted_at": iso(o.submitted_at) if o.submitted_at else ""}

    def order(self, oid):
        try:
            return self._plain(self.c.get_order_by_id(oid))
        except Exception as e:
            if http_code(e) != 404:
                raise
            return {"oid": oid, "status": "expired", "filled_qty": 0.0, "filled_avg_price": None, "filled_at": None}

    def find(self, cid):
        """The order with this client id, or None when Alpaca says it does not exist."""
        try:
            return self._plain(self.c.get_order_by_client_id(cid))
        except Exception as e:
            if http_code(e) != 404:
                raise
            return None

    def account_number(self):
        return str(self.c.get_account().account_number)

    def open_sides(self, sym):
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest
        return {self._plain(o)["side"] for o in
                self.c.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[sym], limit=100))}

    def my_orders(self, since):
        """All orders with the bot's ids since a date, oldest first."""
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest
        out, after = {}, since
        while True:
            page = self.c.get_orders(GetOrdersRequest(status=QueryOrderStatus.ALL, after=after.to_pydatetime(), limit=500,
                                                      direction="asc"))
            new = [self._plain(o) for o in page if str(o.id) not in out]
            out.update({o["oid"]: o for o in new})
            if len(page) < 500 or not new:
                return [o for o in out.values() if str(o["cid"]).startswith("mb-")]
            after = pd.Timestamp(new[-1]["submitted_at"]) - pd.Timedelta(seconds=1)

    def signed_positions(self):
        out = {}
        for p in self.c.get_all_positions():
            q = abs(float(p.qty))
            out[p.symbol] = -q if "short" in str(getattr(p.side, "value", p.side)).lower() else q
        return out

    def position(self, sym):
        return self.signed_positions().get(sym, 0.0)

    def last_prices(self):
        """{sym: price} of everything held, from Alpaca's positions: the fallback when the live feed has no fresh trade."""
        return {p.symbol: float(p.current_price) for p in self.c.get_all_positions() if p.current_price}

    def avg_price(self, sym):
        return next(float(p.avg_entry_price) for p in self.c.get_all_positions() if p.symbol == sym)

    def history(self):
        """[(date, equity)] of the last year, without the empty days before the account existed."""
        from alpaca.trading.requests import GetPortfolioHistoryRequest
        h = self.c.get_portfolio_history(GetPortfolioHistoryRequest(period="1A", timeframe="1D"))
        return [(pd.Timestamp(t, unit="s", tz="UTC").tz_convert(NY).date(), float(v))
                for t, v in zip(h.timestamp or [], h.equity or []) if v]


def hours_from_30min(b30, sessions, now):
    """1-hour candles as in the backtest: 9:30-10:30 ... 14:30-15:30 and the short last one, regular hours only.
    b30: 30-minute candles (index = start, UTC). Only finished candles are returned, with their end time."""
    rows = []
    for op, cl in sessions:
        if op >= now:
            break
        day = b30[(b30.index >= op) & (b30.index < cl)]
        if day.empty:
            continue
        for k, g in day.groupby((day.index - op) // pd.Timedelta(hours=1)):
            start = op + k * pd.Timedelta(hours=1)
            end = min(start + pd.Timedelta(hours=1), cl)
            if end <= now:
                rows.append((start, g["open"].iloc[0], g["high"].max(), g["low"].min(), g["close"].iloc[-1], end,
                             len(g) * 30 * MIN >= end - start))
    df = pd.DataFrame(rows, columns=["start", "open", "high", "low", "close", "end", "whole"]).set_index("start")
    return df


class Data(AlpacaDailyData):
    """Free Alpaca data plan: the full market (SIP) for everything older than 15 minutes, the IEX exchange for the rest."""

    def __init__(self, key, secret):
        super().__init__(key, secret)
        self.cache = {}

    def _bars30(self, syms, start, end, feed):
        from alpaca.data.enums import Adjustment
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
        df = self.stock.get_stock_bars(StockBarsRequest(symbol_or_symbols=list(syms), start=start.to_pydatetime(),
                                                        end=end.to_pydatetime(), adjustment=Adjustment.SPLIT, feed=feed,
                                                        timeframe=TimeFrame(30, TimeFrameUnit.Minute))).df
        out = {}
        for s in syms:
            if len(df) and s in df.index.get_level_values(0):
                x = df.xs(s, level=0)[["open", "high", "low", "close"]].astype(float)
                x.index = pd.DatetimeIndex(x.index).tz_convert("UTC")
                out[s] = x
        return out

    def hourly(self, syms, sessions, now, days=400):
        from alpaca.data.enums import DataFeed
        full = now - 16 * MIN
        last = [x.index[-1] for x in self.cache.values() if len(x)]
        start = min(last) - pd.Timedelta(days=1) if len(last) == len(syms) else now - pd.Timedelta(days=days)
        sip = self._bars30(syms, start, full, DataFeed.SIP)
        for s, old in self.cache.items():                        # same candle, other price: the ETF was split
            both = old.index.intersection(sip[s].index) if s in sip and len(old) else []
            if len(both) and any(abs(old["close"][both[0]] / sip[s]["close"][both[0]] / x - 1) < 0.02 for x in SPLITS):
                log.info("%s was split: its price history is loaded again", s)
                self.cache = {}
                return self.hourly(syms, sessions, now, days)
        iex = self._bars30(syms, now - pd.Timedelta(days=1), now, DataFeed.IEX)
        out = {}
        for s in syms:
            a, b = sip.get(s, pd.DataFrame()), iex.get(s, pd.DataFrame())
            if len(a):
                a = a[a.index + 30 * MIN <= full]                # the newest SIP candle may still be half done
            old = self.cache.get(s)
            if old is not None:
                old = old[old.index > now - pd.Timedelta(days=40)]          # the long history is only needed once
                a = pd.concat([old[old.index < a.index[0]], a]) if len(a) else old
            self.cache[s] = a
            if len(b):
                b = b[(b.index > a.index[-1]) if len(a) else slice(None)]
                b = b[b.index + 30 * MIN <= now]
            x = pd.concat([a, b]) if len(a) and len(b) else (a if len(a) else b)
            if len(x):
                out[s] = hours_from_30min(x, sessions, now)
        return out

    def prices(self, syms, now, since=None):
        """Latest trade per symbol as (p, p, p); trades older than 15 minutes, or before `since` (the open), are left out."""
        from alpaca.data.enums import DataFeed
        from alpaca.data.requests import StockLatestTradeRequest
        t = self.stock.get_stock_latest_trade(StockLatestTradeRequest(symbol_or_symbols=list(syms), feed=DataFeed.IEX))
        return {s: (float(x.price),) * 3 for s, x in t.items() if now - pd.Timestamp(x.timestamp) < 15 * MIN
                and (since is None or pd.Timestamp(x.timestamp) >= since)}

    def daily(self, syms, now):
        out = {}
        for s in syms:
            b = self.stock_daily(s, now)
            if len(b):
                out[s] = b
        return out


# ------------------------------------------------------------------ the schedule
class Runner:
    """step(now) does whatever is due at that moment. All times come from `now`, so tests can replay years in minutes."""

    def __init__(self, engine, broker, data, park=True):
        self.e, self.b, self.d, self.park_on = engine, broker, data, park
        self.problem, self.guess = None, {}
        self.hour_done = self.day_done = self.park_done = self.report_done = None
        self.hour_try = self.day_try = self.park_try = self.checked = None
        self.cash_due = False                                    # new trades need money that is still in BOXX
        self.start = None                                        # (date, equity, SPY close) for "since the start"

    def last_starts(self, now):
        """Start times of candles that end a trading day."""
        out = set()
        for op, cl in self.b.sessions(now):
            n = -((op - cl) // pd.Timedelta(hours=1)) - 1
            out.add(op + n * pd.Timedelta(hours=1))
        return out

    def step(self, now):
        e, b = self.e, self.b
        e.now = now
        ses = b.sessions(now)
        cur = next(((o, c) for o, c in ses if o <= now < c), None)
        prev = next(((o, c) for o, c in reversed(ses) if c <= now), None)
        nxt = next((o for o, c in ses if o > now), None)
        self.problem = None
        self._try(e.reconcile)
        if e.st["mode"] != "stopped":                            # one part failing must not hold up the others
            self._try(self._hour, now, cur, prev)                # first: a finished candle can move the stops
            if cur:
                self._try(self._market, now, *cur)
            elif prev:
                self._try(self._evening, now, prev, nxt)
            if self.cash_due:
                self._try(self._free_cash, now)
        self._try(e.flush)                                       # stopped: only finds out about orders without an answer
        self._try(e.reconcile)
        if cur is None or now - cur[0] > 5 * MIN:
            if self.checked is None or now - self.checked > (MIN if e.st["odd"] else 30 * MIN):
                self.checked = now
                self._try(lambda: e.compare_positions(b.signed_positions()))
        if prev and not cur and now - prev[1] >= 20 * MIN and self.report_done != prev[1]:
            if now - prev[1] < pd.Timedelta(hours=8):
                self.report(now)
            self.report_done = prev[1]
        e.save()
        if self.problem is not None:
            raise self.problem

    def _try(self, fn, *a):
        try:
            fn(*a)
        except Exception as x:
            self.problem = self.problem or x

    def _market(self, now, op, cl):
        e = self.e
        self._try(self._missed_evening, now, op)
        want = {x["sym"] for x in e.lots(real=True, strat="B") if x["status"] == "open"}
        shadows = {x["sym"] for x in e.lots(real=False) if x["strat"] in "DA" and (x["status"] == "wait" or x.get("exit_next"))}
        need_park = (self.park_on and self.park_done != op and now - op >= 30 * MIN
                     and (self.park_try is None or now - self.park_try >= 10 * MIN))
        syms = want | shadows | ({C.MULTI_PARK_SYMBOL} if need_park else set())
        px = self.d.prices(syms, now, op) if syms else {}
        if want - set(px) and now - op > 2 * MIN:                # no trade on the live feed lately: Alpaca's own price
            px.update({s: (p,) * 3 for s, p in self.b.last_prices().items() if s in want and s not in px})
        if shadows:
            e.daily_shadows_open({s: p[0] for s, p in px.items()})
        if e.st["late"]:
            e.evening_fades(expired=True)
        e.on_prices({s: p for s, p in px.items() if s in want})
        if need_park:
            self.park_try = now
            if e.park(px.get(C.MULTI_PARK_SYMBOL, (None,))[0]):
                self.park_done = op

    def _missed_evening(self, now, op):
        """The bot was off (or stopped) last evening: exits of the daily strategies are sent now, entries are too late."""
        cl = next((c for o, c in reversed(self.b.sessions(now)) if c <= op), None)
        if cl is None or self.day_done == cl or (self.day_try is not None and now - self.day_try < 10 * MIN):
            return
        self.day_try, day = now, str(cl.tz_convert(NY).date())
        behind = sorted({s for k, s in DAILY if self.e.st["done"].get(f"{k}-{s}", "") < day})
        if behind:
            bars = {s: b for s, b in self.d.daily(behind, now).items() if str(b.index[-1].date()) == day}
            self.e.on_day(bars, day, stale=True)
            if len(bars) < len(behind):
                return                                           # some have no data yet: tried again in 10 minutes
        self.day_done = cl

    def _hour(self, now, cur, prev):
        """Runs when a 1-hour candle has just closed (15 seconds are left for Alpaca to finish it)."""
        op, cl = cur or prev or (None, None)
        if op is None:
            return
        k = min(now - SETTLE, cl) - op
        end = cl if op + k >= cl else op + (k // pd.Timedelta(hours=1)) * pd.Timedelta(hours=1)
        if end <= op or self.hour_done == end or (self.hour_try is not None and now - self.hour_try < pd.Timedelta(seconds=8)):
            return
        self.hour_try = now
        bars = self.d.hourly(FADE, self.b.sessions(now), now)
        last, late = self.last_starts(now), []
        for s in FADE:
            x = bars.get(s)
            if x is None or x.empty or x["end"].iloc[-1] < end or not x["whole"].iloc[-1]:
                late.append(s)
        again = bool(late) and now - end < 2 * MIN               # the newest candle is not there yet: look again
        if late and not again:
            log.warning("no complete 1-hour candle for %s; skipped this hour", ", ".join(late))
            for s in late:                                       # a candle with a hole is no signal; it counts once it is whole
                if s in bars and len(bars[s]) and not bars[s]["whole"].iloc[-1]:
                    bars[s] = bars[s].iloc[:-1]
        try:
            self._compare_feeds(bars)
        except Exception as x:                                   # only information
            log.info("data check not possible: %s", x)
        failed = None
        for s in FADE:
            if s in bars and not (again and s in late):
                try:
                    self.e.on_hour(s, bars[s], last, now)
                except Exception as x:                           # tried again on the next pass
                    failed = failed or x
        if failed is None or now - end > C.MULTI_SIGNAL_MAX_AGE_MIN * MIN:
            self.hour_done = None if again else end
        self.cash_due = True
        if failed is not None:
            raise failed

    def _compare_feeds(self, bars):
        """The newest candle comes from one exchange (free plan). An hour later the full market's candle is there: says when
        it would have given a different signal, to know how much the free data costs."""
        want = lambda x, i: (fade.signal(*(float(x[k].iloc[i]) for k in ("open", "high", "low", "close")),
                                         fade.atr(x["high"], x["low"], x["close"])[i]) or {}).get("side", 0)
        word = {1: "BUY", -1: "SHORT", 0: "no trade"}
        for s, x in bars.items():
            t, side = self.guess.get(s, (None, 0))
            if t is not None and t in x.index and t != x.index[-1]:
                real = want(x, x.index.get_loc(t))
                if real != side:
                    log.info("data check: %s candle of %s New York: live feed said %s, the full market says %s", s,
                             t.tz_convert(NY).strftime("%H:%M"), word[side], word[real])
            if len(x):
                self.guess[s] = (x.index[-1], want(x, len(x) - 1))

    def _free_cash(self, now):
        """Sells idle-money shares that new trades need. In the evening there is no fresh price: Alpaca's last one will do."""
        sym = C.MULTI_PARK_SYMBOL
        price = self.b.last_prices().get(sym) if self.b.position(sym) > 0 else None
        if price is None or self.e.park(price, only_sell=True):
            self.cash_due = False

    def _evening(self, now, prev, nxt):
        """After 19:05 New York time: daily strategies first, then the 1-hour entries of the day's last candle."""
        op, cl = prev
        due = (cl.tz_convert(NY).normalize() + pd.Timedelta(hours=19, minutes=5)).tz_convert("UTC")
        if now < due or self.day_done == cl or nxt is None:
            return
        day = str(cl.tz_convert(NY).date())
        urgent = now > nxt - 15 * MIN
        if self.day_try is not None and now - self.day_try < 10 * MIN and not urgent:
            return
        self.day_try = now
        syms = sorted({s for _, s in DAILY})
        bars = {s: b for s, b in self.d.daily(syms, now).items() if str(b.index[-1].date()) == day}
        missing = [s for s in syms if s not in bars]
        if missing and not urgent:
            log.info("waiting for today's official close of %s", ", ".join(missing))
            return
        if missing:
            log.warning("no official close for %s; skipped today", ", ".join(missing))
        self.e.on_day(bars, day)
        self.e.evening_fades()
        self.day_done = cl
        self.cash_due = True

    # ---- start ------------------------------------------------------------------------------------------------
    def begin(self, now):
        """Fresh start without a state file: rebuild the book from Alpaca. With one: just carry on."""
        e, ses = self.e, self.b.sessions(now)
        e.now = now
        number = self.b.account_number()
        if e.st["account"] not in (None, number):
            log.warning("the saved state belongs to another account (%s); it is set aside and this one starts fresh", e.st["account"])
            e.put_aside(e.st["account"])
        if not e.fresh:
            e.compare_positions(self.b.signed_positions())
            if e.st["blocked"]:                                  # the book went wrong while the bot was off: Alpaca knows best
                log.warning("the saved state does not match Alpaca (%s); rebuilding it from Alpaca", ", ".join(e.st["blocked"]))
                e.put_aside("mismatch", keep=("mode", "peak_equity", "halted", "warned"))
        e.st["account"] = number
        if e.fresh:
            prev = next((c for o, c in reversed(ses) if c <= now), None)
            nxt = next((o for o, c in ses if o > now), None)
            cur = any(o <= now < c for o, c in ses)
            hourly = self.d.hourly(FADE, ses, now)
            daily = self.d.daily(sorted({s for _, s in DAILY}), now)
            last = str(prev.tz_convert(NY).date())
            act_daily = not cur and nxt is not None and now < nxt - 5 * MIN       # last close can still be traded
            upto_day = (pd.Timestamp(last) - pd.Timedelta(days=1)) if act_daily else pd.Timestamp(last)
            ends = [t for o, c in ses for t in self._ends(o, c) if t[1] <= now]              # (start, end) of candles
            act_hour = act_daily or now - ends[-1][1] < C.MULTI_SIGNAL_MAX_AGE_MIN * MIN
            upto_hour = (ends[-2] if act_hour else ends[-1])[0]
            found = e.rebuild(self.b.my_orders(now - pd.Timedelta(days=400)), self.b.signed_positions(), daily, hourly,
                              self.last_starts(now), upto_day, upto_hour)
            e.now = now
            try:
                hist = self.b.history()
                e.st["peak_equity"] = max([v for _, v in hist] + [e.st["peak_equity"] or 0])
            except Exception as x:
                log.warning("could not read the equity history: %s", x)
            log.info("no saved state: rebuilt from Alpaca. Open: %s", "; ".join(found) or "nothing",
                     extra=ev("startup_part", rebuilt=True, open=found, others=e.compare_positions(self.b.signed_positions()),
                              peak=e.st["peak_equity"] or 0.0))
        e.save()

    @staticmethod
    def _ends(op, cl):
        t = op
        while t < cl:
            yield t, min(t + pd.Timedelta(hours=1), cl)
            t += pd.Timedelta(hours=1)

    # ---- report ------------------------------------------------------------------------------------------------
    def report(self, now):
        try:
            hist = self.b.history()
            eq = self.b.account()["equity"]
            today = now.tz_convert(NY).date()
            before = [v for d, v in hist if d < today]
            spy = self.d.daily(["SPY"], now).get("SPY")
            first = os.environ.get("CONTEST_START", "").strip()
            base = [(d, v) for d, v in hist if not first or str(d) >= first] or [(today, eq)]
            prior = [v for d, v in hist if d < base[0][0]]
            start_eq = float(os.environ.get("CONTEST_EQUITY") or 0) or (prior[-1] if prior else base[0][1])
            s = None
            if spy is not None and len(spy):
                a = spy[spy.index < pd.Timestamp(base[0][0])]
                s = float(spy["close"].iloc[-1] / a["close"].iloc[-1] - 1) * 100 if len(a) else None
            day0 = pd.Timestamp(today, tz=NY).tz_convert("UTC")
            closed = [x for x in self.e.st["closed"] if x["real"] and x["t_exit"] and pd.Timestamp(x["t_exit"]) >= day0]
            log.info("daily report: equity $%.2f, today %+.2f, since %s %+.2f%% (SPY %s)", eq,
                     eq - before[-1] if before else 0.0, base[0][0], (eq / start_eq - 1) * 100, "-" if s is None else f"{s:+.2f}%",
                     extra=ev("report", equity=eq, day=eq - before[-1] if before else None,
                              day_pct=(eq / before[-1] - 1) * 100 if before else None, since=str(base[0][0]),
                              total=(eq / start_eq - 1) * 100, total_usd=eq - start_eq, spy=s, closed=len(closed),
                              won=sum(x["pnl"] > 0 for x in closed), open=len(self.e.lots(real=True)),
                              by={NAMES[k]: sum(x["pnl"] for x in closed if x["strat"] == k) for k in NAMES}))
        except Exception as x:
            log.warning("could not make the daily report: %s", x)


def max_exposure():
    raw = os.environ.get("MAX_EXPOSURE_PCT", "").strip()
    try:
        v = float(raw) / 100 if raw else C.MULTI_MAX_EXPOSURE
    except ValueError:
        log.warning("MAX_EXPOSURE_PCT=%r is not a number; using %.0f%%", raw, 100 * C.MULTI_MAX_EXPOSURE)
        return C.MULTI_MAX_EXPOSURE
    if not 0.1 <= v <= 1.9:
        log.warning("MAX_EXPOSURE_PCT must be 10 to 190 (Alpaca's overnight limit is 200); using %.0f", 100 * min(max(v, .1), 1.9))
    return min(max(v, 0.1), 1.9)


def main():
    signal.signal(signal.SIGTERM, _stop_on_sigterm)
    import envfile
    envfile.load()
    C.DATA_DIR = os.environ.get("BOT_DATA_DIR") or C.DATA_DIR
    os.chdir(C.ROOT)
    tg = setup_logging()
    port = os.environ.get("PORT", "").strip()
    if port:
        import health
        health.start(port)
        log.info("answering on port %s", port, extra=ev("startup_part", port=port))
        if os.environ.get("RENDER"):
            log.warning("running as a Render WEB service: on the Free plan it sleeps after 15 minutes without visits and cannot "
                        "trade. Use a Background Worker (render.yaml).", extra=ev("startup_part", render_web=True))
    from alpaca_keys import get_keys
    k, s = get_keys()
    try:
        broker, data = Broker(k, s), Data(k, s)
        eng = Engine(broker, max_exposure=max_exposure())
        run = Runner(eng, broker, data, park=os.environ.get("PARK_CASH", "on").strip().lower() not in ("off", "no", "0"))
        run.begin(pd.Timestamp.now(tz="UTC"))
    except Exception as e:
        log.error("could not start: %s. Check the Alpaca PAPER keys and https://status.alpaca.markets. Trying again in 5 "
                  "minutes.", str(e).strip(), exc_info="unauthorized" not in str(e))
        if tg:
            tg.close()
        time.sleep(START_RETRY_SECONDS)
        raise SystemExit(1)
    control = None
    if tg:
        import telegram_control
        admins = telegram_control.parse_admins(os.environ.get("TELEGRAM_ADMINS", ""))
        control = telegram_control.Control(os.environ["TELEGRAM_BOT_TOKEN"].strip(), admins, os.environ.get("TELEGRAM_CHAT_ID", "").strip())
        if eng.fresh:
            eng.st["mode"] = control.load_mode() or eng.st["mode"]
            eng.save()
        control.start()
    host = os.environ.get("BOT_NAME") or "this computer"
    log.info("multi-strategy bot running on %s (ALPACA PAPER), mode %s", host, eng.st["mode"], extra=ev(
        "started", host=host, mode=eng.st["mode"], admins=len(control.admins) if control else 0,
        legs="Daily RSI2 (SPY, QQQ) + ETF add-on (14) + 1-hour fade (10; SLV, USO watch only)",
        size=f"up to {100 * eng.max_exposure:.0f}% of the account in trades", addon="idle money parked in " + C.MULTI_PARK_SYMBOL if run.park_on else "idle money stays in cash",
        open=[f"{x['sym']} {'long' if x['side'] > 0 else 'short'} {x['qty']} ({NAMES[x['strat']]})" for x in eng.lots(real=True)]))
    beat, problems = 0.0, 0
    try:
        while True:
            if port:
                health.beat()
            if os.path.exists(STOP_FILE):
                eng.cancel_pending()
                os.remove(STOP_FILE)
                log.warning("STOP_DAILY file found: waiting orders cancelled, positions kept. Exiting.")
                break
            for c in control.pending() if control else []:
                try:
                    handle_command(eng, broker, control, c)
                except Exception as e:
                    log.error("Telegram command /%s failed: %s", c["cmd"], e, exc_info=True)
                    control.reply(c["chat"], f"/{c['cmd']} failed: {e}")
            now = pd.Timestamp.now(tz="UTC")
            try:
                run.step(now)
                if time.time() - beat > 1800:
                    beat = time.time()
                    d = eng.heartbeat_data(broker.account()["equity"])
                    log.info("heartbeat: equity $%.2f, %d trades open, %.0f%% of the account in use", d["equity"], d["trades"], d["used"],
                             extra=ev("heartbeat", **d))
                problems = 0
            except Exception as e:
                problems += 1
                if problems in (1, 10) or problems % 180 == 0:    # one bad answer is normal; do not flood Telegram
                    (log.warning if problems == 1 else log.error)("problem %d in a row: %s", problems, e, exc_info=problems > 1)
            wait = 10 if any(a - MIN <= now < b + 2 * MIN for a, b in broker.sessions(now)) else 30
            for _ in range(wait):
                if control and not control.commands.empty():
                    break
                time.sleep(1)
    except KeyboardInterrupt:
        log.info("stopped (docker stop or a new deploy); positions stay in Alpaca", extra=ev("stopped"))
    finally:
        eng.save()
        if control:
            control.stop()
        if tg:
            tg.close()


if __name__ == "__main__":
    main()
