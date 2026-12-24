"""Smoke test of run.py's main loop (dry-run mode) with a fake data feed and a simulated clock."""
import os
import sys

import pandas as pd
import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import config as C  # noqa: E402
import run  # noqa: E402
from tests.test_engine import DATA, utc_bars  # noqa: E402


def test_main_loop_dry_run(tmp_path, monkeypatch):
    if not os.path.exists(DATA):
        pytest.skip("historical file not available")
    t0 = pd.Timestamp("2025-08-18 13:50", tz="UTC")   # a long setup fires at 14:02
    bars = utc_bars(t0 - pd.Timedelta(days=C.BACKFILL_DAYS + 1), t0 + pd.Timedelta(hours=4))
    clock = {"now": t0}

    class FakeData:
        def __init__(self, *a):
            pass

        def bars(self, symbols, start, end=None):
            x = bars[(bars.index >= start) & (bars.index < (end or clock["now"]))]
            return {s: x.copy() for s in symbols}

    def fake_sleep(sec):
        clock["now"] += pd.Timedelta(seconds=max(sec, 1))
        if clock["now"] > t0 + pd.Timedelta(hours=3):
            open(os.path.join(HERE, C.STOP_FILE), "w").close()

    monkeypatch.setattr(C, "SYMBOLS", {"BTC/USD": {"tick": 1.0}})
    monkeypatch.setattr(C, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(run, "AlpacaData", FakeData)
    monkeypatch.setattr(run, "keys", lambda: ("PKTEST", "secret"))
    monkeypatch.setattr(run, "now_utc", lambda: clock["now"])
    monkeypatch.setattr(run.time, "sleep", fake_sleep)
    monkeypatch.setattr(sys, "argv", ["run.py", "--dry-run"])
    run.main()
    assert not os.path.exists(os.path.join(HERE, C.STOP_FILE))          # STOP file consumed
    log = open(os.path.join(str(tmp_path), "bot.log")).read()
    assert "DRY RUN" in log and "STOP file found" in log
    assert "loop error" not in log
    assert "SIGNAL BTC/USD long" in log and "BUY BTC/USD" in log and "SELL BTC/USD" in log
    print(log[-3000:])
