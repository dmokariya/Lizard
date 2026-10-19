import unittest

from lizard.config import Settings
from lizard.market import Market


def bar(i):
    return {"time": i, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0}


class FakeClient:
    def __init__(self):
        self.calls = 0
        self.windows = []

    def candles(self, symbol, resolution="15m", start_sec=None, end_sec=None):
        self.calls += 1
        self.windows.append((symbol, resolution, start_sec, end_sec))
        return [bar(i) for i in range(5)]


class CandleCacheTests(unittest.TestCase):
    def test_repeated_candles_are_cached(self):
        fc = FakeClient()
        m = Market(fc, Settings(candle_cache_seconds=300))
        first = m.candles(["BTCUSD", "ETHUSD"], "15m", 300)
        self.assertEqual(fc.calls, 2)
        second = m.candles(["BTCUSD", "ETHUSD"], "15m", 300)
        self.assertEqual(fc.calls, 2)              # served from cache, no refetch
        self.assertEqual(set(first), set(second))

    def test_new_symbol_still_fetches(self):
        fc = FakeClient()
        m = Market(fc, Settings(candle_cache_seconds=300))
        m.candles(["BTCUSD"], "15m", 300)
        m.candles(["BTCUSD", "SOLUSD"], "15m", 300)
        self.assertEqual(fc.calls, 2)              # only SOLUSD fetched

    def test_exit_candles_are_never_cached(self):
        fc = FakeClient()
        m = Market(fc, Settings(candle_cache_seconds=300))
        m.candles_since(["BTCUSD"], "5m", 0, 100)
        m.candles_since(["BTCUSD"], "5m", 0, 100)
        self.assertEqual(fc.calls, 2)              # exits always fresh

    def test_exit_map_only_requests_new_bars_per_symbol(self):
        fc = FakeClient()
        m = Market(fc, Settings())
        m.candles_since_map(["BTCUSD", "ETHUSD"], "5m",
                            {"BTCUSD": 50, "ETHUSD": 90}, end_sec=100)
        starts = {w[0]: w[2] for w in fc.windows}
        self.assertEqual(starts, {"BTCUSD": 50, "ETHUSD": 90})
        fc.calls = 0
        m.candles_since_map(["BTCUSD"], "5m", {"BTCUSD": 100}, end_sec=100)
        self.assertEqual(fc.calls, 0)              # nothing new to fetch

    def test_deep_funding_is_chunked(self):
        fc = FakeClient()
        m = Market(fc, Settings())
        m.funding_history_deep(["BTCUSD"], days=90)
        # 90d at 1h is 2,160 bars, above the 1,900-bar chunk cap.
        self.assertEqual(fc.calls, 2)


if __name__ == "__main__":
    unittest.main()
