"""Trading engine. Turns completed 1-minute bars into signals, model trades and broker orders.

It does not know where bars come from or which broker it talks to, so the same code runs live and in the
replay tests. Signals come from strategy/fvg_bt.py, the exact code that was backtested. Every trade is
tracked twice:
  * the MODEL trade follows the backtest's exit rules bar by bar (what the backtest would have done);
  * the REAL trade (long setups only; Alpaca cannot short crypto) is the paper order on Alpaca, protected by
    a stop-limit order on Alpaca's side that follows the model's trailing stop.
Short setups are journaled as shadow trades (model only).
"""
from __future__ import annotations

import json
import logging
import math
import os
from dataclasses import asdict, dataclass

import numpy as np
import pandas as pd

import config as C
from strategy import fvg_bt as fb
from strategy import sweep_bt as bt

log = logging.getLogger("sweepbot")
ONE_MIN = pd.Timedelta("1min")
WIN = [(n, bt._hhmm(a), bt._hhmm(b)) for n, a, b in C.WINDOWS]
COLS = ["open", "high", "low", "close", "volume"]


def market_for(sym):
    return fb.Market(sym, C.WINDOWS, tick=C.SYMBOLS[sym]["tick"], slip_frac=C.SLIP_FRAC,
                     weekdays_only=C.WEEKDAYS_ONLY)


@dataclass
class Trade:
    sym: str
    side: str
    level: str
    window: str
    day: str
    t_sig: str                       # signal time (bar close), ISO UTC
    entry: float
    risk: float
    target: float
    target_r: float
    slip: float
    through: float
    stop0: float
    stop: float
    mfe: float = 0.0
    last_close: float | None = None
    last_t: str | None = None        # last bar processed (bar start, ISO UTC)
    done: bool = False
    exit_px: float | None = None
    why: str | None = None
    exit_time: str | None = None
    real: bool = False
    qty: float = 0.0
    fill_entry: float | None = None
    fill_exit: float | None = None
    protect_id: str | None = None
    actual_closed: bool = True       # set False when a real position is opened
    actual_why: str | None = None
    note: str = ""

    @property
    def sgn(self):
        return -1 if self.side == "short" else 1

    @property
    def deadline(self):
        return pd.Timestamp(self.t_sig) + pd.Timedelta(minutes=fb.HOLD_MIN)

    @property
    def model_r(self):
        return self.sgn * (self.exit_px - self.entry) / self.risk if self.exit_px is not None else np.nan

    def _finish(self, px, why, t):
        self.done, self.exit_px, self.why, self.exit_time = True, px, why, pd.Timestamp(t).isoformat()
        return ("exit", why)

    def step(self, t, h, l, c):
        """One completed 1m bar (t = bar start). Mirrors fvg_bt.exit_sim(trail=True) exactly."""
        if self.done:
            return None
        s = self.sgn
        if t >= self.deadline:                                   # bars missing up to the deadline
            if self.last_close is None:
                return self._finish(np.nan, "no_data", t)
            return self._finish(self.last_close - s * self.slip, "time", t)
        self.last_t = pd.Timestamp(t).isoformat()
        if (s < 0 and h >= self.stop) or (s > 0 and l <= self.stop):
            return self._finish(self.stop - s * self.slip, "stop" if self.stop == self.stop0 else "trail", t + ONE_MIN)
        if (s < 0 and l <= self.target - self.through) or (s > 0 and h >= self.target + self.through):
            return self._finish(self.target, "target", t + ONE_MIN)
        ev = None
        self.mfe = max(self.mfe, s * ((l if s < 0 else h) - self.entry))
        if self.mfe >= self.risk:
            new = self.entry + s * (self.mfe - self.risk)
            new = max(self.stop, new) if s > 0 else min(self.stop, new)
            if new != self.stop:
                self.stop, ev = new, ("trail", new)
        self.last_close = c
        if t + ONE_MIN >= self.deadline:
            return self._finish(c - s * self.slip, "time", t + ONE_MIN)
        return ev


class Engine:
    def __init__(self, broker, journal, data_dir=None):
        data_dir = data_dir or C.DATA_DIR
        self.broker, self.journal = broker, journal
        self.frames: dict[str, pd.DataFrame] = {}      # full history (synced lazily)
        self._pend: dict[str, list] = {}                # bars not yet appended to the full frame
        self.recent: dict[str, pd.DataFrame] = {}      # last few days, for the cheap pre-check
        self.trades: list[Trade] = []
        self.taken: set[str] = set()
        self.day_pnl: dict[str, float] = {}
        self.day_equity: dict[str, float] = {}
        self.halted_day: str | None = None
        os.makedirs(data_dir, exist_ok=True)
        self.state_path = os.path.join(data_dir, "state.json")
        self._load_state()

    # ------------------------------------------------------------------ state
    def _load_state(self):
        if not os.path.exists(self.state_path):
            return
        st = json.load(open(self.state_path))
        self.trades = [Trade(**t) for t in st.get("trades", [])]
        self.taken = set(st.get("taken", []))
        self.day_pnl = st.get("day_pnl", {})
        self.day_equity = st.get("day_equity", {})
        self.halted_day = st.get("halted_day")
        log.info("loaded state: %d open trades", len(self.trades))

    def save_state(self):
        tmp = self.state_path + ".tmp"
        json.dump({"trades": [asdict(t) for t in self.trades], "taken": sorted(self.taken)[-500:],
                   "day_pnl": self.day_pnl, "day_equity": self.day_equity, "halted_day": self.halted_day},
                  open(tmp, "w"), indent=1)
        os.replace(tmp, self.state_path)

    # ------------------------------------------------------------------ data
    def load_history(self, sym, df):
        self.frames[sym] = df[COLS].astype(float).sort_index()
        self._pend[sym] = []
        f = self.frames[sym]
        self.recent[sym] = f[f.index >= f.index[-1] - pd.Timedelta(days=5)] if len(f) else f

    def full(self, sym):
        if self._pend.get(sym):
            add = pd.DataFrame([r for _, r in self._pend[sym]], index=pd.DatetimeIndex([t for t, _ in self._pend[sym]]))
            self.frames[sym] = pd.concat([self.frames[sym], add[COLS]])
            self._pend[sym] = []
            keep = self.frames[sym].index[-1] - pd.Timedelta(days=C.KEEP_DAYS)
            if self.frames[sym].index[0] < keep - pd.Timedelta(days=30):
                self.frames[sym] = self.frames[sym][self.frames[sym].index >= keep]
        return self.frames[sym]

    def last_time(self, sym):
        return self._pend[sym][-1][0] if self._pend.get(sym) else self.frames[sym].index[-1]

    def catch_up(self, sym):
        """After a restart: run open trades of `sym` through the bars they missed (exits only, no new signals)."""
        f = self.full(sym)
        for tr in [t for t in self.trades if t.sym == sym and not t.done]:
            since = pd.Timestamp(tr.last_t) if tr.last_t else pd.Timestamp(tr.t_sig) - ONE_MIN
            for t, row in f[f.index > since].iterrows():
                self._handle(tr, tr.step(t, row["high"], row["low"], row["close"]))
                if tr.done:
                    break
        self._finish_closed()

    def on_bars(self, sym, new: pd.DataFrame, now=None):
        """Feed completed 1m bars (UTC index = bar start) in time order."""
        for t, row in new[COLS].astype(float).sort_index().iterrows():
            if sym not in self.frames:
                self.load_history(sym, row.to_frame().T.set_axis([t]))
            elif len(self.frames[sym]) and t <= self.last_time(sym):
                continue
            else:
                self._pend[sym].append((t, row))
                r = self.recent[sym]
                one = row.to_frame().T.set_axis([t])[COLS]
                r = pd.concat([r, one]) if len(r) else one
                if r.index[0] < t - pd.Timedelta(days=6):
                    r = r[r.index >= t - pd.Timedelta(days=5)]
                self.recent[sym] = r
            self._on_bar(sym, t, row, now)

    def on_clock(self, now):
        """Time exits for trades whose bars stopped arriving."""
        for tr in self.trades:
            if not tr.done and now >= tr.deadline + pd.Timedelta(minutes=2):
                px = tr.last_close - tr.sgn * tr.slip if tr.last_close is not None else np.nan
                self._handle(tr, tr._finish(px, "time" if tr.last_close is not None else "no_data", now))
        self._finish_closed()

    # ------------------------------------------------------------------ per bar
    def _on_bar(self, sym, t, row, now):
        self.broker.on_bar(sym, t, row)                          # fake broker fills; Alpaca: no-op
        for tr in [x for x in self.trades if x.sym == sym]:
            self._reconcile(tr)
            if not tr.done:
                self._handle(tr, tr.step(t, row["high"], row["low"], row["close"]))
        self._finish_closed()
        if now is None or (now - (t + ONE_MIN)) <= pd.Timedelta(minutes=3):
            self._check_signal(sym, t)
        else:
            log.debug("skip signal check for stale bar %s %s", sym, t)

    def _handle(self, tr, ev):
        if ev is None or not tr.real or tr.actual_closed:
            return
        kind, val = ev
        if kind == "trail" and tr.protect_id:
            try:
                tr.protect_id = self.broker.replace_protect(tr.sym, tr.protect_id, tr.qty, tr.stop)
                log.info("%s trail stop -> %.2f", tr.sym, tr.stop)
            except Exception as e:                               # e.g. it filled a moment ago
                log.warning("%s could not move stop: %s", tr.sym, e)
                self._reconcile(tr)
        elif kind == "exit":
            self._exit_real(tr, val)
        self.save_state()

    # ------------------------------------------------------------------ signals
    def _precheck(self, sym, lt, day, win):
        """Cheap necessary condition for a sweep signal on this bar: some level was traded through in the window
        so far and this bar closed back inside it. Avoids running the full strategy every minute."""
        f = self.recent[sym]
        f = f[f.index >= (lt - pd.Timedelta(days=4)).tz_convert("UTC")].tz_convert(C.CLOCK)
        days = bt.trading_day(f.index)
        tod = f.index.hour * 60 + f.index.minute
        today = days == np.datetime64(day)
        prev = days[days < np.datetime64(day)]
        if not today.any() or len(prev) == 0:
            return False
        pmask = days == prev.max()
        highs = [f["high"][pmask].max()]
        lows = [f["low"][pmask].min()]
        asia = today & ((tod >= 1080) | (tod < 120))
        if asia.any():
            highs.append(f["high"][asia].max()); lows.append(f["low"][asia].min())
        if win[0] == "NY":
            lon = today & (tod >= 120) & (tod < 480)
            if lon.any():
                highs.append(f["high"][lon].max()); lows.append(f["low"][lon].min())
        w = today & (tod >= win[1]) & (tod <= lt.hour * 60 + lt.minute)
        wb = f[w]
        if wb.empty:
            return False
        h, l, c = wb["high"].iloc[-1], wb["low"].iloc[-1], wb["close"].iloc[-1]
        pc = wb["close"].iloc[-2] if len(wb) > 1 else np.nan
        # a sweep signal fires only on the bar that closes back inside: that bar traded through the level,
        # or the previous window bar closed outside it (otherwise the signal would already have fired)
        return any(c < L and (h > L or pc >= L) for L in highs) or any(c > L and (l < L or pc <= L) for L in lows)

    def _check_signal(self, sym, t):
        lt = t.tz_convert(C.CLOCK)
        tod = lt.hour * 60 + lt.minute
        win = next((w for w in WIN if w[1] <= tod < w[2]), None)
        if win is None:
            return
        day = bt.trading_day(pd.DatetimeIndex([lt]))[0]
        dstr = str(pd.Timestamp(day).date())
        if C.WEEKDAYS_ONLY and pd.Timestamp(day).dayofweek >= 5:
            return
        key = f"{sym}|{dstr}|{win[0]}"
        if key in self.taken or not self._precheck(sym, lt, day, win):
            return
        sig = fb.build(self.full(sym).tz_convert(C.CLOCK), market_for(sym))
        if sig.empty:
            return
        t_sig = lt + ONE_MIN
        sig = sig[(sig["setup"] == C.SETUP) & (sig["time"] == t_sig)]
        if sig.empty:
            return
        r = sig.iloc[0]                                          # first in strategy order, as in the backtest
        self.taken.add(key)
        tr = Trade(sym=sym, side=r["side"], level=r["level"], window=r["window"], day=dstr,
                   t_sig=t_sig.tz_convert("UTC").isoformat(), entry=float(r["entry"]), risk=float(r["risk"]),
                   target=float(r["target"]), target_r=float(r["target_r"]), slip=float(r["slip"]),
                   through=C.SYMBOLS[sym]["tick"], stop0=float(r["stop0"]), stop=float(r["stop0"]))
        log.info("SIGNAL %s %s at %s (%s): entry %.2f stop %.2f target %.2f (%.2fR)", sym, tr.side, tr.level,
                 tr.window, tr.entry, tr.stop, tr.target, tr.target_r)
        if tr.side == "long":
            self._enter_real(tr)
        else:
            tr.note = "shadow: Alpaca cannot short crypto"
        self.trades.append(tr)
        self.save_state()

    # ------------------------------------------------------------------ real orders
    def _enter_real(self, tr):
        utc_day = tr.t_sig[:10]
        if self.halted_day == utc_day:
            tr.note = "shadow: daily loss limit reached"
            return
        if any(x.real and not x.actual_closed and x.sym == tr.sym for x in self.trades):
            tr.note = "shadow: already in a position"
            return
        acct = self.broker.account()
        eq = acct["equity"]
        self.day_equity.setdefault(utc_day, eq)
        a = self.broker.asset(tr.sym)
        price = tr.entry
        qty = C.RISK_PCT * eq / tr.risk
        cap = min(C.MAX_POSITION_PCT * eq, 0.95 * acct["buying_power"], C.MAX_ORDER_NOTIONAL) / price
        qty = math.floor(min(qty, cap) / a["min_trade_increment"]) * a["min_trade_increment"]
        qty = round(qty, 9)
        if qty < a["min_order_size"]:
            tr.note = "shadow: size below Alpaca minimum"
            return
        try:
            filled, avg = self.broker.market_order(tr.sym, "buy", qty)
        except Exception as e:
            tr.note = f"shadow: entry order failed ({e})"
            log.error("%s entry failed: %s", tr.sym, e)
            return
        tr.real, tr.actual_closed, tr.qty, tr.fill_entry = True, False, filled, avg
        log.info("BUY %s %.6f @ %.2f (planned %.2f, risk %.2f%% of equity)", tr.sym, filled, avg, price,
                 100 * filled * tr.risk / eq)
        try:
            tr.protect_id = self.broker.protect(tr.sym, filled, tr.stop)
        except Exception as e:                                   # never leave a position unprotected
            log.error("%s protective stop failed (%s): closing position", tr.sym, e)
            self._exit_real(tr, "protect_failed")

    def _reconcile(self, tr):
        """Did the protective stop fill on Alpaca's side?"""
        if not tr.real or tr.actual_closed or not tr.protect_id:
            return
        st = self.broker.order(tr.protect_id)
        if st["status"] == "filled":
            self._close_actual(tr, st["filled_avg_price"], "protective stop")

    def _exit_real(self, tr, reason):
        if tr.actual_closed:
            return
        if tr.protect_id:
            st = self.broker.cancel(tr.protect_id)
            if st.get("status") == "filled":
                return self._close_actual(tr, st["filled_avg_price"], "protective stop")
        held = self.broker.position_qty(tr.sym)
        px = None
        if held > 0:
            _, px = self.broker.market_order(tr.sym, "sell", min(held, tr.qty))
        self._close_actual(tr, px, reason)

    def _close_actual(self, tr, px, reason):
        tr.actual_closed, tr.fill_exit, tr.actual_why, tr.protect_id = True, px, reason, None
        if px is not None and tr.fill_entry is not None:
            pnl = (px - tr.fill_entry) * tr.qty
            d = tr.t_sig[:10]
            self.day_pnl[d] = self.day_pnl.get(d, 0.0) + pnl
            log.info("SELL %s @ %.2f (%s): P&L $%.2f before fees", tr.sym, px, reason, pnl)
            eq0 = self.day_equity.get(d)
            if eq0 and self.day_pnl[d] <= -C.DAILY_LOSS_LIMIT_PCT * eq0 and self.halted_day != d:
                self.halted_day = d
                log.warning("daily loss limit reached (%.2f): no new real entries until the next UTC day", self.day_pnl[d])
        self.save_state()

    def _finish_closed(self):
        keep = []
        for tr in self.trades:
            if tr.done and tr.actual_closed:
                self.journal.trade(tr)
            else:
                keep.append(tr)
        if len(keep) != len(self.trades):
            self.trades = keep
            self.save_state()

    def shutdown(self, reason="STOP file"):
        """Close every real position the bot opened, then journal everything still open."""
        for tr in self.trades:
            if tr.real and not tr.actual_closed:
                self._exit_real(tr, reason)
            if not tr.done:
                px = tr.last_close - tr.sgn * tr.slip if tr.last_close is not None else np.nan
                tr._finish(px, "stopped", pd.Timestamp.now(tz="UTC"))
        self._finish_closed()
