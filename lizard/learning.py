from __future__ import annotations

from .config import Settings


def assess(stats: dict | None, settings: Settings) -> dict:
    """Evidence-based assessment of a strategy: state + risk weight + reason.

    A strategy is only promoted or demoted once it has taken at least
    `min_sample_size` trades spread across `promotion_days` consecutive calendar
    days. Until then it stays in `learning` and keeps trading at reduced risk.
    """
    s = stats or {}
    trades = s.get("trades", 0)
    active_days = s.get("active_days", 0)
    span_days = s.get("span_days", 0.0)
    expectancy = s.get("expectancy", 0.0)
    profit_factor = s.get("profit_factor", 0.0)
    avg_capture = s.get("avg_capture", 0.0)

    base = {
        "trades": trades,
        "active_days": active_days,
        "span_days": round(span_days, 2),
        "expectancy": expectancy,
        "profit_factor": profit_factor,
        "avg_capture": avg_capture,
        "required_trades": settings.min_sample_size,
        "required_days": settings.promotion_days,
    }

    # A strategy that keeps very little of its favourable moves
    # (capture < 0.30) is bleeding edge into costs: demote it so
    # capital is withheld until it learns to retain profit.
    if avg_capture < 0.30 and trades > 0:
        return {**base, "state": "probation", "weight": settings.explore_weight,
                "reason": f"probation: capture {avg_capture:.2f} < 0.30, sampling @ {settings.explore_weight}"}

    # Need 10 trades AND activity on 10 distinct days spanning a continuous
    # 10-day window before the strategy earns a promotion/demotion decision.
    if trades < settings.min_sample_size or active_days < settings.promotion_days or span_days < settings.promotion_days - 1:
        reason = (
            f"learning: {trades}/{settings.min_sample_size} trades, "
            f"{active_days}/{settings.promotion_days} days"
        )
        return {**base, "state": "learning", "weight": settings.learning_weight, "reason": reason}

    if expectancy > settings.promote_expectancy and profit_factor > settings.promote_profit_factor:
        reason = f"active: expectancy {expectancy:+.2f}, PF {profit_factor:.2f}, capture {avg_capture:.2f}"
        return {**base, "state": "active", "weight": 1.0, "reason": reason}

    # No edge after the full 10-trade / 10-day sample: demote to probation, but
    # keep sampling at a small exploration weight so it can recover.
    if profit_factor > settings.promote_profit_factor and expectancy <= settings.promote_expectancy:
        reason = f"probation: expectancy {expectancy:+.2f} not > 0, capture {avg_capture:.2f}, sampling @ {settings.explore_weight}"
    else:
        reason = f"probation: PF {profit_factor:.2f} not > {settings.promote_profit_factor}, capture {avg_capture:.2f}, sampling @ {settings.explore_weight}"
    return {**base, "state": "probation", "weight": settings.explore_weight, "reason": reason}


def plan(strategy_names: list[str], regime_stats: dict[tuple[str, str], dict],
         settings: Settings, regime: str) -> dict[str, dict]:
    """Per-strategy allocation using the current regime's evidence.

    Each (strategy, regime) pair is assessed independently so a strategy can
    be active in one regime and still learning in another. If no data exists
    for a strategy in the current regime it samples at the exploration weight.
    """
    out: dict[str, dict] = {}
    for name in strategy_names:
        pair = regime_stats.get((name, regime))
        if pair:
            out[name] = assess(pair, settings)
        else:
            out[name] = {
                "trades": 0, "required_trades": settings.min_sample_size,
                "required_days": settings.promotion_days,
                "state": "learning", "weight": settings.learning_weight,
                "reason": f"learning: no data in {regime} regime",
            }
    return out


def tuned_atr_stop_mult(capture: float, trades: int, settings: Settings) -> float:
    """Self-tune the ATR stop multiplier from realised capture.

    Low capture (net PnL << MFE) means the strategy is giving back favourable
    moves, so the stop is widened to give winners room; high capture tightens it
    to lock profit sooner. Only applies once the pair has a full sample, and is
    clamped to `tune_min_mult`/`tune_max_mult` so it adapts gradually.
    """
    if trades < settings.min_sample_size or capture <= 0.0:
        return settings.atr_stop_mult
    c = min(max(capture, 0.0), 1.0)
    new = settings.atr_stop_mult * (1.0 + settings.tune_target_capture - c)
    return min(max(new, settings.tune_min_mult), settings.tune_max_mult)
