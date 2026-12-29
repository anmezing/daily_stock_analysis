# -*- coding: utf-8 -*-
"""News freshness labels shown to the LLM (precise time vs date-only vs future)."""

import os
import sys
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.search_service import SearchResponse, SearchResult, SearchService

_NY = ZoneInfo("America/New_York")
_NOW = datetime(2025, 3, 4, 15, 30, tzinfo=_NY)


def _item(title, hours_ago=None, day=None):
    ts = (_NOW - timedelta(hours=hours_ago)).timestamp() if hours_ago is not None else None
    published = day or (_NOW - timedelta(hours=hours_ago or 0)).date().isoformat()
    return SearchResult(title, "details about the story", f"https://example.org/{abs(hash(title))}", "test", published, ts)


class NewsFreshnessTest(unittest.TestCase):
    def _report(self, items):
        service = SearchService.__new__(SearchService)
        response = SearchResponse("AAA", items, "offline")
        with patch("src.search_service._resolve_market_tz_and_today", return_value=(_NY, _NOW.date())), \
             patch("src.search_service._market_now_ts", return_value=_NOW.timestamp()):
            return service.format_intel_report({"latest_news": response, "official_filings": SearchResponse("AAA", [], "x", success=True)}, "AAA")

    def _line(self, report, title):
        return next(line for line in report.splitlines() if title in line)

    def test_38_hour_old_story_is_not_a_24h_catalyst(self) -> None:
        report = self._report([_item("Old story", hours_ago=38)])
        self.assertNotIn("近24h", self._line(report, "Old story"))

    def test_story_within_24_hours_keeps_label(self) -> None:
        report = self._report([_item("Fresh story", hours_ago=3)])
        self.assertIn("近24h新催化", self._line(report, "Fresh story"))

    def test_future_timestamp_is_isolated(self) -> None:
        for hours in (-12, -1):
            report = self._report([_item("Fresh story", hours_ago=2), _item("Future story", hours_ago=hours)])
            self.assertNotIn("Future story", report, hours)
            self.assertIn("1 条新闻的发布时间晚于当前", report)
            self.assertIn("近24h新催化", self._line(report, "Fresh story"))

    def test_future_item_is_dropped_by_recency_filter(self) -> None:
        service = SearchService.__new__(SearchService)
        response = SearchResponse("NVDA", [_item("Guidance raised", hours_ago=-1)], "offline")
        with patch("src.search_service._resolve_market_tz_and_today", return_value=(_NY, _NOW.date())), \
             patch("src.search_service._market_now_ts", return_value=_NOW.timestamp()):
            filtered = service._filter_news_response(response, search_days=3, max_results=5, market="us", log_scope="t")
        self.assertEqual(filtered.results, [])

    def test_opposite_headlines_are_not_merged(self) -> None:
        report = self._report([
            _item("AAA guidance - raised", hours_ago=2),
            _item("AAA guidance - cut", hours_ago=2),
        ])
        self.assertIn("AAA guidance - raised", report)
        self.assertIn("AAA guidance - cut", report)

    def test_sentinel_breaking_check_ignores_future_headline(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        from src.services.intraday_sentinel_service import IntradaySentinelService

        sentinel = IntradaySentinelService("unused.json", MagicMock(), MagicMock(), MagicMock())
        svc = MagicMock()
        svc.is_available = True
        svc.search_stock_news.return_value = SearchResponse(
            "NVDA", [_item("NVDA earnings guidance raised", hours_ago=-1)], "offline"
        )
        state = {}
        with patch("src.services.intraday_sentinel_service.get_config",
                   return_value=SimpleNamespace(has_search_capability_enabled=lambda: True)), \
             patch("src.services.intraday_sentinel_service.get_market_today", return_value=_NOW.date()), \
             patch("src.search_service._market_now_ts", return_value=_NOW.timestamp()), \
             patch.object(sentinel, "_get_news_search_service", return_value=svc):
            self.assertIsNone(sentinel._check_breaking_headline("NVDA", "Nvidia", state, allow_quota_search=True))
        self.assertFalse(state.get("seen_spike_news_keys"))

    def test_date_only_story_does_not_claim_24h(self) -> None:
        yesterday = (_NOW.date() - timedelta(days=1)).isoformat()
        report = self._report([_item("Dated story", day=yesterday)])
        line = self._line(report, "Dated story")
        self.assertNotIn("近24h", line)
        self.assertIn("仅日期", line)

    def test_syndicated_copies_are_merged(self) -> None:
        report = self._report([
            _item("Acme beats estimates - Reuters", hours_ago=2),
            _item("Acme beats estimates | Yahoo Finance", hours_ago=2),
        ])
        self.assertEqual(sum(1 for line in report.splitlines() if "Acme beats estimates" in line), 1)


if __name__ == "__main__":
    unittest.main()
