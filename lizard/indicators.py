from __future__ import annotations

import math

import numpy as np


def sma(values: np.ndarray, period: int) -> np.ndarray:
    out = np.full(len(values), np.nan)
    if len(values) < period:
        return out
    c = np.cumsum(np.insert(values, 0, 0.0))
    out[period - 1 :] = (c[period:] - c[:-period]) / period
    return out


def ema(values: np.ndarray, period: int) -> np.ndarray:
    n = len(values)
    if n < period:
        return np.full(n, np.nan)
    alpha = 2.0 / (period + 1)
    vals = values.tolist()
    res = [math.nan] * n
    prev = sum(vals[:period]) / period
    res[period - 1] = prev
    beta = 1.0 - alpha
    for i in range(period, n):
        prev = alpha * vals[i] + beta * prev
        res[i] = prev
    return np.asarray(res, dtype=float)


def rsi(values: np.ndarray, period: int = 14) -> np.ndarray:
    n = len(values)
    if n <= period:
        return np.full(n, np.nan)
    delta = np.diff(values)
    gain = np.where(delta > 0, delta, 0.0).tolist()
    loss = np.where(delta < 0, -delta, 0.0).tolist()
    res = [math.nan] * n
    avg_gain = sum(gain[:period]) / period
    avg_loss = sum(loss[:period]) / period
    for i in range(period, n):
        avg_gain = (avg_gain * (period - 1) + gain[i - 1]) / period
        avg_loss = (avg_loss * (period - 1) + loss[i - 1]) / period
        if avg_loss == 0:
            res[i] = 100.0
        else:
            res[i] = 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
    return np.asarray(res, dtype=float)


def _rolling_mean_std(values: np.ndarray, period: int) -> tuple[np.ndarray, np.ndarray]:
    """Population mean and std over each trailing `period` window.

    Computed with cumulative sums (O(n)) rather than a Python loop of per-window
    ``np.std`` calls, which was the dominant cost of the backtest replay (one
    ``np.std`` per bar per strategy). Matches ``np.std`` (ddof=0)."""
    n = len(values)
    mean = np.full(n, np.nan)
    std = np.full(n, np.nan)
    if n < period or period <= 0:
        return mean, std
    c = np.cumsum(np.insert(values, 0, 0.0))
    c2 = np.cumsum(np.insert(values * values, 0, 0.0))
    s = c[period:] - c[:-period]
    s2 = c2[period:] - c2[:-period]
    m = s / period
    var = np.maximum(s2 / period - m * m, 0.0)
    mean[period - 1:] = m
    std[period - 1:] = np.sqrt(var)
    return mean, std


def true_range(high: np.ndarray, low: np.ndarray, close: np.ndarray) -> np.ndarray:
    prev_close = np.empty_like(close)
    prev_close[0] = close[0]
    if len(close) > 1:
        prev_close[1:] = close[:-1]
    return np.maximum(high - low, np.maximum(np.abs(high - prev_close), np.abs(low - prev_close)))


def atr(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 14) -> np.ndarray:
    n = len(close)
    if n < period:
        return np.full(n, np.nan)
    tr = true_range(high, low, close).tolist()
    res = [math.nan] * n
    prev = sum(tr[:period]) / period
    res[period - 1] = prev
    pm1 = period - 1
    for i in range(period, n):
        prev = (prev * pm1 + tr[i]) / period
        res[i] = prev
    return np.asarray(res, dtype=float)


def zscore(values: np.ndarray, period: int = 20) -> np.ndarray:
    out = np.full(len(values), np.nan)
    if len(values) < period:
        return out
    mean, std = _rolling_mean_std(values, period)
    tail = slice(period - 1, None)
    sd = std[tail]
    z = np.zeros(len(sd))
    positive = sd > 0
    z[positive] = (values[tail] - mean[tail])[positive] / sd[positive]
    out[tail] = z
    return out


def bollinger(values: np.ndarray, period: int = 20, n_std: float = 2.0) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    mid, sd = _rolling_mean_std(values, period)
    return mid, mid + n_std * sd, mid - n_std * sd


def rolling_max(values: np.ndarray, period: int) -> np.ndarray:
    out = np.full(len(values), np.nan)
    if len(values) < period:
        return out
    out[period - 1:] = np.lib.stride_tricks.sliding_window_view(values, period).max(axis=1)
    return out


def rolling_min(values: np.ndarray, period: int) -> np.ndarray:
    out = np.full(len(values), np.nan)
    if len(values) < period:
        return out
    out[period - 1:] = np.lib.stride_tricks.sliding_window_view(values, period).min(axis=1)
    return out


def supertrend(
    high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 10, mult: float = 3.0
) -> tuple[np.ndarray, np.ndarray]:
    """Standard Supertrend. Returns (trend, band) where trend is +1 (up) / -1 (down).

    Basic bands are HL2 ± mult·ATR; each final band carries forward unless price
    closes through it, per the canonical rule.
    """
    n = len(close)
    if n <= period:
        return np.zeros(n), np.full(n, np.nan)
    atr_ = atr(high, low, close, period).tolist()
    h = high.tolist()
    lows = low.tolist()
    c = close.tolist()
    hl2 = [(h[i] + lows[i]) / 2.0 for i in range(n)]
    trend = [0.0] * n
    band = [math.nan] * n
    final_up = [math.nan] * n
    final_dn = [math.nan] * n

    for i in range(period, n):
        ai = atr_[i]
        if not math.isfinite(ai):
            continue
        basic_up = hl2[i] + mult * ai
        basic_dn = hl2[i] - mult * ai
        pu = final_up[i - 1]
        pd = final_dn[i - 1]
        prev_up = pu if math.isfinite(pu) else basic_up
        prev_dn = pd if math.isfinite(pd) else basic_dn
        final_up[i] = basic_up if (basic_up < prev_up or c[i - 1] > prev_up) else prev_up
        final_dn[i] = basic_dn if (basic_dn > prev_dn or c[i - 1] < prev_dn) else prev_dn
        if i == period:
            trend[i] = 1.0 if c[i] >= final_up[i] else -1.0
        elif c[i] > final_up[i]:
            trend[i] = 1.0
        elif c[i] < final_dn[i]:
            trend[i] = -1.0
        else:
            trend[i] = trend[i - 1]
        band[i] = final_up[i] if trend[i] == 1.0 else final_dn[i]

    return np.asarray(trend, dtype=float), np.asarray(band, dtype=float)
