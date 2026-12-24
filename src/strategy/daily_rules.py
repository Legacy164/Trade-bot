"""Daily long-only rules, identical to the backtest (pine_test/v2_bt.py, strategies B and D, long side).

RSI2  (Connors RSI(2) pullback)  entry: close > SMA200 and RSI(2) <= 5      exit: close > SMA5
MACD  (MACD trend)               entry: MACD(12,26,9) crosses above signal with close > SMA200
                                 exit:  MACD crosses below its signal line
A signal on a day's close is traded at the next day's open. No stop (as tested).
Indicator maths follow TradingView Pine v5 (Wilder RSI, EMA seeded with the first value).
"""
import numpy as np
import pandas as pd


def rma(x, n):
    x = np.asarray(x, float)
    out = np.full(len(x), np.nan)
    if len(x) < n:
        return out
    out[n - 1] = x[:n].mean()
    a = 1.0 / n
    for i in range(n, len(x)):
        out[i] = a * x[i] + (1 - a) * out[i - 1]
    return out


def rsi(close, n):
    d = np.diff(np.asarray(close, float), prepend=np.nan)
    up = np.concatenate([[np.nan], rma(np.nan_to_num(np.maximum(d, 0))[1:], n)])
    dn = np.concatenate([[np.nan], rma(np.nan_to_num(np.maximum(-d, 0))[1:], n)])
    with np.errstate(divide="ignore", invalid="ignore"):
        r = np.where(dn == 0, 100.0, np.where(up == 0, 0.0, 100 - 100 / (1 + up / dn)))
    return np.where(np.isnan(up) | np.isnan(dn), np.nan, r)


def ema(x, n):
    return pd.Series(np.asarray(x, float)).ewm(span=n, adjust=False).mean().to_numpy()


def sma(x, n):
    return pd.Series(np.asarray(x, float)).rolling(n).mean().to_numpy()


def crossover(a, b):
    a, b = np.asarray(a), np.asarray(b)
    out = np.zeros(len(a), bool)
    out[1:] = (a[1:] > b[1:]) & (a[:-1] <= b[:-1])
    return out


def signals(close, strat, rsi_level=5, exit_rule="sma5", trend_filter=True):
    """Entry and exit flags for every day (evaluated on that day's close).
    RSI2 options: rsi_level = entry level; exit_rule "sma5" (close > SMA5) or "rsi70" (RSI(2) > 70);
    trend_filter = require close > SMA200 for entries. SPY/QQQ use 15 / rsi70 / no filter since 2026-12-12
    (picked on 2009-2024, tested on Dec 2024 - Dec 2026); the add-on uses 10 / sma5 / filter."""
    c = np.asarray(close, float)
    s200 = sma(c, 200)
    if strat == "RSI2":
        r = rsi(c, 2)
        ent = r <= rsi_level
        if trend_filter:
            ent = ent & (c > s200)
        ex = {"sma5": c > sma(c, 5), "rsi70": r > 70}[exit_rule]
        return ent, ex
    if strat == "MACD":
        line = ema(c, 12) - ema(c, 26)
        sig = ema(line, 9)
        return crossover(line, sig) & (c > s200), crossover(sig, line)
    raise ValueError(strat)


def vol_scale(close):
    """Volatility sizing (tested 2026-11-10, passed for RSI(2) on SPY and QQQ): reference vol / current vol on the
    latest close, limited to 0.25-2.0. Current vol = std of the last 20 daily returns; reference = median of that
    measure over the previous 252 days (at least 120)."""
    r = pd.Series(np.asarray(close, float)).pct_change()
    vol20 = r.rolling(20).std()
    ref = vol20.rolling(252, min_periods=120).median().shift(1)
    s = (ref / vol20).clip(0.25, 2.0).iloc[-1]
    return float(s) if np.isfinite(s) else 1.0
