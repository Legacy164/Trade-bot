"""Tests for the deployment pieces: .env loading, ADDON_MODE, Telegram logging, rebuilding state from Alpaca."""
import logging
import os
import time

import pandas as pd

import config as C
import daily_bot as db
import envfile
import telegram_log


def test_env_file_fills_missing_values_but_never_overrides(tmp_path, monkeypatch):
    f = tmp_path / ".env"
    f.write_text('# comment\nA_ONE=1\nexport A_TWO="two words"\nA_THREE=x # note\nA_KEEP=from-file\nA_EMPTY=\n',
                 encoding="utf-8")
    monkeypatch.setenv("A_KEEP", "from-koyeb")
    for k in ("A_ONE", "A_TWO", "A_THREE", "A_EMPTY"):
        monkeypatch.delenv(k, raising=False)
    assert envfile.load(str(f))
    assert os.environ["A_ONE"] == "1"
    assert os.environ["A_TWO"] == "two words"
    assert os.environ["A_THREE"] == "x"
    assert os.environ["A_KEEP"] == "from-koyeb"
    assert os.environ["A_EMPTY"] == ""
    assert not envfile.load(str(tmp_path / "missing.env"))


def test_addon_mode_setting_overrides_switch_files(tmp_path, monkeypatch):
    d = str(tmp_path)
    open(os.path.join(d, C.ADDON_SWITCH_FILE), "w").close()
    monkeypatch.delenv("ADDON_MODE", raising=False)
    assert db.addon_on(d) and not db.addon_busy(d)              # file decides when ADDON_MODE is empty
    monkeypatch.setenv("ADDON_MODE", "off")
    assert not db.addon_on(d)
    monkeypatch.setenv("ADDON_MODE", "busy")
    assert db.addon_on(d) and db.addon_busy(d)
    assert db.addon_settings(d)["busy"]
    monkeypatch.setenv("ADDON_MODE", "ON")
    assert db.addon_on(d) and not db.addon_busy(d)
    monkeypatch.setenv("ADDON_MODE", "maybe")
    assert not db.addon_on(d)


def test_fresh_start_rebuilds_positions_and_orders_from_the_broker(tmp_path, monkeypatch):
    monkeypatch.setenv("ADDON_MODE", "on")
    b = db.FakeDailyBroker(cash=50_000)
    b.submit("SPY", "buy", 10, "stock")
    b.on_open("SPY", "2026-12-21", 700.0)
    b.submit("XLF", "buy", 20, "stock")                          # waiting for the open
    b.pos["GLD"] = 5.0                                           # a switched-off leg: not the bot's to manage
    b.last["GLD"] = 300.0
    b.pos["TSLA"] = 3.0                                          # not one of the bot's symbols
    b.last["TSLA"] = 400.0
    eng = db.DailyEngine(b, data_dir=str(tmp_path))
    assert eng.fresh
    eng.sync_from_broker()
    spy, xlf = eng.st["legs"]["SPY"], eng.st["legs"]["XLF"]
    assert spy["qty"] == 10 and spy["entry_price"] == 700.0 and spy["entry_date"]
    assert xlf["qty"] == 0 and xlf["pending"]["side"] == "buy" and xlf["pending"]["id"] == "d2"
    assert eng.st["legs"]["GLD"]["qty"] == 0
    assert eng.st["peak_equity"] >= 50_000 - 1
    # saved, so the next start is not fresh; the synced order is then booked normally
    eng2 = db.DailyEngine(b, data_dir=str(tmp_path))
    assert not eng2.fresh and eng2.st["legs"]["SPY"]["qty"] == 10
    b.on_open("XLF", "2026-12-22", 55.0)
    leg = next(x for x in db.addon_legs(str(tmp_path)) if x["symbol"] == "XLF")
    assert eng2.reconcile(leg) and eng2.st["legs"]["XLF"]["qty"] == 20
    # the rebuilt SPY position is sold by the bot like any other (it can only sell what it holds)
    spy_leg = next(x for x in C.DAILY_LEGS if x["symbol"] == "SPY")
    oid = b.submit("SPY", "sell", eng2.st["legs"]["SPY"]["qty"], "stock")
    eng2.st["legs"]["SPY"]["pending"] = {"id": oid, "side": "sell", "signal_date": "2026-12-22"}
    b.on_open("SPY", "2026-12-23", 710.0)
    assert eng2.reconcile(spy_leg) and eng2.st["legs"]["SPY"]["qty"] == 0
    rows = pd.read_csv(os.path.join(str(tmp_path), "daily_trades.csv"))
    assert rows.iloc[-1]["symbol"] == "SPY" and round(rows.iloc[-1]["pnl_usd"], 2) == 100.0


def test_existing_state_is_not_rebuilt(tmp_path):
    eng = db.DailyEngine(db.FakeDailyBroker(), data_dir=str(tmp_path))
    eng.save()
    assert not db.DailyEngine(db.FakeDailyBroker(), data_dir=str(tmp_path)).fresh


def test_telegram_batches_lines_into_few_messages():
    sent = []
    h = telegram_log.TelegramHandler("t", "-100", sender=sent.append)
    h.setFormatter(logging.Formatter("%(message)s"))
    lg = logging.getLogger("tg-test")
    lg.propagate = False
    lg.addHandler(h)
    lg.setLevel(logging.INFO)
    for i in range(5):
        lg.info("line %d", i)
    lg.debug("not sent")
    h.close()
    lg.removeHandler(h)
    assert "\n".join(sent) == "\n".join(f"line {i}" for i in range(5))
    assert len(sent) == 1


def test_telegram_long_output_is_split_under_the_limit():
    chunks = telegram_log._chunks(["x" * 3000, "y" * 3000, "z" * 5000])
    assert all(len(c) <= telegram_log.MAX_LEN for c in chunks) and len(chunks) == 3


def test_telegram_off_without_token(monkeypatch, caplog):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100")
    lg = logging.getLogger("tg-off")
    assert telegram_log.attach(lg) is None
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "put-your-new-token-here")
    assert telegram_log.attach(lg) is None


def test_telegram_failure_never_raises():
    h = telegram_log.TelegramHandler("bad", "-100")
    h.url = "http://127.0.0.1:9/nothing"                        # nothing listens: send fails quietly
    h.setFormatter(logging.Formatter("%(message)s"))
    h.emit(logging.LogRecord("x", logging.INFO, "", 0, "hello", None, None))
    time.sleep(0.1)
    h.close()


def test_main_start_on_koyeb_rebuilds_state_and_logs_to_telegram(tmp_path, monkeypatch):
    """The whole start as on Koyeb: keys and settings from the environment, no state file, every log line sent
    to Telegram, clean stop on SIGTERM (simulated by KeyboardInterrupt from the loop's sleep)."""
    sent = []
    monkeypatch.setattr(telegram_log.TelegramHandler, "_post", lambda self, text: sent.append(text))
    monkeypatch.setenv("ALPACA_API_KEY", "PKTEST")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "x")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-1005961893636")
    monkeypatch.setenv("ADDON_MODE", "busy")
    monkeypatch.setenv("BOT_NAME", "Koyeb (was)")
    monkeypatch.setenv("BOT_DATA_DIR", str(tmp_path))
    fake = db.FakeDailyBroker(cash=50_000)
    fake.submit("QQQ", "buy", 4, "stock")
    fake.on_open("QQQ", "2026-12-22", 600.0)
    monkeypatch.setattr(db, "AlpacaDailyBroker", lambda k, s: fake)

    class NoData:
        def __init__(self, *a):
            pass

        def stock_daily(self, sym, now):
            return pd.DataFrame()
    monkeypatch.setattr(db, "AlpacaDailyData", NoData)
    monkeypatch.setattr(db.time, "sleep", lambda s: (_ for _ in ()).throw(KeyboardInterrupt()))
    monkeypatch.setattr(db.sys, "argv", ["daily_bot.py"])
    old_dir, old_handlers = C.DATA_DIR, list(db.log.handlers)
    cwd = os.getcwd()
    try:
        db.main()
    finally:
        os.chdir(cwd)
        for h in db.log.handlers[len(old_handlers):]:
            db.log.removeHandler(h)
        C.DATA_DIR = old_dir
    text = "\n".join(sent)
    assert "no saved state: rebuilt from Alpaca. Open: QQQ 4 @ 600.00" in text
    assert "daily bot running on Koyeb (was)" in text
    assert "add-on is ON, BUSY mode" in text
    assert "stopped" in text                                     # last lines flushed before exit
    st = __import__("json").load(open(os.path.join(str(tmp_path), "daily_state.json")))
    assert st["legs"]["QQQ"]["qty"] == 4


def test_start_failure_is_logged_plainly_and_waits(tmp_path, monkeypatch):
    sent, slept = [], []
    monkeypatch.setattr(telegram_log.TelegramHandler, "_post", lambda self, text: sent.append(text))
    for k, v in {"ALPACA_API_KEY": "PKTEST", "ALPACA_SECRET_KEY": "x", "TELEGRAM_BOT_TOKEN": "1:a",
                 "TELEGRAM_CHAT_ID": "-100", "BOT_DATA_DIR": str(tmp_path)}.items():
        monkeypatch.setenv(k, v)

    def refuse(k, s):
        raise RuntimeError('{"message": "unauthorized."}')
    monkeypatch.setattr(db, "AlpacaDailyBroker", refuse)
    monkeypatch.setattr(db.time, "sleep", slept.append)
    monkeypatch.setattr(db.sys, "argv", ["daily_bot.py"])
    old_dir, old_handlers, cwd = C.DATA_DIR, list(db.log.handlers), os.getcwd()
    try:
        try:
            db.main()
            raise AssertionError("main() should exit")
        except SystemExit as e:
            assert e.code == 1
    finally:
        os.chdir(cwd)
        for h in db.log.handlers[len(old_handlers):]:
            db.log.removeHandler(h)
        C.DATA_DIR = old_dir
    assert slept == [db.START_RETRY_SECONDS]
    assert "could not start" in "\n".join(sent) and "unauthorized" in "\n".join(sent)


def _held_leg_engine(tmp_path, qty=10):
    b = db.FakeDailyBroker(cash=50_000)
    eng = db.DailyEngine(b, data_dir=str(tmp_path))
    if qty:
        b.submit("SPY", "buy", qty, "stock")
        b.on_open("SPY", "2026-12-21", 700.0)
        eng.st["legs"]["SPY"].update(qty=float(qty), entry_price=700.0, entry_date="2026-12-21")
    return b, eng


def test_no_sell_when_alpaca_holds_less_than_the_bot_thinks(tmp_path, caplog):
    b, eng = _held_leg_engine(tmp_path)
    b.pos["SPY"] = 0.0                                           # sold elsewhere (another copy of the bot)
    assert eng._clash("SPY", "sell", 10)
    assert "NOT sent" in caplog.text and "two places" in caplog.text
    b.pos["SPY"] = 10.0
    assert not eng._clash("SPY", "sell", 10)


def test_no_buy_when_alpaca_already_has_an_order_or_position(tmp_path):
    b, eng = _held_leg_engine(tmp_path, qty=0)
    assert not eng._clash("QQQ", "buy", 5)
    b.submit("QQQ", "buy", 5, "stock")                           # another copy already sent it
    assert eng._clash("QQQ", "buy", 5)
    b.on_open("QQQ", "2026-12-22", 600.0)
    assert eng._clash("QQQ", "buy", 5)                           # now a position the bot did not buy


def test_process_skips_the_order_on_a_clash_but_marks_the_bar_done(tmp_path, caplog):
    import numpy as np
    b, eng = _held_leg_engine(tmp_path)
    b.pos["SPY"] = 0.0
    idx = pd.bdate_range("2025-01-01", periods=260)
    up = pd.DataFrame({"close": np.linspace(500, 760, 260)}, index=idx)     # RSI(2) high: exit signal
    up["open"] = up["high"] = up["low"] = up["close"]
    spy = next(x for x in C.DAILY_LEGS if x["symbol"] == "SPY")
    n = len(b.orders)
    eng.process(spy, up)
    assert "EXIT signal" in caplog.text and "sell NOT sent" in caplog.text
    assert len(b.orders) == n and eng.st["legs"]["SPY"]["pending"] is None
    assert eng.st["legs"]["SPY"]["last_bar"] == str(idx[-1].date())


def test_health_page_answers_without_private_data():
    import socket
    import urllib.request
    import health
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    srv = health.start(port)
    try:
        body = urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5).read().decode()
        assert body.startswith("ok") and "starting" in body
        health.beat()
        body = urllib.request.urlopen(f"http://127.0.0.1:{port}/anything", timeout=5).read().decode()
        assert "last check" in body and "$" not in body
        req = urllib.request.Request(f"http://127.0.0.1:{port}/", method="HEAD")
        assert urllib.request.urlopen(req, timeout=5).status == 200
    finally:
        srv.shutdown()
