import os
import sys

import numpy as np
import pandas as pd
import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import config as C  # noqa: E402
import daily_bot as db  # noqa: E402

PINE = "/home/claude/pine_test"


def _v2():
    if not os.path.exists(os.path.join(PINE, "v2_bt.py")):
        pytest.skip("backtest code not available")
    sys.path.insert(0, PINE)
    import v2_bt
    return v2_bt


@pytest.mark.parametrize("yahoo_sym,leg,strat", [
    ("SPY", {"symbol": "SPY", "strategy": "RSI2", "asset": "stock"}, "B"),
    ("QQQ", {"symbol": "QQQ", "strategy": "RSI2", "asset": "stock"}, "B"),
    ("BTC-USD", {"symbol": "BTC/USD", "strategy": "MACD", "asset": "crypto"}, "D"),
])
def test_replay_matches_backtest(tmp_path, monkeypatch, yahoo_sym, leg, strat):
    v = _v2()
    df = v.yahoo(yahoo_sym, "1990-01-01")
    monkeypatch.setattr(C, "DAILY_LEGS", [leg])
    broker = db.FakeDailyBroker(cash=1e9)
    eng = db.DailyEngine(broker, str(tmp_path))
    idx = df.index.tz_localize(None)
    for i in range(len(df)):
        broker.on_open(leg["symbol"], idx[i].date(), float(df["open"].iloc[i]))
        broker.on_close(leg["symbol"], float(df["close"].iloc[i]))
        bars = df.iloc[max(0, i - 419): i + 1].set_axis(idx[max(0, i - 419): i + 1])
        eng.process(leg, bars)
    got = pd.read_csv(os.path.join(str(tmp_path), "daily_trades.csv"))
    ref = v.backtest(df, strat, long_only=True)
    ref = ref[ref["x"] < len(df) - 1]                                      # drop a trade still open at the end
    ref = ref[ref["e"] >= 219]                                             # bot needs its first full window
    got = got[pd.to_datetime(got["entry_date"]) >= idx[219]]
    assert len(ref) > 40
    assert list(got["entry_date"]) == [str(idx[e].date()) for e in ref["e"]]
    assert list(got["exit_date"]) == [str(idx[x].date()) for x in ref["x"]]
    assert np.allclose(got["entry_price"], ref["pin"]) and np.allclose(got["exit_price"], ref["pout"])


def test_order_windows():
    t = lambda s: pd.Timestamp(s, tz="America/New_York").tz_convert("UTC")
    assert db.stock_window_open(t("2026-11-06 19:10")) and db.stock_window_open(t("2026-11-07 08:30"))
    assert not db.stock_window_open(t("2026-11-06 12:00")) and not db.stock_window_open(t("2026-07-06 09:30"))
    assert db.crypto_window_open(pd.Timestamp("2026-11-06 00:06", tz="UTC"))
    assert not db.crypto_window_open(pd.Timestamp("2026-11-06 00:02", tz="UTC"))


def _bars_with_entry(n=260):
    """Rising prices (above the 200-day) ending in a sharp 3-day drop -> RSI(2) <= 5 on the last bar."""
    c = np.linspace(100, 150, n)
    c[-3:] = [148, 146, 144]
    return pd.DataFrame({"open": c, "high": c, "low": c, "close": c},
                        index=pd.date_range("2025-01-01", periods=n, freq="B"))


def test_whole_shares_alloc_and_drawdown_halt(tmp_path, monkeypatch):
    leg = {"symbol": "SPY", "strategy": "RSI2", "asset": "stock"}
    monkeypatch.setattr(C, "DAILY_LEGS", [leg])
    b = db.FakeDailyBroker(cash=10_000)
    e = db.DailyEngine(b, str(tmp_path))
    bars = _bars_with_entry()
    e.process(leg, bars)
    o = b.orders["d1"]
    assert o["side"] == "buy" and o["qty"] == float(int(o["qty"])) and o["qty"] * 144 <= C.DAILY_ALLOC * 10_000
    # a second engine whose recorded peak is far above current equity must not open anything
    leg2 = {"symbol": "QQQ", "strategy": "RSI2", "asset": "stock"}
    monkeypatch.setattr(C, "DAILY_LEGS", [leg2])
    e2 = db.DailyEngine(db.FakeDailyBroker(cash=10_000), str(tmp_path / "x"))
    e2.st["peak_equity"] = 20_000
    e2.process(leg2, bars)
    assert e2.st["halted"] and e2.st["legs"]["QQQ"]["pending"] is None


def test_same_bar_is_processed_once(tmp_path, monkeypatch):
    leg = {"symbol": "SPY", "strategy": "RSI2", "asset": "stock"}
    monkeypatch.setattr(C, "DAILY_LEGS", [leg])
    b = db.FakeDailyBroker(cash=10_000)
    e = db.DailyEngine(b, str(tmp_path))
    bars = _bars_with_entry()
    e.process(leg, bars)
    e.process(leg, bars)
    assert len(b.orders) == 1


def test_disabled_legs_are_skipped(monkeypatch):
    legs = [{"symbol": "SPY", "strategy": "RSI2", "asset": "stock"},
            {"symbol": "GLD", "strategy": "RSI2", "asset": "stock", "enabled": False}]
    monkeypatch.setattr(C, "DAILY_LEGS", legs)
    assert [x["symbol"] for x in db.active_legs()] == ["SPY"]


def test_gld_slv_rules_run(tmp_path, monkeypatch):
    v = _v2()
    for sym in ["GLD", "SLV"]:
        leg = {"symbol": sym, "strategy": "RSI2", "asset": "stock"}
        monkeypatch.setattr(C, "DAILY_LEGS", [leg])
        df = v.yahoo(sym, "2000-01-01")
        b = db.FakeDailyBroker(cash=1e9)
        e = db.DailyEngine(b, str(tmp_path / sym))
        idx = df.index.tz_localize(None)
        for i in range(len(df) - 400, len(df)):
            b.on_open(sym, idx[i].date(), float(df["open"].iloc[i]))
            e.process(leg, df.iloc[i - 419:i + 1].set_axis(idx[i - 419:i + 1]))
        assert e.st["legs"][sym]["last_bar"] == str(idx[-1].date())


def test_vol_scale_matches_backtest():
    v = _v2()
    from strategy.daily_rules import vol_scale
    df = v.yahoo("SPY", "1990-01-01")
    c = df["close"]
    r = c.pct_change(); vol20 = r.rolling(20).std(); ref = vol20.rolling(252, min_periods=120).median().shift(1)
    ref_scale = (ref / vol20).clip(0.25, 2.0).to_numpy()
    for i in range(1000, len(df), 397):
        assert np.isclose(vol_scale(c.iloc[i - 419:i + 1].to_numpy()), ref_scale[i])


def test_vol_sizing_changes_position_size(tmp_path, monkeypatch):
    leg = {"symbol": "SPY", "strategy": "RSI2", "asset": "stock", "vol_sizing": True}
    monkeypatch.setattr(C, "DAILY_LEGS", [leg])
    b = db.FakeDailyBroker(cash=100_000)
    e = db.DailyEngine(b, str(tmp_path))
    bars = _bars_with_entry()
    from strategy.daily_rules import vol_scale
    s = vol_scale(bars["close"].to_numpy())
    e.process(leg, bars)
    assert b.orders["d1"]["qty"] == float(int(C.DAILY_ALLOC * s * 100_000 / 144))


def test_stock_orders_stay_inside_overnight_buying_power(tmp_path, monkeypatch):
    class Acct:
        equity, non_marginable_buying_power, buying_power, regt_buying_power = "50000", "50000", "200000", "100000"

    class Client:
        def get_account(self):
            return Acct()

    b = object.__new__(db.AlpacaDailyBroker)
    b.c = Client()
    a = b.account()
    assert a["margin_buying_power"] == 200000.0 and a["overnight_buying_power"] == 100000.0
    monkeypatch.setattr(C, "DAILY_LEGS", [{"symbol": "SPY", "strategy": "RSI2", "asset": "stock"},
                                          {"symbol": "QQQ", "strategy": "RSI2", "asset": "stock"}])
    e = db.DailyEngine(db.FakeDailyBroker(), str(tmp_path))
    assert e._stock_room(a, 0) == 0.95 * 100000.0              # the 2x overnight figure, not the 4x intraday one
    e.st["legs"]["QQQ"]["pending"] = {"id": "x", "side": "buy", "signal_date": "2026-11-10", "value": 30000.0}
    assert e._stock_room(a, 0) == 0.95 * 70000.0               # less the buy already waiting for the open
    e.st["legs"]["QQQ"]["pending"] = {"id": "x", "side": "sell", "signal_date": "2026-11-10"}
    assert e._stock_room(a, 0) == 0.95 * 100000.0              # a waiting sell frees nothing and costs nothing
    Acct.regt_buying_power = None
    assert e._stock_room(b.account(), 0) == 0.95 * 200000.0    # falls back if Alpaca does not send the figure
    Acct.buying_power, Acct.regt_buying_power = "40000", "100000"
    assert e._stock_room(b.account(), 0) == 0.95 * 40000.0     # Alpaca's live figure wins when it is lower


SEARCH = "/home/claude/twoyear/search"


def test_new_spy_qqq_settings_replay_matches_the_simulator(tmp_path, monkeypatch):
    """Every trading day 2009-2026 through the live engine with the 2026-12-12 SPY/QQQ settings gives the
    search simulator's trades (cost-free, legs in config order): same days, prices and share counts."""
    if not os.path.exists(os.path.join(SEARCH, "stocks.py")):
        pytest.skip("search code not available")
    sys.path.insert(0, SEARCH)
    import stocks as S
    legs = [x for x in C.DAILY_LEGS if x["symbol"] in ("SPY", "QQQ")]
    assert all(x["rsi_level"] == 15 and x["exit"] == "rsi70" and not x["trend_filter"] for x in legs)
    monkeypatch.setattr(C, "DAILY_LEGS", legs)
    monkeypatch.setattr(C, "ADDON_ENABLED", False)
    cfg = dict(mk="2", rsi=15, exit="rsi70", filter="none", stop="none")
    _, ref = S.simulate(cfg, S.CAL, S.FEAT, "2009-01-01", "2026-12-11", free=True, config_order=True)
    data = {s: S.load(s) for s in ("SPY", "QQQ")}
    cal = S.CAL[(S.CAL >= "2009-01-01") & (S.CAL <= "2026-12-11")]
    b = db.FakeDailyBroker(cash=50_000.0)
    e = db.DailyEngine(b, str(tmp_path))
    for d in cal:
        for s, df in data.items():
            b.on_open(s, d.date(), float(df.at[d, "open"]))
        for s, df in data.items():
            b.on_close(s, float(df.at[d, "close"]))
        for leg in legs:
            df = data[leg["symbol"]]
            e.process(leg, df[df.index <= d].iloc[-290:])
    got = pd.read_csv(os.path.join(str(tmp_path), "daily_trades.csv")).sort_values(["exit_date", "symbol"])
    ref = ref.sort_values(["exit", "sym"])
    assert len(ref) > 400 and len(got) == len(ref)
    assert list(got["symbol"]) == list(ref["sym"])
    assert list(got["entry_date"]) == [str(x.date()) for x in ref["entry"]]
    assert list(got["exit_date"]) == [str(x.date()) for x in ref["exit"]]
    assert np.allclose(got["entry_price"], ref["pin"]) and np.allclose(got["exit_price"], ref["pout"])
    assert np.allclose(got["qty"], ref["qty"])


def test_rsi_options():
    from strategy.daily_rules import signals, rsi, sma
    c = 100 + np.cumsum(np.random.default_rng(1).normal(0, 1, 400))
    r = rsi(c, 2)
    ent, ex = signals(c, "RSI2", 15, "rsi70", False)
    assert (ent == (r <= 15)).all() and (ex == (r > 70)).all()
    ent, ex = signals(c, "RSI2")                              # defaults unchanged: the add-on still uses these
    with np.errstate(invalid="ignore"):
        assert (ent == ((c > sma(c, 200)) & (r <= 5))).all() and (ex == (c > sma(c, 5))).all()


def test_switched_off_leg_only_sells_what_it_holds(tmp_path, monkeypatch):
    leg = {"symbol": "BTC/USD", "strategy": "MACD", "asset": "crypto", "enabled": False}
    monkeypatch.setattr(C, "DAILY_LEGS", [leg])
    b = db.FakeDailyBroker(cash=100_000.0)
    e = db.DailyEngine(b, str(tmp_path))
    assert e.legs_to_run() == []                                   # flat: nothing to look after
    e.st["legs"]["BTC/USD"].update(qty=0.5, entry_price=100.0, entry_date="2026-01-02")
    b.pos["BTC/USD"] = 0.5
    assert e.legs_to_run() == [leg]                                # holding: still run, for the exit
    n = 300
    c = np.r_[np.linspace(100, 200, n - 10), np.linspace(198, 150, 10)]   # rally then a slide: MACD crosses down
    bars = pd.DataFrame({"open": c, "high": c, "low": c, "close": c}, index=pd.date_range("2025-01-01", periods=n))
    from strategy.daily_rules import signals
    ent, ex = signals(c, "MACD")
    k = int(np.argmax(ex[n - 10:])) + n - 10
    assert ex[k]
    b.on_close("BTC/USD", float(c[k]))
    e.process(leg, bars.iloc[:k + 1])
    assert [o["side"] for o in b.orders.values()] == ["sell"]


def test_unfilled_orders_sell_is_sent_again_buy_is_dropped(tmp_path, monkeypatch):
    leg = {"symbol": "SPY", "strategy": "RSI2", "asset": "stock"}
    monkeypatch.setattr(C, "DAILY_LEGS", [leg])
    b = db.FakeDailyBroker(cash=100_000.0)
    e = db.DailyEngine(b, str(tmp_path))
    s = e.st["legs"]["SPY"]
    # a buy that expires: dropped, nothing re-sent
    b.on_close("SPY", 100.0)
    oid = b.submit("SPY", "buy", 10.0, "stock")
    b.orders[oid]["status"] = "expired"
    s["pending"] = {"id": oid, "side": "buy", "signal_date": "2026-12-11", "value": 1000.0}
    assert e.reconcile(leg) and s["pending"] is None and len(b.orders) == 1
    # a sell that expires while holding: sent again for the same quantity
    b.pos["SPY"] = 10.0
    s.update(qty=10.0, entry_price=100.0, entry_date="2026-12-01")
    oid = b.submit("SPY", "sell", 10.0, "stock")
    b.orders[oid]["status"] = "expired"
    s["pending"] = {"id": oid, "side": "sell", "signal_date": "2026-12-14"}
    e.reconcile(leg)
    new = s["pending"]
    assert new and new["side"] == "sell" and new["id"] != oid and b.orders[new["id"]]["qty"] == 10.0


def test_stock_orders_are_day_market_orders():
    import inspect
    line = [x for x in inspect.getsource(db.AlpacaDailyBroker.submit).splitlines() if "tif =" in x][0]
    assert "TimeInForce.DAY" in line and "OPG" not in line
