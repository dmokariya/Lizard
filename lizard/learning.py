from __future__ import annotations

from datetime import datetime, timezone

from .config import Settings, settings_fingerprint


def _stale_days(last_at: str | None, now: datetime | None = None) -> float | None:
    """Age in days of the latest evidence, or None when it is unknown."""
    if not last_at:
        return None
    try:
        stamp = datetime.fromisoformat(str(last_at).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return max(0.0, ((now or datetime.now(timezone.utc)) - stamp).total_seconds() / 86400.0)


def assess(stats: dict | None, settings: Settings, now: datetime | None = None) -> dict:
    """Evidence-based assessment of a strategy: state + risk weight + reason.

    A strategy is only promoted or demoted once it has taken at least
    `min_sample_size` trades spread across `promotion_days` consecutive calendar
    days. Until then it stays in `learning` and keeps trading at reduced risk.
    The streak is the *current* trailing streak, and evidence older than
    `promotion_days` is treated as stale rather than promotion-grade.
    """
    s = stats or {}
    trades = s.get("trades", 0)
    active_days = s.get("consecutive_days", 0)
    span_days = s.get("span_days", 0.0)
    expectancy = s.get("expectancy", 0.0)
    profit_factor = s.get("profit_factor", 0.0)
    avg_capture = s.get("avg_capture", 0.0)
    r_trades = int(s.get("r_trades") or 0)
    avg_r = s.get("avg_r")
    r_profit_factor = s.get("r_profit_factor")
    avg_return_pct = s.get("avg_return_pct")
    roi_profit_factor = s.get("roi_profit_factor")
    stale = _stale_days(s.get("last_at"), now)

    base = {
        "trades": trades,
        "active_days": active_days,
        "span_days": round(span_days, 2),
        "expectancy": expectancy,
        "profit_factor": profit_factor,
        "r_trades": r_trades,
        "avg_r": avg_r,
        "r_profit_factor": r_profit_factor,
        "avg_return_pct": avg_return_pct,
        "roi_profit_factor": roi_profit_factor,
        "avg_capture": avg_capture,
        "required_trades": settings.min_sample_size,
        "required_days": settings.promotion_days,
        "last_at": s.get("last_at"),
        "stale_days": None if stale is None else round(stale, 2),
    }

    # Until a strategy has a full sample it keeps trading at the learning
    # weight; capture and expectancy are only judged once there is real
    # evidence (min_sample_size trades across promotion_days days).
    if (trades < settings.min_sample_size or active_days < settings.promotion_days
            or span_days < settings.promotion_days - 1
            or (stale is not None and stale > settings.promotion_days)):
        reason = (
            f"learning: {trades}/{settings.min_sample_size} trades, "
            f"{active_days}/{settings.promotion_days} days"
        )
        if stale is not None and stale > settings.promotion_days:
            reason += f" (stale: last trade {stale:.1f}d ago)"
        return {**base, "state": "learning", "weight": settings.learning_weight, "reason": reason}

    # Full sample gathered: a strategy that keeps little of its favourable
    # moves (capture < 0.30) is bleeding edge into costs, so withhold capital.
    if avg_capture < 0.30:
        return {**base, "state": "probation", "weight": settings.explore_weight,
                "reason": f"probation: capture {avg_capture:.2f} < 0.30, sampling @ {settings.explore_weight}"}

    roi_txt = f"{avg_return_pct:+.2f}%" if avg_return_pct is not None else "n/a"
    basis = str(getattr(settings, "promotion_basis", "r") or "r").lower()
    if basis not in ("r", "roi", "dollar"):
        basis = "r"

    # Once R-stamped trades exist, wait for the full R sample before judging
    # the strategy. This avoids promoting on legacy dollars and then demoting
    # as soon as the risk-normalized sample takes over.
    if basis == "r" and 0 < r_trades < settings.min_sample_size:
        base.update({"metric_basis": "r", "metric_ok": False})
        reason = (f"learning: R sample {r_trades}/{settings.min_sample_size}; "
                  f"ROI {roi_txt}, exp {expectancy:+.2f}, capture {avg_capture:.2f}")
        return {**base, "state": "learning", "weight": settings.learning_weight, "reason": reason}

    metric_basis = basis
    metric_ok = False
    metric_label = ""
    metric_pf = profit_factor

    if basis == "r" and r_trades >= settings.min_sample_size and avg_r is not None:
        # Risk-normalized is primary: one R of edge is the same regardless of
        # notional, stop width or the learning weight the trade happened under.
        # Dollar expectancy stays a portfolio guard so a high-R/low-notional
        # strategy cannot be promoted while it still loses money.
        metric_pf = r_profit_factor if r_profit_factor is not None else 0.0
        metric_ok = (avg_r > settings.promote_r_expectancy
                     and metric_pf > settings.promote_profit_factor
                     and expectancy > settings.promote_expectancy)
        metric_label = f"R {avg_r:+.2f} (n={r_trades})"
    elif basis == "roi" and avg_return_pct is not None:
        metric_pf = roi_profit_factor if roi_profit_factor is not None else 0.0
        metric_ok = (avg_return_pct > settings.promote_roi_pct
                     and metric_pf > settings.promote_profit_factor)
        metric_label = f"ROI {avg_return_pct:+.2f}%"
    else:
        # No R-stamped trades yet (legacy rows) or dollar basis explicitly
        # selected: preserve the old dollar gate rather than resetting history.
        metric_basis = "dollar"
        metric_ok = (expectancy > settings.promote_expectancy
                     and profit_factor > settings.promote_profit_factor)
        metric_label = (f"exp {expectancy:+.2f}"
                        + (" (R unavailable)" if basis == "r" else ""))

    base.update({"metric_basis": metric_basis, "metric_ok": metric_ok,
                 "metric_pf": metric_pf})
    if metric_ok:
        reason = (f"active: {metric_label}, ROI {roi_txt}, "
                  f"PF {metric_pf:.2f}, capture {avg_capture:.2f}")
        return {**base, "state": "active", "weight": 1.0, "reason": reason}

    # No edge after the full sample: demote to probation, but keep sampling at a
    # small exploration weight so it can recover.
    if metric_basis == "r":
        if avg_r is None or avg_r <= settings.promote_r_expectancy:
            reason = (f"probation: {metric_label}, R not > "
                      f"{settings.promote_r_expectancy:+.2f}, ROI {roi_txt}, "
                      f"capture {avg_capture:.2f}, sampling @ {settings.explore_weight}")
        elif expectancy <= settings.promote_expectancy:
            reason = (f"probation: {metric_label}, exp {expectancy:+.2f} not > "
                      f"{settings.promote_expectancy:+.2f}, capture {avg_capture:.2f}, "
                      f"sampling @ {settings.explore_weight}")
        else:
            reason = (f"probation: {metric_label}, PF {metric_pf:.2f} not > "
                      f"{settings.promote_profit_factor}, capture {avg_capture:.2f}, "
                      f"sampling @ {settings.explore_weight}")
    elif metric_basis == "roi":
        if avg_return_pct is None or avg_return_pct <= settings.promote_roi_pct:
            reason = (f"probation: ROI {roi_txt} not > "
                      f"{settings.promote_roi_pct:+.2f}%, capture {avg_capture:.2f}, "
                      f"sampling @ {settings.explore_weight}")
        else:
            reason = (f"probation: ROI PF {metric_pf:.2f} not > "
                      f"{settings.promote_profit_factor}, capture {avg_capture:.2f}, "
                      f"sampling @ {settings.explore_weight}")
    elif profit_factor > settings.promote_profit_factor and expectancy <= settings.promote_expectancy:
        reason = (f"probation: {metric_label}, expectancy {expectancy:+.2f} not > 0, "
                  f"capture {avg_capture:.2f}, sampling @ {settings.explore_weight}")
    else:
        reason = (f"probation: {metric_label}, PF {profit_factor:.2f} not > "
                  f"{settings.promote_profit_factor}, capture {avg_capture:.2f}, "
                  f"sampling @ {settings.explore_weight}")
    return {**base, "state": "probation", "weight": settings.explore_weight, "reason": reason}


def has_sample(stats: dict | None, settings: Settings, now: datetime | None = None) -> bool:
    """True when a stats bucket meets the full promotion sample gate."""
    s = stats or {}
    stale = _stale_days(s.get("last_at"), now)
    return (s.get("trades", 0) >= settings.min_sample_size
            and s.get("consecutive_days", 0) >= settings.promotion_days
            and s.get("span_days", 0.0) >= settings.promotion_days - 1
            and (stale is None or stale <= settings.promotion_days))


def plan(strategy_names: list[str], regime_stats: dict[tuple[str, str], dict],
         settings: Settings, regime: str,
         now: datetime | None = None) -> dict[str, dict]:
    """Assess each strategy using only evidence from the current regime."""
    out: dict[str, dict] = {}
    for name in strategy_names:
        pair = regime_stats.get((name, regime))
        if has_sample(pair, settings, now):
            out[name] = assess(pair, settings, now)
            continue
        if pair:
            out[name] = assess(pair, settings, now)   # partial regime sample -> learning
        else:
            out[name] = {
                "trades": 0, "required_trades": settings.min_sample_size,
                "required_days": settings.promotion_days,
                "state": "learning", "weight": settings.learning_weight,
                "reason": f"learning: no data in {regime} regime",
            }
    return out


def timeframe_multipliers(tf_stats: dict[tuple[str, str], dict],
                          settings: Settings) -> dict[tuple[str, str], float]:
    """Risk multiplier per (strategy, timeframe), derived from its own settled
    evidence.

    Splitting the *promotion* gate across every timeframe would starve each
    bucket (``min_sample_size`` trades over ``promotion_days`` days), so the
    strategy-level gate still governs. This is a lighter, reversible overlay: a
    timeframe that has produced an adequate trade sample over ``tf_throttle_days``
    days and is net-losing is throttled to the exploration weight (a low-capture
    bucket is throttled only once it has the full ``promotion_days`` sample, so a
    structurally low-capture-but-profitable bucket is not cut on thin data). A
    timeframe with no (or thin) evidence stays at 1.0, and a weak timeframe never
    benches the strategy across the others. The engine also *skips* throttled
    timeframes during signal selection, so a healthier bar size is chosen instead
    of the losing one.
    """
    need_days = min(settings.tf_throttle_days, settings.promotion_days)
    out: dict[tuple[str, str], float] = {}
    for key, st in tf_stats.items():
        if st.get("trades", 0) < settings.min_sample_size:
            continue
        if st.get("consecutive_days", 0) < need_days:
            continue
        if st.get("expectancy", 0.0) <= 0.0:
            # A bar size that is net-losing on an adequate short sample is cut
            # immediately — this is the reversible throttle that stops a bleeding
            # timeframe (e.g. 5m) from monopolising selection.
            out[key] = settings.explore_weight
            continue
        # Low capture is only judged on the full promotion sample, so a
        # structurally low-capture-but-profitable bucket (e.g. a carry trade that
        # holds to horizon) is not throttled on thin data.
        if has_sample(st, settings) and st.get("avg_capture", 0.0) < 0.30:
            out[key] = settings.explore_weight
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
    out = {"atr_stop_mult": round(atr, 3)}
    # Trailing is off by default because a 1R target + 2.5R trigger is
    # unreachable and a sub-target trigger clips winners. The tuner must not
    # silently re-enable a policy the operator disabled: only tune trail values
    # when both are already enabled.
    if settings.trail_trigger_r > 0 and settings.trail_distance_r > 0:
        trigger = min(max(settings.trail_trigger_r * shape, 1.0), 4.0)
        distance = min(max(settings.trail_distance_r * shape, 0.5), 3.0)
        out["trail_trigger_r"] = round(trigger, 3)
        out["trail_distance_r"] = round(distance, 3)
    return out


def apply_backtest_prior(allocations: dict[str, dict], backtest: dict | None, settings: Settings) -> dict[str, dict]:
    """Bias the learning weight of still-unproven strategies with backtest evidence.

    Only scales risk while a strategy is still `learning`; it never promotes or
    benches on its own — the live sample gate still makes that decision.
    """
    if not backtest:
        return allocations
    if settings.live_trading or settings.fill_mode == "maker" or backtest.get("model_version") != "execution_v2":
        return allocations
    # Evidence recorded under different settings is not evidence for this book.
    expected = settings_fingerprint(settings)
    if backtest.get("settings_fingerprint") != expected:
        return allocations
    bt_strategies = backtest.get("taker") or (backtest.get("strategies") if backtest.get("fill_mode") == "taker" else {}) or {}
    for name, alloc in allocations.items():
        if alloc["state"] != "learning":
            continue
        bt = bt_strategies.get(name) or {}
        if bt.get("trades", 0) < settings.min_sample_size:
            continue
        pf = bt.get("profit_factor", 0.0)
        cap = bt.get("avg_capture", 0.0)
        if pf >= settings.promote_profit_factor and cap > 0.0:
            alloc["weight"] = settings.learning_weight
            alloc["reason"] += f" · bt prior PF {pf:.2f}"
        elif pf < 1.0:
            alloc["weight"] = settings.explore_weight
            alloc["reason"] += f" · bt prior PF {pf:.2f}"
    return allocations
