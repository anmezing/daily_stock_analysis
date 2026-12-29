# -*- coding: utf-8 -*-
"""Asserting regressions for the 2026-12-29 second independent review (R1–R17).

Each test names the review item it covers. Inputs are synthetic; no network, no
production database and no real notification is sent. The reviewer's original
failing output is kept in ``.claude/reviews/2026-12-29-second-check-output.txt``.
"""

import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from tests.litellm_stub import ensure_litellm_stub

ensure_litellm_stub()

from src.analyzer import AnalysisResult, GeminiAnalyzer  # noqa: E402
from src.core import decision_engine as de  # noqa: E402
from src.core.trade_plan import apply_trade_plan_fallback  # noqa: E402
from src.core.us_intraday_metrics import _archive_intraday_bars, analyze_us_intraday_bars  # noqa: E402
from src.services import decision_experiment_service as ex  # noqa: E402
from src.services import intraday_signal_backtest as bt  # noqa: E402
from src.services import intraday_sentinel_service as S  # noqa: E402
from src.services import signal_ledger_service as ledger  # noqa: E402
from tests.test_accuracy_stage1_regressions import _DAY, _NY, _T, _Lab  # noqa: E402

_CFG = SimpleNamespace(intraday_min_reward_risk=1.0, backtest_commission_bps=0, backtest_slippage_bps=5)


def _result(signal="buy", advice="买入", score=72, trend="看多", plan=None, **dashboard):
    battle = {"trade_plan": plan if plan is not None else {"entry_low": 99, "entry_high": 100, "stop_loss": 95, "target_1": 112}}
    return AnalysisResult("AAA", "AAA", score, trend, advice, signal, model_used="m", success=True,
                          current_price=100.0, dashboard={"battle_plan": battle, **dashboard})


def _write_bars(root, times, prices, day=_DAY):
    df = pd.DataFrame(
        [dict(Open=o, High=h, Low=lo, Close=c, Volume=100) for o, h, lo, c in prices],
        index=pd.DatetimeIndex([day + " " + ts for ts in times], tz=_NY),
    )
    with patch.dict(os.environ, {"INTRADAY_BAR_ARCHIVE_DIR": root}):
        _archive_intraday_bars("NVDA", df, source="yfinance",
                               now_et=datetime.fromisoformat(day + "T17:00").replace(tzinfo=_NY))
    return bt.load_bars(root, date.fromisoformat(day), "NVDA")


def _outcome(ev, root):
    row = SimpleNamespace(**ledger.build_row(ev))
    return bt.backtest_events(bt.collect_events([row]), archive_dir=root, cost=0)[0]


def _buttons(events):
    return [e.get("buttons_mode") for e in events]


class _SentinelCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.cfg = SimpleNamespace(stock_list=["NVDA"], has_search_capability_enabled=lambda: False)
        self.record = patch.object(ledger, "record_sentinel_alerts").start()
        patch("src.analyzer.GeminiAnalyzer").start().return_value.is_available.return_value = False

    def tearDown(self) -> None:
        patch.stopall()
        self._tmp.cleanup()

    def lab(self, **kw):
        return _Lab(self.root, cfg=self.cfg, **kw)


class SentinelSecondReviewTest(_SentinelCase):
    def test_r1_held_risk_is_dispatched_before_watchlist_quotes(self) -> None:
        a = self.lab(held=True)
        order = []
        self.cfg.stock_list = ["AAPL", "NVDA"]

        def quote(sym):
            order.append("fetch:" + sym)
            return a.fetcher.get_us_extended_session.return_value if sym == "NVDA" else {}

        def send(msg):
            order.append("dispatch")
            return True

        a.fetcher.get_us_extended_session.side_effect = quote
        a.notifier.send.side_effect = send
        kinds = a.run(93)
        self.assertIn("hard_stop", kinds)
        self.assertEqual(order[:2], ["fetch:NVDA", "dispatch"])
        self.assertLess(order.index("dispatch"), order.index("fetch:AAPL"))

    def _guarded_watch(self):
        a = self.lab()
        r = _result()
        r.code = "NVDA"
        r.dashboard["battle_plan"]["intraday_watch"] = dict(
            breakout_buy=100, breakout_stop=98, breakout_target=108, hard_stop=95, take_profit_1=110
        )
        GeminiAnalyzer._apply_us_quant_anchor_guardrail(
            r, dict(anchor=56, anchor_score=56, quant_anchor_score=56, is_gap_and_fade=True, is_post_close=True),
            has_position=False,
        )
        apply_trade_plan_fallback(r, dict(ready=True, intraday_watch_rules=dict(
            playbook_mode="pullback_or_breakout", is_post_close=True, is_gap_and_fade=True, reference_close=99)))
        monday_evening = _T.replace(day=3, hour=17)

        class Monday(datetime):
            @classmethod
            def now(cls, tz=None):
                return monday_evening

        with patch.object(S, "get_config", return_value=self.cfg), patch.object(S, "datetime", Monday), \
             patch.object(S.time, "time", return_value=monday_evening.timestamp()):
            a.sentinel.register_analysis_watch("NVDA", "Nvidia", r, trading_day="2025-03-03")
        return a

    def test_r2_post_close_guard_reaches_the_next_session_watch(self) -> None:
        a = self._guarded_watch()
        # 下一交易日（周二）：VWAP 未知、仅触价 → 只观察，不给买入按钮
        a.run(100.5, 1, tail_bar_is_partial=True, last_completed_bar_close=99, regular_last_time_et="11:00",
              above_intraday_vwap=None, intraday_vwap=None)
        guard = a.watch().get("entry_guard")
        self.assertEqual((guard["kind"], guard["post_close"], guard["registered_day"]), ("gap_and_fade", True, "2025-03-03"))
        self.assertTrue(a.events)
        self.assertNotIn("entry_buy", _buttons(a.events))
        self.assertTrue(all(e["details"].get("actionable") is False for e in a.events))
        self.assertTrue(all(e["details"].get("entry_guard") == "gap_and_fade" for e in a.events))
        # 禁令只管下一交易日：第二个交易日起不再生效（不是新的全局买入限制）
        self.assertIsNotNone(S.IntradaySentinelService._entry_guard_active(a.watch(), "2025-03-04"))
        self.assertIsNone(S.IntradaySentinelService._entry_guard_active(a.watch(), "2025-03-05"))

    def test_r2_guard_lifts_when_vwap_and_closed_bar_confirm(self) -> None:
        a = self._guarded_watch()
        a.run(100.5, 1, tail_bar_is_partial=True, last_completed_bar_close=99, regular_last_time_et="11:00",
              above_intraday_vwap=None, intraday_vwap=None)
        a.run(101, 5, completed_regular_bars=19, last_completed_bar_close=100.8,
              above_intraday_vwap=True, intraday_vwap=100)
        self.assertIn("entry_buy", _buttons(a.events))

    def _stop_out_then_flat(self, **plan):
        a = self.lab(held=True, **plan)
        a.run(94)
        a.tracker.list_positions.return_value = {}
        a.tracker.get_position.return_value = {"has_position": False, "status": "flat"}
        return a

    def test_r3_high_re_breakout_after_stop_out_is_one_consistent_exception(self) -> None:
        a = self._stop_out_then_flat(breakout_buy=104, breakout_stop=102, breakout_target=112, take_profit_1=112)
        a.run(105, 10, completed_regular_bars=20, last_completed_bar_close=105)
        watch = a.watch()
        self.assertTrue(watch.get("stopped_out_today"))
        self.assertTrue(watch.get("reentry_exception"))
        # 规则提醒与诊断读同一个标记：放行时诊断也不再写“当日不再追入”
        self.assertIsNone(a.sentinel._entry_ban_reason(watch, False))
        buy = next(e for e in a.events if e.get("buttons_mode") == "entry_buy")
        self.assertTrue(buy["details"].get("reentry_after_stopout"))
        self.assertIn("止损", buy["message"])

    def test_r3_re_breakout_near_old_cost_stays_banned(self) -> None:
        a = self._stop_out_then_flat(breakout_buy=100.5, breakout_stop=99, breakout_target=110, take_profit_1=110)
        a.run(101, 10, completed_regular_bars=20, last_completed_bar_close=101)
        watch = a.watch()
        self.assertFalse(watch.get("reentry_exception"))
        self.assertEqual(a.sentinel._entry_ban_reason(watch, False), "今日已止损出场，当日不再追入")
        self.assertNotIn("entry_buy", _buttons(a.events))

    def test_r4_close_above_trigger_and_vwap_failure_are_stated_separately(self) -> None:
        a = self.lab(breakout_stop=98, breakout_target=108, take_profit_1=108)
        a.run(100.5, 1, tail_bar_is_partial=True, regular_last_time_et="11:00", last_completed_bar_close=99)
        a.run(101, 5, completed_regular_bars=19, last_completed_bar_close=100.8,
              above_intraday_vwap=False, intraday_vwap=102)
        msg = a.event("breakout_failed")["message"]
        self.assertIn("收线 $100.80 在触发位 $100.00 上方", msg)
        self.assertIn("VWAP $102.00 下方", msg)
        self.assertNotIn("跌回", msg)

    def test_r5_touch_bar_close_decides_and_later_close_is_a_re_breakout(self) -> None:
        a = self.lab(breakout_stop=98, breakout_target=108, take_profit_1=108)
        a.run(100.5, 1, tail_bar_is_partial=True, regular_last_time_et="11:00", last_completed_bar_close=99)
        times = pd.date_range(_T.replace(hour=9, minute=30), periods=20, freq="5min")
        bars = pd.DataFrame(
            [(99, 99.5, 98, 99, 100)] * 18 + [(99, 101, 98, 99, 100), (99, 102, 99, 101, 100)],
            columns=["Open", "High", "Low", "Close", "Volume"], index=times,
        )
        # 真实分钟解析器：11:00 那根（触价柱）收 99，错过一次轮询后 11:05 那根收 101
        snap = analyze_us_intraday_bars(bars, prev_regular_close=99, now_et=_T + timedelta(minutes=10))
        a.run(snap.pop("regular_price"), 10, **snap)
        ev = a.event("breakout_failed")
        self.assertNotIn("entry_buy", _buttons(a.events))
        self.assertEqual(ev["details"]["touch_bar"], "11:00")
        self.assertEqual(ev["details"]["touch_bar_close"], 99.0)
        self.assertTrue(ev["details"]["re_breakout_after_failed_touch"])
        self.assertIn("重新突破", ev["message"])

    def test_r6_low_inside_a_bar_straddling_the_last_check_is_uncertain(self) -> None:
        a = self.lab(held=True)
        a.run(100, 3, regular_low=94, regular_last_time_et="11:00", tail_bar_is_partial=True,
              completed_regular_bar_extremes=[["10:55", 99, 101, 100]])
        a.run(100, 5, regular_low=94, completed_regular_bars=19, last_completed_bar_low=94,
              completed_regular_bar_extremes=[["10:55", 99, 101, 100], ["11:00", 94, 101, 100]])
        ev = a.event("stop_touch")
        self.assertEqual(ev["details"].get("touch_timing"), "uncertain")
        self.assertIn("待核验", ev["message"])
        self.assertNotIn("两次检查之间", ev["message"])


class MinuteBacktestSecondReviewTest(_SentinelCase):
    def test_r7_r10_stop_touch_is_a_hypothetical_warning_and_gap_is_excluded(self) -> None:
        a = self.lab(held=True)
        a.run(94.5, 1, regular_last_time_et="11:00")
        ev = a.event("stop_touch")
        _write_bars(self.root, ["15:55"], [(100, 101, 90, 90)])
        out = _outcome(ev, self.root)
        self.assertEqual((out["role"], out["status"]), ("warning", "data_gap"))
        self.assertIsNone(out.get("loss_avoided_pct"))
        times = ["11:55"] + [(_T + timedelta(minutes=i)).strftime("%H:%M") for i in range(60, 300, 5)]
        a = self.lab(held=True)
        a.run(94.5, 51, regular_last_time_et="11:50")
        _write_bars(self.root, times, [(100, 101, 90, 90)] * 49)
        out = _outcome(a.event("stop_touch"), self.root)
        self.assertEqual((out["role"], out["status"]), ("warning", "hypothetical"))

    def test_r8_missing_bars_right_after_the_alert_are_a_gap_not_a_fill(self) -> None:
        a = self.lab(breakout_stop=98, breakout_target=108)
        a.run(101, 1, regular_last_time_et="11:00")
        _write_bars(self.root, ["11:00", "11:30"], [(101, 101, 101, 101), (100, 109, 100, 108)])
        out = _outcome(a.event("breakout_buy"), self.root)
        self.assertEqual(out["status"], "data_gap")
        self.assertIsNone(out.get("net_return_pct"))

    def test_r9_gap_through_stop_on_a_later_bar_exits_at_the_open(self) -> None:
        a = self.lab(breakout_stop=98, breakout_target=108)
        a.run(101, 1, regular_last_time_et="11:00")
        _write_bars(self.root, ["11:05", "11:10"], [(101, 101, 100, 101), (95, 109, 94, 100)])
        out = _outcome(a.event("breakout_buy"), self.root)
        self.assertEqual((out["status"], out["exit_reason"], out["net_return_pct"]), ("filled", "stop", -5.941))
        self.assertFalse(out.get("ambiguous"))

    def test_strategy_choices_keep_their_own_control_groups(self) -> None:
        """R5 re-breakout (not bought) is scored as a hypothetical entry; guard / re-entry entries are split out."""
        a = self.lab(breakout_stop=98, breakout_target=108, take_profit_1=108)
        a.run(100.5, 1, tail_bar_is_partial=True, regular_last_time_et="11:00", last_completed_bar_close=99)
        times = pd.date_range(_T.replace(hour=9, minute=30), periods=20, freq="5min")
        bars = pd.DataFrame(
            [(99, 99.5, 98, 99, 100)] * 18 + [(99, 101, 98, 99, 100), (99, 102, 99, 101, 100)],
            columns=["Open", "High", "Low", "Close", "Volume"], index=times,
        )
        snap = analyze_us_intraday_bars(bars, prev_regular_close=99, now_et=_T + timedelta(minutes=10))
        a.run(snap.pop("regular_price"), 10, **snap)
        failed = a.event("breakout_failed")
        later = [f"{h:02d}:{m:02d}" for h in range(11, 16) for m in range(0, 60, 5) if (h, m) >= (11, 10)]
        _write_bars(self.root, later, [(101, 101.5, 97.5, 98)] + [(98, 98.5, 97.5, 98)] * (len(later) - 1))
        out = _outcome(failed, self.root)
        self.assertEqual((out["role"], out["status"], out["re_breakout"]), ("observe", "hypothetical", True))
        self.assertEqual(out["exit_reason"], "stop")
        base = dict(symbol="NVDA", delivered=True, attempts=1, status="filled", net_return_pct=1.0,
                    kind="breakout_buy", confirmation="close", role="executed")
        summary = bt.summarize([out, base, dict(base, entry_guard="gap_and_fade"), dict(base, reentry_after_stopout=True)])
        for label in ("breakout_failed/re_breakout/observe", "breakout_buy/close/executed",
                      "breakout_buy/close/guard/executed", "breakout_buy/close/reentry/executed"):
            self.assertEqual(summary[label]["events"], 1, label)

    def test_entry_gap_boundary_allows_one_bar_of_slack(self) -> None:
        day = _T.replace(hour=11, minute=0)

        def bar(minute, o=100.0):
            return bt.Bar(day.replace(minute=minute), o, o + 1, o - 1, o)

        on_boundary = bt.evaluate_entry([bar(5), bar(10)], alert_at=day, stop=90, target=120, trigger=None, cost=0)
        self.assertNotEqual(on_boundary["status"], "data_gap")
        one_late = bt.evaluate_entry([bar(5), bar(10)], alert_at=day.replace(second=30), stop=90, target=120,
                                     trigger=None, cost=0)
        self.assertNotEqual(one_late["status"], "data_gap")
        missing = bt.evaluate_entry([bar(10), bar(15)], alert_at=day.replace(minute=1), stop=90, target=120,
                                    trigger=None, cost=0)
        self.assertEqual((missing["status"], missing["expected_entry"]), ("data_gap", "11:05"))

    def test_full_quote_chain_from_bars_to_backtest(self) -> None:
        """Real 5m bars → intraday parser → sentinel alert → ledger row → archive → backtest."""
        a = self.lab(breakout_stop=98, breakout_target=108, take_profit_1=108)
        start = _T.replace(hour=9, minute=30)
        rows = [(99, 99.5, 98.5, 99, 100)] * 18 + [(99.5, 101, 99.5, 100.8, 300)]
        bars = pd.DataFrame(rows, columns=["Open", "High", "Low", "Close", "Volume"],
                            index=pd.date_range(start, periods=len(rows), freq="5min"))
        snap = analyze_us_intraday_bars(bars, prev_regular_close=99, now_et=_T + timedelta(minutes=6))
        self.assertEqual((snap["last_completed_bar_close"], snap["above_intraday_vwap"]), (100.8, True))
        # 同刻量比由取数层用历史分时量另算（这里没有历史日），按取数层的输出补上
        snap["intraday_rvol"] = 2.0
        price = snap.pop("regular_price")
        a.run(price, 6, **snap)
        buy = next(e for e in a.events if e.get("buttons_mode") == "entry_buy")
        self.assertEqual(buy["details"].get("confirmation"), "close")
        later = [(f"{h:02d}:{m:02d}") for h in range(11, 16) for m in range(0, 60, 5) if (h, m) >= (11, 10)]
        prices = [(101.0, 102.0, 100.5, 101.5)] + [(102.0, 108.5, 101.5, 108.0)] + [(108, 109, 107, 108)] * (len(later) - 2)
        _write_bars(self.root, later, prices)
        out = _outcome(buy, self.root)
        # 11:06 送达 → 第一根应有的K线 11:10 开盘 101 成交；11:15 那根最高 108.5 触及目标 108
        self.assertEqual((out["status"], out["entry_time"], out["exit_reason"]), ("filled", "11:10", "target"))
        self.assertAlmostEqual(out["net_return_pct"], round((108 / 101 - 1) * 100, 3))


class DecisionSecondReviewTest(unittest.TestCase):
    def test_r16_holding_guard_from_the_plan_merge_blocks_add(self) -> None:
        r = _result()
        r.code = "NVDA"
        apply_trade_plan_fallback(r, dict(ready=True, intraday_watch_rules=dict(
            has_position=True, hard_stop=102, avg_cost=100, take_profit_1=112)))
        rec = de.evaluate_decision(r, {"position_context": {"status": "long", "avg_cost": 100}},
                                   has_position=True, config=_CFG)
        self.assertEqual((rec["action"], rec["stop"], rec["stop_source"]), ("exit", 102.0, "holding_guard"))

    def test_r16_live_protection_line_from_position_context_and_replay(self) -> None:
        ctx = {"position_context": {"status": "long", "avg_cost": 90, "trailing_stop": 102}}
        rec = de.evaluate_decision(_result(), ctx, has_position=True, config=_CFG)
        self.assertEqual((rec["action"], rec["stop_source"], rec["protection_line"]), ("exit", "protection_line", 102.0))
        # 离线重放：快照里没有持仓上下文时读当时记录的保护线，而不是今天的
        stored = _result(decision_v2={"protection_line": 102.0})
        replay = de.evaluate_decision(stored, {"position_context": {"status": "long"}}, config=_CFG)
        self.assertEqual(replay["action"], "exit")

    def test_r16_lower_protection_line_does_not_block_a_valid_add(self) -> None:
        ctx = {"position_context": {"status": "long", "avg_cost": 90, "trailing_stop": 98}}
        rec = de.evaluate_decision(_result(), ctx, has_position=True, config=_CFG)
        self.assertEqual((rec["action"], rec["stop"]), ("add", 98.0))
        flat = de.evaluate_decision(_result(), {"position_context": {"status": "flat", "trailing_stop": 102}},
                                    config=_CFG)
        self.assertEqual((flat["action"], flat["stop"]), ("buy", 95.0))

    def test_r16_pipeline_v2_reads_the_sentinel_line_in_the_snapshot(self) -> None:
        from src.core.pipeline import StockAnalysisPipeline

        pipe = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
        pipe.config = SimpleNamespace(decision_engine="v2", intraday_min_reward_risk=1.0, analysis_prompt_version="v1")
        snapshot = {"enhanced_context": {"position_context": {"status": "long", "has_position": True,
                                                              "avg_cost": 90, "trailing_stop": 102}}}
        out = pipe._apply_decision_layer(_result(), stock_name="AAA", code="AAA", context_snapshot=snapshot)
        self.assertEqual(out.decision_type, "sell")
        self.assertEqual(out.dashboard["decision_v2"]["stop_source"], "protection_line")


class ReportTextSecondReviewTest(unittest.TestCase):
    _ORIGINAL = {"has_position": "继续加仓", "no_position": "立即买入"}

    def _apply(self, price, has_pos, engine="v2"):
        r = _result(core_conclusion=dict(one_sentence="现价买入", signal_type="买入信号",
                                         position_advice=dict(self._ORIGINAL)))
        r.dashboard["battle_plan"]["trade_plan"]["buy_trigger"] = "现价直接买入"
        r.dashboard["battle_plan"]["position_strategy"] = {"suggested_position": "半仓", "entry_plan": "现价买入"}
        r.dashboard["battle_plan"]["intraday_watch"] = {"playbook_mode": "pullback_or_breakout"}
        r.analysis_summary = "技术面强势，现价买入"
        r.buy_reason = "放量突破，现价买入"
        r.current_price = price
        rec = de.evaluate_decision(r, {}, has_position=has_pos, config=_CFG)
        return rec, de.apply_decision(r, rec, has_position=has_pos)

    def _rendered(self, result):
        from src.notification import NotificationService

        return NotificationService().generate_single_stock_report(result)

    def test_r14_stop_exit_report_body_has_no_buy_instruction(self) -> None:
        rec, ap = self._apply(93, True)
        self.assertEqual(rec["action"], "exit")
        text = self._rendered(ap)
        for phrase in ("继续加仓", "立即买入", "现价买入", "现价直接买入"):
            self.assertNotIn(phrase, text)
        self.assertIn("持仓者**: 现价已跌破有效止损 95.00，保护优先：按计划止损离场", text)
        self.assertIn("空仓者**: 暂不参与", text)
        self.assertIn("当前不建议买入或加仓", text)
        original = ap.dashboard["decision_v2"]["original"]
        self.assertEqual(original["position_advice"], self._ORIGINAL)
        self.assertEqual(original["analysis_summary"], "技术面强势，现价买入")
        self.assertEqual(original["buy_trigger"], "现价直接买入")
        self.assertEqual(ap.dashboard["battle_plan"]["intraday_watch"]["playbook_mode"], "trim_or_exit")

    def test_r14_wait_report_body_tells_flat_users_not_to_chase(self) -> None:
        rec, ap = self._apply(103, False)
        self.assertEqual(rec["action"], "wait")
        text = self._rendered(ap)
        for phrase in ("继续加仓", "立即买入", "现价买入", "现价直接买入"):
            self.assertNotIn(phrase, text)
        self.assertIn("空仓者**: 暂不买入：等待回踩计划入场区或突破位收线确认后再考虑，不追高", text)
        self.assertIn("持仓者**: 继续持有，不加仓", text)
        self.assertIn("回踩 99.00–100.00 企稳", text)
        strategy = ap.dashboard["battle_plan"]["position_strategy"]
        self.assertNotIn("现价买入", strategy["entry_plan"])
        # 观望不改盯盘模式：回踩与收线确认的盘中提醒照常（不新增买入限制）
        self.assertEqual(ap.dashboard["battle_plan"]["intraday_watch"]["playbook_mode"], "pullback_or_breakout")

    def test_r14_unchanged_action_keeps_model_texts(self) -> None:
        rec, ap = self._apply(100, False)
        self.assertEqual(rec["action"], "buy")
        self.assertEqual(ap.dashboard["core_conclusion"]["position_advice"], self._ORIGINAL)
        self.assertEqual(ap.analysis_summary, "技术面强势，现价买入")

    def test_r14_legacy_mode_records_shadow_without_touching_texts(self) -> None:
        from src.core.pipeline import StockAnalysisPipeline

        pipe = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
        pipe.config = SimpleNamespace(decision_engine="legacy", intraday_min_reward_risk=1.0, analysis_prompt_version="v1")
        r = _result(core_conclusion=dict(one_sentence="现价买入", position_advice=dict(self._ORIGINAL)))
        r.current_price = 103
        out = pipe._apply_decision_layer(r, stock_name="AAA", code="AAA",
                                         context_snapshot={"position_context": {"status": "flat"}})
        self.assertEqual(out.decision_type, "buy")
        self.assertEqual(out.dashboard["decision_v2"]["action"], "wait")
        self.assertEqual(out.dashboard["core_conclusion"]["position_advice"], self._ORIGINAL)


class TradePlanSecondReviewTest(unittest.TestCase):
    def test_r17_reward_risk_uses_the_final_levels(self) -> None:
        r = _result(plan=dict(entry_low=100, entry_high=102, stop_loss=95, target_1=110))
        r.dashboard["battle_plan"]["intraday_watch"] = dict(pullback_buy_low=100, pullback_buy_high=102)
        apply_trade_plan_fallback(r, dict(ready=True, atr=2, intraday_watch_rules=dict(
            is_post_close=True, reference_close=100, pullback_buy_low=97, pullback_buy_high=99,
            hard_stop=95, take_profit_1=110)))
        plan = r.dashboard["battle_plan"]["trade_plan"]
        self.assertEqual((plan["entry_low"], plan["entry_high"]), (97.0, 99.0))
        self.assertEqual(plan["risk_reward"], 4.0)
        self.assertFalse(plan.get("plan_invalid"))


class ExperimentSecondReviewTest(unittest.TestCase):
    def _rows(self):
        buy = _result().to_dict()
        return buy, [
            dict(id=1, analysis_date=_DAY, payload=buy,
                 snapshot={"enhanced_context": {"position_context": {"status": "flat"}}}, stock_return_pct=10),
            dict(id=2, analysis_date=_DAY, payload=buy, snapshot={}, stock_return_pct=-10),
        ]

    def test_r12_unknown_position_is_routed_out_before_buy_scoring(self) -> None:
        _, rows = self._rows()
        arm = ex.run_experiment(rows, config=_CFG)["arms"]["A"]
        self.assertEqual((arm["buy_count"], arm["unknown_position_count"]), (1, 1))
        self.assertEqual(arm["buy_success_rate_pct"], 100.0)
        self.assertAlmostEqual(arm["expectancy_per_buy_pct"], 9.9)

    def test_r13_risk_check_counts_as_data_insufficient_not_a_wrong_hold(self) -> None:
        raw = _result()
        raw.current_price = 93
        raw.parse_mode = "text_fallback"
        row = dict(id=1, analysis_date=_DAY, payload=raw.to_dict(),
                   snapshot={"enhanced_context": {"position_context": {"status": "long"}}}, stock_return_pct=-15)
        self.assertEqual(ex.arm_actions(row["payload"], row["snapshot"], config=_CFG)["C"], "risk_check")
        arm = ex.run_experiment([row], config=_CFG)["arms"]["C"]
        self.assertEqual(arm["data_insufficient_rate_pct"], 100.0)
        self.assertEqual(arm.get("held_hold_count"), 0)
        self.assertEqual(arm.get("risk_check_count"), 1)

    def test_r15_failed_regeneration_is_retried_and_audited(self) -> None:
        buy, rows = self._rows()
        calls = []

        def regen(ctx, news):
            calls.append(1)
            return {"success": False, "error_message": "rate limited"} if len(calls) == 1 else buy

        with tempfile.TemporaryDirectory() as cache:
            first = ex.regenerate_with_prompt_v2(rows[:1], cache_dir=cache, analyze=regen, limit=1)
            self.assertIs(first[1].get("success"), False)
            second = ex.regenerate_with_prompt_v2(rows[:1], cache_dir=cache, analyze=regen, limit=1)
            self.assertEqual(len(calls), 2)
            self.assertIsNot(second[1].get("success"), False)
            with open(os.path.join(cache, "1.json"), encoding="utf-8") as handle:
                record = json.load(handle)
            self.assertEqual([a["issue"] for a in record["failed_attempts"]] and len(record["failed_attempts"]), 1)
            self.assertIn("rate limited", record["failed_attempts"][0]["error"])
            self.assertEqual(record["regenerated_model"], "m")
            third = ex.regenerate_with_prompt_v2(rows[:1], cache_dir=cache, analyze=regen, limit=1)
            self.assertEqual(len(calls), 2, "valid cached result must be reused, not regenerated")
            self.assertEqual(third[1].get("decision_type"), buy.get("decision_type"))


class CrossAccountSellSecondReviewTest(_SentinelCase):
    def test_r11_half_sell_across_accounts_is_all_or_nothing(self) -> None:
        """A real SQLite failure on the second account rolls back the first (no patched writer)."""
        from sqlalchemy import text

        from bot.platforms.telegram_poller import TelegramBotPoller
        from src.repositories.portfolio_repo import PortfolioRepository
        from src.services.portfolio_service import PortfolioService
        from src.services.position_tracker_service import PositionTrackerService
        from src.storage import DatabaseManager, PortfolioTrade

        DatabaseManager.reset_instance()  # 单例：不复用其他用例留下的连接
        db = DatabaseManager(db_url="sqlite:///" + str(Path(self.root) / "sell.db"))
        try:
            with patch.object(DatabaseManager, "get_instance", return_value=db), \
                 patch.object(S, "get_market_today", return_value=_T.date()), \
                 patch.object(S, "get_config", return_value=self.cfg):
                ps = PortfolioService(repo=PortfolioRepository(db_manager=db))
                tracker = PositionTrackerService(portfolio_service=ps)
                accounts = []
                for n in (2, 8):
                    acc = ps.create_account(name=f"acc{n}", broker=None, market="us", base_currency="USD")
                    ps.record_trade(account_id=acc["id"], symbol="NVDA", side="buy", price=100, quantity=n,
                                    trade_date=_T.date())
                    accounts.append(acc["id"])
                a = self.lab(held=True)
                a.run(93)
                cb = a.event("hard_stop")["inline_keyboard"][0][1]["callback_data"]
                self.assertIn("half", cb)
                poller = TelegramBotPoller(config=self.cfg, position_tracker=tracker, sentinel=a.sentinel)
                qty = lambda: tracker.get_position("NVDA")["quantity"]  # noqa: E731
                table = PortfolioTrade.__tablename__
                with db._engine.begin() as conn:
                    conn.execute(text(
                        f"CREATE TRIGGER fail_second BEFORE INSERT ON {table} "
                        f"WHEN NEW.account_id = {int(accounts[1])} AND NEW.side = 'sell' "
                        "BEGIN SELECT RAISE(ABORT, 'simulated second-account failure'); END;"
                    ))
                first = poller.handle_callback("local", cb)[0]
                self.assertIn("失败", first)
                self.assertEqual(qty(), 10.0, "first account must be rolled back")
                with db._engine.begin() as conn:
                    conn.execute(text("DROP TRIGGER fail_second"))
                second = poller.handle_callback("local", cb)[0]
                self.assertIn("已记入减仓", second)
                self.assertEqual(qty(), 5.0)
                third = poller.handle_callback("local", cb)[0]
                self.assertIn("已登记过", third)
                self.assertEqual(qty(), 5.0)
        finally:
            DatabaseManager.reset_instance()


if __name__ == "__main__":
    unittest.main()
