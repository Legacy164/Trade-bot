import os
import sys

import numpy as np
import pandas as pd
import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import config as C  # noqa: E402
from broker import AlpacaBroker, FakeBroker  # noqa: E402
from engine import Engine, Trade, market_for  # noqa: E402
from journal import Journal  # noqa: E402
from strategy import fvg_bt as fb  # noqa: E402

DATA = os.environ.get("SWEEPBOT_REPLAY_CSV",
                      "/tmp/claude-0/-home-claude/9dfbe13a-1629-54ec-949f-07b638c55130/scratchpad/BTCUSDT.csv")
SYM = "BTC/USD"


def utc_bars(start, end):
    d = pd.read_csv(DATA, usecols=["ts", "open", "high", "low", "close", "volume"])
    d.index = pd.DatetimeIndex(pd.to_datetime(d.pop("ts"), utc=True))
    return d[(d.index >= start) & (d.index < end)].astype(float)


# ---------------------------------------------------------------- model exit == backtest exit
def test_trade_step_matches_backtest_exit_sim():
    rng = np.random.default_rng(0)
    t0 = pd.Timestamp("2025-01-06 14:00", tz="UTC")
    for k in range(400):
        n = int(rng.integers(5, 140))
        steps = rng.normal(0, 1, n).cumsum() + 100
        hi, lo = steps + rng.uniform(0, 1, n), steps - rng.uniform(0, 1, n)
        cl = np.clip(steps + rng.normal(0, .3, n), lo, hi)
        sgn = int(rng.choice([-1, 1]))
        entry, risk = 100.0, float(rng.uniform(0.5, 3))
        target = entry + sgn * risk * float(rng.uniform(1, 4))
        slip, thr = 0.02, 0.25
        times = t0 + pd.to_timedelta(np.arange(n), unit="min")
        keep = times < t0 + pd.Timedelta(minutes=fb.HOLD_MIN)
        pnl, why = fb.exit_sim(sgn, entry, entry - sgn * risk, target, hi[keep], lo[keep], cl[keep], slip, thr, True)
        tr = Trade(sym=SYM, side="long" if sgn > 0 else "short", level="x", window="NY", day="d",
                   t_sig=t0.isoformat(), entry=entry, risk=risk, target=target, target_r=0, slip=slip, through=thr,
                   stop0=entry - sgn * risk, stop=entry - sgn * risk)
        for i in range(n):
            tr.step(times[i], hi[i], lo[i], cl[i])
            if tr.done:
                break
        if not tr.done:                                   # path ended before the deadline
            tr._finish(tr.last_close - sgn * slip, "time", times[-1])
        assert tr.why == why, (k, tr.why, why)
        assert np.isclose(sgn * (tr.exit_px - entry), pnl), k


# ---------------------------------------------------------------- full replay == backtest
REPLAY0, REPLAY1 = pd.Timestamp("2025-08-11", tz="UTC"), pd.Timestamp("2025-08-25", tz="UTC")
HIST0 = REPLAY0 - pd.Timedelta(days=120)


@pytest.fixture(scope="module")
def replay(tmp_path_factory):
    if not os.path.exists(DATA):
        pytest.skip("historical BTCUSDT file not available")
    d = str(tmp_path_factory.mktemp("bot"))
    bars = utc_bars(HIST0, REPLAY1 + pd.Timedelta(hours=3))
    broker = FakeBroker(cash=50_000)
    eng = Engine(broker, Journal(d), d)
    hist = bars[bars.index < REPLAY0]
    eng.load_history(SYM, hist)
    broker.last[SYM] = float(hist["close"].iloc[-1])
    min_pos, protected = 0.0, []
    for t, row in bars[bars.index >= REPLAY0].iterrows():
        eng.on_bars(SYM, row.to_frame().T.set_axis([t]), now=t + pd.Timedelta(minutes=1))
        min_pos = min(min_pos, broker.pos.get(SYM, 0.0))
        protected += [tr.protect_id is not None for tr in eng.trades if tr.real and not tr.actual_closed]
    eng.shutdown("end of test")
    ref = fb.build(bars.tz_convert(C.CLOCK), market_for(SYM))
    ref = ref[ref["setup"] == C.SETUP]
    ref["t"] = ref["time"].map(lambda x: x.tz_convert("UTC"))
    ref = ref[(ref["t"] >= REPLAY0) & (ref["t"] < REPLAY1)]
    ref = ref.sort_values("t", kind="stable").groupby(["day", "window"], sort=False).head(1)
    jr = pd.read_csv(os.path.join(d, "trades.csv"))
    return dict(ref=ref, jr=jr, broker=broker, min_pos=min_pos, protected=protected)


def test_replay_takes_the_same_trades_as_the_backtest(replay):
    ref, jr = replay["ref"], replay["jr"]
    assert len(ref) >= 5
    jr = jr[pd.to_datetime(jr["signal_time_utc"]) < REPLAY1]
    assert len(jr) == len(ref)
    a = jr.sort_values("signal_time_utc").reset_index(drop=True)
    b = ref.reset_index(drop=True)
    assert list(pd.to_datetime(a["signal_time_utc"])) == list(b["t"])
    assert list(a["side"]) == list(b["side"]) and list(a["level"]) == list(b["level"])
    assert np.allclose(a["entry"], b["entry"].round(2)) and np.allclose(a["target"], b["target"].round(2))
    assert np.allclose(a["model_R_gross"], b["X2_r"], atol=1e-3)            # same exit, same R
    assert list(a["model_exit_reason"]) == list(b["X2_why"])


def test_replay_never_shorts_and_always_protects(replay):
    jr = replay["jr"]
    assert replay["min_pos"] >= 0                                       # never a short position
    assert all(replay["protected"])                                     # every open real trade had a stop order
    assert (jr.loc[jr["side"] == "short", "type"] == "shadow").all()
    assert (jr.loc[jr["side"] == "long", "type"] == "real").any()
    assert abs(replay["broker"].pos.get(SYM, 0.0)) < 1e-9                # flat after shutdown


def test_real_trades_risk_at_most_one_percent(replay):
    jr = replay["jr"]
    real = jr[jr["type"] == "real"]
    risk_usd = real["qty"] * (real["entry"] - real["stop"])
    assert (risk_usd <= 0.0101 * 50_000 * 1.2).all()                   # 1% of equity (equity drifts a little)
    assert (real["qty"] * real["entry"] <= C.MAX_POSITION_PCT * 50_000 * 1.2).all()


# ---------------------------------------------------------------- safety
def _long_trade(**kw):
    base = dict(sym=SYM, side="long", level="PDL", window="NY", day="2025-01-06",
                t_sig="2025-01-06T14:30:00+00:00", entry=100.0, risk=1.0, target=103.0, target_r=3, slip=0.0,
                through=0.0, stop0=99.0, stop=99.0)
    base.update(kw)
    return Trade(**base)


def test_daily_loss_limit_blocks_new_real_entries(tmp_path):
    b = FakeBroker(cash=10_000)
    b.last[SYM] = 100.0
    e = Engine(b, Journal(str(tmp_path)), str(tmp_path))
    e.day_equity["2025-01-06"] = 10_000
    e.day_pnl["2025-01-06"] = -310.0
    e.halted_day = "2025-01-06"
    tr = _long_trade()
    e._enter_real(tr)
    assert not tr.real and "daily loss" in tr.note


def test_exit_cancels_stop_order_before_selling(tmp_path):
    b = FakeBroker(cash=10_000)
    b.last[SYM] = 100.0
    e = Engine(b, Journal(str(tmp_path)), str(tmp_path))
    tr = _long_trade()
    e._enter_real(tr)
    assert tr.real and tr.protect_id and b.orders[tr.protect_id]["status"] == "new"
    e._exit_real(tr, "target")                         # would fail with 'insufficient qty' if not cancelled first
    assert b.pos[SYM] == 0 and b.orders["o1"]["status"] == "canceled"


def test_protective_stop_fill_is_detected(tmp_path):
    b = FakeBroker(cash=10_000)
    b.last[SYM] = 100.0
    e = Engine(b, Journal(str(tmp_path)), str(tmp_path))
    tr = _long_trade()
    e._enter_real(tr)
    e.trades.append(tr)
    t = pd.Timestamp(tr.t_sig)
    e.load_history(SYM, pd.DataFrame({"open": [100.0], "high": [100.0], "low": [100.0], "close": [100.0], "volume": [1.0]},
                                     index=[t - pd.Timedelta(minutes=1)]))
    bar = pd.DataFrame({"open": [99.5], "high": [99.6], "low": [98.0], "close": [98.5], "volume": [1.0]}, index=[t])
    e.on_bars(SYM, bar, now=t + pd.Timedelta(minutes=1))
    assert tr.actual_closed and tr.actual_why == "protective stop" and b.pos[SYM] == 0


def test_alpaca_broker_refuses_when_paper_only_is_off(monkeypatch):
    monkeypatch.setattr(C, "PAPER_ONLY", False)
    with pytest.raises(SystemExit):
        AlpacaBroker("k", "s")


def test_state_survives_restart(tmp_path):
    b = FakeBroker(cash=10_000)
    b.last[SYM] = 100.0
    e = Engine(b, Journal(str(tmp_path)), str(tmp_path))
    tr = _long_trade()
    e._enter_real(tr)
    e.trades.append(tr)
    e.taken.add("BTC/USD|2025-01-06|NY")
    e.save_state()
    e2 = Engine(b, Journal(str(tmp_path)), str(tmp_path))
    assert len(e2.trades) == 1 and e2.trades[0].protect_id == tr.protect_id and "BTC/USD|2025-01-06|NY" in e2.taken
