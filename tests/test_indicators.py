import unittest

import numpy as np

from lizard import indicators as ind


class SimpleIndicatorTests(unittest.TestCase):
    def test_sma(self):
        out = ind.sma(np.array([1.0, 2.0, 3.0, 4.0]), 2)
        self.assertTrue(np.isnan(out[0]))
        np.testing.assert_allclose(out[1:], [1.5, 2.5, 3.5])

    def test_ema(self):
        # alpha = 2/(2+1) = 2/3, seeded with the first-2 mean.
        out = ind.ema(np.array([1.0, 2.0, 3.0, 4.0]), 2)
        np.testing.assert_allclose(out, [np.nan, 1.5, 2.5, 3.5])

    def test_atr(self):
        high = np.array([10.0, 11.0, 12.0, 13.0])
        low = np.array([9.0, 10.0, 11.0, 12.0])
        close = np.array([9.5, 10.5, 11.5, 12.5])
        out = ind.atr(high, low, close, 2)
        # TR = |high-prev_close| here: [1, 1.5, 1.5, 1.5], Wilder-smoothed at 2.
        np.testing.assert_allclose(out, [np.nan, 1.25, 1.375, 1.4375])

    def test_rsi(self):
        out = ind.rsi(np.array([1.0, 2.0, 3.0, 2.0, 3.0]), 2)
        np.testing.assert_allclose(out, [np.nan, np.nan, 100.0, 50.0, 75.0])

    def test_too_short_is_all_nan(self):
        self.assertTrue(np.all(np.isnan(ind.ema(np.array([1.0]), 5))))
        self.assertTrue(np.all(np.isnan(ind.zscore(np.array([1.0]), 5))))
        self.assertTrue(np.all(np.isnan(ind.atr(np.array([1.0]), np.array([1.0]), np.array([1.0]), 5))))


class RollingReferenceTests(unittest.TestCase):
    """Cross-check the vectorised rolling stats against a naive per-window loop."""

    def setUp(self):
        rng = np.random.default_rng(0)
        self.values = 100 + np.cumsum(rng.normal(0, 1, 300))

    def test_zscore_matches_loop(self):
        for period in (5, 20, 50):
            ref = np.full(len(self.values), np.nan)
            for i in range(period - 1, len(self.values)):
                w = self.values[i - period + 1:i + 1]
                sd = np.std(w)
                ref[i] = (self.values[i] - np.mean(w)) / sd if sd > 0 else 0.0
            np.testing.assert_allclose(ind.zscore(self.values, period)[period - 1:], ref[period - 1:])

    def test_bollinger_matches_loop(self):
        period, n_std = 20, 2.0
        mid, up, low = ind.bollinger(self.values, period, n_std)
        for i in range(period - 1, len(self.values)):
            w = self.values[i - period + 1:i + 1]
            m, sd = np.mean(w), np.std(w)
            self.assertAlmostEqual(mid[i], m)
            self.assertAlmostEqual(up[i], m + n_std * sd)
            self.assertAlmostEqual(low[i], m - n_std * sd)

    def test_constant_series_has_no_zscore_bands(self):
        c = np.full(40, 7.0)
        self.assertTrue(np.all(ind.zscore(c, 10)[9:] == 0.0))
        mid, up, low = ind.bollinger(c, 10, 2.0)
        np.testing.assert_allclose(up[9:], 7.0)
        np.testing.assert_allclose(low[9:], 7.0)


if __name__ == "__main__":
    unittest.main()
