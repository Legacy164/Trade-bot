"""Send the bot's log to a Telegram channel as tidy cards (see tg_cards.py).

Settings (.env on your PC; variables / secrets on Render or Koyeb):
    TELEGRAM_BOT_TOKEN        the bot's token from @BotFather (the bot must be an admin of the channel)
    TELEGRAM_CHAT_ID          the channel id, e.g. -100...
    TELEGRAM_LEVEL            INFO (default) sends everything; WARNING sends only trades, warnings and errors
    TELEGRAM_HEARTBEAT_HOURS  empty / 0 (default) = every heartbeat (every 30 minutes); 6 = at most one every
                              6 hours; off = none
    TELEGRAM_TZ               time zone for the times shown (default Asia/Kolkata)

What is sent: EVERY line the bot logs, and every trade.
  * one "Bot started" card (account, equity, strategy, add-on, positions read from Alpaca)
  * a card for every order sent and every fill (sells with profit / loss)
  * a card when an admin pauses, stops or restarts trading from Telegram (telegram_control.py)
  * warnings and errors as their own cards (error details collapsed)
  * every other log line (INFO and up), grouped a few seconds' worth to a card
  * a card that cannot be delivered (network down, Telegram busy) is kept and sent again later, in order
Messages go out as Telegram rich messages (sendRichMessage); if Telegram refuses one, the same card is sent as
an ordinary formatted message, and as plain text as a last resort. Sending runs on a background thread, so a slow
or failing Telegram never delays a trade; failures are printed to stderr and never raise.
"""
import json
import logging
import os
import queue
import sys
import threading
import time
import urllib.error
import urllib.request

import tg_cards

BATCH_SECONDS = 3.0
MAX_CARD_LINES = 25


class TelegramHandler(logging.Handler):
    def __init__(self, token, chat_id, level=logging.INFO, sender=None, heartbeat_hours=0.0):
        super().__init__(logging.DEBUG)               # events pass whatever the level; plain lines are filtered
        self.min_level = level
        self.api = f"https://api.telegram.org/bot{token}/"
        self.chat_id = chat_id
        self.sender = sender or self._deliver
        self.rich_ok = True
        self.heartbeat_every = None if heartbeat_hours is None else heartbeat_hours * 3600   # None = never
        self.last_heartbeat = 0.0
        self.unsent = []                              # cards that could not be delivered yet (oldest first)
        self.next_retry = 0.0
        self.startup = None
        self.q = queue.Queue(maxsize=2000)
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._worker, name="telegram-log", daemon=True)
        self.thread.start()

    # ---- producer side (called by logging, must never block or raise) ---------------------------
    def emit(self, record):
        try:
            event = getattr(record, "event", None)
            if event is None and (record.levelno < self.min_level or getattr(record, "tg", True) is False):
                return
            exc = self.formatter.formatException(record.exc_info) if record.exc_info and self.formatter else None
            self.q.put_nowait((record.created, record.levelname, record.getMessage(), exc, event,
                               getattr(record, "data", None) or {}))
        except queue.Full:
            pass
        except Exception:
            self.handleError(record)

    # ---- consumer side ---------------------------------------------------------------------------
    def _worker(self):
        while not self._stop.is_set() or not self.q.empty():
            self._retry_unsent()
            try:
                first = self.q.get(timeout=1)
            except queue.Empty:
                continue
            items, end = [first], time.time() + BATCH_SECONDS
            while time.time() < end:
                try:
                    items.append(self.q.get(timeout=max(0.0, end - time.time())))
                except queue.Empty:
                    break
            try:
                self._process(items)
            except Exception as e:                    # a formatting bug must never stop the sender
                print(f"telegram: could not format a card ({e})", file=sys.stderr)

    def _process(self, items):
        plain = []                                    # consecutive plain lines of one level

        def flush_plain():
            if plain:
                lvl = plain[0][0]
                rows = [(t, txt, exc) for _, t, txt, exc in plain]
                for i in range(0, len(rows), MAX_CARD_LINES):
                    self.send(tg_cards.log_lines(lvl, rows[i:i + MAX_CARD_LINES]))
                plain.clear()

        for created, level, text, exc, event, data in items:
            if event is None:
                if self.startup is not None and level != "INFO":
                    self._flush_startup()             # e.g. "could not start": show what was known first
                kind = "INFO" if level in ("DEBUG", "INFO") else level
                if plain and plain[0][0] != kind:
                    flush_plain()
                plain.append((kind, created, text, exc))
                continue
            flush_plain()
            if event == "startup_part":
                self.startup = dict(self.startup or {}, **data)
                self.startup_when = created
            elif event == "started":
                self.startup = dict(self.startup or {}, **data, started=True)
                self.startup_when = created
                self._flush_startup()
            else:
                self._flush_startup()
                if event == "heartbeat":
                    if self.heartbeat_every is None or (
                            self.heartbeat_every > 0 and created - self.last_heartbeat < self.heartbeat_every):
                        continue
                    self.last_heartbeat = created
                    self.send(tg_cards.heartbeat(data, created))
                elif event == "order":
                    self.send(tg_cards.order(data, created))
                elif event == "fill":
                    self.send(tg_cards.fill(data, created))
                elif event == "control":
                    self.send(tg_cards.control(data, created))
                elif event == "addon_switch":
                    self.send(tg_cards.addon_switch(data, created))
                elif event in ("trade_order", "trade_fill", "skipped", "watched", "report"):
                    self.send(getattr(tg_cards, event)(data, created))
                elif event == "stopped":
                    self.send(tg_cards.stopped(created))
        flush_plain()

    def _flush_startup(self):
        if self.startup is not None:
            self.send(tg_cards.startup(self.startup, getattr(self, "startup_when", None)))
            self.startup = None

    def send(self, card):
        """Delivers a card, keeping the order: while older cards are waiting, new ones queue behind them."""
        if self.unsent:
            self.unsent.append(card)
            self._retry_unsent(force=True)
            return
        if self.sender(card) is False:
            self.unsent.append(card)
            self.next_retry = time.time() + 30

    def _retry_unsent(self, force=False):
        if not self.unsent or (not force and time.time() < self.next_retry):
            return
        while self.unsent:
            if self.sender(self.unsent[0]) is False:
                self.next_retry = time.time() + 30
                del self.unsent[:-500]                # never keep more than 500 waiting cards
                return
            self.unsent.pop(0)

    # ---- Telegram API ----------------------------------------------------------------------------
    def _call(self, method, payload):
        """Returns (ok, description). Retries rate limits and network errors a few times."""
        body = json.dumps(payload).encode()
        for attempt in range(3):
            req = urllib.request.Request(self.api + method, data=body, headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=15):
                    return True, ""
            except urllib.error.HTTPError as e:
                try:
                    desc = json.loads(e.read().decode() or "{}").get("description", e.reason)
                except Exception:
                    desc = str(e.reason)
                if e.code == 429:
                    time.sleep(int(e.headers.get("Retry-After", "5")) + 1)
                    continue
                return False, f"HTTP {e.code}: {desc}"
            except (urllib.error.URLError, OSError) as e:
                if attempt == 2:
                    return False, str(e)
                time.sleep(2)
        return False, "rate limited"

    def _deliver(self, card):
        if self.rich_ok:
            ok, why = self._call("sendRichMessage", {
                "chat_id": self.chat_id,
                "rich_message": {"html": card.rich_html(), "skip_entity_detection": True}})
            if ok:
                return True
            if "404" in why or "not found" in why.lower():
                self.rich_ok = False                  # this Bot API server has no rich messages: stop trying
            print(f"telegram: rich message refused ({why}); sending it as a normal message", file=sys.stderr)
        ok, why = self._call("sendMessage", {"chat_id": self.chat_id, "text": card.classic_html()[:4096],
                                              "parse_mode": "HTML", "link_preview_options": {"is_disabled": True}})
        if ok:
            return True
        if "401" in why or "403" in why or "chat not found" in why.lower():
            print(f"telegram: {why} (check the token, the chat id and that the bot is a channel admin)",
                  file=sys.stderr)
            return not self._network(why)
        ok, why = self._call("sendMessage", {"chat_id": self.chat_id, "text": card.plain()[:4096]})
        if ok:
            return True
        print(f"telegram send failed: {why}; {'kept and retried in 30 s' if self._network(why) else 'dropped'}",
              file=sys.stderr)
        return not self._network(why)                 # False = keep it and try again later

    @staticmethod
    def _network(why):
        """No answer from Telegram (as opposed to Telegram refusing the message)."""
        return not why.startswith("HTTP ") or why.startswith(("HTTP 5", "HTTP 429"))

    def close(self):
        self._stop.set()
        self.thread.join(timeout=15)
        if self.unsent:
            try:
                self._retry_unsent(force=True)        # last try before the container stops
            except Exception:
                pass
        if self.startup is not None:                  # started and stopped within one batch
            try:
                self._flush_startup()
            except Exception:
                pass
        super().close()


def attach(logger, fmt=None):
    """Adds the Telegram handler to logger if the token and chat id are set. Returns the handler or None."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat or token.startswith("put-"):
        logger.info("Telegram logging off (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set)")
        return None
    level = getattr(logging, os.environ.get("TELEGRAM_LEVEL", "INFO").upper(), logging.INFO)
    raw = os.environ.get("TELEGRAM_HEARTBEAT_HOURS", "").strip().lower()
    try:
        hours = None if raw in ("off", "no", "none", "never") else float(raw or 0)
    except ValueError:
        hours = 0.0
    h = TelegramHandler(token, chat, level, heartbeat_hours=hours)
    h.setFormatter(fmt or logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    logger.addHandler(h)
    return h
