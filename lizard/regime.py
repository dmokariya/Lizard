from __future__ import annotations

import numpy as np

from .config import Settings

Regime = str  # "trend" | "mean_reversion" | "neutral"


def detect(bars: list[dict], settings: Settings) -> tuple[Regime, float]:
    """Detect the current market regime from price vs long MA and ATR.

    * trend      — price is extended from the long MA (momentum works).
    * mean_reversion — price is oscillating around the long MA (reversion works).
    * neutral    — insufficient / flat data.

    Returns (label, confidence) where confidence is in [0, 1].
    """
    if len(bars) < settings.trend_ma + 1 or settings.trend_ma <= 0:
        return "neutral", 0.0
    closes = np.array([float(b["close"]) for b in bars], dtype=float)
    highs = np.array([float(b["high"]) for b in bars], dtype=float)
    lows = np.array([float(b["low"]) for b in bars], dtype=float)
    price = float(closes[-1])
    ma = float(closes[-settings.trend_ma:].mean())
    if ma <= 0:
        return "neutral", 0.0

    tr = np.maximum(highs[1:] - lows[1:],
                    np.maximum(np.abs(highs[1:] - closes[:-1]),
                               np.abs(lows[1:] - closes[:-1])))
    if len(tr) >= settings.atr_period and settings.atr_period > 0:
        atr = float(tr[-settings.atr_period:].mean())
    else:
        atr = 0.0
    if atr <= 0:
        return "neutral", 0.0

    z = (price - ma) / atr
    if abs(z) > 1.5:
        label = "trend"
        confidence = min(1.0, abs(z) / 3.0)
    else:
        label = "mean_reversion"
        # Confidence falls as price extends away from the mean; a flat tape (z~0)
        # is the most confident mean-reversion read.
        confidence = max(0.0, (1.5 - abs(z)) / 1.5)
    return label, confidence


def detect_series(bars: list[dict], settings: Settings) -> list[str | None]:
    """Vectorised per-bar regime labels, oldest-first.

    Matches `detect` exactly (simple rolling mean of closes and of true range)
    but computes every bar in one pass, so a backtest replay costs O(n) per
    symbol instead of O(n^2). `None` marks a bar without enough history yet,
    which the breadth vote treats as no vote.
    """
    n = len(bars)
    out: list[str | None] = [None] * n
    if settings.trend_ma <= 0 or n < settings.trend_ma + 1:
        return out
    close = np.array([float(b["close"]) for b in bars], dtype=float)
    high = np.array([float(b["high"]) for b in bars], dtype=float)
    low = np.array([float(b["low"]) for b in bars], dtype=float)
    tr = np.empty(n)
    tr[0] = high[0] - low[0]
    tr[1:] = np.maximum(high[1:] - low[1:],
                        np.maximum(np.abs(high[1:] - close[:-1]),
                                   np.abs(low[1:] - close[:-1])))
    csum = np.concatenate(([0.0], np.cumsum(close)))
    tsum = np.concatenate(([0.0], np.cumsum(tr)))
    tm, ap = settings.trend_ma, max(1, settings.atr_period)
    # `detect` needs len(bars) >= trend_ma+1 and len(tr) >= atr_period, i.e. the
    # bar index must satisfy i >= trend_ma and i >= atr_period.
    for i in range(max(tm, ap), n):
        ma = (csum[i + 1] - csum[i - tm + 1]) / tm
        if ma <= 0:
            continue
        atr = (tsum[i + 1] - tsum[i - ap + 1]) / ap
        if atr <= 0:
            continue
        z = (close[i] - ma) / atr
        out[i] = "trend" if abs(z) > 1.5 else "mean_reversion"
    return out


def vote_labels(labels: list[str]) -> Regime:
    """Majority regime from per-symbol labels; no majority (>50%) is neutral."""
    votes: dict[str, int] = {}
    for label in labels:
        votes[label] = votes.get(label, 0) + 1
    total = sum(votes.values())
    if not total:
        return "neutral"
    label, count = max(votes.items(), key=lambda kv: kv[1])
    if label != "neutral" and count / total <= 0.5:
        return "neutral"
    return label


def detect_market(bars_by_sym: dict[str, list[dict]], symbols: list[str],
                  settings: Settings, max_symbols: int = 30) -> tuple[str, float]:
    """Market regime from a breadth vote across the liquid universe.

    Using one reference symbol (BTC) meant a BTC trend suppressed every
    mean-reversion strategy market-wide. Vote across up to `max_symbols` and
    take the majority; without a clear majority (>50%) the market is treated as
    neutral, which suppresses nothing.
    """
    votes: dict[str, int] = {}
    confs: list[float] = []
    for sym in symbols[:max_symbols]:
        bars = bars_by_sym.get(sym)
        if not bars or len(bars) <= settings.trend_ma:
            continue
        label, conf = detect(bars, settings)
        votes[label] = votes.get(label, 0) + 1
        confs.append(conf)
    total = sum(votes.values())
    if not total:
        return "neutral", 0.0
    label, count = max(votes.items(), key=lambda kv: kv[1])
    share = count / total
    if label != "neutral" and share <= 0.5:
        return "neutral", round(share, 3)
    avg_conf = (sum(confs) / len(confs)) if confs else 0.0
    return label, round(share * avg_conf, 3)
