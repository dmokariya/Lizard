from __future__ import annotations

# Ordered opportunity funnel. Every scan counts each stage so we can see exactly
# where opportunity is lost and why. Keep this order stable — the UI and tests
# rely on it, and the order is the narrative from market data to a closed trade.
KEYS: tuple[str, ...] = (
    "universe_raw",
    "universe_operational",
    "universe_above_turnover",
    "universe",
    "valid_data",
    "strategy_evaluations",
    "signals",
    "no_signal",
    "evaluation_error",
    "regime_rejected",
    "cooldown_rejected",
    "cost_rejected",
    "edge_cost_rejected",
    "edge_cost_probe",
    "go_live_blocked",
    "risk_rejected",
    "preflight_rejected",
    "symbol_conflict",
    "not_selected",
    "capacity_rejected",
    "duplicate_rejected",
    "exploration_rejected",
    "eligible",
    "intents",
    "submitted",
    "acknowledged",
    "filled",
    "rejected",
    "submission_uncertain",
    "unknown_pending",
    "closed",
)

# Current gauges, not lifetime counters. Merging them would add the same open
# orders once per pass and inflate a "lifetime" number without meaning.
GAUGES: frozenset[str] = frozenset({"unknown_pending"})


def empty() -> dict[str, int]:
    return {k: 0 for k in KEYS}


def bump(counts: dict[str, int], key: str, n: int = 1) -> None:
    counts[key] = counts.get(key, 0) + n


def merge(total: dict[str, int], counts: dict[str, int],
          include_gauges: bool = False) -> dict[str, int]:
    for k in KEYS:
        if k in GAUGES and not include_gauges:
            continue
        total[k] = total.get(k, 0) + int(counts.get(k, 0) or 0)
    return total
