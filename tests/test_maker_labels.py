import unittest

from lizard.config import Settings
from lizard.paper import PaperBroker


def open_close(settings):
    b = PaperBroker(settings, starting_equity=10_000.0)
    b.open("BTCUSD", "MomentumRider", "long", 1, 100.0, 95.0, 110.0, 1.0, "t",
           half_spread=0.05, client_id="c1", kind="EDGE")
    return b, b.close("BTCUSD", 100.0, "time")


class MakerLabelTests(unittest.TestCase):
    def test_paper_default_matches_live_market_order_execution(self):
        s = Settings()
        self.assertEqual(s.fill_mode, "taker")          # truthful default
        self.assertEqual(s.live_order_type, "market_order")  # live crosses too

    def test_taker_fill_labeled(self):
        b = PaperBroker(Settings(fill_mode="taker"), starting_equity=10_000.0)
        pos = b.open("BTCUSD", "MomentumRider", "long", 1, 100.0, 95.0, 110.0, 1.0, "t",
                     half_spread=0.05, kind="LEARNING")
        self.assertEqual(pos.execution_model, "taker_sim")
        self.assertEqual(pos.kind, "LEARNING")
        fill = b.close("BTCUSD", 100.0, "time")
        self.assertEqual(fill.execution_model, "taker_sim")
        self.assertEqual(fill.kind, "LEARNING")

    def test_maker_fill_labeled_and_haircut(self):
        b = PaperBroker(Settings(fill_mode="maker", maker_fill_prob=1.0,
                                 maker_adverse_selection_bps=0.0),
                        starting_equity=10_000.0)
        b.open("BTCUSD", "MomentumRider", "long", 1, 100.0, 95.0, 110.0, 1.0, "t",
               half_spread=0.05, client_id="c1")
        optimistic = b.close("BTCUSD", 100.0, "time")
        self.assertEqual(optimistic.execution_model, "maker_sim")

        b2 = PaperBroker(Settings(fill_mode="maker", maker_fill_prob=0.5,
                                  maker_adverse_selection_bps=2.0),
                         starting_equity=10_000.0)
        b2.open("BTCUSD", "MomentumRider", "long", 1, 100.0, 95.0, 110.0, 1.0, "t",
                half_spread=0.05, client_id="c1")
        realistic = b2.close("BTCUSD", 100.0, "time")
        # A posted quote is not assumed to fill: the haircut lowers net PnL.
        self.assertLess(realistic.pnl, optimistic.pnl)


if __name__ == "__main__":
    unittest.main()
