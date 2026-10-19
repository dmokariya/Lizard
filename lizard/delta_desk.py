from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone
from typing import Any

from .config import Settings
from .delta_client import ENDPOINTS, DeltaClient, DeltaError

log = logging.getLogger(__name__)


class LiveTradingDisabled(DeltaError):
    def __init__(self, key: str) -> None:
        super().__init__(
            f"'{key}' is a live-trading endpoint and DELTA_LIVE_TRADING is not enabled",
            code="live_trading_disabled",
        )


# Read sections auto-refreshed for the dashboard. Public sections work without a
# key; signed sections require one. Every key is a registered endpoint.
_READ_SECTIONS: tuple[tuple[str, str, dict[str, Any] | None], ...] = (
    ("assets", "assets", None),
    ("indices", "indices", None),
    ("stats", "stats", None),
    ("products", "products", {"page_size": 100}),
    ("wallet_balances", "wallet_balances", None),
    ("positions", "positions_margined", None),
    ("orders", "orders", {"states": "open,pending", "page_size": 100}),
    ("fills", "fills", {"page_size": 50}),
    # Order history and fills are capped at page_size 50 by Delta (Jan 2026).
    ("order_history", "order_history", {"page_size": 50}),
    ("wallet_transactions", "wallet_transactions", {"page_size": 100}),
    ("trading_preferences", "trading_preferences", None),
    ("subaccounts", "subaccounts", None),
    ("subaccount_transfer_history", "subaccount_transfer_history", None),
    ("settlement_prices", "settlement_prices", {"states": "expired", "page_size": 25}),
    ("rate_limit_quota", "rate_limit_quota", None),
)


class DeltaDesk:
    """Guarded access to Delta's full API surface.

    Reads are always allowed. Writes (orders, positions, transfers, margin,
    MMP, heartbeat) only execute when `DELTA_LIVE_TRADING` is explicitly on,
    keeping lizard paper-safe by default.
    """

    def __init__(self, client: DeltaClient, settings: Settings) -> None:
        self.client = client
        self.s = settings
        self._lock = threading.Lock()
        self._cache: dict[str, Any] = {"at": None, "sections": {}}
        self._last_refresh: datetime | None = None

    @property
    def live(self) -> bool:
        return bool(self.s.live_trading)

    def catalog(self) -> list[dict]:
        return self.client.endpoint_catalog()

    def read(
        self,
        key: str,
        path_params: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
    ) -> Any:
        ep = ENDPOINTS.get(key)
        if ep is None:
            raise DeltaError(f"unknown endpoint: {key}")
        if ep.write:
            raise DeltaError(f"'{key}' is a write endpoint; use write()", code="use_write")
        return self.client.call_endpoint(key, path_params=path_params, query=query)

    def write(
        self,
        key: str,
        path_params: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> Any:
        ep = ENDPOINTS.get(key)
        if ep is None:
            raise DeltaError(f"unknown endpoint: {key}")
        if not ep.write:
            raise DeltaError(f"'{key}' is not a write endpoint", code="not_write")
        if not self.live:
            raise LiveTradingDisabled(key)
        if key == "heartbeat_ack":
            log.debug("LIVE TRADING call: %s %s body=%s", ep.method, ep.path, body)
        else:
            log.warning("LIVE TRADING call: %s %s body=%s", ep.method, ep.path, body)
        return self.client.call_endpoint(key, path_params=path_params, query=query, body=body)

    def _fetch(self, key: str, query: dict[str, Any] | None) -> dict:
        try:
            data = self.client.call_endpoint(key, query=query)
            return {"ok": True, "error": None, "data": data, "at": datetime.now(timezone.utc).isoformat()}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc), "data": None, "at": datetime.now(timezone.utc).isoformat()}

    def refresh(self, force: bool = False) -> dict:
        now = datetime.now(timezone.utc)
        if (
            not force
            and self._last_refresh is not None
            and (now - self._last_refresh).total_seconds() < self.s.account_refresh_seconds
        ):
            return self._snapshot()

        sections: dict[str, Any] = {}
        for name, key, query in _READ_SECTIONS:
            sections[name] = self._fetch(key, query)

        with self._lock:
            self._cache = {"at": now.isoformat(), "sections": sections}
            self._last_refresh = now
        return self._snapshot()

    def _snapshot(self) -> dict:
        with self._lock:
            cache = dict(self._cache)
            sections = dict(cache.get("sections", {}))
        return {
            "live_trading": self.live,
            "at": cache.get("at"),
            "sections": sections,
            "endpoints": self.catalog(),
        }

    def snapshot(self) -> dict:
        return self._snapshot()

    def summary(self) -> dict:
        """Compact per-section health for the main polling snapshot."""
        with self._lock:
            cache = dict(self._cache)
            sections = dict(cache.get("sections", {}))
        out: dict[str, Any] = {}
        for name, sec in sections.items():
            data = sec.get("data")
            count = len(data) if isinstance(data, list) else (1 if data else 0)
            out[name] = {"ok": sec.get("ok"), "error": sec.get("error"), "count": count}
        return {"live_trading": self.live, "at": cache.get("at"), "sections": out}

    def refresh_account(self) -> dict:
        sections = {"wallet_balances": self._fetch("wallet_balances", None),
                    "positions": self._fetch("positions_margined", None)}
        with self._lock:
            self._cache["sections"].update(sections)
        return self.account_state()

    def account_state(self) -> dict:
        """Raw wallet balances and margined positions from the cache, for live
        reconciliation."""
        with self._lock:
            sections = dict(self._cache.get("sections", {}))
        def sec(name: str) -> dict:
            s = sections.get(name) or {}
            return {"ok": s.get("ok", False), "error": s.get("error"), "data": s.get("data"), "at": s.get("at")}
        return {"balances": sec("wallet_balances"), "positions": sec("positions")}
