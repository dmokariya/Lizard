import dataclasses
import os
import tempfile
import unittest

from lizard import backtest
from lizard.config import Settings, load_settings
from lizard.engine import Engine
from lizard.learning import timeframe_multipliers
from lizard.paper import Fill, PaperBroker
from lizard.store import Store
from lizard.strategies import Signal


def engine_for(tmp, **over):
    s = load_settings()
    kwargs = dict(db_path=os.path.join(tmp, "lizard.db"), live_trading=False,
                  feed_enabled=False, starting_equity=10_000.0)
    kwargs.update(over)
    return Engine(dataclasses.replace(s, **kwargs))


def fill(strategy="MomentumRider", symbol="BTCUSD", pnl=1.0, timeframe="30m",
         client_id="c1"):
    return Fill(symbol=symbol, strategy=strategy, side="long", qty=1,
                entry_price=100.0, exit_price=101.0, stop_price=99.0,
                target_price=102.0, pnl=pnl, reason="target", timeframe=timeframe,
                opened_at="2024-01-01T00:00:00+00:00",
                closed_at="2024-01-01T01:00:00+00:00",
                entry_fee=0.1, exit_fee=0.1, notional=100.0, client_id=client_id)


def bucket(trades, days, exp, pf, cap):
    return {"trades": trades, "active_days": days, "consecutive_days": days,
            "span_days": float(days), "expectancy": exp, "profit_factor": pf,
            "avg_capture": cap}


class SignalTimeframeTests(unittest.TestCase):
    def test_defaults_to_empty(self):
        self.assertEqual(Signal("S", "BTCUSD", "long", 1.0, 0.9, 1.1, "r").timeframe, "")


class TimeframeStatsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = Store(os.path.join(self.tmp, "tb.db"))

    def tearDown(self):
        try:
            self.store.close()
        except Exception:  # noqa: BLE001
            pass

    def test_stats_group_by_timeframe(self):
        self.store.record_trade(fill(timeframe="5m", client_id="a"), timeframe="5m")
        self.store.record_trade(fill(timeframe="5m", client_id="b"), timeframe="5m")
        self.store.record_trade(fill(timeframe="1h", client_id="c"), timeframe="1h")
        stats = self.store.timeframe_stats()
        self.assertEqual(stats[("MomentumRider", "5m")]["trades"], 2)
        self.assertEqual(stats[("MomentumRider", "1h")]["trades"], 1)

    def test_untimed_trades_are_excluded(self):
        self.store.record_trade(fill(timeframe=None, client_id="a"), timeframe=None)
        self.assertEqual(self.store.timeframe_stats(), {})


class TimeframeMultiplierTests(unittest.TestCase):
    def setUp(self):
        self.s = Settings(min_sample_size=10, promotion_days=10,
                          learning_weight=0.25, explore_weight=0.05)

    def test_losing_bar_size_is_throttled(self):
        out = timeframe_multipliers({("A", "5m"): bucket(20, 12, -1.0, 0.5, 0.2)}, self.s)
        self.assertEqual(out[("A", "5m")], self.s.explore_weight)

    def test_thin_sample_is_left_alone(self):
        self.assertEqual(timeframe_multipliers({("A", "5m"): bucket(3, 3, -9.0, 0.1, 0.0)}, self.s), {})

    def test_profitable_bar_size_is_left_alone(self):
        self.assertEqual(timeframe_multipliers({("A", "1h"): bucket(20, 12, 2.0, 1.5, 0.6)}, self.s), {})

    def test_poor_capture_is_throttled(self):
        out = timeframe_multipliers({("A", "30m"): bucket(20, 12, 1.0, 1.5, 0.1)}, self.s)
        self.assertEqual(out[("A", "30m")], self.s.explore_weight)

    def test_throttles_after_tf_throttle_days_not_promotion_days(self):
        # A bleeding bar size must be caught in days, not after promotion_days.
        out = timeframe_multipliers({("A", "5m"): bucket(20, 2, -1.0, 0.5, 0.2)}, self.s)
        self.assertEqual(out[("A", "5m")], self.s.explore_weight)

    def test_low_capture_on_thin_sample_is_not_early_throttled(self):
        # A profitable-but-low-capture bucket (e.g. a carry trade) keeps its
        # weight until it has the full promotion sample.
        out = timeframe_multipliers({("A", "1h"): bucket(13, 2, 4.9, 1.5, 0.1)}, self.s)
        self.assertEqual(out, {})


class EngineTimeframeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_per_timeframe_tuning_falls_back_to_name_level(self):
        e = engine_for(self.tmp)
        e._tuning = {("MomentumRider", "5m"): {"atr_stop_mult": 5.0},
                     "MomentumRider": {"atr_stop_mult": 2.0}}
        self.assertEqual(e._tuned_settings("MomentumRider", "5m").atr_stop_mult, 5.0)
        self.assertEqual(e._tuned_settings("MomentumRider", "1h").atr_stop_mult, 2.0)
        self.assertEqual(e._tuned_settings("MomentumRider").atr_stop_mult, 2.0)
        self.assertEqual(e._tuned_settings("OtherStrategy", "5m").atr_stop_mult,
                         e.s.atr_stop_mult)
        e.close()

    def test_evaluate_tags_the_firing_timeframe_and_respects_cost_fallthrough(self):
        e = engine_for(self.tmp)

        class Stub:
            regimes = ()
            endpoints = ("candles",)

            def generate(self, symbol, bars, settings, context=None):
                tf = (bars[0] or {}).get("tf")
                if tf == "5m":
                    return [Signal("Stub", symbol, "long", 100.0, 99.9, 101.0, "tight")]
                return [Signal("Stub", symbol, "long", 100.0, 90.0, 110.0, "wide")]

        bars_by_tf = {"5m": {"BTCUSD": [{"tf": "5m"}]}, "1h": {"BTCUSD": [{"tf": "1h"}]}}
        sig, reason = e._evaluate(Stub, "Stub", "BTCUSD", bars_by_tf,
                                  {"best_bid": 99.9, "best_ask": 100.1})
        self.assertEqual(reason, "")
        self.assertEqual(sig.reason, "wide")
        self.assertEqual(sig.timeframe, "1h")
        e.close()

    def test_open_stamps_timeframe_on_position_and_archived_trade(self):
        e = engine_for(self.tmp)
        sig = Signal("MomentumRider", "BTCUSD", "long", 100.0, 95.0, 110.0, "m",
                     timeframe="30m")
        ok = e._open("BTCUSD", "MomentumRider", sig,
                     {"best_bid": 99.9, "best_ask": 100.1}, 1.0, 1.0, regime="trend")
        self.assertTrue(ok)
        pos = e.broker.positions["BTCUSD"]
        self.assertEqual(pos.timeframe, "30m")
        closed = e.broker.close("BTCUSD", 110.0, "target")
        e._archive_closed(pos, closed)
        row = e.store.list_trades()[0]
        self.assertEqual(row["timeframe"], "30m")
        self.assertEqual(e.store.timeframe_stats()[("MomentumRider", "30m")]["trades"], 1)
        e.close()

    def test_evaluate_prefers_unthrottled_timeframe(self):
        e = engine_for(self.tmp)

        class Stub:
            regimes = ()
            endpoints = ("candles",)

            def generate(self, symbol, bars, settings, context=None):
                tf = (bars[0] or {}).get("tf")
                return [Signal("Stub", symbol, "long", 100.0, 90.0, 110.0, tf)]

        bars_by_tf = {"5m": {"BTCUSD": [{"tf": "5m"}]}, "1h": {"BTCUSD": [{"tf": "1h"}]}}
        e._tf_weights = {("Stub", "5m"): e.s.explore_weight}
        sig, reason = e._evaluate(Stub, "Stub", "BTCUSD", bars_by_tf,
                                  {"best_bid": 99.9, "best_ask": 100.1},
                                  prefer_unthrottled=True)
        self.assertEqual(reason, "")
        self.assertEqual(sig.timeframe, "1h")     # throttled 5m skipped
        # Without the preference the first (5m) timeframe wins, as before.
        sig2, _ = e._evaluate(Stub, "Stub", "BTCUSD", bars_by_tf,
                              {"best_bid": 99.9, "best_ask": 100.1})
        self.assertEqual(sig2.timeframe, "5m")
        e.close()

    def test_timeframe_weight_throttles_position_sizing(self):
        e = engine_for(self.tmp)
        e._tf_weights = {("MomentumRider", "5m"): 0.0}
        sig = Signal("MomentumRider", "BTCUSD", "long", 100.0, 95.0, 110.0, "m",
                     timeframe="5m")
        e._open("BTCUSD", "MomentumRider", sig,
                {"best_bid": 99.9, "best_ask": 100.1}, 1.0, 1.0, regime="trend")
        self.assertNotIn("BTCUSD", e.broker.positions)
        e.close()


def tf_bars(step, n, tf, base=100.0):
    out = []
    for i in range(n):
        px = base + i * 0.2
        out.append({"time": 1_700_000_000 + i * step, "open": px, "high": px * 1.03,
                    "low": px * 0.99, "close": px, "volume": 100.0, "tf": tf})
    return out


class _Stub:
    regimes = ()

    def generate(self, symbol, bars, settings, context=None):
        px = float(bars[-1]["close"])
        if (bars[-1] or {}).get("tf") == "15m":
            return [Signal("Stub", symbol, "long", px, px * 0.999, px * 1.001, "tight")]
        return [Signal("Stub", symbol, "long", px, px * 0.95, px * 1.05, "wide")]


class MultiTimeframeReplayTests(unittest.TestCase):
    def setUp(self):
        self.s = Settings(backtest_notional=1000.0)
        self.specs = {"BTCUSD": {"contract_value": 1.0}}
        self.bars_by_tf = {
            "15m": {"BTCUSD": tf_bars(900, 160, "15m")},
            "1h": {"BTCUSD": tf_bars(3600, 40, "1h")},
        }

    def test_walk_falls_through_to_wider_timeframe(self):
        broker = PaperBroker(self.s, starting_equity=1_000_000_000.0)
        per_strategy: dict = {}
        per_regime: dict = {}
        per_timeframe: dict = {}
        sym_bars = {tf: self.bars_by_tf[tf]["BTCUSD"] for tf in self.bars_by_tf}
        backtest._walk_strategy("Stub", _Stub, "BTCUSD", sym_bars, self.s,
                                self.specs, lambda t: "trend", per_strategy, per_regime, broker,
                                timeframes=("15m", "1h"), per_timeframe=per_timeframe)
        rows = per_strategy.get("Stub") or []
        self.assertTrue(rows)
        self.assertTrue(all(r["timeframe"] == "1h" for r in rows))
        self.assertNotIn(("Stub", "15m"), per_timeframe)
        self.assertEqual(len(per_timeframe[("Stub", "1h")]), len(rows))

    def test_run_backtest_reports_per_timeframe_stats(self):
        res = backtest.run_backtest(
            self.s, ["BTCUSD"], self.bars_by_tf["15m"], self.specs,
            _regimes=["trend"] * 200,
            timeframes=("15m", "1h"), bars_by_tf=self.bars_by_tf)
        self.assertEqual(res["timeframes"], ["15m", "1h"])
        for st in res["strategies"].values():
            self.assertEqual(set(st["timeframes"].keys()), {"15m", "1h"})


if __name__ == "__main__":
    unittest.main()
