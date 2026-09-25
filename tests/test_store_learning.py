import os
import tempfile
import unittest

from lizard.paper import Fill, Position
from lizard.store import Store


def fill(strategy="MomentumRider", symbol="BTCUSD", entry=100.0, exit_=101.0,
         qty=1, pnl=1.0, client_id="c1"):
    return Fill(symbol=symbol, strategy=strategy, side="long", qty=qty,
                entry_price=entry, exit_price=exit_, stop_price=99.0,
                target_price=102.0, pnl=pnl, reason="target",
                opened_at="2024-01-01T00:00:00+00:00",
                closed_at="2024-01-01T01:00:00+00:00",
                entry_fee=0.1, exit_fee=0.1, notional=100.0, client_id=client_id)


class LearningVerificationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = Store(os.path.join(self.tmp, "t.db"))

    def tearDown(self):
        self.store.close()

    def test_complete_trade_is_verified_and_counted(self):
        self.store.record_trade(fill())
        stats = self.store.strategy_stats()
        self.assertIn("MomentumRider", stats)
        self.assertEqual(stats["MomentumRider"]["trades"], 1)

    def test_missing_exit_price_is_excluded(self):
        self.store.record_trade(fill(exit_=0.0))
        self.assertEqual(self.store.strategy_stats(), {})
        self.assertEqual(self.store.cost_summary()["trades"], 0)

    def test_mirrored_live_strategy_is_excluded(self):
        self.store.record_trade(fill(strategy="live"))
        self.store.record_trade(fill(strategy="external"))
        self.assertEqual(self.store.strategy_stats(), {})

    def test_learning_only_sees_verified_rows(self):
        self.store.record_trade(fill(client_id="good"))
        self.store.record_trade(fill(exit_=0.0, client_id="bad"))
        self.store.record_trade(fill(strategy="external", client_id="mirror"))
        stats = self.store.strategy_stats()
        self.assertEqual(stats["MomentumRider"]["trades"], 1)
        self.assertEqual(self.store.excursion_summary()["trades"], 1)
        self.assertEqual(self.store.exit_reason_counts().get("target"), 1)

    def test_record_trade_can_delete_position_atomically(self):
        pos = Position(symbol="BTCUSD", strategy="MomentumRider", side="long", qty=1,
                       entry_price=100.0, stop_price=95.0, target_price=110.0,
                       contract_value=1.0, notional=100.0, entry_fee=0.2,
                       opened_at="2024-01-01T00:00:00+00:00", reason="r",
                       client_id="c1")
        self.store.save_position(pos)
        self.store.record_trade(fill(client_id="c1"), delete_position="c1")
        self.assertEqual(self.store.load_positions(), [])       # deleted in same commit
        self.assertEqual(self.store.count_trades(), 1)
        # Without the flag the position row is left untouched.
        self.store.save_position(pos)
        self.store.record_trade(fill(client_id="c1"))
        self.assertEqual(len(self.store.load_positions()), 1)

    def test_pnl_breakdown_ignores_unverified(self):
        self.store.record_trade(fill(client_id="good"))
        self.store.record_trade(fill(exit_=0.0, client_id="bad"))
        self.assertEqual(self.store.pnl_breakdown()["all"]["trades"], 1)


if __name__ == "__main__":
    unittest.main()
