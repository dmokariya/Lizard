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

    # Until a strategy has a full sample it keeps trading at the learning
    # weight; capture and expectancy are only judged once there is real
    # evidence (min_sample_size trades across promotion_days days).
    if trades < settings.min_sample_size or active_days < settings.promotion_days or span_days < settings.promotion_days - 1:
        reason = (
            f"learning: {trades}/{settings.min_sample_size} trades, "
            f"{active_days}/{settings.promotion_days} days"
        )
        return {**base, "state": "learning", "weight": settings.learning_weight, "reason": reason}

    # Full sample gathered: a strategy that keeps little of its favourable
    # moves (capture < 0.30) is bleeding edge into costs, so withhold capital.
    if avg_capture < 0.30:
        return {**base, "state": "probation", "weight": settings.explore_weight,
                "reason": f"probation: capture {avg_capture:.2f} < 0.30, sampling @ {settings.explore_weight}"}

    if expectancy > settings.promote_expectancy and profit_factor > settings.promote_profit_factor:
        reason = f"active: expectancy {expectancy:+.2f}, PF {profit_factor:.2f}, capture {avg_capture:.2f}"
        return {**base, "state": "active", "weight": 1.0, "reason": reason}

    # No edge after the full sample: demote to probation, but keep sampling at
    # a small exploration weight so it can recover.
    if profit_factor > settings.promote_profit_factor and expectancy <= settings.promote_expectancy:
        reason = f"probation: expectancy {expectancy:+.2f} not > 0, capture {avg_capture:.2f}, sampling @ {settings.explore_weight}"
    else:
        reason = f"probation: PF {profit_factor:.2f} not > {settings.promote_profit_factor}, capture {avg_capture:.2f}, sampling @ {settings.explore_weight}"
    return {**base, "state": "probation", "weight": settings.explore_weight, "reason": reason}


def has_sample(stats: dict | None, settings: Settings) -> bool:
    """True when a stats bucket meets the full promotion sample gate."""
    s = stats or {}
    return (s.get("trades", 0) >= settings.min_sample_size
            and s.get("active_days", 0) >= settings.promotion_days
            and s.get("span_days", 0.0) >= settings.promotion_days - 1)


def plan(strategy_names: list[str], regime_stats: dict[tuple[str, str], dict],
         overall_stats: dict[str, dict], settings: Settings, regime: str) -> dict[str, dict]:
    """Per-strategy allocation from the current regime's evidence.

    A (strategy, regime) pair is assessed on its own evidence when that pair has
    a full sample, so a strategy can be active in one regime and still learning
    in another. When the current regime's sample is thin, fall back to the
    strategy's overall evidence instead of calling it "learning" forever — a
    strategy with a clearly negative overall record gets demoted, and a positive
    one is judged on the evidence that exists. Only when neither bucket has a
    full sample does it stay in `learning`.
    """
    out: dict[str, dict] = {}
    for name in strategy_names:
        pair = regime_stats.get((name, regime))
        if has_sample(pair, settings):
            out[name] = assess(pair, settings)
            continue
        overall = overall_stats.get(name)
        if has_sample(overall, settings):
            alloc = assess(overall, settings)
            alloc["reason"] += f" · overall evidence (thin {regime} sample)"
            out[name] = alloc
            continue
        if pair:
            out[name] = assess(pair, settings)   # partial regime sample -> learning
        else:
            out[name] = {
                "trades": 0, "required_trades": settings.min_sample_size,
                "required_days": settings.promotion_days,
                "state": "learning", "weight": settings.learning_weight,
                "reason": f"learning: no data in {regime} regime",
            }
    return out


def tuned_exits(capture: float, trades: int, span_days: float, expectancy: float,
                profit_factor: float, settings: Settings) -> dict:
    """One adaptation, one sample gate: derive the exit-shape overrides from
    realised capture — but only for a strategy that is actually making money.

    Low capture (net PnL << MFE) means a *profitable* strategy is giving back
    favourable moves, so the ATR stop and trail widen to give winners room; high
    capture tightens them to lock profit sooner. A strategy with non-positive
    expectancy or profit factor is left on the config defaults: widening stops
    on a loser only deepens the loss, so tuning must never engage there. Engages
    only on a robust sample (`tune_min_trades` over `tune_min_span_days`), not
    the handful of trades that satisfy the promotion gate. Everything is clamped
    so adaptation is gradual and reversible; `{}` means "keep the defaults".
    """
    if (trades < settings.tune_min_trades or span_days < settings.tune_min_span_days
            or capture <= 0.0):
        return {}
    if expectancy <= 0.0 or profit_factor <= 1.0:
        return {}
    c = min(max(capture, 0.0), 1.0)
    shape = 1.0 + settings.tune_target_capture - c
    atr = min(max(settings.atr_stop_mult * shape, settings.tune_min_mult), settings.tune_max_mult)
    trigger = min(max(settings.trail_trigger_r * shape, 1.0), 4.0)
    distance = min(max(settings.trail_distance_r * shape, 0.5), 3.0)
    return {
        "atr_stop_mult": round(atr, 3),
        "trail_trigger_r": round(trigger, 3),
        "trail_distance_r": round(distance, 3),
    }


def apply_backtest_prior(allocations: dict[str, dict], backtest: dict | None, settings: Settings) -> dict[str, dict]:
    """Bias the learning weight of still-unproven strategies with backtest evidence.

    Only scales risk while a strategy is still `learning`; it never promotes or
    benches on its own — the live sample gate still makes that decision.
    """
    if not backtest:
        return allocations
    bt_strategies = backtest.get("strategies") or {}
    for name, alloc in allocations.items():
        if alloc["state"] != "learning":
            continue
        bt = bt_strategies.get(name) or {}
        if bt.get("trades", 0) < settings.min_sample_size:
            continue
        pf = bt.get("profit_factor", 0.0)
        cap = bt.get("avg_capture", 0.0)
        if pf >= settings.promote_profit_factor and cap > 0.0:
            alloc["weight"] = min(1.0, round(settings.learning_weight * 2.0, 2))
            alloc["reason"] += f" · bt prior PF {pf:.2f}"
        elif pf < 1.0:
            alloc["weight"] = settings.explore_weight
            alloc["reason"] += f" · bt prior PF {pf:.2f}"
    return allocations
