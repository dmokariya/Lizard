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

# Human labels for the dashboard.
LABELS: dict[str, str] = {
    "universe_raw": "Tickers seen",
    "universe_operational": "Operational perps",
    "universe_above_turnover": "Above turnover floor",
    "universe": "Universe",
    "valid_data": "Valid data",
    "strategy_evaluations": "Strategy evaluations",
    "signals": "Signals",
    "no_signal": "No signal",
    "evaluation_error": "Strategy raised an error",
    "regime_rejected": "Regime rejected",
    "cooldown_rejected": "Cooldown rejected",
    "cost_rejected": "Cost rejected",
    "edge_cost_rejected": "Edge below cost",
    "edge_cost_probe": "Edge gate re-probe",
    "go_live_blocked": "Live entries blocked by go-live gate",
    "risk_rejected": "Risk rejected",
    "preflight_rejected": "Live preflight blocked",
    "symbol_conflict": "Symbol already held",
    "not_selected": "Lost selection to another strategy",
    "capacity_rejected": "Capacity/leverage rejected",
    "duplicate_rejected": "Duplicate idempotency",
    "exploration_rejected": "Exploration on live disabled",
    "eligible": "Eligible",
    "intents": "Intents",
    "submitted": "Submitted",
    "acknowledged": "Acknowledged",
    "filled": "Filled",
    "rejected": "Broker rejected",
    "submission_uncertain": "Submission uncertain",
    "unknown_pending": "Unknown/pending",
    "closed": "Closed",
}


def empty() -> dict[str, int]:
    return {k: 0 for k in KEYS}


def bump(counts: dict[str, int], key: str, n: int = 1) -> None:
    counts[key] = counts.get(key, 0) + n


def merge(total: dict[str, int], counts: dict[str, int]) -> dict[str, int]:
    for k in KEYS:
        total[k] = total.get(k, 0) + int(counts.get(k, 0) or 0)
    return total
