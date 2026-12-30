"""Accidents: lost answers, crashes, missed evenings, half candles, account changes, splits. (Found by an independent review.)"""
import json
import os

import pandas as pd
import pytest

import multi_engine as me
from fake_market import FakeBroker, FakeData
from multi_bot import Runner
from multi_engine import DAILY, Engine
from test_multi import T, fade_trade
from test_multi_live import candles

NOW = T("2026-03-02 15:30:16")
SEC = pd.Timedelta(seconds=1)
SES = [(T(f"{d} 14:30"), T(f"{d} 21:00")) for d in ("2026-02-27", "2026-03-02", "2026-03-03")]


@pytest.fixture
def eng(tmp_path):
    b = FakeBroker(SES)
    b.now, b.px = NOW, {"SPY": 100.0, "QQQ": 200.0, "XLE": 50.0, "BOXX": 100.0}
    e = Engine(b, str(tmp_path))
    e.now = NOW
    return e


def lost(broker, n=10 ** 6, arrives=True):
    """The next n orders get no answer; arrives: Alpaca executes them all the same."""
    real, left = broker.submit, [n]

    def submit(*a, **k):
        if left[0] <= 0:
            return real(*a, **k)
        left[0] -= 1
        if arrives:
            real(*a, **k)
        raise ConnectionError("no answer")
    broker.submit = submit
    return real


def later(e, **k):
    e.now = e.broker.now = e.now + pd.Timedelta(**k)


def test_entry_that_arrived_without_an_answer_is_followed(eng):
    lost(eng.broker)
    lot = fade_trade(eng)
    assert lot["status"] == "wait" and eng.broker.pos["SPY"] == 25
    eng.flush(), eng.reconcile()
    assert lot["real"] and lot["status"] == "open" and lot["qty"] == 25 and not eng.st["outbox"]


def test_nothing_is_decided_while_alpaca_cannot_be_asked(eng):
    lost(eng.broker)
    find, eng.broker.find = eng.broker.find, lambda c: (_ for _ in ()).throw(ConnectionError("down"))
    lot = fade_trade(eng)
    for _ in range(80):                                          # 13 minutes: longer than an entry is good for
        later(eng, seconds=10)
        with pytest.raises(ConnectionError):
            eng.flush()
    assert lot["real"] and eng.st["outbox"]
    eng.broker.find = find
    eng.flush(), eng.reconcile()
    assert lot["status"] == "open" and lot["qty"] == 25


def test_entry_that_never_arrived_is_dropped_after_ten_minutes(eng):
    lost(eng.broker, arrives=False)
    lot = fade_trade(eng)
    later(eng, minutes=9)
    eng.flush()
    assert lot["real"]
    later(eng, minutes=2)
    eng.flush()
    assert not lot["real"] and "in time" in lot["why"] and not eng.broker.pos


def test_evening_outage_does_not_cost_the_entry(eng):
    real = lost(eng.broker, arrives=False)
    eng.now = eng.broker.now = T("2026-03-03 00:06")
    lot = eng.enter("D", "SPY", 1, T("2026-03-02 21:00"), 100.0, 0.5)
    for _ in range(40):
        later(eng, minutes=5)
        eng.flush()
    eng.broker.submit = real
    eng.flush()
    assert lot["real"] and lot["orders"]["E"]["oid"]


def test_crash_between_sending_and_saving(eng, tmp_path):
    real = eng.broker.submit

    def crash(*a, **k):
        real(*a, **k)
        raise KeyboardInterrupt
    eng.broker.submit = crash
    with pytest.raises(KeyboardInterrupt):
        fade_trade(eng)
    eng.broker.submit = real
    e = Engine(eng.broker, str(tmp_path))                        # hours later, from the state file
    e.now = eng.broker.now = NOW + pd.Timedelta(hours=3)
    e.flush(), e.reconcile()
    assert e.lots("SPY")[0]["status"] == "open" and e.net("SPY") == eng.broker.pos["SPY"] == 25


def test_exit_without_an_answer_books_the_real_result(eng, caplog):
    fade_trade(eng)
    real = lost(eng.broker, 1)
    eng.broker.px["SPY"] = 95.0
    eng.on_prices({"SPY": (95.0,) * 3})
    eng.flush(), eng.flush(), eng.reconcile()
    x = eng.st["closed"][-1]
    assert x["pnl"] < -120 and "by hand" not in caplog.text and "SPY" not in eng.broker.pos and real


def test_half_without_an_answer_then_the_stop(eng):
    for arrives in (True, False):
        lot = fade_trade(eng, t="2026-03-02 14:30" if arrives else "2026-03-02 13:30")
        real = lost(eng.broker, 1, arrives)
        eng.on_prices({"SPY": (106.0,) * 3}), eng.flush()
        eng.on_prices({"SPY": (95.0,) * 3})
        eng.broker.submit = real
        eng.flush(), eng.flush(), eng.reconcile()
        assert "SPY" not in eng.broker.pos and lot["id"] not in eng.st["lots"], arrives


def test_a_repeatedly_rejected_exit_is_not_hammered(eng):
    lot = eng.enter("D", "SPY", 1, T("2026-03-01 21:00"), 100.0, 0.1)
    eng.flush(), eng.reconcile()
    real, n = eng.broker.submit, [0]

    def submit(*a, **k):
        n[0] += 1
        held, op, eng.broker.is_open = eng.broker.pos, eng.broker.is_open, lambda: False
        oid = real(*a, **k)
        eng.broker.is_open = op
        eng.broker.orders[oid]["status"] = "rejected"
        return oid
    eng.broker.submit = submit
    eng.leave(lot, "all", 100.0)
    for _ in range(60):
        later(eng, seconds=10)
        eng.flush(), eng.reconcile()
    assert n[0] <= 8 and lot["qty"] == eng.broker.pos["SPY"]


def test_one_unknown_order_does_not_stop_the_rest(eng):
    a = eng.enter("D", "QQQ", 1, T("2026-03-01 21:00"), 200.0, 0.1)
    b = eng.enter("B", "SPY", 1, T("2026-03-02 14:30"), 100.0, 0.05, stop=96, tp=106, risk=4.0, h1=True)
    eng.flush()
    real = eng.broker.order
    eng.broker.order = lambda oid: (_ for _ in ()).throw(ConnectionError("x")) if oid == a["orders"]["E"]["oid"] else real(oid)
    with pytest.raises(ConnectionError):
        eng.reconcile()
    assert b["status"] == "open" and a["status"] == "wait"


def test_pause_cancels_entries_on_their_way(eng):
    eng.now = eng.broker.now = T("2026-03-03 00:06")             # evening: the order waits at Alpaca for the open
    a = eng.enter("D", "SPY", 1, T("2026-03-02 21:00"), 100.0, 0.5)
    eng.flush()
    b = eng.enter("D", "QQQ", 1, T("2026-03-02 21:00"), 200.0, 0.2)      # still in the outbox
    eng.set_mode("paused")
    eng.flush(), eng.reconcile()
    eng.broker.open_market(SES[2][0], {"SPY": 101.0, "QQQ": 200.0})
    eng.reconcile()
    assert not a["real"] and not b["real"] and not eng.broker.pos


# ---------------------------------------------------------------- partial fills and restarts
def restart(eng, tmp_path, hourly, daily=None, upto="2026-03-01", stage="r"):
    e = Engine(eng.broker, str(tmp_path / stage))
    e.now = eng.broker.now
    e.rebuild(eng.broker.my_orders(None), eng.broker.signed_positions(), daily or {}, hourly, set(), upto, T("2026-03-02 14:30"))
    e.now = eng.broker.now
    return e


def test_restart_during_a_partial_fill(eng, tmp_path):
    lot = fade_trade(eng)
    o = eng.broker.orders[lot["orders"]["E"]["oid"]]
    o.update(status="partially_filled", filled_qty=10)
    eng.broker.pos["SPY"] = 10
    e = restart(eng, tmp_path, {"SPY": candles()})
    assert e.lots("SPY", real=True)[0]["status"] == "wait"
    o.update(status="filled", filled_qty=25)
    eng.broker.pos["SPY"] = 25
    e.reconcile()
    assert e.net("SPY") == 25
    eng.broker.px["SPY"] = 95.0                                  # and now the exit is partly filled
    e.on_prices({"SPY": (90.0,) * 3}), e.flush()
    x = next(v for v in eng.broker.orders.values() if v["cid"].split("-")[4] == "X")
    x.update(status="partially_filled", filled_qty=12)
    eng.broker.pos["SPY"] = 13
    f = restart(eng, tmp_path, {"SPY": candles()}, stage="s")
    assert f.lots("SPY", real=True)[0]["qty"] == 25
    x.update(status="filled", filled_qty=25)
    eng.broker.pos.pop("SPY")
    f.reconcile()
    assert not f.lots(real=True) and f.st["closed"][-1]["pnl"] == pytest.approx(25 * (x["filled_avg_price"] - o["filled_avg_price"]))


def test_damaged_state_file(tmp_path):
    for text in ("", '{"lots": {', "[]"):
        (tmp_path / "multi_state.json").write_text(text)
        e = Engine(FakeBroker(SES), str(tmp_path))
        assert e.fresh and not e.lots() and (tmp_path / "multi_state.damaged.json").exists()


def test_new_paper_account_starts_clean(eng, tmp_path):
    fade_trade(eng)
    eng.st["peak_equity"], eng.st["account"] = 100_000.0, "PA1"
    eng.save()
    b = FakeBroker(SES)
    b.now, b.px, b.number = NOW, {"SPY": 100.0}, "PA2"
    e = Engine(b, str(tmp_path))
    Runner(e, b, FakeData({}, {}), park=False).begin(NOW)
    assert not e.lots() and e.st["account"] == "PA2" and (e.st["peak_equity"] or 0) == 0
    assert os.path.exists(tmp_path / "multi_state.PA1.json") and json.load(open(tmp_path / "multi_state.json"))["account"] == "PA2"


def test_state_that_does_not_match_alpaca_is_rebuilt(eng, tmp_path):
    e = Engine(eng.broker, str(tmp_path / "x"))
    e.st["account"] = "PA1"
    e.st["done"]["B-SPY"] = "2026-03-02T14:30:00Z"
    e.save()
    fade_trade(eng)                                              # Alpaca holds 25 SPY that this state knows nothing about
    e = Engine(eng.broker, str(tmp_path / "x"))
    Runner(e, eng.broker, FakeData({"SPY": candles()}, {}), park=False).begin(NOW)
    assert e.net("SPY") == 25 and e.lots("SPY", real=True)[0]["stop"] < 100 and not e.st["blocked"]


def test_stock_split(eng, tmp_path):
    lot = fade_trade(eng)
    eng.on_prices({"SPY": (50.0,) * 3})                          # the price is there before the new share count
    assert not eng.st["outbox"] and eng.st["odd"]
    eng.broker.pos["SPY"], eng.broker.avg["SPY"], eng.broker.px["SPY"] = 50, eng.broker.avg["SPY"] / 2, 50.0
    eng.compare_positions(eng.broker.signed_positions())
    assert lot["qty"] == 50 and lot["entry"] == pytest.approx(50, abs=.1) and lot["stop"] == 48 and not eng.st["blocked"]
    eng.on_prices({"SPY": (50.0,) * 3})
    assert not eng.st["outbox"] and not eng.st["odd"]
    half = candles()
    half[["open", "high", "low", "close"]] /= 2                  # Alpaca's candles are on the new terms at once
    e = restart(eng, tmp_path, {"SPY": half})
    x = e.lots("SPY", real=True)[0]
    assert x["qty"] == 50 and x["stop"] < x["entry"] < 51 and e.net("SPY") == 50
    eng.broker.pos["SPY"] = 57                                   # bought by hand: no split
    eng.compare_positions(eng.broker.signed_positions())
    assert eng.st["blocked"]


# ---------------------------------------------------------------- the schedule
def days(*last, n=260, end="2026-03-02"):
    """Daily candles: a slow rise, then the given closes."""
    c = [100 + i * 0.1 for i in range(n - len(last))] + list(last)
    i = pd.bdate_range(end=end, periods=n)
    return pd.DataFrame({"open": c, "high": c, "low": c, "close": c}, index=i, dtype=float)


def test_missed_evening_sells_at_the_next_chance(tmp_path):
    ses = [(d + pd.Timedelta(hours=14.5), d + pd.Timedelta(hours=21)) for d in pd.bdate_range("2026-02-16", "2026-03-12", tz="UTC")]
    up = days(100, 90, 80, 95, 110, 115, end="2026-03-04")       # exit signal on 2, 3 and 4 March
    for disk in (True, False):
        b = FakeBroker(ses)
        b.now, b.px = T("2026-02-27 15:00"), {"SPY": 80.0}
        e = Engine(b, str(tmp_path / f"{disk}"))
        e.now = b.now
        e.enter("D", "SPY", 1, T("2026-02-26 21:00"), 80.0, 0.5), e.flush(), e.reconcile()
        e.st["done"] = {f"{k}-{s}": "2026-02-27" for k, s in DAILY}
        e.st["account"] = "PA1"
        e.save()
        b.now = T("2026-03-04 16:00:30")                         # back on Wednesday, in the middle of the session
        b.px["SPY"] = 112.0
        e = Engine(b, str(tmp_path / (f"{disk}" if disk else "empty")))
        r = Runner(e, b, FakeData({}, {"SPY": up}), park=False)
        r.begin(b.now), r.step(b.now)
        assert "SPY" not in b.pos and not e.lots("SPY", real=True), disk


def test_half_a_candle_is_no_signal(eng):
    x = candles()
    x.loc[x.index[-1], "whole"] = False
    r = Runner(eng, eng.broker, FakeData({"SPY": x}, {}), park=False)
    eng.st["done"] = {"B-SPY": "2026-03-02T13:30:00Z"} | {f"{k}-{s}": "2026-02-27" for k, s in DAILY}
    for s in (0, 60, 130, 140):
        eng.broker.now = NOW + s * SEC
        r.step(eng.broker.now)
    assert not eng.lots("SPY") and not eng.broker.pos and eng.st["done"]["B-SPY"] == "2026-03-02T13:30:00Z"


def test_evening_entries_free_the_idle_money_without_a_live_price(eng):
    eng.broker.pos["BOXX"], eng.broker.avg["BOXX"], eng.broker.cash = 475, 100.0, 2_500.0
    eng.now = eng.broker.now = T("2026-03-03 00:06")
    r = Runner(eng, eng.broker, FakeData({}, {}), park=True)
    r.hour_done, r.day_done, r.report_done, r.checked = SES[1][1], SES[1][1], SES[1][1], eng.now
    eng.enter("D", "SPY", 1, T("2026-03-02 21:00"), 100.0, 0.98)
    r.cash_due = True
    r.step(eng.now)
    eng.broker.open_market(SES[2][0], {"SPY": 100.0, "BOXX": 100.0})
    assert eng.broker.pos["SPY"] == 490 and eng.broker.cash > 0 and eng.broker.total() <= 1.0


def test_calendar_failure_uses_the_saved_one():
    from types import SimpleNamespace as NS
    from multi_bot import Broker
    b = Broker.__new__(Broker)
    b._short, b._sessions, b._day, b._retry, n = {}, [], None, None, [0]
    day = NS(open=pd.Timestamp("2026-03-02 09:30").to_pydatetime(), close=pd.Timestamp("2026-03-02 16:00").to_pydatetime())

    def cal(r):
        n[0] += 1
        if n[0] == 2:
            raise ConnectionError("x")
        return [day]
    b.c = NS(get_calendar=cal)
    first = b.sessions(NOW)
    assert b.sessions(NOW + 24 * 3600 * SEC) == first and b.sessions(NOW + 24 * 3600 * SEC + 60 * SEC) == first and n[0] == 2
    b.sessions(NOW + 25 * 3600 * SEC)
    assert n[0] == 3 and b._day == (NOW + 25 * 3600 * SEC).tz_convert("America/New_York").date()


def test_requests_have_a_time_limit():
    import socket
    from alpaca.trading.client import TradingClient
    from daily_bot import with_timeout
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0)), srv.listen()                     # accepts, but never answers
    c = with_timeout(TradingClient("PKx", "x", paper=True, url_override=f"http://127.0.0.1:{srv.getsockname()[1]}"), 1)
    c._session.trust_env = False
    with pytest.raises(Exception, match="[Tt]imed out|[Tt]imeout"):
        c.get_account()
    srv.close()
