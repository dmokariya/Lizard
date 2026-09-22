from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .config import Settings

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


class PaperBroker:
    """Local paper broker. Fills at mid + slippage and charges taker fees, so
    the evidence the learner consumes reflects realistic costs."""

    def __init__(self, settings: Settings) -> None:
        self.s = settings
        self.equity = settings.starting_equity
        self.realized = 0.0
        self.positions: dict[str, Position] = {}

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
    ) -> Position:
        slip = self.slippage(entry_price)
        fill = entry_price + slip if side == "long" else entry_price - slip
        notional = qty * contract_value * fill
        fee = notional * self.s.taker_fee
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
            opened_at=datetime.now(timezone.utc).isoformat(),
            reason=reason,
        )
        self.positions[symbol] = pos
        self.equity -= fee
        return pos

    def close(self, symbol: str, exit_ref: float, reason: str) -> Fill | None:
        pos = self.positions.pop(symbol, None)
        if pos is None:
            return None
        slip = self.slippage(exit_ref)
        exit_price = exit_ref - slip if pos.side == "long" else exit_ref + slip
        direction = 1.0 if pos.side == "long" else -1.0
        gross = (exit_price - pos.entry_price) * direction * pos.qty * pos.contract_value
        exit_fee = pos.notional * self.s.taker_fee
        net = gross - pos.entry_fee - exit_fee
        self.equity += net
        self.realized += net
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
            closed_at=datetime.now(timezone.utc).isoformat(),
        )

    def total_notional(self) -> float:
        return sum(p.notional for p in self.positions.values())

    def size_contracts(self, entry: float, stop: float, contract_value: float, risk_pct: float) -> int:
        dist = abs(entry - stop)
        if dist <= 0 or contract_value <= 0 or entry <= 0:
            return 0
        stop_frac = dist / entry
        if stop_frac <= 0:
            return 0
        # Target a predictable notional (equal-dollar comparisons across symbols),
        # but never risk more than `risk_pct` on the stop distance.
        target = self.equity * self.s.notional_frac
        risk_cap = self.equity * risk_pct / stop_frac
        notional = min(target, risk_cap)
        remaining = self.equity * self.s.max_total_leverage - self.total_notional()
        if notional > remaining:
            notional = remaining
        if notional <= 0:
            return 0
        qty = int(notional / (contract_value * entry))
        return qty if qty >= 1 else 0
