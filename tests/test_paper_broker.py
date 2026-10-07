import unittest
from datetime import datetime, timedelta, timezone

from lizard import lifecycle as lc
from lizard.config import Settings
from lizard.market import settlement_rate_sum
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

    def test_funding_rate_is_percent_not_fraction(self):
        # Delta quotes funding as a percent (0.01 == 0.01% per settlement).
        b = PaperBroker(Settings(fill_mode="taker", funding_interval_hours=8.0),
                        starting_equity=10_000.0)
        pos = b.open("BTCUSD", "MomentumRider", "long", 1, 100.0, 95.0, 110.0, 1.0,
                     "t", funding_rate=0.01, client_id="fund-1")
        pos.opened_at = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        fill = b.close("BTCUSD", 100.0, "time")
        periods = b._funding_periods(pos.opened_at, fill.closed_at)
        self.assertGreaterEqual(periods, 3)
        self.assertAlmostEqual(fill.funding, (0.01 / 100.0) * pos.notional * periods, places=6)
        # A one-period 0.01% charge is tiny, never 1% of notional.
        self.assertLess(abs(fill.funding), 0.05 * pos.notional)

    def test_engine_funding_override_is_used(self):
        b = PaperBroker(Settings(fill_mode="taker"), starting_equity=10_000.0)
        b.open("BTCUSD", "MomentumRider", "long", 1, 100.0, 95.0, 110.0, 1.0, "t",
               funding_rate=0.5, client_id="c1")  # deliberately wrong entry rate
        fill = b.close("BTCUSD", 100.0, "time", funding_cost=3.25)
        self.assertAlmostEqual(fill.funding, 3.25)  # override wins

    def test_exit_spread_is_used_for_the_exit_leg(self):
        b = PaperBroker(Settings(fill_mode="taker"), starting_equity=10_000.0)
        b.open("BTCUSD", "MomentumRider", "long", 1, 100.0, 95.0, 110.0, 1.0, "t",
               half_spread=0.05, client_id="c1")
        fill_tight = b.close("BTCUSD", 100.0, "time", exit_half_spread=0.05)

        b2 = PaperBroker(Settings(fill_mode="taker"), starting_equity=10_000.0)
        b2.open("BTCUSD", "MomentumRider", "long", 1, 100.0, 95.0, 110.0, 1.0, "t",
                half_spread=0.05, client_id="c1")
        fill_wide = b2.close("BTCUSD", 100.0, "time", exit_half_spread=0.5)
        self.assertGreater(fill_wide.spread_cost, fill_tight.spread_cost)
        self.assertLess(fill_wide.pnl, fill_tight.pnl)

    def test_exit_fee_is_charged_on_exit_turnover(self):
        b = PaperBroker(Settings(fill_mode="taker"), starting_equity=10_000.0)
        pos = b.open("BTCUSD", "MomentumRider", "long", 1, 100.0, 95.0, 200.0, 1.0,
                     "t", half_spread=0.0, client_id="c1")
        fill = b.close("BTCUSD", 200.0, "target")
        self.assertAlmostEqual(
            fill.exit_fee, pos.qty * pos.contract_value * fill.exit_price * b.s.taker_fee, places=6)
        # Exit turnover is larger than entry, so the exit commission is too.
        self.assertGreater(fill.exit_fee, fill.entry_fee)

    def test_settlement_rate_sum(self):
        # t=0 is a settlement boundary; rates observed at boundaries.
        series = [(0.0, 0.01), (8 * 3600.0, 0.02), (16 * 3600.0, 0.03)]
        # open just after 0 -> one settlement (8h) -> rate at that boundary
        self.assertAlmostEqual(settlement_rate_sum(series, 1.0, 8 * 3600.0, 8.0), 0.02)
        # two settlements -> 0.02 + 0.03
        self.assertAlmostEqual(settlement_rate_sum(series, 1.0, 16 * 3600.0, 8.0), 0.05)
        self.assertEqual(settlement_rate_sum([], 0.0, 3600.0, 8.0), 0.0)


if __name__ == "__main__":
    unittest.main()
