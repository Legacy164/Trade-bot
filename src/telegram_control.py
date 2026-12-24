"""Control the bot from Telegram: /start, /pause, /stop, /status, /help (admins only), /id (anyone).

Settings:
    TELEGRAM_BOT_TOKEN   the same bot that posts the log cards
    TELEGRAM_ADMINS      Telegram user ids allowed to give commands, comma separated (e.g. 1124015097,1123135015)
    TELEGRAM_CHAT_ID     the log channel; the bot pins its current mode there so it survives restarts

Send the commands to the bot in a private chat (open the bot, press Start) or in a group where the bot is a
member. Commands typed in a channel cannot be used: Telegram does not say which person posted them.

Modes:
    running  trades normally
    paused   no NEW positions; open positions are still sold by their exit rule
    stopped  no orders at all; waiting orders are cancelled; open positions are kept as they are

The poller runs on its own thread and only queues admin commands; the bot's main loop carries them out, so the
trading state is only ever touched by one thread.
"""
import json
import logging
import queue
import sys
import threading
import time
import urllib.error
import urllib.request

log = logging.getLogger("dailybot")

MODES = ("running", "paused", "stopped")
PIN_MARK = {"paused": "⏸ Trading PAUSED", "stopped": "⏹ Trading STOPPED"}
COMMANDS = [("status", "Equity, positions, orders and mode"), ("pause", "No new positions (exits still run)"),
            ("stop", "No orders at all; cancels waiting orders"), ("start", "Resume normal trading"),
            ("help", "List the commands"), ("id", "Show your Telegram user id")]
MAX_AGE = 120            # commands older than this (sent while the bot was down) are ignored


def parse_admins(raw):
    out = set()
    for part in str(raw or "").replace(";", ",").replace(" ", ",").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            out.add(int(part))
    return out


class Control:
    def __init__(self, token, admins, log_chat_id=None, call=None):
        self.api = f"https://api.telegram.org/bot{token}/"
        self.admins = set(admins)
        self.log_chat_id = log_chat_id
        self.call = call or self._call
        self.commands = queue.Queue()
        self.offset = None
        self.bot_username = ""
        self._stop = threading.Event()
        self._warned_conflict = False
        self.thread = None

    # ---- Telegram API ----------------------------------------------------------------------------
    def _call(self, method, payload, timeout=15):
        req = urllib.request.Request(self.api + method, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode()).get("result")
        except urllib.error.HTTPError as e:
            try:
                desc = json.loads(e.read().decode() or "{}").get("description", e.reason)
            except Exception:
                desc = e.reason
            raise RuntimeError(f"HTTP {e.code}: {desc}") from None

    def reply(self, chat_id, text):
        try:
            self.call("sendMessage", {"chat_id": chat_id, "text": text[:4096], "parse_mode": "HTML",
                                      "link_preview_options": {"is_disabled": True}})
        except Exception as e:
            print(f"telegram control: could not reply ({e})", file=sys.stderr)

    # ---- start / poll ----------------------------------------------------------------------------
    def start(self):
        try:
            me = self.call("getMe", {}) or {}
            self.bot_username = (me.get("username") or "").lower()
            self.call("setMyCommands", {"commands": [{"command": c, "description": d} for c, d in COMMANDS]})
        except Exception as e:
            log.warning("Telegram commands: could not reach the bot (%s); commands may not work", e)
        self.thread = threading.Thread(target=self._poll, name="telegram-commands", daemon=True)
        self.thread.start()

    def stop(self):
        self._stop.set()

    def _poll(self):
        while not self._stop.is_set():
            try:
                self.poll_once(timeout=25)
            except Exception as e:
                msg = str(e)
                if "409" in msg and not self._warned_conflict:
                    self._warned_conflict = True
                    log.error("Telegram commands: another program is reading this bot's messages (%s). Is the "
                              "bot running in two places, or does the bot have a webhook? Commands may be missed.",
                              msg)
                time.sleep(5)

    def poll_once(self, timeout=0):
        payload = {"timeout": timeout, "allowed_updates": ["message"]}
        if self.offset is not None:
            payload["offset"] = self.offset
        result = self.call("getUpdates", payload, timeout + 10) if timeout else self.call("getUpdates", payload)
        for u in result or []:
            self.offset = u["update_id"] + 1
            self.handle_update(u)

    def handle_update(self, u):
        m = u.get("message") or {}
        text = (m.get("text") or "").strip()
        if not text.startswith("/"):
            return
        word, _, args = text.partition(" ")
        cmd, _, at = word[1:].partition("@")
        cmd = cmd.lower()
        if at and self.bot_username and at.lower() != self.bot_username:
            return                                          # a command for another bot in the same group
        chat = (m.get("chat") or {}).get("id")
        user = m.get("from") or {}
        uid = user.get("id")
        if cmd == "id":
            self.reply(chat, f"Your Telegram user id: <code>{uid}</code>")
            return
        if cmd not in {c for c, _ in COMMANDS}:
            return
        if time.time() - m.get("date", time.time()) > MAX_AGE:
            log.info("Telegram command /%s from %s ignored: sent while the bot was not running", cmd, uid)
            return
        if not self.admins:
            log.warning("Telegram command /%s from user %s not used: TELEGRAM_ADMINS is not set", cmd, uid)
            self.reply(chat, "Commands are off: TELEGRAM_ADMINS is not set where the bot runs (Render > "
                             f"Environment). Your Telegram user id is <code>{uid}</code>.")
            return
        if uid not in self.admins:
            log.warning("Telegram command /%s refused: user %s (%s) is not in TELEGRAM_ADMINS", cmd, uid,
                        user.get("username") or user.get("first_name") or "?")
            self.reply(chat, "Not allowed: you are not an admin of this bot.")
            return
        who = "@" + user["username"] if user.get("username") else (user.get("first_name") or str(uid))
        self.commands.put({"cmd": cmd, "args": args.strip(), "chat": chat, "user": uid, "who": who})

    def pending(self):
        out = []
        while True:
            try:
                out.append(self.commands.get_nowait())
            except queue.Empty:
                return out

    # ---- mode remembered as a pinned message in the log channel ------------------------------------------
    def load_mode(self):
        """The mode pinned in the log channel, or None if nothing (or something else) is pinned."""
        if not self.log_chat_id:
            return None
        try:
            chat = self.call("getChat", {"chat_id": self.log_chat_id}) or {}
        except Exception as e:
            log.warning("could not read the pinned mode from the Telegram channel (%s)", e)
            return None
        text = ((chat.get("pinned_message") or {}).get("text") or "")
        for mode, mark in PIN_MARK.items():
            if text.startswith(mark):
                return mode
        return "running" if text.startswith("▶️ Trading RUNNING") else None

    def save_mode(self, mode, who, when_text):
        """Pins the new mode in the log channel. Returns an error text, or None when it worked."""
        if not self.log_chat_id:
            return "no TELEGRAM_CHAT_ID"
        text = (PIN_MARK.get(mode, "▶️ Trading RUNNING") +
                f" - set by {who}, {when_text}. Pinned so the bot remembers it after a restart.")
        try:
            msg = self.call("sendMessage", {"chat_id": self.log_chat_id, "text": text,
                                            "disable_notification": True})
            self.call("pinChatMessage", {"chat_id": self.log_chat_id, "message_id": msg["message_id"],
                                         "disable_notification": True})
            return None
        except Exception as e:
            return str(e)
