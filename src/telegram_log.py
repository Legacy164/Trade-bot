"""Send the bot's log lines to a Telegram channel.

Needs two settings (in .env on your PC, as secrets / variables on Koyeb):
    TELEGRAM_BOT_TOKEN   the bot's token from @BotFather (the bot must be an admin of the channel)
    TELEGRAM_CHAT_ID     the channel id, e.g. -100...
Optional: TELEGRAM_LEVEL (INFO by default; WARNING sends only warnings and errors).

Lines are queued and sent from a background thread, a few seconds' worth at a time in one message, so a slow
or failing Telegram never delays a trade and the channel is not flooded. Send failures are printed to stderr
and never raise.
"""
import logging
import os
import queue
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

MAX_LEN = 3900            # Telegram allows 4096 characters per message
BATCH_SECONDS = 3.0


class TelegramHandler(logging.Handler):
    def __init__(self, token, chat_id, level=logging.INFO, sender=None):
        super().__init__(level)
        self.url = f"https://api.telegram.org/bot{token}/sendMessage"
        self.chat_id = chat_id
        self.q = queue.Queue(maxsize=2000)
        self.sender = sender or self._post
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._worker, name="telegram-log", daemon=True)
        self.thread.start()

    def emit(self, record):
        try:
            self.q.put_nowait(self.format(record))
        except queue.Full:
            pass                                        # drop rather than ever block the bot
        except Exception:
            self.handleError(record)

    def _worker(self):
        while not self._stop.is_set() or not self.q.empty():
            try:
                first = self.q.get(timeout=1)
            except queue.Empty:
                continue
            lines, end = [first], time.time() + BATCH_SECONDS
            while time.time() < end:
                try:
                    lines.append(self.q.get(timeout=max(0.0, end - time.time())))
                except queue.Empty:
                    break
            for chunk in _chunks(lines):
                self.sender(chunk)

    def _post(self, text):
        data = urllib.parse.urlencode({"chat_id": self.chat_id, "text": text,
                                       "disable_web_page_preview": "true"}).encode()
        for attempt in range(3):
            try:
                with urllib.request.urlopen(self.url, data=data, timeout=15):
                    return
            except urllib.error.HTTPError as e:
                if e.code == 429:                       # rate limited: wait as asked, then retry
                    time.sleep(int(e.headers.get("Retry-After", "5")) + 1)
                    continue
                print(f"telegram: HTTP {e.code} {e.reason} (check the token, chat id and that the bot is a "
                      f"channel admin)", file=sys.stderr)
                return
            except (urllib.error.URLError, OSError) as e:
                if attempt == 2:
                    print(f"telegram send failed: {e}", file=sys.stderr)
                time.sleep(2)

    def close(self):
        self._stop.set()
        self.thread.join(timeout=10)
        super().close()


def _chunks(lines):
    out, cur = [], ""
    for ln in lines:
        ln = ln[:MAX_LEN]
        if cur and len(cur) + 1 + len(ln) > MAX_LEN:
            out.append(cur)
            cur = ln
        else:
            cur = f"{cur}\n{ln}" if cur else ln
    if cur:
        out.append(cur)
    return out


def attach(logger, fmt=None):
    """Adds the Telegram handler to logger if the token and chat id are set. Returns the handler or None."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat or token.startswith("put-"):
        logger.info("Telegram logging off (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set)")
        return None
    level = getattr(logging, os.environ.get("TELEGRAM_LEVEL", "INFO").upper(), logging.INFO)
    h = TelegramHandler(token, chat, level)
    h.setFormatter(fmt or logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    logger.addHandler(h)
    return h
