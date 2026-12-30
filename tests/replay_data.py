"""Recorded prices for the replay tests, from research/data (made by the research/fetch_*.py scripts; not in git)."""
import os

import numpy as np
import pandas as pd

import config as C

DIR = os.path.join(C.ROOT, "research", "data")
NEED = ["SPY_1Hour.csv", "daily_long.csv.gz", "daily_extra.csv.gz", "more.csv.gz"]
HAVE = all(os.path.exists(os.path.join(DIR, f)) for f in NEED)
NY = "America/New_York"


def load():
    """({sym: 1-hour candles}, {sym: daily candles}, [(open, close)])"""
    H = {s: pd.read_csv(os.path.join(DIR, f"{s}_1Hour.csv"), parse_dates=["time"]).set_index("time") for s in C.MULTI_FADE_SYMBOLS}
    m = pd.read_csv(os.path.join(DIR, "more.csv.gz"), parse_dates=["time"])
    H.update({s: m[(m.sym == s) & (m.tf == "60m")].set_index("time") for s in C.MULTI_WATCH_SYMBOLS})
    for s, x in H.items():
        x = x[["open", "high", "low", "close"]].astype(float)
        t = x.index.to_series()
        nxt = t.shift(-1)
        x["end"] = pd.to_datetime(np.where(nxt.dt.date == t.dt.date, nxt, t + pd.Timedelta(minutes=30)), utc=True)
        x["whole"] = True
        H[s] = x
    d = pd.concat([pd.read_csv(os.path.join(DIR, f)) for f in NEED[1:3]]).drop_duplicates(["sym", "date"])
    D = {s: g.set_index(pd.DatetimeIndex(g.date))[["open", "high", "low", "close"]].astype(float) for s, g in d.groupby("sym")}
    spy = H["SPY"]
    ses = [(g.index[0], g["end"].iloc[-1]) for _, g in spy.groupby(spy.index.date)]
    at = lambda day, hm: pd.Timestamp(f"{day.date()} {hm}", tz=NY).tz_convert("UTC")
    return H, D, [(at(x, "09:30"), at(x, "16:00")) for x in D["SPY"].index if x < pd.Timestamp(ses[0][0].date())] + ses
