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

    base = {
        "trades": trades,
        "active_days": active_days,
        "span_days": round(span_days, 2),
        "expectancy": expectancy,
        "profit_factor": profit_factor,
        "required_trades": settings.min_sample_size,
        "required_days": settings.promotion_days,
    }

    # Need 10 trades AND activity on 10 distinct days spanning a continuous
    # 10-day window before the strategy earns a promotion/demotion decision.
    if trades < settings.min_sample_size or active_days < settings.promotion_days or span_days < settings.promotion_days - 1:
        reason = (
            f"learning: {trades}/{settings.min_sample_size} trades, "
            f"{active_days}/{settings.promotion_days} days"
        )
        return {**base, "state": "learning", "weight": 0.25, "reason": reason}

    if expectancy > settings.promote_expectancy and profit_factor > settings.promote_profit_factor:
        reason = f"active: expectancy {expectancy:+.2f}, PF {profit_factor:.2f}"
        return {**base, "state": "active", "weight": 1.0, "reason": reason}

    # No edge after the full 10-trade / 10-day sample: demote to probation, but
    # keep sampling at a small exploration weight so it can recover.
    if profit_factor > settings.promote_profit_factor and expectancy <= settings.promote_expectancy:
        reason = f"probation: expectancy {expectancy:+.2f} not > 0, sampling @ {settings.explore_weight}"
    else:
        reason = f"probation: PF {profit_factor:.2f} not > {settings.promote_profit_factor}, sampling @ {settings.explore_weight}"
    return {**base, "state": "probation", "weight": settings.explore_weight, "reason": reason}


def plan(strategy_names: list[str], stats: dict[str, dict], settings: Settings) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for name in strategy_names:
        out[name] = assess(stats.get(name), settings)
    return out
