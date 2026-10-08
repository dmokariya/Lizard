from __future__ import annotations

import uuid

# Explicit trade lifecycle. Every position/order moves through these states and
# every transition is journaled so a restart, crash or reconnect can tell what
# happened without guessing.
#
#   INTENT -> SUBMITTED -> ACKNOWLEDGED -> FILLED -> OPEN
#                                              \-> EXIT_SUBMITTED -> CLOSED
#   SUBMITTED/ACKNOWLEDGED -> REJECTED
#   any in-flight state -> UNKNOWN (lost contact; reconcile before acting)
INTENT = "INTENT"
SUBMITTED = "SUBMITTED"
ACKNOWLEDGED = "ACKNOWLEDGED"
FILLED = "FILLED"
OPEN = "OPEN"
EXIT_SUBMITTED = "EXIT_SUBMITTED"
CLOSED = "CLOSED"
REJECTED = "REJECTED"
UNKNOWN = "UNKNOWN"

# Order intentional held positions from intent to open.
ENTRY_STATES = (INTENT, SUBMITTED, ACKNOWLEDGED, FILLED, OPEN)
# A position is live (managed for exits) only once its entry is confirmed.
LIVE_STATES = (FILLED, OPEN)
# Orders not yet confirmed as filled (or that lost contact) are still in flight.
PENDING_STATES = (INTENT, SUBMITTED, ACKNOWLEDGED, EXIT_SUBMITTED, UNKNOWN)
# No further transitions are expected.
TERMINAL_STATES = (CLOSED, REJECTED)

_ALL = (INTENT, SUBMITTED, ACKNOWLEDGED, FILLED, OPEN,
        EXIT_SUBMITTED, CLOSED, REJECTED, UNKNOWN)

# Allowed forward transitions. UNKNOWN can resolve to any in-flight or
# acknowledged outcome; nothing may leave a terminal state.
_TRANSITIONS: dict[str, set[str]] = {
    INTENT: {SUBMITTED, REJECTED, UNKNOWN},
    SUBMITTED: {ACKNOWLEDGED, FILLED, REJECTED, UNKNOWN},
    ACKNOWLEDGED: {FILLED, REJECTED, UNKNOWN},
    FILLED: {OPEN, EXIT_SUBMITTED},
    OPEN: {EXIT_SUBMITTED, UNKNOWN},
    EXIT_SUBMITTED: {CLOSED, UNKNOWN},
    UNKNOWN: {SUBMITTED, ACKNOWLEDGED, FILLED, OPEN, EXIT_SUBMITTED, CLOSED, REJECTED},
    CLOSED: set(),
    REJECTED: set(),
}


def can_transition(src: str, dst: str) -> bool:
    return dst in _TRANSITIONS.get(src, set())


class LifecycleError(ValueError):
    pass


def check_transition(src: str, dst: str) -> None:
    if dst not in _ALL:
        raise LifecycleError(f"unknown lifecycle state: {dst}")
    if not can_transition(src, dst):
        raise LifecycleError(f"illegal transition {src} -> {dst}")


def is_live(state: str) -> bool:
    return state in LIVE_STATES


def reserves_exposure(state: str) -> bool:
    return state not in TERMINAL_STATES


def is_terminal(state: str) -> bool:
    return state in TERMINAL_STATES


def new_client_id(prefix: str = "lz") -> str:
    """Unique, restart-safe idempotency key. Delta caps client_order_id at 32
    chars, so keep prefix + 20 hex chars."""
    return f"{prefix}{uuid.uuid4().hex[:20]}"
