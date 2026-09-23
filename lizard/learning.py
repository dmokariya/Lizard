from __future__ import annotations

from .config import Settings


def assess(stats: dict | None, settings: Settings) -> dict:
    """Evidence-based assessment of a strategy: state + risk weight + reason."""
    s = stats or {}
    trades = s.get("trades", 0)
    expectancy = s.get("expectancy", 0.0)
    profit_factor = s.get("profit_factor", 0.0)

    if trades < settings.min_sample_size:
        reason = f"learning: {trades}/{settings.min_sample_size} trades"
        return {"state": "learning", "weight": 0.25, "trades": trades, "expectancy": expectancy, "profit_factor": profit_factor, "reason": reason}
    if expectancy > settings.promote_expectancy and profit_factor > settings.promote_profit_factor:
        reason = f"active: expectancy {expectancy:+.2f}, PF {profit_factor:.2f}"
        return {"state": "active", "weight": 1.0, "trades": trades, "expectancy": expectancy, "profit_factor": profit_factor, "reason": reason}
    # No edge: bench it, but keep sampling at a small exploration weight so it
    # can recover instead of freezing forever on an early bad sample.
    if profit_factor > settings.promote_profit_factor and expectancy <= settings.promote_expectancy:
        reason = f"probation: expectancy {expectancy:+.2f} not > 0, sampling @ {settings.explore_weight}"
    else:
        reason = f"probation: PF {profit_factor:.2f} not > {settings.promote_profit_factor}, sampling @ {settings.explore_weight}"
    return {"state": "probation", "weight": settings.explore_weight, "trades": trades, "expectancy": expectancy, "profit_factor": profit_factor, "reason": reason}


def plan(strategy_names: list[str], stats: dict[str, dict], settings: Settings) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for name in strategy_names:
        out[name] = assess(stats.get(name), settings)
    return out
