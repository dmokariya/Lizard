import dataclasses
import os
import tempfile
import unittest

from lizard import hypotheses, lab
from lizard import history as H
from lizard.store import Store
from tests.test_walk_forward import settings_for, synth_bars


class FakeMarket:
    def __init__(self):
        self.calls = 0

    def history_candles(self, symbols, res, days):
        self.calls += 1
        return {s: [{"time": i, "open": 1.0, "high": 1.0, "low": 1.0,
                     "close": 1.0, "volume": 1.0} for i in range(12)] for s in symbols}

    def funding_history_deep(self, symbols, days):
        return {s: [[1, 0.01], [2, 0.02]] for s in symbols}


class EmptyMarket(FakeMarket):
    def history_candles(self, symbols, res, days):
        self.calls += 1
        return {s: [] for s in symbols}


class HistoryCacheTests(unittest.TestCase):
    def test_load_caches_to_disk(self):
        tmp = tempfile.mkdtemp()
        m = FakeMarket()
        d1 = H.load(m, ["BTCUSD", "ETHUSD"], ("15m", "1h"), 30, cache_dir=tmp)
        self.assertEqual(m.calls, 2)                 # one fetch per timeframe
        d2 = H.load(m, ["BTCUSD", "ETHUSD"], ("15m", "1h"), 30, cache_dir=tmp)
        self.assertEqual(m.calls, 2)                 # served from cache
        self.assertEqual(d1["timeframes"], ["15m", "1h"])
        self.assertIn("funding", d1)

    def test_rate_limited_fetch_is_not_cached(self):
        tmp = tempfile.mkdtemp()
        with self.assertRaises(RuntimeError):
            H.load(EmptyMarket(), ["BTCUSD", "ETHUSD"], ("15m",), 30, cache_dir=tmp)

    def test_stale_cache_is_refetched(self):
        tmp = tempfile.mkdtemp()
        m = FakeMarket()
        H.load(m, ["BTCUSD"], ("15m",), 30, cache_dir=tmp, ttl_hours=0.0)
        self.assertEqual(m.calls, 1)
        H.load(m, ["BTCUSD"], ("15m",), 30, cache_dir=tmp, ttl_hours=0.0)
        self.assertEqual(m.calls, 2)                 # TTL expired -> refetched


class LabEvaluateTests(unittest.TestCase):
    def setUp(self):
        self.s = settings_for(backtest_days=30, backtest_resolution="1h", wfo_folds=2)
        self.symbols = ["BTCUSD", "ETHUSD"]
        self.bars = {"BTCUSD": synth_bars(phase=0.0), "ETHUSD": synth_bars(base=50.0, phase=0.7)}
        self.specs = {s: {"contract_value": 1.0} for s in self.symbols}

    def test_verdicts_structure(self):
        rep = lab.evaluate(self.s, self.symbols, self.bars, self.specs, null_seeds=1)
        for key in ("funding_carry_edge", "maker_beats_taker", "low_frequency_edge",
                    "cross_sectional_relative_value"):
            self.assertIn(key, rep["results"])
            self.assertIn(rep["results"][key][0], ("supported", "rejected"))
        self.assertIn("multiple_testing", rep)

    def test_evaluate_accepts_a_measured_maker_model(self):
        maker_settings = dataclasses.replace(self.s, maker_fill_prob=0.0,
                                             maker_adverse_selection_bps=0.0)
        rep = lab.evaluate(self.s, self.symbols, self.bars, self.specs, null_seeds=1,
                           maker_settings=maker_settings)
        self.assertIn("maker_net", rep)

    def test_record_writes_registry(self):
        tmp = tempfile.mkdtemp()
        store = Store(os.path.join(tmp, "l.db"))
        hypotheses.seed(store)
        rep = lab.evaluate(self.s, self.symbols, self.bars, self.specs, null_seeds=1)
        lab.record(store, rep)
        h = store.hypothesis("funding_carry_edge")
        self.assertIn(h["status"], ("supported", "rejected"))
        self.assertTrue(h["verdict"])
        store.close()


if __name__ == "__main__":
    unittest.main()
