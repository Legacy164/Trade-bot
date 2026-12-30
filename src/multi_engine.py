"""The multi-strategy engine: decides, sizes and follows trades. It never looks at the clock or the internet itself
(multi_bot.py feeds it), so the replay test runs exactly the code that trades.

Lots      Every trade is a "lot" that belongs to one strategy (D, A or B). Several lots can share an ETF; Alpaca shows
          them as one position, the engine keeps them apart. A lot is REAL (orders at Alpaca) or a SHADOW: a signal
          that was not traded (opposite position open, no room, paused, watch-only ...) but is followed to its exit
          anyway, exactly as in the backtest, so the strategy's own rhythm is not disturbed.
Orders    Each order carries a client order id  mb-<strategy>-<symbol>-<signal time>-<kind>-<try>.  Alpaca accepts an id
          only once, so a second copy of the bot cannot send the same order twice, and after a restart without a disk
          the lots are rebuilt from these ids (rebuild()). Every order is saved before it is sent; when an answer is
          lost, the bot first asks Alpaca for that id before it decides anything else about the order.
Rules     1. never opposite positions in one ETF  2. all trades together at most MAX_EXPOSURE of equity
          3. an exit never sells more than Alpaca really holds, so it can never open a position by accident.
"""
import json
import logging
import math
import os

import pandas as pd

import config as C
from strategy import fade
from strategy.daily_rules import rsi, signals, vol_scale

log = logging.getLogger("dailybot")
NAMES = {"D": "Daily RSI2", "A": "ETF add-on RSI2", "B": "1-hour fade"}
PRIORITY = "DAB"
KEEP_CLOSED = 400
SPLITS = [n / d for n, d in ((2, 1), (3, 1), (4, 1), (5, 1), (8, 1), (10, 1), (20, 1), (3, 2), (1, 2), (1, 3), (1, 4), (1, 5),
                             (1, 8), (1, 10), (1, 20))]


def scale_lot(lot, r):
    """Puts an open trade on the new terms after a split of r new shares for one old share."""
    lot["qty"], lot["q1"] = int(round(lot["qty"] * r)), int(round(lot["q1"] * r))
    for k in ("close", "entry", "stop", "tp", "risk", "peak"):
        if lot[k]:
            lot[k] /= r


class Refused(Exception):
    """Alpaca answered and said no (as opposed to a network problem, where the order may or may not have arrived)."""


def ev(name, **data):
    return {"event": name, "data": data}


def iso(t):
    return pd.Timestamp(t).tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ")


def tag(t):
    return pd.Timestamp(t).tz_convert("UTC").strftime("%Y%m%d%H%M")


def parse_cid(cid):
    """'mb-B-SPY-202612281530-E-0' -> (strat, sym, signal tag, kind, try) or None if it is not one of ours."""
    p = str(cid or "").split("-")
    return (p[1], p[2], p[3], p[4], int(p[5])) if len(p) == 6 and p[0] == "mb" and p[5].isdigit() else None


def leg_of(strat, sym):
    if strat == "D":
        leg = next(x for x in C.DAILY_LEGS if x["symbol"] == sym)
        return {"rsi_level": leg["rsi_level"], "exit": leg["exit"], "trend_filter": leg["trend_filter"],
                "alloc": C.DAILY_ALLOC}
    return {"rsi_level": C.ADDON_RSI_LEVEL, "exit": "sma5", "trend_filter": True, "alloc": C.ADDON_ALLOC}


DAILY = ([("D", x["symbol"]) for x in C.DAILY_LEGS if x["strategy"] == "RSI2" and x.get("enabled", True)]
         + [("A", s) for s in C.ADDON_SYMBOLS])
FADE = C.MULTI_FADE_SYMBOLS + C.MULTI_WATCH_SYMBOLS


class Engine:
    def __init__(self, broker, data_dir=None, max_exposure=None):
        self.broker = broker
        self.max_exposure = C.MULTI_MAX_EXPOSURE if max_exposure is None else max_exposure
        d = data_dir or C.DATA_DIR
        os.makedirs(d, exist_ok=True)
        self.path = os.path.join(d, "multi_state.json")
        self.st, self.fresh = self._empty(), True
        self.now, self._saved = None, None
        self.replaying = False                                   # rebuild(): history is walked through, no orders
        if os.path.exists(self.path):
            try:
                with open(self.path) as fh:
                    st = json.load(fh)
                if not isinstance(st, dict) or not isinstance(st.get("lots"), dict):
                    raise ValueError("not a state file")
                self.st.update(st)
                self.fresh = False
            except ValueError as e:                              # half written by a crash, or damaged
                log.warning("the saved state could not be read (%s); it is set aside and rebuilt from Alpaca", e)
                self.put_aside("damaged")

    @staticmethod
    def _empty():
        return {"account": None, "lots": {}, "closed": [], "done": {}, "used": {}, "late": [], "px": {}, "blocked": {},
                "mode": "running", "halted": False, "peak_equity": None, "warned": {}, "outbox": [], "odd": {}}

    def put_aside(self, why, keep=("mode",)):
        """Renames the state file and starts with an empty book (rebuilt from Alpaca by multi_bot.Runner.begin)."""
        if os.path.exists(self.path):
            os.replace(self.path, f"{self.path[:-5]}.{why}.json")
        old, self.st = self.st, self._empty()
        self.st.update({k: old[k] for k in keep})
        self.fresh, self._saved = True, None

    def save(self):
        text = json.dumps(self.st, indent=1)
        if text != self._saved:                                  # only when something changed
            tmp = self.path + ".tmp"
            with open(tmp, "w") as fh:
                fh.write(text)
            os.replace(tmp, self.path)
            self._saved = text

    # ---- looking at the book -------------------------------------------------------------------------
    def lots(self, sym=None, strat=None, real=None):
        return [x for x in self.st["lots"].values() if (sym is None or x["sym"] == sym)
                and (strat is None or x["strat"] == strat) and (real is None or x["real"] == real)]

    def _leaving(self, lot):
        return "X" in lot["orders"] or any(o["lot"] == lot["id"] and o["kind"] == "X" for o in self.st["outbox"])

    def exposure(self, strat=None):
        """Dollars in open trades and in entries on their way. Lots whose exit is already ordered do not count."""
        tot = 0.0
        for x in self.lots(real=True, strat=strat):
            if not self._leaving(x):
                tot += x["qty"] * (self.st["px"].get(x["sym"]) or x["entry"] or x["close"])
        return tot

    def net(self, sym):
        """Shares Alpaca should hold for this symbol (short = negative)."""
        return sum(x["side"] * x["qty"] for x in self.lots(sym, real=True) if x["status"] == "open")

    # ---- entries ---------------------------------------------------------------------------------------
    def _new_lot(self, strat, sym, side, t_signal, close, **extra):
        lot = {"id": f"{strat}-{sym}-{tag(t_signal)}", "strat": strat, "sym": sym, "side": side, "t": iso(t_signal),
               "close": float(close), "real": False, "why": None, "status": "wait", "qty": 0, "q1": 0, "h1": False,
               "h2": True, "entry": None, "t_entry": None, "stop": None, "tp": None, "risk": None, "peak": 0.0,
               "pnl": 0.0, "ret": 0.0, "orders": {}}
        lot.update(extra)
        self.st["lots"][lot["id"]] = lot
        return lot

    def enter(self, strat, sym, side, t_signal, close, share, why=None, equity=None, **extra):
        """Opens a lot. share = wanted share of equity. why = a reason not to trade it (it becomes a shadow).
        equity: when it was read already."""
        lid = f"{strat}-{sym}-{tag(t_signal)}"
        if lid in self.st["lots"] or any(x["id"] == lid for x in self.st["closed"]):
            return None
        self.st["px"][sym] = float(close)
        if self.replaying:
            return self._new_lot(strat, sym, side, t_signal, close, why="before the bot started", **extra)
        qty = 0
        if why is None:
            why = self._refuse(sym, side)
        if why is None:
            equity = self.broker.account()["equity"] if equity is None else equity
            self._drawdown(equity)
            if self.st["halted"]:
                why = "drawdown halt"
        if why is None:
            want = share * equity
            room = self.max_exposure * equity - self.exposure()
            if strat == "A":
                room = min(room, C.ADDON_MAX_TOTAL * equity - self.exposure("A"))
            value = min(want, room)
            if value < 0.002 * equity:
                why = f"no room: {100 * self.exposure() / equity:.0f}% of the account is already in trades"
            else:
                qty = value / close
                qty = int(qty + 0.5) if strat == "B" and value == want else math.floor(qty)
                if qty < 1:
                    why = "the position would be smaller than one share"
        lot = self._new_lot(strat, sym, side, t_signal, close, **extra)       # last: a network error above changes nothing
        if why is not None:
            lot["why"] = why
            log.info("%s %s %s signal at %.2f not traded: %s", NAMES[strat], sym, "BUY" if side > 0 else "SHORT",
                     close, why, extra=ev("skipped", strategy=NAMES[strat], symbol=sym, side=side, close=close, why=why,
                                          watch=sym in C.MULTI_WATCH_SYMBOLS and strat == "B"))
            return lot
        lot.update(real=True, qty=qty, q1=qty // 2 if strat == "B" else 0)
        lot["want"] = {"value": qty * close, "pct": 100 * qty * close / equity}
        self._order(lot, "E", qty, close)
        return lot

    def _refuse(self, sym, side):
        if self.st["mode"] != "running":
            return f"trading is {self.st['mode']} from Telegram"
        if sym in self.st["blocked"]:
            return "Alpaca's position does not match the bot's book"
        if any(x["side"] != side and not self._leaving(x) for x in self.lots(sym, real=True)):
            return f"an opposite {sym} trade is open"
        if side < 0 and not self.broker.can_short(sym):
            return "Alpaca has no shares to borrow for a short"
        return None

    def _drawdown(self, equity):
        self.st["peak_equity"] = max(self.st["peak_equity"] or 0.0, equity)
        if equity < (1 - C.DAILY_MAX_DRAWDOWN_HALT) * self.st["peak_equity"] and not self.st["halted"]:
            self.st["halted"] = True
            log.error("equity $%.2f is %.0f%% below its peak: no new positions until 'halted' is reset", equity,
                      100 * C.DAILY_MAX_DRAWDOWN_HALT)

    # ---- orders ----------------------------------------------------------------------------------------
    def _order(self, lot, kind, qty, ref, wait=0):
        """Puts an order in the outbox. kind: E entry, T half at the target, X the rest. wait: seconds before it is sent."""
        side = lot["side"] if kind == "E" else -lot["side"]
        o = {"lot": lot["id"], "sym": lot["sym"], "kind": kind, "side": side, "qty": int(qty), "ref": float(ref),
             "try": lot.get("tries", {}).get(kind, 0), "errors": 0, "sent": False}
        if kind == "E":
            o["until"] = iso(self._valid_until())
        if wait:
            o["after"] = iso(self.now + pd.Timedelta(seconds=wait))
        self.st["outbox"].append(o)

    def _valid_until(self):
        """An entry is worth sending for 10 minutes of open market: from now, or from the next open."""
        ses, late = self.broker.sessions(self.now), pd.Timedelta(minutes=C.MULTI_SIGNAL_MAX_AGE_MIN)
        if any(a <= self.now < b for a, b in ses):
            return self.now + late
        return next((a for a, _ in ses if a > self.now), self.now) + late

    def flush(self):
        """Sends what waits in the outbox, exits first. One order that cannot be sent does not hold up the others."""
        if not self.st["outbox"]:
            return
        problem = None
        for o in sorted(self.st["outbox"], key=lambda o: o["kind"] == "E"):
            try:
                self._send(o)
            except Exception as x:
                problem = problem or x
        self.save()
        if problem is not None:
            raise problem

    def _send(self, o):
        """An order waits while an opposite order for the same ETF is still open at Alpaca (its wash-trade rule would
        reject it), an entry also while an opposite position is still being closed."""
        if o not in self.st["outbox"]:                           # an earlier order of this round settled it
            return
        lot, entry = self.st["lots"].get(o["lot"]), o["kind"] == "E"
        if lot is None:
            self.st["outbox"].remove(o)
            return
        cid = f"mb-{lot['id']}-{o['kind']}-{o['try']}"
        if o["sent"]:                                            # tried before and the answer was lost: did it arrive?
            found = self.broker.find(cid)                        # (a network error here leaves everything as it is)
            if found:
                self._sent(lot, o, found["oid"])
                if entry and (o.get("drop") or self.st["mode"] != "running"):
                    self.broker.cancel(found["oid"])
                if o.get("all"):
                    self.leave(lot, "all", o["all"])
                return
            o["sent"] = False
            if o.get("all"):                                     # the half was never sent and now everything has to go
                self.st["outbox"].remove(o)
                self.leave(lot, "all", o["all"])
                return
        if entry:
            why = o.get("drop") or (("the opposite position was not closed in time" if o.get("waited") else
                                     "the order could not be sent in time") if self.now > pd.Timestamp(o["until"]) else None)
            if why:
                self._not_sent(lot, o, why)
                return
        if self.st["mode"] == "stopped" or (o.get("after") and self.now < pd.Timestamp(o["after"])):
            return
        if -o["side"] in self.broker.open_sides(o["sym"]) or (
                entry and self.broker.position(o["sym"]) * o["side"] < 0):      # Alpaca cannot turn a long into a short
            o["waited"] = True
            return
        if not entry:
            held = self.broker.position(o["sym"]) * lot["side"]
            if held < o["qty"]:
                log.error("%s: Alpaca holds %g but the bot wanted to close %d. Closing only what is there. Was "
                          "something traded by hand, or was the paper account reset?", o["sym"], max(held, 0), o["qty"])
                lost = o["qty"] - max(int(held), 0)
                lot["qty"] -= lost
                o["qty"] -= lost
                if o["qty"] <= 0:
                    self.st["outbox"].remove(o)
                    if o["kind"] == "X" or lot["qty"] <= 0:
                        self._close(lot, lot["entry"], note="position was gone")
                    return
        o["sent"] = True
        self.save()                                              # a crash right after sending: the id is on the disk
        try:
            oid = self.broker.submit(o["sym"], o["side"], o["qty"], cid, o["ref"])
        except Refused as e:
            o["sent"], o["errors"] = False, o["errors"] + 1
            if entry:
                self._not_sent(lot, o, f"Alpaca refused the order: {e}", error=True)
                return
            if o["errors"] in (1, 5) or o["errors"] % 60 == 0:
                log.error("%s exit order refused (%s); the bot keeps trying", o["sym"], e)
            if o["errors"] >= 3:
                o["after"] = iso(self.now + pd.Timedelta(seconds=min(20 * o["errors"], 300)))
            return
        except Exception as e:                                   # same id next time, so it can never be sent twice
            o["errors"] += 1
            if o["errors"] in (1, 6) or o["errors"] % 60 == 0:
                log.warning("%s %s order: no answer from Alpaca (%s); checking whether it arrived", o["sym"],
                            "entry" if entry else "exit", e)
            return
        self._sent(lot, o, oid)

    def _sent(self, lot, o, oid):
        self.st["outbox"].remove(o)
        lot["orders"][o["kind"]] = {"oid": oid, "qty": o["qty"], "try": o["try"], "ref": o["ref"]}
        self._say_order(lot, o)

    def _not_sent(self, lot, o, why, error=False):
        """An entry that will not be sent: the signal is followed on paper."""
        self.st["outbox"].remove(o)
        lot.update(real=False, qty=0, q1=0, why=why)
        (log.error if error else log.warning)("%s %s entry not traded: %s", NAMES[lot["strat"]], o["sym"], why)

    def _drop_entries(self, why):
        """Pause / stop: entries that are not filled yet do not happen any more."""
        for o in [o for o in self.st["outbox"] if o["kind"] == "E"]:
            if o["sent"]:
                o["drop"] = why                                  # may have arrived: flush() finds out and cancels it
            else:
                self._not_sent(self.st["lots"][o["lot"]], o, why)
        for lot in self.lots(real=True):
            e = lot["orders"].get("E")
            if e and not e.get("done"):
                self.broker.cancel(e["oid"])
                log.info("%s waiting entry order cancelled", lot["sym"])

    def _say_order(self, lot, o):
        what = {(1, "E"): "BUY", (-1, "E"): "SHORT"}.get((lot["side"], o["kind"])) or ("SELL" if lot["side"] > 0 else "COVER")
        log.info("%s %s: %s %d at about %.2f%s", NAMES[lot["strat"]], lot["sym"], what, o["qty"], o["ref"],
                 " (half, at the target)" if o["kind"] == "T" else "",
                 extra=ev("trade_order", what=what, strategy=NAMES[lot["strat"]], symbol=lot["sym"], qty=o["qty"],
                          price=o["ref"], kind=o["kind"], stop=lot["stop"], tp=lot["tp"], entry=lot["entry"],
                          side=lot["side"], queued=not self.broker.is_open(), **(lot.get("want") or {})))

    def reconcile(self):
        """Books fills and ends of the orders that are out. An order that cannot be looked up does not hold up the rest."""
        changed, problem = False, None
        for lot in list(self.st["lots"].values()):
            try:
                changed = self._book(lot) or changed
            except Exception as x:
                problem = problem or x
        if changed:
            self.save()
        if problem is not None:
            raise problem

    def _book(self, lot):
        changed = False
        for kind in [k for k in ("E", "T", "X") if k in lot["orders"]]:
            rec = lot["orders"][kind]
            if rec.get("done"):
                continue
            o = self.broker.order(rec["oid"])
            if o["status"] not in ("filled", "canceled", "expired", "rejected"):
                continue
            changed = rec["done"] = True
            n, px = int(o["filled_qty"]), o["filled_avg_price"]
            if kind == "E":
                self._entry_done(lot, n, px, o)
            else:
                self._exit_done(lot, kind, rec, n, px, o)
        x, t = lot["orders"].get("X"), lot["orders"].get("T")
        if lot["id"] in self.st["lots"] and lot["qty"] > 0 and x and x.get("done") and (not t or t.get("done")):
            lot["orders"].pop("X")                               # never leave a position without its exit
            lot.setdefault("tries", {})["X"] = x["try"] + 1
            self._order(lot, "X", lot["qty"], x["ref"], wait=(0, 0, 30, 60, 120)[x["try"]] if x["try"] < 5 else 300)
            changed = True
        return changed

    def _entry_done(self, lot, n, px, o):
        if n == 0:
            lot.update(real=False, qty=0, q1=0, why=f"the order ended {o['status']} without a fill")
            log.warning("%s %s entry order ended %s without a fill; the signal is followed on paper only",
                        NAMES[lot["strat"]], lot["sym"], o["status"])
            return
        lot.update(status="open", qty=n, q1=n // 2 if lot["strat"] == "B" else 0, entry=px, t_entry=o["filled_at"])
        self.st["px"][lot["sym"]] = px
        log.info("%s %s %d at %.2f (%s)", lot["sym"], "bought" if lot["side"] > 0 else "sold short", n, px,
                 NAMES[lot["strat"]], extra=ev("trade_fill", opening=True, side=lot["side"], symbol=lot["sym"], qty=n,
                                               price=px, strategy=NAMES[lot["strat"]], stop=lot["stop"], tp=lot["tp"]))

    def _exit_done(self, lot, kind, rec, n, px, o):
        if n:
            gain = lot["side"] * (px - lot["entry"]) * n
            lot["pnl"] += gain
            lot["qty"] -= n
            lot["cost"] = lot.get("cost", 0.0) + n * lot["entry"]
        if kind == "T":
            lot["h1"], lot["q1"] = False, 0
        if n < rec["qty"]:
            log.warning("%s exit order ended %s with %d of %d shares filled; %s", lot["sym"], o["status"], n, rec["qty"],
                        "sending the rest again" if kind == "X" else "the rest stays on its stop")
        if n:
            final = lot["qty"] <= 0
            total = lot["pnl"] / lot["cost"] * 100
            log.info("%s closed %d at %.2f: %+.2f$ (%s)", lot["sym"], n, px, gain, NAMES[lot["strat"]],
                     extra=ev("trade_fill", opening=False, side=lot["side"], symbol=lot["sym"], qty=n, price=px,
                              entry=lot["entry"], pnl=gain, ret=lot["side"] * (px / lot["entry"] - 1) * 100,
                              strategy=NAMES[lot["strat"]], final=final, left=lot["qty"], total=lot["pnl"], total_ret=total,
                              t_entry=lot["t_entry"], t_exit=o["filled_at"]))
            if final:
                self._close(lot, px, t=o["filled_at"])

    def _close(self, lot, px, t=None, note=None):
        self.st["lots"].pop(lot["id"], None)
        self.st["outbox"] = [o for o in self.st["outbox"] if o["lot"] != lot["id"]]
        ret = lot["pnl"] / lot["cost"] * 100 if lot.get("cost") else lot["ret"] * 100
        self.st["closed"].append({k: lot[k] for k in ("id", "strat", "sym", "side", "t", "real", "why", "entry", "pnl")}
                                 | {"ret": ret, "t_entry": lot["t_entry"], "t_exit": t or (iso(self.now) if self.now is not None else None),
                                    "note": note})
        if not self.replaying:                                   # a rebuild needs them all and trims at its end
            self.st["closed"] = self.st["closed"][-KEEP_CLOSED:]
        if lot["real"] and not self.replaying:
            self._weak(lot["strat"])

    def _weak(self, strat):
        """Warns (once a week at most) when a strategy's last trades lose money on average. Only a heads-up: in the
        backtest, pausing a strategy after a weak spell cost money."""
        r = [x["ret"] for x in self.st["closed"] if x["strat"] == strat and x["real"]][-C.MULTI_WEAK_TRADES:]
        week = pd.Timestamp(self.now).strftime("%G-%V") if self.now is not None else ""
        if len(r) >= C.MULTI_WEAK_TRADES and sum(r) < 0 and self.st["warned"].get(strat) != week:
            self.st["warned"][strat] = week
            log.warning("%s has a weak spell: its last %d trades averaged %.2f%%. Some of these are normal.", NAMES[strat], len(r),
                        sum(r) / len(r))

    # ---- exits -----------------------------------------------------------------------------------------
    def leave(self, lot, part, price):
        """part "all" or "half" (B only). Real lots get an order, shadows are settled at the given price."""
        if lot["real"]:
            if self._leaving(lot) or lot["status"] != "open":
                return
            if part == "half":
                if not any(o["lot"] == lot["id"] for o in self.st["outbox"]) and "T" not in lot["orders"]:
                    if lot["q1"] < 1:
                        lot["h1"] = False
                    else:
                        self._order(lot, "T", lot["q1"], price)
                return
            unsure = next((o for o in self.st["outbox"] if o["lot"] == lot["id"] and o["kind"] == "T" and o["sent"]), None)
            if unsure:                                           # flush() first finds out whether the half was sold
                unsure["all"] = float(price)
                return
            busy = lot["orders"].get("T")
            out = busy["qty"] if busy and not busy.get("done") else 0
            self.st["outbox"] = [o for o in self.st["outbox"] if o["lot"] != lot["id"]]     # a T not sent yet
            if lot["qty"] - out > 0:
                self._order(lot, "X", lot["qty"] - out, price)
            return
        half = part == "half"
        w = 0.5 if (half or not lot["h1"]) and lot["strat"] == "B" else 1.0
        slip = 0.0 if half else C_SLIP
        lot["ret"] += w * (lot["side"] * (price * (1 - lot["side"] * slip) / lot["entry"] - 1))
        if half:
            lot["h1"] = False
        else:
            if not self.replaying and lot["sym"] in C.MULTI_WATCH_SYMBOLS and lot["strat"] == "B":
                log.info("watch only: %s %s closed on paper, %+.2f%%", lot["sym"], "long" if lot["side"] > 0 else "short",
                         lot["ret"] * 100, extra=ev("watched", symbol=lot["sym"], side=lot["side"], ret=lot["ret"] * 100,
                                                    entry=lot["entry"], price=price))
            self._close(lot, price)

    def on_prices(self, prices):
        """Live prices {sym: (open, high, low)} (one price three times when live): stops and targets of real B lots."""
        for sym, (o, h, l) in prices.items():
            if self._split_price(sym, o):
                continue
            self.st["px"][sym] = o
            for lot in self.lots(sym, "B", real=True):
                if lot["status"] == "open":
                    hit = fade.check_exit(lot, o, h, l)
                    if hit:
                        self.leave(lot, *hit)

    def _split_price(self, sym, price):
        """A price that is suddenly 1/2, 1/3 ... of the last one is a split, not a crash (the exchanges halt trading long
        before that). The stops of open trades wait until Alpaca's position shows the new number of shares, a day at most."""
        old, odd = self.st["px"].get(sym), self.st.get("odd")
        if self.replaying or not old or not self.lots(sym, real=True) or not any(abs(old / price / x - 1) < 0.03 for x in SPLITS):
            odd.pop(sym, None)
            return False
        if sym not in odd:
            odd[sym] = iso(self.now)
            log.warning("%s went from %.2f to %.2f: this looks like a split. Its stops wait for Alpaca's new share count", sym, old, price)
        return self.now - pd.Timestamp(odd[sym]) < pd.Timedelta(days=1)

    # ---- the 1-hour strategy ------------------------------------------------------------------------------
    def on_hour(self, sym, bars, sessions_last, now=None):
        """bars: completed 1-hour candles (index = start time UTC, columns open high low close end). Works through every
        candle not seen yet. sessions_last: start times of candles that end a trading day (their entry is at the next
        open, decided in the evening after the daily strategies)."""
        key = f"B-{sym}"
        seen = self.st["done"].get(key)
        first = 0 if seen is None else bars.index.searchsorted(pd.Timestamp(seen), side="right")
        if first >= len(bars):
            return
        a = fade.atr(bars["high"], bars["low"], bars["close"])
        equity = None
        if not self.replaying and sym not in C.MULTI_WATCH_SYMBOLS and not (bars.index[-1] in sessions_last):
            b = bars.iloc[-1]                                    # ask Alpaca before the book changes, so that a network
            sg = fade.signal(b["open"], b["high"], b["low"], b["close"], a[-1], first=False)     # error changes nothing
            if sg:
                equity = self.broker.account()["equity"]
                sg["side"] > 0 or self.broker.can_short(sym)
        for i in range(first, len(bars)):
            t = bars.index[i]
            self._hour(sym, bars.iloc[i], t, a[i] if i + 1 >= fade.P["min_bars"] else float("nan"), t in sessions_last,
                       now, equity)
            self.st["done"][key] = iso(t)

    def _hour(self, sym, b, t, atr_now, last_of_day, now, equity=None):
        if self.replaying:
            self.now = t                                         # so that the walked trades get their exit time
        o, h, l, c = float(b["open"]), float(b["high"]), float(b["low"]), float(b["close"])
        if self._split_price(sym, c):
            return
        self.st["px"][sym] = c
        for lot in self.lots(sym, "B"):
            if lot["real"]:
                if lot["status"] != "open" or self._leaving(lot):
                    continue
                if pd.Timestamp(lot["t_entry"]) > t + pd.Timedelta(minutes=2):
                    continue                                     # entered later than this candle's start
                hit = fade.check_exit(lot, o, h, l)              # touched between two looks at the price
                if hit and not (hit[0] == "half" and "T" in lot["orders"]):
                    self.leave(lot, hit[0], c)
            else:
                if lot["status"] == "wait":                      # a shadow enters at this candle's open
                    lot.update(status="open", entry=o * (1 + lot["side"] * C_SLIP), t_entry=iso(t))
                hit = fade.check_exit(lot, o, h, l)
                if hit:
                    self.leave(lot, *hit)
            if lot["id"] in self.st["lots"] and not self._leaving(lot):
                fade.raise_stop(lot, h, l)
        mine = self.lots(sym, "B")
        if not mine:
            self.st["used"][sym] = 0
        used = self.st["used"].get(sym, 0)
        if used >= fade.P["max_lots"]:
            return
        sg = fade.signal(o, h, l, c, atr_now, first=not mine)
        if sg is None or (mine and mine[0]["side"] != sg["side"]):
            return
        extra = {"stop": sg["stop"], "tp": sg["tp"], "risk": sg["risk"], "h1": True}
        why = "watch only" if sym in C.MULTI_WATCH_SYMBOLS else None
        lid = f"B-{sym}-{tag(t)}"
        if lid in self.st["lots"] or any(x["id"] == lid for x in self.st["closed"]) or any(
                x["sym"] == sym and x["t"] == iso(t) for x in self.st["late"]):
            return                                               # known from before a restart, and counted already
        if last_of_day and not self.replaying:
            self.st["late"].append({"sym": sym, "side": sg["side"], "t": iso(t), "close": c, "extra": extra, "why": why})
            self.st["used"][sym] = used + 1
            return
        if why is None and now is not None and now - b["end"] > pd.Timedelta(minutes=C.MULTI_SIGNAL_MAX_AGE_MIN):
            why = "the signal was seen too late"
        self.enter("B", sym, sg["side"], t, c, C.MULTI_FADE_ALLOC, why=why, equity=equity, **extra)
        self.st["used"][sym] = used + 1

    def evening_fades(self, expired=False):
        """Entries of the day's last candle, for the next open (after the daily strategies have decided)."""
        while self.st["late"]:
            x = self.st["late"][0]
            self.enter("B", x["sym"], x["side"], x["t"], x["close"], C.MULTI_FADE_ALLOC,
                       why="the bot was not running in time for the open" if expired and x["why"] is None else x["why"],
                       **x["extra"])
            self.st["late"].pop(0)

    # ---- the daily strategies ------------------------------------------------------------------------------
    def on_day(self, bars, day, stale=False):
        """bars: {sym: completed daily candles}. day: the date (YYYY-MM-DD) whose close is decided on. Main legs first,
        then the add-on by lowest RSI(2). stale: the open after that close is over already, so exits are sent now and
        entries are only followed on paper. Closes missed before that day are caught up the same way."""
        plan = []
        for strat, sym in DAILY:
            key, b = f"{strat}-{sym}", bars.get(sym)
            if b is None or len(b) < 210 or self.st["done"].get(key, "") >= day or str(b.index[-1].date()) != day:
                continue
            leg, c = leg_of(strat, sym), b["close"].to_numpy(float)
            ent, ex = signals(c, "RSI2", leg["rsi_level"], leg["exit"], leg["trend_filter"])
            seen = self.st["done"].get(key)
            first = b.index.searchsorted(pd.Timestamp(seen), side="right") if seen else len(b) - 1
            for i in range(first, len(b)):
                self._missed_open(strat, sym, b, i)
                if i < len(b) - 1:
                    self._missed_day(strat, sym, b, i, ent[i], ex[i])
            plan.append((PRIORITY.index(strat), rsi(c, 2)[-1] if strat == "A" else 0, strat, sym, c, ent[-1], ex[-1], leg))
        for _, _, strat, sym, c, ent, ex, leg in sorted(plan, key=lambda z: z[:2]):
            self.st["px"][sym] = float(c[-1])
            mine = self.lots(sym, strat)
            for lot in mine:
                if ex:
                    if lot["real"]:
                        self.leave(lot, "all", float(c[-1]))
                    elif lot["status"] == "open":
                        lot["exit_next"] = True
            if not [x for x in mine if not self._leaving(x)] and ent and not ex:
                self.enter(strat, sym, 1, pd.Timestamp(day, tz="UTC") + pd.Timedelta(hours=21), float(c[-1]),
                           leg["alloc"] * vol_scale(c), why="the bot was not running in time for the open" if stale else None)
            self.st["done"][f"{strat}-{sym}"] = day

    def _missed_open(self, strat, sym, b, i):
        """Paper trades that should have been opened or closed at the open of row i, had the bot been running."""
        p, day = float(b["open"].iloc[i]), pd.Timestamp(b.index[i].date(), tz="UTC")
        for lot in self.lots(sym, strat, real=False):
            if pd.Timestamp(lot["t"]) < day:
                if lot["status"] == "wait":
                    lot.update(status="open", entry=p * (1 + C_SLIP), t_entry=iso(day + pd.Timedelta(hours=14.5)))
                elif lot.get("exit_next"):
                    self.leave(lot, "all", p)

    def _missed_day(self, strat, sym, b, i, ent, ex):
        """A daily close nobody decided on at the time (bot off, no data): i is its row, the next candle exists."""
        mine = [x for x in self.lots(sym, strat) if not self._leaving(x)]
        for lot in mine:
            if ex and lot["real"] and lot["status"] == "open":
                log.warning("%s: the exit signal of %s was missed (bot not running); selling now", sym, b.index[i].date())
                self.leave(lot, "all", float(b["open"].iloc[i + 1]))
            elif ex and not lot["real"]:
                lot["exit_next"] = True                          # settled at the next row's open
        if ent and not ex and not mine:
            self.enter(strat, sym, 1, pd.Timestamp(b.index[i].date(), tz="UTC") + pd.Timedelta(hours=21), float(b["close"].iloc[i]),
                       0, why="the bot was not running in time for the open")

    def daily_shadows_open(self, opens):
        """At the open: shadows of the daily strategies get their entry / exit price. opens: {sym: price}"""
        for lot in self.lots(real=False):
            if lot["strat"] in "DA" and lot["sym"] in opens:
                p = opens[lot["sym"]]
                if lot["status"] == "wait":
                    lot.update(status="open", entry=p * (1 + C_SLIP), t_entry=iso(self.now) if self.now is not None else None)
                elif lot.get("exit_next"):
                    self.leave(lot, "all", p)

    # ---- idle money ------------------------------------------------------------------------------------------
    def park(self, price, only_sell=False):
        """Keeps idle money in the T-bill-like ETF. only_sell: just free money that new trades need. True when nothing is
        left to do, False when it has to be tried again."""
        sym = C.MULTI_PARK_SYMBOL
        if self.st["mode"] != "running":                         # nothing new is bought either
            return True
        if not price or self.broker.open_sides(sym):
            return False
        equity, have = self.broker.account()["equity"], self.broker.position(sym)
        idle = equity * min(1.0, self.max_exposure) - self.exposure()
        want = max(0, math.floor((idle - C.MULTI_PARK_BUFFER * equity) / price))
        diff = want - int(have)
        if only_sell and (have * price <= idle or diff > 0):
            return True
        if abs(diff) * price < 0.02 * equity and want > 0 and not only_sell or diff == 0:
            return True
        cid = f"mb-C-{sym}-{pd.Timestamp(self.now):%Y%m%d%H%M%S}-P-0"
        try:
            self.broker.submit(sym, 1 if diff > 0 else -1, abs(diff), cid, price)
        except Exception as e:                                   # never worth stopping the trading for
            log.warning("idle money could not be moved (%s order for %d %s): %s", "buy" if diff > 0 else "sell", abs(diff), sym, e)
            return False
        log.info("idle money: %s %d %s (about $%.0f), so it earns interest until a trade needs it",
                 "buying" if diff > 0 else "selling", abs(diff), sym, abs(diff) * price)
        return True

    # ---- safety ------------------------------------------------------------------------------------------------
    def compare_positions(self, positions):
        """Alpaca's positions against the book. A symbol that does not match gets no new trades until it does."""
        ours = {s for _, s in DAILY} | set(FADE)
        busy = {x["sym"] for x in self.lots(real=True) if any(not o.get("done") for o in x["orders"].values())}
        busy |= {o["sym"] for o in self.st["outbox"]}
        for sym in sorted(ours - busy):
            have, book = positions.get(sym, 0.0), self.net(sym)
            if abs(have - book) > 1e-6 and book and have / book > 0 and self._split(sym, have / book):
                book = self.net(sym)
            if abs(have - book) > 1e-6:
                if self.st["blocked"].get(sym) != have - book:
                    self.st["blocked"][sym] = have - book
                    log.error("%s: Alpaca holds %g, the bot's book says %g. No new %s trades until they match. Usual causes: "
                              "a trade by hand, a second bot on this account, or an account reset.", sym, have, book, sym)
            elif sym in self.st["blocked"]:
                del self.st["blocked"][sym]
                log.info("%s matches Alpaca again; new trades are allowed", sym)
        return sorted(set(positions) - ours - {C.MULTI_PARK_SYMBOL})

    def _split(self, sym, ratio):
        """A stock split shows as a position of exactly 2, 3, 1/2 ... times the book at a price that is that much lower."""
        r = next((x for x in SPLITS if abs(ratio / x - 1) < 0.01), None)
        real = [x for x in self.lots(sym, real=True) if x["status"] == "open"]
        if r is None or not real:
            return False
        paid = sum(x["qty"] * x["entry"] for x in real) / sum(x["qty"] for x in real)
        if abs(paid / self.broker.avg_price(sym) / r - 1) > 0.05:
            return False
        for lot in self.lots(sym):
            scale_lot(lot, r)
        self.st["px"].pop(sym, None)
        log.warning("%s was split %g to 1: shares, entry prices and stops of its open trades were adjusted", sym, r)
        return True

    # ---- Telegram commands (same interface as daily_bot.DailyEngine) ------------------------------------------------
    def set_mode(self, mode):
        old, self.st["mode"] = self.st["mode"], mode
        if mode == "stopped":
            self.cancel_pending()
        elif mode == "paused":
            self._drop_entries("trading is paused from Telegram")
        self.save()
        return old

    def cancel_pending(self):
        self._drop_entries("trading is stopped from Telegram")
        for lot in list(self.st["lots"].values()):
            for kind, o in lot["orders"].items():
                if kind != "E" and not o.get("done"):
                    self.broker.cancel(o["oid"])
                    log.info("%s waiting exit order cancelled", lot["sym"])
        self.save()

    def strategy_stats(self, n=C.MULTI_WEAK_TRADES):
        out = {}
        for s in PRIORITY:
            r = [x for x in self.st["closed"] if x["strat"] == s and x["real"]][-n:]
            out[s] = {"n": len(r), "win": 100 * sum(x["pnl"] > 0 for x in r) / len(r) if r else None,
                      "pnl": sum(x["pnl"] for x in r)}
        return out

    def status_text(self, equity):
        import html
        mode = self.st["mode"]
        icon = {"running": "▶️", "paused": "⏸", "stopped": "⏹"}.get(mode, "")
        out = [f"<b>{icon} Trading {mode.upper()}</b>", f"Equity: <b>${equity:,.2f}</b>\nIn trades: "
               f"{100 * self.exposure() / equity:.0f}% of {100 * self.max_exposure:.0f}% allowed"]
        if self.st["halted"]:
            out.append("🚨 Drawdown halt is ON (no new positions)")
        rows = []
        for x in sorted(self.lots(real=True), key=lambda x: (PRIORITY.index(x["strat"]), x["sym"])):
            if x["status"] == "open":
                p = self.st["px"].get(x["sym"]) or x["entry"]
                rows.append(f"• {html.escape(x['sym'])} {'long' if x['side'] > 0 else 'short'} {x['qty']} @ ${x['entry']:,.2f}, now "
                            f"{x['side'] * (p / x['entry'] - 1) * 100:+.2f}%" + (f", stop ${x['stop']:,.2f}" if x["stop"] else "")
                            + f" ({NAMES[x['strat']]})")
            else:
                rows.append(f"• {html.escape(x['sym'])}: entry order waiting ({NAMES[x['strat']]})")
        out.append("<b>Open trades</b>\n" + ("\n".join(rows) if rows else "none"))
        s = self.strategy_stats()
        out.append("<b>Last trades by strategy</b>\n" + "\n".join(
            f"• {NAMES[k]}: " + (f"{v['n']} trades, {v['win']:.0f}% won, {v['pnl']:+,.2f}$" if v["n"] else "none closed yet")
            for k, v in s.items()))
        if self.st["blocked"]:
            out.append("⚠️ Position mismatch, no new trades in: " + ", ".join(self.st["blocked"]))
        return "\n\n".join(out)

    def heartbeat_data(self, equity):
        real = [x for x in self.lots(real=True) if x["status"] == "open"]
        names = sorted({f"{x['sym']}{'' if x['side'] > 0 else ' (short)'}" for x in real})
        return {"equity": equity, "mode": self.st["mode"], "trades": len(real), "symbols": names,
                "used": 100 * self.exposure() / equity if equity else 0.0, "allowed": 100 * self.max_exposure}

    # ---- starting without a saved state ----------------------------------------------------------------------------
    def rebuild(self, orders, positions, daily, hourly, last_starts, upto_day, upto_hour):
        """Fresh start (new machine, Render deploy). The strategies are first walked through recent history as shadows, so
        each one is in the same phase as if it had never stopped; then the real trades are put back from Alpaca's
        orders. upto_day / upto_hour: the last daily close / candle start that is history (later ones can still be
        acted on)."""
        self.replaying = True
        try:
            for strat, sym in DAILY:
                b = daily.get(sym)
                if b is None:
                    continue
                b = b[b.index <= pd.Timestamp(upto_day)]
                self._walk_daily(strat, sym, b)
            for sym in FADE:
                b = hourly.get(sym)
                if b is not None:
                    self.on_hour(sym, b[b.index <= upto_hour], last_starts)
        finally:
            self.replaying = False
        walked = {x["id"]: x for x in self.st["closed"]}          # shadows of trades that are over
        self.st["closed"] = []
        books = {}
        for o in sorted(orders, key=lambda o: str(o["submitted_at"])):
            p = parse_cid(o["cid"])
            if p and p[0] in PRIORITY:
                books.setdefault("-".join(p[:3]), []).append((p, o))
        for lid, recs in books.items():
            self._restore(lid, recs, daily, hourly, upto_day, upto_hour)
        self._adopt(positions)
        found = [f"{x['sym']} {'long' if x['side'] > 0 else 'short'} {x['qty']}" for x in self.lots(real=True)]
        for x in self.st["closed"]:
            walked[x["id"]] = x                                  # what really happened counts
        for sym in FADE:
            self.st["used"][sym] = self._used_since_flat(sym, walked.values())
        self.st["closed"] = sorted(self.st["closed"], key=lambda x: x["t_exit"] or "")[-KEEP_CLOSED:]
        self.save()
        return found

    def _used_since_flat(self, sym, over):
        """How many 1-hour entries were made since the ETF last had none open (the limit is two, also when one of the
        two is closed already)."""
        now_open = {x["id"]: (pd.Timestamp(x["t"]), None) for x in self.lots(sym, "B")}
        if not now_open:
            return 0
        past = {x["id"]: (pd.Timestamp(x["t"]), pd.Timestamp(x["t_exit"])) for x in over
                if x["sym"] == sym and x["strat"] == "B" and x["t_exit"] and x["id"] not in now_open}
        used, ends = 0, []
        for t, end in sorted(list(now_open.values()) + list(past.values()), key=lambda z: z[0]):
            busy = any(e is None or e >= t + pd.Timedelta(hours=1) for e in ends)      # a walked trade ends 'on the hour'
            used = used + 1 if busy else 1
            ends.append(end)
        return used

    def _walk_daily(self, strat, sym, b):
        leg, c = leg_of(strat, sym), b["close"].to_numpy(float)
        ent, ex = signals(c, "RSI2", leg["rsi_level"], leg["exit"], leg["trend_filter"])
        inn = None
        for i in range(len(c)):
            if inn is None:
                inn = i if ent[i] and not ex[i] else None
            elif ex[i]:
                inn = None
        if inn is not None:
            lot = self.enter(strat, sym, 1, pd.Timestamp(b.index[inn].date(), tz="UTC") + pd.Timedelta(hours=21), c[inn], 0)
            if inn + 1 < len(b):
                lot.update(status="open", entry=float(b["open"].iloc[inn + 1]), t_entry=iso(pd.Timestamp(b.index[inn + 1].date(), tz="UTC")))
        if len(c):
            self.st["done"][f"{strat}-{sym}"] = str(b.index[-1].date())

    def _restore(self, lid, recs, daily, hourly, upto_day, upto_hour):
        strat, sym, sig = recs[0][0][:3]
        by = {}
        for p, o in recs:
            by.setdefault(p[3], []).append((p[4], o))
        side = 1
        ent = by.get("E", [(0, None)])[-1][1]
        if ent is not None:
            side = ent["side"]
        shadow = self.st["lots"].pop(lid, None)
        t = pd.to_datetime(sig, format="%Y%m%d%H%M", utc=True)
        n_in = int(ent["filled_qty"]) if ent else 0
        working = lambda o: o["status"] not in ("filled", "canceled", "expired", "rejected")
        if ent is None or (n_in == 0 and not working(ent)):      # adopted earlier, or never filled: stay a shadow
            if shadow:
                self.st["lots"][lid] = shadow
            return
        lot = self._new_lot(strat, sym, side, t, ent["filled_avg_price"] or (shadow or {}).get("close") or 0.0, real=True)
        q0 = int(ent["qty"]) if working(ent) else n_in           # partly filled: reconcile() books it when it is complete
        lot.update(qty=q0, q1=q0 // 2 if strat == "B" else 0, h1=strat == "B")
        lot["orders"]["E"] = {"oid": ent["oid"], "qty": int(ent["qty"]), "try": 0, "ref": lot["close"], "done": not working(ent)}
        if not working(ent):
            lot.update(status="open", entry=ent["filled_avg_price"], t_entry=ent["filled_at"])
        for kind in ("T", "X"):
            for k, o in by.get(kind, []):
                if working(o):
                    lot.setdefault("tries", {})[kind] = k + 1
                    lot["orders"][kind] = {"oid": o["oid"], "qty": int(o["qty"]), "try": k, "ref": lot["close"]}
                    continue
                n = int(o["filled_qty"])
                lot["qty"] -= n
                if n:
                    lot["pnl"] += side * (o["filled_avg_price"] - lot["entry"]) * n
                    lot["cost"] = lot.get("cost", 0.0) + n * lot["entry"]
                if kind == "T":
                    lot["h1"], lot["q1"] = (False, 0) if n else (lot["h1"], lot["q1"])
                lot.setdefault("tries", {})[kind] = k + 1
        if lot["qty"] <= 0:
            last = max((o["filled_at"] for r in by.values() for _, o in r if o["filled_at"]), default=None)
            self.replaying = True
            self._close(lot, None, t=last)
            self.replaying = False
            return
        b = (hourly if strat == "B" else daily).get(sym)
        self._restore_split(lot, b, t)
        if strat == "B":
            self._restore_stop(lot, b, t, upto_hour)
        elif b is not None and lot["status"] == "open":          # an exit signal nobody acted on?
            leg = leg_of(strat, sym)
            _, ex = signals(b["close"].to_numpy(float), "RSI2", leg["rsi_level"], leg["exit"], leg["trend_filter"])
            days = b.index[ex & (b.index > pd.Timestamp(t.date())) & (b.index <= pd.Timestamp(upto_day))]
            if len(days) and not self._leaving(lot):
                log.warning("%s: the exit signal of %s was missed (bot not running); selling now", sym, days[0].date())
                self.leave(lot, "all", float(b["close"].iloc[-1]))

    @staticmethod
    def _restore_split(lot, b, t):
        """Alpaca's old orders show the prices before a split, its candles the prices after it."""
        at = t if lot["strat"] == "B" else pd.Timestamp(t.date())
        if lot["entry"] and b is not None and at in b.index:
            r = lot["entry"] / float(b["close"].loc[at])
            r = next((x for x in SPLITS if abs(r / x - 1) < 0.1), None)
            if r:
                scale_lot(lot, r)

    def _restore_stop(self, lot, b, t, upto_hour):
        """The stop of a 1-hour trade is recomputed from the candles since its signal."""
        if b is None or t not in b.index:
            log.error("%s: no candles for the signal of an open trade; its exit is sent now", lot["sym"])
            lot.update(stop=lot["close"], tp=lot["close"], risk=1.0)
            self.leave(lot, "all", lot["close"])
            return
        i = b.index.get_loc(t)
        a = fade.atr(b["high"], b["low"], b["close"])[i]
        c, s = float(b["close"].iloc[i]), lot["side"]
        risk = fade.P["stop_atr"] * a
        lot.update(close=c, risk=risk, stop=c - s * risk, tp=c + s * risk * fade.P["tp_r"])
        if lot["status"] != "open":
            return
        for j in range(i + 1, len(b)):
            if b.index[j] > upto_hour:
                break
            if pd.Timestamp(lot["t_entry"]) > b.index[j] + pd.Timedelta(minutes=2):
                continue
            hit = fade.check_exit(lot, *(float(b[k].iloc[j]) for k in ("open", "high", "low")))
            if hit and hit[0] == "all":
                self.leave(lot, "all", float(b["close"].iloc[j]))
                return
            fade.raise_stop(lot, float(b["high"].iloc[j]), float(b["low"].iloc[j]))

    def _adopt(self, positions):
        """Long positions of the older daily bot in the daily strategies' ETFs are taken over."""
        for strat, sym in DAILY:
            p = positions.get(sym, 0)
            if p > 0 and not self.lots(sym, real=True):
                for x in self.lots(sym, strat):
                    del self.st["lots"][x["id"]]
                lot = self._new_lot(strat, sym, 1, "2000-01-01T00:00:00Z", self.broker.avg_price(sym), real=True)
                lot.update(status="open", qty=int(p), entry=self.broker.avg_price(sym), t_entry=iso(self.now))
                log.info("%s %d shares taken over from the older bot (%s rules)", sym, int(p), NAMES[strat])


C_SLIP = fade.P["cost"] / 2                                      # per side, as in the backtest
