"""The multi-strategy bot: orders, money limits, restarts and accidents. Replays use recorded prices when they are there."""
import logging

import numpy as np
import pandas as pd
import pytest

import config as C
import multi_bot
import multi_engine as me
import replay_data
from fake_market import FakeBroker, FakeData, replay
from multi_bot import Runner, hours_from_30min
from multi_engine import DAILY, Engine
from strategy import fade

T = lambda s: pd.Timestamp(s, tz="UTC")
SES = [(T("2026-03-02 14:30"), T("2026-03-02 21:00")), (T("2026-03-03 14:30"), T("2026-03-03 21:00"))]


@pytest.fixture
def eng(tmp_path):
    b = FakeBroker(SES)
    b.now = T("2026-03-02 15:30:05")
    b.px = {"SPY": 100.0, "QQQ": 200.0, "XLE": 50.0, "BOXX": 100.0, "XLF": 50.0}
    e = Engine(b, str(tmp_path))
    e.now = b.now
    return e


def fade_trade(e, sym="SPY", side=1, t="2026-03-02 14:30", close=100.0, share=0.05):
    x = e.enter("B", sym, side, T(t), close, share, stop=close - side * 4, tp=close + side * 6, risk=4.0, h1=True)
    e.flush()
    e.reconcile()
    return x


# ---------------------------------------------------------------- rules
def test_signal_rules():
    f = lambda o, h, l, c, **k: fade.signal(o, h, l, c, 1.0, **k)
    s = f(100, 100.1, 98.9, 99.0)                                # strong red candle closing at its low: buy
    assert s["side"] == 1 and s["stop"] == 95.0 and s["tp"] == 105.0
    assert f(99, 100.1, 98.9, 100.0)["side"] == -1               # strong green: short
    assert f(100, 100.1, 98.9, 99.8) is None                     # body too small
    assert f(100, 100.1, 98.0, 99.0) is None                     # does not close near its low
    assert f(100, 100.1, 93.9, 94.0) is None and f(100, 100.1, 93.9, 94.0, first=False)["side"] == 1
    assert fade.signal(100, 100.1, 98.9, 99.0, float("nan")) is None


def test_stop_counts_before_target_and_locks_profit():
    lot = dict(side=1, entry=100.0, stop=96.0, tp=106.0, risk=4.0, peak=0.0, h1=True)
    assert fade.check_exit(lot, 100, 107, 95) == ("all", 96.0)
    assert fade.check_exit(lot, 95, 95, 95) == ("all", 95)       # gap below the stop: the open price
    assert fade.check_exit(lot, 100, 106.5, 99) == ("half", 106.0)
    fade.raise_stop(lot, 101.9, 99)
    assert lot["stop"] == 96.0
    fade.raise_stop(lot, 102.1, 99)                              # half the stop distance: charges + 0.05% are safe
    assert lot["stop"] == pytest.approx(100.07)
    fade.raise_stop(lot, 105.0, 101)                             # over 70% of the way: keeps 70% of the best profit
    assert lot["stop"] == pytest.approx(103.5)
    fade.raise_stop(lot, 102, 101)
    assert lot["stop"] == pytest.approx(103.5)


def test_hour_candles_are_built_like_the_backtest():
    i = pd.date_range("2026-03-02 14:00", "2026-03-02 21:30", freq="30min", tz="UTC")
    b = pd.DataFrame({"open": range(len(i)), "high": [x + 10 for x in range(len(i))], "low": range(len(i)),
                      "close": [x + .5 for x in range(len(i))]}, index=i).astype(float)
    x = hours_from_30min(b, SES, T("2026-03-02 16:30:04"))
    assert [str(t.time()) for t in x.index] == ["14:30:00", "15:30:00"]          # premarket and running candle are out
    assert x.iloc[0][["open", "high", "low", "close"]].tolist() == [1.0, 12.0, 1.0, 2.5]
    full = hours_from_30min(b, SES, T("2026-03-02 21:00:05"))
    assert len(full) == 7 and full["end"].iloc[-1] == T("2026-03-02 21:00") and full["whole"].all()
    half = hours_from_30min(b, [(SES[0][0], T("2026-03-02 18:00"))], T("2026-03-02 19:00"))      # half day
    assert half["end"].iloc[-1] == T("2026-03-02 18:00") and len(half) == 4
    gap = hours_from_30min(b.drop(T("2026-03-02 15:00")), SES, T("2026-03-02 15:30"))
    assert not gap["whole"].iloc[0]


# ---------------------------------------------------------------- orders
def test_entry_half_and_rest(eng):
    lot = fade_trade(eng)
    assert lot["real"] and lot["status"] == "open" and lot["qty"] == 25 and lot["q1"] == 12
    eng.on_prices({"SPY": (106.0,) * 3})
    eng.flush(), eng.reconcile()
    assert eng.broker.pos["SPY"] == 13 and not lot["h1"]
    eng.on_prices({"SPY": (95.0,) * 3})
    eng.flush(), eng.reconcile()
    assert "SPY" not in eng.broker.pos and not eng.lots() and eng.st["closed"][-1]["real"]


def test_short_trade_and_whole_share_rounding(eng):
    lot = fade_trade(eng, "QQQ", -1, close=200.0)
    assert eng.broker.pos["QQQ"] == -13 and lot["qty"] == 13     # 12.5 rounds up
    eng.on_prices({"QQQ": (204.5,) * 3})
    eng.flush(), eng.reconcile()
    assert "QQQ" not in eng.broker.pos and eng.st["closed"][-1]["pnl"] < 0


def test_never_opposite_positions(eng):
    fade_trade(eng, "SPY", -1)
    x = eng.enter("D", "SPY", 1, T("2026-03-02 21:00"), 100.0, 0.5)
    assert not x["real"] and "opposite" in x["why"] and eng.broker.pos["SPY"] == -25
    assert fade_trade(eng, "SPY", -1, t="2026-03-02 15:30")["real"]              # same direction is fine


def test_money_limit_trims_then_skips(eng):
    a = eng.enter("D", "SPY", 1, T("2026-03-02 21:00"), 100.0, 0.98)
    b = fade_trade(eng, "QQQ", 1, close=200.0)
    c = fade_trade(eng, "XLE", 1, close=50.0)
    assert a["qty"] == 490 and b["real"] and b["qty"] * 200 <= 0.0201 * 50_000 and not c["real"] and "no room" in c["why"]
    assert eng.exposure() <= 1.001 * eng.broker.equity()


def test_opposite_order_waits_until_the_first_one_is_filled(eng):
    lot = eng.enter("D", "SPY", 1, T("2026-03-01 21:00"), 100.0, 0.1)
    eng.flush(), eng.reconcile()
    eng.broker.now = eng.now = T("2026-03-02 22:00")             # market closed
    eng.leave(lot, "all", 100.0)
    eng.flush()
    x = eng.enter("B", "SPY", -1, T("2026-03-02 20:30"), 100.0, 0.05, stop=104, tp=94, risk=4.0, h1=True)
    eng.flush()                                                  # FakeBroker would fail on a wash trade
    assert x["real"] and not x["orders"] and len(eng.st["outbox"]) == 1
    eng.broker.open_market(SES[1][0], {"SPY": 101.0})
    eng.reconcile(), eng.flush(), eng.reconcile()
    assert eng.broker.pos["SPY"] == -25


def test_refused_order_becomes_a_shadow(eng):
    eng.broker.refuse.add("SPY")
    lot = fade_trade(eng)
    assert not lot["real"] and "refused" in lot["why"] and not eng.st["outbox"] and not eng.broker.pos


def test_no_short_when_nothing_to_borrow(eng):
    eng.broker.no_short.add("SPY")
    assert "borrow" in fade_trade(eng, "SPY", -1)["why"]


def test_unfilled_exit_is_sent_again(eng):
    lot = eng.enter("D", "SPY", 1, T("2026-03-01 21:00"), 100.0, 0.1)
    eng.flush(), eng.reconcile()
    eng.broker.now = T("2026-03-02 22:00")
    eng.leave(lot, "all", 100.0)
    eng.flush()
    eng.broker.orders[lot["orders"]["X"]["oid"]]["status"] = "expired"
    eng.reconcile(), eng.flush()
    assert lot["orders"]["X"]["try"] == 1 and not lot["orders"]["X"].get("done")
    eng.broker.open_market(SES[1][0], {"SPY": 101.0})
    eng.reconcile()
    assert not eng.lots() and "SPY" not in eng.broker.pos


# ---------------------------------------------------------------- accidents
def test_vanished_position_never_opens_a_short(eng, caplog):
    fade_trade(eng)
    eng.broker.pos.clear()                                       # hand trade, or Alpaca reset the paper account
    eng.on_prices({"SPY": (90.0,) * 3})
    eng.flush(), eng.reconcile()
    assert not eng.broker.pos and not eng.lots() and "Alpaca holds 0" in caplog.text


def test_mismatch_blocks_only_that_symbol(eng):
    eng.broker.pos["SPY"] = 7
    assert eng.compare_positions(eng.broker.signed_positions() | {"TSLA": 3}) == ["TSLA"]
    assert "does not match" in fade_trade(eng)["why"] and fade_trade(eng, "QQQ", close=200.0)["real"]
    eng.broker.pos.pop("SPY")
    eng.compare_positions(eng.broker.signed_positions())
    assert not eng.st["blocked"]


def test_pause_and_stop(eng):
    lot = fade_trade(eng)
    eng.set_mode("paused")
    assert "paused" in fade_trade(eng, "QQQ", close=200.0)["why"]
    eng.on_prices({"SPY": (90.0,) * 3})
    eng.flush(), eng.reconcile()
    assert lot["id"] not in eng.st["lots"]                       # exits still run while paused
    eng.set_mode("running")
    fade_trade(eng, "XLE", close=50.0)
    eng.set_mode("stopped")
    eng.on_prices({"XLE": (40.0,) * 3})
    eng.flush()
    assert eng.broker.pos["XLE"] == 50                           # stopped: no orders at all


def test_same_signal_is_never_traded_twice(eng):
    assert fade_trade(eng) is not None and fade_trade(eng) is None and eng.broker.pos["SPY"] == 25


def test_drawdown_halt(eng):
    eng.st["peak_equity"] = 80_000.0
    assert "drawdown" in fade_trade(eng)["why"] and eng.st["halted"]


def test_watch_only_symbols_never_trade(eng):
    assert not (set(C.MULTI_WATCH_SYMBOLS) & {s for _, s in DAILY}) and not (set(C.MULTI_WATCH_SYMBOLS) & set(C.MULTI_FADE_SYMBOLS))


def test_idle_money_is_parked_and_freed(eng):
    eng.park(100.0)
    assert eng.broker.pos["BOXX"] == 475
    eng.broker.now = eng.now = T("2026-03-02 16:30:05")
    eng.enter("D", "SPY", 1, T("2026-03-01 21:00"), 100.0, 0.5)
    eng.flush(), eng.reconcile()
    eng.park(100.0, only_sell=True)
    assert 200 <= eng.broker.pos["BOXX"] <= 250 and eng.broker.cash > 0


def test_weak_strategy_warning(eng, caplog):
    eng.st["closed"] = [{"strat": "B", "real": True, "ret": -1.0, "pnl": -10.0} for _ in range(C.MULTI_WEAK_TRADES)]
    eng._weak("B"), eng._weak("B")
    assert caplog.text.count("weak spell") == 1


def test_exposure_setting(monkeypatch):
    for raw, want in (("", 1.0), ("150", 1.5), ("500", 1.9), ("abc", 1.0), ("100", 1.0)):
        monkeypatch.setenv("MAX_EXPOSURE_PCT", raw)
        assert multi_bot.max_exposure() == want


# ---------------------------------------------------------------- everything reaches Telegram
def test_every_event_has_a_card(eng):
    import telegram_log
    cards = []
    h = telegram_log.TelegramHandler("t", "-100", sender=lambda c: cards.append(c) or True)
    h.setFormatter(logging.Formatter("%(message)s"))
    me.log.addHandler(h)
    me.log.setLevel(logging.INFO)
    try:
        fade_trade(eng)
        fade_trade(eng, "SPY", -1, t="2026-03-02 15:30")          # opposite: skipped
        eng.on_prices({"SPY": (106.0,) * 3}), eng.flush(), eng.reconcile()
        eng.on_prices({"SPY": (95.0,) * 3}), eng.flush(), eng.reconcile()
        r = Runner(eng, eng.broker, FakeData({}, {}))
        r.report(eng.now)
        me.log.info("hb", extra=me.ev("heartbeat", **eng.heartbeat_data(50_000.0)))
    finally:
        me.log.removeHandler(h)
        h.close()
    titles = [c.title for c in cards]
    for want in ("BUY order sent · SPY", "Bought SPY", "Signal not traded · SPY SHORT", "SELL order sent · SPY",
                 "Half closed SPY · profit", "Closed SPY · loss", "Daily report", "Still running"):
        assert want in titles, (want, titles)
    assert all(c.rich_html() and c.classic_html() and c.plain() for c in cards)
    assert "1-hour fade" in eng.status_text(50_000.0)


# ---------------------------------------------------------------- replays of recorded prices
needs = pytest.mark.skipif(not replay_data.HAVE, reason="recorded prices (research/data) are not here")


@pytest.fixture(scope="module")
def market():
    return replay_data.load()


def run(market, tmp, start, end, restart=None, cap=1.0, mid=None):
    H, D, ses = market
    b, d = FakeBroker(ses), FakeData(H, D)
    b.now = T(start) - pd.Timedelta(hours=2)
    n = [0]

    def fresh():
        n[0] += 1
        e = Engine(b, str(tmp / f"s{n[0]}"), cap)
        e.save = lambda: None
        r = Runner(e, b, d, park=True)
        r.begin(b.now)
        last[:] = [r]
        return r
    last = []
    r = fresh()
    seen = {}

    def day(date, runner):
        seen.update({o["cid"]: o for o in b.orders.values()})
        return fresh() if restart and n[0] and date.day % restart == 0 else runner
    c = replay(r, b, H, D, T(start), T(end), each_day=day)
    return b, last[0], c


@needs
def test_replay_quarter_matches_after_restarts_without_a_disk(market, tmp_path):
    """The bot loses its memory every second evening (as on Render) and must end up with the same trades."""
    a, ra, ca = run(market, tmp_path / "a", "2026-07-01", "2026-10-01")
    b, rb, cb = run(market, tmp_path / "b", "2026-07-01", "2026-10-01", restart=2)
    ids = lambda x: {o["cid"].rsplit("-", 1)[0] for o in x.orders.values() if o["cid"].split("-")[1] in "DAB"}
    both, one = ids(a) & ids(b), ids(a) ^ ids(b)
    assert len(both) > 250 and len(one) <= 0.03 * len(both), (len(both), sorted(one))
    assert abs(ca.iloc[-1] / cb.iloc[-1] - 1) < 0.005
    assert not rb.e.st["blocked"] and a.max_gross <= 1.01 and b.max_gross <= 1.01
    for x, r in ((a, ra), (b, rb)):                              # the book and Alpaca agree at the end
        for s in {s for _, s in DAILY} | set(me.FADE):
            assert r.e.net(s) == x.pos.get(s, 0), s


@needs
def test_replay_matches_the_simulator_trade_by_trade(market, tmp_path):
    """Every 1-hour trade closed in the period: same entry candle, exit candle and result as an independent simulation."""
    H, _, _ = market
    _, r, _ = run(market, tmp_path, "2025-01-02", "2025-04-01")
    bot = {x["id"]: x for x in r.e.st["closed"] if x["strat"] == "B"}
    checked = 0
    for s in C.MULTI_FADE_SYMBOLS:
        for k, v in simulate(H[s], T("2025-04-01")).items():
            t_in = T(k)
            if t_in < T("2025-01-08") or f"B-{s}-{me.tag(t_in)}" not in bot:
                continue
            x = bot[f"B-{s}-{me.tag(t_in)}"]
            assert x["side"] == v["side"] and abs(x["ret"] - v["ret"]) < (0.6 if x["real"] else 0.01), (s, k, x, v)
            checked += 1
    assert checked > 80


def simulate(x, until):
    """Plain re-statement of the rules on one ETF, written separately from the engine: {signal time: result}"""
    o, h, l, c = (x[k].to_numpy(float) for k in ("open", "high", "low", "close"))
    pc = np.r_[np.nan, c[:-1]]
    tr = pd.Series(np.fmax(h - l, np.fmax(abs(h - pc), abs(l - pc))))
    atr = tr.rolling(14).mean().to_numpy()
    lots, wait, used, out = [], None, 0, {}
    for i in range(len(c)):
        if wait:
            wait["e"] = o[i] * (1 + wait["side"] * 1e-4)
            lots.append(wait)
            wait = None
        for q in lots:
            s, px, part = q["side"], None, 0.0
            if s * (o[i] - q["sl"]) <= 0:
                px, part = o[i], q["left"]
            elif (l[i] <= q["sl"]) if s > 0 else (h[i] >= q["sl"]):
                px, part = q["sl"], q["left"]
            elif q["left"] == 1 and ((h[i] >= q["tp"]) if s > 0 else (l[i] <= q["tp"])):
                px, part = (max(o[i], q["tp"]) if s > 0 else min(o[i], q["tp"])), 0.5
            if px is not None:
                full = part == q["left"]
                q["ret"] += part * s * (px * (1 - s * 1e-4 if full else 1) / q["e"] - 1) * 100
                q["left"] -= part
            if q["left"] > 0:
                q["pk"] = max(q["pk"], h[i] - q["e"] if s > 0 else q["e"] - l[i])
                fl, lk = q["e"] * 7e-4, 0
                if q["pk"] >= max(q["r"] / 2, 1.25 * fl):
                    lk = fl
                if q["pk"] >= 0.7 * s * (q["tp"] - q["e"]) and 0.7 * q["pk"] >= fl:
                    lk = max(lk, 0.7 * q["pk"])
                if lk:
                    q["sl"] = max(q["sl"], q["e"] + lk) if s > 0 else min(q["sl"], q["e"] - lk)
        for q in [q for q in lots if q["left"] <= 0]:
            if x.index[i] < until:
                out[q["t"]] = q
            lots.remove(q)
        used = used if lots else 0
        body, z = abs(c[i] - o[i]) / o[i] * 100, (c[i] - l[i]) / (h[i] - l[i] + 1e-12)
        s = -1 if c[i] > o[i] else 1
        if i < 49 or used >= 2 or body <= 0.3 or (not lots and body >= 5) or (z if s < 0 else 1 - z) < 0.85:
            continue
        if lots and lots[0]["side"] != s:
            continue
        r = 4 * atr[i]
        wait = dict(t=str(x.index[i].tz_localize(None)), side=s, r=r, sl=c[i] - s * r, tp=c[i] + s * 1.5 * r, left=1.0, pk=0.0, ret=0.0)
        used += 1
    return out
