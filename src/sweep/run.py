"""Run the sweep bot on Alpaca PAPER trading.

SWITCHED OFF since 2026-12-12 (it lost before and after fees in 2023-2026). Kept for reference.

    python src/sweep/run.py              # paper orders on your Alpaca paper account
    python src/sweep/run.py --dry-run    # live Alpaca data, simulated fills, nothing sent to Alpaca

Keys: asked for once on the first run, then remembered (see alpaca_keys.py). Stop with Ctrl+C (open positions stay protected by their stop orders and are picked up
again on restart) or by creating a file named STOP in the project folder (closes the bot's positions, then exits).
"""
import argparse
import logging
import os
import sys
import time
from logging.handlers import RotatingFileHandler

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))   # src/: config, strategy, keys
import config as C  # noqa: E402
from broker import AlpacaBroker, FakeBroker  # noqa: E402
from engine import Engine  # noqa: E402
from journal import Journal  # noqa: E402
from market_data import AlpacaData  # noqa: E402

log = logging.getLogger("sweepbot")


def setup_logging():
    os.makedirs(C.DATA_DIR, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = RotatingFileHandler(os.path.join(C.DATA_DIR, "bot.log"), maxBytes=5_000_000, backupCount=5)
    sh = logging.StreamHandler(sys.stdout)
    for h in (fh, sh):
        h.setFormatter(fmt)
        log.addHandler(h)
    log.setLevel(logging.INFO)


def keys():
    from alpaca_keys import get_keys
    return get_keys()


def now_utc():
    return pd.Timestamp.now(tz="UTC")


def _stop_on_sigterm(*_):
    raise KeyboardInterrupt   # docker stop / restart -> same clean exit as Ctrl+C


def main():
    import signal
    signal.signal(signal.SIGTERM, _stop_on_sigterm)
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="simulate fills; send nothing to Alpaca")
    a = ap.parse_args()
    import envfile
    envfile.load()
    C.DATA_DIR = os.environ.get("BOT_DATA_DIR") or C.DATA_DIR
    os.chdir(C.ROOT)                                       # STOP lives in the project folder
    setup_logging()
    import telegram_log
    telegram_log.attach(log)
    k, s = keys()
    broker = FakeBroker() if a.dry_run else AlpacaBroker(k, s)
    data = AlpacaData(k, s)
    engine = Engine(broker, Journal())
    syms = list(C.SYMBOLS)

    t_end = now_utc().floor("min")
    log.info("loading %d days of 1m history for %s ...", C.BACKFILL_DAYS, ", ".join(syms))
    hist = data.bars(syms, t_end - pd.Timedelta(days=C.BACKFILL_DAYS), t_end)
    for sym in syms:
        engine.load_history(sym, hist[sym])
        if isinstance(broker, FakeBroker) and len(hist[sym]):
            broker.last[sym] = float(hist[sym]["close"].iloc[-1])
        log.info("%s: %d bars, last %s", sym, len(hist[sym]), hist[sym].index[-1] if len(hist[sym]) else None)
        engine.catch_up(sym)
    if not a.dry_run:
        tracked = {t.sym.replace("/", "") for t in engine.trades if t.real and not t.actual_closed}
        for p, q in broker.all_positions().items():
            if p not in tracked:
                log.warning("position %s %.6f was not opened by this bot; leaving it alone", p, q)
    log.info("running. Windows (UTC): London 08:00-11:00, NY 14:00-16:30, weekdays. Mode: %s",
             "DRY RUN" if a.dry_run else "ALPACA PAPER")

    last_beat = time.time()
    fails = 0
    try:
        while True:
            if os.path.exists(C.STOP_FILE):
                log.warning("STOP file found: closing bot positions and exiting")
                engine.shutdown()
                os.remove(C.STOP_FILE)
                break
            nxt = now_utc().floor("min") + pd.Timedelta(minutes=1, seconds=C.POLL_SECONDS_AFTER_MINUTE)
            time.sleep(max(0.0, (nxt - now_utc()).total_seconds()))
            t_now = now_utc().floor("min")
            try:
                since = min(engine.last_time(x) for x in syms) + pd.Timedelta(minutes=1)
                new = data.bars(syms, since, t_now)
                if any(len(new[x]) == 0 or new[x].index[-1] < t_now - pd.Timedelta(minutes=1) for x in syms):
                    time.sleep(10)                                     # bar may be a few seconds late
                    new = data.bars(syms, since, t_now)
                for sym in syms:
                    engine.on_bars(sym, new[sym], now=t_now)
                engine.on_clock(t_now)
                fails = 0
            except Exception as e:
                fails += 1
                log.error("loop error (%d in a row): %s", fails, e, exc_info=fails == 1)
                if fails >= 10:
                    log.error("10 errors in a row; still running, check your connection")
            if time.time() - last_beat > 1800:
                acct = broker.account()
                log.info("heartbeat: equity $%.2f, open trades %d", acct["equity"], len(engine.trades))
                last_beat = time.time()
    except KeyboardInterrupt:
        log.info("stopped (Ctrl+C or docker stop). Open positions keep their stop orders on Alpaca; restart to resume.")
    finally:
        engine.save_state()


if __name__ == "__main__":
    main()
