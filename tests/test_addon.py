"""The experimental add-on: off by default, capped, main legs first, tagged in the journal, and the same trades
as the simulation when history is replayed through the live code."""
import csv
import os
import sys

import numpy as np
import pandas as pd
import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import config as C  # noqa: E402
import daily_bot as db  # noqa: E402
from strategy.daily_rules import rsi  # noqa: E402

MT = "/home/claude/moretrades"
MAIN = [{"symbol": "SPY", "strategy": "RSI2", "asset": "stock", "vol_sizing": True}]


def _bars(d1=0.5, d2=0.9, n=260):
    """A steady rise (close far above its 200-day average) ending in two down days.
    The default drops give RSI(2) = 8: an add-on signal (<= 10) but not a main-leg signal (<= 5)."""
    c = 100 + 0.2 * np.arange(n)
    c[-2] = c[-3] - d1
    c[-1] = c[-2] - d2
    return pd.DataFrame({"open": c, "high": c, "low": c, "close": c}, index=pd.date_range("2025-01-01", periods=n, freq="B"))


def _flat(n=260):
    c = 100 + 0.2 * np.arange(n)
    return pd.DataFrame({"open": c, "high": c, "low": c, "close": c}, index=pd.date_range("2025-01-01", periods=n, freq="B"))


def _engine(tmp_path, monkeypatch, on=True, cash=100_000.0):
    monkeypatch.setattr(C, "DAILY_LEGS", MAIN)
    monkeypatch.setattr(C, "ADDON_ENABLED", False)
    if on:
        open(os.path.join(str(tmp_path), C.ADDON_SWITCH_FILE), "w").close()
    b = db.FakeDailyBroker(cash=cash)
    return db.DailyEngine(b, str(tmp_path)), b


def _leg(sym):
    return next(x for x in db.addon_legs() if x["symbol"] == sym)


def test_test_bars_are_an_addon_only_signal():
    r = rsi(_bars()["close"].to_numpy(), 2)[-1]
    assert 5 < r <= 10


def test_off_by_default(tmp_path, monkeypatch):
    e, b = _engine(tmp_path, monkeypatch, on=False)
    assert not e.addon_on()
    assert [x["symbol"] for x in e.legs_to_run()] == ["SPY"]
    e.process(MAIN[0], _flat())
    e.process_addon([(_leg("IWM"), _bars())])
    assert not b.orders                                            # a signal, but the add-on is off


def test_switch_file_turns_it_on_and_off(tmp_path, monkeypatch):
    e, _ = _engine(tmp_path, monkeypatch, on=False)
    f = os.path.join(str(tmp_path), C.ADDON_SWITCH_FILE)
    open(f, "w").close()
    assert e.addon_on() and len(e.legs_to_run()) == 1 + len(C.ADDON_SYMBOLS)
    os.remove(f)
    assert not e.addon_on() and len(e.legs_to_run()) == 1
    open(f + ".txt", "w").close()                                  # Windows may add .txt when the file is made by hand
    assert e.addon_on()


def test_main_legs_are_not_in_the_addon(monkeypatch):
    monkeypatch.setattr(C, "ADDON_SYMBOLS", ["SPY", "IWM"])
    assert [x["symbol"] for x in db.addon_legs()] == ["IWM"]


def test_addon_size_tag_and_main_rule_untouched(tmp_path, monkeypatch):
    e, b = _engine(tmp_path, monkeypatch)
    bars = _bars()
    b.on_close("SPY", float(bars["close"].iloc[-1]))
    b.on_close("IWM", float(bars["close"].iloc[-1]))
    e.process(MAIN[0], bars)                                       # RSI(2) = 8: the main leg must NOT trade
    assert not b.orders
    e.process_addon([(_leg("IWM"), bars)])
    o = b.orders["d1"]
    close = float(bars["close"].iloc[-1])
    scale = db.vol_scale(bars["close"].to_numpy())
    assert o["sym"] == "IWM" and o["side"] == "buy"
    assert o["qty"] == float(int(C.ADDON_ALLOC * scale * 100_000 / close))
    # fill at the next open, then a close back above the 5-day average sells; the journal row is tagged
    nxt = bars.index[-1] + pd.tseries.offsets.BDay(1)
    b.on_open("IWM", nxt.date(), close)
    up = pd.concat([bars, pd.DataFrame({k: [close + 5] for k in bars.columns}, index=[nxt])])
    b.on_close("IWM", close + 5)
    e.process(MAIN[0], pd.concat([_flat(), _flat().iloc[[-1]].set_axis([nxt])]))
    e.process_addon([(_leg("IWM"), up)])
    assert b.orders["d2"]["side"] == "sell"
    b.on_open("IWM", (nxt + pd.tseries.offsets.BDay(1)).date(), close + 5)
    e.reconcile(_leg("IWM"))
    row = list(csv.DictReader(open(e.journal_path)))[-1]
    assert row["symbol"] == "IWM" and row["group"] == "addon" and float(row["return_pct"]) > 0


def test_total_cap_and_lowest_rsi_first(tmp_path, monkeypatch):
    e, b = _engine(tmp_path, monkeypatch)
    monkeypatch.setattr(db, "vol_scale", lambda c: 2.0)            # every position wants 25% of equity
    weak, mid, strong = _bars(0.5, 0.9), _bars(0.6, 1.2), _bars(1.0, 2.0)   # RSI(2) 8.0, 6.3, 3.8
    rs = [rsi(x["close"].to_numpy(), 2)[-1] for x in (weak, mid, strong)]
    assert rs[2] < rs[1] < rs[0] <= 10
    for sym, x in (("SPY", _flat()), ("IWM", weak), ("DIA", mid), ("MDY", strong)):
        b.on_close(sym, float(x["close"].iloc[-1]))
    e.process(MAIN[0], _flat())
    e.process_addon([(_leg("IWM"), weak), (_leg("DIA"), mid), (_leg("MDY"), strong)])
    bought = [o["sym"] for o in b.orders.values()]
    assert bought == ["MDY", "DIA"]                                # lowest RSI first; the third does not fit
    value = sum(o["qty"] * b.last[o["sym"]] for o in b.orders.values())
    assert 0.45 * 100_000 < value <= C.ADDON_MAX_TOTAL * 100_000
    assert e.st["legs"]["IWM"]["last_bar"] is not None and e.st["legs"]["IWM"]["pending"] is None


def test_cap_counts_open_positions_at_todays_close(tmp_path, monkeypatch):
    e, b = _engine(tmp_path, monkeypatch)
    monkeypatch.setattr(db, "vol_scale", lambda c: 2.0)
    iwm = _bars()                                                  # add-on entry signal
    dia = _bars(0.3, 0.3)                                          # two small down days: no exit, DIA stays held
    close, dia_close = float(iwm["close"].iloc[-1]), float(dia["close"].iloc[-1])
    e.st["legs"]["DIA"].update(qty=300.0, entry_price=100.0, entry_date="2025-01-02", last_close=100.0)
    b.pos["DIA"] = 300.0
    b.cash -= 300 * 100.0
    for sym, px in (("SPY", close), ("IWM", close), ("DIA", dia_close)):
        b.on_close(sym, px)
    e.process(MAIN[0], _flat())
    e.process_addon([(_leg("IWM"), iwm), (_leg("DIA"), dia)])
    assert [o["sym"] for o in b.orders.values()] == ["IWM"]        # DIA neither sold nor bought again
    held = 300 * dia_close                                         # measured on today's close, not the entry price
    eq = b.account()["equity"]
    assert b.orders["d1"]["qty"] == float(int((C.ADDON_MAX_TOTAL * eq - held) / close))
    assert b.orders["d1"]["qty"] < float(int(C.ADDON_ALLOC * 2.0 * eq / close))   # the cap, not the slot, decided


def test_addon_waits_until_main_legs_are_decided(tmp_path, monkeypatch):
    e, b = _engine(tmp_path, monkeypatch)
    bars = _bars()
    b.on_close("IWM", float(bars["close"].iloc[-1]))
    b.on_close("SPY", float(bars["close"].iloc[-1]))
    e.process_addon([(_leg("IWM"), bars)])
    assert not b.orders and e.st["legs"]["IWM"]["last_bar"] is None   # SPY not decided for this day yet
    e.process(MAIN[0], _flat())
    e.process_addon([(_leg("IWM"), bars)])
    assert len(b.orders) == 1


def test_switching_off_keeps_looking_after_open_positions(tmp_path, monkeypatch):
    e, b = _engine(tmp_path, monkeypatch)
    bars = _bars()
    close = float(bars["close"].iloc[-1])
    for s in ("SPY", "IWM"):
        b.on_close(s, close)
    e.process(MAIN[0], _flat())
    e.process_addon([(_leg("IWM"), bars)])
    nxt = bars.index[-1] + pd.tseries.offsets.BDay(1)
    b.on_open("IWM", nxt.date(), close)
    os.remove(os.path.join(str(tmp_path), C.ADDON_SWITCH_FILE))    # switched off while IWM is waiting / held
    assert [x["symbol"] for x in e.legs_to_run()] == ["SPY", "IWM"]
    up = pd.concat([bars, pd.DataFrame({k: [close + 5] for k in bars.columns}, index=[nxt])])
    b.on_close("IWM", close + 5)
    e.process(MAIN[0], pd.concat([_flat(), _flat().iloc[[-1]].set_axis([nxt])]))
    e.process_addon([(_leg("IWM"), up)])
    assert [o["side"] for o in b.orders.values()] == ["buy", "sell"]
    b.on_open("IWM", (nxt + pd.tseries.offsets.BDay(1)).date(), close + 5)
    e.reconcile(_leg("IWM"))
    assert [x["symbol"] for x in e.legs_to_run()] == ["SPY"]       # flat again: the add-on leg is dropped


def test_no_new_addon_entries_while_off_even_for_a_leg_still_running(tmp_path, monkeypatch):
    e, b = _engine(tmp_path, monkeypatch, on=False)
    bars = _bars()
    b.on_close("SPY", float(bars["close"].iloc[-1]))
    b.on_close("IWM", float(bars["close"].iloc[-1]))
    e.process(MAIN[0], _flat())
    e.process(_leg("IWM"), bars)
    assert not b.orders and e.st["legs"]["IWM"]["last_bar"] is not None


def test_old_journal_gets_the_group_column(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "DAILY_LEGS", MAIN)
    old = [f for f in db.JFIELDS if f != "group"]
    p = os.path.join(str(tmp_path), "daily_trades.csv")
    with open(p, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(old)
        w.writerow(["SPY", "RSI2", "2026-11-12", "700.0", "2026-11-14", "707.0", "35", "1.0", "245.0", ""])
    db.DailyEngine(db.FakeDailyBroker(), str(tmp_path))
    rows = list(csv.DictReader(open(p)))
    assert list(rows[0].keys()) == db.JFIELDS and rows[0]["group"] == "core" and rows[0]["exit_price"] == "707.0"


def test_fake_broker_counts_waiting_orders_like_alpaca():
    b = db.FakeDailyBroker(cash=10_000.0)
    b.on_close("IWM", 100.0)
    before = b.account()
    b.submit("IWM", "buy", 30.0, "stock")
    after = b.account()
    assert after["margin_buying_power"] == before["margin_buying_power"] - 3000.0
    assert after["buying_power"] == before["buying_power"] - 3000.0 and after["equity"] == before["equity"]


# ---------------------------------------------------------------------------------------------------------
def test_replay_matches_the_simulation(tmp_path, monkeypatch):
    """Every trading day since 2009 fed through the live code (main legs first, then the add-on batch, with
    the bot's own ~290-bar history window) must give the simulation's trades: same ETFs, days, prices and
    share counts. Costs are zero on both sides (the dry-run broker does not charge any)."""
    if not os.path.exists(os.path.join(MT, "sleeve.py")):
        pytest.skip("simulation code not available")
    sys.path.insert(0, MT)
    import mt
    import sleeve
    start = os.environ.get("ADDON_REPLAY_START", "2009-01-01")
    core = ["SPY", "QQQ"]
    main = [{"symbol": s, "strategy": "RSI2", "asset": "stock", "vol_sizing": True} for s in core]
    monkeypatch.setattr(C, "DAILY_LEGS", main)
    monkeypatch.setattr(C, "ADDON_ENABLED", True)
    monkeypatch.setattr(C, "ADDON_SYMBOLS", list(mt.NEW14))
    _, _, ref = sleeve.simulate2(core, mt.NEW14, [], start, C.ADDON_RSI_LEVEL, C.ADDON_ALLOC, C.ADDON_MAX_TOTAL,
                                 interest=0.0, cost_mult=0.0)
    data = {s: mt.load(s) for s in core + mt.NEW14}
    cal = data["SPY"].index[data["SPY"].index >= pd.Timestamp(start)]
    pos = {s: data[s].index.get_indexer(cal) for s in data}
    assert all((p >= 300).all() for p in pos.values())
    b = db.FakeDailyBroker(cash=50_000.0)
    e = db.DailyEngine(b, str(tmp_path))
    add = db.addon_legs()
    for k, d in enumerate(cal):
        for s, df in data.items():
            b.on_open(s, d.date(), float(df["open"].iloc[pos[s][k]]))
        for s, df in data.items():
            b.on_close(s, float(df["close"].iloc[pos[s][k]]))
        for leg in main:
            i = pos[leg["symbol"]][k]
            e.process(leg, data[leg["symbol"]].iloc[i - 289:i + 1])
        e.process_addon([(leg, data[leg["symbol"]].iloc[pos[leg["symbol"]][k] - 289:pos[leg["symbol"]][k] + 1]) for leg in add])
    assert not e.st["halted"]
    got = pd.read_csv(os.path.join(str(tmp_path), "daily_trades.csv"))
    key = ["exit", "sym"]
    ref = ref.assign(entry=ref["entry"].dt.strftime("%Y-%m-%d"), exit=ref["exit"].dt.strftime("%Y-%m-%d")).sort_values(key)
    got = got.rename(columns={"symbol": "sym", "entry_date": "entry", "exit_date": "exit"}).sort_values(key)
    assert len(ref) > 300 * (pd.Timestamp("2026-11-01") - pd.Timestamp(start)).days / 6500
    assert list(got["sym"]) == list(ref["sym"])
    assert list(got["entry"]) == list(ref["entry"]) and list(got["exit"]) == list(ref["exit"])
    assert np.allclose(got["qty"], ref["qty"]) and np.allclose(got["entry_price"], ref["pin"])
    assert np.allclose(got["exit_price"], ref["pout"])
    assert list(got["group"]) == ["addon" if x else "core" for x in ref["sleeve"]]
    assert (got["group"] == "addon").sum() > 5 * (got["group"] == "core").sum()


def test_main_loop_one_pass_with_the_addon_on(tmp_path, monkeypatch):
    """One pass of the real main loop (dry run, fake data): main legs first, then the add-on batch."""
    import json
    import alpaca_keys

    class FakeData:
        def __init__(self, k, s):
            pass

        def stock_daily(self, sym, now):
            return _bars() if sym == "IWM" else _flat()            # only IWM has an (add-on) signal

        def crypto_daily(self, sym, now):
            return _flat()

    def fake_sleep(sec):
        if sec >= 60:
            raise KeyboardInterrupt                                 # stop after the first pass

    here = os.getcwd()
    monkeypatch.setattr(sys, "argv", ["daily_bot.py", "--dry-run"])
    monkeypatch.setattr(alpaca_keys, "get_keys", lambda: ("PKtest", "x"))
    monkeypatch.setattr(db, "AlpacaDailyData", FakeData)
    monkeypatch.setattr(db, "stock_window_open", lambda now: True)
    monkeypatch.setattr(db, "crypto_window_open", lambda now: True)
    monkeypatch.setattr(db.time, "sleep", fake_sleep)
    monkeypatch.setattr(C, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(C, "ADDON_ENABLED", False)
    open(os.path.join(str(tmp_path), C.ADDON_SWITCH_FILE), "w").close()
    try:
        db.main()
    finally:
        for h in list(db.log.handlers):
            h.close()
            db.log.removeHandler(h)
        os.chdir(here)
    st = json.load(open(os.path.join(str(tmp_path), "daily_state.json")))["legs"]
    last = str(_flat().index[-1].date())
    assert all(st[x["symbol"]]["last_bar"] == last for x in db.active_legs())
    assert st["IWM"]["pending"]["side"] == "buy" and st["IWM"]["last_bar"] == last
    assert all(st[s]["pending"] is None and st[s]["last_bar"] == last for s in C.ADDON_SYMBOLS if s != "IWM")
    text = open(os.path.join(str(tmp_path), "daily_bot.log")).read()
    assert "experimental add-on is ON" in text and "IWM RSI2 add-on ENTRY signal" in text
    assert "add-on ON: 0 open" in text                              # the heartbeat shows the add-on's state


def test_busy_mode_settings(tmp_path, monkeypatch):
    e, b = _engine(tmp_path, monkeypatch)
    assert not db.addon_settings(str(tmp_path))["busy"]
    open(os.path.join(str(tmp_path), C.ADDON_BUSY_FILE), "w").close()
    a = db.addon_settings(str(tmp_path))
    assert a["busy"] and a["rsi_level"] == 15 and not a["trend_filter"] and a["alloc"] == 0.10 and a["max_total"] == 0.80
    leg = [x for x in db.addon_legs(str(tmp_path)) if x["symbol"] == "IWM"][0]
    assert leg["rsi_level"] == 15 and leg["trend_filter"] is False and leg["alloc"] == 0.10
    assert "(busy)" in e.status_line()


def test_busy_mode_replay_matches_the_simulation(tmp_path, monkeypatch):
    """Every trading day 2009-2026 through the live engine in busy mode = the search simulation (cost-free)."""
    more = "/home/claude/twoyear/more"
    if not os.path.exists(os.path.join(more, "sim2.py")):
        pytest.skip("search code not available")
    sys.path.insert(0, more)
    import sim2
    core = [x for x in C.DAILY_LEGS if x["symbol"] in ("SPY", "QQQ")]
    monkeypatch.setattr(C, "DAILY_LEGS", core)
    monkeypatch.setattr(C, "ADDON_ENABLED", True)
    open(os.path.join(str(tmp_path), C.ADDON_BUSY_FILE), "w").close()
    start, end = os.environ.get("BUSY_REPLAY_START", "2009-01-01"), "2026-12-11"
    _, ref = sim2.simulate(dict(univ="14", rsi=15, exit="sma5", filter="none", size="10/80"), start, end, free=True)
    syms = ["SPY", "QQQ"] + sim2.NEW14
    data = {s: sim2.S.load(s) for s in syms}
    cal = sim2.CAL[(sim2.CAL >= start) & (sim2.CAL <= end)]
    pos = {s: data[s].index.get_indexer(cal) for s in syms}
    b = db.FakeDailyBroker(cash=50_000.0)
    e = db.DailyEngine(b, str(tmp_path))
    add = db.addon_legs(str(tmp_path))
    for k, d in enumerate(cal):
        for s in syms:
            b.on_open(s, d.date(), float(data[s]["open"].iloc[pos[s][k]]))
        for s in syms:
            b.on_close(s, float(data[s]["close"].iloc[pos[s][k]]))
        for leg in core:
            i = pos[leg["symbol"]][k]
            e.process(leg, data[leg["symbol"]].iloc[i - 289:i + 1])
        e.process_addon([(leg, data[leg["symbol"]].iloc[pos[leg["symbol"]][k] - 289:pos[leg["symbol"]][k] + 1])
                         for leg in add])
    got = pd.read_csv(os.path.join(str(tmp_path), "daily_trades.csv")).sort_values(["exit_date", "symbol"])
    ref = ref.sort_values(["exit", "sym"])
    assert len(ref) > 1000 and len(got) == len(ref)
    assert list(got["symbol"]) == list(ref["sym"])
    assert list(got["entry_date"]) == [str(x.date()) for x in ref["entry"]]
    assert list(got["exit_date"]) == [str(x.date()) for x in ref["exit"]]
    assert list(got["group"]) == ["addon" if x else "core" for x in ref["sleeve"]]
