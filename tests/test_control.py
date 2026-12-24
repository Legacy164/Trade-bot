"""Telegram commands: who may use them, what /pause /stop /start do, and that the mode survives a restart."""
import logging
import os
import time

import numpy as np
import pandas as pd

import config as C
import daily_bot as db
import telegram_control as tc

ADMIN, STRANGER = 1124015097, 555


class FakeApi:
    def __init__(self, pinned=None):
        self.calls, self.pinned = [], pinned

    def __call__(self, method, payload, timeout=None):
        self.calls.append((method, payload))
        if method == "sendMessage":
            return {"message_id": len(self.calls)}
        if method == "pinChatMessage":
            self.pinned = next(p["text"] for m, p in reversed(self.calls) if m == "sendMessage")
        if method == "getChat":
            return {"pinned_message": {"text": self.pinned}} if self.pinned else {}
        if method == "getMe":
            return {"username": "LegacyTradeBot"}
        return True

    def replies(self, chat):
        return [p["text"] for m, p in self.calls if m == "sendMessage" and p["chat_id"] == chat]


def msg(text, uid=ADMIN, chat=77, age=0, username="boss"):
    return {"update_id": 1, "message": {"text": text, "chat": {"id": chat}, "date": int(time.time() - age),
                                        "from": {"id": uid, "username": username}}}


def control(api=None):
    api = api or FakeApi()
    c = tc.Control("t", {ADMIN, 1123135015}, "-1005961893636", call=api)
    c.bot_username = "legacytradebot"
    return c, api


def test_admin_ids_from_the_setting():
    assert tc.parse_admins("1124015097,1123135015") == {1124015097, 1123135015}
    assert tc.parse_admins(" 1124015097 ; 1123135015 ,x") == {1124015097, 1123135015}
    assert tc.parse_admins("") == set()


def test_only_admins_commands_are_queued():
    c, api = control()
    c.handle_update(msg("/pause"))
    c.handle_update(msg("/pause@LegacyTradeBot"))
    c.handle_update(msg("/stop", uid=STRANGER, chat=88))
    c.handle_update(msg("/stop@SomeOtherBot"))
    c.handle_update(msg("/stop", age=600))                       # sent while the bot was down
    c.handle_update(msg("hello"))
    c.handle_update(msg("/id", uid=STRANGER, chat=88))
    got = c.pending()
    assert [x["cmd"] for x in got] == ["pause", "pause"] and got[0]["who"] == "@boss"
    assert any("Not allowed" in t for t in api.replies(88))
    assert any(str(STRANGER) in t for t in api.replies(88))


def test_without_admins_the_bot_says_why():
    api = FakeApi()
    c = tc.Control("t", set(), "-100", call=api)
    c.handle_update(msg("/start", chat=99))
    assert not c.pending() and "TELEGRAM_ADMINS is not set" in api.replies(99)[0] and str(ADMIN) in api.replies(99)[0]


def _engine(tmp_path):
    b = db.FakeDailyBroker(cash=50_000)
    return b, db.DailyEngine(b, data_dir=str(tmp_path))


def _bars(px):
    idx = pd.bdate_range("2025-01-01", periods=len(px))
    return pd.DataFrame({"close": px}, index=idx)


def test_pause_blocks_new_positions_but_exits_still_run(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="dailybot")
    b, eng = _engine(tmp_path)
    c, api = control()
    spy = next(x for x in C.DAILY_LEGS if x["symbol"] == "SPY")
    db.handle_command(eng, b, c, {"cmd": "pause", "args": "", "chat": 77, "who": "@boss", "user": ADMIN})
    assert eng.st["mode"] == "paused" and api.pinned.startswith("⏸ Trading PAUSED")
    dip = np.r_[np.linspace(500, 700, 259), [690, 680, 670]]
    eng.process(spy, _bars(dip))
    assert not b.orders and "ignored: trading is paused" in caplog.text
    # a position that is already open is still sold by its exit rule
    b.submit("SPY", "buy", 5, "stock")
    b.on_open("SPY", "2026-01-02", 600.0)
    eng.st["legs"]["SPY"].update(qty=5.0, entry_price=600.0, entry_date="2026-01-02")
    eng.process(spy, _bars(np.r_[dip, [690, 705, 720]]))
    assert eng.st["legs"]["SPY"]["pending"]["side"] == "sell"


def test_stop_cancels_waiting_orders_and_start_resumes(tmp_path):
    b, eng = _engine(tmp_path)
    c, api = control()
    oid = b.submit("QQQ", "buy", 3, "stock")
    eng.st["legs"]["QQQ"]["pending"] = {"id": oid, "side": "buy", "signal_date": "2026-12-23", "value": 1800}
    db.handle_command(eng, b, c, {"cmd": "stop", "args": "", "chat": 77, "who": "@boss", "user": ADMIN})
    assert eng.st["mode"] == "stopped" and b.orders[oid]["status"] == "canceled"
    assert eng.st["legs"]["QQQ"]["pending"] is None
    assert api.pinned.startswith("⏹ Trading STOPPED")
    db.handle_command(eng, b, c, {"cmd": "start", "args": "", "chat": 77, "who": "@boss", "user": ADMIN})
    assert eng.st["mode"] == "running" and api.pinned.startswith("▶️ Trading RUNNING")
    db.handle_command(eng, b, c, {"cmd": "start", "args": "", "chat": 77, "who": "@boss", "user": ADMIN})
    assert "Already running" in api.replies(77)[-1]


def test_status_reply(tmp_path):
    b, eng = _engine(tmp_path)
    c, api = control()
    eng.st["legs"]["SPY"].update(qty=5.0, entry_price=600.0, entry_date="2026-12-20")
    db.handle_command(eng, b, c, {"cmd": "status", "args": "", "chat": 77, "who": "@boss", "user": ADMIN})
    r = api.replies(77)[-1]
    assert "Trading RUNNING" in r and "SPY: 5 @ $600.00 since 2026-12-20" in r and "Equity" in r


def test_mode_survives_a_restart_without_disk(tmp_path):
    api = FakeApi()
    c, _ = control(api)
    assert c.save_mode("paused", "@boss", "24 Dec 19:20 IST") is None
    c2, _ = control(api)                                          # new container, no state file
    assert c2.load_mode() == "paused"
    c2.save_mode("running", "@boss", "now")
    assert control(api)[0].load_mode() == "running"
    assert control(FakeApi(pinned="some other pinned post"))[0].load_mode() is None


def test_main_applies_pinned_mode_and_commands(tmp_path, monkeypatch):
    """The whole start on a cloud host: no state file, the channel says PAUSED, an admin sends /stop."""
    import telegram_log
    cards = []
    monkeypatch.setattr(telegram_log.TelegramHandler, "_deliver", lambda self, card: cards.append(card))
    for k, v in {"ALPACA_API_KEY": "PKTEST", "ALPACA_SECRET_KEY": "x", "TELEGRAM_BOT_TOKEN": "1:a",
                 "TELEGRAM_CHAT_ID": "-100", "TELEGRAM_ADMINS": f"{ADMIN},1123135015",
                 "BOT_DATA_DIR": str(tmp_path), "BOT_NAME": "Render"}.items():
        monkeypatch.setenv(k, v)
    api = FakeApi(pinned="⏸ Trading PAUSED - set by @boss")

    class FakeControl(tc.Control):
        def __init__(self, token, admins, chat):
            super().__init__(token, admins, chat, call=api)

        def start(self):
            self.commands.put({"cmd": "stop", "args": "", "chat": 77, "who": "@boss", "user": ADMIN})
    monkeypatch.setattr(tc, "Control", FakeControl)
    fake = db.FakeDailyBroker(cash=50_000)
    monkeypatch.setattr(db, "AlpacaDailyBroker", lambda k, s: fake)

    class NoData:
        def __init__(self, *a):
            pass
    monkeypatch.setattr(db, "AlpacaDailyData", NoData)
    monkeypatch.setattr(db.time, "sleep", lambda s: (_ for _ in ()).throw(KeyboardInterrupt()))
    monkeypatch.setattr(db.sys, "argv", ["daily_bot.py"])
    old_dir, old_handlers, cwd = C.DATA_DIR, list(db.log.handlers), os.getcwd()
    try:
        db.main()
    finally:
        os.chdir(cwd)
        for h in db.log.handlers[len(old_handlers):]:
            db.log.removeHandler(h)
        C.DATA_DIR = old_dir
    start = next(c for c in cards if c.title == "Bot started")
    assert dict(start.rows)["Mode"].startswith("⏸ paused") and dict(start.rows)["Commands"] == "on, 2 admin(s)"
    assert any(c.title == "Trading STOPPED" and dict(c.rows)["By"] == "@boss" for c in cards)
    st = __import__("json").load(open(os.path.join(str(tmp_path), "daily_state.json")))
    assert st["mode"] == "stopped"
    assert api.pinned.startswith("⏹ Trading STOPPED")
    assert any("Trading STOPPED" in t for t in api.replies(77))
