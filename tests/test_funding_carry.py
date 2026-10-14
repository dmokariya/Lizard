import dataclasses
import random
import unittest

from lizard import backtest
from lizard.config import Settings, load_settings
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


class _OpenSpy(backtest.PaperBroker):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.opens: list[tuple[str, str]] = []

    def open(self, symbol, strategy, side, *a, **k):
        self.opens.append((symbol, side))
        return super().open(symbol, strategy, side, *a, **k)


class FundingCarryNullTests(unittest.TestCase):
    def test_null_control_discards_the_funding_ranking(self):
        # The zero-information null must randomise which symbols are selected.
        # Regression: it shuffled the already-assigned (symbol, side) picks, so
        # the "null" carried exactly the same funding ranking as the strategy.
        t0 = 1_700_000_000
        bars = {s: [{"time": t0 + i * 3600, "open": 100.0, "high": 101.0, "low": 99.0,
                     "close": 100.0, "volume": 1.0} for i in range(8)]
                for s in ("A", "B", "C", "D")}
        funding = {"A": [(t0, 0.10)], "B": [(t0, 0.05)],
                   "C": [(t0, -0.05)], "D": [(t0, -0.10)]}
        s = dataclasses.replace(load_settings(), cross_sectional_k=1, atr_period=3,
                                atr_stop_mult=1.0, min_risk_cost_mult=0.0,
                                context_timeframe="1h", max_holding_hours=1_000_000.0)
        specs = {sym: {"contract_value": 1.0} for sym in bars}

        def run(null, rng=None):
            broker = _OpenSpy(dataclasses.replace(s, fill_mode="taker"),
                              starting_equity=1_000_000.0)
            broker.funding_by_sym = funding
            backtest._walk_funding_carry(
                list(bars), bars, funding, s, specs, lambda t: "neutral",
                {}, {}, broker, null=null, rng=rng, resolution="1h")
            return set(broker.opens)

        real = run(False)
        self.assertEqual(real, {("D", "long"), ("A", "short")})
        null_sets = [run(True, random.Random(seed)) for seed in range(6)]
        self.assertTrue(any(ms != real for ms in null_sets),
                        f"null never left the funding ranking: {null_sets}")


if __name__ == "__main__":
    unittest.main()
