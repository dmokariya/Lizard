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
    best = getattr(pos, "best_price", None)
    worst = getattr(pos, "worst_price", None)
    risk = abs(pos.entry_price - pos.stop_price)
    trigger_r = getattr(pos, "trail_trigger_r", None) or settings.trail_trigger_r
    distance_r = getattr(pos, "trail_distance_r", None) or settings.trail_distance_r
    # Trailing is off unless both are positive (default 0 = disabled).
    trail_on = trigger_r > 0 and distance_r > 0
    trigger = trigger_r * risk
    trail = distance_r * risk
    for b in sorted(bars, key=lambda b: float(b.get("time", 0))):
        try:
            t = float(b.get("time", 0))
            o = float(b["open"])
            h = float(b["high"])
            low = float(b["low"])
        except (KeyError, TypeError, ValueError):
            continue
        if t < opened_ts or t <= getattr(pos, "last_exit_scan_ts", 0):
            continue
        if pos.side == "long":
            prior_best = best
            best = h if best is None else max(best, h)
            worst = low if worst is None else min(worst, low)
            pos.best_price, pos.worst_price, pos.last_exit_scan_ts = best, worst, t
            eff_stop = pos.stop_price
            if trail_on and risk > 0 and prior_best is not None and prior_best - pos.entry_price >= trigger:
                eff_stop = max(eff_stop, prior_best - trail)
            if low <= eff_stop:
                return min(eff_stop, o), ("trail" if eff_stop > pos.stop_price else "stop"), best, worst, t
            if h >= pos.target_price:
                return max(pos.target_price, o), "target", best, worst, t
        else:
            prior_best = best
            best = low if best is None else min(best, low)
            worst = h if worst is None else max(worst, h)
            pos.best_price, pos.worst_price, pos.last_exit_scan_ts = best, worst, t
            eff_stop = pos.stop_price
            if trail_on and risk > 0 and prior_best is not None and pos.entry_price - prior_best >= trigger:
                eff_stop = min(eff_stop, prior_best + trail)
            if h >= eff_stop:
                return max(eff_stop, o), ("trail" if eff_stop < pos.stop_price else "stop"), best, worst, t
            if low <= pos.target_price:
                return min(pos.target_price, o), "target", best, worst, t
    return None, None, best, worst, None


def excursions(pos, best: float | None, worst: float | None) -> tuple[float, float]:
    """MFE/MAE in currency terms, measured from the actual entry fill."""
    contracts = (getattr(pos, "original_qty", 0) or pos.qty) * pos.contract_value
    entry = pos.entry_price
    if pos.side == "long":
        mfe = max(0.0, ((best - entry) if best is not None else 0.0) * contracts)
        mae = max(0.0, ((entry - worst) if worst is not None else 0.0) * contracts)
    else:
        mfe = max(0.0, ((entry - best) if best is not None else 0.0) * contracts)
        mae = max(0.0, ((worst - entry) if worst is not None else 0.0) * contracts)
    return mfe, mae


def scan_exit(pos, bars, opened_ts, settings, max_hold_hours):
    deadline = opened_ts + max_hold_hours * 3600
    before = [b for b in bars if float(b.get("time", 0)) < deadline]
    result = scan_bars(pos, before, opened_ts, settings)
    if result[0] is not None:
        return result
    boundary = next((b for b in sorted(bars, key=lambda b: float(b["time"]))
                     if float(b["time"]) >= deadline), None)
    if boundary:
        return float(boundary["open"]), "time", result[2], result[3], float(boundary["time"])
    return result
