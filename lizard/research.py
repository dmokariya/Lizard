"""Crypto dislocation research: independent evidence families, a contextual
candidate dataset, conditional expectancy tables and an evidence state machine.

Nothing here decides individual trades. It measures whether combinations of
independent evidence carry positive net expectancy after costs, and it produces
a bounded allocation cap the engine may apply inside its existing risk limits.
"""

from __future__ import annotations

import json
import math

from .config import Settings

# ---- evidence families ---------------------------------------------------
#
# Every strategy is assigned to exactly one family so that indicators which are
# merely transformations of the same price series (EMA/RSI/Supertrend/momentum)
# cannot masquerade as independent confirmations.

FAMILIES: tuple[str, ...] = (
    "price", "relative", "positioning", "microstructure", "liquidity", "volume", "volatility",
)

FAMILY_LABELS: dict[str, str] = {
    "price": "Price / trend",
    "relative": "Cross-sectional relative",
    "positioning": "Funding / positioning",
    "microstructure": "Order book / microstructure",
    "liquidity": "Liquidity sweep",
    "volume": "Volume / liquidity structure",
    "volatility": "Volatility / regime",
    "baseline": "Random baseline",
}

FAMILY_BY_STRATEGY: dict[str, str] = {
    "MomentumRider": "price",
    "GoldenCross": "price",
    "BreakoutBlitz": "price",
    "ReversionReaper": "price",
    "RSISwing": "price",
    "TrendTrail": "price",
    "AnchoredVWAP": "price",
    "SqueezePlay": "volatility",
    "VolumeVortex": "volume",
    "VolumeProfile": "volume",
    "LiquiditySweep": "liquidity",
    "CrossSection": "relative",
    "FundingCarry": "positioning",
    "FundingFarmer": "positioning",
    "OrderFlow": "microstructure",
    "RandomScout": "baseline",
}

# How a strategy reads its own family: momentum strategies ride the signal,
# mean-reversion strategies fade it. This decides whether an independent
# directional family signal confirms or contradicts the candidate.
DISPOSITION_BY_STRATEGY: dict[str, str] = {
    "MomentumRider": "momentum",
    "GoldenCross": "momentum",
    "BreakoutBlitz": "momentum",
    "TrendTrail": "momentum",
    "AnchoredVWAP": "momentum",
    "SqueezePlay": "momentum",
    "VolumeVortex": "momentum",
    "OrderFlow": "momentum",
    "ReversionReaper": "mean_reversion",
    "RSISwing": "mean_reversion",
    "LiquiditySweep": "mean_reversion",
    "VolumeProfile": "mean_reversion",
    "CrossSection": "mean_reversion",
    "FundingCarry": "mean_reversion",
    "FundingFarmer": "mean_reversion",
}

# Families whose directional signal is always read as "price should go this way"
# regardless of the strategy's disposition (they encode a reversal directly).
REVERSAL_FAMILIES = {"positioning", "liquidity"}

def family_of(strategy: str) -> str:
    return FAMILY_BY_STRATEGY.get(strategy, "price")


def disposition_of(strategy: str) -> str:
    return DISPOSITION_BY_STRATEGY.get(strategy, "momentum")


def _sign(value: float | None, hi: float, lo: float | None = None) -> int:
    if value is None or not math.isfinite(value):
        return 0
    lo = -hi if lo is None else lo
    if value >= hi:
        return 1
    if value <= lo:
        return -1
    return 0


def candidate_context(features: dict, side: str, strategy: str) -> dict:
    """Independent-evidence context for one candidate.

    Counts distinct evidence *families* (never individual indicators) whose
    directional read agrees with the candidate. `families_aligned` is the honest
    agreement count; `families_present` is how many independent families carried
    any information at decision time.
    """
    direction = 1 if side == "long" else -1
    disp = disposition_of(strategy)
    aligned: list[str] = []
    present: list[str] = []

    def note(family: str, sign: int):
        if sign == 0:
            return
        present.append(family)
        if family in REVERSAL_FAMILIES:
            if sign == direction:
                aligned.append(family)
        elif (disp == "momentum" and sign == direction) or (disp == "mean_reversion" and sign == -direction):
            aligned.append(family)

    note("relative", _sign(features.get("rel_rank"), 0.67, 0.33))
    note("price", _sign(features.get("trend_sign"), 0.5, -0.5))
    note("microstructure", _sign(features.get("ob_imbalance"), 0.5, -0.5))
    note("positioning", -_sign(features.get("funding_z"), 1.5, -1.5))
    note("liquidity", _sign(features.get("sweep_state"), 0.5, -0.5))
    note("volume", _sign(features.get("vol_dir"), 0.5, -0.5))

    atr_pct = features.get("atr_pct")
    if atr_pct is not None and math.isfinite(atr_pct) and atr_pct > 0:
        present.append("volatility")

    unique_aligned = [f for f in FAMILIES if f in aligned]
    unique_present = [f for f in FAMILIES if f in present]
    mr = sum(1 for f in ("positioning", "liquidity", "relative") if f in unique_aligned)
    cont = sum(1 for f in ("relative", "microstructure", "volume", "price") if f in unique_aligned)
    return {
        "families_aligned": len(unique_aligned),
        "families_present": len(unique_present),
        "families": unique_aligned,
        "mr_dislocation": mr,
        "cont_dislocation": cont,
    }


# ---- expectancy statistics ----------------------------------------------

def _finite(value) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def summarize(rows: list[dict], value_key: str = "hyp_net") -> dict:
    """Net-expectancy statistics over equally-weighted fractional outcomes."""
    vals: list[float] = []
    for r in rows:
        v = _finite(r.get(value_key))
        if v is not None:
            vals.append(v)
    n = len(vals)
    if n == 0:
        return {"n": 0, "expectancy": 0.0, "profit_factor": 0.0, "win_rate": 0.0,
                "avg_win": 0.0, "avg_loss": 0.0, "gross_win": 0.0, "gross_loss": 0.0,
                "max_drawdown": 0.0, "avg_cost": 0.0, "avg_mfe": 0.0, "avg_mae": 0.0,
                "active_days": 0}
    wins = [v for v in vals if v > 0]
    losses = [v for v in vals if v <= 0]
    gross_win = sum(wins)
    gross_loss = sum(losses)
    equity = 1.0
    peak = 1.0
    max_dd = 0.0
    for v in vals:
        equity *= max(0.0, 1.0 + v)
        peak = max(peak, equity)
        if peak > 0:
            max_dd = max(max_dd, 1.0 - equity / peak)
    days = set()
    for r in rows:
        day = r.get("active_day") or (str(r.get("at") or "")[:10])
        if day:
            days.add(str(day))
    mfe = [_finite(r.get("mfe_pct")) for r in rows]
    mae = [_finite(r.get("mae_pct")) for r in rows]
    cost = [_finite(r.get("cost_frac")) for r in rows]

    def _avg(values: list[float | None]) -> float:
        xs = [v for v in values if v is not None]
        return sum(xs) / len(xs) if xs else 0.0

    return {
        "n": n,
        "expectancy": (gross_win + gross_loss) / n,
        "profit_factor": (gross_win / abs(gross_loss)) if gross_loss < 0 else float("inf"),
        "win_rate": len(wins) / n,
        "avg_win": (gross_win / len(wins)) if wins else 0.0,
        "avg_loss": (gross_loss / len(losses)) if losses else 0.0,
        "gross_win": gross_win,
        "gross_loss": gross_loss,
        "max_drawdown": max_dd,
        "avg_cost": _avg(cost),
        "avg_mfe": _avg(mfe),
        "avg_mae": _avg(mae),
        "active_days": len(days),
    }


def _mean(vals: list[float]) -> float:
    return sum(vals) / len(vals) if vals else 0.0


def _split(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    ordered = [r for r in rows if _finite(r.get("hyp_net")) is not None]
    if len(ordered) < 4:
        return ordered, []
    cut = max(1, int(len(ordered) * 0.6))
    return ordered[:cut], ordered[cut:]


def _stability(rows: list[dict], periods: int = 3) -> float:
    ordered = [r for r in rows if _finite(r.get("hyp_net")) is not None]
    if len(ordered) < periods:
        return 0.0
    size = len(ordered) // periods
    if size < 1:
        return 0.0
    positive = 0
    for i in range(periods):
        chunk = ordered[i * size:(i + 1) * size] if i < periods - 1 else ordered[i * size:]
        if _mean([_finite(r.get("hyp_net")) or 0.0 for r in chunk]) > 0:
            positive += 1
    return positive / periods


def _stress(rows: list[dict], extra_bps: float) -> float:
    extra = extra_bps / 10_000.0
    vals = []
    for r in rows:
        v = _finite(r.get("hyp_net"))
        if v is not None:
            vals.append(v - extra)
    return _mean(vals)


# ---- evidence state machine ----------------------------------------------

STATE_ORDER = ("UNPROVEN", "PROMISING", "VALIDATING", "EDGE", "DEGRADED", "REJECTED")


def edge_cap(state: str, settings: Settings) -> float:
    """Bounded allocation cap for a state. Never above the account's normal
    maximum weight of 1.0, so it can only scale risk down or toward the plan."""
    return {
        "UNPROVEN": settings.edge_weight_unproven,
        "PROMISING": settings.edge_weight_promising,
        "VALIDATING": settings.edge_weight_validating,
        "EDGE": settings.edge_weight_edge,
        "DEGRADED": settings.edge_weight_degraded,
        "REJECTED": settings.edge_weight_rejected,
    }.get(state, settings.edge_weight_unproven)


def classify(name: str, forward_rows: list[dict], realized: dict | None,
             settings: Settings, prior_state: str | None = None) -> dict:
    """Evidence-based classification for one strategy's forward candidate sample.

    Requires a real sample (both trades/resolutions and active days) before any
    promotion. OOS is a chronological hold-out, never the same rows used to
    choose the effect; robustness applies an extra slippage stress. Win rate is
    reported for information only and never drives the state.
    """
    stats = summarize(forward_rows)
    n = stats["n"]
    days = stats["active_days"]
    exp = stats["expectancy"]
    pf = stats["profit_factor"]
    s = settings

    _, test = _split(forward_rows)
    oos = summarize(test)
    oos_exp = oos["expectancy"] if test else 0.0
    oos_pf = oos["profit_factor"] if test else 0.0
    stability = _stability(forward_rows)
    stressed = _stress(forward_rows, s.edge_slippage_stress_bps)
    # `return_expectancy` is the fractional net return per trade, the same unit
    # as the forward `expectancy`. Older/synthetic callers that only supply a
    # fractional `expectancy` keep working; a dollar/trade value must never be
    # compared against a fraction.
    realized = realized or {}
    realized_exp = realized.get("return_expectancy")
    if realized_exp is None:
        realized_exp = realized.get("expectancy", 0.0)
    adequate = n >= s.edge_min_sample and days >= s.edge_min_days

    base = {
        "data_adequate": adequate,
        "strategy": name,
        "family": family_of(name),
        "disposition": disposition_of(name),
        "samples": n,
        "active_days": days,
        "expectancy": round(exp, 6),
        "profit_factor": None if pf == float("inf") else round(pf, 3),
        "win_rate": round(stats["win_rate"], 3),
        "avg_win": round(stats["avg_win"], 6),
        "avg_loss": round(stats["avg_loss"], 6),
        "max_drawdown": round(stats["max_drawdown"], 4),
        "avg_cost": round(stats["avg_cost"], 6),
        "avg_mfe": round(stats["avg_mfe"], 6),
        "avg_mae": round(stats["avg_mae"], 6),
        "oos_expectancy": round(oos_exp, 6),
        "oos_profit_factor": None if oos_pf == float("inf") else round(oos_pf, 3),
        "oos_samples": oos["n"],
        "stability": round(stability, 3),
        "stressed_expectancy": round(stressed, 6),
        "realized_expectancy": round(realized_exp, 6),
        "realized_expectancy_usd": round(realized.get("expectancy", 0.0), 4),
        "realized_trades": realized.get("trades", 0),
    }

    if n < s.edge_min_sample or days < s.edge_min_days:
        return {**base, "state": "UNPROVEN", "reason":
                f"unproven: {n}/{s.edge_min_sample} forward samples, {days}/{s.edge_min_days} active days"}

    if prior_state in ("EDGE", "VALIDATING") and (oos_exp <= 0 or exp <= 0 or (pf != float("inf") and pf < 1.0)):
        return {**base, "state": "DEGRADED", "reason":
                f"degraded: was {prior_state}, recent OOS {oos_exp:+.4f} / PF {base['profit_factor']}"}

    if exp <= 0 and (pf == float("inf") or pf < 1.0):
        return {**base, "state": "REJECTED", "reason":
                f"rejected: expectancy {exp:+.4f}, PF {base['profit_factor']} on {n} samples"}

    edge_ready = (exp > 0 and pf != float("inf") and pf >= s.edge_pf_edge and oos_exp > 0
                  and stability >= 0.66 and stressed > 0 and realized_exp >= 0)
    validating = exp > 0 and pf != float("inf") and pf >= s.edge_pf_validating and oos_exp > 0
    promising = exp > 0 and (pf == float("inf") or pf >= s.edge_pf_promising)

    if edge_ready:
        return {**base, "state": "EDGE", "reason":
                f"edge: exp {exp:+.4f}, PF {base['profit_factor']}, OOS {oos_exp:+.4f}, "
                f"stability {stability:.2f}, stressed {stressed:+.4f}"}
    if validating:
        return {**base, "state": "VALIDATING", "reason":
                f"validating: exp {exp:+.4f}, PF {base['profit_factor']}, OOS {oos_exp:+.4f}, "
                f"stability {stability:.2f} (needs span/robustness)"}
    if promising:
        return {**base, "state": "PROMISING", "reason":
                f"promising: exp {exp:+.4f}, PF {base['profit_factor']}, OOS {oos_exp:+.4f} not yet confirmed"}
    return {**base, "state": "UNPROVEN", "reason":
            f"unproven: exp {exp:+.4f} but PF {base['profit_factor']} below {s.edge_pf_promising}"}


# ---- bucketization / conditional expectancy -------------------------------

def _rel_bucket(rank: float | None) -> str:
    if rank is None or not math.isfinite(rank):
        return "mid"
    if rank <= 0.33:
        return "weak"
    if rank >= 0.67:
        return "strong"
    return "mid"


def _trio(value: float | None, lo: float, hi: float, labels: tuple[str, str, str]) -> str:
    if value is None or not math.isfinite(value):
        return labels[1]
    if value <= lo:
        return labels[0]
    if value >= hi:
        return labels[2]
    return labels[1]


def _agreement_bucket(count) -> str:
    try:
        c = int(count)
    except (TypeError, ValueError):
        return "0"
    return "3+" if c >= 3 else str(max(0, c))


def _imbalance_bucket(value: float | None) -> str:
    if value is None or not math.isfinite(value):
        return "flat"
    if value >= 0.5:
        return "bid"
    if value <= -0.5:
        return "ask"
    return "flat"


def context_buckets(row: dict) -> dict[str, str]:
    return {
        "regime": row.get("regime") or "neutral",
        "funding": _trio(_finite(row.get("funding_z")), -1.5, 1.5, ("low", "neutral", "high")),
        "relative": _rel_bucket(_finite(row.get("rel_rank"))),
        "volatility": _trio(_finite(row.get("atr_pct")), 0.005, 0.02, ("calm", "normal", "volatile")),
        "liquidity": _trio(_finite(row.get("turnover_usd")), 2e6, 2e7, ("thin", "mid", "deep")),
        "orderflow": _imbalance_bucket(_finite(row.get("ob_imbalance"))),
        "agreement": _agreement_bucket(row.get("families_aligned")),
    }


MIN_BUCKET = 8


def conditional_tables(rows: list[dict], settings: Settings) -> list[dict]:
    """Expectancy per context dimension and bucket, only where the sample is
    large enough to mean anything. Dimensions are collapsed, never crossed,
    to avoid combinatorial overfitting."""
    resolved = [r for r in rows if _finite(r.get("hyp_net")) is not None]
    out: list[dict] = []
    dims = ("strategy", "regime", "funding", "relative", "volatility", "liquidity", "orderflow", "agreement")
    for dim in dims:
        groups: dict[str, list[dict]] = {}
        for r in resolved:
            key = r.get("strategy") if dim == "strategy" else context_buckets(r).get(dim)
            if key is None:
                continue
            groups.setdefault(str(key), []).append(r)
        for key, group in sorted(groups.items()):
            st = summarize(group)
            if st["n"] < max(MIN_BUCKET, settings.edge_min_bucket):
                continue
            out.append({
                "dimension": dim,
                "bucket": key,
                "n": st["n"],
                "expectancy": round(st["expectancy"], 6),
                "profit_factor": None if st["profit_factor"] == float("inf") else round(st["profit_factor"], 3),
                "win_rate": round(st["win_rate"], 3),
                "active_days": st["active_days"],
                "avg_cost": round(st["avg_cost"], 6),
                "max_drawdown": round(st["max_drawdown"], 4),
            })
    out.sort(key=lambda r: (r["expectancy"]), reverse=True)
    return out


def family_lift(rows: list[dict]) -> list[dict]:
    """Does adding an independent family improve forward expectancy? Compares
    candidates where the family agreed with those where it did not."""
    resolved = [r for r in rows if _finite(r.get("hyp_net")) is not None]
    out: list[dict] = []
    for fam in FAMILIES:
        aligned = [r for r in resolved if _family_in(r, fam)]
        other = [r for r in resolved if not _family_in(r, fam)]
        if len(aligned) < MIN_BUCKET or len(other) < MIN_BUCKET:
            continue
        a = summarize(aligned)
        o = summarize(other)
        out.append({
            "family": fam,
            "label": FAMILY_LABELS.get(fam, fam),
            "aligned_n": a["n"],
            "aligned_expectancy": round(a["expectancy"], 6),
            "unaligned_n": o["n"],
            "unaligned_expectancy": round(o["expectancy"], 6),
            "lift": round(a["expectancy"] - o["expectancy"], 6),
        })
    out.sort(key=lambda r: r["lift"], reverse=True)
    return out


def _family_in(row: dict, family: str) -> bool:
    raw = row.get("families")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "[]")
        except (TypeError, ValueError):
            raw = []
    return isinstance(raw, (list, tuple)) and family in raw
