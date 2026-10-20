from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from typing import Any

from .config import Settings
from .execution import reserved_notional
from .lifecycle import (
    ACKNOWLEDGED,
    CLOSED,
    EXIT_SUBMITTED,
    INTENT,
    OPEN,
    REJECTED,
    SUBMITTED,
    UNKNOWN,
    is_live,
    new_client_id,
)
from .paper import Fill, Position
from .risk import size_contracts

log = logging.getLogger(__name__)

# Delta order lifecycle strings we treat as terminal/unsuccessful.
_DEAD_ORDER_STATES = {"cancelled", "rejected", "expired"}
# Raised before the request left this process: Delta cannot have acted on it.
_PRE_SEND_CODES = {"not_signed", "local_error", "live_trading_disabled",
                   "use_write", "not_write"}
# HTTP statuses that prove Delta refused the request without acting on it.
_REJECTION_STATUSES = frozenset({400, 401, 402, 403, 404, 405, 409, 410, 415, 422})


def submission_outcome(exc: BaseException) -> str:
    """'rejected' only when Delta's refusal is proven. Everything else — a lost
    connection, a 5xx, a timeout, a 429, a malformed reply — may have left an
    order on the exchange, so it is 'uncertain' and the position must keep
    being owned rather than be discarded as if it never existed."""
    code = str(getattr(exc, "code", "") or "")
    if code in _PRE_SEND_CODES:
        return "rejected"
    status = getattr(exc, "status", None)
    if isinstance(status, int) and status in _REJECTION_STATUSES:
        return "rejected"
    return "uncertain"


def _age_seconds(pos: Position) -> float | None:
    """Seconds since this position last changed state. None when unparseable,
    which callers treat as 'unknown age' rather than 'old enough'."""
    for stamp in (pos.updated_at, pos.opened_at):
        if not stamp:
            continue
        try:
            at = datetime.fromisoformat(stamp)
        except (TypeError, ValueError):
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - at).total_seconds())
    return None


def _first(d: dict, keys: tuple[str, ...]) -> Any:
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None


def _num(d: dict, keys: tuple[str, ...], default: float = 0.0) -> float:
    v = _first(d, keys)
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _extract_id(resp: Any) -> str | None:
    """Order id out of a place-order response, defensively."""
    if isinstance(resp, dict):
        for key in ("id", "order_id"):
            if resp.get(key) is not None:
                return str(resp[key])
        result = resp.get("result")
        if isinstance(result, dict):
            return _extract_id(result)
    if isinstance(resp, list) and resp:
        return _extract_id(resp[0])
    return None


# Entry price may differ from our fill by this fraction before the exchange
# book is treated as holding something other than our position.
_ENTRY_DRIFT_LIMIT = 0.05


def _contradiction(pos: Position, lp: dict) -> str | None:
    """Why the exchange book cannot be trusted as our position, or None when it
    matches what we own. Any size mismatch (including a smaller size) is a
    conflict until confirmed exit fills reconcile it: silently shrinking
    ownership would abandon the remainder. A different side, a different size or
    a wildly different entry price is blocked, never overwritten."""
    raw = lp.get("size")
    if raw is None:
        return "exchange position has no size"
    try:
        size = int(abs(raw))
    except (TypeError, ValueError):
        return f"unreadable exchange size {raw!r}"
    side = lp.get("side")
    if side and side != pos.side:
        return f"exchange holds {side} {size} but Lizard owns {pos.side} {pos.qty}"
    if size == 0:
        return "exchange reports zero size for a held position"
    if size != pos.qty:
        return (f"exchange size {size} differs from the {pos.qty} Lizard owns; "
                "reconcile via confirmed exit fills")
    entry = lp.get("entry_price")
    if entry is not None and pos.entry_price > 0:
        try:
            drift = abs(float(entry) - pos.entry_price) / pos.entry_price
        except (TypeError, ValueError):
            return f"unreadable exchange entry price {entry!r}"
        if drift > _ENTRY_DRIFT_LIMIT:
            return (f"exchange entry {entry} drifts {drift:.0%} from the "
                    f"local fill {pos.entry_price}")
    return None


class LiveBroker:
    """Execution adapter that routes the engine's shared entry/exit decisions to
    Delta's live order endpoints.

    The core strategy, sizing, risk and exit decisions live in the Engine; this
    adapter only translates them into orders and reports the exchange's truth.
    It never marks an order filled from LTP — only an exchange order/fill record
    can advance the lifecycle. In-flight positions are the engine's journal, so
    a restart adopts rather than recreates them.
    """

    venue = "live"

    def __init__(self, desk, settings: Settings, specs: dict[str, dict] | None = None) -> None:
        self.desk = desk
        self.s = settings
        self.specs = specs or {}
        self.equity = 0.0
        self.realized = 0.0
        self.positions: dict[str, Position] = {}
        self.external: list[dict] = []
        self.last_error: str | None = None
        self.orders_ok: bool = False
        # symbol -> human reason the exchange book contradicts our journal.
        # Recomputed from broker truth every reconciliation.
        self.conflicts: dict[str, str] = {}
        # (client_id, state, detail) rows the engine writes into the lifecycle
        # journal: adapter-side events that matter after a crash or a conflict.
        self.events: list[tuple[str, str, str]] = []
        # Last parsed exchange position book, keyed by symbol, for ownership
        # proofs during fill confirmation.
        self._book: dict[str, dict] = {}
        # Engine-supplied realized funding (currency) per client id, consumed
        # when the exit fill is confirmed so live PnL includes funding.
        self._exit_funding: dict[str, float] = {}

    def set_specs(self, specs: dict[str, dict]) -> None:
        self.specs = specs

    def deposit(self, amount: float) -> None:
        self.equity += amount

    def withdraw(self, amount: float) -> None:
        self.equity -= amount

    def total_notional(self) -> float:
        managed = sum(reserved_notional(p) for p in self.positions.values())
        external = sum((lp.get("entry_price") or 0.0) * abs(lp.get("size") or 0) *
                       self.specs.get(lp["symbol"], {}).get("contract_value", float("inf"))
                       for lp in self.external)
        return managed + external

    def exposed_symbols(self) -> set[str]:
        """Symbols with exchange positions we did not open; never add to them."""
        return {lp["symbol"] for lp in self.external}

    def size_contracts(self, entry: float, stop: float, contract_value: float, risk_pct: float) -> int:
        return size_contracts(self.equity, entry, stop, contract_value, risk_pct,
                              self.s, self.total_notional())

    # ---- order entry / exit ----

    def open(self, symbol: str, strategy: str, side: str, qty: int, entry_price: float,
             stop_price: float, target_price: float, contract_value: float, reason: str,
             half_spread: float = 0.0, funding_rate: float = 0.0,
             client_id: str | None = None, regime: str | None = None,
             kind: str = "EDGE", timeframe: str | None = None,
             trail_trigger_r: float | None = None,
             trail_distance_r: float | None = None) -> Position:
        now = _iso()
        pos = Position(
            symbol=symbol, strategy=strategy, side=side, qty=qty, entry_price=entry_price,
            stop_price=stop_price, target_price=target_price, contract_value=contract_value,
            notional=qty * contract_value * entry_price, entry_fee=0.0, opened_at=now,
            reason=reason, half_spread=half_spread, funding_rate=funding_rate,
            entry_ref=entry_price, entry_slippage=0.0, regime=regime, timeframe=timeframe,
            client_id=client_id or new_client_id(self.s.order_prefix),
            state=SUBMITTED, venue="live", updated_at=now,
            kind=kind, execution_model="exchange",
            requested_qty=qty, entry_pending=True,
            trail_trigger_r=(self.s.trail_trigger_r if trail_trigger_r is None
                             else trail_trigger_r),
            trail_distance_r=(self.s.trail_distance_r if trail_distance_r is None
                              else trail_distance_r),
        )
        body = {
            "product_symbol": symbol,
            "size": qty,
            "side": "buy" if side == "long" else "sell",
            "order_type": self.s.live_order_type,
            "client_order_id": pos.client_id,
        }
        if self.s.live_time_in_force and self.s.live_order_type != "market_order":
            body["time_in_force"] = self.s.live_time_in_force
        try:
            resp = self.desk.write("place_order", body=body)
            pos.exchange_order_id = _extract_id(resp)
            pos.state = ACKNOWLEDGED
            log.warning("LIVE entry submitted %s %s qty=%d client=%s order=%s",
                        side, symbol, qty, pos.client_id, pos.exchange_order_id)
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc)
            if submission_outcome(exc) == "rejected":
                pos.state = REJECTED
                pos.exit_reason = None
                pos.reason = f"{reason} | rejected: {exc}"
                log.error("LIVE entry rejected %s %s: %s", side, symbol, exc)
            else:
                # The order may exist on Delta: keep it owned and let
                # poll_fills resolve it by client id instead of dropping it.
                pos.state = UNKNOWN
                pos.reason = f"{reason} | submission uncertain: {exc}"
                log.warning("LIVE entry SUBMISSION UNCERTAIN %s %s client=%s: %s "
                            "(order may exist on Delta; reconciling by client id)",
                            side, symbol, pos.client_id, exc)
        self.positions[symbol] = pos
        return pos

    def close(self, symbol: str, exit_ref: float, reason: str, *,
              exit_half_spread: float | None = None,
              funding_cost: float | None = None,
              closed_at: str | None = None) -> Fill | None:
        """Submit a reduce-only exit. Returns a Fill only if the exchange response
        already proves the exit; otherwise the position moves to EXIT_SUBMITTED
        and `poll_fills` confirms it later. LTP is never treated as a fill.

        `closed_at` is accepted for adapter parity and ignored: live close time is
        taken from the exchange's own fill records, never from the caller.

        `funding_cost` (realized funding over the hold, currency) is stashed and
        applied when the exit is confirmed; the exchange prices already embed
        spread/slippage so `exit_half_spread` is not used here."""
        pos = self.positions.get(symbol)
        if pos is None or not is_live(pos.state):
            return None
        pos.exit_ref = exit_ref
        pos.exit_reason = reason
        if funding_cost is not None:
            self._exit_funding[pos.client_id] = funding_cost
            pos.funding_cost = funding_cost
        if pos.entry_pending:
            try:
                self.desk.write("cancel_order", body={"id": pos.exchange_order_id,
                                "product_id": self.specs.get(symbol, {}).get("product_id")})
                status, entry = self._lookup_order(pos.client_id)
                self._confirm_entry(pos, entry, {})
                if pos.entry_pending:
                    self._mark_unknown(pos, "entry cancellation not confirmed; exit waits for final size")
                    return None
            except Exception as exc:
                self._mark_unknown(pos, f"entry cancellation uncertain: {exc}")
                return None
        # Reuse the exit client id across retries so the exchange deduplicates:
        # an exit that landed but whose response was lost is adopted, never
        # submitted twice.
        if not pos.exit_client_id:
            pos.exit_client_id = new_client_id(self.s.order_prefix)
        status, existing = self._lookup_order(pos.exit_client_id)
        if existing is not None:
            if self._order_state(existing) in _DEAD_ORDER_STATES:
                # The reused id belongs to a refused/cancelled exit. Adopting it
                # as EXIT_SUBMITTED used to park the position UNKNOWN forever
                # (no stop, entries blocked). Retry under a fresh client id.
                log.warning("LIVE exit %s dead (%s); retrying with a new id",
                            symbol, self._order_state(existing))
                pos.exit_client_id = new_client_id(self.s.order_prefix)
                pos.exit_order_id = None
            else:
                pos.exit_order_id = _extract_id(existing)
                pos.state = EXIT_SUBMITTED
                pos.updated_at = _iso()
                return None
        if status == "error":
            # The exchange cannot be reached to prove whether an exit already
            # exists: never submit blind, park it as unresolved instead.
            pos.state = UNKNOWN
            pos.updated_at = _iso()
            log.error("LIVE exit unresolved %s client=%s: order lookup failed",
                      symbol, pos.exit_client_id)
            return None
        body = {
            "product_symbol": symbol,
            "size": pos.qty,
            "side": "sell" if pos.side == "long" else "buy",
            "order_type": self.s.live_order_type,
            "reduce_only": True,
            "client_order_id": pos.exit_client_id,
        }
        # Cancel any resting orders for this product in the same request that
        # submits the exit, so a protective stop cannot fire after we are flat
        # (and cannot become an orphan that closes a later position).
        body["cancel_orders_accepted"] = True
        if self.s.live_time_in_force and self.s.live_order_type != "market_order":
            body["time_in_force"] = self.s.live_time_in_force
        try:
            resp = self.desk.write("place_order", body=body)
            pos.exit_order_id = _extract_id(resp)
            pos.state = EXIT_SUBMITTED
            pos.updated_at = _iso()
            self._clear_stop(pos)
            log.info("LIVE exit submitted %s %s qty=%d client=%s",
                     pos.side, symbol, pos.qty, pos.exit_client_id)
        except Exception as exc:  # noqa: BLE001
            # Same rule as the entry: a proven refusal leaves the position in
            # its current state for a retry (we still hold it, so abandoning it
            # would be worse than retrying), anything else is unresolved and
            # must not be retried blindly. The idempotent client id still
            # prevents a duplicate close once the exchange answers.
            self.last_error = str(exc)
            if submission_outcome(exc) == "rejected":
                self.events.append((pos.client_id, pos.state,
                                    f"exit refused by Delta: {exc}"))
                log.error("LIVE exit rejected %s %s: %s", symbol, pos.exit_reason, exc)
            else:
                pos.state = UNKNOWN
                pos.updated_at = _iso()
                log.error("LIVE exit SUBMISSION UNCERTAIN %s client=%s: %s",
                          symbol, pos.exit_client_id, exc)
        return None

    def _lookup_order(self, client_oid: str) -> tuple[str, dict | None]:
        """Resolve an order by *our* client id. 'found' means Delta returned the
        order, 'missing' means Delta answered for this exact id and it does not
        exist (so submitting is safe), and 'error' means we learned nothing.
        Absence is only ever reported when the broker actually answered."""
        try:
            resp = self.desk.read("order_by_client_id",
                                  path_params={"client_oid": client_oid})
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "status", 0) == 404:
                return "missing", None
            return "error", None
        if isinstance(resp, list):
            return ("found", resp[0]) if resp else ("missing", None)
        if isinstance(resp, dict) and resp:
            if resp.get("id") is not None or resp.get("client_order_id"):
                return "found", resp
            return "missing", None
        return "missing", None

    # ---- exchange-side protective stops (live only) ----

    def _clear_stop(self, pos: Position) -> None:
        pos.stop_order_id = None
        pos.stop_client_id = None
        pos.stop_order_price = 0.0
        pos.stop_protected_qty = 0
        pos.stop_error = None

    def _stop_order(self, pos: Position, by_client: dict, by_order: dict) -> dict | None:
        """The resting stop order for this position, or None when there is none."""
        if pos.stop_order_id:
            found = by_order.get(str(pos.stop_order_id))
            if found is not None:
                return found
        if not pos.stop_client_id:
            return None
        found = by_client.get(pos.stop_client_id)
        if found is None:
            status, found = self._lookup_order(pos.stop_client_id)
            if status == "missing":
                # Delta answered for this exact id: the stop is gone, so the
                # engine must place a new one rather than trust a stale journal.
                self._clear_stop(pos)
                return None
            if status == "error":
                return None
        if found is not None:
            pos.stop_order_id = _extract_id(found) or pos.stop_order_id
        return found

    def _round_stop(self, sym: str, price: float) -> float:
        tick = _num(self.specs.get(sym, {}), ("tick_size",), 0.0)
        return round(price / tick) * tick if tick > 0 else price

    def _stop_body(self, pos: Position, client_id: str) -> dict:
        return {
            "product_symbol": pos.symbol,
            "size": pos.qty,
            "side": "sell" if pos.side == "long" else "buy",
            "order_type": "market_order",
            "stop_order_type": "stop_loss_order",
            "stop_price": str(self._round_stop(pos.symbol, pos.stop_price)),
            "stop_trigger_method": self.s.exchange_stop_trigger_method,
            "reduce_only": True,
            "client_order_id": client_id,
        }

    def ensure_protection(self) -> dict:
        """Place/update the exchange-side stop for every live position.

        Called between passes after fills are confirmed, so the journal fields
        reflect the exchange's answer. Placement is idempotent: an uncertain
        submission keeps its client id and is adopted by `poll_fills`, never
        blindly re-sent.
        """
        status: dict = {
            "enabled": bool(self.s.exchange_stop_enabled),
            "at": _iso(),
            "trigger_method": self.s.exchange_stop_trigger_method,
            "positions": {},
        }
        if not self.s.exchange_stop_enabled:
            return status
        for sym, pos in list(self.positions.items()):
            if not is_live(pos.state):
                continue
            detail = {"price": pos.stop_price, "qty": pos.qty,
                      "order_id": pos.stop_order_id, "error": pos.stop_error}
            if pos.entry_pending or pos.qty <= 0 or pos.stop_price <= 0:
                detail["status"] = "pending_entry"
            elif pos.state != OPEN:
                detail["status"] = "exit_pending"
            elif pos.stop_order_id:
                if (abs(pos.stop_order_price - pos.stop_price) < 1e-9
                        and int(pos.stop_protected_qty) == int(pos.qty)):
                    detail["status"] = "protected"
                else:
                    body = {"id": pos.stop_order_id, "product_symbol": sym,
                            "size": pos.qty,
                            "stop_price": str(self._round_stop(sym, pos.stop_price))}
                    product_id = self.specs.get(sym, {}).get("product_id")
                    if product_id is not None:
                        body["product_id"] = product_id
                    try:
                        self.desk.write("edit_order", body=body)
                        pos.stop_order_price = pos.stop_price
                        pos.stop_protected_qty = pos.qty
                        pos.stop_error = None
                        detail.update(status="protected", error=None,
                                      order_id=pos.stop_order_id)
                    except Exception as exc:  # noqa: BLE001
                        pos.stop_error = str(exc)
                        detail.update(status="error", error=str(exc))
            elif pos.stop_client_id:
                detail["status"] = "submitting"
            else:
                client_id = new_client_id(self.s.order_prefix)
                pos.stop_client_id = client_id
                try:
                    resp = self.desk.write("place_order",
                                           body=self._stop_body(pos, client_id))
                    pos.stop_order_id = _extract_id(resp)
                    pos.stop_order_price = pos.stop_price
                    pos.stop_protected_qty = pos.qty
                    pos.stop_error = None
                    detail.update(status="protected", error=None,
                                  order_id=pos.stop_order_id)
                    log.warning("LIVE protective stop %s %s qty=%d @ %.6f order=%s",
                                pos.side, sym, pos.qty, pos.stop_price,
                                pos.stop_order_id)
                except Exception as exc:  # noqa: BLE001
                    pos.stop_error = str(exc)
                    if submission_outcome(exc) == "rejected":
                        pos.stop_client_id = None
                        detail.update(status="error", error=str(exc))
                    else:
                        detail.update(status="submitting", error=str(exc))
                    log.error("LIVE protective stop failed %s %s: %s", pos.side, sym, exc)
            status["positions"][sym] = detail
        return status

    def cancel_pending_entries(self) -> dict:
        """Cancel orders that have not become positions, for Flatten & Halt."""
        result: dict = {"cancelled": 0, "errors": {}}
        for sym, pos in list(self.positions.items()):
            if is_live(pos.state) or pos.state == UNKNOWN or pos.state in (CLOSED, REJECTED):
                # UNKNOWN is deliberately left to reconciliation: cancelling it
                # could abandon real exposure that the exchange already filled.
                continue
            body: dict = {}
            if pos.exchange_order_id:
                body["id"] = pos.exchange_order_id
            elif pos.client_id:
                body["client_order_id"] = pos.client_id
            if not body:
                pos.state = REJECTED
                pos.entry_pending = False
                pos.updated_at = _iso()
                result["cancelled"] += 1
                continue
            try:
                self.desk.write("cancel_order", body=body)
            except Exception as exc:  # noqa: BLE001
                if getattr(exc, "status", None) == 404 or submission_outcome(exc) == "rejected":
                    pass
                else:
                    result["errors"][sym] = str(exc)
                    continue
            pos.entry_pending = False
            pos.state = REJECTED
            pos.updated_at = _iso()
            self.events.append((pos.client_id, REJECTED, "cancelled by Flatten & Halt"))
            result["cancelled"] += 1
        return result

    # ---- fill confirmation (the only place positions advance) ----

    def poll_fills(self) -> list[Fill]:
        """Advance pending entries/exits using exchange order and fill records.

        Returns Fills for confirmed exits so the engine can record them once.
        Every transition here rests on a broker record: an order that cannot be
        found is only treated as never-submitted after Delta answered for that
        exact client id, an unreadable broker leaves the position untouched, and
        an exit that vanished without a fill resumes normal exit management
        rather than being submitted a second time.
        """
        pending = [p for p in self.positions.values()
                   if p.state in (INTENT, SUBMITTED, ACKNOWLEDGED, EXIT_SUBMITTED, UNKNOWN)
                   or p.entry_pending or p.stop_order_id or p.stop_client_id]
        if not pending:
            return []
        orders, fills = self._fetch_orders_fills()
        by_order = {str(o.get("id")): o for o in orders if o.get("id") is not None}
        by_client = {str(o.get("client_order_id")): o for o in orders if o.get("client_order_id")}
        # fills grouped by order id and by client id
        fills_by_order: dict[str, list[dict]] = {}
        for f in fills:
            oid = _first(f, ("order_id", "orderId"))
            if oid is not None:
                fills_by_order.setdefault(str(oid), []).append(f)

        confirmed: list[Fill] = []
        for pos in list(pending):
            stop = self._stop_order(pos, by_client, by_order)
            if stop is not None:
                stop_state = self._order_state(stop)
                if stop_state == "closed":
                    pos.exit_order_id = _extract_id(stop) or pos.exit_order_id
                    pos.exit_reason = pos.exit_reason or "stop"
                    confirmed_fill = self._confirm_exit(pos, stop, fills_by_order)
                    self._clear_stop(pos)
                    if confirmed_fill is not None:
                        confirmed.append(confirmed_fill)
                    continue
                elif stop_state in _DEAD_ORDER_STATES:
                    # Cancelled/expired: normal exit management resumes and the
                    # engine re-arms protection in the same pass.
                    self._clear_stop(pos)
                elif pos.state == OPEN and not pos.exit_client_id:
                    # A resting protective stop needs no other work this pass.
                    continue
            entry_phase = pos.entry_pending or pos.state in (INTENT, SUBMITTED, ACKNOWLEDGED) or (
                pos.state == UNKNOWN and pos.exit_ref <= 0)
            if entry_phase:
                entry = self._entry_order(pos, by_client, by_order)
                if entry is None:
                    continue
                self._confirm_entry(pos, entry, fills_by_order)
                continue
            if pos.state == UNKNOWN and pos.exit_client_id is None:
                # Ownership was put in doubt (vanished or contradictory book)
                # and no exit attempt exists: only re-adopt it when our entry
                # order provably filled *and* the exchange currently holds the
                # same side and size we believe we own.
                self._adopt_if_owned(pos, by_client, by_order, fills_by_order)
                continue
            entry = self._exit_order(pos, by_client, by_order)
            if entry is None:
                continue
            confirmed_fill = self._confirm_exit(pos, entry, fills_by_order)
            if confirmed_fill is not None:
                confirmed.append(confirmed_fill)
        return confirmed

    def _entry_order(self, pos: Position, by_client: dict, by_order: dict) -> dict | None:
        entry = by_client.get(pos.client_id)
        if entry is None and pos.exchange_order_id:
            entry = by_order.get(str(pos.exchange_order_id))
        if entry is not None:
            pos.exchange_order_id = _extract_id(entry) or pos.exchange_order_id
            return entry
        # Not in the recent order page. Give an in-flight order time to surface
        # before asking the exchange directly about this client id.
        timeout = self.s.order_confirm_timeout_seconds
        age = _age_seconds(pos)
        if timeout > 0 and (age is None or age < timeout):
            return None
        status, found = self._lookup_order(pos.client_id)
        if found is not None:
            pos.exchange_order_id = _extract_id(found) or pos.exchange_order_id
            return found
        if status == "missing" and self.orders_ok:
            # Proven absence: Delta answered for this exact client id, the order
            # list read also succeeded, and neither shows it. Only now is
            # "never submitted" a fact rather than a guess.
            if pos.state != REJECTED:
                pos.state = REJECTED
                pos.updated_at = _iso()
                log.error("LIVE entry absent on Delta %s client=%s: rolled back",
                          pos.symbol, pos.client_id)
        return None

    def _exit_order(self, pos: Position, by_client: dict, by_order: dict) -> dict | None:
        if pos.exit_order_id:
            entry = by_order.get(str(pos.exit_order_id))
            if entry is not None:
                return entry
        if not pos.exit_client_id:
            return None
        entry = by_client.get(pos.exit_client_id)
        if entry is None:
            status, found = self._lookup_order(pos.exit_client_id)
            if status == "error":
                # Cannot establish whether the exit exists: wait, never resubmit.
                return None
            entry = found
        if entry is not None:
            if pos.exit_order_id is None:
                pos.exit_order_id = _extract_id(entry)
            if pos.state == UNKNOWN:
                # The exit we could not confirm earlier is sitting on the
                # exchange: adopted, never submitted a second time.
                pos.state = EXIT_SUBMITTED
                pos.updated_at = _iso()
                self.events.append((pos.client_id, EXIT_SUBMITTED,
                                    "exit order located on Delta; adopted"))
            return entry
        if pos.exit_order_id is None and pos.state in (EXIT_SUBMITTED, UNKNOWN):
            # Delta proves no order exists for the id we own, so the attempt
            # never landed. Hand the position back to normal exit management
            # instead of leaving it parked forever.
            pos.state = OPEN
            pos.exit_client_id = None
            pos.exit_order_id = None
            pos.updated_at = _iso()
            self.events.append((pos.client_id, OPEN,
                                "exit absent on Delta; exit will be resubmitted"))
            log.warning("LIVE exit never landed %s client=%s; resuming exit management",
                        pos.symbol, pos.client_id)
        return None

    def _adopt_if_owned(self, pos: Position, by_client: dict, by_order: dict,
                        fills_by_order: dict) -> None:
        """Re-adopt a position whose ownership was put in doubt.

        Two independent facts must agree: our entry order is closed with a real
        fill, and the exchange currently holds exactly the side and size in our
        journal. Anything less stays UNKNOWN and keeps the symbol blocked."""
        lp = self._book.get(pos.symbol)
        if not lp:
            return
        if lp.get("side") and lp["side"] != pos.side:
            return
        try:
            if int(abs(lp.get("size") or 0)) != int(pos.qty):
                return
        except (TypeError, ValueError):
            return
        entry = by_client.get(pos.client_id) or by_order.get(str(pos.exchange_order_id or ""))
        if entry is None:
            status, found = self._lookup_order(pos.client_id)
            if found is None:
                return
            entry = found
        if self._order_state(entry) != "closed":
            return
        price = self._fill_price(entry, fills_by_order.get(str(pos.exchange_order_id or ""), []))
        if not price or price <= 0:
            return
        pos.entry_price = price
        pos.notional = pos.qty * pos.contract_value * price
        pos.state = OPEN
        pos.updated_at = _iso()
        self.conflicts.pop(pos.symbol, None)
        self.events.append((pos.client_id, OPEN,
                            f"ownership re-verified against Delta: {pos.side} {pos.qty} @ {price}"))
        log.warning("LIVE ownership re-adopted %s %s %s qty=%d @ %.6f",
                    pos.strategy, pos.side, pos.symbol, pos.qty, price)

    def _fetch_orders_fills(self) -> tuple[list[dict], list[dict]]:
        orders: list[dict] = []
        fills: list[dict] = []
        self.orders_ok = False
        try:
            got = self.desk.read("orders", query={"states": "open,pending,closed", "page_size": 50})
            if isinstance(got, list):
                orders = got
                self.orders_ok = True
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc)
        try:
            got = self.desk.read("fills", query={"page_size": 50})
            if isinstance(got, list):
                fills = got
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc)
        return orders, fills

    @staticmethod
    def _fill_price(entry: dict | None, fills: list[dict]) -> float | None:
        if entry is not None:
            price = _num(entry, ("average_fill_price", "avg_fill_price", "fill_price"), 0.0)
            if price > 0:
                return price
        if fills:
            total = 0.0
            size = 0.0
            for f in fills:
                p = _num(f, ("price", "fill_price"), 0.0)
                s = abs(_num(f, ("size", "filled_size", "amount"), 0.0))
                total += p * s
                size += s
            if size > 0:
                return total / size
        return None

    @staticmethod
    def _fill_fee(entry: dict | None, fills: list[dict]) -> float:
        if entry is not None:
            fee = _num(entry, ("paid_commission", "commission", "total_commission"), -1.0)
            if fee >= 0:
                return fee
        return sum(abs(_num(f, ("commission", "fee"), 0.0)) for f in fills)

    def _order_state(self, entry: dict | None) -> str:
        if entry is None:
            return "unknown"
        return str(_first(entry, ("state", "status")) or "unknown").lower()

    def _confirm_entry(self, pos: Position, entry: dict | None, fills_by_order: dict) -> None:
        state = self._order_state(entry)
        pos.exchange_order_id = _extract_id(entry) or pos.exchange_order_id
        order_fills = fills_by_order.get(str(pos.exchange_order_id or ""), [])
        price = self._fill_price(entry, order_fills)
        filled = self._filled_size(entry, order_fills)
        terminal = state == "closed" or state in _DEAD_ORDER_STATES
        if filled is None and state == "closed":
            filled = _num(entry or {}, ("size",), float(pos.requested_qty or pos.qty))
        if price and filled and filled > 0:
            if not float(filled).is_integer() or filled > (pos.requested_qty or pos.qty):
                self._mark_unknown(pos, "invalid entry filled size")
                return
            pos.qty = pos.filled_qty = pos.original_qty = int(filled)
            pos.entry_price = price
            pos.notional = pos.original_notional = pos.qty * pos.contract_value * price
            pos.entry_fee = self._fill_fee(entry, order_fills)
            pos.opened_at, pos.timestamp_source = self._execution_time(entry, order_fills, pos.opened_at)
            pos.entry_pending = not terminal
            pos.state = OPEN
            pos.updated_at = _iso()
        elif terminal:
            if filled == 0 or (state in _DEAD_ORDER_STATES and not price):
                pos.entry_pending = False
                pos.state = REJECTED
                pos.updated_at = _iso()
            else:
                self._mark_unknown(pos, "terminal entry has no confirmable price/size")

    @staticmethod
    def _execution_time(entry, fills, fallback):
        stamps = [f.get("created_at") or f.get("timestamp") for f in fills]
        if not stamps and entry:
            stamps = [entry.get("updated_at") or entry.get("created_at")]
        for stamp in sorted((str(t) for t in stamps if t), reverse=True):
            try:
                if stamp.replace(".", "", 1).isdigit():
                    value = float(stamp)
                    while value > 1e11:
                        value /= 1000
                    return datetime.fromtimestamp(value, timezone.utc).isoformat(), "provider"
                dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.isoformat(), "provider"
            except (ValueError, OverflowError):
                continue
        return fallback, "observation_estimate"

    def _filled_size(self, entry: dict | None, fills: list[dict]) -> float | None:
        """Size the exchange actually filled, or None when it is not stated."""
        if entry is not None:
            if "unfilled_size" in entry and "size" in entry:
                total = _num(entry, ("size",), float("nan"))
                remaining = _num(entry, ("unfilled_size",), float("nan"))
                if math.isfinite(total) and math.isfinite(remaining) and 0 <= remaining <= total:
                    return total - remaining
            raw = _first(entry, ("filled_size", "size_filled", "filled_quantity",
                                 "executed_size"))
            try:
                size = float(raw) if raw is not None else 0.0
            except (TypeError, ValueError):
                size = 0.0
            if math.isfinite(size) and size > 0:
                return size
            # A closed order carrying a size and no unfilled remainder filled
            # that whole size. Without this, a closed order with no explicit
            # filled-size field was treated as a full close even when the
            # exchange only filled part of it.
            if self._order_state(entry) == "closed" and "size" in entry:
                total = _num(entry, ("size",), 0.0)
                if math.isfinite(total) and total > 0:
                    return total
        if fills:
            total = sum(abs(_num(f, ("size", "filled_size", "amount"), 0.0)) for f in fills)
            if total > 0:
                return total
        return None

    def _mark_unknown(self, pos: Position, detail: str) -> None:
        pos.state = UNKNOWN
        pos.updated_at = _iso()
        if detail not in (pos.reason or ""):
            pos.reason = f"{pos.reason} | {detail}" if pos.reason else detail
        self.events.append((pos.client_id, UNKNOWN, detail))

    def _settle_partial(self, pos: Position, price: float, filled: float,
                        entry: dict | None, order_fills: list[dict]) -> Fill | None:
        """Bank a partial exit and keep the remainder under management.

        Closing the whole position on a partial fill would leave the residual
        size on the exchange with nobody tracking it, so the position is reduced
        and the exit is retried for the rest. The trade is only recorded when
        the remainder is gone."""
        closed_qty = int(round(filled))
        if closed_qty <= 0 or closed_qty >= pos.qty:
            self._mark_unknown(pos, f"uninterpretable exit fill size {filled}")
            return None
        if pos.qty - closed_qty < 1:
            self._mark_unknown(pos, f"fractional remainder after exit fill {filled}")
            return None
        direction = 1.0 if pos.side == "long" else -1.0
        gross = (price - pos.entry_price) * direction * closed_qty * pos.contract_value
        fee = self._fill_fee(entry, order_fills)
        if not pos.original_qty:
            pos.original_qty = pos.qty
            pos.original_notional = pos.notional
        pos.partial_exit_value += price * closed_qty
        pos.partial_exit_pnl = (pos.partial_exit_pnl or 0.0) + gross
        pos.exit_fee = (pos.exit_fee or 0.0) + fee
        pos.qty -= closed_qty
        pos.notional = pos.qty * pos.contract_value * pos.entry_price
        pos.exit_client_id = None
        pos.exit_order_id = None
        pos.state = OPEN
        pos.updated_at = _iso()
        detail = (f"partial exit {closed_qty} of {pos.qty + closed_qty} @ {price} "
                  f"gross={gross:.4f}; {pos.qty} still open")
        self.events.append((pos.client_id, OPEN, detail))
        log.warning("LIVE partial exit %s %s %s", pos.strategy, pos.symbol, detail)
        return None

    def _confirm_exit(self, pos: Position, entry: dict | None, fills_by_order: dict) -> Fill | None:
        state = self._order_state(entry)
        oid = str(pos.exit_order_id) if pos.exit_order_id else None
        order_fills = fills_by_order.get(oid or "", [])
        price = self._fill_price(entry, order_fills)
        filled = self._filled_size(entry, order_fills)
        confirmed = state == "closed" or (
            state in _DEAD_ORDER_STATES and price and price > 0 and filled and filled > 0)
        if not confirmed:
            if state in _DEAD_ORDER_STATES:
                # Refused without a confirmable fill: the position is still
                # held. Clear the dead attempt and return to OPEN so the next
                # pass submits a fresh exit (the old reused id would loop).
                pos.exit_client_id = None
                pos.exit_order_id = None
                pos.state = OPEN
                pos.updated_at = _iso()
                self.events.append((pos.client_id, OPEN,
                                    f"exit order {state} without a fill; will retry"))
                log.warning("LIVE exit order %s for %s %s; retrying",
                            state, pos.symbol, pos.client_id)
            return None
        if not price or price <= 0:
            self._mark_unknown(pos, f"exit order {state} without a usable fill price")
            return None
        # A confirmed exit (including an exchange-triggered stop) retires the
        # protective order too. For a partial fill this makes the engine re-arm
        # a stop for the remaining size.
        self._clear_stop(pos)
        if filled is None:
            # A closed order with no filled size cannot be safely archived: the
            # residual would silently become an unmanaged external position.
            self._mark_unknown(pos, "exit closed with unknown filled size")
            return None
        if filled < pos.qty - 1e-9:
            return self._settle_partial(pos, price, filled, entry, order_fills)
        if not float(filled).is_integer() or filled > pos.qty:
            self._mark_unknown(pos, "exit fill exceeds owned quantity")
            return None
        exit_fee = (pos.exit_fee or 0.0) + self._fill_fee(entry, order_fills)
        funding = pos.funding_cost or self._exit_funding.pop(pos.client_id, 0.0) or 0.0
        direction = 1.0 if pos.side == "long" else -1.0
        contracts = pos.qty * pos.contract_value
        gross = (price - pos.entry_price) * direction * contracts + (pos.partial_exit_pnl or 0.0)
        net = gross - pos.entry_fee - exit_fee - funding
        now, timestamp_source = self._execution_time(entry, order_fills, _iso())
        original_qty = pos.original_qty or pos.qty
        original_notional = pos.original_notional or pos.notional
        average_exit = (pos.partial_exit_value + price * pos.qty) / original_qty
        pos.state = CLOSED
        pos.exit_price = price
        pos.exit_fee = exit_fee
        pos.pnl = net
        pos.closed_at = now
        pos.updated_at = now
        pos.notional = pos.qty * pos.contract_value * pos.entry_price
        initial_risk = abs(pos.entry_price - pos.stop_price) * original_qty * pos.contract_value
        log.info("LIVE exit confirmed %s %s pnl=%.2f", pos.side, pos.symbol, net)
        return Fill(
            symbol=pos.symbol, strategy=pos.strategy, side=pos.side, qty=original_qty,
            entry_price=pos.entry_price, exit_price=average_exit, stop_price=pos.stop_price,
            target_price=pos.target_price, pnl=net, reason=pos.exit_reason or "exit",
            opened_at=pos.opened_at, closed_at=now, regime=pos.regime, timeframe=pos.timeframe,
            entry_fee=pos.entry_fee, exit_fee=exit_fee, funding=funding, gross_pnl=gross,
            notional=original_notional, initial_risk=initial_risk, mfe=pos.mfe, mae=pos.mae,
            funding_source=pos.funding_source, timestamp_source=timestamp_source,
            return_pct=(net / original_notional * 100.0) if original_notional else 0.0,
            client_id=pos.client_id,
            kind=pos.kind,
            execution_model="exchange",
            learning_eligible=pos.learning_eligible,
        )

    # ---- account reconciliation (Delta is the source of truth) ----

    def sync_account(self, balance: float | None, live_positions: list[dict]) -> None:
        """Mirror the real account. Lizard-originated positions are kept in the
        journal; anything else is shown but never managed or closed by us.

        Broker truth is only ever adopted when it agrees with what we believe we
        own. A contradiction is recorded as a conflict and parks the position as
        UNKNOWN: never overwritten, never auto-closed, because liquidating
        somebody else's exposure from a reconciliation loop is exactly the
        failure mode to avoid."""
        if balance is not None and math.isfinite(balance):
            self.equity = balance
        elif balance is not None:
            self.last_error = f"non-finite account balance {balance} ignored"
            log.error("LIVE reconcile ignored non-finite balance %r", balance)
        by_sym = {lp["symbol"]: lp for lp in live_positions}
        self._book = by_sym
        conflicts: dict[str, str] = {}
        for sym, pos in list(self.positions.items()):
            lp = by_sym.get(sym)
            if is_live(pos.state):
                if lp is None:
                    # Gone from the exchange without a confirmed fill: do not
                    # fabricate a close, flag it for reconciliation. exit_ref
                    # marks it as past the entry phase so poll_fills can never
                    # resurrect the entry.
                    pos.exit_ref = pos.exit_ref or pos.entry_price
                    self._mark_unknown(pos, "position vanished from Delta without a confirmed fill")
                else:
                    conflict = _contradiction(pos, lp)
                    if conflict:
                        conflicts[sym] = conflict
                        if pos.state != UNKNOWN:
                            log.error("RECONCILIATION CONFLICT %s: %s", sym, conflict)
                            pos.exit_ref = pos.exit_ref or pos.entry_price
                            self._mark_unknown(pos, f"reconciliation conflict: {conflict}")
                    else:
                        pos.qty = int(abs(lp["size"]))
                        pos.notional = pos.qty * pos.contract_value * pos.entry_price
            elif pos.state == UNKNOWN and lp is not None:
                conflict = _contradiction(pos, lp)
                if conflict:
                    conflicts[sym] = conflict
        self.conflicts = conflicts
        managed = set(self.positions)
        self.external = [lp for sym, lp in by_sym.items() if sym not in managed]
