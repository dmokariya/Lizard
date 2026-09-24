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
