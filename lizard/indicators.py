from __future__ import annotations

import numpy as np


def sma(values: np.ndarray, period: int) -> np.ndarray:
    out = np.full(len(values), np.nan)
    if len(values) < period:
        return out
    c = np.cumsum(np.insert(values, 0, 0.0))
    out[period - 1 :] = (c[period:] - c[:-period]) / period
    return out


def ema(values: np.ndarray, period: int) -> np.ndarray:
    out = np.full(len(values), np.nan)
    if len(values) < period:
        return out
    alpha = 2.0 / (period + 1)
    out[period - 1] = np.mean(values[:period])
    for i in range(period, len(values)):
        out[i] = alpha * values[i] + (1 - alpha) * out[i - 1]
    return out


def rsi(values: np.ndarray, period: int = 14) -> np.ndarray:
    out = np.full(len(values), np.nan)
    if len(values) <= period:
        return out
    delta = np.diff(values)
    gain = np.where(delta > 0, delta, 0.0)
    loss = np.where(delta < 0, -delta, 0.0)
    avg_gain = np.mean(gain[:period])
    avg_loss = np.mean(loss[:period])
    for i in range(period, len(values)):
        avg_gain = (avg_gain * (period - 1) + gain[i - 1]) / period
        avg_loss = (avg_loss * (period - 1) + loss[i - 1]) / period
        if avg_loss == 0:
            out[i] = 100.0
        else:
            rs = avg_gain / avg_loss
            out[i] = 100.0 - 100.0 / (1.0 + rs)
    return out


def true_range(high: np.ndarray, low: np.ndarray, close: np.ndarray) -> np.ndarray:
    prev_close = np.roll(close, 1)
    prev_close[0] = close[0]
    return np.maximum(high - low, np.maximum(np.abs(high - prev_close), np.abs(low - prev_close)))


def atr(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 14) -> np.ndarray:
    tr = true_range(high, low, close)
    out = np.full(len(close), np.nan)
    if len(close) < period:
        return out
    out[period - 1] = np.mean(tr[:period])
    for i in range(period, len(close)):
        out[i] = (out[i - 1] * (period - 1) + tr[i]) / period
    return out


def zscore(values: np.ndarray, period: int = 20) -> np.ndarray:
    out = np.full(len(values), np.nan)
    if len(values) < period:
        return out
    for i in range(period - 1, len(values)):
        window = values[i - period + 1 : i + 1]
        sd = np.std(window)
        out[i] = (values[i] - np.mean(window)) / sd if sd > 0 else 0.0
    return out


def bollinger(values: np.ndarray, period: int = 20, n_std: float = 2.0) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    mid = sma(values, period)
    up = np.full(len(values), np.nan)
    low = np.full(len(values), np.nan)
    for i in range(period - 1, len(values)):
        window = values[i - period + 1 : i + 1]
        sd = np.std(window)
        up[i] = mid[i] + n_std * sd
        low[i] = mid[i] - n_std * sd
    return mid, up, low


def rolling_max(values: np.ndarray, period: int) -> np.ndarray:
    out = np.full(len(values), np.nan)
    if len(values) < period:
        return out
    for i in range(period - 1, len(values)):
        out[i] = np.max(values[i - period + 1 : i + 1])
    return out


def rolling_min(values: np.ndarray, period: int) -> np.ndarray:
    out = np.full(len(values), np.nan)
    if len(values) < period:
        return out
    for i in range(period - 1, len(values)):
        out[i] = np.min(values[i - period + 1 : i + 1])
    return out


def supertrend(
    high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 10, mult: float = 3.0
) -> tuple[np.ndarray, np.ndarray]:
    """Returns (trend, band) where trend is +1 (up) / -1 (down)."""
    n = len(close)
    atr_ = atr(high, low, close, period)
    trend = np.zeros(n)
    band = np.full(n, np.nan)
    hl2 = (high + low) / 2
    upper = np.full(n, np.nan)
    lower = np.full(n, np.nan)

    if n <= period:
        return trend, band

    upper[period] = hl2[period] + mult * atr_[period]
    lower[period] = hl2[period] - mult * atr_[period]
    trend[period] = 1 if close[period] >= upper[period] else -1

    for i in range(period + 1, n):
        prev_up = upper[i - 1]
        prev_dn = lower[i - 1]
        mid = (prev_up + prev_dn) / 2
        bu = mid + mult * atr_[i]
        bd = mid - mult * atr_[i]
        if bu < prev_up or close[i - 1] > prev_up:
            upper[i] = bu
        else:
            upper[i] = prev_up
        if bd > prev_dn or close[i - 1] < prev_dn:
            lower[i] = bd
        else:
            lower[i] = prev_dn
        if close[i] > prev_up:
            trend[i] = 1
        elif close[i] < prev_dn:
            trend[i] = -1
        else:
            trend[i] = trend[i - 1]
        band[i] = upper[i] if trend[i] == 1 else lower[i]

    return trend, band
