import unittest

from lizard.config import Settings
from lizard.learning import assess, tuned_exits


class TuningGateTests(unittest.TestCase):
    def setUp(self):
        self.s = Settings(tune_min_trades=40, tune_min_span_days=5)

    def test_no_tuning_on_tiny_sample(self):
        self.assertEqual(tuned_exits(0.1, trades=10, span_days=10, expectancy=1.0,
                                     profit_factor=1.5, settings=self.s), {})

    def test_no_tuning_without_day_span(self):
        self.assertEqual(tuned_exits(0.1, trades=100, span_days=1, expectancy=1.0,
                                     profit_factor=1.5, settings=self.s), {})

    def test_tuning_engages_on_robust_profitable_sample(self):
        out = tuned_exits(0.1, trades=100, span_days=10, expectancy=1.0,
                          profit_factor=1.5, settings=self.s)
        self.assertIn("atr_stop_mult", out)
        self.assertIn("trail_trigger_r", out)
        self.assertIn("trail_distance_r", out)

    def test_no_tuning_for_losing_strategy(self):
        # Widening stops on a loser only deepens losses.
        self.assertEqual(tuned_exits(0.05, trades=200, span_days=10, expectancy=-3.0,
                                     profit_factor=0.6, settings=self.s), {})
        self.assertEqual(tuned_exits(0.05, trades=200, span_days=10, expectancy=2.0,
                                     profit_factor=0.9, settings=self.s), {})

    def test_clamped(self):
        out = tuned_exits(0.001, trades=100, span_days=10, expectancy=1.0,
                          profit_factor=1.5, settings=self.s)
        self.assertLessEqual(out["atr_stop_mult"], self.s.tune_max_mult)
        self.assertGreaterEqual(out["atr_stop_mult"], self.s.tune_min_mult)


class AssessTests(unittest.TestCase):
    def test_stays_learning_until_full_sample(self):
        s = Settings(min_sample_size=10, promotion_days=10)
        out = assess({"trades": 3, "active_days": 3, "span_days": 2.0,
                      "expectancy": 5.0, "profit_factor": 3.0, "avg_capture": 0.9}, s)
        self.assertEqual(out["state"], "learning")

    def test_promotes_with_full_sample(self):
        s = Settings(min_sample_size=10, promotion_days=10)
        out = assess({"trades": 20, "active_days": 12, "span_days": 12.0,
                      "expectancy": 1.0, "profit_factor": 1.5, "avg_capture": 0.5}, s)
        self.assertEqual(out["state"], "active")

    def test_low_capture_probation(self):
        s = Settings(min_sample_size=10, promotion_days=10)
        out = assess({"trades": 20, "active_days": 12, "span_days": 12.0,
                      "expectancy": 1.0, "profit_factor": 1.5, "avg_capture": 0.1}, s)
        self.assertEqual(out["state"], "probation")


if __name__ == "__main__":
    unittest.main()
