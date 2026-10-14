"""Durable long-history cache for offline research.

Downloads candles (per timeframe) and funding history once and reuses them from
disk, keyed by (symbols, timeframe, days). A rate-limited/partial fetch is never
cached, so a bad pull cannot silently poison a research run.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from pathlib import Path

log = logging.getLogger(__name__)

DEFAULT_CACHE = ".lab_cache"
DEFAULT_TTL_HOURS = 12.0
PRUNE_AFTER_HOURS = 24.0 * 7


def _key(symbols: list[str], tag: str, days: int) -> str:
    blob = json.dumps([sorted(symbols), tag, days], sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def _fresh(path: Path, ttl_hours: float) -> bool:
    """A cache entry is usable only while it is younger than the TTL, so a
    research run never silently reuses stale candles/funding from days ago."""
    try:
        age = time.time() - path.stat().st_mtime
    except OSError:
        return False
    return age <= ttl_hours * 3600.0


def _prune(cache: Path, max_age_hours: float = PRUNE_AFTER_HOURS) -> None:
    """Drop cache files nobody has refreshed in a while, so a changing universe
    cannot grow `.lab_cache` without bound."""
    cutoff = time.time() - max_age_hours * 3600.0
    for p in cache.glob("*"):
        try:
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink()
        except OSError:
            continue


def _min_ok(n_good: int, n_symbols: int, frac: float) -> bool:
    return n_good >= max(1, int(n_symbols * frac))


def load(market, symbols: list[str], timeframes: tuple[str, ...] | list[str], days: int,
         cache_dir: str = DEFAULT_CACHE, ttl_hours: float = DEFAULT_TTL_HOURS) -> dict:
    """Return `{bars_by_tf, bars_by_sym, funding, timeframes}` for `symbols`,
    reading/writing a disk cache under `cache_dir`. Entries older than
    `ttl_hours` are refetched rather than reused."""
    timeframes = tuple(timeframes)
    cache = Path(cache_dir)
    cache.mkdir(parents=True, exist_ok=True)
    _prune(cache)

    bars_by_tf: dict[str, dict] = {}
    for tf in timeframes:
        path = cache / f"bars_{_key(symbols, tf, days)}_{days}_{tf}.json"
        if path.exists() and _fresh(path, ttl_hours):
            bars_by_tf[tf] = json.loads(path.read_text())
            log.info("history cache hit: %s %s (%d symbols)", tf, days, len(bars_by_tf[tf]))
            continue
        bars = market.history_candles(symbols, tf, days)
        good = sum(1 for v in bars.values() if len(v) >= 10)
        if not _min_ok(good, len(symbols), 0.5):
            raise RuntimeError(f"candle fetch looks rate-limited for {tf}: {good}/{len(symbols)}")
        path.write_text(json.dumps(bars))
        bars_by_tf[tf] = bars

    fpath = cache / f"funding_{_key(symbols, 'funding', days)}_{days}.json"
    if fpath.exists() and _fresh(fpath, ttl_hours):
        funding = json.loads(fpath.read_text())
    else:
        funding = market.funding_history_deep(symbols, days)
        if funding:
            fpath.write_text(json.dumps(funding))
    return {
        "bars_by_tf": bars_by_tf,
        "bars_by_sym": bars_by_tf.get(timeframes[0], {}) if timeframes else {},
        "funding": funding,
        "timeframes": list(timeframes),
    }
