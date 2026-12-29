# -*- coding: utf-8 -*-
"""Sentinel input freshness, delivery retry and the watch-registration quality gate."""

import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.core.signal_semantics import analysis_quality_issues
from src.repositories.backtest_repo import BacktestRepository
from src.services.intraday_sentinel_service import IntradaySentinelService

_NY = ZoneInfo("America/New_York")
_NOW = datetime(2025, 3, 4, 15, 30, tzinfo=_NY)


def _analysis(**overrides):
    values = dict(
        success=True,
        parse_mode="structured",
        numeric_consistency=True,
        decision_type="buy",
        operation_advice="买入",
        trend_prediction="看多",
        sentiment_score=72,
        current_price=101.0,
        query_id="q1",
        # 计划自带第一目标：买点按现价盈亏比核对，目标只来自计划（缺目标的买点只记账本、不推送）
        dashboard={"battle_plan": {"intraday_watch": {"breakout_buy": 100, "hard_stop": 94, "take_profit_1": 110}}},
    )
    values.update(overrides)
    return SimpleNamespace(**values)


class SentinelDeliveryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tracker = MagicMock()
        tracker.list_positions.return_value = {}
        tracker.get_position.return_value = {"has_position": False}
        self.snap = dict(
            status="ok",
            session_date=_NOW.date().isoformat(),
            regular_price=101.0,
            regular_high=101.0,
            has_regular=True,
            regular_last_time_et="15:25",
            minutes_since_open=300,
            intraday_rvol=2.0,
            last_bar_is_green=True,
            completed_regular_bars=60,
            source="yfinance",
        )
        self.fetcher = MagicMock()
        self.fetcher.get_us_macro_and_index_context.return_value = {}
        self.fetcher.get_us_extended_session.side_effect = lambda sym, **kw: dict(self.snap)
        self.notifier = MagicMock()
        self.notifier._is_telegram_configured.return_value = False
        self.notifier.is_available.return_value = True
        self.notifier.send.return_value = False
        self.sentinel = IntradaySentinelService(
            str(Path(self._tmp.name) / "watch.json"), tracker, self.fetcher, self.notifier
        )
        self.sentinel.register_analysis_watch("NVDA", "NVDA", _analysis(), trading_day=_NOW.date().isoformat())
        self.cfg = SimpleNamespace(stock_list=["NVDA"])
        self._patches = [
            patch("src.services.intraday_sentinel_service.get_config", return_value=self.cfg),
            patch("src.services.intraday_sentinel_service.signal_ledger.record_sentinel_alerts"),
            patch.object(self.sentinel, "_check_breaking_headline", return_value=None),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in self._patches:
            p.stop()
        self._tmp.cleanup()

    def _sweep(self, minutes_later: int = 0):
        now = _NOW + timedelta(minutes=minutes_later)
        self.snap["regular_last_time_et"] = (now - timedelta(minutes=5)).strftime("%H:%M")
        return self.sentinel.check_once(now_et=now, force=True)

    # --- #03 stale quotes -------------------------------------------------

    def test_stale_quote_pauses_rules_and_notifies_once(self) -> None:
        self.notifier.send.return_value = True
        self.snap["regular_last_time_et"] = "10:00"
        events = self.sentinel.check_once(now_et=_NOW, force=True)
        self.assertEqual([e["kind"] for e in events], ["quote_stale"])
        self.assertIn("10:00", events[0]["message"])
        self.assertIn("330", events[0]["message"])

        again = self.sentinel.check_once(now_et=_NOW + timedelta(minutes=5), force=True)
        self.assertEqual(again, [])
        self.assertEqual(self.notifier.send.call_count, 1)

    def test_quote_age_threshold_is_configurable(self) -> None:
        self.notifier.send.return_value = True
        self.cfg.intraday_quote_max_age_minutes = 60
        self.snap["regular_last_time_et"] = "14:45"
        events = self.sentinel.check_once(now_et=_NOW, force=True)
        self.assertEqual([e["kind"] for e in events], ["breakout_buy"])

    def test_missing_or_future_bar_time_blocks_new_entries(self) -> None:
        self.notifier.send.return_value = True
        for stamp, phrase in ((None, "缺少K线时间"), ("15:55", "晚于当前")):
            sentinel = IntradaySentinelService(
                str(Path(self._tmp.name) / f"watch-{stamp}.json"), self.sentinel._tracker, self.fetcher, self.notifier
            )
            sentinel.register_analysis_watch("NVDA", "NVDA", _analysis(), trading_day=_NOW.date().isoformat())
            self.snap["regular_last_time_et"] = stamp
            with patch.object(sentinel, "_check_breaking_headline", return_value=None):
                events = sentinel.check_once(now_et=_NOW, force=True)
            self.assertEqual([e["kind"] for e in events], ["quote_stale"], stamp)
            self.assertIn(phrase, events[0]["message"])

    def test_unverified_quote_warns_holding_without_touching_protection(self) -> None:
        """Missing bar time: the holder is warned, but the price does not confirm a stop or move the line."""
        self.notifier.send.return_value = True
        tracker = self.sentinel._tracker
        tracker.list_positions.return_value = {"NVDA": {"has_position": True, "avg_cost": 100.0}}
        tracker.get_position.return_value = {"has_position": True, "avg_cost": 100.0, "status": "long"}
        self.snap.update(regular_last_time_et=None, regular_price=93.0, above_intraday_vwap=False)
        events = self.sentinel.check_once(now_et=_NOW, force=True)
        kinds = [e["kind"] for e in events]
        self.assertIn("quote_stale", kinds)
        self.assertIn("stop_unverified", kinds)
        self.assertNotIn("hard_stop", kinds)
        stale = next(e for e in events if e["kind"] == "quote_stale")
        self.assertIn("不据此改动保护线", stale["message"])
        warn = next(e for e in events if e["kind"] == "stop_unverified")
        self.assertIn("待核验", warn["message"])
        self.assertIn("pos:clear:NVDA", warn["inline_keyboard"][0][0]["callback_data"])

    def test_breakout_text_does_not_claim_unknown_vwap_or_index(self) -> None:
        self.notifier.send.return_value = True
        events = self._sweep()
        self.assertEqual([e["kind"] for e in events], ["breakout_buy"])
        message = events[0]["message"]
        self.assertNotIn("稳居日内 VWAP", message)
        self.assertIn("VWAP 数据缺失", message)
        self.assertNotIn("大盘平稳", message)
        self.assertIn("大盘指数数据缺失", message)

    def test_breakout_text_claims_vwap_only_when_confirmed(self) -> None:
        self.notifier.send.return_value = True
        self.snap.update(intraday_vwap=99.5, above_intraday_vwap=True)
        message = self._sweep()[0]["message"]
        self.assertIn("稳居日内 VWAP（$99.50）上方", message)

    # --- #06 delivery retry -----------------------------------------------

    def test_failed_send_is_retried_on_next_sweep(self) -> None:
        first = self._sweep()
        self.assertEqual([e["kind"] for e in first], ["breakout_buy"])
        self.assertTrue(first[0]["retry_scheduled"])

        self.notifier.send.return_value = True
        second = self._sweep(5)
        self.assertEqual([e["kind"] for e in second], ["breakout_buy"])
        self.assertEqual(self.notifier.send.call_count, 2)

        third = self._sweep(10)
        self.assertEqual(third, [])
        self.assertEqual(self.notifier.send.call_count, 2)

    def test_retry_requires_condition_to_still_hold(self) -> None:
        self._sweep()
        self.notifier.send.return_value = True
        self.snap["regular_price"] = 99.0  # 已跌回突破位下方，旧买点不能补发
        self.assertEqual(self._sweep(5), [])

    def test_retries_are_capped(self) -> None:
        kinds = [len(self._sweep(5 * i)) for i in range(5)]
        self.assertEqual(kinds, [1, 1, 1, 1, 0])
        self.assertEqual(self.notifier.send.call_count, 4)

    def test_no_retry_without_any_channel(self) -> None:
        self.notifier.is_available.return_value = False
        self.assertEqual(len(self._sweep()), 1)
        self.assertEqual(self._sweep(5), [])

    def test_unknown_send_result_counts_as_delivered(self) -> None:
        with patch.object(self.sentinel, "_dispatch_alert"):
            self.assertEqual(len(self._sweep()), 1)
            self.assertEqual(self._sweep(5), [])


class QuickPanelCoverageTest(unittest.TestCase):
    """The panel must say which analyzed US names the sentinel will actually poll."""

    def _panel(self, *, stock_list, results, enabled=True):
        import main as main_mod
        from src.analyzer import AnalysisResult  # noqa: F401  (ensures analyzer import side effects)

        notifier = MagicMock()
        notifier._is_telegram_configured.return_value = True
        cfg = SimpleNamespace(
            stock_list=stock_list,
            telegram_bot_polling="auto",
            intraday_sentinel_enabled=enabled,
            backtest_enabled=False,
        )
        tracker = MagicMock()
        tracker.list_positions.return_value = {}
        with patch("src.services.position_tracker_service.get_position_tracker", return_value=tracker):
            main_mod._maybe_send_telegram_quick_panel(cfg, notifier, results, requested_codes=[r.code for r in results])
        return notifier.send_telegram_with_keyboard.call_args.args[0]

    def _result(self, code, **kw):
        from src.analyzer import AnalysisResult

        return AnalysisResult(code=code, name=code, sentiment_score=60, trend_prediction="看多",
                              operation_advice="买入", success=True, current_price=100.0, **kw)

    def test_unpolled_symbol_is_flagged(self) -> None:
        text = self._panel(stock_list=["AAPL"], results=[self._result("AAPL"), self._result("NVDA")])
        self.assertIn("盘中轮询 1 只", text)
        nvda = next(line for line in text.splitlines() if line.startswith("• NVDA"))
        self.assertIn("不在自选，盘中不轮询", nvda)
        aapl = next(line for line in text.splitlines() if line.startswith("• AAPL"))
        self.assertNotIn("不轮询", aapl)

    def test_degraded_analysis_and_disabled_sentinel_are_flagged(self) -> None:
        text = self._panel(
            stock_list=["AAPL"],
            results=[self._result("AAPL", parse_mode="truncated")],
            enabled=False,
        )
        self.assertIn("盘中哨兵未开启", text)
        self.assertIn("分析降级，未挂入场点位", text)


class WatchRegistrationQualityGateTest(unittest.TestCase):
    def _register(self, result):
        from src.core.pipeline import StockAnalysisPipeline

        pipe = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
        sentinel = MagicMock()
        with patch("src.services.intraday_sentinel_service.get_intraday_sentinel", return_value=sentinel):
            pipe._maybe_register_intraday_watch("NVDA", "NVDA", result, "us")
        return sentinel.register_analysis_watch.call_count

    def test_degraded_analysis_does_not_register_entry_levels(self) -> None:
        self.assertEqual(self._register(_analysis(parse_mode="truncated")), 0)
        self.assertEqual(self._register(_analysis(parse_mode="text_fallback")), 0)
        self.assertEqual(self._register(_analysis(numeric_consistency=False)), 0)

    def test_structured_analysis_registers(self) -> None:
        self.assertEqual(self._register(_analysis()), 1)

    def test_gate_matches_backtest_eligibility(self) -> None:
        cases = [
            {},
            {"parse_mode": "truncated"},
            {"parse_mode": "TEXT_FALLBACK"},
            {"numeric_consistency": False},
            {"success": False},
        ]
        for overrides in cases:
            payload = {"model_used": "m", "success": True, "parse_mode": "structured", "numeric_consistency": True}
            payload.update(overrides)
            evaluable = BacktestRepository._is_evaluable(
                SimpleNamespace(raw_result=payload, operation_advice="买入")
            )
            self.assertEqual(evaluable, not analysis_quality_issues(payload), overrides)
            self.assertEqual(
                analysis_quality_issues(SimpleNamespace(**payload)),
                analysis_quality_issues(payload),
                overrides,
            )


if __name__ == "__main__":
    unittest.main()
