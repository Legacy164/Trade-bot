"""FVG sweep setups, trailing stop, 15-minute versions. Implements PREREG_FVG.txt exactly."""
from __future__ import annotations

import sys
from dataclasses import dataclass

import numpy as np
import pandas as pd

from . import sweep_bt as bt

SETUPS = {  # name: (signal timeframe, fvg timeframe or None, lookback minutes)
    "S1 sweep, 15m": ("15min", None, None),
    "S2 sweep+FVG 5m, 1m entry": ("1min", "5min", 30),
    "S3 sweep+FVG 15m, 5m entry": ("5min", "15min", 60),
}
TOL_PCT, IMPULSE_ATR, STOP_ATR, MIN_RR, HOLD_MIN = 25.0, 0.30, 0.10, 1.0, 120


@dataclass
class Market:
    name: str
    windows: tuple
    tick: float
    slip: float = 0.0          # absolute, per fill
    slip_frac: float = 0.0     # fraction of price, per fill
    comm_pts: float = 0.0      # absolute per round trip
    weekdays_only: bool = False


def resample(m1, tf):
    if tf == "1min":
        return m1
    agg = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum", "day": "first"}
    out = m1.resample(tf, label="left", closed="left").agg(agg).dropna(subset=["close"])
    out["tod"] = bt._tod_minutes(out.index)
    return out


def exit_sim(sgn, entry, stop0, target, hi, lo, cl, slip, through, trail):
    """Returns pnl in price units (before commission/fees). Stop checked first each bar with the stop from
    before the bar; the trailing stop is then updated from the bar's best price."""
    risk = sgn * (entry - stop0)
    stop, mfe = stop0, 0.0
    for i in range(len(cl)):
        if (sgn < 0 and hi[i] >= stop) or (sgn > 0 and lo[i] <= stop):
            return sgn * ((stop - sgn * slip) - entry), "stop" if stop == stop0 else "trail"
        if (sgn < 0 and lo[i] <= target - through) or (sgn > 0 and hi[i] >= target + through):
            return sgn * (target - entry), "target"
        if trail:
            mfe = max(mfe, sgn * ((lo[i] if sgn < 0 else hi[i]) - entry))
            if mfe >= risk:
                new = entry + sgn * (mfe - risk)
                stop = max(stop, new) if sgn > 0 else min(stop, new)
    if len(cl) == 0:
        return np.nan, "no_data"
    return sgn * ((cl[-1] - sgn * slip) - entry), "time"


def find_target(sgn, entry, t_sig, look, fb, tf_len, tidx, H, L, atr, ext):
    """FVG context + target. sgn=-1 short (after a rally into a high), +1 long. tidx/H/L = 1m arrays."""
    t0 = t_sig - pd.Timedelta(minutes=look)
    a, b = tidx.searchsorted(t0), tidx.searchsorted(t_sig)
    if b <= a:
        return np.nan
    move = (ext - L[a:b].min()) if sgn < 0 else (H[a:b].max() - ext)
    if move < IMPULSE_ATR * atr:
        return np.nan
    w = fb[(fb.index >= t0) & (fb.index + tf_len <= t_sig)]
    h, l, idx = w["high"].to_numpy(), w["low"].to_numpy(), w.index
    best = np.nan
    for k in range(2, len(w)):
        f = tidx.searchsorted(idx[k] + tf_len)
        if sgn < 0 and l[k] > h[k - 2]:                      # bullish gap, short target = gap bottom
            edge = h[k - 2]
            if edge >= entry or (f < b and L[f:b].min() <= edge):
                continue
            best = edge if not np.isfinite(best) else max(best, edge)
        if sgn > 0 and h[k] < l[k - 2]:                      # bearish gap, long target = gap top
            edge = l[k - 2]
            if edge <= entry or (f < b and H[f:b].max() >= edge):
                continue
            best = edge if not np.isfinite(best) else min(best, edge)
    return best


def build(m1: pd.DataFrame, mk: Market) -> pd.DataFrame:
    cfg = bt.Config(tick=mk.tick, windows=mk.windows, tol_pct=TOL_PCT)
    prep = bt.prepare(m1, cfg)
    m1, days = prep.m1, prep.days
    tfs = {tf: resample(m1, tf) for tf in ["1min", "5min", "15min"]}
    by_day = {tf: {d: g for d, g in b.groupby("day", sort=False)} for tf, b in tfs.items()}
    H, L, C = m1["high"].to_numpy(), m1["low"].to_numpy(), m1["close"].to_numpy()
    tidx = m1.index
    windows = [(n, bt._hhmm(a), bt._hhmm(b)) for n, a, b in mk.windows]
    rows = []
    for d, row in days.iterrows():
        if not np.isfinite(row["atr_prior"]) or not np.isfinite(row["pdh"]) or bool(row["roll"]):
            continue
        if mk.weekdays_only and pd.Timestamp(d).dayofweek >= 5:
            continue
        atr = row["atr_prior"]
        tol = atr * TOL_PCT / 100
        for wname, w0, w1 in windows:
            ny = wname == "NY"
            highs = [("PDH", row["pdh"]), ("Asia high", row["asia_h"])] + ([("London high", row["lon_h"])] if ny else [])
            lows = [("PDL", row["pdl"]), ("Asia low", row["asia_l"])] + ([("London low", row["lon_l"])] if ny else [])
            for setup, (stf, ftf, look) in SETUPS.items():
                sb = by_day[stf].get(d)
                if sb is None:
                    continue
                wb = sb[(sb["tod"] >= w0) & (sb["tod"] < w1)]
                if wb.empty:
                    continue
                step = pd.Timedelta(stf)
                hi, lo, cl = wb["high"].to_numpy(), wb["low"].to_numpy(), wb["close"].to_numpy()
                for side, lvls in (("short", highs), ("long", lows)):
                    sgn = -1 if side == "short" else 1
                    for lname, lvl in lvls:
                        for i, ext in bt.sweep_signals(hi, lo, cl, lvl, tol, "high" if sgn < 0 else "low"):
                            t_sig = wb.index[i] + step
                            close = cl[i]
                            slip = mk.slip + mk.slip_frac * close
                            entry = close - sgn * slip
                            stop0 = ext - sgn * STOP_ATR * atr
                            risk = sgn * (entry - stop0)
                            if risk <= 0:
                                continue
                            if ftf is None:
                                target = entry + sgn * 2 * risk
                            else:
                                fb = by_day[ftf].get(d)
                                target = find_target(sgn, entry, t_sig, look, fb, pd.Timedelta(ftf), tidx, H, L, atr, ext) if fb is not None else np.nan
                                if not np.isfinite(target):
                                    continue
                            if sgn * (target - entry) < MIN_RR * risk:
                                continue
                            a = tidx.searchsorted(t_sig)
                            b = tidx.searchsorted(t_sig + pd.Timedelta(minutes=HOLD_MIN))
                            rec = dict(setup=setup, day=pd.Timestamp(d), time=t_sig, window=wname, side=side,
                                       level=lname, entry=entry, risk=risk, target_r=sgn * (target - entry) / risk,
                                       target=target, stop0=stop0, slip=slip)
                            for x, trail in (("X1", False), ("X2", True)):
                                pnl, why = exit_sim(sgn, entry, stop0, target, H[a:b], L[a:b], C[a:b], slip,
                                                    mk.tick, trail)
                                rec[f"{x}_r"] = (pnl - mk.comm_pts) / risk
                                rec[f"{x}_why"] = why
                            rows.append(rec)
    return pd.DataFrame(rows)


ES = Market("ES", (("London", "02:00", "05:00"), ("NY", "09:30", "11:30")), tick=0.25, slip=0.25, comm_pts=0.4)


def crypto_market(sym):
    import crypto
    return Market(sym, crypto.WINDOWS, tick=crypto.TICKS[sym], slip_frac=crypto.SLIP_FRAC, weekdays_only=True)


if __name__ == "__main__":
    import crypto
    folder, out = sys.argv[1], sys.argv[2]
    parts = []
    for sym in ["BTCUSDT", "ETHUSDT"]:
        s = build(crypto.load(f"{folder}/{sym}.csv"), crypto_market(sym))
        s["sym"], s["market"] = sym, "Crypto"
        parts.append(s)
        print(sym, len(s))
    s = build(bt.load_bars(f"{folder}/es_front.csv"), ES)
    s["sym"], s["market"] = "ES", "ES"
    parts.append(s)
    print("ES", len(s))
    pd.concat(parts, ignore_index=True).to_pickle(out)
