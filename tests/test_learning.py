import unittest

from lizard.config import Settings
from lizard.learning import assess, has_sample, plan, tuned_exits


def bucket(trades, days, span, exp, pf, cap):
    return {"trades": trades, "active_days": days, "consecutive_days": days,
            "span_days": span, "expectancy": exp, "profit_factor": pf, "avg_capture": cap}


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
        enabled = Settings(tune_min_trades=40, tune_min_span_days=5,
                           trail_trigger_r=1.5, trail_distance_r=1.0)
        out = tuned_exits(0.1, trades=100, span_days=10, expectancy=1.0,
                          profit_factor=1.5, settings=enabled)
        self.assertIn("atr_stop_mult", out)
        self.assertIn("trail_trigger_r", out)
        self.assertIn("trail_distance_r", out)

    def test_tuning_does_not_re_enable_disabled_trailing(self):
        # Default geometry deliberately disables trailing (1R target).
        out = tuned_exits(0.1, trades=100, span_days=10, expectancy=1.0,
                          profit_factor=1.5, settings=self.s)
        self.assertIn("atr_stop_mult", out)
        self.assertNotIn("trail_trigger_r", out)
        self.assertNotIn("trail_distance_r", out)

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


class ExploreEpsilonTests(unittest.TestCase):
    def test_default_is_small_enough_to_not_starve_learning(self):
        # Every exploration entry is excluded from the owning strategy's sample,
        # so a high epsilon directly slows promotion.
        self.assertLessEqual(Settings().explore_epsilon, 0.05)


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.s = Settings(min_sample_size=10, promotion_days=10,
                          learning_weight=0.25, explore_weight=0.05,
                          promote_profit_factor=1.2)

    def test_regime_sample_used_when_full(self):
        stats = bucket(20, 12, 12.0, 1.0, 1.5, 0.5)
        out = plan(["A"], {("A", "trend"): stats}, self.s, "trend")
        self.assertEqual(out["A"]["state"], "active")

    def test_thin_regime_does_not_borrow_overall_evidence(self):
        # F14: an unrelated regime must not grant (or withhold) capital. A thin
        # current-regime sample stays learning even with a strong overall record.
        thin = bucket(3, 3, 2.0, -5.0, 0.5, 0.1)
        out = plan(["A"], {("A", "trend"): thin}, self.s, "trend")
        self.assertEqual(out["A"]["state"], "learning")
        self.assertNotIn("overall evidence", out["A"]["reason"])

    def test_no_overall_promotion_without_regime_evidence(self):
        out = plan(["A"], {}, self.s, "trend")
        self.assertEqual(out["A"]["state"], "learning")

    def test_learning_when_neither_has_sample(self):
        out = plan(["A"], {}, self.s, "trend")
        self.assertEqual(out["A"]["state"], "learning")

    def test_has_sample_gate(self):
        self.assertTrue(has_sample(bucket(20, 12, 12.0, 0, 0, 0), self.s))
        self.assertFalse(has_sample(bucket(9, 12, 12.0, 0, 0, 0), self.s))
        self.assertFalse(has_sample(None, self.s))


class RiskNormalizedTests(unittest.TestCase):
    def stats(self, **over):
        base = {"trades": 20, "active_days": 12, "consecutive_days": 12,
                "span_days": 12.0, "expectancy": 1.0, "profit_factor": 1.5,
                "avg_capture": 0.5, "r_trades": 12, "avg_r": 0.3,
                "r_profit_factor": 1.6, "avg_return_pct": -0.5,
                "roi_profit_factor": 0.5}
        base.update(over)
        return base

    def test_r_basis_promotes_on_risk_normalized_edge_despite_negative_roi(self):
        s = Settings(min_sample_size=10, promotion_days=10)
        out = assess(self.stats(), s)
        self.assertEqual(out["state"], "active")
        self.assertEqual(out["metric_basis"], "r")

    def test_partial_r_sample_waits_instead_of_using_legacy_dollars(self):
        s = Settings(min_sample_size=10, promotion_days=10)
        out = assess(self.stats(r_trades=3), s)
        self.assertEqual(out["state"], "learning")
        self.assertIn("R sample 3/10", out["reason"])

    def test_roi_basis_is_available_for_comparison(self):
        s = Settings(min_sample_size=10, promotion_days=10, promotion_basis="roi")
        out = assess(self.stats(avg_return_pct=0.8, roi_profit_factor=1.5), s)
        self.assertEqual(out["state"], "active")
        self.assertEqual(out["metric_basis"], "roi")

    def test_legacy_rows_without_r_still_use_dollar_gate(self):
        s = Settings(min_sample_size=10, promotion_days=10)
        stats = {"trades": 20, "active_days": 12, "consecutive_days": 12,
                 "span_days": 12.0, "expectancy": 1.0, "profit_factor": 1.5,
                 "avg_capture": 0.5}
        out = assess(stats, s)
        self.assertEqual(out["state"], "active")
        self.assertEqual(out["metric_basis"], "dollar")


class AssessTests(unittest.TestCase):
    def test_stays_learning_until_full_sample(self):
        s = Settings(min_sample_size=10, promotion_days=10)
        out = assess({"trades": 3, "active_days": 3, "span_days": 2.0,
                      "expectancy": 5.0, "profit_factor": 3.0, "avg_capture": 0.9}, s)
        self.assertEqual(out["state"], "learning")

    def test_promotes_with_full_sample(self):
        s = Settings(min_sample_size=10, promotion_days=10)
        out = assess({"trades": 20, "active_days": 12, "consecutive_days": 12, "span_days": 12.0,
                      "expectancy": 1.0, "profit_factor": 1.5, "avg_capture": 0.5}, s)
        self.assertEqual(out["state"], "active")

    def test_low_capture_probation(self):
        s = Settings(min_sample_size=10, promotion_days=10)
        out = assess({"trades": 20, "active_days": 12, "consecutive_days": 12, "span_days": 12.0,
                      "expectancy": 1.0, "profit_factor": 1.5, "avg_capture": 0.1}, s)
        self.assertEqual(out["state"], "probation")


if __name__ == "__main__":
    unittest.main()
