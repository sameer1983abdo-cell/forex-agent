import unittest

from strategy_research import build_events, rsi_series, sma_series, summarize_events


class IndicatorTests(unittest.TestCase):
    def test_sma_series_requires_full_window(self):
        self.assertEqual(sma_series([1, 2, 3, 4], 3), [None, None, 2.0, 3.0])

    def test_rsi_is_unavailable_until_full_period(self):
        result = rsi_series([float(value) for value in range(25)], 21)
        self.assertTrue(all(value is None for value in result[:21]))
        self.assertEqual(result[21], 100.0)

    def test_no_sma200_fallback_or_early_events(self):
        candles = [
            {"ts": index * 3600, "close": 100.0 + index * 0.01,
             "open": 100.0, "high": 101.0, "low": 99.0}
            for index in range(150)
        ]
        self.assertEqual(build_events(candles), [])

    def test_forward_returns_are_direction_adjusted_for_sells(self):
        candles = [
            {"ts": index * 3600, "close": 100.0 - index,
             "open": 100.0, "high": 101.0, "low": 99.0}
            for index in range(60)
        ]
        event = {
            "index": 0, "timestamp": 0, "side": "SELL", "price": 100.0,
            "rsi_pass": True, "trend_pass": True,
        }
        result = summarize_events(candles, [event])
        self.assertEqual(
            result["cross_only"]["forward_returns"]["6"]["mean_forward_return_pct"],
            6.0,
        )

    def test_filter_variants_are_separated(self):
        candles = [
            {"ts": index * 3600, "close": 100.0 + index,
             "open": 100.0, "high": 101.0, "low": 99.0}
            for index in range(60)
        ]
        events = [
            {"index": 0, "side": "BUY", "price": 100.0,
             "rsi_pass": True, "trend_pass": False},
            {"index": 1, "side": "BUY", "price": 101.0,
             "rsi_pass": True, "trend_pass": True},
        ]
        result = summarize_events(candles, events)
        self.assertEqual(result["cross_only"]["signals"], 2)
        self.assertEqual(result["current_filters_strict_sma200"]["signals"], 1)


if __name__ == "__main__":
    unittest.main()
