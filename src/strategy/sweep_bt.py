"""Backtester for the PDH/PDL Liquidity Sweep Strategy (mechanical rules only, no order flow).

Mirrors the TradingView indicator `liquidity_sweep_levels.pine`:
  * levels: PDH/PDL (full CME session, or RTH), Asia high/low, London high/low (NY window only)
  * sweep = trade beyond a level by at most `tol_pct` % of the daily ATR(14), then a 5m close back inside
  * room check (day range used < `room_max_pct` % of ATR, reward to T1 <= ATR - day range)
  * reward check (T1 at least `min_r` R away)
  * entry at the signal bar's close, stop beyond the sweep extreme + 0.5 x 5m ATR(14)
  * T1 = swing POC (prior session volume profile) or day midpoint, whichever is nearer
    -> close half, stop to breakeven; T2 = opposite liquidity pool; time stop at window end
  * risk rules: one position at a time, 2 trades per window, stop the day after 2 losses or -2R

Exits are simulated on 1-minute bars. When a stop and a target fall inside the same minute,
the stop is assumed to fill first (conservative). Targets need price to trade through by one tick.

Input: a CSV of 1-minute OHLCV bars. Databento CSV (ts_event, open, high, low, close, volume,
instrument_id, symbol) is read directly; any CSV with a timestamp column and OHLCV works.
Timestamps without a timezone are assumed to be UTC unless --tz is given.

Usage:
  python sweep_bt.py data.csv --point-value 2 --tick 0.25 --out results
"""
from __future__ import annotations

import argparse
import io
import json
import math
import os
from dataclasses import dataclass, field, asdict, replace

import numpy as np
import pandas as pd

NY = "America/New_York"


# ============================================================================ configuration
@dataclass
class Config:
    tol_pct: float = 25.0            # sweep tolerance, % of daily ATR
    room_max_pct: float = 85.0       # max day range used, % of daily ATR
    min_r: float = 1.5               # minimum reward to T1, in R
    buf_mult: float = 0.5            # stop buffer, x 5m ATR(14)
    atr_len: int = 14                # daily ATR length
    use_rth_levels: bool = False     # PDH/PDL from 09:30-16:00 only
    use_poc: bool = True             # swing POC as a T1 candidate
    poc_days: int = 1                # sessions in the swing volume profile
    poc_bin_ticks: int = 4           # volume-profile bin size, in ticks
    windows: tuple = (("London", "02:00", "05:00"), ("NY", "09:30", "11:30"))
    max_trades_per_window: int = 2
    max_losses_per_day: int = 2
    max_day_loss_r: float = 2.0
    tick: float = 0.25
    point_value: float = 2.0         # $ per point (MNQ 2, NQ 20, MES 5, ES 50)
    commission_per_side: float = 1.0  # $ per contract per side, incl. fees
    slippage_ticks: float = 1.0      # on entry, stop and time-stop exits
    target_through_ticks: float = 1.0  # targets fill only if price trades this far through
    skip_roll_days: bool = True
    risk_per_trade: float = 0.005    # for the equity curve only


# ============================================================================ data loading
_TS_CANDIDATES = ["ts_event", "timestamp", "time", "datetime", "date", "ts"]


def load_bars(path: str, tz: str | None = None) -> pd.DataFrame:
    """Read 1-minute bars into a DataFrame indexed by New York time."""
    if path.endswith(".zst"):
        import zstandard
        with open(path, "rb") as fh:
            raw = zstandard.ZstdDecompressor().stream_reader(fh).read()
        df = pd.read_csv(io.BytesIO(raw))
    else:
        df = pd.read_csv(path)
    df.columns = [c.strip().lower() for c in df.columns]
    if "rtype" in df.columns:                        # Databento: keep only 1-minute OHLCV records
        df = df[df["rtype"].isin([33, "33"])] if df["rtype"].astype(str).eq("33").any() else df
    ts_col = next((c for c in _TS_CANDIDATES if c in df.columns), None)
    if ts_col is None:
        raise ValueError(f"No timestamp column found; expected one of {_TS_CANDIDATES}")
    ts = df[ts_col]
    if pd.api.types.is_numeric_dtype(ts):
        unit = "ns" if ts.iloc[0] > 1e17 else ("ms" if ts.iloc[0] > 1e11 else "s")
        t = pd.to_datetime(ts, unit=unit, utc=True)
    else:
        t = pd.to_datetime(ts, utc=False, format="mixed")
        if t.dt.tz is None:
            t = t.dt.tz_localize(tz or "UTC")
    for c in ["open", "high", "low", "close", "volume"]:
        if c not in df.columns:
            raise ValueError(f"Missing column '{c}'")
    out = pd.DataFrame({
        "open": pd.to_numeric(df["open"]).to_numpy(float),
        "high": pd.to_numeric(df["high"]).to_numpy(float),
        "low": pd.to_numeric(df["low"]).to_numpy(float),
        "close": pd.to_numeric(df["close"]).to_numpy(float),
        "volume": pd.to_numeric(df["volume"]).to_numpy(float),
    }, index=pd.DatetimeIndex(t).tz_convert(NY))
    if "instrument_id" in df.columns:
        out["instrument_id"] = df["instrument_id"].to_numpy()
    out = out[~out.index.duplicated(keep="last")].sort_index()
    # Databento continuous files can include bars from spread/other legs if mis-requested
    return out[(out["high"] >= out["low"]) & (out["close"] > 0)]


def front_month(df: pd.DataFrame) -> pd.DataFrame:
    """Turn a Databento parent-symbology file (e.g. ES.FUT: every contract + spreads) into one
    continuous front-month series. Spreads (symbols with '-') are dropped. Each trading day uses the
    contract that traded the most volume on the PREVIOUS trading day, so the choice uses no future data.
    Expects the raw Databento columns (ts_event, ..., symbol, instrument_id)."""
    df = df[~df["symbol"].astype(str).str.contains("-")].copy()
    t = pd.to_datetime(df["ts_event"], utc=True, format="mixed").dt.tz_convert(NY)
    df["day"] = trading_day(pd.DatetimeIndex(t))
    vol = df.groupby(["day", "symbol"])["volume"].sum().reset_index()
    leader = vol.loc[vol.groupby("day")["volume"].idxmax()].set_index("day")["symbol"]
    use = leader.shift(1).fillna(leader)            # yesterday's leader trades today
    keep = df["symbol"].to_numpy() == use.reindex(df["day"]).to_numpy()
    return df.loc[keep].drop(columns=["day"])


# ============================================================================ preparation
def _tod_minutes(idx: pd.DatetimeIndex) -> np.ndarray:
    return idx.hour.to_numpy() * 60 + idx.minute.to_numpy()


def _hhmm(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def trading_day(idx: pd.DatetimeIndex) -> np.ndarray:
    """CME trading day: 18:00 New York starts the next day's session."""
    return (idx + pd.Timedelta(hours=6)).normalize().tz_localize(None).to_numpy()


def wilder_atr(high, low, close_prev, n):
    tr = np.maximum(high - low, np.maximum(np.abs(high - close_prev), np.abs(low - close_prev)))
    tr = np.where(np.isnan(close_prev), high - low, tr)
    out = np.full(len(tr), np.nan)
    if len(tr) >= n:
        out[n - 1] = tr[:n].mean()
        for i in range(n, len(tr)):
            out[i] = (out[i - 1] * (n - 1) + tr[i]) / n
    return out


def volume_poc(h, l, v, bin_size):
    """Price with the most volume, spreading each bar's volume evenly over its high-low range."""
    lo_i = np.floor(l / bin_size).astype(np.int64)
    hi_i = np.floor(h / bin_size).astype(np.int64)
    n = hi_i - lo_i + 1
    if len(n) == 0:
        return np.nan
    base = lo_i.min()
    starts = np.repeat(lo_i - base, n)
    offs = np.arange(n.sum()) - np.repeat(np.cumsum(n) - n, n)
    w = np.repeat(v / n, n)
    prof = np.bincount(starts + offs, weights=w)
    return (np.argmax(prof) + base + 0.5) * bin_size


@dataclass
class Prepared:
    m1: pd.DataFrame
    m5: pd.DataFrame
    days: pd.DataFrame


def prepare(m1: pd.DataFrame, cfg: Config) -> Prepared:
    m1 = m1.copy()
    m1["day"] = trading_day(m1.index)
    m1["tod"] = _tod_minutes(m1.index)

    # ---- 5-minute bars (left-labelled, NY time) -----------------------------------------
    agg = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum", "day": "first"}
    m5 = m1.resample("5min", label="left", closed="left").agg(agg).dropna(subset=["close"])
    m5["tod"] = _tod_minutes(m5.index)
    pc = m5["close"].shift(1).to_numpy(dtype=float, copy=True)
    newday = m5["day"].to_numpy() != np.roll(m5["day"].to_numpy(), 1)
    pc[newday] = np.nan                       # don't let the 17:00-18:00 gap count as true range
    h5, l5 = m5["high"].to_numpy(float), m5["low"].to_numpy(float)
    tr = np.maximum(h5 - l5, np.maximum(np.abs(h5 - pc), np.abs(l5 - pc)))
    tr = np.where(np.isnan(pc), h5 - l5, tr)
    atr5 = np.full(len(tr), np.nan)
    n = 14
    if len(tr) >= n:
        atr5[n - 1] = tr[:n].mean()
        for i in range(n, len(tr)):
            atr5[i] = (atr5[i - 1] * (n - 1) + tr[i]) / n
    m5["atr5"] = atr5
    g = m5.groupby("day", sort=False)
    m5["cdh"] = g["high"].cummax()
    m5["cdl"] = g["low"].cummin()

    # ---- per trading day ---------------------------------------------------------------
    tod = m1["tod"].to_numpy()
    asia = (tod >= 18 * 60) | (tod < 2 * 60)
    london = (tod >= 2 * 60) & (tod < 8 * 60)
    rth = (tod >= 9 * 60 + 30) & (tod < 16 * 60)
    gd = m1.groupby("day", sort=True)
    days = pd.DataFrame({"high": gd["high"].max(), "low": gd["low"].min(),
                         "close": gd["close"].last(), "n_bars": gd["close"].size()})
    for name, mask in (("asia", asia), ("lon", london), ("rth", rth)):
        sub = m1[mask].groupby("day")
        days[f"{name}_h"] = sub["high"].max()
        days[f"{name}_l"] = sub["low"].min()

    if "instrument_id" in m1.columns:
        ids = gd["instrument_id"].agg(lambda s: tuple(sorted(set(s))))
        days["roll"] = (ids != ids.shift(1)) & ids.shift(1).notna()
        days.loc[days.index[0], "roll"] = False
        days["roll"] = days["roll"] | ids.map(len).gt(1)
    else:
        days["roll"] = False

    prev_close = days["close"].shift(1).to_numpy(dtype=float, copy=True)
    prev_close[days["roll"].to_numpy()] = np.nan          # roll gap is not volatility
    atr = wilder_atr(days["high"].to_numpy(), days["low"].to_numpy(), prev_close, cfg.atr_len)
    days["atr_prior"] = pd.Series(atr, index=days.index).shift(1)      # ATR known at the day's open
    days["pdh"] = (days["rth_h"] if cfg.use_rth_levels else days["high"]).shift(1)
    days["pdl"] = (days["rth_l"] if cfg.use_rth_levels else days["low"]).shift(1)

    bin_size = cfg.poc_bin_ticks * cfg.tick
    pocs = {}
    for d, grp in gd:
        pocs[d] = volume_poc(grp["high"].to_numpy(), grp["low"].to_numpy(), grp["volume"].to_numpy(), bin_size)
    day_poc = pd.Series(pocs).sort_index()
    if cfg.poc_days == 1:
        days["poc"] = day_poc.shift(1)
    else:  # composite profile of the prior N sessions
        comp = {}
        idx = list(days.index)
        for i, d in enumerate(idx):
            if i < cfg.poc_days:
                comp[d] = np.nan
                continue
            sel = m1[m1["day"].isin(idx[i - cfg.poc_days: i])]
            comp[d] = volume_poc(sel["high"].to_numpy(), sel["low"].to_numpy(), sel["volume"].to_numpy(), bin_size)
        days["poc"] = pd.Series(comp)
    return Prepared(m1=m1, m5=m5, days=days)


# ============================================================================ signal + exit logic
def sweep_signals(hi, lo, cl, level, tol, side):
    """Run the sweep state machine over one window's 5m bars. Returns list of (bar index, extreme).

    side='high': price trades above `level`, never more than `tol` beyond it, then closes back below.
    One signal per level per window; an overshoot beyond `tol` kills the level for the window.
    """
    out = []
    if level is None or not np.isfinite(level) or not np.isfinite(tol):
        return out
    armed, ext = False, np.nan
    for i in range(len(cl)):
        if side == "high":
            if hi[i] > level:
                ext = max(ext, hi[i]) if armed else hi[i]
                armed = True
            if armed:
                if ext - level > tol:
                    return out
                if cl[i] < level:
                    out.append((i, ext))
                    return out
        else:
            if lo[i] < level:
                ext = min(ext, lo[i]) if armed else lo[i]
                armed = True
            if armed:
                if level - ext > tol:
                    return out
                if cl[i] > level:
                    out.append((i, ext))
                    return out
    return out


def _nearest(px, cands, below):
    vals = [c for c in cands if c is not None and np.isfinite(c) and ((c < px) if below else (c > px))]
    if not vals:
        return np.nan
    return max(vals) if below else min(vals)


def simulate_exit(side, entry_px, stop, t1, t2, hi, lo, cl, times, cfg: Config):
    """Walk 1m bars after entry. Half off at T1 (stop to breakeven), rest at T2 or the time stop.

    Returns (pnl_points_per_contract, exit_time, exit_reason, hit_t1).
    """
    sgn = -1.0 if side == "short" else 1.0
    slip = cfg.slippage_ticks * cfg.tick
    thr = cfg.target_through_ticks * cfg.tick
    stop_now = stop
    hit_t1 = False
    pnl = 0.0
    remaining = 1.0
    for i in range(len(cl)):
        h, l = hi[i], lo[i]
        stop_hit = (h >= stop_now) if side == "short" else (l <= stop_now)
        if stop_hit:                                           # stop wins any tie inside the minute
            fill = stop_now + slip if side == "short" else stop_now - slip
            pnl += remaining * sgn * (fill - entry_px)
            return pnl, times[i], ("breakeven" if hit_t1 else "stop"), hit_t1
        if not hit_t1:
            t1_hit = (l <= t1 - thr) if side == "short" else (h >= t1 + thr)
            if t1_hit:
                pnl += 0.5 * sgn * (t1 - entry_px)
                remaining = 0.5
                hit_t1 = True
                stop_now = entry_px
                continue                                       # T2 checked from the next minute
        elif np.isfinite(t2):
            t2_hit = (l <= t2 - thr) if side == "short" else (h >= t2 + thr)
            if t2_hit:
                pnl += remaining * sgn * (t2 - entry_px)
                return pnl, times[i], "t2", hit_t1
    # time stop at the window end (or end of data)
    if len(cl) == 0:
        return 0.0, None, "no_data", False
    fill = cl[-1] + slip if side == "short" else cl[-1] - slip
    pnl += remaining * sgn * (fill - entry_px)
    return pnl, times[-1], "time", hit_t1


# ============================================================================ backtest
def backtest(prep: Prepared, cfg: Config) -> pd.DataFrame:
    m1, m5, days = prep.m1, prep.m5, prep.days
    m5_by_day = {d: g for d, g in m5.groupby("day", sort=False)}
    m1_by_day = {d: g for d, g in m1.groupby("day", sort=False)}
    windows = [(name, _hhmm(a), _hhmm(b)) for name, a, b in cfg.windows]
    cost_pts = 2 * cfg.commission_per_side / cfg.point_value
    slip = cfg.slippage_ticks * cfg.tick
    trades = []

    for d, row in days.iterrows():
        if not np.isfinite(row["atr_prior"]) or not np.isfinite(row["pdh"]):
            continue
        if cfg.skip_roll_days and bool(row["roll"]):
            continue
        b5 = m5_by_day.get(d)
        b1 = m1_by_day.get(d)
        if b5 is None or b1 is None:
            continue
        atr = row["atr_prior"]
        tol = atr * cfg.tol_pct / 100
        losses, day_r = 0, 0.0
        busy_until = None
        poc = row["poc"] if cfg.use_poc else np.nan

        for wname, w0, w1 in windows:
            wb = b5[(b5["tod"] >= w0) & (b5["tod"] < w1)]
            if wb.empty:
                continue
            is_ny = wname == "NY"
            highs = [("PDH", row["pdh"]), ("Asia high", row["asia_h"])] + ([("London high", row["lon_h"])] if is_ny else [])
            lows = [("PDL", row["pdl"]), ("Asia low", row["asia_l"])] + ([("London low", row["lon_l"])] if is_ny else [])
            hi, lo, cl = wb["high"].to_numpy(), wb["low"].to_numpy(), wb["close"].to_numpy()

            # collect every signal in the window, then process in time order
            sigs = []
            for name, lvl in highs:
                for i, ext in sweep_signals(hi, lo, cl, lvl, tol, "high"):
                    sigs.append((i, "short", name, lvl, ext))
            for name, lvl in lows:
                for i, ext in sweep_signals(hi, lo, cl, lvl, tol, "low"):
                    sigs.append((i, "long", name, lvl, ext))
            sigs.sort(key=lambda s: (s[0], s[1]))

            w_end = wb.index[0].normalize() + pd.Timedelta(minutes=w1)
            w_trades = 0
            for i, side, name, lvl, ext in sigs:
                bar = wb.iloc[i]
                t_sig = wb.index[i] + pd.Timedelta(minutes=5)      # signal known at bar close
                rec = dict(day=pd.Timestamp(d).date(), window=wname, time=t_sig, side=side, level=name,
                           level_px=lvl, sweep_ext=ext, atr=atr, status="")
                if busy_until is not None and t_sig < busy_until:
                    continue                                       # already in a trade
                if w_trades >= cfg.max_trades_per_window or losses >= cfg.max_losses_per_day or day_r <= -cfg.max_day_loss_r:
                    continue
                cdh, cdl, a5 = bar["cdh"], bar["cdl"], bar["atr5"]
                used = (cdh - cdl) / atr * 100
                room_left = atr - (cdh - cdl)
                mid = (cdh + cdl) / 2
                close = bar["close"]
                buf = cfg.buf_mult * (a5 if np.isfinite(a5) else 0.0)
                if side == "short":
                    entry = close - slip
                    stop = ext + buf
                    t1 = _nearest(close, [mid, poc], below=True)
                    t2 = _nearest(t1, [l for _, l in lows], below=True) if np.isfinite(t1) else np.nan
                    risk = stop - entry
                    rew = entry - t1
                else:
                    entry = close + slip
                    stop = ext - buf
                    t1 = _nearest(close, [mid, poc], below=False)
                    t2 = _nearest(t1, [h for _, h in highs], below=False) if np.isfinite(t1) else np.nan
                    risk = entry - stop
                    rew = t1 - entry
                reason = None
                if used >= cfg.room_max_pct:
                    reason = "room_used"
                elif not np.isfinite(t1):
                    reason = "no_target"
                elif risk <= 0:
                    reason = "bad_risk"
                elif rew < cfg.min_r * risk:
                    reason = "reward_too_small"
                elif rew > room_left:
                    reason = "no_room"
                rec.update(entry=entry, stop=stop, t1=t1, t2=t2, risk_pts=risk, reward_r=rew / risk if risk > 0 else np.nan,
                           day_used_pct=used)
                if reason:
                    rec["status"] = "filtered:" + reason
                    trades.append(rec)
                    continue
                after = b1[(b1.index >= t_sig) & (b1.index < w_end)]
                if after.empty:                                    # signal on the window's last bar
                    rec["status"] = "filtered:window_closed"
                    trades.append(rec)
                    continue
                pnl, t_exit, why, hit_t1 = simulate_exit(
                    side, entry, stop, t1, t2, after["high"].to_numpy(), after["low"].to_numpy(),
                    after["close"].to_numpy(), list(after.index + pd.Timedelta(minutes=1)), cfg)
                r = (pnl - cost_pts) / risk
                rec.update(status="taken", exit_time=t_exit, exit_reason=why, hit_t1=hit_t1,
                           pnl_pts=pnl - cost_pts, r=r)
                trades.append(rec)
                w_trades += 1
                day_r += r
                losses += r < 0
                busy_until = t_exit if t_exit is not None else w_end
    return pd.DataFrame(trades)


# ============================================================================ statistics
def summarise(trades: pd.DataFrame, cfg: Config, seed: int = 0) -> dict:
    t = trades[trades["status"] == "taken"] if len(trades) else trades
    if t is None or len(t) == 0:
        return {"trades": 0}
    r = t["r"].to_numpy()
    eq = np.cumsum(r)
    dd = eq - np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:]
    rng = np.random.default_rng(seed)
    boots = rng.choice(r, size=(5000, len(r)), replace=True).mean(axis=1)
    wins, losses = r[r > 0], r[r < 0]
    equity = np.cumprod(1 + cfg.risk_per_trade * r)
    eq_dd = equity / np.maximum.accumulate(equity) - 1
    daily = t.groupby("day")["r"].sum()
    return {
        "trades": int(len(r)),
        "win_rate": float((r > 0).mean()),
        "avg_r": float(r.mean()),
        "expectancy_ci95": [float(np.percentile(boots, 2.5)), float(np.percentile(boots, 97.5))],
        "t_stat": float(r.mean() / (r.std(ddof=1) / math.sqrt(len(r)))) if len(r) > 1 and r.std() > 0 else 0.0,
        "profit_factor": float(wins.sum() / -losses.sum()) if len(losses) else float("inf"),
        "avg_win_r": float(wins.mean()) if len(wins) else 0.0,
        "avg_loss_r": float(losses.mean()) if len(losses) else 0.0,
        "total_r": float(r.sum()),
        "max_drawdown_r": float(dd.min()),
        "longest_losing_streak": int(max((len(s) for s in "".join("L" if x < 0 else "W" for x in r).split("W")), default=0)),
        "equity_return_at_risk": float(equity[-1] - 1),
        "equity_max_dd": float(eq_dd.min()),
        "trading_days_with_trades": int(len(daily)),
        "trades_per_month": float(len(r) / max(1, (pd.to_datetime(t["day"]).max() - pd.to_datetime(t["day"]).min()).days / 30.44)),
        "exit_reasons": t["exit_reason"].value_counts().to_dict(),
        "t1_hit_rate": float(t["hit_t1"].mean()),
    }


def breakdown(trades: pd.DataFrame, by: str) -> pd.DataFrame:
    t = trades[trades["status"] == "taken"]
    if t.empty:
        return pd.DataFrame()
    g = t.groupby(by)["r"]
    return pd.DataFrame({"trades": g.size(), "win_rate": g.apply(lambda s: (s > 0).mean()),
                         "avg_r": g.mean(), "total_r": g.sum()}).round(3)


VARIANTS = {
    "base": {},
    "tol_20": {"tol_pct": 20.0},
    "tol_30": {"tol_pct": 30.0},
    "rth_levels": {"use_rth_levels": True},
    "london_only": {"windows": (("London", "02:00", "05:00"),)},
    "ny_only": {"windows": (("NY", "09:30", "11:30"),)},
    "no_poc_target": {"use_poc": False},
    "poc_3_days": {"poc_days": 3},
    "min_r_1.0": {"min_r": 1.0},
    "min_r_2.0": {"min_r": 2.0},
    "room_70": {"room_max_pct": 70.0},
    "double_slippage": {"slippage_ticks": 2.0},
    "stop_buffer_1.0": {"buf_mult": 1.0},
}


def run_all(m1: pd.DataFrame, cfg: Config, out_dir: str, variants: dict | None = None) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    variants = VARIANTS if variants is None else variants
    results = {}
    prep_cache = {}
    for name, over in variants.items():
        c = replace(cfg, **over)
        key = (c.use_rth_levels, c.poc_days, c.atr_len, c.tick, c.poc_bin_ticks)
        if key not in prep_cache:
            prep_cache[key] = prepare(m1, c)
        tr = backtest(prep_cache[key], c)
        results[name] = summarise(tr, c)
        if name == "base":
            tr.to_csv(os.path.join(out_dir, "trades_base.csv"), index=False)
            for by in ["side", "level", "window"]:
                breakdown(tr, by).to_csv(os.path.join(out_dir, f"by_{by}.csv"))
            if len(tr):
                tt = tr[tr["status"] == "taken"].copy()
                if len(tt):
                    tt["year"] = pd.to_datetime(tt["day"]).dt.year
                    breakdown(tt, "year").to_csv(os.path.join(out_dir, "by_year.csv"))
                tr["status"].value_counts().to_csv(os.path.join(out_dir, "signal_funnel.csv"))
    with open(os.path.join(out_dir, "summary.json"), "w") as fh:
        json.dump({"config": {k: v for k, v in asdict(cfg).items()}, "results": results}, fh, indent=2, default=str)
    return results


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("csv")
    ap.add_argument("--out", default="results")
    ap.add_argument("--tz", default=None, help="timezone of naive timestamps (default UTC)")
    ap.add_argument("--point-value", type=float, default=2.0)
    ap.add_argument("--tick", type=float, default=0.25)
    ap.add_argument("--commission", type=float, default=1.0, help="$ per contract per side")
    ap.add_argument("--base-only", action="store_true")
    a = ap.parse_args()
    cfg = Config(point_value=a.point_value, tick=a.tick, commission_per_side=a.commission)
    m1 = load_bars(a.csv, a.tz)
    print(f"Loaded {len(m1):,} bars from {m1.index[0]} to {m1.index[-1]}")
    res = run_all(m1, cfg, a.out, {"base": {}} if a.base_only else None)
    print(pd.DataFrame({k: {kk: vv for kk, vv in v.items() if not isinstance(vv, (dict, list))} for k, v in res.items()}).T.round(3).to_string())


if __name__ == "__main__":
    main()
