import unittest

from lizard.config import Settings
from lizard.regime import detect, detect_market


def bars_from_closes(closes):
    return [{"time": i, "open": c, "high": c + 0.5, "low": c - 0.5, "close": c, "volume": 1.0}
            for i, c in enumerate(closes)]


SET = Settings(trend_ma=5, atr_period=3)
FLAT = [100] * 10
RAMP = [100 + 2 * i for i in range(10)]      # steady 2/bar move -> ~1.6 ATR from 5-MA


class DetectTests(unittest.TestCase):
    def test_flat_is_mean_reversion(self):
        label, _ = detect(bars_from_closes(FLAT), SET)
        self.assertEqual(label, "mean_reversion")

    def test_strong_move_is_trend(self):
        label, _ = detect(bars_from_closes(RAMP), SET)
        self.assertEqual(label, "trend")


class DetectMarketTests(unittest.TestCase):
    def setUp(self):
        self.syms = ["A", "B", "C", "D"]
        self.range = bars_from_closes(FLAT)
        self.trend = bars_from_closes(RAMP)

    def test_majority_wins(self):
        by_sym = {"A": self.range, "B": self.range, "C": self.range, "D": self.trend}
        label, conf = detect_market(by_sym, self.syms, SET)
        self.assertEqual(label, "mean_reversion")   # 3 vs 1
        self.assertGreater(conf, 0.0)

    def test_split_is_neutral(self):
        by_sym = {"A": self.range, "B": self.range, "C": self.trend, "D": self.trend}
        label, _ = detect_market(by_sym, self.syms, SET)
        self.assertEqual(label, "neutral")          # no clear majority

    def test_no_data_is_neutral(self):
        self.assertEqual(detect_market({}, self.syms, SET), ("neutral", 0.0))


if __name__ == "__main__":
    unittest.main()
