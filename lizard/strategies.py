from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Any

import numpy as np

from . import indicators as ind
from .config import Settings


@dataclass
class Signal:
    strategy: str
    symbol: str
    side: str  # "long" | "short"
    entry_price: float
    stop_price: float
    target_price: float
    reason: str
    timeframe: str = ""  # set by the engine to the bar timeframe that fired


def _arrays(bars: list[dict]) -> dict[str, Any]:
    n = len(bars)
    open_ = np.array([b["open"] for b in bars], dtype=float)
    high = np.array([b["high"] for b in bars], dtype=float)
    low = np.array([b["low"] for b in bars], dtype=float)
    close = np.array([b["close"] for b in bars], dtype=float)
    volume = np.array([b.get("volume", 0.0) for b in bars], dtype=float)
    return {"n": n, "open": open_, "high": high, "low": low, "close": close, "volume": volume}


class BaseStrategy:
    name = "base"
    baseline = False
    # Delta endpoint(s) this strategy derives its signal from. The engine fetches
    # exactly these so a strategy always consumes the data its name implies
    # (e.g. FundingFarmer reads the funding-rate history, not a price feed).
    endpoints: tuple[str, ...] = ("candles",)
    # Market regimes the signal is valid in ("trend" / "mean_reversion"); empty
    # means regime-agnostic. The engine suppresses the strategy outside these.
    regimes: tuple[str, ...] = ()

    @classmethod
    def regime_allows(cls, regime: str) -> bool:
        """Live/backtest parity: neutral permits every strategy, not only
        regime-agnostic ones; declared regimes are suppressed outside them."""
        return not cls.regimes or regime == "neutral" or regime in cls.regimes

    def generate(self, symbol: str, bars: list[dict], settings: Settings, context: dict | None = None) -> list[Signal]:
        raise NotImplementedError

    def generate_universe(self, symbols: list[str], bars_by_tf: dict[str, dict[str, list[dict]]],
                          settings: Settings, context: dict | None = None) -> list[Signal]:
        return []

    def _sig(self, symbol: str, side: str, entry: float, stop: float, rr: float, reason: str) -> Signal:
        dist = abs(entry - stop)
        target = entry + rr * dist if side == "long" else entry - rr * dist
        return Signal(self.name, symbol, side, entry, stop, target, reason)

    def _atr_stop(self, side: str, entry: float, atr_val: float, mult: float) -> float:
        return entry - mult * atr_val if side == "long" else entry + mult * atr_val


class MomentumRider(BaseStrategy):
    """Trend following: price above trend MA and fast MA above slow MA."""

    name = "MomentumRider"
    regimes = ("trend",)

    def generate(self, symbol: str, bars: list[dict], settings: Settings, context: dict | None = None) -> list[Signal]:
        a = _arrays(bars)
        if a["n"] < settings.trend_ma + 2:
            return []
        close = a["close"]
        ema_fast = ind.ema(close, settings.fast_ma)
        ema_slow = ind.ema(close, settings.slow_ma)
        ema_trend = ind.ema(close, settings.trend_ma)
        atr_ = ind.atr(a["high"], a["low"], close, settings.atr_period)
        entry = float(close[-1])
        i = -1
        if not np.isnan(ema_trend[i]) and not np.isnan(atr_[i]) and atr_[i] > 0:
            if close[i] > ema_trend[i] and ema_fast[i] > ema_slow[i]:
                stop = self._atr_stop("long", entry, float(atr_[i]), settings.atr_stop_mult)
                return [self._sig(symbol, "long", entry, stop, settings.reward_risk, "uptrend momentum")]
            if close[i] < ema_trend[i] and ema_fast[i] < ema_slow[i]:
                stop = self._atr_stop("short", entry, float(atr_[i]), settings.atr_stop_mult)
                return [self._sig(symbol, "short", entry, stop, settings.reward_risk, "downtrend momentum")]
        return []


class GoldenCross(BaseStrategy):
    """Fast/slow EMA crossover."""

    name = "GoldenCross"
    regimes = ("trend",)

    def generate(self, symbol: str, bars: list[dict], settings: Settings, context: dict | None = None) -> list[Signal]:
        a = _arrays(bars)
        if a["n"] < settings.slow_ma + 2:
            return []
        close = a["close"]
        ema_fast = ind.ema(close, settings.fast_ma)
        ema_slow = ind.ema(close, settings.slow_ma)
        atr_ = ind.atr(a["high"], a["low"], close, settings.atr_period)
        if np.isnan(ema_fast[-1]) or np.isnan(ema_fast[-2]) or np.isnan(atr_[-1]) or atr_[-1] <= 0:
            return []
        entry = float(close[-1])
        if ema_fast[-2] <= ema_slow[-2] and ema_fast[-1] > ema_slow[-1]:
            stop = self._atr_stop("long", entry, float(atr_[-1]), settings.atr_stop_mult)
            return [self._sig(symbol, "long", entry, stop, settings.reward_risk, "golden cross")]
        if ema_fast[-2] >= ema_slow[-2] and ema_fast[-1] < ema_slow[-1]:
            stop = self._atr_stop("short", entry, float(atr_[-1]), settings.atr_stop_mult)
            return [self._sig(symbol, "short", entry, stop, settings.reward_risk, "death cross")]
        return []


class BreakoutBlitz(BaseStrategy):
    """Breakout of N-period high/low."""

    name = "BreakoutBlitz"
    regimes = ("trend",)

    def generate(self, symbol: str, bars: list[dict], settings: Settings, context: dict | None = None) -> list[Signal]:
        a = _arrays(bars)
        lb = settings.breakout_lookback
        if a["n"] < lb + 2:
            return []
        close = a["close"]
        atr_ = ind.atr(a["high"], a["low"], close, settings.atr_period)
        prior_high = float(np.max(a["high"][-lb - 1 : -1]))
        prior_low = float(np.min(a["low"][-lb - 1 : -1]))
        entry = float(close[-1])
        if np.isnan(atr_[-1]) or atr_[-1] <= 0:
            return []
        if entry > prior_high:
            stop = self._atr_stop("long", entry, float(atr_[-1]), settings.atr_stop_mult)
            return [self._sig(symbol, "long", entry, stop, settings.reward_risk, f"{lb}-bar breakout")]
        if entry < prior_low:
            stop = self._atr_stop("short", entry, float(atr_[-1]), settings.atr_stop_mult)
            return [self._sig(symbol, "short", entry, stop, settings.reward_risk, f"{lb}-bar breakdown")]
        return []


class ReversionReaper(BaseStrategy):
    """Z-score mean reversion."""

    name = "ReversionReaper"
    regimes = ("mean_reversion",)

    def generate(self, symbol: str, bars: list[dict], settings: Settings, context: dict | None = None) -> list[Signal]:
        a = _arrays(bars)
        if a["n"] < settings.zscore_period + 2:
            return []
        close = a["close"]
        z = ind.zscore(close, settings.zscore_period)
        atr_ = ind.atr(a["high"], a["low"], close, settings.atr_period)
        if np.isnan(z[-1]) or np.isnan(atr_[-1]) or atr_[-1] <= 0:
            return []
        entry = float(close[-1])
        if z[-1] <= -2.0:
            stop = self._atr_stop("long", entry, float(atr_[-1]), settings.atr_stop_mult)
            return [self._sig(symbol, "long", entry, stop, settings.reward_risk, "oversold zscore")]
        if z[-1] >= 2.0:
            stop = self._atr_stop("short", entry, float(atr_[-1]), settings.atr_stop_mult)
            return [self._sig(symbol, "short", entry, stop, settings.reward_risk, "overbought zscore")]
        return []


class RSISwing(BaseStrategy):
    """RSI overbought/oversold reversal."""

    name = "RSISwing"
    regimes = ("mean_reversion",)

    def generate(self, symbol: str, bars: list[dict], settings: Settings, context: dict | None = None) -> list[Signal]:
        a = _arrays(bars)
        if a["n"] < settings.rsi_period + 2:
            return []
        close = a["close"]
        rsi_ = ind.rsi(close, settings.rsi_period)
        atr_ = ind.atr(a["high"], a["low"], close, settings.atr_period)
        if np.isnan(rsi_[-1]) or np.isnan(atr_[-1]) or atr_[-1] <= 0:
            return []
        entry = float(close[-1])
        if rsi_[-1] < 30:
            stop = self._atr_stop("long", entry, float(atr_[-1]), settings.atr_stop_mult)
            return [self._sig(symbol, "long", entry, stop, settings.reward_risk, "RSI oversold")]
        if rsi_[-1] > 70:
            stop = self._atr_stop("short", entry, float(atr_[-1]), settings.atr_stop_mult)
            return [self._sig(symbol, "short", entry, stop, settings.reward_risk, "RSI overbought")]
        return []


class SqueezePlay(BaseStrategy):
    """Bollinger Band squeeze then expansion breakout."""

    name = "SqueezePlay"
    regimes = ("trend",)

    def generate(self, symbol: str, bars: list[dict], settings: Settings, context: dict | None = None) -> list[Signal]:
        a = _arrays(bars)
        if a["n"] < settings.bb_period + 2:
            return []
        close = a["close"]
        mid, up, low = ind.bollinger(close, settings.bb_period, settings.bb_std)
        atr_ = ind.atr(a["high"], a["low"], close, settings.atr_period)
        if np.isnan(mid[-1]) or np.isnan(up[-1]) or np.isnan(atr_[-1]) or atr_[-1] <= 0:
            return []
        bandwidth_now = (up[-1] - low[-1]) / mid[-1] if mid[-1] else 0.0
        bandwidth_prev = (up[-2] - low[-2]) / mid[-2] if mid[-2] else 0.0
        entry = float(close[-1])
        if bandwidth_prev < 0.01 and bandwidth_now >= bandwidth_prev and entry > up[-2]:
            stop = self._atr_stop("long", entry, float(atr_[-1]), settings.atr_stop_mult)
            return [self._sig(symbol, "long", entry, stop, settings.reward_risk, "squeeze breakout")]
        if bandwidth_prev < 0.01 and bandwidth_now >= bandwidth_prev and entry < low[-2]:
            stop = self._atr_stop("short", entry, float(atr_[-1]), settings.atr_stop_mult)
            return [self._sig(symbol, "short", entry, stop, settings.reward_risk, "squeeze breakdown")]
        return []


class VolumeVortex(BaseStrategy):
    """Volume spike with a directional candle."""

    name = "VolumeVortex"
    regimes = ("trend",)

    def generate(self, symbol: str, bars: list[dict], settings: Settings, context: dict | None = None) -> list[Signal]:
        a = _arrays(bars)
        if a["n"] < 22:
            return []
        close = a["close"]
        volume = a["volume"]
        atr_ = ind.atr(a["high"], a["low"], close, settings.atr_period)
        avg_vol = float(np.mean(volume[-21:-1]))
        if avg_vol <= 0 or np.isnan(atr_[-1]) or atr_[-1] <= 0:
            return []
        entry = float(close[-1])
        move = (close[-1] - a["open"][-1]) / a["open"][-1] if a["open"][-1] else 0.0
        if volume[-1] >= 2.0 * avg_vol and move > 0.005:
            stop = self._atr_stop("long", entry, float(atr_[-1]), settings.atr_stop_mult)
            return [self._sig(symbol, "long", entry, stop, settings.reward_risk, "volume surge up")]
        if volume[-1] >= 2.0 * avg_vol and move < -0.005:
            stop = self._atr_stop("short", entry, float(atr_[-1]), settings.atr_stop_mult)
            return [self._sig(symbol, "short", entry, stop, settings.reward_risk, "volume surge down")]
        return []


class TrendTrail(BaseStrategy):
    """Supertrend direction flip."""

    name = "TrendTrail"
    regimes = ("trend",)

    def generate(self, symbol: str, bars: list[dict], settings: Settings, context: dict | None = None) -> list[Signal]:
        a = _arrays(bars)
        if a["n"] < 12:
            return []
        close = a["close"]
        trend, _ = ind.supertrend(a["high"], a["low"], close, 10, 3.0)
        atr_ = ind.atr(a["high"], a["low"], close, settings.atr_period)
        if np.isnan(atr_[-1]) or atr_[-1] <= 0:
            return []
        entry = float(close[-1])
        if trend[-1] == 1 and trend[-2] == -1:
            stop = self._atr_stop("long", entry, float(atr_[-1]), settings.atr_stop_mult)
            return [self._sig(symbol, "long", entry, stop, settings.reward_risk, "supertrend up")]
        if trend[-1] == -1 and trend[-2] == 1:
            stop = self._atr_stop("short", entry, float(atr_[-1]), settings.atr_stop_mult)
            return [self._sig(symbol, "short", entry, stop, settings.reward_risk, "supertrend down")]
        return []


class FundingFarmer(BaseStrategy):
    """Position against extreme funding rates (mean-revert on carry).

    Reads the funding-rate history endpoint (`FUNDING:` candles), not the spot
    price feed, so the signal is genuinely driven by carry.
    """

    name = "FundingFarmer"
    endpoints = ("funding",)

    def generate(self, symbol: str, bars: list[dict], settings: Settings, context: dict | None = None) -> list[Signal]:
        a = _arrays(bars)
        if a["n"] < settings.atr_period + 2:
            return []
        close = a["close"]
        atr_ = ind.atr(a["high"], a["low"], close, settings.atr_period)
        if np.isnan(atr_[-1]) or atr_[-1] <= 0:
            return []
        entry = float(close[-1])
        ctx = context or {}
        series = [float(x) for x in (ctx.get("funding_series") or [])]
        rate = float(ctx.get("funding_rate", series[-1] if series else 0.0) or 0.0)

        # Fade only genuine extremes: compare the latest funding rate with its
        # own recent history (z-score) so a mildly positive regime does not
        # trigger a trade on every symbol on every pass.
        period = settings.funding_zscore_period
        z: float | None = None
        if len(series) >= period:
            window = np.asarray(series[-period:], dtype=float)
            sd = float(np.std(window))
            if sd > 0:
                z = (window[-1] - float(np.mean(window))) / sd

        if z is not None:
            if z <= -settings.funding_zscore:
                stop = self._atr_stop("long", entry, float(atr_[-1]), settings.funding_stop_mult)
                return [self._sig(symbol, "long", entry, stop, settings.reward_risk, f"funding extreme low z={z:.2f}")]
            if z >= settings.funding_zscore:
                stop = self._atr_stop("short", entry, float(atr_[-1]), settings.funding_stop_mult)
                return [self._sig(symbol, "short", entry, stop, settings.reward_risk, f"funding extreme high z={z:.2f}")]
            return []

        thr = settings.funding_fade_rate
        if rate <= -thr:
            stop = self._atr_stop("long", entry, float(atr_[-1]), settings.funding_stop_mult)
            return [self._sig(symbol, "long", entry, stop, settings.reward_risk, "negative funding")]
        if rate >= thr:
            stop = self._atr_stop("short", entry, float(atr_[-1]), settings.funding_stop_mult)
            return [self._sig(symbol, "short", entry, stop, settings.reward_risk, "positive funding")]
        return []


class FundingCarry(BaseStrategy):
    """Market-neutral funding carry: short the highest-funding perps and long the
    lowest, collecting the funding differential and betting the crowded side
    mean-reverts. Ranked across the whole universe once per pass (see
    generate_universe), so the book is roughly market-neutral rather than a
    directional carry bet on one symbol."""

    name = "FundingCarry"
    endpoints = ("candles", "funding")

    def generate(self, symbol: str, bars: list[dict], settings: Settings, context: dict | None = None) -> list[Signal]:
        return []

    def generate_universe(self, symbols: list[str], bars_by_tf: dict[str, dict[str, list[dict]]],
                          settings: Settings, context: dict | None = None) -> list[Signal]:
        ctx = context or {}
        funding = ctx.get("funding") or {}
        tf = settings.context_timeframe if settings.context_timeframe in bars_by_tf else settings.timeframes[-1]
        bars_map = bars_by_tf.get(tf, {})
        scored: list[tuple[float, str, float, float]] = []
        for sym in symbols:
            series = [float(x) for x in (funding.get(sym) or [])]
            bars = bars_map.get(sym) or []
            if not series or len(bars) < settings.atr_period + 2:
                continue
            a = _arrays(bars)
            atr_ = ind.atr(a["high"], a["low"], a["close"], settings.atr_period)
            if np.isnan(atr_[-1]) or atr_[-1] <= 0:
                continue
            scored.append((series[-1], sym, float(a["close"][-1]), float(atr_[-1])))
        if len(scored) < 2 * settings.cross_sectional_k:
            return []
        scored.sort(key=lambda x: x[0])
        k = settings.cross_sectional_k
        out: list[Signal] = []
        for rate, sym, entry, atr_val in scored[:k]:
            stop = entry - settings.atr_stop_mult * atr_val
            out.append(self._sig(sym, "long", entry, stop, settings.reward_risk,
                                 f"low funding {rate:.4f}"))
        for rate, sym, entry, atr_val in scored[-k:]:
            stop = entry + settings.atr_stop_mult * atr_val
            out.append(self._sig(sym, "short", entry, stop, settings.reward_risk,
                                 f"high funding {rate:.4f}"))
        return out


class CrossSection(BaseStrategy):
    """Cross-sectional mean-reversion: long the weakest and short the strongest
    symbols by recent return, betting that short-horizon relative moves fade.
    Produced once per pass for the whole universe (see generate_universe), not
    per symbol."""

    name = "CrossSection"
    regimes = ("mean_reversion",)

    def generate(self, symbol: str, bars: list[dict], settings: Settings, context: dict | None = None) -> list[Signal]:
        return []

    def generate_universe(self, symbols: list[str], bars_by_tf: dict[str, dict[str, list[dict]]],
                          settings: Settings, context: dict | None = None) -> list[Signal]:
        tf = settings.context_timeframe if settings.context_timeframe in bars_by_tf else settings.timeframes[-1]
        bars_map = bars_by_tf.get(tf, {})
        lb = settings.cross_sectional_lookback
        scored: list[tuple[float, str, float, float]] = []
        for sym in symbols:
            bars = bars_map.get(sym) or []
            if len(bars) < lb + settings.atr_period + 2:
                continue
            a = _arrays(bars)
            close = a["close"]
            atr_ = ind.atr(a["high"], a["low"], close, settings.atr_period)
            if np.isnan(atr_[-1]) or atr_[-1] <= 0:
                continue
            ret = float(close[-1] / close[-lb - 1] - 1.0)
            scored.append((ret, sym, float(close[-1]), float(atr_[-1])))
        if not scored:
            return []
        scored.sort(key=lambda x: x[0])
        k = settings.cross_sectional_k
        out: list[Signal] = []
        for ret, sym, entry, atr_val in scored[:k]:
            stop = entry - settings.atr_stop_mult * atr_val
            out.append(self._sig(sym, "long", entry, stop, settings.reward_risk,
                                 f"weakest {lb}-bar momentum {ret:.1%}"))
        for ret, sym, entry, atr_val in scored[-k:]:
            stop = entry + settings.atr_stop_mult * atr_val
            out.append(self._sig(sym, "short", entry, stop, settings.reward_risk,
                                 f"strongest {lb}-bar momentum {ret:.1%}"))
        return out


class OrderFlow(BaseStrategy):
    """Order-book L1 imbalance: a large resting bid vs ask is read as short-term
    buying pressure (and vice versa). Uses live top-of-book sizes, so this is a
    microstructure signal rather than a price indicator."""

    name = "OrderFlow"
    endpoints = ("candles", "orderbook")

    def generate(self, symbol: str, bars: list[dict], settings: Settings, context: dict | None = None) -> list[Signal]:
        a = _arrays(bars)
        if a["n"] < settings.atr_period + 2:
            return []
        close = a["close"]
        atr_ = ind.atr(a["high"], a["low"], close, settings.atr_period)
        if np.isnan(atr_[-1]) or atr_[-1] <= 0:
            return []
        ctx = context or {}
        bid = float(ctx.get("best_bid") or 0.0)
        ask = float(ctx.get("best_ask") or 0.0)
        bid_sz = float(ctx.get("bid_size") or 0.0)
        ask_sz = float(ctx.get("ask_size") or 0.0)
        if bid <= 0 or ask <= 0 or bid_sz <= 0 or ask_sz <= 0:
            return []
        imbalance = (bid_sz - ask_sz) / (bid_sz + ask_sz)
        thr = settings.orderflow_imbalance
        entry = float(close[-1])
        if imbalance >= thr:
            stop = self._atr_stop("long", entry, float(atr_[-1]), settings.atr_stop_mult)
            return [self._sig(symbol, "long", entry, stop, settings.reward_risk, f"bid wall {imbalance:.2f}")]
        if imbalance <= -thr:
            stop = self._atr_stop("short", entry, float(atr_[-1]), settings.atr_stop_mult)
            return [self._sig(symbol, "short", entry, stop, settings.reward_risk, f"ask wall {imbalance:.2f}")]
        return []


class LiquiditySweep(BaseStrategy):
    """Stop-hunt reversal: a bar takes out a prior swing extreme and closes back
    inside it.

    Price trading beyond the recent N-bar low (or high) hits the resting stops,
    but a close back inside the range shows the breakout failed and the trapped
    side is the fuel for the turn. Faded back toward the range."""

    name = "LiquiditySweep"
    regimes = ("mean_reversion",)

    def generate(self, symbol: str, bars: list[dict], settings: Settings, context: dict | None = None) -> list[Signal]:
        a = _arrays(bars)
        lb = settings.sweep_lookback
        if a["n"] < lb + settings.atr_period + 2:
            return []
        high, low, close = a["high"], a["low"], a["close"]
        atr_ = ind.atr(high, low, close, settings.atr_period)
        if np.isnan(atr_[-1]) or atr_[-1] <= 0:
            return []
        entry = float(close[-1])
        prior_high = float(np.max(high[-lb - 1:-1]))
        prior_low = float(np.min(low[-lb - 1:-1]))
        if low[-1] < prior_low and close[-1] > prior_low:
            stop = float(low[-1])
            if entry > stop:
                return [self._sig(symbol, "long", entry, stop, settings.reward_risk,
                                  "liquidity sweep of lows")]
        if high[-1] > prior_high and close[-1] < prior_high:
            stop = float(high[-1])
            if entry < stop:
                return [self._sig(symbol, "short", entry, stop, settings.reward_risk,
                                  "liquidity sweep of highs")]
        return []


class VolumeProfile(BaseStrategy):
    """Volume-at-price value area: fade a move outside the value area back toward it.

    Note: the name is historical. Volume is binned over
    `volume_profile_lookback` bars; the bins holding `value_area_fraction` of the
    volume form the value area. Signals fade back toward the value area, but
    risk/exit geometry uses the shared ATR stop + `reward_risk` target (not a
    point-of-control target)."""

    name = "VolumeProfile"
    regimes = ("mean_reversion",)

    def generate(self, symbol: str, bars: list[dict], settings: Settings, context: dict | None = None) -> list[Signal]:
        a = _arrays(bars)
        lb = settings.volume_profile_lookback
        bins = max(3, settings.volume_profile_bins)
        if a["n"] < lb + settings.atr_period + 2:
            return []
        high, low, close, volume = a["high"], a["low"], a["close"], a["volume"]
        atr_ = ind.atr(high, low, close, settings.atr_period)
        if np.isnan(atr_[-1]) or atr_[-1] <= 0:
            return []
        w_hi, w_lo, _w_cl, w_v = high[-lb:], low[-lb:], close[-lb:], volume[-lb:]
        lo = float(np.min(w_lo))
        hi = float(np.max(w_hi))
        if hi <= lo:
            return []
        size = (hi - lo) / bins
        profile = np.zeros(bins)
        for i in range(lb):
            b_lo, b_hi, vol = float(w_lo[i]), float(w_hi[i]), float(w_v[i])
            if vol <= 0:
                continue
            first = min(bins - 1, max(0, int((b_lo - lo) / size)))
            last = min(bins - 1, max(0, int((b_hi - lo) / size)))
            profile[first:last + 1] += vol / (last - first + 1)
        total = float(profile.sum())
        if total <= 0:
            return []
        target = total * settings.value_area_fraction
        acc = 0.0
        included: list[int] = []
        for b in np.argsort(profile)[::-1]:
            acc += profile[b]
            included.append(int(b))
            if acc >= target:
                break
        val = lo + min(included) * size
        vah = lo + (max(included) + 1) * size
        entry = float(close[-1])
        if entry < val:
            stop = self._atr_stop("long", entry, float(atr_[-1]), settings.atr_stop_mult)
            return [self._sig(symbol, "long", entry, stop, settings.reward_risk, "below value area")]
        if entry > vah:
            stop = self._atr_stop("short", entry, float(atr_[-1]), settings.atr_stop_mult)
            return [self._sig(symbol, "short", entry, stop, settings.reward_risk, "above value area")]
        return []


class AnchoredVWAP(BaseStrategy):
    """VWAP reclaim continuation.

    Note: the name is historical. The VWAP is recomputed over a rolling window
    of `vwap_anchor_bars` bars ending at each bar (a rolling VWAP), not anchored
    to a single session/event; a close crossing it is read as control changing
    hands and traded as continuation.
    """

    name = "AnchoredVWAP"
    regimes = ("trend",)

    def generate(self, symbol: str, bars: list[dict], settings: Settings, context: dict | None = None) -> list[Signal]:
        a = _arrays(bars)
        anchor = settings.vwap_anchor_bars
        if a["n"] < anchor + settings.atr_period + 2:
            return []
        high, low, close, volume = a["high"], a["low"], a["close"], a["volume"]
        atr_ = ind.atr(high, low, close, settings.atr_period)
        if np.isnan(atr_[-1]) or atr_[-1] <= 0:
            return []

        def avwap(end: int) -> float:
            h, lows, c, v = (
                high[end - anchor:end], low[end - anchor:end],
                close[end - anchor:end], volume[end - anchor:end])
            cv = float(np.sum(v))
            if cv <= 0:
                return float(np.mean(c))
            return float(np.sum(((h + lows + c) / 3.0) * v) / cv)

        cur = avwap(a["n"])
        prev = avwap(a["n"] - 1)
        entry = float(close[-1])
        if close[-2] <= prev and close[-1] > cur:
            stop = self._atr_stop("long", entry, float(atr_[-1]), settings.atr_stop_mult)
            return [self._sig(symbol, "long", entry, stop, settings.reward_risk, "reclaim anchored vwap")]
        if close[-2] >= prev and close[-1] < cur:
            stop = self._atr_stop("short", entry, float(atr_[-1]), settings.atr_stop_mult)
            return [self._sig(symbol, "short", entry, stop, settings.reward_risk, "lose anchored vwap")]
        return []


class RandomScout(BaseStrategy):
    """Pure random-direction baseline: always produces a coin-flip test trade.

    It is excluded from signal-driven placement and used instead to fill
    remaining capacity, so the learner can compare real strategies against a
    random baseline without polluting their statistics.
    """

    name = "RandomScout"
    baseline = True

    def generate(self, symbol: str, bars: list[dict], settings: Settings, context: dict | None = None) -> list[Signal]:
        a = _arrays(bars)
        if a["n"] < settings.atr_period + 2:
            return []
        close = a["close"]
        atr_ = ind.atr(a["high"], a["low"], close, settings.atr_period)
        if np.isnan(atr_[-1]) or atr_[-1] <= 0:
            return []
        entry = float(close[-1])
        side = random.choice(["long", "short"])
        stop = self._atr_stop(side, entry, float(atr_[-1]), settings.atr_stop_mult)
        return [self._sig(symbol, side, entry, stop, settings.reward_risk, "random test")]


STRATEGIES: dict[str, type[BaseStrategy]] = {
    s.name: s
    for s in (
        MomentumRider,
        GoldenCross,
        BreakoutBlitz,
        ReversionReaper,
        RSISwing,
        SqueezePlay,
        VolumeVortex,
        TrendTrail,
        FundingFarmer,
        FundingCarry,
        CrossSection,
        OrderFlow,
        LiquiditySweep,
        VolumeProfile,
        AnchoredVWAP,
        RandomScout,
    )
}
