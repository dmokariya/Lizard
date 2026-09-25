import os
import tempfile
import unittest

from lizard import funnel
from lizard.store import Store


class FunnelModuleTests(unittest.TestCase):
    def test_keys_are_ordered_and_complete(self):
        for key in ("universe", "signals", "eligible", "intents", "filled", "closed",
                    "cost_rejected", "risk_rejected", "symbol_conflict",
                    "capacity_rejected", "duplicate_rejected", "exploration_rejected"):
            self.assertIn(key, funnel.KEYS)
        self.assertEqual(set(funnel.empty()), set(funnel.KEYS))

    def test_bump_and_merge(self):
        a = funnel.empty()
        funnel.bump(a, "signals")
        funnel.bump(a, "signals", 4)
        lifetime = funnel.empty()
        funnel.merge(lifetime, a)
        funnel.merge(lifetime, a)
        self.assertEqual(a["signals"], 5)
        self.assertEqual(lifetime["signals"], 10)


class FunnelStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = Store(os.path.join(self.tmp, "t.db"))

    def tearDown(self):
        self.store.close()

    def test_record_and_read_funnel_with_pruning(self):
        for i in range(5):
            self.store.record_funnel({"universe": i}, limit=3)
        hist = self.store.funnel_history(10)
        self.assertEqual(len(hist), 3)
        self.assertEqual(hist[0]["counts"]["universe"], 4)  # newest first

    def test_rejection_recording_and_counts(self):
        self.store.record_rejection(strategy="S", symbol="BTCUSD", side="long",
                                    entry_ref=100.0, stop_price=99.0, target_price=101.0,
                                    reason="cost_rejected", detail="too tight")
        self.store.record_rejection(strategy="S", symbol="ETHUSD", side="short",
                                    entry_ref=10.0, stop_price=11.0, target_price=9.0,
                                    reason="risk_rejected", detail="cap")
        counts = self.store.rejection_counts()
        self.assertEqual(counts["cost_rejected"], 1)
        self.assertEqual(counts["risk_rejected"], 1)
        self.assertEqual(len(self.store.rejections(reason="cost_rejected")), 1)

    def test_no_signal_is_not_persisted(self):
        self.store.record_rejection(strategy="S", symbol="BTCUSD", side="long",
                                    entry_ref=1.0, stop_price=0.9, target_price=1.1,
                                    reason="no_signal")
        self.assertEqual(self.store.rejection_counts(), {})

    def test_reset_clears_funnel_and_rejections(self):
        self.store.record_funnel({"universe": 3})
        self.store.record_rejection(strategy="S", symbol="BTCUSD", side="long",
                                    entry_ref=1.0, stop_price=0.9, target_price=1.1,
                                    reason="cost_rejected")
        self.store.reset()
        self.assertEqual(self.store.funnel_history(), [])
        self.assertEqual(self.store.rejection_counts(), {})

    def test_db_health(self):
        h = self.store.db_health()
        self.assertTrue(h["ok"])
        self.assertEqual(h["trades"], 0)


if __name__ == "__main__":
    unittest.main()
