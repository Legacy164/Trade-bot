"""The live layer of the multi-strategy bot: Alpaca's answers (stand-in connection, real alpaca-py request classes),
candles from two feeds, and network trouble."""
from types import SimpleNamespace as NS

import pandas as pd
import pytest

import config as C
import multi_bot
from fake_market import FakeBroker, FakeData
from multi_bot import Broker, Data, Runner
from multi_engine import Engine, Refused, parse_cid
from test_multi import SES, T, fade_trade

NOW = T("2026-03-02 15:30:16")


def order(n, cid="mb-B-SPY-202603021430-E-0", side="buy", status="filled", qty="10", t="2026-03-02T15:30:06Z"):
    return NS(id=f"id{n}", client_order_id=cid, symbol="SPY", side=NS(value=side), status=NS(value=status), qty=qty,
              filled_qty=qty if status == "filled" else "0", filled_avg_price="100.5" if status == "filled" else None,
              filled_at=pd.Timestamp(t) if status == "filled" else None, submitted_at=pd.Timestamp(t))


@pytest.fixture
def broker():
    b = Broker.__new__(Broker)
    b._short, b._sessions, b._day, b._retry = {}, [], None, None
    b.c = NS()
    return b


def test_calendar_times_and_half_days(broker):
    day = lambda d, c: NS(open=pd.Timestamp(f"{d} 09:30").to_pydatetime(), close=pd.Timestamp(f"{d} {c}").to_pydatetime())
    broker.c.get_calendar = lambda r: [day("2026-07-02", "16:00"), day("2026-11-27", "13:00")]
    s = broker.sessions(T("2026-11-27 12:00"))
    assert s == [(T("2026-07-02 13:30"), T("2026-07-02 20:00")), (T("2026-11-27 14:30"), T("2026-11-27 18:00"))]


def test_order_request_and_answer(broker):
    sent = []
    broker.c.submit_order = lambda r: sent.append(r) or order(1)
    assert broker.submit("SPY", -1, 10, "mb-B-SPY-202603021430-X-0") == "id1"
    r = sent[0]
    assert (r.symbol, r.qty, r.side.value, r.time_in_force.value, r.client_order_id) == ("SPY", 10, "sell", "day", "mb-B-SPY-202603021430-X-0")
    broker.c.get_order_by_id = lambda i: order(1)
    o = broker.order("id1")
    assert o["status"] == "filled" and o["filled_qty"] == 10 and o["filled_avg_price"] == 100.5 and o["filled_at"] == "2026-03-02T15:30:06Z"


def test_duplicate_id_follows_the_first_order(broker):
    def no(r):
        raise RuntimeError('{"code":40010001,"message":"client_order_id must be unique"}')
    broker.c.submit_order = no
    broker.c.get_order_by_client_id = lambda c: order(7, c)
    assert broker.submit("SPY", 1, 10, "mb-B-SPY-202603021430-E-0") == "id7"


def test_refusal_and_network_error_are_told_apart(broker):
    class APIError(Exception):
        def __init__(self, code):
            super().__init__(f"error {code}")
            self.status_code = code

    def fail(e):
        def f(r):
            raise e
        broker.c.submit_order = f
    fail(APIError(403))
    with pytest.raises(Refused):
        broker.submit("SPY", 1, 10, "x")
    for e in (APIError(500), APIError(429), ConnectionError("timeout")):
        fail(e)
        with pytest.raises(type(e)):
            broker.submit("SPY", 1, 10, "x")


def test_order_history_is_read_page_by_page(broker):
    t0 = pd.Timestamp("2026-01-01", tz="UTC")
    al = [order(i, f"mb-B-SPY-{i:012d}-E-0" if i % 2 else "by-hand", t=t0 + pd.Timedelta(minutes=i)) for i in range(1200)]
    broker.c.get_orders = lambda r: [o for o in al if o.submitted_at > pd.Timestamp(r.after)][:500]
    got = broker.my_orders(t0 - pd.Timedelta(days=1))
    assert len(got) == 600 and all(parse_cid(o["cid"]) for o in got)


def test_short_positions_are_negative(broker):
    broker.c.get_all_positions = lambda: [NS(symbol="SPY", qty="-5", side=NS(value="short"), avg_entry_price="1"),
                                          NS(symbol="QQQ", qty="7", side=NS(value="long"), avg_entry_price="1")]
    assert broker.signed_positions() == {"SPY": -5.0, "QQQ": 7.0}


def feed(prices):
    """A stand-in data client. prices: {feed: {start: (o, h, l, c)}}"""
    def bars(req):
        rows = [("SPY", t, *v) for t, v in prices[req.feed.value].items()
                if pd.Timestamp(req.start, tz="UTC") <= t <= pd.Timestamp(req.end, tz="UTC")]
        df = pd.DataFrame(rows, columns=["symbol", "timestamp", "open", "high", "low", "close"])
        return NS(df=df.set_index(["symbol", "timestamp"]))
    return NS(get_stock_bars=bars)


def test_newest_candle_comes_from_the_live_feed_and_is_corrected_later():
    d = Data.__new__(Data)
    d.cache = {}
    half = lambda *v: dict(zip(pd.date_range("2026-03-02 14:30", periods=len(v), freq="30min", tz="UTC"), v))
    sip = half((100, 101, 99, 100), (100, 100.5, 98, 98.5), (98, 99, 97, 98), (98, 99, 98, 99))
    d.stock = feed({"sip": sip, "iex": half((100, 100.9, 99.1, 100), (100, 100.4, 98.1, 98.6), (98, 99, 97, 98))})
    x = d.hourly(["SPY"], SES, NOW)["SPY"]                       # 15:30:06: the full market ends at 15:14
    assert len(x) == 1 and x["whole"].iloc[0] and x.iloc[0][["high", "low", "close"]].tolist() == [101, 98.1, 98.6]
    x = d.hourly(["SPY"], SES, T("2026-03-02 16:30:06"))["SPY"]
    assert x.iloc[0][["high", "low", "close"]].tolist() == [101, 98, 98.5]      # now the full market's numbers
    assert not x["whole"].iloc[-1]                               # the live feed has no 16:00 candle yet: incomplete


def test_old_trades_are_not_used_as_prices():
    d = Data.__new__(Data)
    d.stock = NS(get_stock_latest_trade=lambda r: {"SPY": NS(price=100, timestamp=NOW - pd.Timedelta(seconds=5)),
                                                   "EEM": NS(price=40, timestamp=NOW - pd.Timedelta(hours=1))})
    assert d.prices(["SPY", "EEM"], NOW) == {"SPY": (100.0, 100.0, 100.0)}


# ---------------------------------------------------------------- network trouble
@pytest.fixture
def eng(tmp_path):
    b = FakeBroker(SES)
    b.now = NOW
    b.px = {"SPY": 100.0, "QQQ": 200.0}
    e = Engine(b, str(tmp_path))
    e.now = NOW
    return e


def test_lost_answer_is_tried_again_with_the_same_id(eng):
    real, calls = eng.broker.submit, []

    def flaky(sym, side, qty, cid, ref=None):
        calls.append(cid)
        if len(calls) < 3:
            raise ConnectionError("no answer")
        return real(sym, side, qty, cid, ref)
    eng.broker.submit = flaky
    lot = fade_trade(eng)
    assert lot["real"] and not lot["orders"]
    eng.flush(), eng.flush(), eng.reconcile()
    assert len(set(calls)) == 1 and lot["status"] == "open" and eng.broker.pos["SPY"] == 25


def candles(n=80, last=(100.0, 100.05, 98.9, 99.0)):
    t = pd.date_range(end="2026-03-02 14:30", periods=n, freq="h", tz="UTC")
    x = pd.DataFrame({"open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0}, index=t)
    x.loc[t[-1], ["open", "high", "low", "close"]] = last
    x["end"], x["whole"] = t + pd.Timedelta(hours=1), True
    return x


def test_signal_check_is_repeated_after_a_failure_without_counting_twice(eng):
    d = FakeData({"SPY": candles()}, {})
    r = Runner(eng, eng.broker, d, park=False)
    eng.st["done"]["B-SPY"] = "2026-03-02T13:30:00Z"
    good, n = eng.broker.account, [0]

    def bad():
        n[0] += 1
        if n[0] == 1:
            raise ConnectionError("no answer")
        return good()
    eng.broker.account = bad
    with pytest.raises(ConnectionError):
        r.step(NOW)
    assert not eng.lots("SPY") and not eng.st["used"].get("SPY")
    eng.broker.now = NOW + pd.Timedelta(seconds=10)
    r.step(eng.broker.now)
    assert eng.st["used"]["SPY"] == 1 and eng.broker.pos["SPY"] == 25


def test_stops_still_work_when_candles_cannot_be_loaded(eng):
    fade_trade(eng)
    d = FakeData({}, {})
    d.hourly = lambda *a, **k: (_ for _ in ()).throw(ConnectionError("down"))
    d.prices = lambda syms, now, since=None: {"SPY": (95.0,) * 3}
    r = Runner(eng, eng.broker, d, park=False)
    with pytest.raises(ConnectionError):
        r.step(NOW + pd.Timedelta(minutes=1))
    assert "SPY" not in eng.broker.pos


def test_late_signal_is_not_traded(eng):
    r = Runner(eng, eng.broker, FakeData({"SPY": candles()}, {}), park=False)
    eng.st["done"]["B-SPY"] = "2026-03-02T13:30:00Z"
    eng.broker.now = NOW + pd.Timedelta(minutes=20)
    r.step(eng.broker.now)
    assert eng.lots("SPY")[0]["why"] == "the signal was seen too late" and not eng.broker.pos


def test_run_bot_choice(monkeypatch):
    import daily_bot
    import envfile
    import run_bot
    ran = []
    monkeypatch.setattr(envfile, "load", lambda *a: None)
    monkeypatch.setattr(daily_bot, "main", lambda: ran.append("daily"))
    monkeypatch.setattr(multi_bot, "main", lambda: ran.append("multi"))
    for v in ("", "multi", "daily"):
        monkeypatch.setenv("BOT", v)
        run_bot.main()
    assert ran == ["multi", "multi", "daily"]
    monkeypatch.setenv("BOT", "x")
    with pytest.raises(SystemExit):
        run_bot.main()


def test_feed_differences_are_reported(eng, caplog):
    caplog.set_level("INFO", logger="dailybot")
    r = Runner(eng, eng.broker, FakeData({}, {}), park=False)
    a = candles()
    r._compare_feeds({"SPY": a})
    b = pd.concat([candles(last=(100.0, 100.05, 98.5, 99.0)), pd.DataFrame(
        {"open": [99.0], "high": [99.1], "low": [98.9], "close": [99.0]}, index=[T("2026-03-02 15:30")])])
    r._compare_feeds({"SPY": b})
    assert "live feed said BUY, the full market says no trade" in caplog.text


def test_main_starts_shows_one_card_and_stops_cleanly(tmp_path, monkeypatch):
    import telegram_control as tc
    import telegram_log
    cards = []
    monkeypatch.setattr(telegram_log.TelegramHandler, "_deliver", lambda self, card: cards.append(card) or True)
    for k, v in {"ALPACA_API_KEY": "PKTEST", "ALPACA_SECRET_KEY": "x", "TELEGRAM_BOT_TOKEN": "1:a", "TELEGRAM_CHAT_ID": "-100",
                 "TELEGRAM_ADMINS": "5", "BOT_DATA_DIR": str(tmp_path), "BOT_NAME": "Render", "MAX_EXPOSURE_PCT": "100"}.items():
        monkeypatch.setenv(k, v)
    now = pd.Timestamp.now(tz="UTC").floor("s")
    b = FakeBroker([(now - pd.Timedelta(days=k, hours=8), now - pd.Timedelta(days=k, hours=2)) for k in range(5, 0, -1)]
                   + [(now + pd.Timedelta(days=1), now + pd.Timedelta(days=1, hours=6))])
    b.now, b.px = now, {"SPY": 100.0}
    monkeypatch.setattr(multi_bot, "Broker", lambda k, s: b)
    monkeypatch.setattr(multi_bot, "Data", lambda k, s: FakeData({}, {}))
    replies = []

    class Ctl(tc.Control):
        def start(self):
            self.commands.put({"cmd": "status", "args": "", "chat": 1, "who": "@a", "user": 5})
            self.commands.put({"cmd": "pause", "args": "", "chat": 1, "who": "@a", "user": 5})

        def load_mode(self):
            return None

        def save_mode(self, *a):
            return None

        def reply(self, chat, text):
            replies.append(text)
    monkeypatch.setattr(tc, "Control", Ctl)
    monkeypatch.setattr(multi_bot.time, "sleep", lambda s: (_ for _ in ()).throw(KeyboardInterrupt()))
    old, handlers, cwd = C.DATA_DIR, list(multi_bot.log.handlers), __import__("os").getcwd()
    try:
        multi_bot.main()
    finally:
        __import__("os").chdir(cwd)
        for h in multi_bot.log.handlers[len(handlers):]:
            multi_bot.log.removeHandler(h)
        C.DATA_DIR = old
    titles = [c.title for c in cards]
    assert titles[0] == "Bot started" and "Trading PAUSED" in titles and "Still running" in titles and titles[-1] == "Bot stopped", titles
    assert "Trading RUNNING" in replies[0] and "Open trades" in replies[0] and "PAUSED" in replies[1]
