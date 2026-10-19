from __future__ import annotations

import bisect
import logging
import math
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


def settlement_rate_sum(series: list[tuple[float, float]], start_ts: float, end_ts: float,
                        interval_hours: float = 8.0) -> float:
    """Sum the observed funding rate (percent) at each settlement crossed while a
    position was open. `series` is (time, rate%) oldest-first; the rate in effect
    at a boundary is the latest observation at or before it. This replaces
    extrapolating the entry-time rate across the whole hold."""
    if interval_hours <= 0 or not series or end_ts <= start_ts:
        return 0.0
    interval = interval_hours * 3600.0
    times = [t for t, _ in series]
    boundary = (math.floor(start_ts / interval) + 1) * interval
    total = 0.0
    while boundary <= end_ts:
        i = bisect.bisect_right(times, boundary) - 1
        if i >= 0:
            total += series[i][1]
        boundary += interval
    return total


class Market:
    """Delta market-data facade: liquid-universe discovery, candles, tickers."""

    def __init__(self, client: DeltaClient, settings: Settings) -> None:
        self.client = client
        self.settings = settings
        self._universe: list[dict] = []
        self._universe_at: datetime | None = None
        self._products: dict[str, dict] = {}
        self.last_universe_stats: dict = {}
        self._funding: dict[str, list[float]] = {}
        self._funding_series: dict[str, list[tuple[float, float]]] = {}
        self._funding_at: float = 0.0
        self._candles_cache: dict[tuple[str, str], tuple[float, list[dict]]] = {}
        self._tickers_raw: list[dict] = []
        self._tickers_at: float = 0.0
        self._tickers_ttl: float = 10.0

    _RES_SECONDS = {"1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800,
                    "1h": 3600, "2h": 7200, "4h": 14400, "6h": 21600,
                    "12h": 43200, "1d": 86400, "1w": 604800}

    def _raw_tickers(self, force: bool = False) -> list[dict]:
        """One tickers fetch shared by universe refresh and the per-pass ticker
        map within a short TTL, so a refresh pass does not download twice."""
        now = time.monotonic()
        if not force and self._tickers_raw and (now - self._tickers_at) < self._tickers_ttl:
            return self._tickers_raw
        data = self.client.tickers() or []
        self._tickers_raw = data
        self._tickers_at = now
        return data

    def _candle_ttl(self, resolution: str) -> float:
        if self.settings.candle_cache_seconds > 0:
            return float(self.settings.candle_cache_seconds)
        return max(60.0, self._RES_SECONDS.get(resolution, 900) / 4.0)

    def refresh_universe(self, force: bool = False) -> list[dict]:
        now = datetime.now(timezone.utc)
        if (
            not force
            and self._universe
            and self._universe_at is not None
            and (now - self._universe_at).total_seconds() < self.settings.universe_refresh_seconds
        ):
            return self._universe

        tickers = self._raw_tickers(force=True)
        self.ensure_products(force=True)
        tickers = [{**t, **{k: v for k, v in self._products.get(str(t.get("symbol") or ""), {}).items()
                           if k in ("contract_type", "contract_value", "tick_size", "id")},
                    "product_id": self._products.get(str(t.get("symbol") or ""), {}).get(
                        "id", t.get("product_id")),
                    "product_trading_status": self._products.get(str(t.get("symbol") or ""), {}).get(
                        "trading_status", t.get("product_trading_status"))}
                   for t in tickers]
        perps = [t for t in tickers if t.get("contract_type") in self.settings.contract_types]
        operational = [t for t in perps if t.get("product_trading_status") == "operational"]
        rows: list[dict] = []
        for t in operational:
            symbol = t.get("symbol") or ""
            turnover = _f(t.get("turnover_usd"))
            if turnover < self.settings.min_turnover_usd or _f(t.get("contract_value")) <= 0:
                continue
            rows.append({
                "symbol": symbol,
                "product_id": t.get("product_id"),
                "contract_value": _f(t.get("contract_value")),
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

    def ensure_products(self, force: bool = False) -> list[dict]:
        """Load and cache the full product registry (cursor-paginated).

        Available before universe discovery so a first-pass live reconciliation
        has contract multipliers instead of failing on an empty registry.
        """
        if self._products and not force:
            return list(self._products.values())
        products = self.client.products_all(page_size=100)
        if not isinstance(products, list):
            raise ValueError("invalid products registry")
        self._products = {p["symbol"]: p for p in products if p.get("symbol")}
        return products

    def symbols(self) -> list[str]:
        return [u["symbol"] for u in self._universe]

    def product_specs(self) -> dict[str, dict]:
        return {sym: {**p, "product_id": p.get("id"), "contract_value": _f(p.get("contract_value"))}
                for sym, p in self._products.items() if _f(p.get("contract_value")) > 0}


    def tickers_map(self, symbols: list[str] | None = None) -> dict[str, dict]:
        tickers = self._raw_tickers()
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

    def _funding_timed(self, symbols: list[str], resolution: str = "1h",
                       limit: int = 100) -> dict[str, list[tuple[float, float]]]:
        """(time, rate%) funding history per symbol, oldest-first, cached."""
        now = time.monotonic()
        if self._funding_series and (now - self._funding_at) < self.settings.funding_refresh_seconds:
            return {s: self._funding_series.get(s, []) for s in symbols}

        series: dict[str, list[tuple[float, float]]] = {}

        def fetch(sym: str) -> tuple[str, list[tuple[float, float]]]:
            try:
                bars = self.client.candles(f"FUNDING:{sym}", resolution=resolution) or []
                bars.sort(key=lambda b: b.get("time", 0))
                pairs = [(float(b["time"]), _f(b.get("close")))
                         for b in bars if b.get("close") is not None]
                if pairs:
                    return sym, pairs[-limit:]
            except Exception as exc:  # noqa: BLE001
                log.debug("funding history %s failed: %s", sym, exc)
            return sym, []

        workers = max(1, self.settings.fetch_workers)
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futures = {ex.submit(fetch, sym): sym for sym in symbols}
            for fut in as_completed(futures):
                sym, pairs = fut.result()
                series[sym] = pairs

        missing = [s for s in symbols if not series.get(s)]
        if missing:
            try:
                fallback = self.tickers_map(missing)
                stamp = time.time()
                for sym in missing:
                    rate = fallback.get(sym, {}).get("funding_rate", 0.0)
                    series[sym] = [(stamp, rate)] if rate else []
            except Exception as exc:  # noqa: BLE001
                log.debug("funding fallback failed: %s", exc)

        self._funding_series = series
        self._funding = {s: [r for _, r in pairs] for s, pairs in series.items()}
        self._funding_at = now
        return series

    def funding_history(self, symbols: list[str], resolution: str = "1h", limit: int = 100) -> dict[str, list[float]]:
        """Recent funding-rate history per symbol (rates only), oldest-first."""
        series = self._funding_timed(symbols, resolution, limit)
        return {s: [r for _, r in series.get(s, [])] for s in symbols}

    def funding_series_cached(self, symbols: list[str]) -> dict[str, list[tuple[float, float]]]:
        """Cached-only funding series (no fetch). Used on the close path, where
        the universe was already fetched this pass — avoids network calls while
        closing positions."""
        return {s: self._funding_series.get(s, []) for s in symbols}

    def funding_history_deep(self, symbols: list[str], days: int = 30) -> dict[str, list[tuple[float, float]]]:
        """Funding-rate history per symbol over `days`, as (time, rate) oldest-first.

        Used to backtest FundingFarmer against historical carry. Chunked like
        price candles: a 90-180 day 1h request exceeds the provider's response
        cap and used to truncate the series silently.
        """
        end = int(time.time())
        start = end - days * 24 * 3600
        out: dict[str, list[tuple[float, float]]] = {}

        def fetch(sym: str) -> tuple[str, list[tuple[float, float]]]:
            try:
                bars = self._candles_chunked(f"FUNDING:{sym}", "1h", start, end)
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
        slicing — otherwise the strategies would analyse week-old bars. Cached
        per (resolution, symbol) for `_candle_ttl` so the daemon does not
        re-download the whole universe every pass (quota); exits use
        `candles_since`, which is never cached.
        """
        ttl = self._candle_ttl(resolution)
        now = time.monotonic()
        out: dict[str, list[dict]] = {}
        missing: list[str] = []
        for sym in symbols:
            hit = self._candles_cache.get((resolution, sym))
            if hit and now - hit[0] < ttl:
                out[sym] = hit[1]
            else:
                missing.append(sym)

        def fetch(sym: str) -> tuple[str, list[dict]]:
            try:
                end = int(time.time())
                bars = self.client.candles(sym, resolution=resolution,
                                           start_sec=end - (limit + 2) * self._RES_SECONDS[resolution],
                                           end_sec=end) or []
                bars.sort(key=lambda b: b.get("time", 0))
                return sym, bars[-limit:]
            except Exception as exc:  # noqa: BLE001
                log.warning("candles %s %s failed: %s", sym, resolution, exc)
                return sym, []

        if missing:
            workers = max(1, self.settings.fetch_workers)
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futures = {ex.submit(fetch, sym): sym for sym in missing}
                for fut in as_completed(futures):
                    sym, bars = fut.result()
                    out[sym] = bars
                    if bars:
                        self._candles_cache[(resolution, sym)] = (now, bars)

        # Drop entries well past their TTL so the cache stays bounded.
        cutoff = now - max(ttl * 4.0, 600.0)
        for key in [k for k, v in self._candles_cache.items() if v[0] < cutoff]:
            self._candles_cache.pop(key, None)
        return out

    def history_candles(self, symbols, resolution, days, limit=0):
        end = int(time.time())
        return self.candles_since(symbols, resolution, end - days * 86400, end, limit=limit)

    def _candles_chunked(self, sym: str, resolution: str, start_sec: int, end_sec: int) -> list[dict]:
        """All candles in [start, end], chunked under the provider's bar cap."""
        seconds = self._RES_SECONDS[resolution]
        cursor = int(start_sec)
        by_time: dict[float, dict] = {}
        while cursor < end_sec:
            chunk_end = min(end_sec, cursor + 1900 * seconds)
            chunk = self.client.candles(sym, resolution=resolution,
                                        start_sec=cursor, end_sec=chunk_end) or []
            for bar in chunk:
                by_time[float(bar["time"])] = bar
            cursor = chunk_end
        return [by_time[t] for t in sorted(by_time)]

    def candles_since(
        self,
        symbols: list[str],
        resolution: str,
        start_sec: int,
        end_sec: int | None = None,
        limit: int = 0,
    ) -> dict[str, list[dict]]:
        """Candles in [start_sec, end_sec], oldest-first, for exit reconstruction."""
        out: dict[str, list[dict]] = {}
        end = end_sec or int(time.time())

        def fetch(sym: str) -> tuple[str, list[dict]]:
            try:
                if start_sec >= end:
                    return sym, []
                bars = self._candles_chunked(sym, resolution, start_sec, end)
                return sym, bars[-limit:] if limit else bars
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

    def candles_since_map(
        self,
        symbols: list[str],
        resolution: str,
        starts: dict[str, int],
        end_sec: int | None = None,
        limit: int = 0,
    ) -> dict[str, list[dict]]:
        """Per-symbol start times, so exit management only refetches new bars.

        Delegates to `candles_since` per symbol so the public method remains
        the single fetch seam (and is monkeypatchable in tests).
        """
        out: dict[str, list[dict]] = {}
        end = end_sec or int(time.time())
        for sym in symbols:
            start = int(starts.get(sym, end))
            if start >= end:
                out[sym] = []
                continue
            out[sym] = self.candles_since([sym], resolution, start, end).get(sym, [])
        return out
