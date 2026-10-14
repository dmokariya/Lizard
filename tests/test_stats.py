import unittest

from lizard import stats


class MomentsTests(unittest.TestCase):
    def test_basic(self):
        m = stats.moments([1.0, 2.0, 3.0, 4.0, 5.0])
        self.assertEqual(m["n"], 5)
        self.assertAlmostEqual(m["mean"], 3.0)
        self.assertGreater(m["std"], 0.0)

    def test_sharpe_zero_variance_is_zero(self):
        self.assertEqual(stats.sharpe([2.0, 2.0, 2.0]), 0.0)


class PsrTests(unittest.TestCase):
    def test_zero_sharpe_is_coin_flip(self):
        self.assertAlmostEqual(stats.probabilistic_sharpe_ratio(0.0, 100, 0.0, 3.0), 0.5)

    def test_positive_sharpe_converges_up_with_sample(self):
        small = stats.probabilistic_sharpe_ratio(0.2, 20, 0.0, 3.0)
        large = stats.probabilistic_sharpe_ratio(0.2, 2000, 0.0, 3.0)
        self.assertGreater(large, small)
        self.assertGreater(large, 0.99)

    def test_fat_tails_lower_psr(self):
        thin = stats.probabilistic_sharpe_ratio(0.3, 100, 0.0, 3.0)
        fat = stats.probabilistic_sharpe_ratio(0.3, 100, 0.0, 12.0)
        self.assertLess(fat, thin)


class DeflatedSharpeTests(unittest.TestCase):
    def test_expected_max_grows_with_trials(self):
        self.assertGreater(stats.expected_max_sharpe(0.1, 100),
                           stats.expected_max_sharpe(0.1, 10))
        self.assertEqual(stats.expected_max_sharpe(0.1, 1), 0.0)

    def test_deflation_discounts_a_mediocre_sharpe(self):
        returns = [0.5, -0.2, 0.4, -0.1, 0.3, -0.15, 0.25, -0.05, 0.2, -0.1] * 10
        one_trial = stats.deflated_sharpe_ratio(returns, n_trials=1, sr_variance=0.0)
        many_trials = stats.deflated_sharpe_ratio(returns, n_trials=500, sr_variance=0.01)
        self.assertGreater(one_trial["deflated_sharpe"], many_trials["deflated_sharpe"])
        self.assertGreater(many_trials["expected_max_sharpe"], 0.0)

    def test_strong_sharpe_survives_many_trials(self):
        rng_returns = [0.9, -0.05, 0.85, -0.02, 0.8, -0.01] * 200
        out = stats.deflated_sharpe_ratio(rng_returns, n_trials=500, sr_variance=0.05)
        self.assertGreater(out["deflated_sharpe"], 0.95)


if __name__ == "__main__":
    unittest.main()
