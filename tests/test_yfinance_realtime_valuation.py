# -*- coding: utf-8 -*-
"""YfinanceFetcher 实时行情估值字段（PE/PB）离线测试。"""

import sys
import unittest
from unittest.mock import MagicMock, patch

from tests.litellm_stub import ensure_litellm_stub

ensure_litellm_stub()
try:
    import json_repair  # noqa: F401
except ImportError:
    if "json_repair" not in sys.modules:
        sys.modules["json_repair"] = MagicMock()

from data_provider.yfinance_fetcher import YfinanceFetcher, _positive_float_or_none


class TestPositiveFloatOrNone(unittest.TestCase):
    def test_keeps_positive_numbers(self):
        self.assertAlmostEqual(_positive_float_or_none(39.67), 39.67)
        self.assertAlmostEqual(_positive_float_or_none("45.08"), 45.08)

    def test_rejects_non_positive_and_garbage(self):
        for value in (0, 0.0, -12.5, None, "", "n/a", float("nan"), float("inf")):
            self.assertIsNone(_positive_float_or_none(value), msg=f"value={value!r}")


class TestRealtimeValuation(unittest.TestCase):
    """美股实时行情应带回 PE/PB，而不是固定 None。"""

    def _make_fast_info(self):
        fast_info = MagicMock()
        fast_info.lastPrice = 150.0
        fast_info.previousClose = 148.0
        fast_info.open = 149.0
        fast_info.dayHigh = 151.0
        fast_info.dayLow = 148.0
        fast_info.lastVolume = 5000000
        fast_info.marketCap = 3000000000000
        return fast_info

    @patch("yfinance.Ticker")
    def test_us_quote_populates_pe_and_pb(self, mock_ticker_cls):
        ticker = MagicMock()
        ticker.fast_info = self._make_fast_info()
        ticker.info = {
            "longName": "Apple Inc.",
            "trailingPE": 39.67,
            "priceToBook": 45.08,
        }
        mock_ticker_cls.return_value = ticker

        quote = YfinanceFetcher().get_realtime_quote("AAPL")

        self.assertIsNotNone(quote)
        self.assertAlmostEqual(quote.pe_ratio, 39.67)
        self.assertAlmostEqual(quote.pb_ratio, 45.08)

    @patch("yfinance.Ticker")
    def test_us_quote_without_valuation_keeps_none(self, mock_ticker_cls):
        ticker = MagicMock()
        ticker.fast_info = self._make_fast_info()
        ticker.info = {"longName": "Apple Inc."}
        mock_ticker_cls.return_value = ticker

        quote = YfinanceFetcher().get_realtime_quote("AAPL")

        self.assertIsNotNone(quote)
        self.assertIsNone(quote.pe_ratio)
        self.assertIsNone(quote.pb_ratio)

    @patch("yfinance.Ticker")
    def test_info_failure_does_not_break_quote(self, mock_ticker_cls):
        ticker = MagicMock()
        ticker.fast_info = self._make_fast_info()
        type(ticker).info = property(lambda self: (_ for _ in ()).throw(RuntimeError("info boom")))
        mock_ticker_cls.return_value = ticker

        quote = YfinanceFetcher().get_realtime_quote("AAPL")

        self.assertIsNotNone(quote)
        self.assertIsNone(quote.pe_ratio)
        self.assertIsNone(quote.pb_ratio)
        self.assertAlmostEqual(quote.price, 150.0)


if __name__ == "__main__":
    unittest.main()


class TestRealtimeTurnoverRate(unittest.TestCase):
    """换手率需自行计算：成交量 / 流通股本。"""

    def _quote_with_info(self, *, info, volume=5_000_000):
        fast_info = MagicMock()
        fast_info.lastPrice = 150.0
        fast_info.previousClose = 148.0
        fast_info.open = 149.0
        fast_info.dayHigh = 151.0
        fast_info.dayLow = 148.0
        fast_info.lastVolume = volume
        fast_info.last_volume = volume
        fast_info.marketCap = 3_000_000_000_000

        ticker = MagicMock()
        ticker.fast_info = fast_info
        ticker.info = info

        with patch("yfinance.Ticker", return_value=ticker):
            return YfinanceFetcher().get_realtime_quote("AAPL")

    def test_uses_float_shares(self):
        quote = self._quote_with_info(info={"longName": "Apple", "floatShares": 1_000_000_000})
        self.assertIsNotNone(quote)
        self.assertAlmostEqual(quote.turnover_rate, 0.5)

    def test_falls_back_to_shares_outstanding(self):
        quote = self._quote_with_info(info={"longName": "Apple", "sharesOutstanding": 2_000_000_000})
        self.assertIsNotNone(quote)
        self.assertAlmostEqual(quote.turnover_rate, 0.25)

    def test_missing_share_count_leaves_none(self):
        quote = self._quote_with_info(info={"longName": "Apple"})
        self.assertIsNotNone(quote)
        self.assertIsNone(quote.turnover_rate)

    def test_zero_volume_leaves_none(self):
        quote = self._quote_with_info(
            info={"longName": "Apple", "floatShares": 1_000_000_000}, volume=0
        )
        self.assertIsNotNone(quote)
        self.assertIsNone(quote.turnover_rate)

    def test_adr_share_count_uses_implied_market_cap_shares(self):
        """TSM-style 5:1 ADR where Yahoo floatShares reports ordinary shares (5x ADR count)."""
        quote = self._quote_with_info(
            info={
                "longName": "Taiwan Semiconductor Manufacturing Co Ltd ADR",
                "floatShares": 25_000_000_000,  # ordinary shares; implied ADR = 3T / 150 = 20B -> let's test 100B ordinary
            },
            volume=10_000_000,
        )
        # 25B / 20B = 1.25 (<1.8, not overridden); now test true 5:1 ADR (100B ordinary vs 20B implied ADR)
        quote_adr = self._quote_with_info(
            info={
                "longName": "Taiwan Semiconductor-SP ADR",
                "floatShares": 100_000_000_000,
            },
            volume=10_000_000,
        )
        self.assertIsNotNone(quote_adr)
        # 10M / (3T / 150 = 20B) * 100 = 0.05% (instead of 0.01%)
        self.assertAlmostEqual(quote_adr.turnover_rate, 0.05)

        # Real Yahoo Finance TSM payload (longName has no 'ADR', but currency=USD and financialCurrency=TWD)
        quote_tsm_real = self._quote_with_info(
            info={
                "longName": "Taiwan Semiconductor Manufacturing Company Limited",
                "currency": "USD",
                "financialCurrency": "TWD",
                "floatShares": 100_000_000_000,
            },
            volume=10_000_000,
        )
        self.assertAlmostEqual(quote_tsm_real.turnover_rate, 0.05)
