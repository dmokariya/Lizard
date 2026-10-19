import bisect
import dataclasses
import logging
import math
import random
from collections import Counter
from datetime import datetime, timezone
from typing import Any

import numpy as np

from . import indicators as ind
from . import stats as lab_stats
from .config import Settings
from .execution import MODEL_VERSION, RES_SECONDS
from .exits import excursions, scan_exit
from .market import settlement_rate_sum
from .paper import PaperBroker
from .regime import detect as _detect_regime
from .regime import detect_series, vote_labels
from .strategies import STRATEGIES

# Re-exported so sweep harness can monkeypatch without importing regime directly
detect_regime = _detect_regime


def _breadth_regimes(symbols: list[str], bars_by_sym: dict, settings: Settings,
                     ref: str, max_symbols: int = 30) -> list[str]:
    """Time-varying market regime for the replay, using the same breadth vote as
    the live engine (`regime.detect_market`) instead of a single reference
    symbol. Per-symbol labels are computed once (`detect_series`), then voted at
    each reference bar, so live and backtest gate strategies identically.
    """
    ref_bars = bars_by_sym.get(ref) or []
    ref_times = [float(b["time"]) for b in ref_bars]
    series: list[tuple[list[float], list[str | None]]] = []
    for sym in symbols[:max_symbols]:
        bars = bars_by_sym.get(sym) or []
        if len(bars) <= settings.trend_ma:
            continue
        series.append(([float(b["time"]) for b in bars], detect_series(bars, settings)))
    out: list[str] = []
    for t in ref_times:
        labels: list[str] = []
        for times, labels_for_sym in series:
            j = bisect.bisect_right(times, t) - 1
            if j < 0:
                continue
            label = labels_for_sym[j]
            if label:
                labels.append(label)
        out.append(vote_labels(labels) if labels else "neutral")
    return out

log = logging.getLogger(__name__)

# Candle-driven strategies that can be replayed over history. OrderFlow needs
# live top-of-book sizes and FundingFarmer needs aligned funding history, so
# both are excluded from this walk-forward replay.
_BACKTEST_STRATEGIES = (
    "MomentumRider", "GoldenCross", "BreakoutBlitz", "ReversionReaper",
    "RSISwing", "SqueezePlay", "VolumeVortex", "TrendTrail",
    "LiquiditySweep", "VolumeProfile", "AnchoredVWAP",
)


def _regime_allows(cls, regime: str) -> bool:
    fn = getattr(cls, "regime_allows", None)
    if fn is not None:
        return bool(fn(regime))
    regimes = getattr(cls, "regimes", ())
    return not regimes or regime == "neutral" or regime in regimes


def _round_trip(settings: Settings, spread_bps: float | None = None) -> float:
    sb = settings.spread_bps if spread_bps is None else spread_bps
    return 2.0 * settings.taker_fee + 2.0 * (settings.slippage_bps / 10_000.0) + sb / 10_000.0


def _half_spread(entry: float, settings: Settings, spread_bps: float | None = None) -> float:
    sb = settings.spread_bps if spread_bps is None else spread_bps
    return entry * sb / 10_000.0 / 2.0


def _scan_exit(pos, bars: list[dict], opened_ts: float, settings: Settings, max_hold_hours: float):
    """Exit determination including the max-holding time-out.

    Reuses `scan_bars` for stop/target/trail, then forces a "time" exit at
    `opened_ts + max_hold_hours` when no level is hit first.
    """
    return scan_exit(pos, bars, opened_ts, settings, max_hold_hours)


def _funding_cost(pos, series, start, end, settings):
    if not series:
        return None
    pct = settlement_rate_sum(series, start, end, settings.funding_interval_hours)
    return pct / 100 * pos.notional * (1 if pos.side == "long" else -1)


def _stats(rows: list[dict]) -> dict:
    trades = len(rows)
    if not trades:
        return {"trades": 0, "wins": 0, "losses": 0, "win_rate": 0.0, "expectancy": 0.0,
                "profit_factor": 0.0, "avg_capture": 0.0, "gross_pnl": 0.0, "net_pnl": 0.0,
                "avg_mfe": 0.0, "avg_mae": 0.0, "avg_return_pct": 0.0, "total_cost": 0.0,
                "reasons": {}, "avg_win": 0.0, "avg_loss": 0.0, "win_loss_ratio": None}
    wins = sum(1 for r in rows if r["pnl"] > 0)
    gross_win = sum(r["pnl"] for r in rows if r["pnl"] > 0)
    gross_loss = sum(r["pnl"] for r in rows if r["pnl"] < 0)
    net = sum(r["pnl"] for r in rows)
    gross = sum(r["gross_pnl"] for r in rows)
    # Aggregate capture (SUM pnl / SUM mfe over mfe>0) is robust; an average of
    # pnl/mfe ratios explodes when mfe is tiny.
    mfe_rows = [r for r in rows if r["mfe"] > 0]
    sum_mfe = sum(r["mfe"] for r in mfe_rows)
    capture = (sum(r["pnl"] for r in mfe_rows) / sum_mfe) if sum_mfe > 0 else 0.0
    win_pnls = [r["pnl"] for r in rows if r["pnl"] > 0]
    loss_pnls = [r["pnl"] for r in rows if r["pnl"] <= 0]
    avg_win = (sum(win_pnls) / len(win_pnls)) if win_pnls else 0.0
    avg_loss = (sum(loss_pnls) / len(loss_pnls)) if loss_pnls else 0.0
    wl_ratio = (avg_win / abs(avg_loss)) if avg_win and avg_loss else None
    return {
        "trades": trades,
        "wins": wins,
        "losses": trades - wins,
        "win_rate": wins / trades,
        "expectancy": net / trades,
        "profit_factor": (abs(gross_win) / abs(gross_loss)) if gross_loss < 0 else float("inf"),
        "avg_capture": capture,
        "gross_pnl": gross,
        "net_pnl": net,
        "avg_mfe": sum(r["mfe"] for r in rows) / trades,
        "avg_mae": sum(r["mae"] for r in rows) / trades,
        "avg_return_pct": sum(r["return_pct"] for r in rows) / trades,
        "total_cost": gross - net,
        "reasons": dict(Counter(r["reason"] for r in rows)),
        "avg_win": round(avg_win, 2),
        "avg_loss": round(avg_loss, 2),
        "win_loss_ratio": round(wl_ratio, 2) if wl_ratio is not None else None,
    }


def _walk_strategy(name: str, cls, sym: str, bars_by_tf: dict, settings: Settings, specs: dict,
                   regime_at, per_strategy: dict, per_regime: dict, broker: PaperBroker,
                   spread_bps_by_sym: dict[str, float] | None = None,
                   signal_fn=None, timeframes: tuple[str, ...] | None = None,
                   per_timeframe: dict | None = None,
                   tuning: dict | None = None) -> None:
    """Replay one strategy for one symbol, mirroring the live `_evaluate` loop.

    The clock is the shortest timeframe; at each closed bar the timeframes are
    tried in order and the first signal that clears the cost gate fires, exactly
    as the live engine picks between bar sizes. Exits are scanned on the clock
    bars (the finest available), and each trade is tagged with its timeframe.
    """
    timeframes = tuple(timeframes) if timeframes else (settings.backtest_resolution,)
    clock_tf = timeframes[0]
    clock = bars_by_tf.get(clock_tf) or []
    if not clock:
        return
    cv = (specs.get(sym) or {}).get("contract_value", 1.0) or 1.0
    sym_bps = (spread_bps_by_sym or {}).get(sym)
    bl = settings.bar_limit
    tf_bars = {tf: (bars_by_tf.get(tf) or []) for tf in timeframes}
    tf_times = {tf: [float(b.get("time", 0)) for b in tf_bars[tf]] for tf in timeframes}
    tf_secs = {tf: RES_SECONDS[tf] for tf in timeframes}
    tf_settings = {}
    for tf in timeframes:
        overrides = (tuning or {}).get((name, tf)) or (tuning or {}).get(name) or {}
        tf_settings[tf] = (dataclasses.replace(settings, **overrides)
                           if overrides else settings)
    free_after = float("-inf")
    for i in range(len(clock)):
        t = float(clock[i].get("time", 0)) + tf_secs[clock_tf]
        if t <= free_after:
            continue
        reg = regime_at(t)
        if not _regime_allows(cls, reg):
            continue
        fired = None
        for tf in timeframes:
            times = tf_times[tf]
            if not times:
                continue
            j = bisect.bisect_right(times, t - tf_secs[tf]) - 1
            if j < 0:
                continue
            window = tf_bars[tf][max(0, j + 1 - bl):j + 1]
            if not window:
                continue
            tf_cfg = tf_settings[tf]
            try:
                if signal_fn is not None:
                    sigs = signal_fn(name, sym, window, tf_cfg)
                else:
                    sigs = cls().generate(sym, window, tf_cfg, context=None)
            except Exception:  # noqa: BLE001
                continue
            if not sigs:
                continue
            sig = sigs[0]
            entry = float(sig.entry_price)
            stop = float(sig.stop_price)
            if entry <= 0 or stop <= 0 or entry == stop:
                continue
            dist = abs(entry - stop)
            if tf_cfg.min_risk_cost_mult > 0 and dist / entry < tf_cfg.min_risk_cost_mult * _round_trip(tf_cfg, sym_bps):
                continue
            fired = (tf, sig, tf_cfg)
            break
        if fired is None:
            continue
        tf, sig, tf_cfg = fired
        entry = float(sig.entry_price)
        stop = float(sig.stop_price)
        qty = int(settings.backtest_notional / (cv * entry))
        if qty < 1:
            continue
        half_spread = _half_spread(entry, settings, sym_bps)
        pos = broker.open(sym, name, sig.side, qty, entry, stop, sig.target_price, cv, sig.reason,
                          half_spread=half_spread, funding_rate=0.0, timeframe=tf,
                          trail_trigger_r=tf_cfg.trail_trigger_r,
                          trail_distance_r=tf_cfg.trail_distance_r)
        pos.opened_at = datetime.fromtimestamp(t, timezone.utc).isoformat()
        exit_ref, reason, best, worst, exit_t = _scan_exit(pos, clock, t, settings, settings.max_holding_hours)
        free_after = exit_t if exit_t is not None else float("inf")
        if exit_ref is None:
            continue
        fill = broker.close(sym, exit_ref, reason,
                            closed_at=datetime.fromtimestamp(exit_t, timezone.utc).isoformat(),
                            funding_cost=_funding_cost(pos, getattr(broker, "funding_by_sym", {}).get(sym), t, exit_t, settings))
        if fill is None:
            continue
        fill.mfe, fill.mae = excursions(pos, best, worst)
        row = {"symbol": sym, "side": pos.side, "pnl": fill.pnl, "gross_pnl": fill.gross_pnl,
               "mfe": fill.mfe, "mae": fill.mae, "return_pct": fill.return_pct,
               "notional": fill.notional, "reason": reason, "regime": reg,
               "timeframe": tf, "opened_at": t, "closed_at": exit_t}
        per_strategy.setdefault(name, []).append(row)
        per_regime.setdefault((name, reg), []).append(row)
        if per_timeframe is not None:
            per_timeframe.setdefault((name, tf), []).append(row)


def _atr_series(bars: list[dict], period: int) -> list[float]:
    if len(bars) < period:
        return [0.0] * len(bars)
    high = np.array([b["high"] for b in bars], dtype=float)
    low = np.array([b["low"] for b in bars], dtype=float)
    close = np.array([b["close"] for b in bars], dtype=float)
    a = ind.atr(high, low, close, period)
    return [float(x) if not np.isnan(x) else 0.0 for x in a]


def _walk_cross_section(symbols: list[str], bars_by_sym: dict, settings: Settings, specs: dict,
                        regime_at, per_strategy: dict, per_regime: dict, broker: PaperBroker,
                        spread_bps_by_sym: dict[str, float] | None = None,
                        resolution: str | None = None,
                        tuning: dict | None = None) -> None:
    name = "CrossSection"
    cls = STRATEGIES[name]
    settings = dataclasses.replace(settings, **((tuning or {}).get(name) or {}))
    lb = settings.cross_sectional_lookback
    ref_sym = symbols[0] if symbols else None
    ref_bars = bars_by_sym.get(ref_sym) if ref_sym else []
    if not ref_bars:
        return
    tf_secs = RES_SECONDS.get(resolution or settings.context_timeframe, 3600)
    idx: dict[str, dict[float, int]] = {}
    closes: dict[str, list[float]] = {}
    atrs: dict[str, list[float]] = {}
    for sym in symbols:
        bars = bars_by_sym.get(sym) or []
        idx[sym] = {float(b["time"]): j for j, b in enumerate(bars)}
        closes[sym] = [float(b["close"]) for b in bars]
        atrs[sym] = _atr_series(bars, settings.atr_period)

    free_after: dict[str, float] = {}
    for b in ref_bars:
        t = float(b["time"])
        # The decision is made on this bar's close (t + tf_secs); the entry bar
        # must then be excluded from the exit scan or its own range would be
        # read before the fill could have happened.
        entry_ts = t + tf_secs
        reg = regime_at(entry_ts)
        if not _regime_allows(cls, reg):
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
            ret = closes[sym][j] / prev - 1.0
            scored.append((ret, sym, closes[sym][j], atr_val, cv))
        if len(scored) < 2 * settings.cross_sectional_k:
            continue
        scored.sort(key=lambda x: x[0])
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
            dist = abs(entry - stop)
            if settings.min_risk_cost_mult > 0 and \
                    dist / entry < settings.min_risk_cost_mult * _round_trip(settings, (spread_bps_by_sym or {}).get(sym)):
                continue
            qty = int(settings.backtest_notional / (cv * entry))
            if qty < 1:
                continue
            target = entry + settings.reward_risk * dist if side == "long" else entry - settings.reward_risk * dist
            half_spread = _half_spread(entry, settings, (spread_bps_by_sym or {}).get(sym))
            bars_sym = bars_by_sym.get(sym) or []
            pos = broker.open(sym, name, side, qty, entry, stop, target, cv, "relative momentum",
                              half_spread=half_spread, funding_rate=0.0,
                              trail_trigger_r=settings.trail_trigger_r,
                              trail_distance_r=settings.trail_distance_r)
            pos.opened_at = datetime.fromtimestamp(entry_ts, timezone.utc).isoformat()
            exit_ref, reason, best, worst, exit_t = _scan_exit(pos, bars_sym, entry_ts, settings, settings.max_holding_hours)
            free_after[sym] = exit_t if exit_t is not None else float("inf")
            if exit_ref is None:
                continue
            fill = broker.close(sym, exit_ref, reason,
                            closed_at=datetime.fromtimestamp(exit_t, timezone.utc).isoformat(),
                            funding_cost=_funding_cost(pos, getattr(broker, "funding_by_sym", {}).get(sym), t, exit_t, settings))
            if fill is None:
                continue
            fill.mfe, fill.mae = excursions(pos, best, worst)
            row = {"symbol": sym, "side": side, "pnl": fill.pnl, "gross_pnl": fill.gross_pnl,
                   "mfe": fill.mfe, "mae": fill.mae, "return_pct": fill.return_pct,
                   "notional": fill.notional, "reason": reason, "regime": reg, "opened_at": t, "closed_at": exit_t}
            per_strategy.setdefault(name, []).append(row)
            per_regime.setdefault((name, reg), []).append(row)


def _walk_funding_carry(symbols: list[str], bars_by_sym: dict, funding_by_sym: dict, settings: Settings,
                        specs: dict, regime_at, per_strategy: dict, per_regime: dict, broker: PaperBroker,
                        spread_bps_by_sym: dict[str, float] | None = None,
                        null: bool = False, rng=None, resolution: str | None = None,
                        tuning: dict | None = None) -> None:
    """Market-neutral funding carry: rank the universe by funding as of each bar,
    short the highest and long the lowest, hold to the max horizon."""
    name = "FundingCarry"
    cls = STRATEGIES[name]
    settings = dataclasses.replace(settings, **((tuning or {}).get(name) or {}))
    ref_sym = symbols[0] if symbols else None
    ref_bars = bars_by_sym.get(ref_sym) if ref_sym else []
    if not ref_bars or not funding_by_sym:
        return
    tf_secs = RES_SECONDS.get(resolution or settings.context_timeframe, 3600)
    f_times = {s: [float(t) for t, _ in (funding_by_sym.get(s) or [])] for s in symbols}
    f_rates = {s: [float(r) for _, r in (funding_by_sym.get(s) or [])] for s in symbols}
    idx: dict[str, dict[float, int]] = {}
    closes: dict[str, list[float]] = {}
    atrs: dict[str, list[float]] = {}
    for sym in symbols:
        bars = bars_by_sym.get(sym) or []
        idx[sym] = {float(b["time"]): j for j, b in enumerate(bars)}
        closes[sym] = [float(b["close"]) for b in bars]
        atrs[sym] = _atr_series(bars, settings.atr_period)

    free_after: dict[str, float] = {}
    for b in ref_bars:
        t = float(b["time"])
        entry_ts = t + tf_secs
        reg = regime_at(entry_ts)
        if cls.regimes and reg != "neutral" and reg not in cls.regimes:
            continue
        scored: list[tuple[float, str, float, float, float]] = []
        for sym in symbols:
            ft = f_times.get(sym) or []
            if not ft:
                continue
            jf = bisect.bisect_right(ft, entry_ts) - 1
            if jf < 0:
                continue
            j = idx[sym].get(t)
            if j is None or j < settings.atr_period + 1:
                continue
            atr_val = atrs[sym][j]
            if atr_val <= 0 or closes[sym][j] <= 0:
                continue
            cv = (specs.get(sym) or {}).get("contract_value", 1.0) or 1.0
            scored.append((f_rates[sym][jf], sym, closes[sym][j], atr_val, cv))
        if len(scored) < 2 * settings.cross_sectional_k:
            continue
        if null and rng is not None:
            # Zero-information control: randomise which symbols are picked before
            # the rank slice, mirroring the CrossSection null. Shuffling `picks`
            # after the fact leaves the funding ranking intact.
            rng.shuffle(scored)
        else:
            scored.sort(key=lambda x: x[0])
        k = settings.cross_sectional_k
        picks = [(sym, "long", entry, entry - settings.atr_stop_mult * a, cv)
                 for _, sym, entry, a, cv in scored[:k]] + \
                [(sym, "short", entry, entry + settings.atr_stop_mult * a, cv)
                 for _, sym, entry, a, cv in scored[-k:]]
        for sym, side, entry, stop, cv in picks:
            if entry_ts <= free_after.get(sym, float("-inf")) or entry <= 0 or stop <= 0 or entry == stop:
                continue
            dist = abs(entry - stop)
            if settings.min_risk_cost_mult > 0 and \
                    dist / entry < settings.min_risk_cost_mult * _round_trip(settings, (spread_bps_by_sym or {}).get(sym)):
                continue
            qty = int(settings.backtest_notional / (cv * entry))
            if qty < 1:
                continue
            target = entry + settings.reward_risk * dist if side == "long" else entry - settings.reward_risk * dist
            half_spread = _half_spread(entry, settings, (spread_bps_by_sym or {}).get(sym))
            bars_sym = bars_by_sym.get(sym) or []
            pos = broker.open(sym, name, side, qty, entry, stop, target, cv, "funding carry",
                              half_spread=half_spread, funding_rate=0.0,
                              trail_trigger_r=settings.trail_trigger_r,
                              trail_distance_r=settings.trail_distance_r)
            pos.opened_at = datetime.fromtimestamp(entry_ts, timezone.utc).isoformat()
            exit_ref, reason, best, worst, exit_t = _scan_exit(pos, bars_sym, entry_ts, settings, settings.max_holding_hours)
            free_after[sym] = exit_t if exit_t is not None else float("inf")
            if exit_ref is None:
                continue
            fill = broker.close(sym, exit_ref, reason,
                                closed_at=datetime.fromtimestamp(exit_t, timezone.utc).isoformat(),
                                funding_cost=_funding_cost(pos, getattr(broker, "funding_by_sym", {}).get(sym), entry_ts, exit_t, settings))
            if fill is None:
                continue
            fill.mfe, fill.mae = excursions(pos, best, worst)
            row = {"symbol": sym, "side": side, "pnl": fill.pnl, "gross_pnl": fill.gross_pnl,
                   "mfe": fill.mfe, "mae": fill.mae, "return_pct": fill.return_pct,
                   "notional": fill.notional, "reason": reason, "regime": reg,
                   "opened_at": entry_ts, "closed_at": exit_t}
            per_strategy.setdefault(name, []).append(row)
            per_regime.setdefault((name, reg), []).append(row)


def _walk_funding(name: str, cls, sym: str, bars: list[dict], funding_times: list[float],
                  funding_rates: list[float], settings: Settings, specs: dict, regime_at,
                  per_strategy: dict, per_regime: dict, broker: PaperBroker,
                  spread_bps_by_sym: dict[str, float] | None = None,
                  signal_fn=None, resolution: str | None = None,
                  tuning: dict | None = None) -> None:
    """Backtest FundingFarmer against historical funding rates (carry)."""
    if not bars or not funding_rates:
        return
    settings = dataclasses.replace(settings, **((tuning or {}).get(name) or {}))
    res = resolution or settings.backtest_resolution
    cv = (specs.get(sym) or {}).get("contract_value", 1.0) or 1.0
    sym_bps = (spread_bps_by_sym or {}).get(sym)
    bl = settings.bar_limit
    free_after = float("-inf")
    for i in range(len(bars)):
        t = float(bars[i].get("time", 0)) + RES_SECONDS[res]
        if t <= free_after:
            continue
        reg = regime_at(t)
        if not _regime_allows(cls, reg):
            continue
        j = bisect.bisect_right(funding_times, t)
        if j == 0:
            continue
        window = bars[max(0, i + 1 - bl):i + 1]
        context = {"funding_series": funding_rates[:j][-100:], "funding_rate": funding_rates[j - 1]}
        try:
            if signal_fn is not None:
                sigs = signal_fn(name, sym, window, settings)
            else:
                sigs = cls().generate(sym, window, settings, context=context)
        except Exception:  # noqa: BLE001
            continue
        if not sigs:
            continue
        sig = sigs[0]
        entry = float(sig.entry_price)
        stop = float(sig.stop_price)
        if entry <= 0 or stop <= 0 or entry == stop:
            continue
        dist = abs(entry - stop)
        if settings.min_risk_cost_mult > 0 and dist / entry < settings.min_risk_cost_mult * _round_trip(settings, sym_bps):
            continue
        qty = int(settings.backtest_notional / (cv * entry))
        if qty < 1:
            continue
        half_spread = _half_spread(entry, settings, sym_bps)
        pos = broker.open(sym, name, sig.side, qty, entry, stop, sig.target_price, cv, sig.reason,
                          half_spread=half_spread, funding_rate=funding_rates[j - 1], timeframe=res,
                          trail_trigger_r=settings.trail_trigger_r,
                          trail_distance_r=settings.trail_distance_r)
        pos.opened_at = datetime.fromtimestamp(t, timezone.utc).isoformat()
        exit_ref, reason, best, worst, exit_t = _scan_exit(pos, bars, t, settings, settings.funding_holding_hours)
        free_after = exit_t if exit_t is not None else float("inf")
        if exit_ref is None:
            continue
        fill = broker.close(sym, exit_ref, reason,
                            closed_at=datetime.fromtimestamp(exit_t, timezone.utc).isoformat(),
                            funding_cost=_funding_cost(pos, getattr(broker, "funding_by_sym", {}).get(sym), t, exit_t, settings))
        if fill is None:
            continue
        fill.mfe, fill.mae = excursions(pos, best, worst)
        row = {"symbol": sym, "side": pos.side, "pnl": fill.pnl, "gross_pnl": fill.gross_pnl,
               "mfe": fill.mfe, "mae": fill.mae, "return_pct": fill.return_pct,
               "notional": fill.notional, "reason": reason, "regime": reg,
               "timeframe": res, "opened_at": t, "closed_at": exit_t}
        per_strategy.setdefault(name, []).append(row)
        per_regime.setdefault((name, reg), []).append(row)


def _replay(settings: Settings, symbols: list[str], bars_by_sym: dict, specs: dict,
            regime_ref: str | None = None,
            funding_by_sym: dict[str, list[tuple[float, float]]] | None = None,
            _regimes: list[str] | None = None, fill_mode: str | None = None,
            spread_bps_by_sym: dict[str, float] | None = None,
            null: bool = False, seed: int | None = None,
            broker_out: dict | None = None, broker_factory=None,
            bars_by_tf: dict | None = None,
            timeframes: tuple[str, ...] | None = None,
            tuning: dict | None = None):
    """One full candle+funding replay returning raw per-strategy/per-regime rows.

    Shared by `run_backtest` and `run_walk_forward`. With `null=True` every
    strategy's signal is replaced by a coin-flip direction with the same
    stop/target geometry and regime gates (`sweep._null_signal`), so the result
    is the random-entry baseline that a real strategy must beat.

    `bars_by_tf` (timeframe -> symbol -> bars) enables the live multi-timeframe
    decision path: the shortest configured timeframe is the clock and the rest
    are tried in order, first signal past the cost gate wins. When omitted the
    single-resolution `bars_by_sym` is wrapped under `backtest_resolution`, so
    existing callers keep their behaviour.

    Thread-safe: the null override is threaded through as a callable and never
    mutates the strategy classes, so a background replay can run beside the live
    engine without changing what the engine calls.
    """
    timeframes = tuple(timeframes) if timeframes else (settings.backtest_resolution,)
    if bars_by_tf is None:
        # Only the single-resolution corpus is available, so replay just it —
        # otherwise the clock (timeframes[0]) would have no bars and the run
        # would silently produce zero trades.
        timeframes = (settings.backtest_resolution,)
        bars_by_tf = {settings.backtest_resolution: dict(bars_by_sym)}

    def _sym_bars(sym: str) -> dict:
        """Per-symbol {timeframe: bars} view of the tf-first corpus."""
        return {tf: (bars_by_tf.get(tf) or {}).get(sym) or [] for tf in timeframes}

    regime_tf = settings.regime_timeframe if settings.regime_timeframe in timeframes else timeframes[0]
    regime_bars_by_sym = {sym: (bars_by_tf.get(regime_tf) or {}).get(sym) or [] for sym in symbols}
    ref = regime_ref or (symbols[0] if symbols else "BTCUSD")
    ref_bars = regime_bars_by_sym.get(ref) or bars_by_sym.get(ref) or []
    ref_times = [float(b["time"]) for b in ref_bars]
    if _regimes is not None:
        regimes = _regimes
    else:
        regimes = _breadth_regimes(symbols, regime_bars_by_sym, settings, ref)

    def regime_at(t: float) -> str:
        j = bisect.bisect_right(ref_times, t) - 1
        return regimes[j] if 0 <= j < len(regimes) else "neutral"

    per_strategy: dict[str, list[dict]] = {}
    per_regime: dict[tuple[str, str], list[dict]] = {}
    per_timeframe: dict[tuple[str, str], list[dict]] = {}
    # `fill_mode` lets one run produce the optimistic maker and realistic taker
    # books so the UI can show both; strategies ignore it, only fills/costs differ.
    broker_settings = dataclasses.replace(settings, fill_mode=fill_mode) if fill_mode else settings
    broker = (broker_factory or PaperBroker)(broker_settings, starting_equity=1_000_000_000.0)
    setattr(broker, "funding_by_sym", funding_by_sym or {})
    if broker_out is not None:
        broker_out["broker"] = broker

    signal_fn = None
    cross_fn: Any = _walk_cross_section
    rng = None
    if null:
        from . import sweep

        rng = random.Random(seed if seed is not None else 12345)

        def signal_fn(name, sym, bars, settings):
            return sweep._null_signal(name, sym, bars, settings, rng=rng)

        cross_fn = sweep._null_walk_cross_section

    for name in _BACKTEST_STRATEGIES:
        cls = STRATEGIES[name]
        for sym in symbols:
            _walk_strategy(name, cls, sym, _sym_bars(sym), settings, specs,
                           regime_at, per_strategy, per_regime, broker, spread_bps_by_sym,
                           signal_fn=signal_fn, timeframes=timeframes,
                           per_timeframe=per_timeframe, tuning=tuning)
    ctx_tf = settings.context_timeframe if settings.context_timeframe in timeframes else timeframes[-1]
    cross_bars = {sym: (bars_by_tf.get(ctx_tf) or {}).get(sym) or [] for sym in symbols}
    if null:
        cross_fn(symbols, cross_bars, settings, specs, regime_at, per_strategy,
                 per_regime, broker, spread_bps_by_sym, resolution=ctx_tf,
                 rng=rng, tuning=tuning)
    else:
        cross_fn(symbols, cross_bars, settings, specs, regime_at, per_strategy,
                 per_regime, broker, spread_bps_by_sym, resolution=ctx_tf,
                 tuning=tuning)
    if funding_by_sym:
        cls = STRATEGIES["FundingFarmer"]
        clock_tf = timeframes[0]
        for sym in symbols:
            series = funding_by_sym.get(sym) or []
            _walk_funding("FundingFarmer", cls, sym, (bars_by_tf.get(clock_tf) or {}).get(sym) or [],
                          [x[0] for x in series], [x[1] for x in series],
                          settings, specs, regime_at, per_strategy, per_regime, broker,
                          spread_bps_by_sym, signal_fn=signal_fn, resolution=clock_tf,
                          tuning=tuning)
        _walk_funding_carry(symbols, cross_bars, funding_by_sym, settings, specs, regime_at,
                            per_strategy, per_regime, broker, spread_bps_by_sym,
                            null=null, rng=rng, resolution=ctx_tf, tuning=tuning)
    return per_strategy, per_regime, per_timeframe, ref_times, regimes


def run_backtest(settings: Settings, symbols: list[str], bars_by_sym: dict,
                  specs: dict, regime_ref: str | None = None,
                  funding_by_sym: dict[str, list[tuple[float, float]]] | None = None,
                  _regimes: list[str] | None = None,
                  fill_mode: str | None = None,
                  spread_bps_by_sym: dict[str, float] | None = None,
                  broker_out: dict | None = None, broker_factory=None,
                  null: bool = False, seed: int | None = None,
                  timeframes: tuple[str, ...] | None = None,
                  bars_by_tf: dict | None = None,
                  tuning: dict | None = None) -> dict:
    """Walk-forward replay of the candle + funding strategies over historical bars.

    Reuses the same signal, exit (`scan_bars`) and cost (`PaperBroker`) logic as
    the live engine so the results are comparable, and returns per-strategy,
    per-regime and per-timeframe statistics. Pass `bars_by_tf` (timeframe ->
    symbol -> bars) with `timeframes` to replay the live multi-timeframe
    selection; otherwise the single-resolution `bars_by_sym` is used.
    """
    tf_order = tuple(timeframes) if timeframes else (settings.backtest_resolution,)
    ref = regime_ref or (symbols[0] if symbols else "BTCUSD")
    per_strategy, per_regime, per_timeframe, _ref_times, _regimes_out = _replay(
        settings, symbols, bars_by_sym, specs, regime_ref, funding_by_sym, _regimes,
        fill_mode, spread_bps_by_sym, broker_out=broker_out, broker_factory=broker_factory,
        null=null, seed=seed, bars_by_tf=bars_by_tf, timeframes=tf_order, tuning=tuning)

    all_names = (*_BACKTEST_STRATEGIES, "CrossSection", "FundingFarmer", "FundingCarry")
    strategy_out = {n: _stats(per_strategy.get(n, [])) for n in all_names}
    for n in all_names:
        strategy_out[n]["timeframes"] = {tf: _stats(per_timeframe.get((n, tf), [])) for tf in tf_order}
    # Walk-forward split per strategy: the earlier half (in-sample) discovers
    # the effect, the later half (out-of-sample) evaluates it without changing
    # any parameter. A positive in-sample number alone is never evidence.
    for n in all_names:
        rows = sorted(per_strategy.get(n, []), key=lambda r: r.get("opened_at", 0))
        if len(rows) >= 8:
            cut = len(rows) // 2
            test = _stats(rows[cut:])
            strategy_out[n]["is_expectancy"] = round(_stats(rows[:cut])["expectancy"], 4)
            strategy_out[n]["oos_trades"] = test["trades"]
            strategy_out[n]["oos_expectancy"] = round(test["expectancy"], 4)
            strategy_out[n]["oos_profit_factor"] = (
                None if test["profit_factor"] == float("inf") else round(test["profit_factor"], 3))
        else:
            strategy_out[n]["is_expectancy"] = None
            strategy_out[n]["oos_trades"] = 0
            strategy_out[n]["oos_expectancy"] = None
            strategy_out[n]["oos_profit_factor"] = None
    regime_out: dict[str, dict] = {}
    for reg in ("trend", "mean_reversion", "neutral"):
        regime_out[reg] = {n: _stats(per_regime.get((n, reg), [])) for n in all_names}

    return {
        "model_version": MODEL_VERSION,
        "scope": "independent fixed-notional strategy replay; not a shared portfolio",
        "at": datetime.now(timezone.utc).isoformat(),
        "resolution": tf_order[0],
        "backtest_resolution": settings.backtest_resolution,
        "timeframes": list(tf_order),
        "days": settings.backtest_days,
        "symbols": len(symbols),
        "regime_ref": ref,
        "strategies": strategy_out,
        "regimes": regime_out,
    }


def run_walk_forward(settings: Settings, symbols: list[str], bars_by_sym: dict, specs: dict,
                     regime_ref: str | None = None,
                     funding_by_sym: dict[str, list[tuple[float, float]]] | None = None,
                     folds: int = 3, fill_mode: str = "taker",
                     spread_bps_by_sym: dict[str, float] | None = None,
                     null_seeds: int = 1, _regimes: list[str] | None = None,
                     timeframes: tuple[str, ...] | None = None,
                     bars_by_tf: dict | None = None,
                     tuning: dict | None = None) -> dict:
    """Real-data multi-fold walk-forward over the fetched history.

    The window is split into `folds` contiguous time segments. Every trade is
    bucketed by its entry time; each segment is scored independently so a
    strategy's edge must persist across periods, not just aggregate. Because
    these strategies carry no fitted parameters, each segment is effectively an
    out-of-sample test and there is no train/test leakage; the null control is
    the same walk with coin-flip entries (`null_seeds` seeds), so a real
    strategy is only interesting if it beats its random-entry baseline.
    """
    folds = max(2, int(folds))
    tf_order = tuple(timeframes) if timeframes else (settings.backtest_resolution,)
    per_strategy, _per_regime, per_timeframe, _times, _regimes_out = _replay(
        settings, symbols, bars_by_sym, specs, regime_ref, funding_by_sym, _regimes,
        fill_mode, spread_bps_by_sym, bars_by_tf=bars_by_tf, timeframes=tf_order,
        tuning=tuning)
    null_runs: list[dict] = []
    for i in range(max(0, int(null_seeds))):
        null_per, _pr, _pt, _t, _r = _replay(
            settings, symbols, bars_by_sym, specs, regime_ref, funding_by_sym, _regimes,
            fill_mode, spread_bps_by_sym, null=True, seed=1000 + i,
            bars_by_tf=bars_by_tf, timeframes=tf_order, tuning=tuning)
        null_runs.append(null_per)

    all_names = (*_BACKTEST_STRATEGIES, "CrossSection", "FundingFarmer", "FundingCarry")
    entry_times = [r.get("opened_at", 0.0) for rows in per_strategy.values() for r in rows]
    t0 = min(entry_times) if entry_times else 0.0
    t1 = max(entry_times) if entry_times else 0.0
    span = (t1 - t0) or 1.0
    edges = [t0 + span * i / folds for i in range(folds + 1)]

    def fold_of(t: float) -> int:
        for i in range(folds):
            if t < edges[i + 1] or i == folds - 1:
                return i
        return folds - 1

    out: dict[str, dict] = {}
    for name in all_names:
        rows = per_strategy.get(name, [])

        def _kept(r: dict) -> bool:
            fi = fold_of(r.get("opened_at", 0.0))
            # A trade whose exit crosses into a later fold is purged so no fold
            # sees information from another; the aggregate is measured on the
            # same population so per-fold sums reconcile to it.
            return fi == folds - 1 or r.get("closed_at", float("inf")) < edges[fi + 1]

        included = [r for r in rows if _kept(r)]
        purged = len(rows) - len(included)
        per_fold: list[dict] = []
        for fi in range(folds):
            fr = [r for r in included if fold_of(r.get("opened_at", 0.0)) == fi]
            st = _stats(fr)
            per_fold.append({
                "fold": fi, "trades": st["trades"],
                "expectancy": round(st["expectancy"], 4),
                "net_pnl": round(st["net_pnl"], 2),
                "profit_factor": None if st["profit_factor"] == float("inf")
                else round(st["profit_factor"], 3),
            })
        agg = _stats(included)
        active = sum(1 for f in per_fold if f["trades"] > 0)
        positive = sum(1 for f in per_fold if f["trades"] > 0 and f["expectancy"] > 0)
        null_exps = [_stats(run.get(name, []))["expectancy"] for run in null_runs]
        null_mean = (sum(null_exps) / len(null_exps)) if null_exps else None
        null_best = max(null_exps) if null_exps else None
        tf_out: dict[str, dict] = {}
        for tf in tf_order:
            st_tf = _stats(per_timeframe.get((name, tf), []))
            tf_out[tf] = {"trades": st_tf["trades"], "expectancy": round(st_tf["expectancy"], 4)}
        out[name] = {
            "trades": agg["trades"],
            "purged_trades": purged,
            "expectancy": round(agg["expectancy"], 4),
            "profit_factor": None if agg["profit_factor"] == float("inf")
            else round(agg["profit_factor"], 3),
            "win_rate": round(agg["win_rate"], 3),
            "avg_mfe": round(agg["avg_mfe"], 2),
            "avg_mae": round(agg["avg_mae"], 2),
            "per_fold": per_fold,
            "active_folds": active,
            "fold_consistency": round(positive / active, 3) if active else 0.0,
            "null_expectancy": None if null_mean is None else round(null_mean, 4),
            "null_best": None if null_best is None else round(null_best, 4),
            "beats_null": None if null_best is None else bool(agg["expectancy"] > null_best),
            "timeframes": tf_out,
        }

    # Multiple-testing control: the best of N tried strategies looks good by
    # construction, so deflate each Sharpe by the expected best-of-N before
    # believing it. Trial returns are per-trade (pnl / notional).
    returns_by_name = {
        name: [r["pnl"] / r["notional"] for r in per_strategy.get(name, [])
               if r.get("notional")]
        for name in all_names
    }
    trial_sharpes = [lab_stats.moments(returns_by_name[n])["sharpe"] for n in all_names]
    sr_variance = lab_stats.trial_sharpe_variance(trial_sharpes)
    n_trials = len(all_names)
    for name in all_names:
        out[name]["multiple_testing"] = lab_stats.deflated_sharpe_ratio(
            returns_by_name[name], n_trials, sr_variance)
    best = max(all_names, key=lambda n: out[n]["multiple_testing"]["deflated_sharpe"])
    mt_block = {
        "n_trials": n_trials,
        "trial_sharpe_std": round(math.sqrt(sr_variance), 4),
        "trial_sharpe_variance": round(sr_variance, 6),
        "best_strategy": best,
        "best_deflated_sharpe": out[best]["multiple_testing"]["deflated_sharpe"],
    }

    return {
        "model_version": MODEL_VERSION,
        "scope": "independent fixed-notional strategy replay; not a shared portfolio",
        "at": datetime.now(timezone.utc).isoformat(),
        "folds": folds,
        "resolution": tf_order[0],
        "backtest_resolution": settings.backtest_resolution,
        "timeframes": list(tf_order),
        "days": settings.backtest_days,
        "symbols": len(symbols),
        "fill_mode": fill_mode,
        "null_seeds": max(0, int(null_seeds)),
        "theoretical": True,
        "multiple_testing": mt_block,
        "strategies": out,
    }
