import bisect
import dataclasses
import logging
from collections import Counter
from datetime import datetime, timezone

import numpy as np

from . import indicators as ind
from .config import Settings
from .exits import excursions, scan_bars
from .paper import PaperBroker
from .regime import detect as _detect_regime
from .strategies import STRATEGIES

# Re-exported so sweep harness can monkeypatch without importing regime directly
detect_regime = _detect_regime

log = logging.getLogger(__name__)

# Candle-driven strategies that can be replayed over history. OrderFlow needs
# live top-of-book sizes and FundingFarmer needs aligned funding history, so
# both are excluded from this walk-forward replay.
_BACKTEST_STRATEGIES = (
    "MomentumRider", "GoldenCross", "BreakoutBlitz", "ReversionReaper",
    "RSISwing", "SqueezePlay", "VolumeVortex", "TrendTrail",
    "LiquiditySweep", "VolumeProfile", "AnchoredVWAP",
)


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
    exit_ref, reason, best, worst, exit_t = scan_bars(pos, bars, opened_ts, settings)
    if exit_ref is not None:
        return exit_ref, reason, best, worst, exit_t
    limit = opened_ts + max_hold_hours * 3600.0
    best = worst = None
    for b in bars:
        try:
            t = float(b.get("time", 0))
            o = float(b["open"])
            h = float(b["high"])
            low = float(b["low"])
        except (KeyError, TypeError, ValueError):
            continue
        if t <= opened_ts:
            continue
        if pos.side == "long":
            best = h if best is None else max(best, h)
            worst = low if worst is None else min(worst, low)
        else:
            best = low if best is None else min(best, low)
            worst = h if worst is None else max(worst, h)
        if t >= limit:
            return o, "time", best, worst, t
    return None, None, best, worst, None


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


def _walk_strategy(name: str, cls, sym: str, bars: list[dict], settings: Settings, specs: dict,
                   regime_at, per_strategy: dict, per_regime: dict, broker: PaperBroker,
                   spread_bps_by_sym: dict[str, float] | None = None) -> None:
    if not bars:
        return
    cv = (specs.get(sym) or {}).get("contract_value", 1.0) or 1.0
    sym_bps = (spread_bps_by_sym or {}).get(sym)
    bl = settings.bar_limit
    free_after = float("-inf")
    for i in range(len(bars)):
        t = float(bars[i].get("time", 0))
        if t <= free_after:
            continue
        reg = regime_at(t)
        if cls.regimes and reg != "neutral" and reg not in cls.regimes:
            continue
        window = bars[max(0, i + 1 - bl):i + 1]
        try:
            sigs = cls().generate(sym, window, settings, context=None)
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
                          half_spread=half_spread, funding_rate=0.0)
        exit_ref, reason, best, worst, exit_t = _scan_exit(pos, bars, t, settings, settings.max_holding_hours)
        free_after = exit_t if exit_t is not None else float("inf")
        if exit_ref is None:
            continue
        fill = broker.close(sym, exit_ref, reason)
        if fill is None:
            continue
        fill.mfe, fill.mae = excursions(pos, best, worst)
        row = {"symbol": sym, "side": pos.side, "pnl": fill.pnl, "gross_pnl": fill.gross_pnl,
               "mfe": fill.mfe, "mae": fill.mae, "return_pct": fill.return_pct,
               "notional": fill.notional, "reason": reason, "regime": reg, "opened_at": t}
        per_strategy.setdefault(name, []).append(row)
        per_regime.setdefault((name, reg), []).append(row)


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
                        spread_bps_by_sym: dict[str, float] | None = None) -> None:
    name = "CrossSection"
    cls = STRATEGIES[name]
    lb = settings.cross_sectional_lookback
    ref_sym = symbols[0] if symbols else None
    ref_bars = bars_by_sym.get(ref_sym) if ref_sym else []
    if not ref_bars:
        return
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
        reg = regime_at(t)
        if reg == "neutral" or reg not in cls.regimes:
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
            if t <= free_after.get(sym, float("-inf")):
                continue
            if entry <= 0 or stop <= 0 or entry == stop:
                continue
            qty = int(settings.backtest_notional / (cv * entry))
            if qty < 1:
                continue
            dist = abs(entry - stop)
            target = entry + settings.reward_risk * dist if side == "long" else entry - settings.reward_risk * dist
            half_spread = _half_spread(entry, settings, (spread_bps_by_sym or {}).get(sym))
            bars_sym = bars_by_sym.get(sym) or []
            pos = broker.open(sym, name, side, qty, entry, stop, target, cv, "relative momentum",
                              half_spread=half_spread, funding_rate=0.0)
            exit_ref, reason, best, worst, exit_t = _scan_exit(pos, bars_sym, t, settings, settings.max_holding_hours)
            free_after[sym] = exit_t if exit_t is not None else float("inf")
            if exit_ref is None:
                continue
            fill = broker.close(sym, exit_ref, reason)
            if fill is None:
                continue
            fill.mfe, fill.mae = excursions(pos, best, worst)
            row = {"symbol": sym, "side": side, "pnl": fill.pnl, "gross_pnl": fill.gross_pnl,
                   "mfe": fill.mfe, "mae": fill.mae, "return_pct": fill.return_pct,
                   "notional": fill.notional, "reason": reason, "regime": reg, "opened_at": t}
            per_strategy.setdefault(name, []).append(row)
            per_regime.setdefault((name, reg), []).append(row)


def _walk_funding(name: str, cls, sym: str, bars: list[dict], funding_times: list[float],
                  funding_rates: list[float], settings: Settings, specs: dict, regime_at,
                  per_strategy: dict, per_regime: dict, broker: PaperBroker,
                  spread_bps_by_sym: dict[str, float] | None = None) -> None:
    """Backtest FundingFarmer against historical funding rates (carry)."""
    if not bars or not funding_rates:
        return
    cv = (specs.get(sym) or {}).get("contract_value", 1.0) or 1.0
    sym_bps = (spread_bps_by_sym or {}).get(sym)
    bl = settings.bar_limit
    free_after = float("-inf")
    for i in range(len(bars)):
        t = float(bars[i].get("time", 0))
        if t <= free_after:
            continue
        reg = regime_at(t)
        if cls.regimes and reg != "neutral" and reg not in cls.regimes:
            continue
        j = bisect.bisect_right(funding_times, t)
        if j == 0:
            continue
        window = bars[max(0, i + 1 - bl):i + 1]
        context = {"funding_series": funding_rates[:j][-100:], "funding_rate": funding_rates[j - 1]}
        try:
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
                          half_spread=half_spread, funding_rate=funding_rates[j - 1])
        exit_ref, reason, best, worst, exit_t = _scan_exit(pos, bars, t, settings, settings.funding_holding_hours)
        free_after = exit_t if exit_t is not None else float("inf")
        if exit_ref is None:
            continue
        fill = broker.close(sym, exit_ref, reason)
        if fill is None:
            continue
        fill.mfe, fill.mae = excursions(pos, best, worst)
        row = {"symbol": sym, "side": pos.side, "pnl": fill.pnl, "gross_pnl": fill.gross_pnl,
               "mfe": fill.mfe, "mae": fill.mae, "return_pct": fill.return_pct,
               "notional": fill.notional, "reason": reason, "regime": reg, "opened_at": t}
        per_strategy.setdefault(name, []).append(row)
        per_regime.setdefault((name, reg), []).append(row)


def run_backtest(settings: Settings, symbols: list[str], bars_by_sym: dict,
                  specs: dict, regime_ref: str | None = None,
                  funding_by_sym: dict[str, list[tuple[float, float]]] | None = None,
                  _regimes: list[str] | None = None,
                  fill_mode: str | None = None,
                  spread_bps_by_sym: dict[str, float] | None = None) -> dict:
    """Walk-forward replay of the candle + funding strategies over historical bars.

    Reuses the same signal, exit (`scan_bars`) and cost (`PaperBroker`) logic as
    the live engine so the results are comparable, and returns per-strategy and
    per-regime statistics.
    """
    ref = regime_ref or (symbols[0] if symbols else "BTCUSD")
    ref_bars = bars_by_sym.get(ref) or []
    ref_times = [float(b["time"]) for b in ref_bars]
    if _regimes is not None:
        regimes = _regimes
    else:
        regimes = []
        for i in range(len(ref_bars)):
            r, _ = detect_regime(ref_bars[:i + 1], settings)
            regimes.append(r)

    def regime_at(t: float) -> str:
        j = bisect.bisect_right(ref_times, t) - 1
        return regimes[j] if j >= 0 else "neutral"

    per_strategy: dict[str, list[dict]] = {}
    per_regime: dict[tuple[str, str], list[dict]] = {}
    # `fill_mode` lets one run produce the optimistic maker and realistic taker
    # books so the UI can show both; strategies ignore it, only fills/costs differ.
    broker_settings = dataclasses.replace(settings, fill_mode=fill_mode) if fill_mode else settings
    broker = PaperBroker(broker_settings, starting_equity=1_000_000_000.0)
    globals()["_LAST_BROKER"] = broker  # exported for sweep harness

    for name in _BACKTEST_STRATEGIES:
        cls = STRATEGIES[name]
        for sym in symbols:
            _walk_strategy(name, cls, sym, bars_by_sym.get(sym) or [], settings, specs,
                           regime_at, per_strategy, per_regime, broker, spread_bps_by_sym)

    _walk_cross_section(symbols, bars_by_sym, settings, specs, regime_at, per_strategy, per_regime, broker,
                        spread_bps_by_sym)

    if funding_by_sym:
        cls = STRATEGIES["FundingFarmer"]
        for sym in symbols:
            series = funding_by_sym.get(sym) or []
            _walk_funding("FundingFarmer", cls, sym, bars_by_sym.get(sym) or [],
                          [x[0] for x in series], [x[1] for x in series],
                          settings, specs, regime_at, per_strategy, per_regime, broker, spread_bps_by_sym)

    all_names = (*_BACKTEST_STRATEGIES, "CrossSection", "FundingFarmer")
    strategy_out = {n: _stats(per_strategy.get(n, [])) for n in all_names}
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
        "at": datetime.now(timezone.utc).isoformat(),
        "resolution": settings.backtest_resolution,
        "days": settings.backtest_days,
        "symbols": len(symbols),
        "regime_ref": ref,
        "strategies": strategy_out,
        "regimes": regime_out,
    }
