from __future__ import annotations

import logging
import math
from typing import Any

log = logging.getLogger(__name__)


def _num(value: Any) -> float | None:
    """Parse a number, returning None for anything unusable. Non-finite values
    (NaN/inf) are rejected here so they can never be summed into an equity or a
    position size and silently disable a threshold comparison."""
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def total_balance(balances: Any) -> float | None:
    """Sum the account wallet balance from Delta's /v2/wallet/balances result.

    Delta settles perpetuals in USDT, so a USDT balance is preferred when
    present; otherwise every asset's balance is summed as a best effort. Field
    names are probed defensively because the API may return the amount under
    `balance`, `available_balance` or `margin_balance`.
    """
    if not isinstance(balances, list) or not balances:
        return None
    entries: list[tuple[str, float]] = []
    for entry in balances:
        if not isinstance(entry, dict):
            continue
        symbol = str(entry.get("asset_symbol") or entry.get("asset")
                     or entry.get("currency") or "").upper()
        amount = None
        for field in ("balance", "available_balance", "margin_balance",
                      "total_balance", "equity", "unsettled_balance"):
            if field in entry:
                amount = _num(entry.get(field))
                if amount is not None:
                    break
        if amount is not None:
            entries.append((symbol, amount))
    if not entries:
        return None
    stable = [a for s, a in entries if s in ("USDT", "USDC", "USD", "INR")]
    if stable:
        return sum(stable)
    return sum(a for _, a in entries)


def parse_positions(positions: Any) -> list[dict]:
    """Normalize Delta's /v2/positions/margined result into a flat list.

    `size` is signed on Delta (positive = long, negative = short). Only entries
    with a non-zero size are kept.
    """
    out: list[dict] = []
    if not isinstance(positions, list):
        return out
    for p in positions:
        if not isinstance(p, dict):
            continue
        size = _num(p.get("size"))
        if size is None or size == 0:
            continue
        entry = _num(p.get("entry_price")) or _num(p.get("average_entry_price"))
        upnl = _num(p.get("unrealised_pnl")) or _num(p.get("unrealized_pnl")) or 0.0
        out.append({
            "symbol": str(p.get("product_symbol") or p.get("symbol") or p.get("product_id")),
            "side": "long" if size > 0 else "short",
            "size": abs(size),
            "size_raw": size,
            "entry_price": entry,
            "unrealised_pnl": upnl,
            "product_id": p.get("product_id"),
            "raw": p,
        })
    return out
