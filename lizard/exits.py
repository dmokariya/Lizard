from __future__ import annotations

from .config import Settings


def scan_bars(pos, bars: list[dict], opened_ts: float, settings: Settings):
    """Walk bars after entry, oldest-first, to find which level was hit first.

    Also tracks the most favourable (`best`) and most adverse (`worst`) price
    seen while the position was open, for MFE/MAE. When a single bar spans
    both stop and target we assume the stop (the pessimistic ordering); gaps
    through a level fill at the bar open.

    Returns (exit_ref, reason, best, worst, exit_time); exit_time is the time of
    the bar on which the exit was detected (None when no exit occurs).
    """
    best: float | None = None
    worst: float | None = None
    risk = abs(pos.entry_price - pos.stop_price)
    trigger = settings.trail_trigger_r * risk
    trail = settings.trail_distance_r * risk
    for b in bars:
        try:
            t = float(b.get("time", 0))
            o = float(b["open"])
            h = float(b["high"])
            low = float(b["low"])
        except (KeyError, TypeError, ValueError):
            continue
        if t <= opened_ts:
            continue
        if pos.side == "long":
            best = h if best is None else max(best, h)
            worst = low if worst is None else min(worst, low)
            eff_stop = pos.stop_price
            if risk > 0 and best - pos.entry_price >= trigger:
                eff_stop = max(eff_stop, best - trail)
            if low <= eff_stop:
                return min(eff_stop, o), ("trail" if eff_stop > pos.stop_price else "stop"), best, worst, t
            if h >= pos.target_price:
                return max(pos.target_price, o), "target", best, worst, t
        else:
            best = low if best is None else min(best, low)
            worst = h if worst is None else max(worst, h)
            eff_stop = pos.stop_price
            if risk > 0 and pos.entry_price - best >= trigger:
                eff_stop = min(eff_stop, best + trail)
            if h >= eff_stop:
                return max(eff_stop, o), ("trail" if eff_stop < pos.stop_price else "stop"), best, worst, t
            if low <= pos.target_price:
                return min(pos.target_price, o), "target", best, worst, t
    return None, None, best, worst, None


def excursions(pos, best: float | None, worst: float | None) -> tuple[float, float]:
    """MFE/MAE in currency terms, measured from the actual entry fill."""
    contracts = pos.qty * pos.contract_value
    entry = pos.entry_price
    if pos.side == "long":
        mfe = max(0.0, ((best - entry) if best is not None else 0.0) * contracts)
        mae = max(0.0, ((entry - worst) if worst is not None else 0.0) * contracts)
    else:
        mfe = max(0.0, ((entry - best) if best is not None else 0.0) * contracts)
        mae = max(0.0, ((worst - entry) if worst is not None else 0.0) * contracts)
    return mfe, mae
