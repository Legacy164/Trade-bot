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


def _capture_handler(**kw):
    cards = []
    h = telegram_log.TelegramHandler("t", "-100", sender=cards.append, **kw)
    h.setFormatter(logging.Formatter("%(message)s"))
    lg = logging.getLogger(f"tg-test-{id(h)}")
    lg.propagate = False
    lg.handlers = [h]
    lg.setLevel(logging.INFO)
    return h, lg, cards


def test_telegram_groups_plain_lines_into_one_card():
    h, lg, cards = _capture_handler()
    for i in range(5):
        lg.info("line %d", i)
    lg.debug("not sent")
    h.close()
    assert len(cards) == 1 and cards[0].title == "Log"
    assert [ln.split(" · ", 1)[1] for ln in cards[0].lines] == [f"line {i}" for i in range(5)]


def test_telegram_long_output_is_split_into_cards():
    h, lg, cards = _capture_handler()
    for i in range(telegram_log.MAX_CARD_LINES + 3):
        lg.info("line %d", i)
    h.close()
    assert [len(c.lines) for c in cards] == [telegram_log.MAX_CARD_LINES, 3]


def test_telegram_start_lines_become_one_card():
    h, lg, cards = _capture_handler(heartbeat_hours=None)
    lg.info("connected", extra=db.ev("startup_part", account="PA3UQ6GPB", equity=49581.85))
    lg.info("rebuilt", extra=db.ev("startup_part", rebuilt=True, open=[], others=[], peak=50000.0))
    lg.info("running", extra=db.ev("startup_part", host="Render", legs="RSI2 on SPY, RSI2 on QQQ", size="50%"))
    lg.info("addon", extra=db.ev("started", addon="ON (14 extra ETFs)", open=[]))
    lg.info("hb", extra=db.ev("heartbeat", equity=49581.85, legs=[("SPY", False)], addon="ON, 0 open"))
    h.close()
    assert len(cards) == 1
    c = cards[0]
    assert c.title == "Bot started"
    rows = dict(c.rows)
    assert rows["Where"] == "Render" and rows["Equity"] == "$49,581.85" and rows["Account"] == "PA3U…GPB · paper"
    assert "PA3UQ6GPB" not in c.rich_html() + c.classic_html()
    assert any("Open positions: none" in ln for ln in c.lines)


def test_telegram_heartbeat_every_few_hours():
    h, lg, cards = _capture_handler(heartbeat_hours=6)
    for _ in range(2):
        lg.info("hb", extra=db.ev("heartbeat", equity=1.0, legs=[("SPY", True)], addon="off, 0 open"))
    h.close()
    assert [c.title for c in cards] == ["Still running"]
    assert dict(cards[0].rows)["Positions"] == "SPY IN"


def test_telegram_trade_cards():
    import tg_cards
    o = tg_cards.order(dict(side="buy", symbol="XLF", strategy="RSI2", qty=86, close=55.52, value=4774.72,
                            pct=9.6, scale=0.8, signal_date="2026-12-23", asset="stock", group="addon"))
    assert o.title == "BUY order sent · XLF (add-on)" and dict(o.rows)["Order value"] == "$4,774.72"
    f = tg_cards.fill(dict(side="sell", symbol="SPY", qty=10, price=710.0, entry_price=700.0, pnl=100.0,
                           ret=1.4286, days=3))
    assert f.title == "Sold SPY · profit" and dict(f.rows)["Profit / loss"] == "+$100.00 (+1.43%)"
    loss = tg_cards.fill(dict(side="sell", symbol="SPY", qty=1, price=690.0, entry_price=700.0, pnl=-10.0, ret=-1.4))
    assert loss.emoji == "🔻" and dict(loss.rows)["Profit / loss"] == "-$10.00 (-1.40%)"


def test_telegram_cards_escape_text_and_are_well_formed():
    import re
    import tg_cards
    c = tg_cards.log_lines("ERROR", [(0, "bad <b> & </table> text", "Traceback <x>")])
    for doc in (c.rich_html(), c.classic_html()):
        assert "<b> &" not in doc and "&lt;b&gt; &amp; &lt;/table&gt;" in doc
        for t in set(re.findall(r"<([a-z0-9]+)[ >]", doc)):     # every tag opened is closed
            assert len(re.findall(rf"<{t}[ >]", doc)) == doc.count(f"</{t}>"), t
    assert "<details><summary>Details</summary>" in c.rich_html()
    assert "<blockquote expandable>" in c.classic_html()


def test_telegram_falls_back_to_a_normal_message_when_rich_is_refused(monkeypatch):
    import tg_cards
    calls = []

    def fake_call(self, method, payload):
        calls.append((method, payload))
        if method == "sendRichMessage":
            return False, "HTTP 404: Not Found"
        return True, ""
    monkeypatch.setattr(telegram_log.TelegramHandler, "_call", fake_call)
    h = telegram_log.TelegramHandler("t", "-100")
    card = tg_cards.stopped()
    h._deliver(card)
    h._deliver(card)                                            # rich not tried again after a 404
    h.close()
    assert [m for m, _ in calls] == ["sendRichMessage", "sendMessage", "sendMessage"]
    assert calls[1][1]["parse_mode"] == "HTML" and calls[1][1]["text"].startswith("<b>⏹ Bot stopped</b>")
    assert calls[0][1]["rich_message"]["html"].startswith("<h3>⏹ Bot stopped</h3>")


def test_telegram_warning_level_still_sends_trades():
    h, lg, cards = _capture_handler()
    h.min_level = logging.WARNING
    lg.info("plain info")
    lg.info("sold", extra=db.ev("fill", side="buy", symbol="QQQ", qty=4, price=600.0, date="2026-12-22"))
    lg.warning("careful")
    h.close()
    assert [c.title for c in cards] == ["Bought QQQ", "Warning"]


def test_telegram_off_without_token(monkeypatch, caplog):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100")
    lg = logging.getLogger("tg-off")
    assert telegram_log.attach(lg) is None
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "put-your-new-token-here")
    assert telegram_log.attach(lg) is None


def test_telegram_failure_never_raises(capsys):
    import tg_cards
    h = telegram_log.TelegramHandler("bad", "-100")
    h.api = "http://127.0.0.1:9/"                               # nothing listens: send fails quietly
    h._deliver(tg_cards.stopped())
    h.close()
    assert "telegram" in capsys.readouterr().err


def test_main_start_on_koyeb_rebuilds_state_and_logs_to_telegram(tmp_path, monkeypatch):
    """The whole start as on Koyeb: keys and settings from the environment, no state file, every log line sent
    to Telegram, clean stop on SIGTERM (simulated by KeyboardInterrupt from the loop's sleep)."""
    import telegram_control
    cards = []
    monkeypatch.setattr(telegram_log.TelegramHandler, "_deliver", lambda self, card: cards.append(card))
    monkeypatch.setattr(telegram_control.Control, "start", lambda self: None)      # no network in tests
    monkeypatch.setattr(telegram_control.Control, "load_mode", lambda self: None)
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
    assert [c.title for c in cards] == ["Bot started", "Still running", "Bot stopped"]
    start = cards[0]
    rows = dict(start.rows)
    assert rows["Where"] == "Koyeb (was)"
    assert "BUSY mode" in rows["Add-on"]
    assert any(ln == "Open positions: QQQ 4 @ 600.00" for ln in start.lines)
    assert "<table bordered compact>" in start.rich_html()
    st = __import__("json").load(open(os.path.join(str(tmp_path), "daily_state.json")))
    assert st["legs"]["QQQ"]["qty"] == 4


def test_start_failure_is_logged_plainly_and_waits(tmp_path, monkeypatch):
    cards, slept = [], []
    monkeypatch.setattr(telegram_log.TelegramHandler, "_deliver", lambda self, card: cards.append(card))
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
    err = [c for c in cards if c.title == "Error"]
    assert err and "could not start" in err[0].lines[0] and "unauthorized" in err[0].lines[0]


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
    assert "sell NOT sent" in caplog.text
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


def test_every_log_line_and_every_trade_reaches_telegram(tmp_path):
    """A whole trade cycle on the fake broker: every record the bot logs must appear in Telegram, either as its
    own card (start, orders, fills, heartbeat, stop) or as a line of a log / warning / error card."""
    import numpy as np
    records = []

    class Keep(logging.Handler):
        def emit(self, record):
            records.append(record)
    keep = Keep()
    cards = []
    tg = telegram_log.TelegramHandler("t", "-100", sender=cards.append)
    tg.setFormatter(logging.Formatter("%(message)s"))
    db.log.addHandler(keep)
    db.log.addHandler(tg)
    db.log.setLevel(logging.INFO)
    try:
        b = db.FakeDailyBroker(cash=50_000)
        eng = db.DailyEngine(b, data_dir=str(tmp_path))
        db.log.info("connected", extra=db.ev("startup_part", account="PA1234567", equity=50_000.0))
        db.log.info("running", extra=db.ev("started", host="test", legs="RSI2 on SPY", addon="off"))
        spy = next(x for x in C.DAILY_LEGS if x["symbol"] == "SPY")
        idx = pd.bdate_range("2025-01-01", periods=262)
        px = np.r_[np.linspace(500, 700, 259), [690, 680, 670]]            # pullback: RSI(2) low -> entry
        bars = pd.DataFrame({"close": px}, index=idx)
        eng.process(spy, bars)                                             # BUY order
        b.on_open("SPY", idx[-1] + pd.offsets.BDay(1), 671.0)
        idx2 = pd.bdate_range(idx[0], periods=265)
        px2 = np.r_[px, [690, 705, 720]]                                   # bounce: RSI(2) high -> exit
        eng.process(spy, pd.DataFrame({"close": px2}, index=idx2))          # fills the buy, SELL order
        b.on_open("SPY", idx2[-1] + pd.offsets.BDay(1), 721.0)
        eng.reconcile(spy)                                                 # fills the sell (profit)
        oid = b.submit("QQQ", "buy", 3, "stock")                           # an order that expires
        eng.st["legs"]["QQQ"]["pending"] = {"id": oid, "side": "buy", "signal_date": "2026-12-23"}
        b.orders[oid]["status"] = "expired"
        eng.reconcile(next(x for x in C.DAILY_LEGS if x["symbol"] == "QQQ"))
        db.log.info("hb", extra=db.ev("heartbeat", **eng.status_data(50_500.0)))
        try:
            raise RuntimeError("boom")
        except RuntimeError as e:
            db.log.error("SPY: %s", e, exc_info=True)
        db.log.info("stopped", extra=db.ev("stopped"))
    finally:
        db.log.removeHandler(keep)
        db.log.removeHandler(tg)
        tg.close()

    titles = [c.title for c in cards]
    text = "\n".join(c.plain() for c in cards)
    events = [r for r in records if getattr(r, "event", None)]
    plain = [r for r in records if not getattr(r, "event", None)]
    assert plain, "the trade cycle should also log plain lines"
    for r in plain:                                                        # every plain line is in a card
        assert r.getMessage() in text, r.getMessage()
    kinds = [r.event for r in events]
    assert kinds.count("order") == 2 and kinds.count("fill") == 2
    assert "Bot started" in titles and "Still running" in titles and "Bot stopped" in titles
    assert "BUY order sent · SPY" in titles and "SELL order sent · SPY" in titles
    assert "Bought SPY" in titles and "Sold SPY · profit" in titles
    sold = next(c for c in cards if c.title == "Sold SPY · profit")
    assert dict(sold.rows)["Profit / loss"].startswith("+$")
    assert any(c.title.startswith("Warning") and "ended expired without a fill" in c.plain() for c in cards)
    err = next(c for c in cards if c.title == "Error")
    assert "SPY: boom" in err.plain() and "Traceback" in err.details[1]
    assert titles.index("BUY order sent · SPY") < titles.index("Bought SPY") < titles.index("Sold SPY · profit")


def test_cards_that_fail_to_send_are_kept_and_resent_in_order():
    import tg_cards
    sent, up = [], {"v": False}

    def flaky(card):
        if not up["v"]:
            return False
        sent.append(card.title)
        return True
    h = telegram_log.TelegramHandler("t", "-100", sender=flaky)
    for t in ("one", "two", "three"):
        h.send(tg_cards.Card("x", t))
    assert sent == [] and [c.title for c in h.unsent] == ["one", "two", "three"]
    up["v"] = True
    h.send(tg_cards.Card("x", "four"))
    h.close()
    assert sent == ["one", "two", "three", "four"] and not h.unsent
