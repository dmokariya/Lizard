"""Offline edge lab: run hypotheses against history and record verdicts.

Ties the existing replay (`run_backtest`), the purged walk-forward with seeded
random-entry nulls (`run_walk_forward`) and the multiple-testing statistics
(`stats.py`) into one reproducible run, then writes a supported/rejected verdict
back into the pre-registered hypothesis registry.

CLI:
    uv run python -m lizard.lab --days 120 --timeframes 15m,1h --top 20
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import logging
from datetime import datetime, timezone

from . import hypotheses
from .backtest import run_backtest, run_walk_forward
from .config import load_settings
from .history import DEFAULT_CACHE
from .history import load as load_history

log = logging.getLogger(__name__)

SLOW_TFS = ("30m", "1h", "2h", "4h", "1d")


def evaluate(settings, symbols, bars_by_sym, specs, *, funding=None, bars_by_tf=None,
             timeframes=None, spread_bps_by_sym=None, null_seeds: int = 8,
             min_dsr: float = 0.95, maker_settings=None) -> dict:
    """Run the standing hypotheses over the supplied history. `maker_settings`
    lets the maker book use a *measured* fill model instead of the configured
    prior, so the maker-vs-taker verdict reflects real fills."""
    tf = tuple(timeframes) if timeframes else (settings.backtest_resolution,)
    common = dict(funding_by_sym=funding, timeframes=tf, bars_by_tf=bars_by_tf,
                  spread_bps_by_sym=spread_bps_by_sym)
    taker_bt = run_backtest(settings, symbols, bars_by_sym, specs, fill_mode="taker", **common)
    maker_bt = run_backtest(maker_settings or settings, symbols, bars_by_sym, specs,
                            fill_mode="maker", **common)
    wfo = run_walk_forward(settings, symbols, bars_by_sym, specs, fill_mode="taker",
                           null_seeds=null_seeds, **common)
    return verdicts(taker_bt, maker_bt, wfo, min_dsr=min_dsr)


def _net(book: dict) -> dict[str, float]:
    return {n: (s or {}).get("net_pnl", 0.0) for n, s in (book.get("strategies") or {}).items()}


def verdicts(taker_bt: dict, maker_bt: dict, wfo: dict, min_dsr: float = 0.95) -> dict:
    """Turn the three books into supported/rejected verdicts per hypothesis."""
    strats = wfo.get("strategies") or {}

    def exp(name: str) -> float:
        return (strats.get(name) or {}).get("expectancy", 0.0)

    def dsr(name: str) -> float:
        return ((strats.get(name) or {}).get("multiple_testing") or {}).get("deflated_sharpe", 0.0)

    def beats(name: str) -> bool:
        return bool((strats.get(name) or {}).get("beats_null"))

    def credible(name: str) -> bool:
        return beats(name) and exp(name) > 0 and dsr(name) >= min_dsr

    funding_ok = credible("FundingCarry") or credible("FundingFarmer")
    cross_ok = credible("CrossSection")

    taker_net, maker_net = _net(taker_bt), _net(maker_bt)
    deltas = {n: maker_net[n] - taker_net.get(n, 0.0) for n in maker_net}
    maker_ok = any(maker_net[n] > 0 and deltas[n] > 0 for n in maker_net)

    slow_ok = False
    for st in strats.values():
        tfs = st.get("timeframes") or {}
        slow = [v["expectancy"] for k, v in tfs.items() if k in SLOW_TFS and v.get("trades")]
        fast = [v["expectancy"] for k, v in tfs.items() if k == "5m" and v.get("trades")]
        # Only meaningful when both a slow and a 5m bucket exist: the claim is
        # that slow survives where 5m does not, so 5m must have traded.
        if slow and fast and max(slow) > 0 and max(slow) > max(fast):
            slow_ok = True
            break

    results = {
        "funding_carry_edge": (
            "supported" if funding_ok else "rejected",
            f"FundingCarry exp {exp('FundingCarry'):+.4f}, DSR {dsr('FundingCarry'):.2f}, "
            f"beats_null {beats('FundingCarry')} | FundingFarmer exp {exp('FundingFarmer'):+.4f} "
            f"DSR {dsr('FundingFarmer'):.2f}"),
        "maker_beats_taker": (
            "supported" if maker_ok else "rejected",
            "; ".join(f"{n}: maker {maker_net[n]:+.1f} vs taker {taker_net.get(n, 0.0):+.1f}"
                      for n in sorted(deltas, key=lambda k: deltas[k], reverse=True)[:4]) or "no maker book"),
        "low_frequency_edge": (
            "supported" if slow_ok else "rejected",
            "a slow timeframe is positive and beats 5m" if slow_ok else "no slow-TF edge over 5m"),
        "cross_sectional_relative_value": (
            "supported" if cross_ok else "rejected",
            f"CrossSection exp {exp('CrossSection'):+.4f}, DSR {dsr('CrossSection'):.2f}, "
            f"beats_null {beats('CrossSection')}"),
    }
    return {
        "min_dsr": min_dsr,
        "null_seeds": wfo.get("null_seeds"),
        "multiple_testing": wfo.get("multiple_testing"),
        "results": results,
        "taker_net": {k: round(v, 2) for k, v in taker_net.items()},
        "maker_net": {k: round(v, 2) for k, v in maker_net.items()},
    }


def record(store, report: dict) -> None:
    """Write verdicts back into the pre-registered registry."""
    for name, (status, verdict) in report["results"].items():
        store.record_hypothesis(name, status, verdict=verdict)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Run the offline edge lab over cached history")
    ap.add_argument("--days", type=int, default=120)
    ap.add_argument("--timeframes", default="15m,1h")
    ap.add_argument("--top", type=int, default=20, help="universe size (by turnover)")
    ap.add_argument("--null-seeds", type=int, default=8)
    ap.add_argument("--min-dsr", type=float, default=0.95)
    ap.add_argument("--cache", default=DEFAULT_CACHE)
    ap.add_argument("--record", action="store_true", help="write verdicts to the registry")
    ap.add_argument("--measured-maker", action="store_true",
                    help="use the measured maker fill model instead of the prior")
    args = ap.parse_args()

    settings = load_settings()
    from . import backup
    from .engine import Engine  # local import keeps the CLI out of the import cycle
    lock = backup._acquire_db_lock(settings.db_path)
    if lock is None:
        print("Lizard is running (instance lock held) — use the dashboard's Edge Lab "
              "or stop the daemon before running the offline lab")
        return 1
    engine = Engine(settings, recover=False)
    try:
        engine.market.refresh_universe()
        symbols = engine.market.symbols()[: args.top]
        specs = engine.market.product_specs()
        timeframes = tuple(t.strip() for t in args.timeframes.split(",") if t.strip())
        maker_settings = None
        calibration = None
        if args.measured_maker:
            calibration = engine.maker_calibration()
            if calibration.get("ok"):
                maker_settings = dataclasses.replace(
                    settings, maker_fill_prob=calibration["fill_prob"],
                    maker_adverse_selection_bps=calibration["adverse_selection_bps"])
                log.info("measured maker: fill_prob=%.3f adverse=%.1fbps over %d quotes",
                         calibration["fill_prob"], calibration["adverse_selection_bps"],
                         calibration.get("snapshots", 0))
            else:
                log.warning("measured maker unavailable (%s); using configured prior",
                            calibration.get("error"))
        log.info("loading %dd history for %d symbols at %s", args.days, len(symbols), timeframes)
        data = load_history(engine.market, symbols, timeframes, args.days, cache_dir=args.cache)
        report = evaluate(settings, symbols, data["bars_by_sym"], specs,
                          funding=data["funding"], bars_by_tf=data["bars_by_tf"],
                          timeframes=timeframes, null_seeds=args.null_seeds,
                          min_dsr=args.min_dsr, maker_settings=maker_settings)
        if calibration is not None:
            report["maker_calibration"] = calibration
        report.update(at=datetime.now(timezone.utc).isoformat(), days=args.days,
                      timeframes=list(timeframes), symbols=len(symbols))
        hypotheses.seed(engine.store)
        if args.record:
            record(engine.store, report)
        engine.store.set_meta("lab_latest", json.dumps(report))
        print(json.dumps(report, indent=2))
        return 0
    finally:
        engine.close()
        lock.close()


if __name__ == "__main__":
    raise SystemExit(main())
