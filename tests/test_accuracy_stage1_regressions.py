# -*- coding: utf-8 -*-
"""Asserting regressions for the 2026-12-28 decision and intraday review counterexamples.

Each test names the probe case it covers (decision-probe / intraday-probe 01–30).
All inputs are synthetic; no network, no production database, no real notifications.
"""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pandas as pd

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from tests.litellm_stub import ensure_litellm_stub

ensure_litellm_stub()  # analyzer 依赖 litellm；本地未安装时与其他用例共用同一个替身

from src.analyzer import AnalysisResult, GeminiAnalyzer, normalize_analysis_result_signals  # noqa: E402
from src.core.relative_strength import compute_relative_strength
from src.core.trade_plan import apply_trade_plan_fallback
from src.core.us_intraday_metrics import analyze_us_intraday_bars
from src.services import intraday_sentinel_service as S
from src.services import signal_ledger_service as ledger
from src.services.analysis_calibration_service import AnalysisCalibrationService

_NY = ZoneInfo("America/New_York")
_T = datetime(2025, 3, 4, 11, 0, tzinfo=_NY)
_DAY = _T.date().isoformat()
_SYM = "NVDA"


class _Lab:
    """One sentinel with a registered NVDA plan, stubbed tracker / fetcher / notifier."""

    def __init__(self, tmp: str, *, held=False, decision="buy", ok=True, cfg=None, **plan_overrides):
        self.tracker = MagicMock()
        self.tracker.list_positions.return_value = {_SYM: {"avg_cost": 100, "quantity": 1}} if held else {}
        self.tracker.get_position.return_value = {
            "has_position": held, "status": "long" if held else "flat", "avg_cost": 100 if held else None,
        }
        self.fetcher = MagicMock()
        self.fetcher.get_us_macro_and_index_context.return_value = {}
        self.fetcher.get_us_institutional_signals.return_value = {}
        self.notifier = MagicMock()
        self.notifier.is_available.return_value = True
        self.notifier._is_telegram_configured.return_value = False
        self.notifier.send.return_value = ok
        self.cfg = cfg
        self.sentinel = S.IntradaySentinelService(
            str(Path(tmp) / f"watch-{id(self)}.json"), self.tracker, self.fetcher, self.notifier
        )
        plan = dict(breakout_buy=100, hard_stop=95, take_profit_1=110)
        plan.update(plan_overrides)
        result = SimpleNamespace(
            decision_type=decision, operation_advice=decision, current_price=100, query_id="q",
            dashboard={"battle_plan": {"intraday_watch": plan}},
        )
        with patch.object(S, "get_config", return_value=self.cfg):
            self.sentinel.register_analysis_watch(_SYM, "Nvidia", result, trading_day=_DAY)
        self.events = []

    def run(self, price=101.0, minutes=0, **snap_overrides):
        now = _T + timedelta(minutes=minutes)
        snap = dict(
            status="ok", session_date=_DAY, has_regular=True, regular_price=price, regular_high=price,
            regular_last_time_et=(now - timedelta(minutes=5)).strftime("%H:%M"), minutes_since_open=90,
            completed_regular_bars=18, intraday_rvol=2, last_bar_is_green=True,
            above_intraday_vwap=True, intraday_vwap=price - 1,
        )
        snap.update(snap_overrides)
        self.fetcher.get_us_extended_session.return_value = snap
        with patch.object(S, "get_config", return_value=self.cfg), patch.object(S.time, "time", return_value=now.timestamp()):
            self.events = self.sentinel.check_once(now_et=now)
        return [e["kind"] for e in self.events]

    def watch(self):
        return self.sentinel._load_state(_DAY)["watches"][_SYM]

    def event(self, kind):
        return next(e for e in self.events if e["kind"] == kind)


class IntradayStage1Test(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = SimpleNamespace(stock_list=[_SYM], has_search_capability_enabled=lambda: False)
        self.record = patch.object(ledger, "record_sentinel_alerts").start()
        self.ai = patch("src.analyzer.GeminiAnalyzer").start().return_value
        self.ai.is_available.return_value = False

    def tearDown(self) -> None:
        patch.stopall()
        self._tmp.cleanup()

    def lab(self, **kw):
        return _Lab(self._tmp.name, cfg=self.cfg, **kw)

    # --- quote time / feed ------------------------------------------------

    def test_01_held_quote_lost_and_recovered_are_reported(self) -> None:
        lab = self.lab(held=True)
        self.assertEqual(lab.run(90, status="empty"), [])  # 单次抓取抖动不提醒
        self.assertEqual(lab.run(90, 5, status="empty"), ["quote_feed"])
        self.assertIn("止损/止盈判断暂停", lab.event("quote_feed")["message"])
        self.assertIn("quote_feed", lab.run(99, 10))
        self.assertIn("行情已恢复", lab.event("quote_feed")["message"])

    def test_01_previous_session_quote_counts_as_lost_for_holding(self) -> None:
        lab = self.lab(held=True)
        lab.run(90, session_date="2025-03-03")
        self.assertEqual(lab.run(90, 5, session_date="2025-03-03"), ["quote_feed"])
        self.assertIn("2025-03-03", lab.event("quote_feed")["message"])

    def test_01_quote_notices_are_written_to_the_ledger(self) -> None:
        lab = self.lab()
        self.assertEqual(lab.run(regular_last_time_et="10:25"), ["quote_stale"])
        recorded = [ev["kind"] for call in self.record.call_args_list for ev in call.args[0]]
        self.assertIn("quote_stale", recorded)

    def test_30_missing_session_date_blocks_entries(self) -> None:
        lab = self.lab()
        self.assertEqual(lab.run(session_date=None), ["quote_stale"])
        self.assertIn("缺少交易日期", lab.event("quote_stale")["message"])

    def test_19_unverified_quote_never_moves_protection(self) -> None:
        lab = self.lab(held=True)
        self.assertEqual(lab.run(115, regular_last_time_et=None), ["quote_stale"])
        self.assertEqual(lab.watch()["hard_stop"], 95)
        trail = lab.sentinel._load_state(_DAY)["position_trails"].get(_SYM) or {}
        self.assertNotIn("trailing_stop", trail)

    def test_19_future_quote_below_stop_is_only_a_warning(self) -> None:
        lab = self.lab(held=True)
        kinds = lab.run(92, regular_last_time_et="11:20")
        self.assertIn("stop_unverified", kinds)
        self.assertNotIn("hard_stop", kinds)
        self.assertNotIn(f"{_SYM}:hard_stop", lab.sentinel._load_state(_DAY)["alerts_sent"])

    # --- holding protection ------------------------------------------------

    def test_06_first_touch_warns_then_confirmation_exits(self) -> None:
        lab = self.lab(held=True)
        self.assertEqual(lab.run(94.5), ["stop_touch"])
        self.assertEqual(lab.event("stop_touch")["buttons_mode"], "holding_trim")
        self.assertEqual(lab.run(94, 5), ["hard_stop"])

    def test_06_crossing_between_polls_is_reported(self) -> None:
        lab = self.lab(held=True)
        self.assertEqual(lab.run(97, regular_low=96), [])
        self.assertEqual(lab.run(97, 5, regular_low=92), ["stop_touch"])
        self.assertTrue(lab.event("stop_touch")["details"]["between_polls"])

    def test_20_new_high_between_polls_updates_peak(self) -> None:
        lab = self.lab(held=True, take_profit_1=130)
        lab.run(102, regular_high=103)
        lab.run(102, 5, regular_high=116)
        trail = lab.sentinel._load_state(_DAY)["position_trails"][_SYM]
        self.assertEqual(trail["highest_price"], 116)

    def test_07_take_profit_never_lowers_protection(self) -> None:
        lab = self.lab(held=True, hard_stop=109.5, take_profit_1=110)
        self.assertEqual(lab.run(110), ["take_profit_1"])
        self.assertEqual(lab.watch()["hard_stop"], 109.5)
        self.assertIn("维持", lab.event("take_profit_1")["message"])

    def test_08_gap_below_cost_does_not_claim_locked_profit(self) -> None:
        lab = self.lab(held=True, hard_stop=105)
        self.assertEqual(lab.run(92, above_intraday_vwap=False, intraday_vwap=94), ["trailing_profit_exit"])
        message = lab.event("trailing_profit_exit")["message"]
        self.assertIn("已低于成本", message)
        self.assertIn("未实现亏损", message)
        self.assertNotIn("锁定实盘浮盈", message)

    def test_reanalysis_keeps_higher_line_even_when_breached(self) -> None:
        lab = self.lab(held=True, hard_stop=105)
        result = SimpleNamespace(decision_type="hold", operation_advice="持有", current_price=103, query_id="q2",
                                 dashboard={"battle_plan": {"intraday_watch": {"hard_stop": 96}}})
        with patch.object(S, "get_config", return_value=self.cfg):
            lab.sentinel.register_analysis_watch(_SYM, "Nvidia", result, trading_day=_DAY)
        self.assertEqual(lab.watch()["hard_stop"], 105)

    def test_partial_trim_below_line_keeps_line(self) -> None:
        lab = self.lab(held=True)
        state = lab.sentinel._load_state(_DAY)
        state["position_trails"][_SYM] = {"avg_cost": 100.0, "highest_price": 112.0, "trailing_stop": 108.0, "tier": 2}
        state["watches"][_SYM]["hard_stop"] = 108.0
        lab.sentinel._save_state(state)
        with patch.object(S, "get_config", return_value=self.cfg):
            watch = lab.sentinel.on_position_changed(
                _SYM, {"has_position": True, "avg_cost": 100.0, "quantity": 5, "filled_quantity": 5,
                       "filled_price": 104.0, "action": "sell"}, trading_day=_DAY,
            )
        self.assertEqual(watch["hard_stop"], 108.0)

    # --- entries -------------------------------------------------------------

    def test_02_touch_then_close_confirmation(self) -> None:
        lab = self.lab()
        kinds = lab.run(101, tail_bar_is_partial=True, last_completed_bar_close=99, completed_regular_bars=18)
        self.assertEqual(kinds, ["breakout_buy"])
        ev = lab.event("breakout_buy")
        self.assertEqual(ev["details"]["confirmation"], "touch")
        self.assertIn("收线后再确认", ev["message"])
        kinds = lab.run(101.5, 5, tail_bar_is_partial=True, last_completed_bar_close=100.8, completed_regular_bars=19)
        self.assertEqual(kinds, ["breakout_confirm"])
        self.assertEqual(lab.event("breakout_confirm")["buttons_mode"], "entry_buy")

    def test_02_failed_close_after_touch(self) -> None:
        lab = self.lab()
        lab.run(101, tail_bar_is_partial=True, last_completed_bar_close=99, completed_regular_bars=18)
        kinds = lab.run(99.5, 5, completed_regular_bars=19, last_completed_bar_close=99.2, above_intraday_vwap=False)
        self.assertEqual(kinds, ["breakout_failed"])
        self.assertEqual(lab.event("breakout_failed")["buttons_mode"], "observe_only")

    def test_02_missing_vwap_is_flagged_for_separate_stats(self) -> None:
        lab = self.lab(decision="hold", playbook_mode="wait_watch")
        self.assertEqual(lab.run(above_intraday_vwap=None, intraday_vwap=None), ["breakout_buy"])
        self.assertFalse(lab.event("breakout_buy")["details"]["vwap_known"])

    def test_04_entry_that_no_longer_pays_is_record_only(self) -> None:
        lab = self.lab(breakout_stop=98, breakout_target=104)
        self.assertEqual(lab.run(102), [])
        lab.notifier.send.assert_not_called()
        recorded = [ev for call in self.record.call_args_list for ev in call.args[0]]
        candidate = next(ev for ev in recorded if ev["kind"] == "breakout_buy")
        self.assertTrue(candidate["record_only"])
        self.assertEqual(candidate["sub_kind"], "rejected_reward_risk")
        self.assertAlmostEqual(candidate["details"]["reward_risk"], 0.5)

    def test_05_reclaim_after_breaking_plan_stop_is_not_a_pullback_buy(self) -> None:
        lab = self.lab(pullback_buy_low=96, pullback_buy_high=98, hard_stop=95.8)
        kinds = lab.run(97, completed_regular_low=95.5, regular_low=95.5, last_completed_bar_low=96.4,
                        last_completed_bar_close=97, last_bar_bullish_reversal=True)
        self.assertNotIn("pullback_buy", kinds)
        self.assertTrue(lab.watch().get("pullback_invalidated"))

    def test_11_one_conclusion_per_symbol_per_round(self) -> None:
        lab = self.lab()
        self.assertEqual(lab.run(return_15m_pct=3.5), ["breakout_buy"])

    # --- emergency -----------------------------------------------------------

    def test_12_banned_buy_never_gets_buy_button_and_failed_send_does_not_eat_cooldown(self) -> None:
        lab = self.lab(decision="sell", playbook_mode="trim_or_exit", ok=False)
        lab.fetcher.get_us_macro_and_index_context.return_value = {"broad_market_selloff": True}
        self.assertEqual(lab.run(return_15m_pct=4), ["intraday_emergency"])
        ev = lab.event("intraday_emergency")
        callbacks = [b["callback_data"] for row in ev["inline_keyboard"] for b in row]
        self.assertFalse(any(cb.startswith("pos:buy") for cb in callbacks))
        self.assertIn("不新增买入", ev["message"])
        self.assertEqual(lab.run(96, 5, return_15m_pct=-5), ["intraday_emergency"])

    def test_13_unknown_vwap_is_never_described_as_above(self) -> None:
        lab = self.lab(decision="sell")
        lab.run(return_15m_pct=4, above_intraday_vwap=None, intraday_vwap=None)
        message = lab.event("intraday_emergency")["message"]
        self.assertIn("VWAP 数据缺失", message)
        self.assertNotIn("VWAP 上方", message)
        self.assertIn("规则诊断", message)
        self.assertIn("原因待核实", message)
        self.assertNotIn("资金异动", message)

    def test_29_active_stop_is_not_cancelled_by_a_bounce(self) -> None:
        lab = self.lab(held=True)
        self.assertEqual(lab.run(92, above_intraday_vwap=False, intraday_vwap=96), ["hard_stop"])
        self.assertEqual(lab.run(93, 5, return_15m_pct=3.5, above_intraday_vwap=True, intraday_vwap=92),
                         ["intraday_emergency"])
        ev = lab.event("intraday_emergency")
        self.assertEqual(ev["buttons_mode"], "holding_exit")
        self.assertIn("保护条件仍成立", ev["message"])
        self.assertNotIn("继续持有", ev["message"])

    def test_15_unverified_clock_skips_diagnosis_and_model(self) -> None:
        self.ai.is_available.return_value = True
        lab = self.lab(decision="sell")
        self.assertEqual(lab.run(regular_last_time_et=None, return_15m_pct=4), ["quote_stale"])
        self.ai.generate_text.assert_not_called()

    def test_15_model_output_is_validated(self) -> None:
        sentinel = self.lab().sentinel
        request = {
            "sym": _SYM, "raw_name": "Nvidia", "price": 101.0, "chg_text": "+1%", "ret_15m": 4.0,
            "vwap": 100.0, "above_vwap": True, "rvol_text": "2.00x", "index_text": "QQQ +0.50%",
            "pos": {}, "headline": None, "allowed_actions": ["observe"], "hard_stop": 95.0,
            "plan": {"breakout_buy": 100.0}, "stop_active": False, "entry_ban_reason": "原计划为卖出/回避",
        }
        self.ai.is_available.return_value = True
        bad_outputs = [
            "建议立刻追买 $999.00",
            json.dumps({"cause_status": "unknown", "evidence_ids": ["E1"], "plan_status": "intact",
                        "allowed_action_id": "watch_entry", "level_ids": [], "counterevidence": "",
                        "recheck_condition": ""}),
            json.dumps({"cause_status": "unknown", "evidence_ids": ["E1"], "plan_status": "intact",
                        "allowed_action_id": "observe", "level_ids": [], "counterevidence": "",
                        "recheck_condition": "跌破 $999.00 再看"}),
            json.dumps({"cause_status": "news_confirmed", "evidence_ids": ["E1"], "plan_status": "intact",
                        "allowed_action_id": "observe", "level_ids": [], "counterevidence": "",
                        "recheck_condition": ""}),
        ]
        for raw in bad_outputs:
            self.ai.generate_text.return_value = raw
            meta = {}
            text = sentinel._build_emergency_diagnosis(dict(request), meta=meta)
            self.assertTrue(meta["ai_fallback"], raw)
            self.assertIn("规则诊断", text)
            self.assertNotIn("999", text)
        self.ai.generate_text.return_value = json.dumps({
            "cause_status": "market_move", "evidence_ids": ["E1", "E3"], "plan_status": "intact",
            "allowed_action_id": "observe", "level_ids": ["hard_stop"], "counterevidence": "未收回 $100.00 上方前不确认",
            "recheck_condition": "下一根5分钟K线能否站稳",
        })
        meta = {}
        text = sentinel._build_emergency_diagnosis(dict(request), meta=meta)
        self.assertFalse(meta["ai_fallback"])
        self.assertIn("模型诊断（已按规则校验）", text)

    # --- delivery and recaps --------------------------------------------------

    def test_10_failed_breakeven_and_stop_are_recapped_after_recovery(self) -> None:
        lab = self.lab(held=True, ok=False)
        self.assertEqual(lab.run(105), ["breakeven_guard"])
        lab.notifier.send.return_value = True
        self.assertEqual(lab.run(105, 5), ["risk_recap"])
        self.assertIn("此前", lab.event("risk_recap")["message"])

        lab2 = self.lab(held=True, ok=False)
        self.assertEqual(lab2.run(92, above_intraday_vwap=False, intraday_vwap=96), ["hard_stop"])
        lab2.notifier.send.return_value = True
        self.assertEqual(lab2.run(96, 5), ["risk_recap"])
        self.assertIn("已回到保护线", lab2.event("risk_recap")["message"])

    def test_28_failed_take_profit_is_recapped(self) -> None:
        lab = self.lab(held=True, ok=False)
        self.assertEqual(lab.run(110), ["take_profit_1"])
        lab.notifier.send.return_value = True
        self.assertEqual(lab.run(109, 5), ["risk_recap"])

    def test_buy_point_is_never_recapped(self) -> None:
        lab = self.lab(ok=False)
        lab.run(101)
        lab.notifier.send.return_value = True
        self.assertEqual(lab.run(99, 5), [])

    def test_10_keyboard_exception_still_broadcasts(self) -> None:
        lab = self.lab()
        lab.notifier._is_telegram_configured.return_value = True
        lab.notifier.send_telegram_with_keyboard.side_effect = RuntimeError("offline")
        lab.run()
        lab.notifier.send.assert_called_once()

    def test_21_retry_keeps_event_id(self) -> None:
        lab = self.lab()
        lab.notifier.send.side_effect = [False, True]
        lab.run()
        first = dict(lab.event("breakout_buy"))
        lab.run(101, 5)
        second = lab.event("breakout_buy")
        self.assertEqual(first["event_id"], second["event_id"])
        self.assertEqual((first["attempt"], second["attempt"]), (1, 2))
        row = ledger.build_row(second)
        self.assertEqual((row["event_id"], row["attempt"], row["record_only"]), (second["event_id"], 2, False))

    # --- fill binding ----------------------------------------------------------

    def test_18_fill_uses_alert_plan_and_is_idempotent(self) -> None:
        from bot.platforms.telegram_poller import TelegramBotPoller

        lab = self.lab(breakout_stop=98, breakout_target=108, hard_stop=94, take_profit_1=110)
        lab.notifier._is_telegram_configured.return_value = True
        lab.notifier.send_telegram_with_keyboard.return_value = True
        lab.run(101)
        ev = lab.event("breakout_buy")
        callback = ev["inline_keyboard"][0][0]["callback_data"]
        self.assertTrue(callback.endswith(":" + ev["event_id"]))
        self.assertLessEqual(len(callback.encode("utf-8")), 64)
        lab.tracker.record_buy.return_value = dict(has_position=True, quantity=1, filled_quantity=1,
                                                   filled_price=101, avg_cost=101, action="buy")
        poller = TelegramBotPoller(config=self.cfg, position_tracker=lab.tracker, sentinel=lab.sentinel)
        with patch.object(S, "get_market_today", return_value=_T.date()), \
             patch.object(S, "get_config", return_value=self.cfg):
            first = poller.handle_callback("local", callback)[0]
            second = poller.handle_callback("local", callback)[0]
            expired = poller.handle_callback("local", f"pos:buy:{_SYM}:101.00:deadbeef")[0]
        self.assertIn("$98.00", first)
        self.assertIn("$108.00", first)
        self.assertIn("已登记过", second)
        self.assertIn("已过期", expired)
        self.assertEqual(lab.tracker.record_buy.call_count, 1)
        self.assertEqual((lab.watch()["hard_stop"], lab.watch()["take_profit_1"]), (98.0, 108.0))

    # --- after-hours / calendar / news ------------------------------------------

    def test_16_stale_afterhours_quote_is_ignored_and_reversal_realerts(self) -> None:
        lab = self.lab()
        self.assertEqual(lab.run(100, 360, has_postmarket=True, postmarket_price=105, postmarket_last_time_et="16:05"), [])
        self.assertEqual(lab.run(100, 362, has_postmarket=True, postmarket_price=105, postmarket_last_time_et="17:00"),
                         ["afterhours_flash"])
        self.assertEqual(lab.run(100, 365, has_postmarket=True, postmarket_price=92, postmarket_last_time_et="17:04"),
                         ["afterhours_flash"])
        ev = lab.event("afterhours_flash")
        self.assertEqual(ev["sub_kind"], "reversal")
        self.assertIn("方向反转", ev["message"])

    def test_24_early_close_moves_afterhours_window_and_buckets(self) -> None:
        h = datetime(2025, 11, 28, 13, 15, tzinfo=_NY)
        with patch.object(S, "get_us_regular_close_minute", return_value=13 * 60):
            self.assertTrue(S._is_us_afterhours_window_now(h))
        clock = ["12:50", "12:55", "13:00", "13:05"]
        index = pd.DatetimeIndex([datetime.fromisoformat("2025-11-28T" + c).replace(tzinfo=_NY) for c in clock])
        df = pd.DataFrame(dict(Open=[100, 101, 102, 103], Low=[100, 101, 102, 103], High=[100, 101, 102, 103],
                               Close=[100, 101, 102, 103], Volume=1000), index=index)
        with patch("src.core.trading_calendar.get_us_regular_close_minute", return_value=13 * 60):
            snap = analyze_us_intraday_bars(df, now_et=h)
        self.assertEqual(snap["regular_price"], 101)
        self.assertTrue(snap["has_postmarket"])

    def test_03_fifteen_minute_return_needs_a_real_anchor_and_bar_start_labels(self) -> None:
        def metrics(clock, prices, now):
            index = pd.DatetimeIndex([datetime.fromisoformat(_DAY + "T" + c).replace(tzinfo=_NY) for c in clock])
            df = pd.DataFrame(dict(Open=prices, Low=prices, High=prices, Close=prices, Volume=1000), index=index)
            return analyze_us_intraday_bars(df, now_et=datetime.fromisoformat(_DAY + "T" + now).replace(tzinfo=_NY))

        gap = metrics(["09:30", "09:35", "09:40", "10:55"], [100, 102, 104, 104], "11:00")
        self.assertIsNone(gap["return_15m_pct"])
        early = metrics(["09:30", "09:35", "09:40"], [100, 102, 104], "09:44")
        self.assertTrue(early["tail_bar_is_partial"])
        self.assertEqual(early["completed_regular_bars"], 2)
        full = metrics(["10:30", "10:35", "10:40", "10:45", "10:50"], [100, 101, 102, 103, 104], "10:55")
        self.assertEqual(full["return_15m_pct"], round((104 - 101) / 101 * 100, 2))

    def test_17_news_ranking_conflict_and_undated(self) -> None:
        from src.search_service import SearchResponse, SearchResult

        sentinel = self.lab().sentinel
        self.cfg.has_search_capability_enabled = lambda: True
        svc = MagicMock()
        svc.is_available = True

        def check(items):
            svc.search_stock_news.return_value = SearchResponse(_SYM, items, "fixture")
            with patch.object(sentinel, "_get_news_search_service", return_value=svc), \
                 patch.object(S, "get_config", return_value=self.cfg), \
                 patch.object(S, "get_market_today", return_value=_T.date()), \
                 patch("src.search_service._market_now_ts", return_value=_T.timestamp()):
                return sentinel._check_breaking_headline(_SYM, "Nvidia", {}, allow_quota_search=False)

        def item(title, ts, source="fixture"):
            return SearchResult(title, "more", "https://example.invalid/x", source, _DAY if ts else None, ts)

        self.assertIsNone(check([item("NVDA earnings guidance cut", None)]))
        conflict = check([item("NVDA earnings guidance raised", _T.timestamp() - 150),
                          item("NVDA earnings guidance cut", _T.timestamp() - 60)])
        self.assertTrue(conflict.startswith("NVDA earnings guidance cut"))
        self.assertIn("方向不同", conflict)
        official = check([item("NVDA wins $3B contract", _T.timestamp() - 30, "CNBC"),
                          item("NVDA files 8-K raising guidance", _T.timestamp() - 300, "SEC")])
        self.assertTrue(official.startswith("NVDA files 8-K"))


class DecisionStage1Test(unittest.TestCase):
    @staticmethod
    def _make(score=70, trend="看多", advice="买入", action="buy", held=None, **kw):
        result = AnalysisResult("AAA", "AAA", score, trend, advice, action, model_used="offline", **kw)
        return normalize_analysis_result_signals(result, has_position=held)

    def test_held_stop_loss_stays_sell(self) -> None:
        r = self._make(50, "震荡", "止损", "sell", held=True)
        self.assertEqual((r.decision_type, r.operation_advice), ("sell", "止损"))

    def test_flat_exit_advice_becomes_avoidance_hold(self) -> None:
        r = self._make(25, "看空", "清仓", "sell", held=False,
                       dashboard={"core_conclusion": {"position_advice": {"no_position": "x", "has_position": "y"}}})
        self.assertEqual((r.decision_type, r.operation_advice), ("hold", "观望"))
        self.assertIn("空仓回避", r.dashboard["core_conclusion"]["position_advice"]["no_position"])
        again = normalize_analysis_result_signals(r)
        self.assertEqual((again.decision_type, again.trend_prediction), ("hold", r.trend_prediction))

    def test_buy_with_wait_text_waits(self) -> None:
        r = self._make(70, "看多", "观望", "buy")
        self.assertEqual((r.decision_type, r.operation_advice), ("hold", "观望"))
        self.assertLessEqual(r.sentiment_score, 59)

    def test_thin_premarket_gap_bans_buy_and_records_guard(self) -> None:
        q = GeminiAnalyzer._compute_us_quant_anchor({
            "code": "AAA", "market": "us", "market_session": "pre_market",
            "today": {"close": 100, "ma5": 99, "ma10": 96, "ma20": 94},
            "extended_session": {"has_premarket": True, "premarket_gap_pct": 4, "premarket_rvol": 0.5},
        })
        r = self._make()
        GeminiAnalyzer._apply_us_quant_anchor_guardrail(r, q, has_position=False)
        self.assertEqual(r.decision_type, "hold")
        self.assertEqual(r.dashboard["entry_guard"]["kind"], "thin_pm_gap")

    def test_missing_factors_get_no_confirmation_bonus(self) -> None:
        q = GeminiAnalyzer._compute_us_quant_anchor({
            "code": "AAA", "market": "us", "today": {"close": 100, "ma5": 99, "ma10": 96, "ma20": 94},
        })
        self.assertEqual(q["parts"]["trend"], 22.0)
        self.assertIn("MA50", q["missing_factors"])
        self.assertIn("资金流", q["missing_factors"])

    def test_plan_reward_risk_recomputed_and_invalid_order_flagged(self) -> None:
        r = self._make(dashboard={"battle_plan": {"trade_plan": {"entry_low": 100, "entry_high": 100,
                                                                 "stop_loss": 95, "target_1": 101}}})
        apply_trade_plan_fallback(r, dict(ready=True, entry_low=100, entry_high=100, stop_loss=95, target_1=110,
                                          risk_reward=2))
        plan = r.dashboard["battle_plan"]["trade_plan"]
        self.assertEqual(plan["risk_reward"], 0.2)
        bad = self._make(dashboard={"battle_plan": {"trade_plan": {"entry_low": 100, "entry_high": 100,
                                                                   "stop_loss": 110, "target_1": 90}}})
        apply_trade_plan_fallback(bad, dict(ready=True))
        apply_trade_plan_fallback(bad, dict(ready=True, entry_low=100, entry_high=100))
        self.assertEqual(bad.dashboard["battle_plan"]["trade_plan"]["plan_invalid"], "level_order")
        self.assertIsNone(bad.dashboard["battle_plan"]["trade_plan"]["risk_reward"])

    def test_invalid_plan_pauses_intraday_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tracker = MagicMock()
            tracker.get_position.return_value = {"has_position": False, "status": "flat"}
            sentinel = S.IntradaySentinelService(str(Path(tmp) / "w.json"), tracker, MagicMock(), MagicMock())
            result = SimpleNamespace(decision_type="buy", operation_advice="买入", current_price=100, query_id="q",
                                     numeric_issues=["target_order_invalid"],
                                     dashboard={"battle_plan": {"intraday_watch": {"breakout_buy": 101, "hard_stop": 110}}})
            entry = sentinel.register_analysis_watch(_SYM, "Nvidia", result, trading_day=_DAY)
        self.assertIsNone(entry["breakout_buy"])
        self.assertEqual(entry["entry_paused"], "target_order_invalid")

    def test_relative_strength_flat_close_is_zero(self) -> None:
        history = [dict(close=x) for x in [80, 100] + [110] * 19]
        self.assertEqual(compute_relative_strength(history, 110, benchmark_return_20d=10)["excess_20d"], 0.0)
        dated = [dict(date=f"2025-02-{i + 1:02d}", close=x) for i, x in enumerate([80, 100] + [110] * 19)]
        same_day = compute_relative_strength(dated, 111, benchmark_return_20d=10, current_date="2025-02-21")
        self.assertEqual(same_day["stock_return_20d"], round((111 / 80 - 1) * 100, 2))


class CalibrationStage1Test(unittest.TestCase):
    def _service(self, **cfg):
        config = SimpleNamespace(backtest_enabled=True, analysis_learning_model_enabled=False,
                                 analysis_learning_label_band_pct=2.0, **cfg)
        from src.storage import DatabaseManager

        with patch.object(AnalysisCalibrationService, "_load_small_model", return_value=None):
            service = AnalysisCalibrationService(db_manager=MagicMock(spec=DatabaseManager), config=config)
        return service

    @staticmethod
    def _flip_to_buy(service):
        profile = MagicMock()
        profile.suggested_signal = "buy"
        profile.applied = True
        profile.score_adjustment = 9
        profile.reason = "x"
        profile.best_alternative_stats = None
        profile.current_signal_stats = None
        profile.source_scope = "全局"
        profile.samples = 30
        profile.to_dict.side_effect = lambda: {"applied": profile.applied, "suggested_signal": "buy",
                                               "current_signal": "hold", "reason": profile.reason}
        return patch.object(service, "_build_profile", return_value=profile)

    def _hold_result(self, **dashboard):
        return AnalysisResult("AAA", "AAA", 56, "震荡", "观望", "hold", model_used="offline", success=True,
                              dashboard=dashboard or {})

    def test_default_is_record_only(self) -> None:
        service = self._service()
        with self._flip_to_buy(service), patch.object(service, "_calibration_is_helping", return_value=True):
            r = service.calibrate_result(self._hold_result(), {"position_context": {"status": "flat"}})
        self.assertEqual((r.decision_type, r.sentiment_score), ("hold", 56))
        info = r.calibration_info
        self.assertTrue(info["record_only"])
        self.assertFalse(info["applied"])
        self.assertEqual(info["candidate"]["signal"], "buy")
        self.assertEqual(info["final"]["signal"], "hold")

    def test_enabled_calibration_cannot_override_buy_ban(self) -> None:
        service = self._service(analysis_calibration_apply_enabled=True)
        result = self._hold_result(entry_guard={"kind": "gap_and_fade"})
        with self._flip_to_buy(service), patch.object(service, "_calibration_is_helping", return_value=True):
            r = service.calibrate_result(result, {"position_context": {"status": "flat"}})
        self.assertEqual(r.decision_type, "hold")
        self.assertTrue(any("买入禁令" in b for b in r.calibration_info["blocked_by"]))

    def test_enabled_calibration_without_evidence_stays_record_only(self) -> None:
        service = self._service(analysis_calibration_apply_enabled=True, analysis_learning_min_samples=20)
        with self._flip_to_buy(service), \
             patch("src.services.analysis_calibration_service.BacktestService.get_summary", return_value=None):
            r = service.calibrate_result(self._hold_result(), {"position_context": {"status": "flat"}})
        self.assertEqual(r.decision_type, "hold")
        self.assertTrue(r.calibration_info["record_only"])

    def test_model_gate_requires_beating_majority_and_raw_signal(self) -> None:
        gate = AnalysisCalibrationService._model_passes_gate
        self.assertFalse(gate(accuracy=0.2, count=5, baseline=0.6, raw_accuracy=None, min_count=12))
        self.assertFalse(gate(accuracy=0.7, count=5, baseline=0.5, raw_accuracy=None, min_count=12))
        self.assertFalse(gate(accuracy=0.6, count=20, baseline=0.6, raw_accuracy=None, min_count=12))
        self.assertFalse(gate(accuracy=0.65, count=20, baseline=0.5, raw_accuracy=0.7, min_count=12))
        self.assertTrue(gate(accuracy=0.72, count=20, baseline=0.5, raw_accuracy=0.6, min_count=12))


if __name__ == "__main__":
    unittest.main()
