import os
import tempfile
import unittest

from lizard.paper import Fill
from lizard.store import Store


def fill(strategy="MomentumRider", kind="EDGE", pnl=1.0):
    return Fill(symbol="BTCUSD", strategy=strategy, side="long", qty=1,
                entry_price=100.0, exit_price=101.0, stop_price=99.0,
                target_price=102.0, pnl=pnl, reason="target",
                opened_at="2024-01-01T00:00:00+00:00",
                closed_at="2024-01-01T01:00:00+00:00", notional=100.0, kind=kind)


class ExplorationIsolationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = Store(os.path.join(self.tmp, "t.db"))

    def tearDown(self):
        self.store.close()

    def test_exploration_does_not_distort_owning_strategy(self):
        self.store.record_trade(fill(kind="EDGE", pnl=5.0))
        self.store.record_trade(fill(kind="LEARNING", pnl=-1.0))
        self.store.record_trade(fill(kind="EXPLORATION", pnl=99.0))
        stats = self.store.strategy_stats()["MomentumRider"]
        # Only EDGE + LEARNING are counted; the +99 exploration coin-flip is not.
        self.assertEqual(stats["trades"], 2)
        self.assertAlmostEqual(stats["gross_pnl"], 4.0)

    def test_randomscout_baseline_remains_visible(self):
        self.store.record_trade(fill(strategy="RandomScout", kind="EXPLORATION", pnl=-2.0))
        stats = self.store.strategy_stats()
        self.assertIn("RandomScout", stats)
        self.assertEqual(stats["RandomScout"]["trades"], 1)

    def test_regime_stats_also_isolate_exploration(self):
        f = fill(kind="EXPLORATION", pnl=50.0)
        self.store.record_trade(f, regime="trend")
        self.assertEqual(self.store.regime_stats(), {})

    def test_kind_persisted_on_trade_rows(self):
        self.store.record_trade(fill(kind="EXPLORATION"))
        self.assertEqual(self.store.list_trades()[0]["kind"], "EXPLORATION")


if __name__ == "__main__":
    unittest.main()
