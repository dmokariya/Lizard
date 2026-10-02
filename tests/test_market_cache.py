import unittest

from lizard.config import Settings
from lizard.market import Market


def bar(i):
    return {"time": i, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0}


class FakeClient:
    def __init__(self):
        self.calls = 0

    def candles(self, symbol, resolution="15m", start_sec=None, end_sec=None):
        self.calls += 1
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


if __name__ == "__main__":
    unittest.main()
