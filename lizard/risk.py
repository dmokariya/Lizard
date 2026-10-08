from __future__ import annotations

import logging
import math

from .config import Settings
from .execution import reserved_notional
from .lifecycle import reserves_exposure

log = logging.getLogger(__name__)


def _finite(*values) -> bool:
    """Every risk input must be a real number. NaN defeats `<=` comparisons, so
    a non-finite value here means 'cannot assess risk' and the caller blocks
    rather than sizing into it."""
    return all(isinstance(v, (int, float)) and math.isfinite(v) for v in values)


def size_contracts(equity: float, entry: float, stop: float, contract_value: float,
                   risk_pct: float, settings: Settings, gross_notional: float = 0.0) -> int:
    """Shared position sizing for paper and live.

    Targets a predictable notional (equal-dollar comparisons across symbols) but
    never risks more than `risk_pct` on the stop distance. The catastrophic caps
    in `Settings` are applied here too, so an adapter cannot size outside them.
    """
    if not _finite(equity, entry, stop, contract_value, risk_pct, gross_notional):
        return 0
    if equity <= 0 or entry <= 0 or contract_value <= 0:
        return 0
    dist = abs(entry - stop)
    if dist <= 0:
        return 0
    stop_frac = dist / entry
    if stop_frac <= 0:
        return 0
    target = equity * settings.notional_frac
    risk_cap = equity * risk_pct / stop_frac
    notional = min(target, risk_cap)
    notional = min(notional, equity * settings.max_position_notional_frac)
    remaining = equity * settings.max_total_leverage - gross_notional
    if notional > remaining:
        notional = remaining
    if notional <= 0:
        return 0
    qty = int(notional / (contract_value * entry))
    return qty if qty >= 1 else 0


def symbol_exposure(positions: dict, symbol: str) -> float:
    return sum(reserved_notional(p) for p in positions.values() if p.symbol == symbol and reserves_exposure(p.state))


def pretrade_check(symbol: str, side: str, qty: int, price: float, stop: float,
                   contract_value: float, positions: dict, equity: float,
                   settings: Settings) -> tuple[bool, str]:
    """Catastrophic sanity gate before any order. Normal strategy sizing already
    stays well inside these bounds; they only trip on a bug, a gap or a bad
    mark, and they are agent-agnostic (paper and live both call this)."""
    if not _finite(qty, price, stop, contract_value, equity):
        return False, "non-finite risk input"
    if qty <= 0 or price <= 0 or contract_value <= 0:
        return False, "invalid size"
    if equity <= 0:
        return False, "no equity"
    new_notional = qty * contract_value * price
    live = {k: p for k, p in positions.items() if reserves_exposure(p.state)}
    gross = sum(reserved_notional(p) for p in live.values())
    if not _finite(gross):
        return False, "non-finite book notional"
    if len(live) >= settings.max_open_positions:
        return False, f"max open positions ({settings.max_open_positions})"
    if new_notional > equity * settings.max_position_notional_frac:
        return False, "position notional cap"
    sym_notional = symbol_exposure(positions, symbol)
    if sym_notional + new_notional > equity * settings.max_symbol_notional_frac:
        return False, "symbol exposure cap"
    if gross + new_notional > equity * settings.max_total_leverage:
        return False, "gross leverage cap"
    risk = abs(price - stop) / price * new_notional if price else 0.0
    if risk > equity * settings.max_risk_per_trade_pct:
        return False, "per-trade risk cap"
    return True, ""


def drawdown_breach(equity: float, peak_equity: float, starting_equity: float,
                    settings: Settings) -> tuple[bool, str]:
    """Catastrophic drawdown from the equity high-water mark, plus an absolute
    floor. Distinct from the soft `max_drawdown_pct` halt on starting equity.

    A non-finite equity cannot be compared against any floor, so it counts as a
    breach: the guard must never be disabled by a NaN."""
    if not _finite(equity, peak_equity, starting_equity):
        return True, "equity or peak is not a finite number"
    floor = starting_equity * settings.min_equity_frac
    if equity <= floor:
        return True, f"equity ${equity:,.0f} at floor ${floor:,.0f}"
    if peak_equity > 0 and equity <= peak_equity * (1.0 - settings.max_drawdown_from_peak_pct):
        drop = (1.0 - equity / peak_equity) * 100.0
        return True, f"drawdown {drop:.0f}% from peak ${peak_equity:,.0f}"
    return False, ""


def drawdown_pause(equity: float, peak_equity: float,
                   settings: Settings) -> tuple[bool, str]:
    """Soft drawdown guard: pause *new* entries (existing positions keep being
    managed and exited) when mark-to-market equity falls `max_drawdown_pct`
    below its peak. It is self-clearing — if equity recovers above the line,
    entries resume — and strictly quieter than the catastrophic flatten."""
    if not _finite(equity, peak_equity):
        return True, "equity or peak is not a finite number"
    if peak_equity > 0 and equity <= peak_equity * (1.0 - settings.max_drawdown_pct):
        drop = (1.0 - equity / peak_equity) * 100.0
        return True, f"soft drawdown {drop:.0f}% from peak ${peak_equity:,.0f}"
    return False, ""
