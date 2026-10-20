from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import datetime, timezone

from .config import Settings
from .lifecycle import CLOSED, OPEN, new_client_id
from .risk import size_contracts

log = logging.getLogger(__name__)


@dataclass
class Position:
    symbol: str
    strategy: str
    side: str
    qty: int
    entry_price: float
    stop_price: float
    target_price: float
    contract_value: float
    notional: float
    entry_fee: float
    opened_at: str
    reason: str
    half_spread: float = 0.0
    funding_rate: float = 0.0
    entry_ref: float = 0.0
    entry_slippage: float = 0.0
    regime: str | None = None
    timeframe: str | None = None
    # Durable lifecycle identity, shared by the paper and live adapters.
    client_id: str = ""
    state: str = "OPEN"
    venue: str = "paper"
    exchange_order_id: str | None = None
    exit_order_id: str | None = None
    exit_client_id: str | None = None
    exit_ref: float = 0.0
    exit_price: float = 0.0
    exit_fee: float = 0.0
    exit_reason: str | None = None
    pnl: float | None = None
    closed_at: str | None = None
    updated_at: str = ""
    # Gross PnL banked by partial exit fills; rolled into the trade when the
    # last contract closes so a partial fill is never recorded as a full close.
    partial_exit_pnl: float = 0.0
    # EDGE / LEARNING / EXPLORATION and whether the fill is simulated or real.
    kind: str = "EDGE"
    execution_model: str | None = None
    # False for positions that were already open at the learning-epoch reset:
    # they are managed and settled normally but never enter the new learning run.
    learning_eligible: bool = True
    original_qty: int = 0
    requested_qty: int = 0
    filled_qty: int = 0
    entry_pending: bool = False
    original_notional: float = 0.0
    partial_exit_value: float = 0.0
    funding_cost: float = 0.0
    funding_source: str = "estimate"
    timestamp_source: str = "observation"
    best_price: float | None = None
    worst_price: float | None = None
    mfe: float = 0.0
    mae: float = 0.0
    last_exit_scan_ts: float = 0.0
    trail_trigger_r: float | None = None
    trail_distance_r: float | None = None
    # Exchange-side protective stop (live only). These are persisted so a
    # restart can adopt, replace or confirm the resting stop instead of placing
    # a duplicate or losing an exchange-triggered exit.
    stop_order_id: str | None = None
    stop_client_id: str | None = None
    stop_order_price: float = 0.0
    stop_protected_qty: int = 0
    stop_error: str | None = None


@dataclass
class Fill:
    symbol: str
    strategy: str
    side: str
    qty: int
    entry_price: float
    exit_price: float
    stop_price: float
    target_price: float
    pnl: float
    reason: str
    opened_at: str
    closed_at: str
    regime: str | None = None
    timeframe: str | None = None
    funding: float = 0.0
    entry_fee: float = 0.0
    exit_fee: float = 0.0
    slippage_cost: float = 0.0
    spread_cost: float = 0.0
    gross_pnl: float = 0.0
    notional: float = 0.0
    initial_risk: float = 0.0
    mfe: float = 0.0
    mae: float = 0.0
    return_pct: float = 0.0
    client_id: str = ""
    kind: str = "EDGE"
    execution_model: str = "paper_sim"
    learning_eligible: bool = True

    funding_source: str = "estimate"
    timestamp_source: str = "observation"

    @property
    def fees(self) -> float:
        return self.entry_fee + self.exit_fee

    @property
    def execution_cost(self) -> float:
        return self.slippage_cost + self.spread_cost

    @property
    def total_cost(self) -> float:
        return self.fees + self.execution_cost + self.funding


class PaperBroker:
    """Local paper broker. Fills at mid + slippage and charges taker fees, so
    the evidence the learner consumes reflects realistic costs.

    Implements the same adapter surface as `LiveBroker`; only the execution
    details differ, so the engine runs one core entry/exit path for both.
    """

    venue = "paper"

    def __init__(self, settings: Settings, starting_equity: float | None = None,
                 realized: float = 0.0) -> None:
        self.s = settings
        self.equity = settings.starting_equity if starting_equity is None else starting_equity
        self.realized = realized
        self.positions: dict[str, Position] = {}

    def poll_fills(self) -> list:
        """Paper fills are synchronous, so nothing is ever pending."""
        return []

    def deposit(self, amount: float) -> None:
        self.equity += amount

    def withdraw(self, amount: float) -> None:
        self.equity -= amount

    def slippage(self, price: float) -> float:
        return price * (self.s.slippage_bps / 10_000.0)

    def open(
        self,
        symbol: str,
        strategy: str,
        side: str,
        qty: int,
        entry_price: float,
        stop_price: float,
        target_price: float,
        contract_value: float,
        reason: str,
        half_spread: float = 0.0,
        funding_rate: float = 0.0,
        client_id: str | None = None,
        regime: str | None = None,
        kind: str = "EDGE",
        opened_at: str | None = None,
        timeframe: str | None = None,
        trail_trigger_r: float | None = None,
        trail_distance_r: float | None = None,
    ) -> Position:
        slip = self.slippage(entry_price)
        adverse = slip + half_spread
        maker = self.s.fill_mode == "maker"
        fee_rate = self.s.maker_fee if maker else self.s.taker_fee
        if maker:
            slip = 0.0
            fill = entry_price - half_spread if side == "long" else entry_price + half_spread
        else:
            fill = entry_price + adverse if side == "long" else entry_price - adverse
        notional = qty * contract_value * fill
        fee = notional * fee_rate
        now = opened_at or datetime.now(timezone.utc).isoformat()
        pos = Position(
            symbol=symbol,
            strategy=strategy,
            side=side,
            qty=qty,
            entry_price=fill,
            stop_price=stop_price,
            target_price=target_price,
            contract_value=contract_value,
            notional=notional,
            entry_fee=fee,
            opened_at=now,
            reason=reason,
            half_spread=half_spread,
            funding_rate=funding_rate,
            entry_ref=entry_price,
            entry_slippage=slip,
            regime=regime,
            timeframe=timeframe,
            client_id=client_id or new_client_id(self.s.order_prefix),
            state=OPEN,
            venue="paper",
            updated_at=now,
            kind=kind,
            execution_model="maker_sim" if maker else "taker_sim",
            original_qty=qty, requested_qty=qty, filled_qty=qty, original_notional=notional,
            timestamp_source="simulation",
            trail_trigger_r=(self.s.trail_trigger_r if trail_trigger_r is None
                             else trail_trigger_r),
            trail_distance_r=(self.s.trail_distance_r if trail_distance_r is None
                              else trail_distance_r),
        )
        self.positions[symbol] = pos
        self.equity -= fee
        return pos

    def _funding_periods(self, opened_at: str, closed_at: str) -> int:
        """Number of funding settlements crossed while the position was open."""
        interval = self.s.funding_interval_hours * 3600.0
        if interval <= 0:
            return 0
        try:
            opened = datetime.fromisoformat(opened_at).timestamp()
            closed = datetime.fromisoformat(closed_at).timestamp()
        except ValueError:
            return 0
        first = (math.floor(opened / interval) + 1) * interval
        if first > closed:
            return 0
        return int((closed - first) // interval) + 1

    def close(self, symbol: str, exit_ref: float, reason: str, *,
              exit_half_spread: float | None = None,
              funding_cost: float | None = None, closed_at: str | None = None) -> Fill | None:
        pos = self.positions.pop(symbol, None)
        if pos is None:
            return None
        closed_at = closed_at or datetime.now(timezone.utc).isoformat()
        # The exit leg uses the spread quoted at exit when the engine supplies it,
        # otherwise the entry-time spread as a fallback.
        hs_exit = exit_half_spread if exit_half_spread is not None else pos.half_spread
        maker = self.s.fill_mode == "maker"
        fee_rate = self.s.maker_fee if maker else self.s.taker_fee
        if maker:
            exit_slip = 0.0
            exit_price = exit_ref + hs_exit if pos.side == "long" else exit_ref - hs_exit
        else:
            exit_slip = self.slippage(exit_ref)
            adverse = exit_slip + hs_exit
            exit_price = exit_ref - adverse if pos.side == "long" else exit_ref + adverse
        direction = 1.0 if pos.side == "long" else -1.0
        contracts = pos.qty * pos.contract_value
        # Gross is measured at the reference/mid prices; every execution cost is
        # tracked explicitly below so the UI can show where PnL went. In maker
        # mode there is no market-impact slippage and the spread is earned
        # (a credit) rather than paid.
        gross = (exit_ref - pos.entry_ref) * direction * contracts
        if maker:
            # Theoretical maker model: a posted quote is NOT assumed to fill.
            # The spread credit is scaled by `maker_fill_prob` (an explicit
            # prior, replaceable with measured crossing evidence) and an
            # adverse-selection cost is charged per side.
            prob = min(max(self.s.maker_fill_prob, 0.0), 1.0)
            spread_cost = -prob * (pos.half_spread + hs_exit) * contracts
            slippage_cost = 2.0 * (self.s.maker_adverse_selection_bps / 10_000.0) * exit_ref * contracts
        else:
            slippage_cost = (pos.entry_slippage + exit_slip) * contracts
            spread_cost = (pos.half_spread + hs_exit) * contracts
        # Commission is charged on each fill's own turnover, so the exit leg is
        # charged on the exit price (not the entry notional).
        exit_fee = pos.qty * pos.contract_value * exit_price * fee_rate
        # Realized funding over the hold when the engine supplies it (observed
        # rate at each settlement); otherwise fall back to the entry-time rate.
        # Delta quotes funding_rate as a PERCENT (0.01 == 0.01% per settlement).
        if funding_cost is None:
            periods = self._funding_periods(pos.opened_at, closed_at)
            funding_cost = (pos.funding_rate / 100.0) * pos.notional * periods
            if pos.side == "short":
                funding_cost = -funding_cost
        net = gross - pos.entry_fee - exit_fee - slippage_cost - spread_cost - funding_cost
        # The entry fee was already deducted from equity at open, but it is still
        # part of `net` here, so add it back to avoid double-counting it in the
        # wallet balance.
        self.equity += net + pos.entry_fee
        self.realized += net
        return_pct = (net / pos.notional * 100.0) if pos.notional else 0.0
        initial_risk = abs(pos.entry_price - pos.stop_price) * pos.qty * pos.contract_value
        pos.state = CLOSED
        pos.exit_ref = exit_ref
        pos.exit_price = exit_price
        pos.exit_fee = exit_fee
        pos.exit_reason = reason
        pos.pnl = net
        pos.closed_at = closed_at
        pos.updated_at = closed_at
        return Fill(
            symbol=pos.symbol,
            strategy=pos.strategy,
            side=pos.side,
            qty=pos.qty,
            entry_price=pos.entry_price,
            exit_price=exit_price,
            stop_price=pos.stop_price,
            target_price=pos.target_price,
            pnl=net,
            reason=reason,
            opened_at=pos.opened_at,
            closed_at=closed_at,
            timeframe=pos.timeframe,
            funding=funding_cost,
            entry_fee=pos.entry_fee,
            exit_fee=exit_fee,
            slippage_cost=slippage_cost,
            spread_cost=spread_cost,
            gross_pnl=gross,
            notional=pos.notional,
            initial_risk=initial_risk,
            return_pct=return_pct,
            client_id=pos.client_id,
            kind=pos.kind,
            execution_model="maker_sim" if maker else "taker_sim",
            learning_eligible=pos.learning_eligible,
            mfe=pos.mfe, mae=pos.mae, funding_source=pos.funding_source, timestamp_source="simulation",
        )

    def total_notional(self) -> float:
        return sum(p.notional for p in self.positions.values())

    def size_contracts(self, entry: float, stop: float, contract_value: float, risk_pct: float) -> int:
        return size_contracts(self.equity, entry, stop, contract_value, risk_pct,
                              self.s, self.total_notional())
