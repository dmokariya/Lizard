from __future__ import annotations

import math

MODEL_VERSION = "execution_v2"
RES_SECONDS = {"1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800,
               "1h": 3600, "2h": 7200, "4h": 14400, "6h": 21600,
               "12h": 43200, "1d": 86400, "1w": 604800}


def geometry(signal, reference: float) -> tuple[float, float]:
    distance = abs(signal.entry_price - signal.stop_price)
    reward = abs(signal.target_price - signal.entry_price)
    if not all(math.isfinite(v) and v > 0 for v in (reference, distance, reward)):
        raise ValueError("invalid execution geometry")
    direction = 1 if signal.side == "long" else -1
    if direction * (signal.entry_price - signal.stop_price) <= 0 or direction * (signal.target_price - signal.entry_price) <= 0:
        raise ValueError("stop/target on wrong side of entry")
    return reference - direction * distance, reference + direction * reward


def round_trip_cost(settings, reference: float = 0, ticker: dict | None = None) -> float:
    spread = settings.spread_bps / 10000
    if ticker and reference > 0:
        bid, ask = ticker.get("best_bid", 0), ticker.get("best_ask", 0)
        if bid > 0 and ask >= bid:
            spread = (ask - bid) / reference
    return 2 * settings.taker_fee + 2 * settings.slippage_bps / 10000 + spread


def reserved_notional(position) -> float:
    if position.state in ("CLOSED", "REJECTED"):
        return 0.0
    if getattr(position, "entry_pending", False):
        return max(position.notional, position.requested_qty * position.contract_value * position.entry_ref)
    return position.notional


def complete_bars(bars, resolution, now):
    seconds = RES_SECONDS[resolution]
    return [b for b in bars if float(b.get("time", 0)) + seconds <= now]


def covers(bars, start: float, end: float, seconds: float) -> bool:
    times = sorted({float(b["time"]) for b in bars if float(b["time"]) + seconds > start and float(b["time"]) <= end})
    return bool(times and times[0] <= start + seconds and times[-1] + seconds >= end
                and all(b - a <= seconds * 1.01 for a, b in zip(times, times[1:])))
