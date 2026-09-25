import unittest

from lizard import lifecycle as lc
from lizard.config import Settings
from lizard.paper import PaperBroker


class PaperBrokerLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.broker = PaperBroker(Settings(fill_mode="taker"), starting_equity=10_000.0)

    def open(self):
        return self.broker.open("BTCUSD", "MomentumRider", "long", 1, 100.0, 95.0,
                                110.0, 1.0, "test", half_spread=0.05, client_id="c1")

    def test_open_marks_position_open_with_identity(self):
        pos = self.open()
        self.assertEqual(pos.state, lc.OPEN)
        self.assertEqual(pos.venue, "paper")
        self.assertEqual(pos.client_id, "c1")
        self.assertIn("BTCUSD", self.broker.positions)

    def test_close_produces_verified_fill_and_terminal_state(self):
        pos = self.open()
        fill = self.broker.close("BTCUSD", 105.0, "target")
        self.assertIsNotNone(fill)
        self.assertEqual(fill.client_id, "c1")
        self.assertEqual(pos.state, lc.CLOSED)
        self.assertNotIn("BTCUSD", self.broker.positions)
        self.assertGreater(fill.pnl, 0)

    def test_double_close_does_not_duplicate(self):
        self.open()
        first = self.broker.close("BTCUSD", 105.0, "target")
        second = self.broker.close("BTCUSD", 105.0, "target")
        self.assertIsNotNone(first)
        self.assertIsNone(second)

    def test_equity_round_trip(self):
        start = self.broker.equity
        self.open()
        self.assertLess(self.broker.equity, start)  # entry fee deducted
        self.broker.close("BTCUSD", 100.0, "time")  # flat price -> only costs
        self.assertLess(self.broker.equity, start)

    def test_poll_fills_is_a_noop(self):
        self.assertEqual(self.broker.poll_fills(), [])


if __name__ == "__main__":
    unittest.main()
