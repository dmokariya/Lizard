from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from .config import Settings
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
        managed = sum(p.notional for p in self.positions.values() if is_live(p.state))
        external = sum((lp.get("entry_price") or 0.0) * abs(lp.get("size") or 0)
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
             kind: str = "EDGE") -> Position:
        now = _iso()
        pos = Position(
            symbol=symbol, strategy=strategy, side=side, qty=qty, entry_price=entry_price,
            stop_price=stop_price, target_price=target_price, contract_value=contract_value,
            notional=qty * contract_value * entry_price, entry_fee=0.0, opened_at=now,
            reason=reason, half_spread=half_spread, funding_rate=funding_rate,
            entry_ref=entry_price, entry_slippage=0.0, regime=regime,
            client_id=client_id or new_client_id(self.s.order_prefix),
            state=SUBMITTED, venue="live", updated_at=now,
            kind=kind, execution_model="exchange",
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
            pos.state = REJECTED
            pos.exit_reason = None
            pos.reason = f"{reason} | rejected: {exc}"
            self.last_error = str(exc)
            log.error("LIVE entry rejected %s %s: %s", side, symbol, exc)
        self.positions[symbol] = pos
        return pos

    def close(self, symbol: str, exit_ref: float, reason: str, *,
              exit_half_spread: float | None = None,
              funding_cost: float | None = None) -> Fill | None:
        """Submit a reduce-only exit. Returns a Fill only if the exchange response
        already proves the exit; otherwise the position moves to EXIT_SUBMITTED
        and `poll_fills` confirms it later. LTP is never treated as a fill.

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
        # Reuse the exit client id across retries so the exchange deduplicates:
        # an exit that landed but whose response was lost is adopted, never
        # submitted twice.
        if not pos.exit_client_id:
            pos.exit_client_id = new_client_id(self.s.order_prefix)
        else:
            existing = self._fetch_order_by_client(pos.exit_client_id)
            if existing is not None:
                pos.exit_order_id = _extract_id(existing)
                pos.state = EXIT_SUBMITTED
                pos.updated_at = _iso()
                return None
        body = {
            "product_symbol": symbol,
            "size": pos.qty,
            "side": "sell" if pos.side == "long" else "buy",
            "order_type": self.s.live_order_type,
            "reduce_only": True,
            "client_order_id": pos.exit_client_id,
        }
        if self.s.live_time_in_force and self.s.live_order_type != "market_order":
            body["time_in_force"] = self.s.live_time_in_force
        try:
            resp = self.desk.write("place_order", body=body)
            pos.exit_order_id = _extract_id(resp)
            pos.state = EXIT_SUBMITTED
            pos.updated_at = _iso()
            log.info("LIVE exit submitted %s %s qty=%d client=%s",
                     pos.side, symbol, pos.qty, pos.exit_client_id)
        except Exception as exc:  # noqa: BLE001
            # State stays OPEN so the next pass retries; the idempotent client id
            # means a lost response cannot cause a duplicate close.
            pos.state = OPEN
            self.last_error = str(exc)
            log.error("LIVE exit submit failed %s: %s", symbol, exc)
        return None

    def _fetch_order_by_client(self, client_oid: str):
        try:
            resp = self.desk.read("order_by_client_id",
                                  path_params={"client_oid": client_oid})
        except Exception:  # noqa: BLE001
            return None
        if isinstance(resp, list):
            return resp[0] if resp else None
        return resp or None

    # ---- fill confirmation (the only place positions advance) ----

    def poll_fills(self) -> list[Fill]:
        """Advance pending entries/exits using exchange order and fill records.

        Returns Fills for confirmed exits so the engine can record them once.
        """
        pending = [p for p in self.positions.values()
                   if p.state in (INTENT, SUBMITTED, ACKNOWLEDGED, EXIT_SUBMITTED, UNKNOWN)]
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
            if pos.state == INTENT:
                # Crash between journaling the intent and the submit response:
                # only the exchange can say whether the order exists.
                entry = by_client.get(pos.client_id)
                if entry is None:
                    if self.orders_ok:
                        pos.state = REJECTED
                    continue
                self._confirm_entry(pos, entry, fills_by_order)
                continue
            exiting = pos.state == EXIT_SUBMITTED or (pos.state == UNKNOWN and pos.exit_ref > 0)
            if exiting:
                entry = (by_order.get(str(pos.exit_order_id)) if pos.exit_order_id else None)
                if entry is None and pos.exit_client_id:
                    entry = by_client.get(pos.exit_client_id)
                f = self._confirm_exit(pos, entry, fills_by_order)
                if f is not None:
                    confirmed.append(f)
            else:
                entry = by_client.get(pos.client_id) or by_order.get(str(pos.exchange_order_id))
                self._confirm_entry(pos, entry, fills_by_order)
        return confirmed

    def _fetch_orders_fills(self) -> tuple[list[dict], list[dict]]:
        orders: list[dict] = []
        fills: list[dict] = []
        self.orders_ok = False
        try:
            got = self.desk.read("orders", query={"states": "open,pending,closed", "page_size": 200})
            if isinstance(got, list):
                orders = got
                self.orders_ok = True
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc)
        try:
            got = self.desk.read("fills", query={"page_size": 200})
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
        if pos.exit_ref > 0:
            # An exit was already requested; never resurrect the entry.
            return
        state = self._order_state(entry)
        oid = str(pos.exchange_order_id) if pos.exchange_order_id else None
        order_fills = fills_by_order.get(oid or "", [])
        price = self._fill_price(entry, order_fills)
        if state == "closed" and price and price > 0:
            pos.entry_price = price
            pos.notional = pos.qty * pos.contract_value * price
            pos.entry_fee = self._fill_fee(entry, order_fills)
            pos.state = OPEN
            pos.updated_at = _iso()
            log.info("LIVE entry confirmed %s %s qty=%d @ %.6f", pos.side, pos.symbol, pos.qty, price)
        elif state in _DEAD_ORDER_STATES:
            pos.state = REJECTED
            pos.updated_at = _iso()
            log.error("LIVE entry %s %s: order %s", pos.symbol, state, pos.client_id)

    def _confirm_exit(self, pos: Position, entry: dict | None, fills_by_order: dict) -> Fill | None:
        state = self._order_state(entry)
        oid = str(pos.exit_order_id) if pos.exit_order_id else None
        order_fills = fills_by_order.get(oid or "", [])
        price = self._fill_price(entry, order_fills)
        if state != "closed" or not price or price <= 0:
            if state in _DEAD_ORDER_STATES:
                pos.state = UNKNOWN
                pos.updated_at = _iso()
            return None
        exit_fee = self._fill_fee(entry, order_fills)
        funding = self._exit_funding.pop(pos.client_id, 0.0) or 0.0
        direction = 1.0 if pos.side == "long" else -1.0
        contracts = pos.qty * pos.contract_value
        gross = (price - pos.entry_price) * direction * contracts
        net = gross - pos.entry_fee - exit_fee - funding
        now = _iso()
        pos.state = CLOSED
        pos.exit_price = price
        pos.exit_fee = exit_fee
        pos.pnl = net
        pos.closed_at = now
        pos.updated_at = now
        pos.notional = pos.qty * pos.contract_value * pos.entry_price
        log.info("LIVE exit confirmed %s %s pnl=%.2f", pos.side, pos.symbol, net)
        return Fill(
            symbol=pos.symbol, strategy=pos.strategy, side=pos.side, qty=pos.qty,
            entry_price=pos.entry_price, exit_price=price, stop_price=pos.stop_price,
            target_price=pos.target_price, pnl=net, reason=pos.exit_reason or "exit",
            opened_at=pos.opened_at, closed_at=now, regime=pos.regime,
            entry_fee=pos.entry_fee, exit_fee=exit_fee, funding=funding, gross_pnl=gross,
            notional=pos.notional,
            return_pct=(net / pos.notional * 100.0) if pos.notional else 0.0,
            client_id=pos.client_id,
            kind=pos.kind,
            execution_model="exchange",
            learning_eligible=pos.learning_eligible,
        )

    # ---- account reconciliation (Delta is the source of truth) ----

    def sync_account(self, balance: float | None, live_positions: list[dict]) -> None:
        """Mirror the real account. Lizard-originated positions are kept in the
        journal; anything else is shown but never managed or closed by us."""
        if balance is not None:
            self.equity = balance
        by_sym = {lp["symbol"]: lp for lp in live_positions}
        for sym, pos in list(self.positions.items()):
            lp = by_sym.get(sym)
            if is_live(pos.state):
                if lp is None:
                    # Gone from the exchange without a confirmed fill: do not
                    # fabricate a close, flag it for reconciliation. Setting
                    # exit_ref marks it as past the entry phase so poll_fills can
                    # never resurrect the entry.
                    pos.state = UNKNOWN
                    pos.exit_ref = pos.exit_ref or pos.entry_price
                    pos.updated_at = _iso()
                else:
                    pos.qty = int(lp["size"])
                    pos.notional = pos.qty * pos.contract_value * pos.entry_price
        managed = set(self.positions)
        self.external = [lp for sym, lp in by_sym.items() if sym not in managed]
