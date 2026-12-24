# -*- coding: utf-8 -*-
"""Market snapshot table must label US pre-market / intraday OHLC by session.

Regression: the 2026-12-24 pre-market report showed SPCX "最低 155.84" under
"当日行情", which was the 12-24 pre-market low, not the 12-23 low.

Fixture values (one consistent set used across this file):
- 12-24 pre-market session: O 156.25 H 157.24 L 155.84 last 156.39
- 12-23 daily bar:          O 153.99 H 159.90 L 152.01 C 154.94
"""
import sys
import unittest
from datetime import date
from unittest.mock import MagicMock, patch

try:
    import litellm  # noqa: F401
except ModuleNotFoundError:
    sys.modules["litellm"] = MagicMock()
if "json_repair" not in sys.modules:
    sys.modules["json_repair"] = MagicMock()

from src.analyzer import AnalysisResult, GeminiAnalyzer
from src.notification import NotificationService
from src.report_language import get_market_snapshot_labels
from src.services.history_service import HistoryService
from src.services.report_renderer import render

LEGACY_HEADER = "| 收盘 | 昨收 | 开盘 | 最高 | 最低 | 涨跌幅 | 涨跌额 | 振幅 | 成交量 | 成交额 |"

PREV_BAR = {"date": date(2026, 12, 23), "open": 153.99, "high": 159.90, "low": 152.01, "close": 154.94,
            "volume": 15_000_000}
# DB one day behind; close deliberately within 0.3% of the real prev close so only the date can catch it
STALE_BAR = {"date": date(2026, 12, 22), "open": 151.10, "high": 155.60, "low": 150.95, "close": 154.60,
             "volume": 14_000_000}
EXT_PM = {"status": "ok", "session_date": "2026-12-24", "has_premarket": True, "premarket_open": 156.25,
          "premarket_high": 157.24, "premarket_low": 155.84, "premarket_price": 156.39, "prev_regular_close": 154.94,
          "prev_regular_session_date": "2026-12-23"}


def _make_analyzer() -> GeminiAnalyzer:
    with patch.object(GeminiAnalyzer, "_init_litellm", return_value=None):
        analyzer = GeminiAnalyzer()
    analyzer._litellm_available = False
    return analyzer


def _spcx_context(session: str = "pre_market", quote_injected: bool = True, yesterday=None, ext=None,
                  code: str = "SPCX", **extra) -> dict:
    ctx = {
        "code": code,
        "date": "2026-12-24",
        "market_session": session,
        "quote_injected": quote_injected,
        "today": {"close": 156.39, "open": 156.25, "high": 157.24, "low": 155.84, "pct_chg": 0.94, "volume": 1250000},
        "yesterday": dict(PREV_BAR) if yesterday is None else yesterday,
        "extended_session": dict(EXT_PM) if ext is None else ext,
        "realtime": {"price": 156.39, "volume_ratio": 0.82, "source": "alpaca"},
    }
    ctx.update(extra)
    return ctx


def _calendar(available: bool, closed_days=()):
    """Patch the analyzer's view of the exchange calendar."""
    closed = {date.fromisoformat(d) for d in closed_days}
    return (
        patch("src.analyzer.has_exchange_calendar", return_value=available),
        patch("src.analyzer.is_market_open", side_effect=lambda _m, d: d not in closed),
    )


def _result_with(snapshot: dict) -> AnalysisResult:
    return AnalysisResult(
        code="SPCX",
        name="SPACE EXPLORATION TECH CORP",
        sentiment_score=87,
        trend_prediction="看多",
        operation_advice="买入",
        decision_type="buy",
        analysis_summary="test",
        market_snapshot=snapshot,
    )


def _notification_lines(snapshot: dict) -> list:
    service = NotificationService.__new__(NotificationService)
    lines: list = []
    service._append_market_snapshot(lines, _result_with(snapshot))
    return lines


class TestBuildMarketSnapshotSession(unittest.TestCase):
    def setUp(self) -> None:
        self.analyzer = _make_analyzer()

    def _snap(self, ctx, calendar_available=False, closed_days=()):
        cal, mkt = _calendar(calendar_available, closed_days)
        with cal, mkt:
            return self.analyzer._build_market_snapshot(ctx)

    def test_pre_market_marks_session_and_attaches_prior_day_bar(self) -> None:
        snap = self._snap(_spcx_context("pre_market"))
        self.assertEqual(snap["session"], "pre_market")
        self.assertEqual(snap["session_window"], "美东 04:00 起")
        self.assertEqual((snap["open"], snap["high"], snap["low"]), ("156.25", "157.24", "155.84"))
        self.assertEqual(
            snap["prev_session"],
            {"date": "2026-12-23", "open": "153.99", "high": "159.90", "low": "152.01", "close": "154.94",
             "volume": "15.00M shares"},
        )
        self.assertNotIn("prev_session_warning", snap)

    def test_pre_market_without_real_range_shows_na_not_last_price(self) -> None:
        # Alpaca 快照只有盘前逐笔：pipeline 合成 high=low=最新价，不能标成"盘前最高/最低"
        ctx = _spcx_context("pre_market", ext={})
        ctx["today"].update(open=None, high=156.39, low=156.39)
        snap = self._snap(ctx, calendar_available=True)
        self.assertEqual((snap["open"], snap["high"], snap["low"], snap["amplitude"]), ("N/A", "N/A", "N/A", "N/A"))
        self.assertNotIn("session_window", snap)
        self.assertEqual(snap["prev_session"]["date"], "2026-12-23")

    def test_stale_bar_within_close_tolerance_is_still_caught_by_date(self) -> None:
        snap = self._snap(_spcx_context("pre_market", yesterday=dict(STALE_BAR)))
        self.assertNotIn("prev_session", snap)
        self.assertIn("数据库最近日线为 2026-12-22，上一交易日应为 2026-12-23", snap["prev_session_warning"])

    def test_correct_date_with_large_close_gap_is_shown_with_note(self) -> None:
        bar = dict(PREV_BAR, close=155.60)
        snap = self._snap(_spcx_context("pre_market", yesterday=bar))
        self.assertEqual(snap["prev_session"]["date"], "2026-12-23")
        self.assertIn("相差 +0.43%", snap["prev_session"]["note"])
        self.assertNotIn("prev_session_warning", snap)

    def test_calendar_check_without_reference_date(self) -> None:
        snap = self._snap(_spcx_context("pre_market", yesterday=dict(STALE_BAR), ext={}), calendar_available=True)
        self.assertNotIn("prev_session", snap)
        self.assertIn("上一交易日应为 2026-12-23", snap["prev_session_warning"])

    def test_no_calendar_and_no_reference_never_hides_bar(self) -> None:
        snap = self._snap(_spcx_context("pre_market", yesterday=dict(STALE_BAR), ext={}), calendar_available=False)
        self.assertEqual(snap["prev_session"]["date"], "2026-12-22")
        self.assertIn("未能校验", snap["prev_session"]["note"])

    def test_holiday_gap_uses_calendar(self) -> None:
        # 12-28（周一）分析，12-25 休市：上一交易日是 12-24
        bar = dict(PREV_BAR, date=date(2026, 12, 24))
        ctx = _spcx_context("pre_market", yesterday=bar, ext={}, date="2026-12-28")
        snap = self._snap(ctx, calendar_available=True, closed_days=("2026-12-25",))
        self.assertEqual(snap["prev_session"]["date"], "2026-12-24")
        self.assertNotIn("note", snap["prev_session"])

    def test_older_reference_date_does_not_hide_newer_correct_bar(self) -> None:
        # 5 分钟线缺了 12-23，扩展快照前收落在 12-22；日历推算更新，以较新的 12-23 为准
        ext = dict(EXT_PM, prev_regular_session_date="2026-12-22", prev_regular_close=154.94)
        snap = self._snap(_spcx_context("pre_market", ext=ext), calendar_available=True)
        self.assertEqual(snap["prev_session"]["date"], "2026-12-23")

    def test_stale_cached_extended_snapshot_is_not_trusted(self) -> None:
        # 限流冷却期返回前一天的快照：它的盘前区间和前收日期都不是今天的
        ext = dict(EXT_PM, session_date="2026-12-23", prev_regular_session_date="2026-12-22")
        snap = self._snap(_spcx_context("pre_market", ext=ext), calendar_available=False)
        self.assertEqual((snap["open"], snap["high"], snap["low"]), ("N/A", "N/A", "N/A"))
        self.assertNotIn("session_window", snap)
        # 不能据旧快照把正确的 12-23 日线判成滞后
        self.assertEqual(snap["prev_session"]["date"], "2026-12-23")
        self.assertIn("未能校验", snap["prev_session"]["note"])
        self.assertNotIn("prev_session_warning", snap)

    def test_older_reference_date_without_calendar_does_not_hide_newer_bar(self) -> None:
        # 冷门股前一交易日缺常规时段 5 分钟线：快照前收落在 12-22，数据库日线 12-23 更新
        ext = dict(EXT_PM, prev_regular_session_date="2026-12-22")
        snap = self._snap(_spcx_context("pre_market", ext=ext), calendar_available=False)
        self.assertEqual(snap["prev_session"]["date"], "2026-12-23")
        self.assertIn("未能校验", snap["prev_session"]["note"])

    def test_trading_session_respects_source_flags(self) -> None:
        ctx = _spcx_context("trading", quote_ohlc_available={"open": False, "high": True, "low": True})
        snap = self._snap(ctx)
        self.assertEqual(snap["session"], "trading")
        self.assertNotIn("session_window", snap)
        self.assertEqual(snap["open"], "N/A")
        self.assertEqual(snap["low"], "155.84")
        self.assertEqual(snap["prev_session"]["low"], "152.01")

    def test_post_close_snapshot_is_unchanged(self) -> None:
        snap = self._snap(_spcx_context("post_market"))
        for key in ("session", "session_window", "prev_session", "prev_session_warning"):
            self.assertNotIn(key, snap)
        self.assertEqual(snap["low"], "155.84")

    def test_no_quote_injection_keeps_legacy_snapshot(self) -> None:
        self.assertNotIn("session", self._snap(_spcx_context("pre_market", quote_injected=False)))

    def test_a_share_pre_market_keeps_legacy_snapshot(self) -> None:
        self.assertNotIn("session", self._snap(_spcx_context("pre_market", code="600519")))

    def test_incomplete_prior_bar_is_not_shown(self) -> None:
        snap = self._snap(_spcx_context("pre_market", yesterday={"close": 154.94}))
        self.assertEqual(snap["session"], "pre_market")
        self.assertNotIn("prev_session", snap)
        self.assertNotIn("prev_session_warning", snap)


class TestSnapshotLabels(unittest.TestCase):
    def test_default_labels_match_legacy_header(self) -> None:
        for snap in ({}, {"close": "1"}, {"session": "post_market"}, None, {"prev_session_warning": "x"}):
            labels = get_market_snapshot_labels(snap)
            self.assertEqual(labels["header_row"], LEGACY_HEADER)
            self.assertEqual(labels["heading"], "📈 当日行情")
            self.assertEqual(labels["history_heading"], "📈 行情快照")
            self.assertEqual((labels["prev_heading"], labels["prev_note"], labels["prev_warning"]), ("", "", ""))

    def test_pre_market_labels(self) -> None:
        labels = get_market_snapshot_labels(
            {"session": "pre_market", "session_window": "美东 04:00 起", "prev_session": {"date": "2026-12-23"}}
        )
        self.assertEqual(labels["heading"], "📈 盘前行情（美东 04:00 起，截至分析时点）")
        self.assertEqual(
            labels["header_row"],
            "| 盘前最新价 | 昨收 | 盘前开盘 | 盘前最高 | 盘前最低 | 涨跌幅 | 涨跌额 | 盘前振幅 | 盘前成交量 | 盘前成交额 |",
        )
        self.assertEqual(labels["prev_heading"], "上一交易日（2026-12-23）日线")

    def test_unconfirmed_prev_close_is_labelled(self) -> None:
        labels = get_market_snapshot_labels({"session": "pre_market", "prev_session_warning": "滞后"})
        self.assertIn("| 数据库昨收（未确认） |", labels["header_row"])
        self.assertIn("| 涨跌额（按数据库昨收） |", labels["header_row"])
        self.assertEqual(labels["prev_warning"], "滞后")

    def test_trading_labels_do_not_claim_market_still_open(self) -> None:
        labels = get_market_snapshot_labels({"session": "trading"})
        self.assertEqual(labels["heading"], "📈 实时行情（截至分析时点）")
        self.assertNotIn("尚未收盘", labels["heading"])
        self.assertIn("| 最新价 |", labels["header_row"])
        self.assertIn("成交量（截至分析时点）", labels["header_row"])
        self.assertNotIn("盘中", labels["header_row"])


class TestNotificationSnapshotTable(unittest.TestCase):
    def setUp(self) -> None:
        self.analyzer = _make_analyzer()

    def test_legacy_snapshot_renders_exactly_as_before(self) -> None:
        snap = {
            "close": "730.28", "prev_close": "732.19", "open": "735.16", "high": "736.69", "low": "722.78",
            "pct_chg": "-0.26%", "change_amount": "-1.91", "amplitude": "1.90%", "volume": "8.10M shares",
            "amount": "$5.91B", "price": "730.28", "volume_ratio": 0.55, "turnover_rate": "0.36%", "source": "alpaca",
        }
        expected = [
            "### 📈 当日行情",
            "",
            LEGACY_HEADER,
            "|------|------|------|------|------|-------|-------|------|--------|--------|",
            "| 730.28 | 732.19 | 735.16 | 736.69 | 722.78 | -0.26% | -1.91 | 1.90% | 8.10M shares | $5.91B |",
            "",
            "| 当前价 | 量比 | 换手率 | 行情来源 |",
            "|-------|------|--------|----------|",
            "| 730.28 | 0.55 | 0.36% | Alpaca |",
            "",
        ]
        self.assertEqual(_notification_lines(snap), expected)

    def test_pre_market_table_shows_premarket_labels_and_prior_day(self) -> None:
        snap = self.analyzer._build_market_snapshot(_spcx_context("pre_market"))
        text = "\n".join(_notification_lines(snap))
        self.assertNotIn("当日行情", text)
        self.assertIn("### 📈 盘前行情（美东 04:00 起，截至分析时点）", text)
        self.assertIn("| 156.39 | 154.94 | 156.25 | 157.24 | 155.84 |", text)
        self.assertIn("**上一交易日（2026-12-23）日线**", text)
        self.assertIn("| 153.99 | 159.90 | 152.01 | 154.94 | 15.00M shares |", text)
        self.assertNotIn("注：", text)

    def test_pre_market_table_shows_warning_for_stale_db(self) -> None:
        snap = self.analyzer._build_market_snapshot(_spcx_context("pre_market", yesterday=dict(STALE_BAR)))
        text = "\n".join(_notification_lines(snap))
        self.assertNotIn("上一交易日（", text)
        self.assertIn("⚠️ 数据库最近日线为 2026-12-22", text)
        self.assertIn("数据库昨收（未确认）", text)

    def test_note_is_rendered_under_prior_day_table(self) -> None:
        snap = self.analyzer._build_market_snapshot(_spcx_context("pre_market", yesterday=dict(PREV_BAR, close=155.60)))
        self.assertIn("注：收盘价与行情源前收 154.94 相差 +0.43%", "\n".join(_notification_lines(snap)))


class TestHistorySnapshotTable(unittest.TestCase):
    def test_legacy_history_snapshot_is_unchanged(self) -> None:
        lines: list = []
        HistoryService._append_market_snapshot_to_report(
            lines, _result_with({"open": "735.16", "high": "736.69", "low": "722.78"})
        )
        self.assertEqual(lines[0], "### 📈 行情快照")
        self.assertIn("| 开盘价 | 735.16 |", lines)
        self.assertIn("| 最低价 | 722.78 |", lines)
        self.assertFalse(any("上一交易日" in line for line in lines))

    def test_pre_market_history_snapshot(self) -> None:
        snap = _make_analyzer()._build_market_snapshot(_spcx_context("pre_market"))
        lines: list = []
        HistoryService._append_market_snapshot_to_report(lines, _result_with(snap))
        self.assertEqual(lines[0], "### 📈 盘前行情快照（美东 04:00 起，截至分析时点）")
        self.assertIn("| 盘前最低价 | 155.84 |", lines)
        self.assertIn("| 上一交易日（2026-12-23）日线 开/高/低/收 | 153.99 / 159.90 / 152.01 / 154.94 |", lines)


class TestTemplateSnapshotTable(unittest.TestCase):
    def test_template_pre_market_table(self) -> None:
        snap = _make_analyzer()._build_market_snapshot(_spcx_context("pre_market"))
        out = render("markdown", [_result_with(snap)], report_date="2026-12-24")
        self.assertIsNotNone(out)
        self.assertIn("### 📈 盘前行情（美东 04:00 起，截至分析时点）", out)
        self.assertIn("**上一交易日（2026-12-23）日线**", out)
        self.assertIn("| 153.99 | 159.90 | 152.01 | 154.94 | 15.00M shares |", out)
        self.assertNotIn("当日行情", out)

    def test_template_stale_warning(self) -> None:
        snap = _make_analyzer()._build_market_snapshot(_spcx_context("pre_market", yesterday=dict(STALE_BAR)))
        out = render("markdown", [_result_with(snap)], report_date="2026-12-24")
        self.assertIn("⚠️ 数据库最近日线为 2026-12-22", out)
        self.assertNotIn("上一交易日（", out)

    def test_template_note(self) -> None:
        snap = _make_analyzer()._build_market_snapshot(_spcx_context("pre_market", yesterday=dict(PREV_BAR, close=155.60)))
        out = render("markdown", [_result_with(snap)], report_date="2026-12-24")
        self.assertIn("注：收盘价与行情源前收 154.94 相差 +0.43%", out)

    def test_template_legacy_table(self) -> None:
        out = render("markdown", [_result_with({"close": "730.28", "low": "722.78"})], report_date="2026-12-24")
        self.assertIsNotNone(out)
        self.assertIn("### 📈 当日行情", out)
        self.assertIn(LEGACY_HEADER, out)
        self.assertNotIn("上一交易日", out)


if __name__ == "__main__":
    unittest.main()
