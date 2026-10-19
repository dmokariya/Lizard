"""Backtest sweep harness — caches bars/funding/regimes, records per-fill diagnostics.

Run: uv run python -m lizard.sweep
Safe to interrupt and rerun: completed variants are skipped (results live in
.sweep_cache/sweep_results.json, written incrementally) and every API fetch is
cached under .sweep_cache/, so reruns burn no quota.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import math
import os
import random
import re
import statistics
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

import numpy as np

import lizard.backtest as bt
from lizard import exits as exits_mod
from lizard import indicators as ind
from lizard.config import load_settings, settings_fingerprint
from lizard.engine import Engine
from lizard.strategies import STRATEGIES, Signal

logging.basicConfig(level=logging.WARNING)
log = logging.getLogger("sweep")

CACHE = Path(__file__).resolve().parent.parent / ".sweep_cache"
OUT = CACHE / "sweep_results.json"
SPREADS_FILE = CACHE / "spreads.json"

_Base = bt.PaperBroker


class RecBroker(_Base):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.fills: list = []

    def close(self, *a, **k):
        f = super().close(*a, **k)
        if f is not None:
            self.fills.append(f)
        return f


# Quantify the pessimistic stop assumption in scan_bars: when a single bar
# touches both the stop and the target, the exit is booked as a stop. We count
# stop-exits whose holding window touched the target at least once. The counting
# scanner is installed only for the duration of a variant (see run_variant), so
# importing this module never mutates the shared backtest module.
_orig_scan = exits_mod.scan_bars
_AMB = {"stop_exits": 0, "stop_but_target_touched": 0}


def _scan_counting(pos, bars, opened_ts, settings):
    res = _orig_scan(pos, bars, opened_ts, settings)
    _exit_ref, reason, _best, _worst, exit_t = res
    if reason == "stop" and exit_t is not None:
        _AMB["stop_exits"] += 1
        for b in bars:
            try:
                t = float(b.get("time", 0))
                h = float(b["high"])
                low = float(b["low"])
            except (KeyError, TypeError, ValueError):
                continue
            if t <= opened_ts or t > exit_t:
                continue
            if pos.side == "long":
                hit_stop, hit_target = low <= pos.stop_price, h >= pos.target_price
            else:
                hit_stop, hit_target = h >= pos.stop_price, low <= pos.target_price
            if hit_stop and hit_target:
                _AMB["stop_but_target_touched"] += 1
                break
    return res


def _hash(data) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:16]


def diag(broker: RecBroker) -> dict:
    reasons = Counter(f.reason for f in broker.fills)
    wins = [f.pnl for f in broker.fills if f.pnl > 0]
    losses = [f.pnl for f in broker.fills if f.pnl <= 0]
    by_strat: dict[str, Counter] = {}
    for f in broker.fills:
        by_strat.setdefault(f.strategy, Counter())[f.reason] += 1
    pnls = [f.pnl for f in broker.fills]
    notional_sum = sum(f.notional for f in broker.fills)
    return {
        "reasons": dict(reasons),
        "reasons_by_strategy": {k: dict(v) for k, v in sorted(by_strat.items())},
        "avg_win": round(statistics.mean(wins), 2) if wins else 0.0,
        "avg_loss": round(statistics.mean(losses), 2) if losses else 0.0,
        "win_loss_ratio": round(statistics.mean(wins) / abs(statistics.mean(losses)), 2) if wins and losses else None,
        "funding_total": round(sum(f.funding for f in broker.fills), 2),
        # Edge per dollar traded — the frequency-independent metric to compare
        # against the random-entry null.
        "net_bps": round(sum(pnls) / notional_sum * 10_000, 2) if notional_sum else 0.0,
        "exp_se": round(statistics.stdev(pnls) / math.sqrt(len(pnls)), 3) if len(pnls) > 1 else None,
        "stop_ambiguity": dict(_AMB),
    }


def summarize(res, broker: RecBroker) -> dict:
    strat = res["strategies"]
    tot = {"trades": 0, "net_pnl": 0.0, "gross_pnl": 0.0, "total_cost": 0.0, "wins": 0}
    per = {}
    for name, st in strat.items():
        tot["trades"] += st["trades"]
        tot["net_pnl"] += st["net_pnl"]
        tot["gross_pnl"] += st["gross_pnl"]
        tot["total_cost"] += st["total_cost"]
        tot["wins"] += st["wins"]
        per[name] = {
            "trades": st["trades"], "win_rate": round(st["win_rate"], 3),
            "net_pnl": round(st["net_pnl"], 1), "gross_pnl": round(st["gross_pnl"], 1),
            "expectancy": round(st["expectancy"], 3),
            "profit_factor": (None if st["profit_factor"] == float("inf") else round(st["profit_factor"], 2)),
            "avg_return_pct": round(st["avg_return_pct"], 3),
        }
    tot["win_rate"] = (tot["wins"] / tot["trades"]) if tot["trades"] else 0.0
    tot["expectancy"] = (tot["net_pnl"] / tot["trades"]) if tot["trades"] else 0.0
    return {"total": {k: (round(v, 2) if isinstance(v, float) else v) for k, v in tot.items()},
            "per_strategy": per, "diag": diag(broker)}


def fetch(eng: Engine, symbols: list[str], days: int, res: str) -> tuple[dict, dict]:
    """Fetch bars+funding, caching to disk keyed by (symbols hash, days, resolution).

    Raises on an obviously rate-limited fetch so an empty result never gets cached.
    """
    CACHE.mkdir(parents=True, exist_ok=True)
    key = _hash(symbols + [str(days), res])
    bars_file = CACHE / f"bars_{key}_{days}_{res}.json"
    fund_file = CACHE / f"funding_{key}_{days}.json"

    if bars_file.exists() and fund_file.exists():
        log.info("cache hit %s", key)
        return json.loads(bars_file.read_text()), json.loads(fund_file.read_text())

    bars = eng.market.history_candles(symbols, res, days)
    good = sum(1 for v in bars.values() if len(v) >= 10)
    if good < max(1, len(symbols) // 2):
        raise RuntimeError(f"candle fetch looks rate-limited: {good}/{len(symbols)} symbols returned bars")
    bars_file.write_text(json.dumps(bars))

    funding = eng.market.funding_history_deep(symbols, days)
    if sum(1 for v in funding.values() if v) < max(1, len(symbols) // 4):
        raise RuntimeError("funding fetch looks rate-limited")
    fund_file.write_text(json.dumps(funding))
    return bars, funding


def regimes_for(symbols: list[str], bars_by_sym: dict, days: int, res: str,
                trend_ma: int, settings) -> list[str]:
    """Breadth-vote regimes, matching the live engine and backtest default.

    The old single-reference detector made sweep evidence use a different
    regime gate than the app it was tuning.
    """
    key = _hash(symbols + [str(days), res])
    path = CACHE / f"regime_{key}_ma{trend_ma}_{days}_{res}.json"
    ref = symbols[0] if symbols else "BTCUSD"
    ref_bars = bars_by_sym.get(ref) or []
    if path.exists():
        arr = json.loads(path.read_text())
        if len(arr) == len(ref_bars):
            return arr
    rs = dataclasses.replace(settings, trend_ma=trend_ma)
    arr = bt._breadth_regimes(symbols, bars_by_sym, rs, ref)
    path.write_text(json.dumps(arr))
    return arr


def run_variant(label: str, settings, symbols, bars, specs, funding, regimes_arr,
                spread_bps_by_sym: dict[str, float] | None = None) -> dict:
    """Run one variant. Labels starting with "null " replace every strategy's
    signal with a coin-flip direction (same stops/targets/regime gates), so the
    result is the random-entry baseline the real strategies must beat. A label
    ending in " s<N>" sets the RNG seed — run several seeds per config, single
    null draws are noisy."""
    null = label.startswith("null ")
    seed = None
    if null:
        m = re.search(r" s(\d+)$", label)
        seed = int(m.group(1)) if m else 12345
    t0 = time.time()
    _AMB["stop_exits"] = 0
    _AMB["stop_but_target_touched"] = 0
    # Install the diagnostic scanner only for this run and restore it after, so
    # importing/running the harness never leaves a mutated shared module.
    # `scan_exit` lives in lizard.exits and calls that module's global
    # `scan_bars`; patching backtest.scan_bars (a mere re-export) did nothing.
    prev_scan = exits_mod.scan_bars
    exits_mod.scan_bars = _scan_counting
    try:
        holder: dict = {}
        res = bt.run_backtest(settings, symbols, bars, specs,
                              funding_by_sym=funding, _regimes=regimes_arr,
                              spread_bps_by_sym=spread_bps_by_sym, broker_out=holder,
                              broker_factory=RecBroker, null=null, seed=seed)
    finally:
        exits_mod.scan_bars = prev_scan
    broker = holder["broker"]
    return {"label": label, "secs": round(time.time() - t0, 1),
            "config_hash": settings_fingerprint(settings),
            **summarize(res, broker)}


def _null_signal(name: str, symbol: str, bars: list[dict], settings, rng=None) -> list:
    """Coin-flip direction with the same stop/target geometry the real strategy
    would have had (ATR stop; FundingFarmer keeps its wider funding stop)."""
    if len(bars) < settings.atr_period + 2:
        return []
    high = np.array([float(b["high"]) for b in bars])
    low = np.array([float(b["low"]) for b in bars])
    close = np.array([float(b["close"]) for b in bars])
    a = ind.atr(high, low, close, settings.atr_period)
    atr_val = float(a[-1]) if np.isfinite(a[-1]) else 0.0
    if atr_val <= 0:
        return []
    entry = float(close[-1])
    mult = settings.funding_stop_mult if name == "FundingFarmer" else settings.atr_stop_mult
    side = (rng or random).choice(["long", "short"])
    stop = entry - mult * atr_val if side == "long" else entry + mult * atr_val
    dist = abs(entry - stop)
    target = entry + settings.reward_risk * dist if side == "long" else entry - settings.reward_risk * dist
    return [Signal(name, symbol, side, entry, stop, target, "null random")]


def _null_walk_cross_section(symbols, bars_by_sym, settings, specs, regime_at,
                             per_strategy, per_regime, broker,
                             spread_bps_by_sym: dict[str, float] | None = None,
                             resolution: str | None = None,
                             rng: random.Random | None = None,
                             tuning: dict | None = None) -> None:
    """Copy of bt._walk_cross_section with the momentum ranks shuffled: identical
    sizing, exits and regime gates, zero information in the picks."""
    name = "CrossSection"
    cls = STRATEGIES[name]
    settings = dataclasses.replace(settings, **((tuning or {}).get(name) or {}))
    shuffle_rng = rng or random
    lb = settings.cross_sectional_lookback
    ref_sym = symbols[0] if symbols else None
    ref_bars = bars_by_sym.get(ref_sym) if ref_sym else []
    if not ref_bars:
        return
    tf_secs = bt.RES_SECONDS.get(resolution or settings.context_timeframe, 3600)
    idx: dict[str, dict[float, int]] = {}
    closes: dict[str, list[float]] = {}
    atrs: dict[str, list[float]] = {}
    for sym in symbols:
        bars = bars_by_sym.get(sym) or []
        idx[sym] = {float(b["time"]): j for j, b in enumerate(bars)}
        closes[sym] = [float(b["close"]) for b in bars]
        atrs[sym] = bt._atr_series(bars, settings.atr_period)

    free_after: dict[str, float] = {}
    for b in ref_bars:
        t = float(b["time"])
        entry_ts = t + tf_secs
        reg = regime_at(entry_ts)
        if not cls.regime_allows(reg):
            continue
        scored: list[tuple[float, str, float, float, float]] = []
        for sym in symbols:
            j = idx[sym].get(t)
            if j is None or j < lb + 1:
                continue
            cv = (specs.get(sym) or {}).get("contract_value", 1.0) or 1.0
            prev = closes[sym][j - lb]
            atr_val = atrs[sym][j]
            if prev <= 0 or atr_val <= 0:
                continue
            scored.append((closes[sym][j] / prev - 1.0, sym, closes[sym][j], atr_val, cv))
        if len(scored) < 2 * settings.cross_sectional_k:
            continue
        shuffle_rng.shuffle(scored)
        k = settings.cross_sectional_k
        picks = [(sym, "long", entry, entry - settings.atr_stop_mult * a, cv)
                 for _, sym, entry, a, cv in scored[:k]] + \
                [(sym, "short", entry, entry + settings.atr_stop_mult * a, cv)
                 for _, sym, entry, a, cv in scored[-k:]]
        for sym, side, entry, stop, cv in picks:
            if entry_ts <= free_after.get(sym, float("-inf")):
                continue
            if entry <= 0 or stop <= 0 or entry == stop:
                continue
            qty = int(settings.backtest_notional / (cv * entry))
            if qty < 1:
                continue
            dist = abs(entry - stop)
            target = entry + settings.reward_risk * dist if side == "long" else entry - settings.reward_risk * dist
            half_spread = bt._half_spread(entry, settings, (spread_bps_by_sym or {}).get(sym))
            bars_sym = bars_by_sym.get(sym) or []
            pos = broker.open(sym, name, side, qty, entry, stop, target, cv, "null random",
                              half_spread=half_spread, funding_rate=0.0,
                              trail_trigger_r=settings.trail_trigger_r,
                              trail_distance_r=settings.trail_distance_r)
            exit_ref, reason, best, worst, exit_t = bt._scan_exit(pos, bars_sym, entry_ts, settings,
                                                                  settings.max_holding_hours)
            free_after[sym] = exit_t if exit_t is not None else float("inf")
            if exit_ref is None:
                continue
            fill = broker.close(sym, exit_ref, reason)
            if fill is None:
                continue
            fill.mfe, fill.mae = bt.excursions(pos, best, worst)
            row = {"symbol": sym, "side": side, "pnl": fill.pnl, "gross_pnl": fill.gross_pnl,
                   "mfe": fill.mfe, "mae": fill.mae, "return_pct": fill.return_pct,
                   "notional": fill.notional, "reason": reason, "regime": reg, "opened_at": t}
            per_strategy.setdefault(name, []).append(row)
            per_regime.setdefault((name, reg), []).append(row)


# Random-entry null controls: same exits/sizing/regime gates, coin-flip
# direction. A strategy config "has edge" only if it beats its null.
COMBO = {"atr_stop_mult": 3.0, "reward_risk": 1.0,
         "trail_trigger_r": 2.5, "trail_distance_r": 1.5}
OLDBASE = {"reward_risk": 2.0, "trail_trigger_r": 1.5, "trail_distance_r": 1.0,
           "atr_stop_mult": 2.0, "min_risk_cost_mult": 5.0}

VARIANTS = [
    # The old 14d/15m baseline (explicit settings) versus the current defaults.
    ("oldbaseline", dict(OLDBASE)),
    ("newdefaults", {}),
    ("taker", {"fill_mode": "taker"}),
    ("atr 1.0", {"atr_stop_mult": 1.0}),
    ("atr 1.5", {"atr_stop_mult": 1.5}),
    ("atr 3.0", {"atr_stop_mult": 3.0}),
    ("atr 4.0", {"atr_stop_mult": 4.0}),
    ("rr 1.0", {"reward_risk": 1.0}),
    ("rr 1.5", {"reward_risk": 1.5}),
    ("rr 3.0", {"reward_risk": 3.0}),
    ("rr 4.0", {"reward_risk": 4.0}),
    ("mincost 0", {"min_risk_cost_mult": 0.0}),
    ("mincost 8", {"min_risk_cost_mult": 8.0}),
    ("hold 4h", {"max_holding_hours": 4.0}),
    ("hold 72h", {"max_holding_hours": 72.0}),
    ("xs_lb 10", {"cross_sectional_lookback": 10}),
    ("xs_lb 40", {"cross_sectional_lookback": 40}),
    ("trend_ma 50", {"trend_ma": 50}),
    ("trend_ma 100", {"trend_ma": 100}),
    ("trend_ma 300", {"trend_ma": 300}),
    ("trail early", {"trail_trigger_r": 0.5, "trail_distance_r": 0.5}),
    ("trail late", {"trail_trigger_r": 2.5, "trail_distance_r": 1.5}),
]

HORIZONS = [("15m", 30), ("1h", 30), ("1h", 90), ("4h", 90), ("1d", 180)]

# Follow-ups: do the best single levers compose, and do they hold on a different
# window/resolution (overfit check)? (label, res, days, setting changes)
EXTRA: list[tuple[str, str, int, dict[str, Any]]] = [
    ("rr1+trail late", "15m", 14, {"reward_risk": 1.0, "trail_trigger_r": 2.5, "trail_distance_r": 1.5}),
    ("atr3+rr1", "15m", 14, {"atr_stop_mult": 3.0, "reward_risk": 1.0}),
    ("atr3+rr1+trail late", "15m", 14, {"atr_stop_mult": 3.0, "reward_risk": 1.0,
                                        "trail_trigger_r": 2.5, "trail_distance_r": 1.5}),
    ("H 1h/90d trail late", "1h", 90, {"trail_trigger_r": 2.5, "trail_distance_r": 1.5}),
    ("H 1h/90d rr 1.0", "1h", 90, {"reward_risk": 1.0}),
    # Re-check the shipped defaults out-of-window (new config values).
    ("H 15m/30d newdefaults", "15m", 30, {}),
    ("H 1h/90d newdefaults", "1h", 90, {}),
]

# realcost labels substitute the measured per-symbol spreads in
# .sweep_cache/spreads.json (DB book snapshots + Corwin-Schultz) for the flat
# spread_bps guess.
EXTRA += [
    ("null combo", "15m", 14, dict(COMBO)),
    ("null oldbaseline", "15m", 14, dict(OLDBASE)),
    ("null combo 1h/90d", "1h", 90, dict(COMBO)),
    ("realcost combo maker", "15m", 14, dict(COMBO)),
    ("realcost combo taker", "15m", 14, {**COMBO, "fill_mode": "taker"}),
    # FundingFarmer null-robustness: extra seeds per window so the +2.9sigma gap
    # (14d/15m) can be judged against a null distribution, not one draw.
    ("null combo 15m/30d s1", "15m", 30, dict(COMBO)),
    ("null combo 15m/30d s42", "15m", 30, dict(COMBO)),
    ("null combo 1h/90d s1", "1h", 90, dict(COMBO)),
    ("null combo 1h/90d s42", "1h", 90, dict(COMBO)),
]


def main():
    # The harness is offline and must never migrate or recover the production
    # journal: run it against an isolated throwaway database.
    s = dataclasses.replace(load_settings(),
                            db_path=os.path.join(tempfile.mkdtemp(prefix="lizard-sweep-"), "sweep.db"))
    eng = Engine(s)
    CACHE.mkdir(parents=True, exist_ok=True)
    results: list[dict] = []
    done: dict[str, str | None] = {}
    if OUT.exists():
        try:
            results = json.loads(OUT.read_text())
            done = {r["label"]: r.get("config_hash") for r in results}
        except ValueError:
            results = []
    try:
        eng.market.refresh_universe(force=True)
        symbols = eng.market.symbols()
        specs = eng.market.product_specs()
        print(f"universe: {len(symbols)} symbols; {len(done)} labelled result(s) on disk",
              flush=True)

        spread_map: dict[str, float] | None = None
        if SPREADS_FILE.exists():
            spread_map = {k: float(v["bps"])
                          for k, v in json.loads(SPREADS_FILE.read_text())["symbols"].items()}

        def queue(label: str, settings, bars, funding, regimes_arr) -> None:
            fingerprint = settings_fingerprint(settings)
            if done.get(label) == fingerprint:
                return
            if label.startswith("realcost") and not spread_map:
                raise RuntimeError(f"{label}: {SPREADS_FILE} missing — run the spread estimator first")
            # A label reused after a config change must not keep stale numbers.
            results[:] = [r for r in results if r.get("label") != label]
            r = run_variant(label, settings, symbols, bars, specs, funding, regimes_arr,
                            spread_bps_by_sym=spread_map if label.startswith("realcost") else None)
            results.append(r)
            done[label] = fingerprint
            OUT.write_text(json.dumps(results, indent=2))
            t, d = r["total"], r["diag"]
            amb = d["stop_ambiguity"]
            print(f"{label:20s} trades={t['trades']:5d} net={t['net_pnl']:10.1f} "
                  f"gross={t['gross_pnl']:10.1f} cost={t['total_cost']:8.1f} "
                  f"win={t['win_rate']:.3f} exp={t['expectancy']:7.3f}±{d['exp_se']} "
                  f"bps={d['net_bps']:7.2f} wl={d['win_loss_ratio']} "
                  f"amb={amb['stop_but_target_touched']}/{amb['stop_exits']} "
                  f"{r['secs']:.0f}s", flush=True)

        DAYS, RES = 14, "15m"
        bars, funding = fetch(eng, symbols, DAYS, RES)
        base = dataclasses.replace(s, backtest_days=DAYS, backtest_resolution=RES)
        base_reg = regimes_for(symbols, bars, DAYS, RES, base.trend_ma, base)

        for label, changes in VARIANTS:
            reg = (regimes_for(symbols, bars, DAYS, RES, changes["trend_ma"], base)
                   if "trend_ma" in changes else base_reg)
            st = dataclasses.replace(base, **changes) if changes else base
            queue(label, st, bars, funding, reg)

        for res, days in HORIZONS:
            label = f"H {res}/{days}d"
            hb, hf = fetch(eng, symbols, days, res)
            hbase = dataclasses.replace(s, backtest_days=days, backtest_resolution=res)
            hreg = regimes_for(symbols, hb, days, res, hbase.trend_ma, hbase)
            queue(label, hbase, hb, hf, hreg)

        extra_data: dict[tuple[str, int], tuple[dict, dict, list[str], object]] = {}
        for label, res, days, changes in EXTRA:
            if (res, days) not in extra_data:
                eb, ef = fetch(eng, symbols, days, res)
                ebase = dataclasses.replace(s, backtest_days=days, backtest_resolution=res)
                ereg = regimes_for(symbols, eb, days, res, ebase.trend_ma, ebase)
                extra_data[(res, days)] = (eb, ef, ereg, ebase)
            eb, ef, ereg, ebase = extra_data[(res, days)]
            queue(label, dataclasses.replace(ebase, **changes), eb, ef, ereg)

        print("wrote", OUT, flush=True)
    finally:
        eng.close()


if __name__ == "__main__":
    main()
