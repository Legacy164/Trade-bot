"""The 1-hour candle fade with smart exits (research/SMART_EXITS.md, "rule B"), one candle at a time.

Entry  a candle with a body of 0.3-5% that closes in the last 15% of its range is traded AGAINST: buy after a red
       one, short after a green one, at the next candle's open. A second entry in the same direction is allowed.
Exit   stop 4 x ATR(14) from the signal close; half the position at 1.5 x the stop distance, the rest on the stop.
       The stop locks in charges + 0.05% once the trade has been up half the stop distance, and 70% of the best
       profit once it has been 70% of the way to the target. A lock raised by one candle works from the next one.
These functions are the single source of the rules: the live bot and the replay test both use them.
"""
import numpy as np

P = dict(min_body=0.3, max_body=5.0, close_pos=0.85, atr_n=14, stop_atr=4.0, tp_r=1.5, be_r=0.5, near=0.7,
         give=0.3, cost=0.0002, min_profit=0.0005, min_edge=3.0, max_lots=2, min_bars=50)


def atr(h, l, c, n=P["atr_n"]):
    """Simple average of the true range, NaN until n candles are there."""
    h, l, c = (np.asarray(x, float) for x in (h, l, c))
    pc = np.r_[np.nan, c[:-1]]
    tr = np.fmax(h - l, np.fmax(np.abs(h - pc), np.abs(l - pc)))
    out = np.full(len(tr), np.nan)
    if len(tr) >= n:
        out[n - 1:] = np.convolve(tr, np.ones(n) / n, "valid")
    return out


def signal(o, h, l, c, atr_now, first=True):
    """The trade a completed candle asks for, or None. first=False: a position is already open (no upper limit on
    the body, as tested)."""
    if not np.isfinite(atr_now) or o <= 0:
        return None
    body = abs(c - o) / o * 100
    if body <= P["min_body"] or (first and body >= P["max_body"]):
        return None
    green = c > o
    z = (c - l) / (h - l + 1e-12)
    if (z if green else 1 - z) < P["close_pos"]:
        return None
    risk = P["stop_atr"] * atr_now
    if risk <= c * 1e-5 or risk * P["tp_r"] < P["min_edge"] * P["cost"] * c:
        return None
    side = -1 if green else 1
    return {"side": side, "risk": risk, "stop": c - side * risk, "tp": c + side * risk * P["tp_r"], "close": c}


def check_exit(lot, o, h, l):
    """What a stretch of prices (a candle, or one live price as o=h=l) does to an open trade:
    ("all", price), ("half", price) or None. If both the stop and the target were touched, the stop counts."""
    s = lot["side"]
    if s * (o - lot["stop"]) <= 0:
        return "all", o
    if (l <= lot["stop"]) if s > 0 else (h >= lot["stop"]):
        return "all", lot["stop"]
    if lot["h1"] and ((h >= lot["tp"]) if s > 0 else (l <= lot["tp"])):
        return "half", (max(o, lot["tp"]) if s > 0 else min(o, lot["tp"]))
    return None


def raise_stop(lot, h, l):
    """Called when a candle is complete: remembers the best profit and moves the stop (only ever closer)."""
    s, e = lot["side"], lot["entry"]
    lot["peak"] = max(lot["peak"], (h - e) if s > 0 else (e - l))
    floor, lock = e * (P["cost"] + P["min_profit"]), 0.0
    if lot["peak"] >= max(P["be_r"] * lot["risk"], 1.25 * floor):
        lock = floor
    kept = lot["peak"] * (1 - P["give"])
    if lot["peak"] >= P["near"] * s * (lot["tp"] - e) and kept >= floor:
        lock = max(lock, kept)
    if lock > 0:
        lot["stop"] = max(lot["stop"], e + lock) if s > 0 else min(lot["stop"], e - lock)
