# -*- coding: utf-8 -*-
"""Asserting regressions for the 2026-12-29 third independent review (T1–T11).

Every failing case is paired with the neighbouring positive case that must keep
working (normal close confirmation, high re-breakout exception, cross-account
transaction, same-epoch protection line). Synthetic inputs only; no network, no
production database, no real notification. The reviewer's original output is in
``.claude/reviews/2026-12-29-third-check-output.txt``.
"""

import os
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from tests.litellm_stub import ensure_litellm_stub

ensure_litellm_stub()

from src.analyzer import normalize_analysis_result_signals  # noqa: E402
from src.core import decision_engine as de  # noqa: E402
from src.core.us_intraday_metrics import analyze_us_intraday_bars  # noqa: E402
from src.services import intraday_signal_backtest as bt  # noqa: E402
from src.services import intraday_sentinel_service as S  # noqa: E402
from src.services import signal_ledger_service as ledger  # noqa: E402
from tests.test_accuracy_stage1_regressions import _DAY, _T  # noqa: E402
from tests import test_second_review_regressions as _second  # noqa: E402
# 只导入函数与无用例的基类；第二轮的测试类通过模块引用，避免在本文件被重复收集
from tests.test_second_review_regressions import (  # noqa: E402
    _CFG,
    _outcome,
    _result,
    _SentinelCase,
    _write_bars,
)


def _buys(events):
    return [e["kind"] for e in events if e.get("buttons_mode") == "entry_buy"]


def _groups(ev, root):
    return [k for k in bt.summarize([_outcome(ev, root)]) if not k.startswith("_")]


def _touch(a, **kw):
    return a.run(100.5, 1, tail_bar_is_partial=True, regular_last_time_et="11:00", last_completed_bar_close=99, **kw)


def _snap_from_bars(rows, times, now):
    df = pd.DataFrame(rows, columns=["Open", "High", "Low", "Close", "Volume"], index=times)
    snap = analyze_us_intraday_bars(df, prev_regular_close=99, now_et=now)
    snap["intraday_rvol"] = 2  # 同刻量比由取数层另算
    return snap


class _Helpers(_SentinelCase):
    _guarded_watch = _second.SentinelSecondReviewTest._guarded_watch
    _stop_out_then_flat = _second.SentinelSecondReviewTest._stop_out_then_flat


class EntryAlertTest(_Helpers):
    def test_t1_observe_only_message_has_no_entry_or_sizing_instruction(self) -> None:
        a = self._guarded_watch()
        _touch(a, return_15m_pct=3.5)
        ev = a.event("breakout_buy")
        self.assertEqual(ev["buttons_mode"], "observe_only")
        self.assertIn("15 分钟急拉 +3.50%", ev["message"])
        for phrase in ("分批介入", "建议仓位", "一键记入持仓"):
            self.assertNotIn(phrase, ev["message"])
        self.assertIn("当前只观察", ev["message"])

    def test_t1_actionable_touch_keeps_its_entry_guidance(self) -> None:
        a = self.lab(breakout_stop=98, breakout_target=108)
        _touch(a, return_15m_pct=3.5)
        ev = a.event("breakout_buy")
        self.assertEqual(ev["buttons_mode"], "entry_buy")
        self.assertIn("分批介入", ev["message"])

    def test_t2_missing_touch_bar_is_unverified_not_confirmed(self) -> None:
        a = self._guarded_watch()
        _touch(a)
        rows = [(99, 99.5, 98.5, 99, 100)] * 18 + [(99, 102, 99, 101, 200)]
        times = list(pd.date_range(_T.replace(hour=9, minute=30), periods=18, freq="5min")) + [_T + timedelta(minutes=5)]
        snap = _snap_from_bars(rows, times, _T + timedelta(minutes=10))
        a.run(snap.pop("regular_price"), 10, **snap)
        self.assertEqual(_buys(a.events), [])
        ev = a.event("breakout_failed")
        self.assertIsNone(ev["details"]["touch_bar_close"])
        self.assertFalse(ev["details"]["touch_bar_verified"])
        self.assertTrue(ev["details"]["re_breakout_after_failed_touch"])
        self.assertIn("待核验", ev["message"])

    def test_t2_present_touch_bar_closing_above_still_confirms(self) -> None:
        a = self._guarded_watch()
        _touch(a)
        rows = [(99, 99.5, 98.5, 99, 100)] * 18 + [(99, 101, 99, 100.8, 200)]
        times = pd.date_range(_T.replace(hour=9, minute=30), periods=19, freq="5min")
        snap = _snap_from_bars(rows, times, _T + timedelta(minutes=6))
        self.assertTrue(snap["above_intraday_vwap"])
        a.run(snap.pop("regular_price"), 6, **snap)
        ev = a.event("breakout_confirm")
        self.assertEqual(ev["buttons_mode"], "entry_buy")
        self.assertEqual((ev["details"]["touch_bar_close"], ev["details"]["touch_bar_verified"]), (100.8, True))

    def test_t2_without_per_bar_rows_a_skipped_bar_is_unverified(self) -> None:
        a = self.lab(breakout_stop=98, breakout_target=108)
        _touch(a)
        a.run(101, 10, completed_regular_bars=20, last_completed_bar_close=101)
        self.assertEqual(_buys(a.events), [])
        self.assertFalse(a.event("breakout_failed")["details"]["touch_bar_verified"])

    def _stopped_out(self):
        a = self._stop_out_then_flat(breakout_buy=104, breakout_stop=102, breakout_target=112, take_profit_1=112)
        with patch.object(S, "get_config", return_value=self.cfg):
            a.sentinel.on_position_changed(
                "NVDA", dict(status="flat", has_position=False, prev_avg_cost=100, filled_price=94, realized_pnl_pct=-6),
                trading_day=_DAY,
            )
        a.run(97, 5, completed_regular_bars=19, last_completed_bar_close=97)
        self.assertTrue(a.watch()["reentry_exception"])
        ref = a.watch()["stopout_ref"]
        self.assertEqual((ref["cost"], ref["exit_price"]), (100.0, 94.0))
        return a

    def _reanalyse(self, a, level):
        r = _result()
        r.code = "NVDA"
        r.dashboard["battle_plan"]["intraday_watch"] = dict(
            breakout_buy=level, breakout_stop=level - 2, breakout_target=level + 12, hard_stop=95, take_profit_1=level + 12
        )
        with patch.object(S, "get_config", return_value=self.cfg):
            return a.sentinel.register_analysis_watch("NVDA", "Nvidia", r, trading_day=_DAY)

    def test_t3_reanalysis_with_a_low_level_loses_the_exception(self) -> None:
        a = self._stopped_out()
        entry = self._reanalyse(a, 100)
        self.assertFalse(entry["reentry_exception"])
        a.run(100.5, 10, completed_regular_bars=20, last_completed_bar_close=100.5)
        self.assertEqual(_buys(a.events), [])
        self.assertEqual(a.sentinel._entry_ban_reason(a.watch(), False), "今日已止损出场，当日不再追入")

    def test_t3_reanalysis_with_a_high_level_keeps_the_exception(self) -> None:
        a = self._stopped_out()
        entry = self._reanalyse(a, 105)
        self.assertTrue(entry["reentry_exception"])
        a.run(105.5, 10, completed_regular_bars=20, last_completed_bar_close=105.5)
        self.assertEqual(_buys(a.events), ["breakout_buy"])
        self.assertIn("例外规则", a.event("breakout_buy")["message"])


class CohortAndTimingTest(_Helpers):
    def test_t4_touch_and_confirm_of_one_reentry_share_the_cohort(self) -> None:
        a = self._stop_out_then_flat(breakout_buy=104, breakout_stop=102, breakout_target=112, take_profit_1=112)
        a.run(104.5, 6, tail_bar_is_partial=True, regular_last_time_et="11:05", last_completed_bar_close=103,
              completed_regular_bars=19)
        first = _groups(a.event("breakout_buy"), self.root)
        a.run(105, 10, completed_regular_bars=20, last_completed_bar_close=105,
              completed_regular_bar_extremes=[["11:05", 103, 106, 105]])
        second = _groups(a.event("breakout_confirm"), self.root)
        self.assertEqual(first, ["breakout_buy/touch/reentry/executed"])
        self.assertEqual(second, ["breakout_confirm/close/reentry/executed"])

    def test_t5_pullback_under_an_active_guard_is_tagged(self) -> None:
        a = self.lab(breakout_buy=110, pullback_buy_low=99, pullback_buy_high=100, hard_stop=95, take_profit_1=110)
        r = _result(signal="hold", advice="观望", score=54, trend="震荡",
                    entry_guard={"kind": "thin_pm_gap", "lift_condition": "开盘后放量站稳盘前高点或日内VWAP"})
        r.code = "NVDA"
        r.dashboard["battle_plan"]["intraday_watch"] = dict(
            breakout_buy=110, pullback_buy_low=99, pullback_buy_high=100, hard_stop=95, take_profit_1=110)
        with patch.object(S, "get_config", return_value=self.cfg):
            a.sentinel.register_analysis_watch("NVDA", "Nvidia", r, trading_day=_DAY)
        a.run(100, 5, last_completed_bar_close=100, last_completed_bar_low=99.5, regular_low=99.5)
        ev = a.event("pullback_buy")
        self.assertEqual(ev["details"]["entry_guard"], "thin_pm_gap")
        self.assertEqual(_groups(ev, self.root), ["pullback_buy/close/guard/executed"])

    def test_t5_plain_pullback_has_no_cohort_tag(self) -> None:
        a = self.lab(breakout_buy=110, pullback_buy_low=99, pullback_buy_high=100, hard_stop=95, take_profit_1=110)
        a.run(100, 5, last_completed_bar_close=100, last_completed_bar_low=99.5, regular_low=99.5)
        ev = a.event("pullback_buy")
        self.assertEqual((ev["details"]["entry_guard"], ev["details"]["reentry_after_stopout"]), (None, False))
        self.assertEqual(_groups(ev, self.root), ["pullback_buy/close/executed"])

    def _slow_round(self, a):
        """Held group takes 12 s and crosses the 11:05 boundary before the watchlist quote is read."""
        a.tracker.list_positions.return_value = {"AAPL": {"avg_cost": 100, "quantity": 1}}
        now = _T.replace(minute=4, second=58)
        clock = [now.timestamp()]

        def quote(sym):
            if sym == "AAPL":
                clock[0] += 12
                return {}
            return dict(status="ok", session_date=_DAY, has_regular=True, regular_price=102, regular_high=102,
                        regular_last_time_et="11:05", minutes_since_open=95, completed_regular_bars=19,
                        intraday_rvol=2, last_bar_is_green=True, above_intraday_vwap=True, intraday_vwap=101,
                        tail_bar_is_partial=True, last_completed_bar_close=99)

        a.fetcher.get_us_extended_session.side_effect = quote
        self.record.reset_mock()
        with patch.object(S, "get_config", return_value=self.cfg), \
             patch.object(S.time, "time", side_effect=lambda: clock[0]):
            a.sentinel.check_once(now_et=now)
        return next(e for call in self.record.call_args_list for e in call.args[0] if e.get("record_only"))

    def test_t7_candidate_is_stamped_and_scored_at_the_decision_time(self) -> None:
        self.cfg.stock_list = ["AAPL", "NVDA"]
        a = self.lab(breakout_stop=98, breakout_target=104)
        ev = self._slow_round(a)
        self.assertEqual(ev["ledger_triggered_at"].strftime("%H:%M:%S"), "11:05:10")
        self.assertEqual(ev["details"]["round_started_et"], "2025-03-04T11:04:58-05:00")
        self.assertEqual((ev["details"]["timing_basis"], ev["details"]["quote_age_min"]), ("decision", 0))
        _write_bars(self.root, ["11:05", "11:10"], [(102, 104, 101, 103), (103, 103, 97, 98)])
        out = _outcome(ev, self.root)
        self.assertEqual((out["entry_time"], out["exit_reason"], out["net_return_pct"]), ("11:10", "stop", -4.854))
        self.assertEqual((out["timing_basis"], out["timing_uncertain"]), ("decision", False))

    def test_t7_old_rows_are_bounded_by_quote_time_and_flagged(self) -> None:
        self.cfg.stock_list = ["AAPL", "NVDA"]
        a = self.lab(breakout_stop=98, breakout_target=104)
        ev = self._slow_round(a)
        # 旧记录：轮次开始时刻、没有判断时刻标记
        ev["ledger_triggered_at"] = _T.replace(minute=4, second=58)
        for key in ("timing_basis", "decided_et", "round_started_et"):
            ev["details"].pop(key, None)
        _write_bars(self.root, ["11:05", "11:10"], [(102, 104, 101, 103), (103, 103, 97, 98)])
        out = _outcome(ev, self.root)
        self.assertEqual(out["entry_time"], "11:10", "the 11:05 quote cannot have been acted on at the 11:05 open")
        self.assertEqual((out["timing_basis"], out["timing_uncertain"]), ("round_start+quote_bound", True))
        self.assertEqual(out["confirmation"], "touch")
        self.assertEqual(bt.summarize([out])["breakout_buy/touch/candidate"]["timing_uncertain"], 1)

    def test_t7_dispatched_alert_keeps_send_latency_without_double_counting(self) -> None:
        a = self.lab(breakout_stop=98, breakout_target=108)
        a.run(101, 1, regular_last_time_et="11:00")
        ev = dict(a.event("breakout_buy"), dispatched_at_ts=(_T + timedelta(minutes=1, seconds=30)).timestamp())
        row = SimpleNamespace(**ledger.build_row(ev))
        self.assertAlmostEqual(json_details(row)["dispatch_latency_s"], 30.0)
        alert, basis, uncertain = bt._alert_timing(row, json_details(row))
        self.assertEqual((alert.strftime("%H:%M:%S"), basis, uncertain), ("11:01:30", "dispatch", False))

    def test_t6_peak_from_a_bar_straddling_the_last_check_is_marked_uncertain(self) -> None:
        a = self.lab(held=True, hard_stop=95, take_profit_1=130)
        a.run(105, 3, regular_high=116, regular_low=104, regular_last_time_et="11:00", tail_bar_is_partial=True,
              completed_regular_bar_extremes=[["10:55", 104, 105, 105]])
        a.run(105, 5, regular_high=116, regular_low=104, completed_regular_bars=19,
              completed_regular_bar_extremes=[["10:55", 104, 105, 105], ["11:00", 104, 116, 105]])
        ev = a.event("trailing_stop_up")
        # 算法不变（保护线仍按 116 上移），只如实标注时间待核验并保存证据
        self.assertEqual(a.watch()["hard_stop"], 104.16)
        self.assertEqual((ev["details"]["peak_timing"], ev["details"]["peak_bar"]), ("uncertain", "11:00"))
        self.assertIn("待核验", ev["message"])
        trail = a.sentinel._load_state(_DAY)["position_trails"]["NVDA"]
        self.assertEqual(trail["peak_timing"]["prev_seen_high"], 116.0)

    def test_t6_new_high_above_the_last_seen_high_is_not_flagged(self) -> None:
        a = self.lab(held=True, hard_stop=95, take_profit_1=130)
        a.run(105, 3, regular_high=106, regular_low=104, regular_last_time_et="11:00", tail_bar_is_partial=True,
              completed_regular_bar_extremes=[["10:55", 104, 105, 105]])
        a.run(105, 5, regular_high=116, regular_low=104, completed_regular_bars=19,
              completed_regular_bar_extremes=[["10:55", 104, 105, 105], ["11:00", 104, 116, 105]])
        self.assertNotIn("peak_timing", a.event("trailing_stop_up")["details"])


def json_details(row):
    import json

    return json.loads(row.details_json or "{}")


class PositionLifecycleTest(_Helpers):
    def tearDown(self) -> None:
        from src.storage import DatabaseManager

        DatabaseManager.reset_instance()  # 先释放 SQLite 文件，再删临时目录（Windows 文件锁）
        super().tearDown()

    def _db(self, name):
        from src.repositories.portfolio_repo import PortfolioRepository
        from src.services.portfolio_service import PortfolioService
        from src.services.position_tracker_service import PositionTrackerService
        from src.storage import DatabaseManager

        DatabaseManager.reset_instance()
        db = DatabaseManager(db_url="sqlite:///" + str(Path(self.root) / name))
        portfolio = PortfolioService(repo=PortfolioRepository(db_manager=db))
        return db, portfolio, PositionTrackerService(portfolio_service=portfolio)

    def _pipe(self, db):
        from src.core.pipeline import StockAnalysisPipeline

        pipe = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
        pipe.db = db
        pipe.config = SimpleNamespace(decision_engine="v2", analysis_prompt_version="v1", intraday_min_reward_risk=1.0)
        return pipe

    def _lifecycle(self, reopen: bool):
        db, portfolio, tracker = self._db("epoch.db")
        acc = portfolio.create_account(name="life", broker=None, market="us", base_currency="USD")

        def trade(side, price):
            portfolio.record_trade(account_id=acc["id"], symbol="NVDA", side=side, price=price, quantity=1,
                                   trade_date=_T.date())

        trade("buy", 100)
        a = self.lab(held=True, hard_stop=95, take_profit_1=130)
        a.tracker.get_position.side_effect = tracker.get_position
        a.tracker.list_positions.side_effect = tracker.list_positions
        a.run(115)
        raised = a.watch()["hard_stop"]
        if reopen:
            trade("sell", 115)
            trade("buy", 100)
        with patch.object(S, "get_intraday_sentinel", return_value=a.sentinel), \
             patch.object(S, "get_market_today", return_value=_T.date()):
            pos = self._pipe(db)._resolve_position_context("NVDA", current_price=100)
        return a, raised, pos, db

    def test_t8_closed_and_reopened_position_does_not_inherit_the_old_line(self) -> None:
        a, raised, pos, db = self._lifecycle(reopen=True)
        self.assertGreater(raised, 110)
        self.assertEqual(pos["trailing_stop"], 96.25)
        r = _result()
        r.code = "NVDA"
        out = self._pipe(db)._apply_decision_layer(
            r, stock_name="Nvidia", code="NVDA", context_snapshot={"enhanced_context": {"position_context": pos}})
        self.assertNotEqual(out.dashboard["decision_v2"]["action"], "exit")
        a.run(100, 5)
        self.assertEqual(a.watch()["hard_stop"], 96.25, "read view and next poll agree")

    def test_t8_same_holding_period_keeps_the_raised_line(self) -> None:
        _, raised, pos, _ = self._lifecycle(reopen=False)
        self.assertEqual(pos["trailing_stop"], raised)

    def _press_twice(self, amounts, *, first_patch):
        from bot.platforms.telegram_poller import TelegramBotPoller
        from src.storage import DatabaseManager

        db, ps, tracker = self._db("sell.db")
        with patch.object(DatabaseManager, "get_instance", return_value=db), \
             patch.object(S, "get_market_today", return_value=_T.date()), \
             patch.object(S, "get_config", return_value=self.cfg):
            for i, n in enumerate(amounts):
                acc = ps.create_account(name=f"acc{i}", broker=None, market="us", base_currency="USD")
                ps.record_trade(account_id=acc["id"], symbol="NVDA", side="buy", price=100, quantity=n,
                                trade_date=_T.date())
            a = self.lab(held=True)
            a.run(93)
            cb = a.event("hard_stop")["inline_keyboard"][0][1]["callback_data"]
            poller = TelegramBotPoller(config=self.cfg, position_tracker=tracker, sentinel=a.sentinel)
            with first_patch(tracker, a):
                first = poller.handle_callback("local", cb)[0]
            second = poller.handle_callback("local", cb)[0]
            return tracker, a, first, second, poller, cb

    def test_t9_post_commit_read_failure_is_recorded_not_failed(self) -> None:
        tracker, a, first, second, _, _ = self._press_twice(
            (5, 5), first_patch=lambda tr, a: patch.object(tr, "get_position", side_effect=OSError("read interrupted")))
        self.assertIn("已记入卖出", first)
        self.assertIn("待刷新", first)
        self.assertNotIn("失败：", first.splitlines()[0])
        self.assertEqual(tracker.get_position("NVDA")["quantity"], 5.0)
        self.assertIn("已登记过", second)
        self.assertIn("已补做盯盘保护同步", second)
        self.assertEqual(tracker.get_position("NVDA")["quantity"], 5.0)

    def test_t9_lost_button_state_cannot_split_the_same_action_again(self) -> None:
        tracker, a, first, _, poller, cb = self._press_twice(
            (5, 5), first_patch=lambda tr, a: patch.object(tr, "get_position", side_effect=OSError("read interrupted")))
        # 按钮去重状态丢失：成交唯一号仍覆盖所有目标账户
        with patch.object(a.sentinel, "claim_event_action", return_value=("ok", None)):
            third = poller.handle_callback("local", cb)[0]
        self.assertIn("已登记过", third)
        self.assertEqual(tracker.get_position("NVDA")["quantity"], 5.0)

    def test_t9_normal_cross_account_half_sell_still_splits(self) -> None:
        from contextlib import nullcontext

        tracker, _, first, second, _, _ = self._press_twice((2, 8), first_patch=lambda tr, a: nullcontext())
        self.assertIn("已记入减仓", first)
        self.assertIn("已登记过", second)
        self.assertEqual(tracker.get_position("NVDA")["quantity"], 5.0)


class DecisionTextTest(unittest.TestCase):
    def test_t10_trim_upgraded_to_stop_exit_rewrites_the_body(self) -> None:
        from src.notification import NotificationService

        raw = _result(signal="sell", advice="减仓", score=38, trend="看空", core_conclusion={
            "one_sentence": "先减半，余仓继续持有",
            "position_advice": {"has_position": "减半后继续持有", "no_position": "回避"}})
        raw.analysis_summary = "减半后继续持有"
        raw = normalize_analysis_result_signals(raw, has_position=True)
        rec = de.evaluate_decision(raw, {"position_context": {"status": "long", "trailing_stop": 102}},
                                   has_position=True, config=_CFG)
        ap = de.apply_decision(raw, rec, has_position=True)
        self.assertEqual((rec["action"], ap.operation_advice), ("exit", "止损"))
        self.assertTrue(ap.dashboard["decision_v2"]["changed"])
        text = NotificationService().generate_single_stock_report(ap)
        self.assertNotIn("继续持有", text)
        self.assertIn("按计划止损离场", text)
        self.assertEqual(ap.dashboard["decision_v2"]["original"]["position_advice"]["has_position"], "减半后继续持有")

    def test_t10_plain_trim_is_not_rewritten(self) -> None:
        raw = _result(signal="sell", advice="减仓", score=38, trend="看空", core_conclusion={
            "one_sentence": "先减半，余仓继续持有",
            "position_advice": {"has_position": "减半后继续持有", "no_position": "回避"}})
        raw.current_price = 100
        raw = normalize_analysis_result_signals(raw, has_position=True)
        rec = de.evaluate_decision(raw, {"position_context": {"status": "long"}}, has_position=True, config=_CFG)
        ap = de.apply_decision(raw, rec, has_position=True)
        self.assertEqual(rec["action"], "trim")
        self.assertFalse(ap.dashboard["decision_v2"]["changed"])
        self.assertEqual(ap.dashboard["core_conclusion"]["position_advice"]["has_position"], "减半后继续持有")

    def test_t10_hold_turned_into_abstain_is_a_change(self) -> None:
        raw = _result(signal="hold", advice="持有", score=50, trend="震荡", core_conclusion={
            "one_sentence": "继续持有观察", "position_advice": {"has_position": "继续持有", "no_position": "观望"}})
        raw.parse_mode = "text_fallback"
        rec = de.evaluate_decision(raw, {"position_context": {"status": "flat"}}, has_position=False, config=_CFG)
        ap = de.apply_decision(raw, rec, has_position=False)
        self.assertEqual(rec["action"], "abstain")
        self.assertTrue(ap.dashboard["decision_v2"]["changed"])
        self.assertIn("数据不足", ap.dashboard["core_conclusion"]["position_advice"]["no_position"])

    def test_t11_reward_risk_basis_is_recorded_without_changing_the_verdict(self) -> None:
        raw = _result(plan=dict(entry_low=99, entry_high=100, stop_loss=95, target_1=104))
        cfg = SimpleNamespace(backtest_commission_bps=0, backtest_slippage_bps=0, intraday_min_reward_risk=1)
        rec = de.evaluate_decision(raw, {"position_context": {"status": "long", "trailing_stop": 98}},
                                   has_position=True, config=cfg)
        self.assertEqual((rec["action"], rec["stop"], rec["reward_risk_exec"]), ("hold", 98.0, 0.8))
        self.assertEqual((rec["reward_risk_stop"], rec["reward_risk_stop_source"]), (95.0, "plan"))
        self.assertEqual(rec["reward_risk_active_stop"], 2.0)


if __name__ == "__main__":
    unittest.main()
