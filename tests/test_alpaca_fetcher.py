# -*- coding: utf-8 -*-
"""Unit & integration tests for AlpacaFetcher and Alpaca-first US priority routing."""

from __future__ import annotations

import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pandas as pd

from data_provider.alpaca_fetcher import AlpacaFetcher
from data_provider.base import DataFetcherManager, DataSourceUnavailableError
from data_provider.realtime_types import RealtimeSource, UnifiedRealtimeQuote
from src.core.us_intraday_metrics import _EXTENDED_CACHE, fetch_us_extended_snapshot
from src.core.us_market_intelligence import clear_us_intelligence_caches

_NY_TZ = ZoneInfo("America/New_York")


def _mock_http_response(payload: dict, status_code: int = 200) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload
    resp.text = str(payload)
    return resp


class TestAlpacaFetcherAndUSPriorityChain(unittest.TestCase):
    def setUp(self) -> None:
        _EXTENDED_CACHE.clear()
        clear_us_intelligence_caches()

    def tearDown(self) -> None:
        _EXTENDED_CACHE.clear()
        clear_us_intelligence_caches()

    @patch("src.config.get_config")
    def test_alpaca_not_registered_on_unconfigured_or_magicmock_config(self, mock_cfg: MagicMock) -> None:
        # MagicMock without explicit string alpaca_api_key must NOT register AlpacaFetcher
        mock_cfg.return_value = MagicMock(
            finnhub_api_key="fh-test",
            twelvedata_api_key=None,
            tushare_token=None,
            longbridge_app_key=None,
            longbridge_app_secret=None,
            longbridge_access_token=None,
            tickflow_api_key=None,
        )
        mgr = DataFetcherManager()
        names = [f.name for f in mgr._fetchers]
        self.assertNotIn("AlpacaFetcher", names)

    @patch("src.config.get_config")
    def test_us_daily_and_realtime_priority_order_with_alpaca_configured(self, mock_cfg: MagicMock) -> None:
        mock_cfg.return_value = SimpleNamespace(
            alpaca_api_key="PKTESTKEY123",
            alpaca_api_secret="EGTESTSECRET456",
            finnhub_api_keys=["fh-1"],
            finnhub_api_key="fh-1",
            twelvedata_api_keys=["td-1"],
            twelvedata_api_key="td-1",
            alphavantage_api_key="av-1",
            tushare_token=None,
            longbridge_app_key=None,
            longbridge_app_secret=None,
            longbridge_access_token=None,
            tickflow_api_key=None,
            enable_realtime_quote=True,
        )
        mgr = DataFetcherManager()
        # Finnhub daily candle marked forbidden after free-tier check -> US daily chain starts with Alpaca(P1) -> TwelveData(P2) -> AlphaVantage(P3) -> Yfinance(P4)
        us_daily_chain = [f.name for f in mgr._get_us_hk_priority_chain("NVDA", daily=True)]
        self.assertEqual(us_daily_chain[0], "AlpacaFetcher")
        self.assertLess(us_daily_chain.index("AlpacaFetcher"), us_daily_chain.index("TwelveDataFetcher"))
        self.assertLess(us_daily_chain.index("TwelveDataFetcher"), us_daily_chain.index("AlphaVantageFetcher"))
        self.assertLess(us_daily_chain.index("AlphaVantageFetcher"), us_daily_chain.index("YfinanceFetcher"))

        # HK stocks must never route to AlpacaFetcher
        hk_chain = [f.name for f in mgr._get_us_hk_priority_chain("hk00700", daily=True)]
        self.assertNotIn("AlpacaFetcher", hk_chain)

        # US Realtime chain keeps AlpacaFetcher(P1) #1, then promotes FinnhubFetcher(P2) #2 ahead of TwelveData(P2) #3
        us_rt_chain = [
            f.name
            for f in mgr._prefer_realtime_source(
                mgr._get_us_hk_priority_chain("NVDA", daily=False),
                "FinnhubFetcher",
            )
        ]
        self.assertEqual(us_rt_chain[:3], ["AlpacaFetcher", "FinnhubFetcher", "TwelveDataFetcher"])

    def test_realtime_supplement_skips_alpaca_when_finnhub_succeeds_but_uses_alpaca_when_finnhub_fails(self) -> None:
        fh = MagicMock()
        fh.name = "FinnhubFetcher"
        fh.priority = 2
        fh.get_realtime_quote.return_value = UnifiedRealtimeQuote(
            code="NVDA",
            source=RealtimeSource.FALLBACK,
            price=140.0,
            change_pct=2.1,
            amplitude=3.0,
        )

        alp = MagicMock()
        alp.name = "AlpacaFetcher"
        alp.priority = 1
        alp.provides_quote_supplements = False
        alp.get_realtime_quote.return_value = UnifiedRealtimeQuote(
            code="NVDA",
            source=RealtimeSource.ALPACA,
            price=140.1,
            change_pct=2.2,
        )

        td = MagicMock()
        td.name = "TwelveDataFetcher"
        td.priority = 2
        td.get_realtime_quote.return_value = None

        yf_f = MagicMock()
        yf_f.name = "YfinanceFetcher"
        yf_f.priority = 4
        yf_f.get_realtime_quote.return_value = UnifiedRealtimeQuote(
            code="NVDA",
            source=RealtimeSource.FALLBACK,
            price=140.0,
            volume_ratio=1.8,
            pe_ratio=35.0,
            total_mv=3400000000000.0,
        )

        mgr = DataFetcherManager(fetchers=[fh, alp, td, yf_f])
        q1 = mgr._get_realtime_quote_from_fetcher_chain(
            "NVDA",
            [fh, alp, td, yf_f],
            market_label="美股",
        )
        self.assertIsNotNone(q1)
        self.assertAlmostEqual(q1.price, 140.0)
        # Alpaca was NOT wasted as a supplement fetcher, allowing Yfinance's PE & volume_ratio to merge!
        alp.get_realtime_quote.assert_not_called()
        self.assertAlmostEqual(q1.pe_ratio, 35.0)
        self.assertAlmostEqual(q1.volume_ratio, 1.8)

        # Now Finnhub fails -> Alpaca immediately serves as #2 primary price source!
        fh.get_realtime_quote.return_value = None
        q2 = mgr._get_realtime_quote_from_fetcher_chain(
            "NVDA",
            [fh, alp, td, yf_f],
            market_label="美股",
        )
        self.assertIsNotNone(q2)
        self.assertEqual(q2.source, RealtimeSource.ALPACA)
        self.assertAlmostEqual(q2.price, 140.1)
        alp.get_realtime_quote.assert_called_once_with("NVDA")

    @patch("data_provider.alpaca_fetcher.requests.get")
    def test_alpaca_daily_sip_to_iex_fallback_and_normalization(self, mock_get: MagicMock) -> None:
        fetcher = AlpacaFetcher()
        fetcher._api_key = "PKTEST"
        fetcher._api_secret = "EGTEST"

        # Simulate SIP returning 403 -> automatic fallback to IEX returning 2 daily bars
        mock_get.side_effect = [
            _mock_http_response({"message": "recent SIP not permitted"}, status_code=403),
            _mock_http_response(
                {
                    "bars": [
                        {
                            "t": "2026-12-16T05:00:00Z",
                            "o": 135.0,
                            "h": 139.0,
                            "l": 134.5,
                            "c": 138.0,
                            "v": 1000000,
                            "vw": 137.2,
                        },
                        {
                            "t": "2026-12-17T05:00:00Z",
                            "o": 138.5,
                            "h": 143.0,
                            "l": 138.0,
                            "c": 142.14,
                            "v": 1500000,
                            "vw": 141.0,
                        },
                    ],
                    "next_page_token": None,
                },
                status_code=200,
            ),
        ]

        raw = fetcher._fetch_raw_data("NVDA", "2026-12-17", "2026-12-17")
        norm = fetcher._normalize_data(raw, "NVDA")
        self.assertEqual(len(norm), 1)
        self.assertEqual(str(norm["date"].iloc[0]), "2026-12-17")
        self.assertAlmostEqual(float(norm["close"].iloc[0]), 142.14)
        # pct_chg computed from 138.0 -> 142.14 = +3.0% before start_date trim!
        self.assertAlmostEqual(float(norm["pct_chg"].iloc[0]), 3.0)
        self.assertAlmostEqual(float(norm["amount"].iloc[0]), 1500000 * 141.0)
        self.assertEqual(mock_get.call_args_list[0].kwargs["params"]["feed"], "sip")
        self.assertEqual(mock_get.call_args_list[1].kwargs["params"]["feed"], "iex")

    @patch("data_provider.alpaca_fetcher.requests.get")
    def test_alpaca_realtime_snapshot_premarket_vs_regular_day_guard(self, mock_get: MagicMock) -> None:
        fetcher = AlpacaFetcher()
        fetcher._api_key = "PKTEST"
        fetcher._api_secret = "EGTEST"

        today_ny = datetime.now(_NY_TZ).date()
        # Simulate pre-market: dailyBar is yesterday (2020-01-02), latestTrade is today at $145.60 vs yesterday close $140.00
        today_trade_utc = datetime(today_ny.year, today_ny.month, today_ny.day, 13, 45, tzinfo=_NY_TZ).astimezone(
            ZoneInfo("UTC")
        )
        mock_get.return_value = _mock_http_response(
            {
                "latestTrade": {"p": 145.60, "t": today_trade_utc.strftime("%Y-%m-%dT%H:%M:%SZ")},
                "dailyBar": {
                    "t": "2020-01-02T05:00:00Z",
                    "o": 137.0,
                    "h": 141.0,
                    "l": 136.5,
                    "c": 140.00,
                    "v": 2000000,
                    "vw": 139.2,
                },
                "prevDailyBar": {"t": "2019-12-31T05:00:00Z", "c": 136.0},
            }
        )
        q = fetcher.get_realtime_quote("NVDA")
        self.assertIsNotNone(q)
        self.assertAlmostEqual(q.price, 145.60)
        self.assertAlmostEqual(q.pre_close, 140.00)
        self.assertAlmostEqual(q.change_pct, 4.0)
        # Yesterday's high/low must NOT bleed into today's pre-market amplitude
        self.assertIsNone(q.open_price)
        self.assertIsNone(q.amplitude)

        # HTTP 429 enters cooldown cleanly
        mock_get.return_value = _mock_http_response({}, status_code=429)
        with self.assertRaises(DataSourceUnavailableError):
            fetcher._request_json("stocks/NVDA/snapshot", {"feed": "iex"})
        self.assertTrue(fetcher.is_temporarily_unavailable())

    def test_extended_5m_snapshot_uses_alpaca_first_and_skips_yfinance_when_fresh(self) -> None:
        now_et = datetime(2026, 12, 18, 10, 15, tzinfo=_NY_TZ)
        idx = pd.DatetimeIndex(
            [
                datetime(2026, 12, 16, 10, 0, tzinfo=_NY_TZ),
                datetime(2026, 12, 16, 15, 55, tzinfo=_NY_TZ),
                datetime(2026, 12, 17, 10, 0, tzinfo=_NY_TZ),
                datetime(2026, 12, 17, 15, 55, tzinfo=_NY_TZ),
                datetime(2026, 12, 18, 9, 35, tzinfo=_NY_TZ),
                datetime(2026, 12, 18, 10, 10, tzinfo=_NY_TZ),
            ]
        )
        alpaca_df = pd.DataFrame(
            {
                "Open": [138.0, 139.0, 139.5, 140.0, 141.0, 142.0],
                "High": [138.5, 139.5, 140.0, 140.5, 142.0, 143.2],
                "Low": [137.5, 138.8, 139.0, 139.8, 140.8, 141.9],
                "Close": [138.2, 139.2, 139.8, 140.0, 141.8, 143.0],
                "Volume": [10000, 12000, 11000, 13000, 18000, 22000],
            },
            index=idx,
        )

        with patch("src.core.us_intraday_metrics.datetime") as mock_dt, patch(
            "src.core.us_market_intelligence.has_alpaca_credentials", return_value=True
        ), patch(
            "src.core.us_market_intelligence.fetch_alpaca_5m_bars", return_value=alpaca_df
        ) as mock_alpaca, patch("yfinance.Ticker") as mock_yf_ticker:
            mock_dt.now.return_value = now_et
            snap = fetch_us_extended_snapshot("NVDA")

        self.assertEqual(snap["status"], "ok")
        self.assertEqual(snap["source"], "alpaca_iex")
        self.assertAlmostEqual(snap["regular_price"], 143.0)
        mock_alpaca.assert_called_once_with("NVDA")
        # Crucial: Yahoo Finance was NOT scraped at all when Alpaca returned fresh session bars!
        mock_yf_ticker.assert_not_called()

    def test_extended_5m_snapshot_falls_back_to_yfinance_for_thin_ticker_missing_today_iex_bars(self) -> None:
        now_et = datetime(2026, 12, 18, 8, 45, tzinfo=_NY_TZ)  # 08:45 ET pre-market
        # Thin ticker SPCX has yesterday's IEX bars on Alpaca, but 0 pre-market prints today
        stale_idx = pd.DatetimeIndex(
            [
                datetime(2026, 12, 17, 10, 0, tzinfo=_NY_TZ),
                datetime(2026, 12, 17, 15, 55, tzinfo=_NY_TZ),
            ]
        )
        alpaca_stale_df = pd.DataFrame(
            {
                "Open": [10.0, 10.1],
                "High": [10.2, 10.2],
                "Low": [9.9, 10.0],
                "Close": [10.1, 10.15],
                "Volume": [500, 600],
            },
            index=stale_idx,
        )
        # yfinance consolidated tape HAS today's 08:35 ET pre-market print at $10.45
        yf_fresh_idx = pd.DatetimeIndex(
            [
                datetime(2026, 12, 17, 10, 0, tzinfo=_NY_TZ),
                datetime(2026, 12, 17, 15, 55, tzinfo=_NY_TZ),
                datetime(2026, 12, 18, 8, 35, tzinfo=_NY_TZ),
            ]
        )
        yf_fresh_df = pd.DataFrame(
            {
                "Open": [10.0, 10.1, 10.4],
                "High": [10.2, 10.2, 10.5],
                "Low": [9.9, 10.0, 10.35],
                "Close": [10.1, 10.15, 10.45],
                "Volume": [5000, 6000, 1200],
            },
            index=yf_fresh_idx,
        )
        fake_yf_obj = MagicMock()
        fake_yf_obj.history.return_value = yf_fresh_df

        with patch("src.core.us_intraday_metrics.datetime") as mock_dt, patch(
            "src.core.trading_calendar.is_market_open", return_value=True
        ), patch(
            "src.core.us_market_intelligence.has_alpaca_credentials", return_value=True
        ), patch(
            "src.core.us_market_intelligence.fetch_alpaca_5m_bars", return_value=alpaca_stale_df
        ), patch("yfinance.Ticker", return_value=fake_yf_obj) as mock_yf_ticker:
            mock_dt.now.return_value = now_et
            snap = fetch_us_extended_snapshot("SPCX")

        self.assertEqual(snap["status"], "ok")
        self.assertEqual(snap["source"], "yfinance")
        self.assertTrue(snap["has_premarket"])
        self.assertAlmostEqual(snap["premarket_price"], 10.45)
        mock_yf_ticker.assert_called_once_with("SPCX")

    @patch("data_provider.alpaca_fetcher.requests.get")
    def test_alpaca_postmarket_and_intraminute_ohlc_invariants(self, mock_get: MagicMock) -> None:
        fetcher = AlpacaFetcher()
        fetcher._api_key = "PKTEST"
        fetcher._api_secret = "EGTEST"

        # 1) 16:25 ET post-market jump ($148) must NOT contaminate regular dailyBar OHLC ($140 close, $141 high)
        post_now = datetime(2026, 12, 18, 16, 25, tzinfo=_NY_TZ)
        mock_get.return_value = _mock_http_response(
            {
                "latestTrade": {"p": 148.0, "t": "2026-12-18T21:25:00Z"},
                "dailyBar": {
                    "t": "2026-12-18T05:00:00Z",
                    "o": 139.0,
                    "h": 141.0,
                    "l": 137.5,
                    "c": 140.0,
                    "v": 2000000,
                    "vw": 139.5,
                },
                "prevDailyBar": {"t": "2026-12-17T05:00:00Z", "c": 138.0},
            }
        )
        with patch("data_provider.alpaca_fetcher.datetime") as mock_dt:
            mock_dt.now.return_value = post_now
            q_post = fetcher.get_realtime_quote("NVDA")

        self.assertIsNotNone(q_post)
        self.assertAlmostEqual(q_post.price, 140.0)
        self.assertLessEqual(q_post.price, q_post.high)
        self.assertGreaterEqual(q_post.price, q_post.low)

        # 2) 10:15 ET intra-minute breakout ($142.50 > dailyBar.h $141.00) clamps high >= price
        reg_now = datetime(2026, 12, 18, 10, 15, tzinfo=_NY_TZ)
        mock_get.return_value = _mock_http_response(
            {
                "latestTrade": {"p": 142.5, "t": "2026-12-18T15:15:20Z"},
                "dailyBar": {
                    "t": "2026-12-18T05:00:00Z",
                    "o": 139.0,
                    "h": 141.0,
                    "l": 137.5,
                    "c": 140.8,
                    "v": 900000,
                    "vw": 140.1,
                },
                "prevDailyBar": {"t": "2026-12-17T05:00:00Z", "c": 138.0},
            }
        )
        with patch("data_provider.alpaca_fetcher.datetime") as mock_dt:
            mock_dt.now.return_value = reg_now
            q_reg = fetcher.get_realtime_quote("NVDA")

        self.assertIsNotNone(q_reg)
        self.assertAlmostEqual(q_reg.price, 142.5)
        self.assertAlmostEqual(q_reg.high, 142.5)
        self.assertLessEqual(q_reg.low, q_reg.price)

    @patch("data_provider.alpaca_fetcher.requests.get")
    def test_alpaca_single_day_fetch_falls_back_to_iex_when_sip_only_has_lookback_buffer(
        self, mock_get: MagicMock
    ) -> None:
        from data_provider.base import DataFetchError

        fetcher = AlpacaFetcher()
        fetcher._api_key = "PKTEST"
        fetcher._api_secret = "EGTEST"

        # SIP returns only lookback buffer (2026-12-17) and 0 bars for requested 2026-12-18 -> IEX supplies 2026-12-18
        mock_get.side_effect = [
            _mock_http_response(
                {
                    "bars": [
                        {"t": "2026-12-17T05:00:00Z", "o": 138.0, "h": 141.0, "l": 137.5, "c": 140.0, "v": 1000000}
                    ]
                }
            ),
            _mock_http_response(
                {
                    "bars": [
                        {"t": "2026-12-17T05:00:00Z", "o": 138.0, "h": 141.0, "l": 137.5, "c": 140.0, "v": 1000000},
                        {"t": "2026-12-18T05:00:00Z", "o": 140.5, "h": 143.0, "l": 140.0, "c": 142.8, "v": 400000},
                    ]
                }
            ),
        ]
        raw = fetcher._fetch_raw_data("NVDA", "2026-12-18", "2026-12-18")
        norm = fetcher._normalize_data(raw, "NVDA")
        self.assertEqual(len(norm), 1)
        self.assertEqual(str(norm["date"].iloc[0]), "2026-12-18")
        self.assertAlmostEqual(float(norm["pct_chg"].iloc[0]), 2.0)
        self.assertEqual(mock_get.call_count, 2)
        self.assertEqual(mock_get.call_args_list[1].kwargs["params"]["feed"], "iex")

        # Weekend-only window with 0 in-window bars raises DataFetchError instead of returning silent 0-row DataFrame
        mock_get.side_effect = [
            _mock_http_response(
                {"bars": [{"t": "2026-12-18T05:00:00Z", "o": 140.5, "h": 143.0, "l": 140.0, "c": 142.8, "v": 400000}]}
            ),
            _mock_http_response(
                {"bars": [{"t": "2026-12-18T05:00:00Z", "o": 140.5, "h": 143.0, "l": 140.0, "c": 142.8, "v": 400000}]}
            ),
        ]
        with self.assertRaises(DataFetchError):
            fetcher._fetch_raw_data("NVDA", "2026-12-19", "2026-12-20")

    def test_check_server_env_warns_on_agent_skills_when_agent_mode_false(self) -> None:
        from scripts.check_server_env import Report, check_runtime

        rep = Report()
        check_runtime(
            {
                "TZ": "America/New_York",
                "ADMIN_AUTH_ENABLED": "true",
                "AGENT_MODE": "false",
                "AGENT_SKILLS": "bull_trend,volume_breakout",
            },
            rep,
        )
        warn_keys = [k for _, k, _, _ in rep.by_level("WARN")]
        self.assertIn("AGENT_SKILLS", warn_keys)

    def test_telegram_markdown_does_not_double_escape_brackets_and_alpaca_priority_known(self) -> None:
        from scripts.check_server_env import known_env_keys
        from src.notification_sender.telegram_sender import TelegramSender, escape_telegram_markdown_v1

        self.assertIn("ALPACA_PRIORITY", known_env_keys())

        escaped_adv = escape_telegram_markdown_v1("[盘前]谨慎买入")
        self.assertEqual(escaped_adv, r"\[盘前]谨慎买入")
        sender = TelegramSender(
            SimpleNamespace(telegram_bot_token="t", telegram_chat_id="1", telegram_message_thread_id=None)
        )
        converted = sender._convert_to_telegram_markdown(f"• NVDA：{escaped_adv}")
        self.assertNotIn(r"\\[", converted)
        self.assertIn(r"\[盘前]谨慎买入", converted)

    def test_alpaca_daily_normalizer_clamps_offhours_bad_wick_using_regular_session(self) -> None:
        """Regression for MU 2026-12-21 off-hours bad print low=700.00 vs regular low=781.66."""
        fetcher = AlpacaFetcher()
        fetcher._api_key = "PKTEST"
        fetcher._api_secret = "SECTEST"
        raw_df = pd.DataFrame(
            [
                {"t": "2026-12-18T05:00:00Z", "o": 790.0, "h": 798.0, "l": 785.0, "c": 792.0, "v": 2000000, "vw": 791.0},
                {"t": "2026-12-21T05:00:00Z", "o": 791.0, "h": 795.0, "l": 700.0, "c": 786.38, "v": 2100000, "vw": 788.2},
            ]
        )
        raw_df["_requested_start"] = "2026-12-18"
        raw_df["_requested_end"] = "2026-12-21"
        fake_ext = {
            "status": "ok",
            "session_date": "2026-12-21",
            "has_regular": True,
            "regular_open": 791.0,
            "regular_high": 795.0,
            "regular_low": 781.66,
            "regular_price": 786.38,
        }
        import data_provider.alpaca_fetcher as alpaca_module

        real_datetime = alpaca_module.datetime

        class _FrozenDatetime(real_datetime):
            """坏点修正只看最近 5 天的 K 线：冻结在样例当天盘后，避免用例随真实日期失效。"""

            @classmethod
            def now(cls, tz=None):
                frozen = real_datetime(2026, 12, 21, 17, 0, tzinfo=alpaca_module._NY_TZ)
                return frozen.astimezone(tz) if tz is not None else frozen.replace(tzinfo=None)

        with patch("src.core.us_intraday_metrics.fetch_us_extended_snapshot", return_value=fake_ext), \
             patch.object(alpaca_module, "datetime", _FrozenDatetime):
            norm = fetcher._normalize_data(raw_df, "MU")
        self.assertEqual(len(norm), 2)
        self.assertAlmostEqual(float(norm.iloc[-1]["low"]), 781.66, places=2)


if __name__ == "__main__":
    unittest.main()
