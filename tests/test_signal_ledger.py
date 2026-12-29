# -*- coding: utf-8 -*-
"""Signal ledger: every sentinel alert is recorded after sending, and recording never affects alerts."""
import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, PropertyMock, patch
from zoneinfo import ZoneInfo

try:
    import litellm  # noqa: F401
except ModuleNotFoundError:
    sys.modules["litellm"] = MagicMock()
if "json_repair" not in sys.modules:
    sys.modules["json_repair"] = MagicMock()

from src.analyzer import AnalysisResult  # noqa: E402
from src.config import Config  # noqa: E402
from src.repositories.portfolio_repo import PortfolioRepository  # noqa: E402
from src.services import signal_ledger_service as ledger  # noqa: E402
from src.services.intraday_sentinel_service import IntradaySentinelService  # noqa: E402
from tests._sentinel_clock import attach_fresh_quote_clock  # noqa: E402
from src.services.portfolio_service import PortfolioService  # noqa: E402
from src.services.position_tracker_service import PositionTrackerService  # noqa: E402
from src.storage import DatabaseManager, SentinelAlertLog  # noqa: E402

_NY = ZoneInfo("America/New_York")
DAY = date(2026, 12, 18)


def _snap(**overrides):
    snap = {
        "status": "ok",
        "has_regular": True,
        "regular_price": 140.5,
        "regular_change_pct": 2.5,
        "regular_high": 140.8,
        "regular_low": 137.2,
        "intraday_vwap": 139.6,
        "above_intraday_vwap": True,
        "intraday_rvol": 2.0,
        "minutes_since_open": 15,
        "last_bar_is_green": True,
        "last_bar_lower_wick_ratio": 0.2,
        "return_15m_pct": 1.1,
    }
    snap.update(overrides)
    return snap


def _analysis(breakout=140.0, query_id="q-morning"):
    watch = {
        "playbook_mode": "gap_and_go",
        "pullback_buy_low": 136.0,
        "pullback_buy_high": 137.0,
        "hard_stop": 134.5,
        "take_profit_1": 146.0,
        "min_rvol": 1.3,
    }
    if breakout is not None:
        watch["breakout_buy"] = breakout
    res = AnalysisResult(
        code="NVDA", name="NVIDIA", sentiment_score=82, trend_prediction="看多",
        operation_advice="买入", decision_type="buy",
        dashboard={"core_conclusion": {"one_sentence": "x"}, "battle_plan": {"intraday_watch": watch}},
    )
    res.query_id = query_id
    return res


class SignalLedgerSentinelTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        db_path = os.path.join(self.tmp.name, "ledger.db")
        env_file = Path(self.tmp.name) / ".env"
        env_file.write_text(f"STOCK_LIST=NVDA,AAPL\nDATABASE_PATH={db_path}\n", encoding="utf-8")
        self._env_backup = {k: os.environ.get(k) for k in ("ENV_FILE", "DATABASE_PATH")}
        os.environ["ENV_FILE"] = str(env_file)
        os.environ["DATABASE_PATH"] = db_path
        Config.reset_instance()
        DatabaseManager.reset_instance()
        self.db = DatabaseManager.get_instance()
        self.tracker = PositionTrackerService(portfolio_service=PortfolioService(repo=PortfolioRepository(db_manager=self.db)))
        self.fetcher = MagicMock()
        self.fetcher.get_us_macro_and_index_context.return_value = {
            "status": "ok", "indices": {"QQQ": {"change_pct": 0.8}}, "broad_market_selloff": False,
        }
        self.notifier = MagicMock()
        self.notifier._is_telegram_configured.return_value = True
        self.notifier.send_telegram_with_keyboard.return_value = True
        self.sentinel = IntradaySentinelService(
            state_path=os.path.join(self.tmp.name, "watch.json"),
            position_tracker=self.tracker,
            fetcher_manager=self.fetcher,
            notifier=self.notifier,
        )
        # 夹具快照不带 K 线时间：按评估时刻补成"5 分钟前的已完成 K 线"（见 tests/_sentinel_clock.py）
        attach_fresh_quote_clock(self.sentinel)
        self.cfg = MagicMock()
        self.cfg.stock_list = ["NVDA"]
        self.cfg.intraday_anomaly_pct = 3.0
        self.cfg.has_search_capability_enabled.return_value = False
        self._patches = [
            patch("src.services.intraday_sentinel_service.get_config", return_value=self.cfg),
            patch("src.services.intraday_sentinel_service.get_market_today", return_value=DAY),
            patch("src.services.position_tracker_service.get_market_today", return_value=DAY),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in self._patches:
            p.stop()
        DatabaseManager.reset_instance()
        Config.reset_instance()
        for key, value in self._env_backup.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()

    def _rows(self):
        with self.db.get_session() as session:
            return session.query(SentinelAlertLog).order_by(SentinelAlertLog.id).all()

    def _breakout(self):
        self.sentinel.register_analysis_watch("NVDA", "NVIDIA", _analysis(), trading_day=DAY.isoformat())
        self.fetcher.get_us_extended_session.return_value = _snap()
        return self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 18, 9, 45, tzinfo=_NY))

    def test_breakout_alert_is_recorded_with_what_the_user_saw(self) -> None:
        events = self._breakout()
        self.assertEqual([e["kind"] for e in events], ["breakout_buy"])
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row.symbol, row.kind, row.trading_day), ("NVDA", "breakout_buy", "2026-12-18"))
        # 账本时刻为本股实际判断完成的时刻（轮次开始 + 本轮已耗时），轮次开始时刻另存在 details 里
        round_start = datetime(2026, 12, 18, 14, 45)
        self.assertTrue(round_start <= row.triggered_at_utc < round_start + timedelta(seconds=60))
        self.assertEqual(row.message, events[0]["message"])
        self.assertAlmostEqual(row.price, 140.5)
        details = json.loads(row.details_json)
        self.assertEqual(details["round_started_et"], "2026-12-18T09:45:00-05:00")
        self.assertEqual(details["timing_basis"], "decision")
        self.assertIn(f"${details['shown_stop']:.2f}", row.message)
        self.assertIn(f"${details['shown_target']:.2f}", row.message)
        self.assertEqual((details["reg_high"], details["reg_low"], details["intraday_rvol"]), (140.8, 137.2, 2.0))
        self.assertEqual(row.trigger_level_origin, "analysis")
        self.assertEqual(row.source_query_id, "q-morning")
        self.assertIs(row.sent_with_keyboard, True)
        self.assertIs(row.sent_broadcast, False)
        self.assertEqual(row.buttons_mode, "entry_buy")
        self.assertIn('"breakout_buy": 140.0', row.watch_before_json)

    def test_hard_stop_alert_records_shown_stop_and_trail(self) -> None:
        self._breakout()
        self.tracker.record_buy("NVDA", price=140.5, quantity=10)
        self.sentinel.on_position_changed("NVDA", self.tracker.get_position("NVDA"), trading_day=DAY.isoformat())
        stop_line = self.sentinel.get_watch_for_symbol("NVDA", trading_day=DAY.isoformat())["hard_stop"]
        self.fetcher.get_us_extended_session.return_value = _snap(
            regular_price=round(stop_line - 0.5, 2), regular_change_pct=-3.2,
            intraday_vwap=round(stop_line + 1.5, 2), above_intraday_vwap=False, return_15m_pct=-1.5,
        )
        events = self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 18, 10, 30, tzinfo=_NY))
        self.assertEqual([e["kind"] for e in events], ["hard_stop"])
        row = self._rows()[-1]
        details = json.loads(row.details_json)
        self.assertAlmostEqual(details["shown_stop"], stop_line)
        self.assertAlmostEqual(details["avg_cost"], 140.5)
        self.assertIsNotNone(row.trail_before_json)
        self.assertIsNone(row.trigger_level_origin)

    def test_snapshot_without_range_keys_still_alerts_and_records(self) -> None:
        self.sentinel.register_analysis_watch("NVDA", "NVIDIA", _analysis(), trading_day=DAY.isoformat())
        snap = _snap()
        snap.pop("regular_high")
        snap.pop("regular_low")
        self.fetcher.get_us_extended_session.return_value = snap
        events = self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 18, 9, 45, tzinfo=_NY))
        self.assertEqual([e["kind"] for e in events], ["breakout_buy"])
        details = json.loads(self._rows()[0].details_json)
        self.assertIsNone(details["reg_high"])

    def test_tier3_trailing_alert_records_sub_kind_and_shown_stop(self) -> None:
        self.sentinel.register_analysis_watch("NVDA", "NVIDIA", _analysis(), trading_day=DAY.isoformat())
        self.tracker.record_buy("NVDA", price=100.0, quantity=10)
        self.sentinel.on_position_changed("NVDA", self.tracker.get_position("NVDA"), trading_day=DAY.isoformat())
        self.fetcher.get_us_extended_session.return_value = _snap(regular_price=115.0, intraday_vwap=112.0,
                                                                  regular_high=115.5, regular_low=108.0)
        events = self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 18, 11, 0, tzinfo=_NY))
        self.assertEqual([(e["kind"], e.get("sub_kind")) for e in events], [("trailing_stop_up", "tier3")])
        row = self._rows()[-1]
        self.assertEqual(row.sub_kind, "tier3")
        details = json.loads(row.details_json)
        self.assertIn(f"${details['shown_stop']:.2f}", row.message)
        self.assertAlmostEqual(details["peak_price"], 115.0)

    def _holding_alert(self, price, analysis=None):
        self.sentinel.register_analysis_watch("NVDA", "NVIDIA", analysis or _analysis(), trading_day=DAY.isoformat())
        self.tracker.record_buy("NVDA", price=100.0, quantity=10)
        self.sentinel.on_position_changed("NVDA", self.tracker.get_position("NVDA"), trading_day=DAY.isoformat())
        self.fetcher.get_us_extended_session.return_value = _snap(regular_price=price, intraday_vwap=price - 1.0,
                                                                  regular_high=price + 0.5, regular_low=99.0)
        events = self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 18, 11, 0, tzinfo=_NY))
        rows = self._rows()
        return events, (rows[-1] if rows else None)

    def test_tier2_trailing_alert(self) -> None:
        events, row = self._holding_alert(109.0)  # peak +9%, TP1 146 not reached
        self.assertEqual([(e["kind"], e.get("sub_kind")) for e in events], [("trailing_stop_up", "tier2")])
        details = json.loads(row.details_json)
        self.assertEqual(row.sub_kind, "tier2")
        self.assertIn(f"${details['shown_stop']:.2f}", row.message)

    def test_breakeven_guard_alert(self) -> None:
        events, row = self._holding_alert(105.0)  # +5%: breakeven guard
        self.assertEqual([e["kind"] for e in events], ["breakeven_guard"])
        details = json.loads(row.details_json)
        self.assertIn(f"${details['shown_stop']:.2f}", row.message)
        self.assertAlmostEqual(details["avg_cost"], 100.0)

    def test_take_profit_alert_records_updated_stop(self) -> None:
        # No entry levels: registration would otherwise lift TP1 above the pullback/breakout levels
        analysis = _analysis(breakout=None)
        plan = analysis.dashboard["battle_plan"]["intraday_watch"]
        plan.pop("pullback_buy_low")
        plan.pop("pullback_buy_high")
        plan["take_profit_1"] = 106.0
        events, row = self._holding_alert(106.5, analysis)
        self.assertEqual([e["kind"] for e in events], ["take_profit_1"])
        details = json.loads(row.details_json)
        self.assertIn(f"${details['shown_target']:.2f}", row.message)
        self.assertIn(f"${details['shown_stop']:.2f}", row.message)  # the raised stop shown in the message

    def test_afterhours_flash_is_recorded(self) -> None:
        self.fetcher.get_us_extended_session.return_value = {
            "status": "ok", "has_regular": True, "has_postmarket": True, "session_date": "2026-12-18",
            "regular_price": 140.0, "postmarket_price": 150.0,
        }
        self.fetcher.get_us_institutional_signals.return_value = {}
        with patch.object(self.sentinel, "_check_breaking_headline", return_value=None):
            events = self.sentinel._check_afterhours_shocks(
                symbols=["NVDA"], live_positions={}, trading_day="2026-12-18", now_ts=1.0,
                now_et=datetime(2026, 12, 18, 16, 30, tzinfo=_NY),
            )
        self.assertEqual([e["kind"] for e in events], ["afterhours_flash"])
        row = self._rows()[-1]
        self.assertEqual((row.kind, row.trading_day), ("afterhours_flash", "2026-12-18"))
        self.assertEqual(row.triggered_at_utc, datetime(2026, 12, 18, 21, 30))
        details = json.loads(row.details_json)
        self.assertEqual((details["post_price"], details["reg_close"], details["ah_gap_pct"]), (150.0, 140.0, 7.14))
        self.assertEqual(row.message, events[0]["message"])

    def test_database_failure_never_blocks_the_alert(self) -> None:
        with patch("src.storage.DatabaseManager.get_instance", side_effect=RuntimeError("db down")):
            events = self._breakout()
        self.assertEqual([e["kind"] for e in events], ["breakout_buy"])
        self.notifier.send_telegram_with_keyboard.assert_called_once()
        self.assertEqual(self._rows(), [])

    def test_ledger_disabled_writes_nothing(self) -> None:
        with patch.object(ledger, "ledger_enabled", return_value=False):
            events = self._breakout()
        self.assertEqual(len(events), 1)
        self.assertEqual(self._rows(), [])

    def test_earlier_symbol_is_recorded_even_if_later_symbol_crashes(self) -> None:
        self.cfg.stock_list = ["NVDA", "AAPL"]
        self.fetcher.get_us_extended_session.return_value = _snap()
        first = self.sentinel._build_event("NVDA", "pullback_buy", 140.5, "msg-nvda", buttons_mode="entry_buy",
                                           details={"shown_stop": 135.0})
        with patch.object(self.sentinel, "_evaluate_symbol", side_effect=[[first], RuntimeError("boom")]):
            with self.assertRaises(RuntimeError):
                self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 18, 9, 45, tzinfo=_NY))
        rows = self._rows()
        self.assertEqual([(r.symbol, r.message) for r in rows], [("NVDA", "msg-nvda")])

    def test_dispatch_survives_notifier_construction_failure(self) -> None:
        event = self.sentinel._build_event("NVDA", "pullback_buy", 1.0, "hello", buttons_mode="entry_buy", details={})
        with patch.object(IntradaySentinelService, "notifier", new_callable=PropertyMock, side_effect=RuntimeError("x")):
            self.sentinel._dispatch_alert(event)
        self.assertIs(event["sent_with_keyboard"], False)
        self.assertIs(event["sent_broadcast"], False)

    def test_build_event_without_ledger_args_is_unchanged(self) -> None:
        event = self.sentinel._build_event("NVDA", "hard_stop", 1.0, "m", buttons_mode="holding_exit")
        self.assertEqual(set(event), {"symbol", "kind", "price", "message", "inline_keyboard"})

    def test_cleared_position_marks_unrestored_breakout_as_rule_based(self) -> None:
        self.sentinel.register_analysis_watch("NVDA", "NVIDIA", _analysis(breakout=None), trading_day=DAY.isoformat())
        before = self.sentinel.get_watch_for_symbol("NVDA", trading_day=DAY.isoformat())
        self.assertEqual(before["level_origin"], {"breakout_buy": "none", "pullback": "analysis"})
        self.tracker.record_buy("NVDA", price=140.0, quantity=10)
        self.sentinel.on_position_changed("NVDA", self.tracker.get_position("NVDA"), trading_day=DAY.isoformat())
        cleared = self.tracker.record_sell("NVDA", price=141.0, quantity=10)
        watch = self.sentinel.on_position_changed("NVDA", cleared, trading_day=DAY.isoformat())
        self.assertEqual(watch["level_origin"]["breakout_buy"], "bootstrap")
        self.assertEqual(watch["level_origin"]["pullback"], "analysis")
        self.assertEqual(watch["source_query_id"], "q-morning")

    def test_emergency_diagnosis_reports_fallback(self) -> None:
        meta = {}
        fake = MagicMock()
        fake.return_value.is_available.return_value = False
        request = {
            "sym": "NVDA", "raw_name": "NVIDIA", "price": 1.0, "chg_text": "+1%", "ret_15m": -2.0,
            "vwap": 1.0, "above_vwap": False, "rvol_text": "1.0x", "index_text": "大盘指数数据缺失",
            "pos": {}, "headline": None, "allowed_actions": ["observe"], "plan": {},
        }
        with patch("src.analyzer.GeminiAnalyzer", fake):
            text = self.sentinel._build_emergency_diagnosis(request, meta=meta)
        # 模型不可用时用户侧不再显示"AI 急诊"，并写明是规则诊断
        self.assertIn("盘中异动诊断", text)
        self.assertNotIn("AI急诊", text)
        self.assertIn("规则诊断（模型不可用）", text)
        self.assertIs(meta["ai_fallback"], True)


class SignalLedgerRowTest(unittest.TestCase):
    def test_entry_alert_without_level_origin_is_unknown(self) -> None:
        row = ledger.build_row({"symbol": "brk-b", "kind": "breakout_buy", "price": "12.5",
                                "ledger_watch_before": {"breakout_buy": 13.0}})
        self.assertEqual(row["trigger_level_origin"], "unknown")
        self.assertIsNone(row["sent_with_keyboard"])
        self.assertAlmostEqual(row["price"], 12.5)

    def test_unserializable_event_is_skipped_others_written(self) -> None:
        class Bad:
            def __str__(self):
                raise ValueError("no")

        good = {"symbol": "NVDA", "kind": "hard_stop", "message": "ok", "details": {}}
        bad = {"symbol": "NVDA", "kind": "hard_stop", "message": "bad", "details": {"x": Bad()}}
        written = []
        fake_db = MagicMock()
        fake_db._run_write_transaction.side_effect = lambda worker, **_: written.append(worker) or 1
        with patch("src.storage.DatabaseManager.get_instance", return_value=fake_db), \
             patch.object(ledger, "ledger_enabled", return_value=True):
            count = ledger.record_sentinel_alerts([bad, good], {})
        self.assertEqual(count, 1)

    def test_slow_writes_exhaust_round_budget(self) -> None:
        state = {}
        fake_db = MagicMock()
        fake_db._run_write_transaction.return_value = 1
        ticks = [0.0, ledger.ROUND_TIME_BUDGET_S + 1.0]
        with patch("src.storage.DatabaseManager.get_instance", return_value=fake_db), \
             patch.object(ledger, "ledger_enabled", return_value=True), \
             patch.object(ledger, "_monotonic", side_effect=lambda: ticks.pop(0) if ticks else 99.0):
            self.assertEqual(ledger.record_sentinel_alerts([{"symbol": "A", "kind": "hard_stop"}], state), 1)
        self.assertTrue(state["db_failed"])
        self.assertIn("耗时", state["stop_reason"])
        with patch.object(ledger, "ledger_enabled", return_value=True):
            self.assertEqual(ledger.record_sentinel_alerts([{"symbol": "B", "kind": "hard_stop"}], state), 0)

    def test_round_flag_skips_after_first_db_failure(self) -> None:
        state = {}
        with patch("src.storage.DatabaseManager.get_instance", side_effect=RuntimeError("down")) as gi, \
             patch.object(ledger, "ledger_enabled", return_value=True):
            ledger.record_sentinel_alerts([{"symbol": "A", "kind": "hard_stop"}], state)
            ledger.record_sentinel_alerts([{"symbol": "B", "kind": "hard_stop"}], state)
        self.assertTrue(state["db_failed"])
        self.assertEqual(gi.call_count, 1)


if __name__ == "__main__":
    unittest.main()
