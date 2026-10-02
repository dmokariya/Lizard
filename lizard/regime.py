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
        confidence = min(1.0, 1.5 / max(abs(z), 0.05))
    return label, confidence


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
