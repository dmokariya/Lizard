import unittest

from lizard.config import Settings
from lizard.strategies import STRATEGIES, FundingCarry


def _bars(n=6):
    return [{"time": i, "open": 1.0, "high": 1.1, "low": 0.9, "close": 1.0, "volume": 1.0}
            for i in range(n)]


class FundingCarryTests(unittest.TestCase):
    def setUp(self):
        self.s = Settings(cross_sectional_k=1, atr_period=3, atr_stop_mult=2.0)

    def test_registered(self):
        self.assertIn("FundingCarry", STRATEGIES)

    def test_picks_funding_extremes_market_neutral(self):
        symbols = ["A", "B", "C", "D"]
        bars = {sym: _bars() for sym in symbols}
        context = {"funding": {"A": [0.01], "B": [0.02], "C": [-0.01], "D": [-0.02]}}
        sigs = FundingCarry().generate_universe(
            symbols, {self.s.context_timeframe: bars}, self.s, context=context)
        sides = {(x.symbol, x.side) for x in sigs}
        self.assertIn(("D", "long"), sides)    # most negative funding -> long
        self.assertIn(("B", "short"), sides)   # most positive funding -> short
        self.assertEqual(len(sigs), 2)

    def test_needs_enough_symbols(self):
        sigs = FundingCarry().generate_universe(
            ["A"], {self.s.context_timeframe: {"A": _bars()}}, self.s,
            context={"funding": {"A": [0.01]}})
        self.assertEqual(sigs, [])


if __name__ == "__main__":
    unittest.main()
