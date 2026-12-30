"""Daily strategies on Alpaca PAPER: RSI(2) pullback on SPY and QQQ, MACD trend on BTC (all long only).

    python src/daily_bot.py            # paper orders (from the project folder)
    python src/daily_bot.py --dry-run  # live data, nothing sent to Alpaca (orders are only logged)

Settings and keys come from .env (see .env.example) or, on Koyeb, from the service's variables and secrets.
Every log line also goes to Telegram when TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are set.
With no saved state (a fresh Koyeb deploy) the open positions and orders are rebuilt from Alpaca at start.

Each strategy is checked once per completed daily candle and trades at the next open:
  * SPY / QQQ: checked after 7:05 pm New York time (or before 9:20 am); orders go in as DAY market orders,
    which Alpaca queues and fills at the next open, the same fill the backtest used. Whole shares only.
  * BTC/USD: checked just after 00:00 UTC, market order straight away.
Whichever strategy triggers trades; they run on different markets, so they never block each other.
Positions are sized at DAILY_ALLOC of equity each. No stops (as tested). New entries stop if equity falls
DAILY_MAX_DRAWDOWN_HALT below its peak. The bot only ever sells quantity it bought itself, so it can share
the account with run.py.
Stop with Ctrl+C or a STOP_DAILY file (pending orders are cancelled; positions stay and resume on restart).

Experimental add-on (off by default, see config.py): the same RSI(2) rule with a looser trigger on 14 more stock
ETFs, small positions, capped in total. It did NOT pass its test; it is there to collect paper trades faster.
The main legs are always decided first, and add-on trades are tagged group = "addon" in the journal.
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import math
import os
import sys
import time
from logging.handlers import RotatingFileHandler

import pandas as pd

import config as C
from strategy.daily_rules import rsi, signals, vol_scale

log = logging.getLogger("dailybot")
NY = "America/New_York"
STOP_FILE = "STOP_DAILY"
START_RETRY_SECONDS = 300
JFIELDS = ["symbol", "strategy", "entry_date", "entry_price", "exit_date", "exit_price", "qty", "return_pct",
           "pnl_usd", "note", "group"]


def ev(name, **data):
    """Tags a log line as an event, so Telegram shows it as a card (telegram_log / tg_cards)."""
    return {"event": name, "data": data}


def _hm(s):
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def active_legs():
    """The main (validated) legs that are switched on."""
    return [leg for leg in C.DAILY_LEGS if leg.get("enabled", True)]


def addon_mode():
    """ADDON_MODE from the environment (.env / Koyeb): 'off', 'on', 'busy', or None when not set."""
    m = os.environ.get("ADDON_MODE", "").strip().lower()
    if not m:
        return None
    if m not in ("off", "on", "busy"):
        log.warning("ADDON_MODE=%r is not off / on / busy: treated as off", m)
        return "off"
    return m


def addon_busy(data_dir=None):
    m = addon_mode()
    if m is not None:
        return m == "busy"
    f = os.path.join(data_dir or C.DATA_DIR, C.ADDON_BUSY_FILE)
    return os.path.exists(f) or os.path.exists(f + ".txt")


def addon_settings(data_dir=None):
    """Normal add-on settings, or the busy ones while bot_data/ADDON_BUSY exists."""
    if addon_busy(data_dir):
        return dict(C.ADDON_BUSY, busy=True)
    return {"rsi_level": C.ADDON_RSI_LEVEL, "exit": "sma5", "trend_filter": True, "alloc": C.ADDON_ALLOC,
            "max_total": C.ADDON_MAX_TOTAL, "busy": False}


def addon_legs(data_dir=None):
    """The experimental add-on's legs (never a symbol that is already a main leg)."""
    main = {leg["symbol"] for leg in C.DAILY_LEGS}
    a = addon_settings(data_dir)
    return [{"symbol": s, "strategy": "RSI2", "asset": "stock", "vol_sizing": True, "group": "addon",
             "rsi_level": a["rsi_level"], "exit": a["exit"], "trend_filter": a["trend_filter"], "alloc": a["alloc"]}
            for s in C.ADDON_SYMBOLS if s not in main]


def addon_on(data_dir=None):
    m = addon_mode()
    if m is not None:
        return m in ("on", "busy")
    f = os.path.join(data_dir or C.DATA_DIR, C.ADDON_SWITCH_FILE)
    return bool(C.ADDON_ENABLED) or os.path.exists(f) or os.path.exists(f + ".txt")


def stock_window_open(now_utc):
    et = now_utc.tz_convert(NY)
    m = et.hour * 60 + et.minute
    return m >= _hm(C.DAILY_STOCK_AFTER_ET) or m <= _hm(C.DAILY_STOCK_BEFORE_ET)


def crypto_window_open(now_utc):
    return now_utc.hour * 60 + now_utc.minute >= _hm(C.DAILY_CRYPTO_AFTER_UTC)


class DailyEngine:
    def __init__(self, broker, data_dir=None):
        self.broker = broker
        d = data_dir or C.DATA_DIR
        os.makedirs(d, exist_ok=True)
        self.data_dir = d
        self.state_path = os.path.join(d, "daily_state.json")
        self.journal_path = os.path.join(d, "daily_trades.csv")
        if not os.path.exists(self.journal_path):
            with open(self.journal_path, "w", newline="") as fh:
                csv.writer(fh).writerow(JFIELDS)
        self._migrate_journal()
        self.st = {"legs": {}, "peak_equity": None, "halted": False, "mode": "running"}
        self.fresh = not os.path.exists(self.state_path)          # no saved state: rebuilt from Alpaca in main()
        if not self.fresh:
            self.st = json.load(open(self.state_path))
        self.st.setdefault("mode", "running")
        for leg in C.DAILY_LEGS + addon_legs(self.data_dir):
            self.st["legs"].setdefault(leg["symbol"], {"qty": 0.0, "entry_date": None, "entry_price": None,
                                                        "pending": None, "last_bar": None})

    def _migrate_journal(self):
        """Journals written before the add-on existed have no 'group' column: add it (old trades = core)."""
        with open(self.journal_path, newline="") as fh:
            rows = list(csv.reader(fh))
        if rows and rows[0] != JFIELDS:
            old, tmp = rows[0], self.journal_path + ".tmp"
            with open(tmp, "w", newline="") as fh:
                w = csv.DictWriter(fh, JFIELDS)
                w.writeheader()
                for r in rows[1:]:
                    d = dict(zip(old, r))
                    d.setdefault("group", "core")
                    w.writerow({k: d.get(k, "") for k in JFIELDS})
            os.replace(tmp, self.journal_path)

    # ---- experimental add-on -------------------------------------------------------------------
    def addon_on(self):
        return addon_on(self.data_dir)

    def legs_to_run(self):
        """Main legs, plus the add-on legs while it is on. After it is switched off, an add-on leg keeps being
        looked after until its position (or waiting order) is gone, so nothing is left open and forgotten."""
        on = self.addon_on()
        held = lambda leg: self.st["legs"][leg["symbol"]]["qty"] > 0 or self.st["legs"][leg["symbol"]]["pending"]
        off_main = [leg for leg in C.DAILY_LEGS if not leg.get("enabled", True) and held(leg)]   # exits only
        return active_legs() + off_main + [leg for leg in addon_legs(self.data_dir)
                                if on or self.st["legs"][leg["symbol"]]["qty"] > 0
                                or self.st["legs"][leg["symbol"]]["pending"]]

    def addon_exposure(self):
        """Dollar value of all add-on positions plus add-on buy orders still waiting for the open."""
        tot = 0.0
        for leg in addon_legs(self.data_dir):
            s = self.st["legs"][leg["symbol"]]
            tot += s["qty"] * (s.get("last_close") or s.get("entry_price") or 0.0)
            if s["pending"] and s["pending"]["side"] == "buy":
                tot += s["pending"].get("value", 0.0)
        return tot

    def stock_buys_waiting(self):
        """Dollar value of this bot's stock buy orders still waiting for the open."""
        assets = {leg["symbol"]: leg["asset"] for leg in C.DAILY_LEGS + addon_legs(self.data_dir)}
        return sum(s["pending"].get("value", 0.0) for sym, s in self.st["legs"].items()
                   if s["pending"] and s["pending"]["side"] == "buy" and assets.get(sym) == "stock")

    def _stock_room(self, acct, default):
        """What a new stock order may use: 95% of Alpaca's live buying power, and never more than the overnight
        (Reg T, 2x) limit less the buy orders this bot already has waiting for the open."""
        bp = acct.get("margin_buying_power", default)
        overnight = acct.get("overnight_buying_power")
        if overnight is not None:
            bp = min(bp, overnight - self.stock_buys_waiting())
        return 0.95 * bp

    def _book_fills(self, skip=None):
        """Book the fills since the last pass for every leg with an order out, so that waiting orders and open
        positions are counted as they are now before a new order is sized."""
        for leg in C.DAILY_LEGS + addon_legs(self.data_dir):
            if leg["symbol"] != skip and self.st["legs"][leg["symbol"]]["pending"]:
                try:
                    self.reconcile(leg)
                except Exception as e:
                    log.error("%s: %s", leg["symbol"], e, exc_info=True)

    def _main_stock_legs_decided(self, bar_date):
        return all(self.st["legs"][leg["symbol"]]["last_bar"] == bar_date
                   for leg in active_legs() if leg["asset"] == "stock")

    def process_addon(self, batch):
        """batch: [(leg, bars)] for the add-on legs due now. Fills since the last pass are booked and today's
        closes noted first (the total cap is measured on them), then the legs are decided lowest RSI(2) first,
        as in the simulation."""
        self._book_fills()                                       # this morning's fills, before the cap is measured
        ranked = []
        for leg, bars in batch:
            if len(bars) < 210:
                continue
            c = bars["close"].to_numpy()
            self.st["legs"][leg["symbol"]]["last_close"] = float(c[-1])
            r = rsi(c, 2)[-1]
            ranked.append((r if r == r else 1e9, leg, bars))
        for _, leg, bars in sorted(ranked, key=lambda z: z[0]):
            try:
                self.process(leg, bars)
            except Exception as e:
                log.error("%s: %s", leg["symbol"], e, exc_info=True)

    def status_line(self):
        def one(leg):
            s = self.st["legs"][leg["symbol"]]
            return f"{leg['symbol']} {'IN' if s['qty'] > 0 else 'flat'} (checked {s['last_bar'] or '-'})"
        held = [leg["symbol"] for leg in addon_legs(self.data_dir) if self.st["legs"][leg["symbol"]]["qty"] > 0]
        if self.addon_on():
            extra = f"add-on ON{' (busy)' if addon_busy(self.data_dir) else ''}: {len(held)} open" + (f" ({', '.join(held)})" if held else "")
        else:
            extra = "add-on off" + (f", still holding {', '.join(held)} until their exit" if held else "")
        return ", ".join(one(leg) for leg in active_legs()) + " | " + extra

    def status_data(self, equity):
        held = [leg["symbol"] for leg in addon_legs(self.data_dir) if self.st["legs"][leg["symbol"]]["qty"] > 0]
        addon = ("ON" + (" (busy)" if addon_busy(self.data_dir) else "")) if self.addon_on() else "off"
        return {"equity": equity, "addon": f"{addon}, {len(held)} open", "addon_open": held,
                "mode": self.st.get("mode", "running"),
                "legs": [(leg["symbol"], self.st["legs"][leg["symbol"]]["qty"] > 0) for leg in active_legs()]}

    def save(self):
        tmp = self.state_path + ".tmp"
        json.dump(self.st, open(tmp, "w"), indent=1)
        os.replace(tmp, self.state_path)

    def _journal(self, sym, strat, s, exit_date, exit_px, note="", group="core"):
        ret = (exit_px / s["entry_price"] - 1) * 100 if s["entry_price"] else None
        with open(self.journal_path, "a", newline="") as fh:
            csv.DictWriter(fh, JFIELDS).writerow({
                "symbol": sym, "strategy": strat, "entry_date": s["entry_date"], "entry_price": s["entry_price"],
                "exit_date": exit_date, "exit_price": exit_px, "qty": s["qty"],
                "return_pct": None if ret is None else round(ret, 3),
                "pnl_usd": None if ret is None else round((exit_px - s["entry_price"]) * s["qty"], 2), "note": note,
                "group": group})

    def reconcile(self, leg):
        sym, s = leg["symbol"], self.st["legs"][leg["symbol"]]
        p = s["pending"]
        if not p:
            return True
        o = self.broker.order(p["id"])
        if o["status"] == "filled":
            if p["side"] == "buy":
                s.update(qty=o["filled_qty"], entry_price=o["filled_avg_price"], entry_date=o["filled_date"])
                log.info("%s bought %.6f @ %.2f", sym, s["qty"], s["entry_price"],
                         extra=ev("fill", side="buy", symbol=sym, qty=s["qty"], price=s["entry_price"],
                                  date=s["entry_date"], group=leg.get("group", "core")))
            else:
                self._journal(sym, leg["strategy"], s, o["filled_date"], o["filled_avg_price"],
                              group=leg.get("group", "core"))
                px, ent = o["filled_avg_price"], s["entry_price"]
                days = None
                try:
                    days = (pd.Timestamp(o["filled_date"]) - pd.Timestamp(s["entry_date"])).days
                except Exception:
                    pass
                log.info("%s sold %.6f @ %.2f (entry %.2f)", sym, s["qty"], px, ent or 0.0,
                         extra=ev("fill", side="sell", symbol=sym, qty=s["qty"], price=px, entry_price=ent,
                                  pnl=None if not ent else (px - ent) * s["qty"],
                                  ret=None if not ent else (px / ent - 1) * 100, days=days,
                                  group=leg.get("group", "core")))
                s.update(qty=0.0, entry_price=None, entry_date=None)
            s["pending"] = None
        elif o["status"] in ("canceled", "expired", "rejected"):
            log.warning("%s %s order %s ended %s without a fill", sym, p["side"], p["id"], o["status"])
            s["pending"] = None
            if p["side"] == "sell" and s["qty"] > 0:
                # never leave a position without its exit: send the sell again (fills at the next open)
                try:
                    oid = self.broker.submit(sym, "sell", s["qty"], leg["asset"])
                    s["pending"] = {"id": oid, "side": "sell", "signal_date": p["signal_date"], "resent": True}
                    log.warning("%s sell order sent again", sym)
                except Exception as e:
                    log.error("%s: could not send the sell again (%s); it is retried at the next check", sym, e)
            elif p["side"] == "buy":
                log.warning("%s buy signal of %s skipped (order not filled); the next signal is taken as usual",
                            sym, p["signal_date"])
        else:
            return False                                         # still waiting for the open
        self.save()
        return True

    def process(self, leg, bars: pd.DataFrame):
        """bars: completed daily candles (index = date, ascending) with at least ~220 rows."""
        sym, strat, s = leg["symbol"], leg["strategy"], self.st["legs"][leg["symbol"]]
        if not self.reconcile(leg) or len(bars) < 210:
            return
        last = str(pd.Timestamp(bars.index[-1]).date())
        if s["last_bar"] == last:
            return
        addon = leg.get("group") == "addon"
        if addon and not self._main_stock_legs_decided(last):
            return                                               # main legs first; tried again on the next pass
        ent, ex = signals(bars["close"].to_numpy(), strat, leg.get("rsi_level", 5), leg.get("exit", "sma5"),
                          leg.get("trend_filter", True))
        close = float(bars["close"].iloc[-1])
        s["last_close"] = close
        acct = self.broker.account()
        self.st["peak_equity"] = max(self.st["peak_equity"] or 0.0, acct["equity"])
        if acct["equity"] < (1 - C.DAILY_MAX_DRAWDOWN_HALT) * self.st["peak_equity"] and not self.st["halted"]:
            self.st["halted"] = True
            log.warning("equity %.2f is %.0f%% below its peak: no new positions until you reset 'halted' in %s",
                        acct["equity"], 100 * C.DAILY_MAX_DRAWDOWN_HALT, self.state_path)
        if s["qty"] > 0 and ex[-1]:
            if self._clash(sym, "sell", s["qty"]):
                s["last_bar"] = last
                self.save()
                return
            oid = self.broker.submit(sym, "sell", s["qty"], leg["asset"])
            s["pending"] = {"id": oid, "side": "sell", "signal_date": last}
            log.info("%s %s EXIT signal on %s close %.2f: selling %s", sym, strat, last, close, s["qty"],
                     extra=ev("order", side="sell", symbol=sym, strategy=strat, qty=s["qty"], close=close,
                              entry_price=s["entry_price"], signal_date=last, asset=leg["asset"],
                              group=leg.get("group", "core")))
        elif s["qty"] == 0 and ent[-1]:
            if not leg.get("enabled", True):
                log.info("%s %s entry signal on %s ignored: this leg is switched off", sym, strat, last)
            elif self.st["halted"]:
                log.warning("%s %s entry signal on %s ignored: drawdown halt", sym, strat, last)
            elif self.st.get("mode", "running") != "running":
                log.info("%s %s entry signal on %s ignored: trading is %s from Telegram", sym, strat, last,
                         self.st["mode"])
            elif addon and not self.addon_on():
                log.info("%s add-on entry signal on %s ignored: the add-on is switched off", sym, last)
            else:
                self._book_fills(skip=sym)
                scale = vol_scale(bars["close"].to_numpy()) if leg.get("vol_sizing") else 1.0
                value = leg.get("alloc", C.DAILY_ALLOC) * scale * acct["equity"]
                if leg["asset"] == "crypto":
                    value = min(value, 0.95 * acct["buying_power"])
                    qty = math.floor(value / close * 1e6) / 1e6
                else:
                    room = self._stock_room(acct, value)
                    why = "Alpaca buying power"
                    if addon:                                    # all add-on positions together stay under the cap
                        cap_room = addon_settings(self.data_dir)["max_total"] * acct["equity"] - self.addon_exposure()
                        if cap_room < room:
                            room, why = cap_room, "add-on total cap"
                    if value > room:
                        (log.info if why == "add-on total cap" else log.warning)(
                            "%s position trimmed from $%.0f to $%.0f (%s)", sym, value, max(room, 0.0), why)
                        value = max(room, 0.0)
                    qty = float(math.floor(value / close))
                if qty > 0 and self._clash(sym, "buy", qty):
                    pass
                elif qty > 0:
                    oid = self.broker.submit(sym, "buy", qty, leg["asset"])
                    s["pending"] = {"id": oid, "side": "buy", "signal_date": last, "value": qty * close}
                    log.info("%s %s%s ENTRY signal on %s close %.2f: buying %s (%.1f%% of equity, volatility scale %.2f)",
                             sym, strat, " add-on" if addon else "", last, close, qty,
                             100 * qty * close / acct["equity"], scale,
                             extra=ev("order", side="buy", symbol=sym, strategy=strat, qty=qty, close=close,
                                      value=qty * close, pct=100 * qty * close / acct["equity"], scale=scale,
                                      signal_date=last, asset=leg["asset"], group=leg.get("group", "core")))
                elif addon:
                    log.info("%s add-on entry signal on %s skipped: no room left (total cap or buying power)", sym, last)
                else:
                    log.warning("%s entry signal but size rounds to zero", sym)
        s["last_bar"] = last
        self.save()
        if leg["asset"] == "crypto":                              # market order: usually filled already
            time.sleep(0 if isinstance(self.broker, FakeDailyBroker) else 2)
            self.reconcile(leg)

    def _clash(self, sym, side, qty):
        """Checks Alpaca just before an order. True (and no order) when Alpaca already has an open order for the
        symbol, or for a buy a position the bot does not know about, or for a sell less than the bot thinks it
        holds: the sign of a second copy of this bot running on the same account (PC + cloud), or of a hand
        trade. Sending anyway could double a position, or sell short."""
        try:
            k = sym.replace("/", "")
            held = self.broker.positions().get(k, {}).get("qty", 0.0)
            waiting = [o for o in self.broker.open_orders() if o["symbol"].replace("/", "") == k]
        except Exception as e:
            log.warning("%s: could not check Alpaca before the %s (%s); sending it anyway", sym, side, e)
            return False
        why = None
        if waiting:
            why = f"Alpaca already has an open {waiting[0]['side']} order for {sym}"
        elif side == "buy" and held > 0:
            why = f"Alpaca already holds {held:g} {sym} that this bot did not buy"
        elif side == "sell" and held + 1e-9 < qty:
            why = f"Alpaca holds {held:g} {sym}, less than the {qty:g} this bot would sell"
        if why:
            log.error("%s %s NOT sent: %s. Is the bot running in two places (PC and cloud)? Stop one of them. "
                      "Delete the state file (or redeploy) to rebuild it from Alpaca.", sym, side, why)
            return True
        return False

    def sync_from_broker(self):
        """Rebuild the state from Alpaca when there is no saved state file (a fresh Koyeb deploy, a new folder).

        For each leg the bot runs (the main legs that are on, and the add-on legs): the position Alpaca holds
        (quantity, average entry price, the date of the last filled buy) and any order still open. Positions in
        other symbols are left alone. The highest equity of the last year is restored for the drawdown halt.
        Trades already closed are not rebuilt: their history is in Alpaca (and in Telegram)."""
        mine = {leg["symbol"]: leg for leg in active_legs() + addon_legs(self.data_dir)}
        key = lambda sym: sym.replace("/", "")
        positions = self.broker.positions()
        orders = self.broker.open_orders()
        found = []
        for sym, leg in mine.items():
            s = self.st["legs"][sym]
            p = positions.get(key(sym))
            if p and p["qty"] > 0:
                s.update(qty=p["qty"], entry_price=p["avg_entry_price"],
                         entry_date=self.broker.last_buy_date(sym) or str(pd.Timestamp.now(tz=NY).date()))
                found.append(f"{sym} {p['qty']:g} @ {p['avg_entry_price']:.2f}")
            mine_orders = [o for o in orders if key(o["symbol"]) == key(sym)]
            if mine_orders:
                o = mine_orders[0]
                s["pending"] = {"id": o["id"], "side": o["side"], "signal_date": o["date"],
                                "value": o["qty"] * (o.get("price") or s.get("last_close") or s["entry_price"] or 0.0),
                                "synced": True}
                found.append(f"{sym} {o['side']} order {o['qty']:g} waiting")
                if len(mine_orders) > 1:
                    log.warning("%s has %d open orders in Alpaca; the bot follows the newest only", sym, len(mine_orders))
        others = sorted(set(positions) - {key(x) for x in mine})
        try:
            peak = self.broker.peak_equity()
        except Exception as e:
            log.warning("could not read the equity history (%s); the drawdown halt starts from today's equity", e)
            peak = None
        eq = self.broker.account()["equity"]
        self.st["peak_equity"] = max(peak or 0.0, eq)
        self.save()
        log.info("no saved state: rebuilt from Alpaca. %s. Peak equity $%.2f.%s",
                 "Open: " + "; ".join(found) if found else "No open positions or orders for the bot's symbols",
                 self.st["peak_equity"],
                 f" Not the bot's, left alone: {', '.join(others)}." if others else "",
                 extra=ev("startup_part", rebuilt=True, open=found, others=others, peak=self.st["peak_equity"]))

    def set_mode(self, mode):
        """running / paused / stopped. Stopping cancels the orders still waiting."""
        old = self.st.get("mode", "running")
        self.st["mode"] = mode
        if mode == "stopped":
            self.cancel_pending()
        self.save()
        return old

    def status_text(self, equity):
        """The /status reply (HTML)."""
        import html as _h
        mode = self.st.get("mode", "running")
        icon = {"running": "▶️", "paused": "⏸", "stopped": "⏹"}.get(mode, "")
        lines = [f"<b>{icon} Trading {mode.upper()}</b>", f"Equity: <b>${equity:,.2f}</b>"]
        if self.st.get("halted"):
            lines.append("🚨 Drawdown halt is ON (no new positions)")
        held, waiting = [], []
        for sym, s in self.st["legs"].items():
            if s["qty"] > 0:
                held.append(f"• {_h.escape(sym)}: {s['qty']:g} @ ${s['entry_price'] or 0:,.2f} since {s['entry_date']}")
            if s["pending"]:
                waiting.append(f"• {_h.escape(sym)}: {s['pending']['side']} order waiting")
        lines.append("<b>Positions</b>\n" + ("\n".join(held) if held else "none"))
        lines.append("<b>Orders waiting</b>\n" + ("\n".join(waiting) if waiting else "none"))
        addon = ("ON" + (" (busy)" if addon_busy(self.data_dir) else "")) if self.addon_on() else "off"
        checked = ", ".join(f"{leg['symbol']} {self.st['legs'][leg['symbol']]['last_bar'] or '-'}"
                            for leg in active_legs())
        lines += [f"Add-on: {addon}", f"Last daily check: {checked}"]
        return "\n\n".join(lines)

    def cancel_pending(self):
        for sym, s in self.st["legs"].items():
            if s["pending"]:
                self.broker.cancel(s["pending"]["id"])
                log.info("%s pending %s order cancelled", sym, s["pending"]["side"])
                s["pending"] = None
        self.save()


# ------------------------------------------------------------------ brokers
def with_timeout(client, seconds=20):
    """alpaca-py waits for ever when a request gets no answer; then the whole bot would hang without a word."""
    import functools
    client._session.request = functools.partial(client._session.request, timeout=seconds)
    return client


class AlpacaDailyBroker:
    def __init__(self, key, secret):
        if C.PAPER_ONLY is not True:
            raise SystemExit("PAPER_ONLY must be True.")
        from alpaca.trading.client import TradingClient
        self.c = with_timeout(TradingClient(key, secret, paper=True))
        a = self.c.get_account()
        if not str(a.account_number).startswith("PA"):
            raise SystemExit(f"Account {a.account_number} does not look like a paper account. Stopping.")
        log.info("connected to Alpaca PAPER account %s, equity $%s", a.account_number, a.equity,
                 extra=ev("startup_part", account=str(a.account_number), equity=float(a.equity)))

    def account(self):
        a = self.c.get_account()
        # buying_power is Alpaca's live figure, but it can be the 4x intraday one. Positions here are held
        # overnight, so the engine also keeps inside the overnight (Reg T, 2x) limit: see DailyEngine._stock_room.
        regt = getattr(a, "regt_buying_power", None)
        return {"equity": float(a.equity), "buying_power": float(a.non_marginable_buying_power),
                "margin_buying_power": float(a.buying_power),
                "overnight_buying_power": None if regt is None else float(regt)}

    def submit(self, sym, side, qty, asset):
        from alpaca.trading.enums import OrderSide, TimeInForce
        from alpaca.trading.requests import MarketOrderRequest
        # Stocks: a plain DAY market order sent after the close is queued and filled at the next open. (Market-on-
        # open "OPG" orders were dropped on 2026-12-14: the paper account expired all three of the first ones.)
        tif = TimeInForce.DAY if asset == "stock" else TimeInForce.GTC
        o = self.c.submit_order(MarketOrderRequest(symbol=sym, qty=qty, time_in_force=tif,
                                                   side=OrderSide.BUY if side == "buy" else OrderSide.SELL))
        return str(o.id)

    def order(self, oid):
        o = self.c.get_order_by_id(oid)
        st = o.status.value if hasattr(o.status, "value") else str(o.status)
        return {"status": st, "filled_qty": float(o.filled_qty or 0),
                "filled_avg_price": float(o.filled_avg_price) if o.filled_avg_price else None,
                "filled_date": str(pd.Timestamp(o.filled_at).date()) if o.filled_at else None}

    def cancel(self, oid):
        try:
            self.c.cancel_order_by_id(oid)
        except Exception as e:
            log.info("cancel %s: %s", oid, e)

    # used only to rebuild the state on a fresh start (DailyEngine.sync_from_broker)
    def positions(self):
        return {p.symbol: {"qty": float(p.qty), "avg_entry_price": float(p.avg_entry_price)}
                for p in self.c.get_all_positions()}

    def open_orders(self):
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest
        out = []
        for o in self.c.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=500)):
            side = o.side.value if hasattr(o.side, "value") else str(o.side)
            out.append({"id": str(o.id), "symbol": o.symbol, "side": side, "qty": float(o.qty or 0),
                        "date": str(pd.Timestamp(o.submitted_at).tz_convert(NY).date()) if o.submitted_at else None,
                        "price": None})
        out.sort(key=lambda o: o["date"] or "", reverse=True)
        return out

    def last_buy_date(self, sym):
        from alpaca.trading.enums import OrderSide, QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest
        for o in self.c.get_orders(GetOrdersRequest(status=QueryOrderStatus.CLOSED, symbols=[sym], side=OrderSide.BUY,
                                                    limit=50, direction="desc")):
            if o.filled_at:
                return str(pd.Timestamp(o.filled_at).tz_convert(NY).date())
        return None

    def peak_equity(self):
        from alpaca.trading.requests import GetPortfolioHistoryRequest
        h = self.c.get_portfolio_history(GetPortfolioHistoryRequest(period="1A", timeframe="1D"))
        vals = [float(v) for v in (h.equity or []) if v]
        return max(vals) if vals else None


class FakeDailyBroker:
    """Orders fill at the next daily open the test harness (or dry run) feeds in with on_open()."""

    def __init__(self, cash=50_000.0):
        self.cash, self.pos, self.orders, self.n, self.last = cash, {}, {}, 0, {}

    def account(self):
        eq = self.cash + sum(q * self.last.get(s, 0) for s, q in self.pos.items())
        waiting = sum(o["qty"] * self.last.get(o["sym"], 0) for o in self.orders.values()
                      if o["status"] == "new" and o["side"] == "buy")
        return {"equity": eq, "buying_power": self.cash - waiting,
                "margin_buying_power": 2 * eq - (eq - self.cash) - waiting}

    def submit(self, sym, side, qty, asset):
        if side == "sell" and qty > self.pos.get(sym, 0) + 1e-9:
            raise RuntimeError("would sell more than held")
        self.n += 1
        oid = f"d{self.n}"
        self.orders[oid] = {"sym": sym, "side": side, "qty": qty, "status": "new", "filled_qty": 0.0,
                            "filled_avg_price": None, "filled_date": None}
        log.info("[dry run] %s %s %s at the next open", side.upper(), qty, sym)
        return oid

    def on_open(self, sym, date, price):
        for o in self.orders.values():
            if o["sym"] == sym and o["status"] == "new":
                sg = 1 if o["side"] == "buy" else -1
                self.pos[sym] = self.pos.get(sym, 0.0) + sg * o["qty"]
                self.cash -= sg * o["qty"] * price
                o.update(status="filled", filled_qty=o["qty"], filled_avg_price=price, filled_date=str(date))
        self.last[sym] = price

    def on_close(self, sym, price):
        self.last[sym] = price

    def order(self, oid):
        return dict(self.orders[oid])

    def positions(self):
        return {s.replace("/", ""): {"qty": q, "avg_entry_price": self.last.get(s, 0.0)}
                for s, q in self.pos.items() if q > 0}

    def open_orders(self):
        return [{"id": oid, "symbol": o["sym"], "side": o["side"], "qty": o["qty"], "date": None, "price": None}
                for oid, o in self.orders.items() if o["status"] == "new"]

    def last_buy_date(self, sym):
        return None

    def peak_equity(self):
        return None

    def cancel(self, oid):
        if self.orders[oid]["status"] == "new":
            self.orders[oid]["status"] = "canceled"


# ------------------------------------------------------------------ data
class AlpacaDailyData:
    def __init__(self, key, secret):
        from alpaca.data.historical import CryptoHistoricalDataClient, StockHistoricalDataClient
        self.stock = with_timeout(StockHistoricalDataClient(key, secret))
        self.crypto = with_timeout(CryptoHistoricalDataClient(key, secret))

    def stock_daily(self, sym, now):
        from alpaca.data.enums import Adjustment, DataFeed
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame
        start = now - pd.Timedelta(days=C.DAILY_HISTORY_DAYS)
        end = now - pd.Timedelta(minutes=16)                       # free plan: SIP data older than 15 minutes
        for feed in (DataFeed.SIP, DataFeed.IEX):
            try:
                df = self.stock.get_stock_bars(StockBarsRequest(
                    symbol_or_symbols=sym, timeframe=TimeFrame.Day, start=start.to_pydatetime(),
                    end=end.to_pydatetime(), adjustment=Adjustment.SPLIT, feed=feed)).df
                break
            except Exception as e:
                log.warning("%s daily bars via %s failed: %s", sym, feed, e)
                df = None
        if df is None or df.empty:
            return pd.DataFrame()
        x = df.xs(sym, level=0)[["open", "high", "low", "close"]].astype(float)
        x.index = pd.DatetimeIndex(x.index).tz_convert(NY).normalize().tz_localize(None)
        today = now.tz_convert(NY)
        if today.hour * 60 + today.minute < 16 * 60 + 15:          # today's session not finished yet
            x = x[x.index < today.normalize().tz_localize(None)]
        return x

    def crypto_daily(self, sym, now):
        from alpaca.data.requests import CryptoBarsRequest
        from alpaca.data.timeframe import TimeFrame
        start = (now - pd.Timedelta(days=C.DAILY_HISTORY_DAYS)).floor("D")
        df = self.crypto.get_crypto_bars(CryptoBarsRequest(
            symbol_or_symbols=sym, timeframe=TimeFrame.Hour, start=start.to_pydatetime(), end=now.to_pydatetime())).df
        if df.empty:
            return pd.DataFrame()
        h = df.xs(sym, level=0)
        h.index = pd.DatetimeIndex(h.index).tz_convert("UTC")
        d = h.groupby(h.index.floor("D")).agg(open=("open", "first"), high=("high", "max"), low=("low", "min"),
                                              close=("close", "last"))
        d = d[d.index < now.floor("D")]                             # completed UTC days only
        d.index = d.index.tz_localize(None)
        return d


# ------------------------------------------------------------------ main loop
def setup_logging():
    os.makedirs(C.DATA_DIR, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    for h in (RotatingFileHandler(os.path.join(C.DATA_DIR, "daily_bot.log"), maxBytes=5_000_000, backupCount=5),
              logging.StreamHandler(sys.stdout)):
        h.setFormatter(fmt)
        log.addHandler(h)
    log.setLevel(logging.INFO)
    import telegram_log
    return telegram_log.attach(log)


HELP = ("<b>Bot commands</b> (admins only)\n"
        "/status - equity, positions, waiting orders, mode\n"
        "/pause - no new positions; open ones are still sold by their exit rule\n"
        "/stop - no orders at all; waiting orders are cancelled; positions stay open\n"
        "/start - resume normal trading\n"
        "/id - your Telegram user id (anyone)")


def handle_command(eng, broker, control, c):
    """Carries out one admin command from Telegram (called by the main loop, never by the poller thread)."""
    import tg_cards
    cmd, who, chat = c["cmd"], c["who"], c["chat"]
    if cmd == "help":
        control.reply(chat, HELP)
        return
    if cmd == "status":
        control.reply(chat, eng.status_text(broker.account()["equity"]))
        return
    target = {"pause": "paused", "stop": "stopped", "start": "running"}.get(cmd)
    if target is None:
        return
    old = eng.st.get("mode", "running")
    if cmd == "start" and old == "running":
        control.reply(chat, "▶️ Already running.\n\n" + HELP)
        return
    if old == target:
        control.reply(chat, f"Already {target}.")
        return
    eng.set_mode(target)
    pin_error = control.save_mode(target, who, tg_cards.stamp())
    what = {"paused": "No new positions. Open positions are still sold by their exit rule.",
            "stopped": "No orders at all. Waiting orders were cancelled. Open positions stay in Alpaca.",
            "running": "Trading normally again."}[target]
    note = "" if pin_error is None else (f" Could not pin the mode in the channel ({pin_error}); if the bot "
                                         f"restarts it may forget this. Give the bot the right to pin messages.")
    log.warning("trading %s by %s from Telegram (was %s). %s%s", target.upper(), who, old, what, note,
                extra=ev("control", mode=target, old=old, who=who, text=what, note=note.strip()))
    icon = {"running": "▶️", "paused": "⏸", "stopped": "⏹"}[target]
    control.reply(chat, f"{icon} <b>Trading {target.upper()}</b>\n{what}" + (f"\n\n⚠️{note}" if note else ""))


def _stop_on_sigterm(*_):
    raise KeyboardInterrupt   # docker stop / restart -> same clean exit as Ctrl+C


def main():
    import signal
    signal.signal(signal.SIGTERM, _stop_on_sigterm)
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    import envfile
    envfile.load()                          # .env on your PC; on Koyeb the service's variables are already set
    C.DATA_DIR = os.environ.get("BOT_DATA_DIR") or C.DATA_DIR
    os.chdir(C.ROOT)                        # STOP_DAILY lives in the project folder
    tg = setup_logging()
    port = os.environ.get("PORT", "").strip()
    if port:
        import health
        health.start(port)
        log.info("answering on port %s (needed by a web service); a background worker needs no port", port,
                 extra=ev("startup_part", port=port))
        if os.environ.get("RENDER"):
            log.warning("running as a Render WEB service: on Render's Free plan it is paused after 15 minutes "
                        "without web visits and then cannot trade. Use a Background Worker (render.yaml).",
                        extra=ev("startup_part", render_web=True))
    from alpaca_keys import get_keys
    k, s = get_keys()                       # asked once, then remembered
    try:
        broker = FakeDailyBroker() if a.dry_run else AlpacaDailyBroker(k, s)
        data = AlpacaDailyData(k, s)
        eng = DailyEngine(broker)
        if eng.fresh and not a.dry_run:
            eng.sync_from_broker()
    except Exception as e:
        # wrong keys, Alpaca down, no internet: say so plainly, then wait before the restart (Docker / Koyeb
        # restart the bot) so a lasting problem does not flood the log and Telegram
        log.error("could not start: %s. Check the Alpaca PAPER keys and https://status.alpaca.markets. "
                  "Trying again in 5 minutes.", str(e).strip())
        if tg:
            tg.close()
        time.sleep(START_RETRY_SECONDS)
        raise SystemExit(1)
    control = None
    admins = None
    if tg and not a.dry_run:
        import telegram_control
        admins = telegram_control.parse_admins(os.environ.get("TELEGRAM_ADMINS", ""))
        # the bot always listens, so a command without TELEGRAM_ADMINS gets an answer saying why it is not used
        control = telegram_control.Control(os.environ["TELEGRAM_BOT_TOKEN"].strip(), admins,
                                           os.environ.get("TELEGRAM_CHAT_ID", "").strip())
        if eng.fresh:                           # no state file (cloud deploy): the mode pinned in the channel
            pinned = control.load_mode()
            if pinned:
                eng.st["mode"] = pinned
                eng.save()
        control.start()
    mode = eng.st.get("mode", "running")
    log.info("trading mode: %s; Telegram commands %s", mode,
             f"on for {len(admins)} admin(s)" if admins else "off (set TELEGRAM_ADMINS)",
             extra=ev("startup_part", mode=mode, admins=len(admins) if admins else 0))
    host = os.environ.get("BOT_NAME") or "this computer"
    legs_text = ", ".join(f"{x['strategy']} on {x['symbol']}" for x in active_legs())
    log.info("daily bot running on %s (%s): %s, %.0f%% of equity per position",
             host, "DRY RUN" if a.dry_run else "ALPACA PAPER", legs_text, 100 * C.DAILY_ALLOC,
             extra=ev("startup_part", host=host + (" · DRY RUN" if a.dry_run else ""), legs=legs_text,
                      size=f"{100 * C.DAILY_ALLOC:.0f}% of equity per position (x volatility scale)"))
    addon_state = (eng.addon_on(), addon_busy(eng.data_dir))

    def addon_text():
        a = addon_settings(eng.data_dir)
        return ("%s%s (%d extra ETFs, RSI(2) <= %s, %.1f%% of equity each, %.0f%% in total at most)" % (
            "ON" if eng.addon_on() else "OFF", ", BUSY mode" if a["busy"] else "", len(addon_legs(eng.data_dir)),
            a["rsi_level"], 100 * a["alloc"], 100 * a["max_total"]))
    log.info("experimental add-on is %s%s", addon_text(), "" if addon_state[0] else
             "; switch it on with ADDON_MODE=on (or scripts\\addon_on.bat when ADDON_MODE is empty)",
             extra=ev("started", addon=addon_text(),
                      open=[f"{x['symbol']} {eng.st['legs'][x['symbol']]['qty']:g} @ "
                            f"{eng.st['legs'][x['symbol']]['entry_price'] or 0:.2f}"
                            for x in active_legs() + addon_legs(eng.data_dir)
                            if eng.st["legs"][x["symbol"]]["qty"] > 0]))
    last_fetch = {}
    last_beat = 0.0
    try:
        while True:
            if port:
                health.beat()
            if time.time() - last_beat > 1800:
                try:
                    acct = broker.account()
                    log.info("heartbeat: equity $%.2f | %s", acct["equity"], eng.status_line(),
                             extra=ev("heartbeat", **eng.status_data(acct["equity"])))
                except Exception as e:
                    log.warning("heartbeat failed: %s", e)
                last_beat = time.time()
            if os.path.exists(STOP_FILE):
                eng.cancel_pending()
                os.remove(STOP_FILE)
                log.warning("STOP_DAILY file found: pending orders cancelled, positions kept. Exiting.")
                break
            if control:
                for c in control.pending():
                    try:
                        handle_command(eng, broker, control, c)
                    except Exception as e:
                        log.error("Telegram command /%s failed: %s", c["cmd"], e, exc_info=True)
                        control.reply(c["chat"], f"/{c['cmd']} failed: {e}")
            now = pd.Timestamp.now(tz="UTC")
            now_state = (eng.addon_on(), addon_busy(eng.data_dir))
            if now_state != addon_state:
                addon_state = now_state
                log.info("experimental add-on switched to %s%s", addon_text(),
                         ": entries start with the next daily check" if now_state[0]
                         else ": no new add-on entries; open add-on positions are closed by their normal exit",
                         extra=ev("addon_switch", state="ON" if now_state[0] else "off",
                                  text=addon_text() + (". Entries start with the next daily check." if now_state[0]
                                       else ". No new add-on entries; open ones close by their normal exit.")))
            batch = []
            for leg in ([] if eng.st.get("mode") == "stopped" else eng.legs_to_run()):
                sym = leg["symbol"]
                is_stock = leg["asset"] == "stock"
                if not (stock_window_open(now) if is_stock else crypto_window_open(now)):
                    continue
                if now - last_fetch.get(sym, pd.Timestamp(0, tz="UTC")) < pd.Timedelta(minutes=30):
                    continue
                last_fetch[sym] = now
                try:
                    bars = data.stock_daily(sym, now) if is_stock else data.crypto_daily(sym, now)
                    if isinstance(broker, FakeDailyBroker) and len(bars):
                        broker.on_close(sym, float(bars["close"].iloc[-1]))
                    if leg.get("group") == "addon":
                        batch.append((leg, bars))              # decided together, after the main legs
                    else:
                        eng.process(leg, bars)
                except Exception as e:
                    log.error("%s: %s", sym, e, exc_info=True)
            if batch:
                eng.process_addon(batch)
            for _ in range(60):                     # one pass a minute; Telegram commands answered within ~1 s
                if control and not control.commands.empty():
                    break
                time.sleep(1)
    except KeyboardInterrupt:
        log.info("stopped (Ctrl+C, docker stop or a new deploy); state saved, positions kept", extra=ev("stopped"))
    finally:
        eng.save()
        if control:
            control.stop()
        if tg:
            tg.close()                      # send the last lines before the container stops


if __name__ == "__main__":
    main()
