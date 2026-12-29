# -*- coding: utf-8 -*-
"""Asserting regressions for the 2026-12-29 independent five-stage review (checks 01–14).

Synthetic inputs only; no network, no production database, no notifications.
"""

import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from tests.litellm_stub import ensure_litellm_stub

ensure_litellm_stub()

from src.analyzer import AnalysisResult, GeminiAnalyzer  # noqa: E402
from src.core import decision_engine as de  # noqa: E402
from src.core.us_intraday_metrics import _archive_intraday_bars  # noqa: E402
from src.services import decision_experiment_service as ex  # noqa: E402
from src.services import intraday_signal_backtest as bt  # noqa: E402
from src.services import intraday_sentinel_service as S  # noqa: E402
from src.services import signal_ledger_service as ledger  # noqa: E402
from tests.test_accuracy_stage1_regressions import _DAY, _NY, _T, _Lab, CalibrationStage1Test  # noqa: E402

_CFG = SimpleNamespace(intraday_min_reward_risk=1.0, backtest_commission_bps=0, backtest_slippage_bps=5)


def _result(signal="buy", advice="买入", score=72, trend="看多", plan=None, **dashboard):
    battle = {"trade_plan": plan if plan is not None else {"entry_low": 99, "entry_high": 100, "stop_loss": 95, "target_1": 112}}
    return AnalysisResult("AAA", "AAA", score, trend, advice, signal, model_used="m", success=True,
                          current_price=100.0, dashboard={"battle_plan": battle, **dashboard})


def _write_bars(root, times, prices, day=_DAY, now="17:00"):
    df = pd.DataFrame(
        [dict(Open=o, High=h, Low=lo, Close=c, Volume=100) for o, h, lo, c in prices],
        index=pd.DatetimeIndex([day + " " + ts for ts in times], tz=_NY),
    )
    with patch.dict(os.environ, {"INTRADAY_BAR_ARCHIVE_DIR": root}):
        _archive_intraday_bars("NVDA", df, source="yfinance", now_et=datetime.fromisoformat(day + "T" + now).replace(tzinfo=_NY))
    return bt.load_bars(root, date.fromisoformat(day), "NVDA")


def _event_result(ev, root):
    row = SimpleNamespace(**ledger.build_row(ev))
    return bt.backtest_events(bt.collect_events([row]), archive_dir=root, cost=0)[0]


class SentinelReviewTest(unittest.TestCase):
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

    def test_01a_close_confirmation_after_price_fell_back_is_not_a_buy(self) -> None:
        a = self.lab(breakout_stop=98, breakout_target=104, take_profit_1=104)
        a.run(100.5, tail_bar_is_partial=True, last_completed_bar_close=99, completed_regular_bars=18)
        touch = a.event("breakout_buy")
        self.assertNotIn("可分批右侧介入", touch["message"])
        self.assertIn("试探仓", touch["message"])
        self.assertEqual(a.run(99.5, 5, tail_bar_is_partial=True, last_completed_bar_close=100.8,
                               completed_regular_bars=19), ["breakout_confirm"])
        ev = a.event("breakout_confirm")
        self.assertEqual(ev["buttons_mode"], "observe_only")
        self.assertFalse(ev["details"]["actionable"])
        self.assertIn("跌回触发位下方", ev["message"])

    def test_01b_02_observation_and_failed_send_are_not_executed_trades(self) -> None:
        a = self.lab(breakout_stop=98, breakout_target=104, take_profit_1=104)
        a.run(100.5, tail_bar_is_partial=True, last_completed_bar_close=99, completed_regular_bars=18)
        a.run(99.5, 5, tail_bar_is_partial=True, last_completed_bar_close=100.8, completed_regular_bars=19)
        _write_bars(self.root, ["11:10", "11:15"], [(99.5, 99.5, 99.5, 99.5), (99.5, 104, 99.5, 104)])
        observed = _event_result(a.event("breakout_confirm"), self.root)
        self.assertEqual((observed["role"], observed["status"]), ("observe", "hypothetical"))

        b = self.lab(ok=False)
        b.run(101)
        failed = _event_result(b.event("breakout_buy"), self.root)
        self.assertEqual(failed["role"], "undelivered")
        groups = list(bt.summarize([failed]))
        self.assertFalse(any(g.endswith("/executed") for g in groups))

    def test_03_filtered_candidate_keeps_its_stop(self) -> None:
        a = self.lab(breakout_stop=98, breakout_target=104)
        a.run(102)
        cand = next(e for call in self.record.call_args_list for e in call.args[0] if e.get("record_only"))
        self.assertEqual(cand["details"]["shown_stop"], 98.0)
        _write_bars(self.root, ["11:05", "11:10", "11:15"], [(102, 102, 101, 102), (102, 102, 97, 99), (99, 104, 99, 104)])
        out = _event_result(cand, self.root)
        self.assertEqual((out["role"], out["exit_reason"]), ("candidate", "stop"))
        self.assertAlmostEqual(out["net_return_pct"], -3.922, places=3)

    def test_04_failed_breakout_suppresses_same_round_diagnosis(self) -> None:
        a = self.lab()
        a.run(100.5, tail_bar_is_partial=True, last_completed_bar_close=99)
        kinds = a.run(99, 5, completed_regular_bars=19, last_completed_bar_close=99, return_15m_pct=3.5,
                      above_intraday_vwap=True)
        self.assertEqual(kinds, ["breakout_failed"])

    def test_13_new_crossing_detected_without_new_day_low(self) -> None:
        a = self.lab(held=True)
        self.assertEqual(a.run(100, regular_low=90, completed_regular_bars=18), [])
        kinds = a.run(100, 5, regular_low=90, last_completed_bar_low=94, completed_regular_bars=19,
                      above_intraday_vwap=True)
        self.assertEqual(kinds, ["stop_touch"])
        self.assertTrue(a.event("stop_touch")["details"]["between_polls"])

    def test_13_per_bar_extremes_since_last_check(self) -> None:
        a = self.lab(held=True, take_profit_1=130)
        bars = [["10:40", 99.0, 101.0], ["10:45", 99.5, 101.0]]
        a.run(100, regular_low=90, completed_regular_bar_extremes=bars)
        bars2 = bars + [["10:50", 94.0, 101.0], ["10:55", 99.0, 104.0]]
        self.assertEqual(a.run(100, 5, regular_low=90, regular_high=110, completed_regular_bar_extremes=bars2),
                         ["stop_touch"])
        trail = a.sentinel._load_state(_DAY)["position_trails"]["NVDA"]
        self.assertEqual(trail["highest_price"], 110)  # 当日高点刷新（含未收线K线）计入峰值

    def test_14_cooldown_checks_every_item_for_new_risk(self) -> None:
        a = self.lab(held=True)
        combined = "NVDA earnings guidance raised (SEC)｜同批另有方向不同的消息：NVDA earnings guidance cut (Reuters)"
        request = dict(sym="NVDA", require_negative_news=True, is_price_spike=False)
        with patch.object(a.sentinel, "_check_breaking_headline", return_value=combined):
            final = a.sentinel._finalize_emergency(dict(emergency_request=request), trading_day=_DAY,
                                                   now_ts=_T.timestamp())
        self.assertIsNotNone(final)
        self.assertEqual(final["details"]["cooldown_bypass"], "negative_news")
        positive_only = "NVDA earnings guidance raised (SEC)"
        with patch.object(a.sentinel, "_check_breaking_headline", return_value=positive_only):
            self.assertIsNone(a.sentinel._finalize_emergency(dict(emergency_request=dict(request)), trading_day=_DAY,
                                                             now_ts=_T.timestamp()))

    def test_12_fill_recorded_then_sync_failure_is_not_recorded_twice(self) -> None:
        from bot.platforms.telegram_poller import TelegramBotPoller
        from src.repositories.portfolio_repo import PortfolioRepository
        from src.services.portfolio_service import PortfolioService
        from src.services.position_tracker_service import PositionTrackerService
        from src.storage import DatabaseManager

        DatabaseManager.reset_instance()  # 单例：不复用其他用例留下的连接
        db = DatabaseManager(db_url="sqlite:///" + str(Path(self.root) / "ledger.db"))
        try:
            with patch.object(DatabaseManager, "get_instance", return_value=db):
                a = self.lab()
                a.run(101)
                cb = a.events[0]["inline_keyboard"][0][0]["callback_data"]
                tracker = PositionTrackerService(portfolio_service=PortfolioService(repo=PortfolioRepository(db_manager=db)))
                poller = TelegramBotPoller(config=self.cfg, position_tracker=tracker, sentinel=a.sentinel)
                with patch.object(S, "get_market_today", return_value=_T.date()), \
                     patch.object(S, "get_config", return_value=self.cfg):
                    with patch.object(a.sentinel, "on_position_changed", side_effect=OSError("state error")):
                        first = poller.handle_callback("local", cb)[0]
                    self.assertIn("已入账", first)
                    self.assertEqual(tracker.get_position("NVDA")["quantity"], 1.0)
                    second = poller.handle_callback("local", cb)[0]
                    self.assertIn("已补做盯盘保护同步", second)
                    # 即使去重状态丢失（例如状态文件被重置），持仓表的成交唯一号仍阻止重复记入
                    state = a.sentinel._load_state(_DAY)
                    state["event_plans"] = {}
                    a.sentinel._save_state(state)
                    with patch.object(a.sentinel, "claim_event_action", return_value=("ok", None)):
                        third = poller.handle_callback("local", cb)[0]
                    self.assertIn("已登记过", third)
                    self.assertEqual(tracker.get_position("NVDA")["quantity"], 1.0)
        finally:
            DatabaseManager.reset_instance()


class MinuteBacktestReviewTest(unittest.TestCase):
    def test_05_post_market_and_partial_bars_are_excluded(self) -> None:
        cases = [
            (_DAY, ["15:55", "16:00"], "17:00", 960, "close"),
            ("2025-11-28", ["12:55", "13:00"], "14:00", 780, "close"),
            (_DAY, ["10:00", "10:05"], "10:06", 960, "incomplete"),
        ]
        for day, times, now, close_min, expected in cases:
            with tempfile.TemporaryDirectory() as root, \
                 patch("src.core.trading_calendar.get_us_regular_close_minute", return_value=close_min):
                bars = _write_bars(root, times, [(100, 101, 99, 100), (100, 111, 99, 110)], day=day, now=now)
                out = bt.evaluate_entry(bars, alert_at=bars[0].start, stop=95, target=110, trigger=100, cost=0)
            self.assertEqual([b.start.strftime("%H:%M") for b in bars], [times[0]], day)
            self.assertEqual(out["exit_reason"], expected, day)
            self.assertNotEqual(out["exit_reason"], "target")

    def test_gap_and_unknown_false_breakout(self) -> None:
        t0 = datetime(2026, 12, 21, 10, 0, tzinfo=_NY)
        bars = [bt.Bar(t0, 100, 101, 99.5, 100.5), bt.Bar(t0 + timedelta(minutes=15), 100.5, 101, 100, 100.8)]
        gap = bt.evaluate_entry(bars, alert_at=t0, stop=95, target=110, trigger=100, cost=0,
                                session_close=t0.replace(hour=16))
        self.assertEqual(gap["status"], "data_gap")
        self.assertNotIn("net_return_pct", gap)
        short = bt.evaluate_entry(bars[:1], alert_at=t0, stop=95, target=110, trigger=100, cost=0,
                                  session_close=t0.replace(hour=16))
        self.assertIsNone(short["false_breakout"])


class ExperimentReviewTest(unittest.TestCase):
    def _rows(self):
        buy = json.loads(json.dumps(_result().to_dict(), default=str))
        snap = {"enhanced_context": {"position_context": {"status": "flat"}}}
        return buy, [dict(id=i, analysis_date=_DAY, payload=buy, snapshot=snap, stock_return_pct=r)
                     for i, r in [(1, 10), (2, -10)]]

    def test_06_identical_strategy_has_no_fake_advantage(self) -> None:
        buy, rows = self._rows()
        res = ex.run_experiment(rows, config=_CFG, regenerated={1: buy})
        self.assertEqual(res["paired_vs_A"]["B"]["common_rows"], 1)
        self.assertEqual(res["paired_vs_A"]["B"]["avg_strategy_return_diff_pct"], 0.0)
        self.assertEqual(res["stability_vs_A"]["B"]["folds_better_than_A"], 0)
        self.assertEqual(res["arms"]["A"]["buy_count"], 2)  # 全体原始数量仍保留

    def test_07_invalid_rows_and_versions(self) -> None:
        buy, _ = self._rows()
        failed = ex.arm_actions(buy, {}, config=_CFG, regenerated=dict(success=False))
        self.assertIsNone(failed["B"])
        self.assertTrue(all(v is None for v in ex.arm_actions({}, {}, config=_CFG).values()))
        v2_row = dict(buy, dashboard=dict(buy["dashboard"], decision_meta={"prompt_version": "v2"}))
        only_v2 = ex.arm_actions(v2_row, {}, config=_CFG)
        self.assertIsNone(only_v2["A"])
        self.assertEqual(only_v2["B"], "buy")
        applied = dict(buy, decision_type="hold", operation_advice="观望",
                       dashboard=dict(buy["dashboard"], decision_v2={"applied": True, "changed": True,
                                                                     "original": {"decision_type": "buy",
                                                                                  "operation_advice": "买入"}}))
        self.assertEqual(ex.arm_actions(applied, {}, config=_CFG)["A"], "buy")

    def test_08_position_aware_scoring(self) -> None:
        held_fall = ex.score_outcome("hold", -15, band=2, cost_pct=0, position="held")
        self.assertFalse(held_fall["correct"])
        self.assertEqual(held_fall["group"], "held_hold")
        self.assertNotIn("avoided", held_fall)
        flat_fall = ex.score_outcome("hold", -15, band=2, cost_pct=0, position="flat")
        self.assertTrue(flat_fall["correct"])
        self.assertEqual(flat_fall["avoided"], 15)
        held_rise = ex.score_outcome("hold", 15, band=2, cost_pct=0, position="held")
        self.assertTrue(held_rise["correct"])
        self.assertNotIn("missed", held_rise)
        unknown = ex.score_outcome("hold", -15, band=2, cost_pct=0)
        self.assertNotIn("correct", unknown)

    def test_11_cache_is_bound_to_stock_and_snapshot(self) -> None:
        buy, rows = self._rows()
        with tempfile.TemporaryDirectory() as cache:
            def regen(ctx, news):
                return dict(decision_type="buy", symbol=ctx.get("code"), success=True, model_used="m")

            def cached(code):
                row = dict(rows[0], snapshot={"code": code})
                return ex.regenerate_with_prompt_v2([row], cache_dir=cache, analyze=regen, limit=1)[1]["symbol"]

            self.assertEqual(cached("AAA"), "AAA")
            self.assertEqual(cached("BBB"), "BBB")


class DecisionReviewTest(unittest.TestCase):
    def test_09_confirmed_exit_survives_normalization(self) -> None:
        r = _result()
        r.current_price = 93
        rec = de.evaluate_decision(r, {}, has_position=True, config=_CFG)
        applied = de.apply_decision(r, rec, has_position=True)
        self.assertEqual((applied.decision_type, applied.operation_advice), ("sell", "止损"))
        self.assertEqual(applied.dashboard["decision_v2"]["signal"], "sell")
        self.assertEqual(applied.dashboard["decision_v2"]["original"]["trend_prediction"], "看多")

    def test_09_unreliable_analysis_with_breached_stop_is_risk_check(self) -> None:
        r = _result()
        r.current_price = 94
        r.parse_mode = "text_fallback"
        rec = de.evaluate_decision(r, {}, has_position=True, config=_CFG)
        self.assertEqual(rec["action"], "risk_check")
        applied = de.apply_decision(r, rec, has_position=True)
        self.assertIn("持仓风险待核验", applied.dashboard["core_conclusion"]["one_sentence"])

    def test_p2_entry_timing(self) -> None:
        def action(price, **ctx):
            r = _result(plan={"entry_low": 96, "entry_high": 97, "stop_loss": 95, "target_1": 112},
                        **({"battle_plan": {"trade_plan": {"entry_low": 96, "entry_high": 97, "stop_loss": 95,
                                                           "target_1": 112},
                                            "intraday_watch": {"breakout_buy": 99}}} if ctx.pop("breakout", False) else {}))
            r.current_price = price
            return de.evaluate_decision(r, ctx, has_position=False, config=_CFG)

        self.assertEqual(action(96.5)["entry_timing"], "in_zone")
        self.assertEqual(action(96.5)["action"], "buy")
        self.assertEqual(action(100)["action"], "wait")  # 区间外、无突破确认
        unconfirmed = action(100, breakout=True)
        self.assertEqual((unconfirmed["entry_timing"], unconfirmed["action"]), ("breakout_unconfirmed", "wait"))
        confirmed = action(100, breakout=True, market_session="post_market", today={"close": 100})
        self.assertEqual((confirmed["entry_timing"], confirmed["action"]), ("breakout_confirmed", "buy"))
        self.assertEqual(action(95.5)["entry_timing"], "below_zone")

    def test_10_guard_recorded_for_initial_hold_and_blocks_calibration(self) -> None:
        for signal, advice, score in (("buy", "买入", 70), ("hold", "观望", 55)):
            r = _result(signal=signal, advice=advice, score=score)
            GeminiAnalyzer._apply_us_quant_anchor_guardrail(
                r, dict(anchor_score=56, is_gap_and_fade=True), has_position=False
            )
            self.assertEqual(r.dashboard["entry_guard"]["kind"], "gap_and_fade", signal)
            ct = CalibrationStage1Test()
            service = ct._service(analysis_calibration_apply_enabled=True)
            with ct._flip_to_buy(service), patch.object(service, "_calibration_is_helping", return_value=True):
                out = service.calibrate_result(r, {"position_context": {"status": "flat"}})
            self.assertEqual(out.decision_type, "hold", signal)


if __name__ == "__main__":
    unittest.main()
