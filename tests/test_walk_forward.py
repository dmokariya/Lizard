import dataclasses
import math
import os
import tempfile
import unittest

from lizard import backtest
from lizard.config import load_settings
from lizard.engine import Engine
from lizard.strategies import STRATEGIES


def settings_for(**over):
    s = load_settings()
    kwargs = dict(backtest_days=30, backtest_resolution="1h", bar_limit=300)
    kwargs.update(over)
    return dataclasses.replace(s, **kwargs)


def synth_bars(n=320, base=100.0, phase=0.0):
    bars = []
    for i in range(n):
        px = base + 20.0 * math.sin(i / 25.0 + phase) + i * 0.05
        bars.append({"time": 1_700_000_000 + i * 3600, "open": px, "high": px * 1.004,
                     "low": px * 0.996, "close": px, "volume": 100.0 + (i % 7) * 15})
    return bars


class WalkForwardTests(unittest.TestCase):
    def setUp(self):
        self.s = settings_for()
        self.symbols = ["BTCUSD", "ETHUSD"]
        self.bars = {"BTCUSD": synth_bars(phase=0.0), "ETHUSD": synth_bars(base=50.0, phase=0.7)}
        self.specs = {s: {"contract_value": 1.0} for s in self.symbols}
        self.regimes = ["trend"] * len(self.bars["BTCUSD"])

    def test_walk_forward_structure_and_folds(self):
        wfo = backtest.run_walk_forward(
            self.s, self.symbols, self.bars, self.specs, folds=3,
            fill_mode="taker", null_seeds=1, _regimes=self.regimes)
        self.assertEqual(wfo["folds"], 3)
        self.assertEqual(wfo["null_seeds"], 1)
        self.assertTrue(set(("MomentumRider", "FundingFarmer", "CrossSection")).issubset(wfo["strategies"]))
        for name, st in wfo["strategies"].items():
            self.assertEqual(len(st["per_fold"]), 3, name)
            self.assertGreaterEqual(st["fold_consistency"], 0.0)
            self.assertLessEqual(st["fold_consistency"], 1.0)
            self.assertIn(st["beats_null"], (True, False, None))
            folded = sum(f["trades"] for f in st["per_fold"])
            self.assertEqual(folded, st["trades"], name)

    def test_multiframe_replay_reads_tf_first_bars(self):
        # bars_by_tf is {timeframe: {symbol: bars)}; a symbol-first mix-up here
        # silently produced zero trades.
        bars_by_tf = {"15m": self.bars, "1h": self.bars}
        res = backtest.run_backtest(self.s, self.symbols, self.bars, self.specs,
                                    _regimes=self.regimes, timeframes=("15m", "1h"),
                                    bars_by_tf=bars_by_tf, fill_mode="taker")
        total = sum(s["trades"] for s in res["strategies"].values())
        self.assertGreater(total, 0)

    def test_walk_forward_reports_deflated_sharpe(self):
        wfo = backtest.run_walk_forward(
            self.s, self.symbols, self.bars, self.specs, folds=3,
            fill_mode="taker", null_seeds=1, _regimes=self.regimes)
        self.assertIn("multiple_testing", wfo)
        self.assertIn("n_trials", wfo["multiple_testing"])
        for st in wfo["strategies"].values():
            self.assertIn("deflated_sharpe", st["multiple_testing"])
            self.assertLessEqual(st["multiple_testing"]["deflated_sharpe"], 1.0)

    def test_null_replay_restores_strategy_generators(self):
        original = {n: STRATEGIES[n].generate for n in
                    ("MomentumRider", "FundingFarmer", "CrossSection", "RSISwing")}
        backtest.run_walk_forward(
            self.s, self.symbols, self.bars, self.specs, folds=2,
            fill_mode="taker", null_seeds=1, _regimes=self.regimes)
        for name, gen in original.items():
            self.assertIs(STRATEGIES[name].generate, gen, name)

    def test_run_backtest_still_aggregates_after_refactor(self):
        res = backtest.run_backtest(self.s, self.symbols, self.bars, self.specs,
                                    _regimes=self.regimes, fill_mode="taker")
        self.assertIn("strategies", res)
        self.assertIn("regimes", res)
        mr = res["strategies"]["MomentumRider"]
        for key in ("trades", "expectancy", "profit_factor", "oos_expectancy", "is_expectancy"):
            self.assertIn(key, mr)
        self.assertNotIn("per_fold", mr)


class EntryTimingTests(unittest.TestCase):
    def test_cross_section_does_not_exit_on_the_entry_bar(self):
        # The decision is made on the context bar's close, so the entry bar's
        # own range (which may pierce the stop) must not be scanned for exits.
        # Regression: _walk_cross_section used the bar's OPEN time as the entry
        # timestamp, letting the same bar stop the trade out with hindsight.
        t0 = 1_700_000_000
        base = 100.0

        def bars_for(closes):
            out = []
            for i, c in enumerate(closes):
                out.append({"time": t0 + i * 3600, "open": c, "high": c + 0.5,
                            "low": c - 0.5, "close": c, "volume": 1.0})
            # Entry bar (index 4) pierces a stop placed just below its close.
            out[4]["high"] = base + 0.5
            out[4]["low"] = base - 1.5
            return out

        a = bars_for([100, 100, 105, 105, base, base, base, base, base, base, base, base])
        b = bars_for([100, 100, 95, 95, base, base, base, base, base, base, base, base])
        s = dataclasses.replace(
            load_settings(), cross_sectional_k=1, cross_sectional_lookback=2,
            atr_period=3, atr_stop_mult=1.0, min_risk_cost_mult=0.0,
            context_timeframe="1h", max_holding_hours=2.0)
        specs = {"A": {"contract_value": 1.0}, "B": {"contract_value": 1.0}}
        per_strategy, per_regime = {}, {}
        broker = backtest.PaperBroker(dataclasses.replace(s, fill_mode="taker"),
                                      starting_equity=1_000_000.0)
        broker.funding_by_sym = {}
        backtest._walk_cross_section(
            ["A", "B"], {"A": a, "B": b}, s, specs,
            lambda t: "mean_reversion", per_strategy, per_regime, broker,
            resolution="1h")
        rows = [r for r in per_strategy.get("CrossSection", []) if r["symbol"] == "A"]
        self.assertTrue(rows, "expected a long-A candidate to trade")
        for r in rows:
            self.assertGreater(r["closed_at"], r["opened_at"])
            self.assertNotEqual(r["reason"], "stop")


class EngineWalkForwardTests(unittest.TestCase):
    def test_run_walk_forward_persists_and_survives_restart(self):
        tmp = tempfile.mkdtemp()
        s = dataclasses.replace(load_settings(), db_path=os.path.join(tmp, "w.db"),
                                feed_enabled=False, backtest_resolution="1h", backtest_days=45,
                                wfo_folds=3, wfo_null_seeds=1)
        bars = {"BTCUSD": synth_bars(phase=0.0), "ETHUSD": synth_bars(base=50.0, phase=0.7)}
        e = Engine(s)
        e.market.refresh_universe = lambda force=False: []
        e.market.symbols = lambda: list(bars)
        e.market.product_specs = lambda: {k: {"contract_value": 1.0} for k in bars}
        e.market.history_candles = lambda symbols, res, days: bars
        e.market.funding_history_deep = lambda symbols, days: {}
        try:
            res = e.run_walk_forward()
            self.assertTrue(res["ok"])
            self.assertIsNotNone(e.walk_forward_latest())
            self.assertEqual(e.walk_forward_latest()["folds"], 3)
        finally:
            e.close()
        e2 = Engine(s)
        try:
            self.assertIsNotNone(e2.walk_forward_latest())
            self.assertEqual(e2.walk_forward_latest()["folds"], 3)
        finally:
            e2.close()


if __name__ == "__main__":
    unittest.main()
