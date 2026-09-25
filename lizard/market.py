from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

from .config import Settings
from .delta_client import DeltaClient

log = logging.getLogger(__name__)


def _f(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


class Market:
    """Delta market-data facade: liquid-universe discovery, candles, tickers."""

    def __init__(self, client: DeltaClient, settings: Settings) -> None:
        self.client = client
        self.settings = settings
        self._universe: list[dict] = []
        self._universe_at: datetime | None = None
        self.last_universe_stats: dict = {}
        self._funding: dict[str, list[float]] = {}
        self._funding_at: float = 0.0

    def refresh_universe(self, force: bool = False) -> list[dict]:
        now = datetime.now(timezone.utc)
        if (
            not force
            and self._universe
            and self._universe_at is not None
            and (now - self._universe_at).total_seconds() < self.settings.universe_refresh_seconds
        ):
            return self._universe

        tickers = self.client.tickers()
        perps = [t for t in tickers if t.get("contract_type") in self.settings.contract_types]
        operational = [t for t in perps if t.get("product_trading_status") == "operational"]
        rows: list[dict] = []
        for t in operational:
            symbol = t.get("symbol") or ""
            turnover = _f(t.get("turnover_usd"))
            if turnover < self.settings.min_turnover_usd:
                continue
            rows.append({
                "symbol": symbol,
                "product_id": t.get("product_id"),
                "contract_value": _f(t.get("contract_value")) or 1.0,
                "tick_size": _f(t.get("tick_size")) or 0.0,
                "leverage": t.get("leverage"),
                "turnover_usd": turnover,
                "volume": _f(t.get("volume")),
            })

        rows.sort(key=lambda r: r["turnover_usd"], reverse=True)
        self._universe = rows[: self.settings.universe_size]
        self._universe_at = now
        self.last_universe_stats = {
            "raw": len(tickers), "perpetual": len(perps), "operational": len(operational),
            "above_turnover": len(rows), "selected": len(self._universe),
            "min_turnover_usd": self.settings.min_turnover_usd,
            "cap": self.settings.universe_size,
        }
        log.info("universe refreshed: %d symbols (%d/%d operational above $%.0fk)",
                 len(self._universe), len(rows), len(operational),
                 self.settings.min_turnover_usd / 1000.0)
        return self._universe

    def symbols(self) -> list[str]:
        return [u["symbol"] for u in self._universe]

    def product_specs(self) -> dict[str, dict]:
        return {u["symbol"]: u for u in self._universe}

    def tickers_map(self, symbols: list[str] | None = None) -> dict[str, dict]:
        tickers = self.client.tickers()
        out: dict[str, dict] = {}
        want = set(symbols) if symbols else None
        for t in tickers:
            sym = t.get("symbol")
            if not sym or (want is not None and sym not in want):
                continue
            q = t.get("quotes") or {}
            out[sym] = {
                "last": _f(t.get("close")),
                "mark": _f(t.get("mark_price")),
                "spot": _f(t.get("spot_price")),
                "best_bid": _f(q.get("best_bid")),
                "best_ask": _f(q.get("best_ask")),
                "bid_size": _f(q.get("bid_size")),
                "ask_size": _f(q.get("ask_size")),
                "funding_rate": _f(t.get("funding_rate")),
                "turnover_usd": _f(t.get("turnover_usd")),
                "volume": _f(t.get("volume")),
            }
        return out

    def funding_history(self, symbols: list[str], resolution: str = "1h", limit: int = 100) -> dict[str, list[float]]:
        """Recent funding-rate history per symbol, oldest-first.

        Uses the `FUNDING:` candle endpoint (the correct source for carry) and
        falls back to the ticker's snapshotted funding rate when history is
        unavailable. Cached for `funding_refresh_seconds`.
        """
        now = time.monotonic()
        if self._funding and (now - self._funding_at) < self.settings.funding_refresh_seconds:
            return {s: self._funding.get(s, []) for s in symbols}

        series: dict[str, list[float]] = {}

        def fetch(sym: str) -> tuple[str, list[float]]:
            try:
                bars = self.client.candles(f"FUNDING:{sym}", resolution=resolution) or []
                bars.sort(key=lambda b: b.get("time", 0))
                rates = [_f(b.get("close")) for b in bars if b.get("close") is not None]
                if rates:
                    return sym, rates[-limit:]
            except Exception as exc:  # noqa: BLE001
                log.debug("funding history %s failed: %s", sym, exc)
            return sym, []

        workers = max(1, self.settings.fetch_workers)
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futures = {ex.submit(fetch, sym): sym for sym in symbols}
            for fut in as_completed(futures):
                sym, rates = fut.result()
                series[sym] = rates

        missing = [s for s in symbols if not series.get(s)]
        if missing:
            try:
                fallback = self.tickers_map(missing)
                for sym in missing:
                    rate = fallback.get(sym, {}).get("funding_rate", 0.0)
                    series[sym] = [rate] if rate else []
            except Exception as exc:  # noqa: BLE001
                log.debug("funding fallback failed: %s", exc)

        self._funding = series
        self._funding_at = now
        return series

    def funding_rates(self, symbols: list[str]) -> dict[str, float]:
        """Latest funding rate per symbol (from the funding-rate history)."""
        series = self.funding_history(symbols)
        return {s: (series.get(s) or [0.0])[-1] for s in symbols}

    def funding_history_deep(self, symbols: list[str], days: int = 30) -> dict[str, list[tuple[float, float]]]:
        """Funding-rate history per symbol over `days`, as (time, rate) oldest-first.

        Used to backtest FundingFarmer against historical carry.
        """
        end = int(time.time())
        start = end - days * 24 * 3600
        out: dict[str, list[tuple[float, float]]] = {}

        def fetch(sym: str) -> tuple[str, list[tuple[float, float]]]:
            try:
                bars = self.client.candles(f"FUNDING:{sym}", resolution="1h", start_sec=start, end_sec=end) or []
                bars.sort(key=lambda b: b.get("time", 0))
                return sym, [(float(b["time"]), _f(b.get("close"))) for b in bars if b.get("close") is not None]
            except Exception as exc:  # noqa: BLE001
                log.debug("funding deep %s failed: %s", sym, exc)
                return sym, []

        workers = max(1, self.settings.fetch_workers)
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futures = {ex.submit(fetch, sym): sym for sym in symbols}
            for fut in as_completed(futures):
                sym, series = fut.result()
                out[sym] = series
        return out

    def candles(self, symbols: list[str], resolution: str, limit: int) -> dict[str, list[dict]]:
        """Most-recent `limit` candles per symbol, oldest-first.

        Delta returns candles newest-first, so we must sort ascending before
        slicing — otherwise the strategies would analyse week-old bars.
        """
        out: dict[str, list[dict]] = {}

        def fetch(sym: str) -> tuple[str, list[dict]]:
            try:
                bars = self.client.candles(sym, resolution=resolution) or []
                bars.sort(key=lambda b: b.get("time", 0))
                return sym, bars[-limit:]
            except Exception as exc:  # noqa: BLE001
                log.warning("candles %s %s failed: %s", sym, resolution, exc)
                return sym, []

        workers = max(1, self.settings.fetch_workers)
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futures = {ex.submit(fetch, sym): sym for sym in symbols}
            for fut in as_completed(futures):
                sym, bars = fut.result()
                out[sym] = bars
        return out

    def history_candles(self, symbols: list[str], resolution: str, days: int, limit: int = 4000) -> dict[str, list[dict]]:
        """A deep candle window (up to ~`days` back) per symbol, oldest-first.

        The REST history endpoint caps responses at 4000 candles, so `days` is a
        soft target — longer resolutions reach further back. Used for backtests.
        """
        end = int(time.time())
        start = end - days * 24 * 60 * 60
        out: dict[str, list[dict]] = {}

        def fetch(sym: str) -> tuple[str, list[dict]]:
            try:
                bars = self.client.candles(sym, resolution=resolution, start_sec=start, end_sec=end) or []
                bars.sort(key=lambda b: b.get("time", 0))
                return sym, bars[-limit:]
            except Exception as exc:  # noqa: BLE001
                log.warning("history candles %s %s failed: %s", sym, resolution, exc)
                return sym, []

        workers = max(1, self.settings.fetch_workers)
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futures = {ex.submit(fetch, sym): sym for sym in symbols}
            for fut in as_completed(futures):
                sym, bars = fut.result()
                out[sym] = bars
        return out

    def candles_since(
        self,
        symbols: list[str],
        resolution: str,
        start_sec: int,
        end_sec: int | None = None,
        limit: int = 2000,
    ) -> dict[str, list[dict]]:
        """Candles in [start_sec, end_sec], oldest-first, for exit reconstruction."""
        out: dict[str, list[dict]] = {}

        def fetch(sym: str) -> tuple[str, list[dict]]:
            try:
                bars = self.client.candles(sym, resolution=resolution, start_sec=start_sec, end_sec=end_sec) or []
                bars.sort(key=lambda b: b.get("time", 0))
                return sym, bars[-limit:]
            except Exception as exc:  # noqa: BLE001
                log.warning("candles %s %s failed: %s", sym, resolution, exc)
                return sym, []

        workers = max(1, self.settings.fetch_workers)
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futures = {ex.submit(fetch, sym): sym for sym in symbols}
            for fut in as_completed(futures):
                sym, bars = fut.result()
                out[sym] = bars
        return out
