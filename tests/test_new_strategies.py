import unittest

from lizard.backtest import _BACKTEST_STRATEGIES
from lizard.config import Settings
from lizard.strategies import STRATEGIES, AnchoredVWAP, LiquiditySweep, OrderFlow, VolumeProfile


def bars(rows):
    return [{"time": i, "open": o, "high": h, "low": low, "close": c, "volume": v}
            for i, (o, h, low, c, v) in enumerate(rows)]


class RegistrationTests(unittest.TestCase):
    def test_new_strategies_registered(self):
        for name in ("LiquiditySweep", "VolumeProfile", "AnchoredVWAP", "OrderFlow"):
            self.assertIn(name, STRATEGIES)

    def test_candle_strategies_are_backtestable(self):
        for name in ("LiquiditySweep", "VolumeProfile", "AnchoredVWAP"):
            self.assertIn(name, _BACKTEST_STRATEGIES)


class LiquiditySweepTests(unittest.TestCase):
    def setUp(self):
        self.s = Settings(sweep_lookback=3, atr_period=3, atr_stop_mult=1.0, reward_risk=1.0)

    def test_long_on_sweep_of_lows(self):
        rows = [(101, 102, 100, 101, 1)] * 7 + [(101, 102, 95, 101.5, 1)]
        sigs = LiquiditySweep().generate("BTCUSD", bars(rows), self.s)
        self.assertEqual(len(sigs), 1)
        self.assertEqual(sigs[0].side, "long")
        self.assertLess(sigs[0].stop_price, sigs[0].entry_price)

    def test_short_on_sweep_of_highs(self):
        rows = [(100, 101, 99, 100, 1)] * 7 + [(100, 106, 99, 99.5, 1)]
        sigs = LiquiditySweep().generate("BTCUSD", bars(rows), self.s)
        self.assertEqual(len(sigs), 1)
        self.assertEqual(sigs[0].side, "short")

    def test_no_signal_without_reclaim(self):
        rows = [(101, 102, 100, 101, 1)] * 7 + [(101, 102, 95, 99, 1)]  # close below prior low
        self.assertEqual(LiquiditySweep().generate("BTCUSD", bars(rows), self.s), [])


class VolumeProfileTests(unittest.TestCase):
    def setUp(self):
        self.s = Settings(volume_profile_lookback=6, volume_profile_bins=4,
                          value_area_fraction=0.7, atr_period=3,
                          atr_stop_mult=1.0, reward_risk=1.0)

    def test_long_below_value_area(self):
        rows = [(100, 100.5, 99.5, 100, 100)] * 10 + [(90, 91, 89, 90, 1)]
        sigs = VolumeProfile().generate("BTCUSD", bars(rows), self.s)
        self.assertEqual(len(sigs), 1)
        self.assertEqual(sigs[0].side, "long")

    def test_short_above_value_area(self):
        rows = [(100, 100.5, 99.5, 100, 100)] * 10 + [(110, 111, 109, 110, 1)]
        sigs = VolumeProfile().generate("BTCUSD", bars(rows), self.s)
        self.assertEqual(len(sigs), 1)
        self.assertEqual(sigs[0].side, "short")

    def test_no_signal_inside_value_area(self):
        rows = [(100, 100.5, 99.5, 100, 100)] * 11
        self.assertEqual(VolumeProfile().generate("BTCUSD", bars(rows), self.s), [])


class AnchoredVWAPTests(unittest.TestCase):
    def setUp(self):
        self.s = Settings(vwap_anchor_bars=4, atr_period=3, atr_stop_mult=1.0, reward_risk=1.0)

    @staticmethod
    def _rows(closes):
        return [(c, c + 0.5, c - 0.5, c, 1) for c in closes]

    def test_long_on_reclaim(self):
        rows = self._rows([100] * 8 + [105])
        sigs = AnchoredVWAP().generate("BTCUSD", bars(rows), self.s)
        self.assertEqual(len(sigs), 1)
        self.assertEqual(sigs[0].side, "long")

    def test_short_on_losing_vwap(self):
        rows = self._rows([100] * 8 + [95])
        sigs = AnchoredVWAP().generate("BTCUSD", bars(rows), self.s)
        self.assertEqual(len(sigs), 1)
        self.assertEqual(sigs[0].side, "short")

    def test_no_signal_without_cross(self):
        rows = self._rows([100] * 9)
        self.assertEqual(AnchoredVWAP().generate("BTCUSD", bars(rows), self.s), [])


class OrderFlowStillWorksTests(unittest.TestCase):
    def test_orderflow_unchanged(self):
        s = Settings(atr_period=3, orderflow_imbalance=0.5, atr_stop_mult=1.0, reward_risk=1.0)
        rows = [(100, 101, 99, 100, 1)] * 6
        ctx = {"best_bid": 99.9, "best_ask": 100.1, "bid_size": 10, "ask_size": 1}
        sigs = OrderFlow().generate("BTCUSD", bars(rows), s, context=ctx)
        self.assertEqual(len(sigs), 1)
        self.assertEqual(sigs[0].side, "long")


if __name__ == "__main__":
    unittest.main()
