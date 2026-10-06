import dataclasses
import os
import tempfile
import unittest

from lizard.config import load_settings
from lizard.engine import Engine
from lizard.live import LiveBroker
from lizard.strategies import Signal
from tests.test_live_broker import FakeDesk, mark_live_ready


def engine_for(tmp, **over):
    s = load_settings()
    kwargs = dict(db_path=os.path.join(tmp, "lizard.db"), live_trading=False,
                  feed_enabled=False, starting_equity=10_000.0)
    kwargs.update(over)
    return Engine(dataclasses.replace(s, **kwargs))


class RejectionAccountingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.sig = Signal("MomentumRider", "BTCUSD", "long", 100.0, 95.0, 110.0, "m")

    def test_cost_rejection_is_counted_and_recorded(self):
        e = engine_for(self.tmp)
        tight = Signal("MomentumRider", "BTCUSD", "long", 100.0, 99.9, 101.0, "tight")
        ok = e._open("BTCUSD", "MomentumRider", tight, {"best_bid": 99.95, "best_ask": 100.05},
                     1.0, 1.0, regime="trend")
        self.assertFalse(ok)
        self.assertGreaterEqual(e._funnel["cost_rejected"], 1)
        self.assertGreaterEqual(e.store.rejection_counts().get("cost_rejected", 0), 1)
        e.close()

    def test_risk_rejection_is_classified_as_risk(self):
        e = engine_for(self.tmp, max_risk_per_trade_pct=0.0)
        ok = e._open("BTCUSD", "MomentumRider", self.sig, {"best_bid": 99.9, "best_ask": 100.1},
                     1.0, 1.0, regime="trend")
        self.assertFalse(ok)
        self.assertGreaterEqual(e._funnel["risk_rejected"], 1)
        e.close()

    def test_capacity_rejection_is_classified_as_capacity(self):
        e = engine_for(self.tmp, max_position_notional_frac=0.00001)
        ok = e._open("BTCUSD", "MomentumRider", self.sig, {"best_bid": 99.9, "best_ask": 100.1},
                     1.0, 1.0, regime="trend")
        self.assertFalse(ok)
        self.assertGreaterEqual(e._funnel["capacity_rejected"], 1)
        e.close()

    def test_tight_short_timeframe_falls_through_to_wider(self):
        e = engine_for(self.tmp)

        class Stub:
            regimes = ()
            endpoints = ("candles",)

            def generate(self, symbol, bars, settings, context=None):
                tf = (bars[0] or {}).get("tf")
                if tf == "15m":
                    return [Signal("Stub", symbol, "long", 100.0, 99.9, 101.0, "tight")]
                return [Signal("Stub", symbol, "long", 100.0, 90.0, 110.0, "wide")]

        bars_by_tf = {"15m": {"BTCUSD": [{"tf": "15m"}]}, "1h": {"BTCUSD": [{"tf": "1h"}]}}
        sig, reason = e._evaluate(Stub, "Stub", "BTCUSD", bars_by_tf,
                                  {"best_bid": 99.9, "best_ask": 100.1})
        self.assertEqual(reason, "")
        self.assertEqual(sig.reason, "wide")
        e.close()

    def test_exploration_blocked_on_live_by_default(self):
        e = engine_for(self.tmp, live_trading=True)
        e.broker = LiveBroker(FakeDesk(), e.s)
        e.broker.equity = 10_000.0
        mark_live_ready(e, "BTCUSD")
        ok = e._open("BTCUSD", "RandomScout", self.sig, {"best_bid": 99.9, "best_ask": 100.1},
                     1.0, 0.25, regime="trend", kind="EXPLORATION")
        self.assertFalse(ok)
        self.assertIn("exploration_rejected", e.store.rejection_counts())
        e.close()

    def test_exploration_allowed_on_live_when_enabled(self):
        e = engine_for(self.tmp, live_trading=True, exploration_live_enabled=True)
        e.broker = LiveBroker(FakeDesk(), e.s)
        e.broker.equity = 10_000.0
        mark_live_ready(e, "BTCUSD")
        ok = e._open("BTCUSD", "RandomScout", self.sig, {"best_bid": 99.9, "best_ask": 100.1},
                     1.0, 0.25, regime="trend", kind="EXPLORATION")
        self.assertTrue(ok)
        self.assertEqual(e.broker.positions["BTCUSD"].kind, "EXPLORATION")
        e.close()


if __name__ == "__main__":
    unittest.main()
