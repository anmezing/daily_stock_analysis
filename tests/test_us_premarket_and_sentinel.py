# -*- coding: utf-8 -*-
"""Comprehensive tests for US pre-market metrics, anti-missing-out trade plans,
PositionTrackerService, IntradaySentinelService, and TelegramBotPoller."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pandas as pd

try:
    import litellm  # noqa: F401
except ModuleNotFoundError:
    sys.modules["litellm"] = MagicMock()
if "json_repair" not in sys.modules:
    sys.modules["json_repair"] = MagicMock()

from bot.platforms.telegram_poller import TelegramBotPoller
from data_provider.base import canonical_stock_code
from src.analyzer import AnalysisResult, GeminiAnalyzer, validate_result_numbers
from src.config import Config
from src.core.config_manager import ConfigManager
from src.core.trade_plan import apply_trade_plan_fallback, build_trade_plan
from src.core.us_intraday_metrics import (
    _to_yf_us_symbol,
    analyze_us_intraday_bars,
    compute_daily_money_flow,
    summarize_options_chain_frames,
)
from src.notification_sender.telegram_sender import TelegramSender
from src.repositories.portfolio_repo import PortfolioRepository
from src.services.intraday_sentinel_service import IntradaySentinelService, _is_us_regular_open_now
from tests._sentinel_clock import attach_fresh_quote_clock
from src.services.portfolio_service import PortfolioService
from src.services.position_tracker_service import PositionTrackerService
from src.storage import DatabaseManager

_NY_TZ = ZoneInfo("America/New_York")


def _build_5m_prepost_dataframe() -> pd.DataFrame:
    """Build 3 prior days + today's pre-market (08:30–08:45 ET) 5m bars."""
    rows = []
    index = []
    # 3 prior trading days with normal pre-market volume (10,000 per bar) and regular close 130.0
    for day in (15, 16, 17):
        for minute in (30, 35, 40, 45):
            ts = datetime(2026, 12, day, 8, minute, tzinfo=_NY_TZ)
            index.append(ts)
            rows.append({"Open": 129.0, "High": 129.5, "Low": 128.8, "Close": 129.2, "Volume": 10_000})
        for minute in (30, 35, 40, 45, 50):
            ts = datetime(2026, 12, day, 9, minute, tzinfo=_NY_TZ)
            index.append(ts)
            rows.append({"Open": 129.5, "High": 130.5, "Low": 129.0, "Close": 130.0, "Volume": 50_000})

    # Today (Dec 18) pre-market: strong gap up to 139.8 (+7.54%), 3x pre-market volume (30,000 per bar)
    for idx_m, minute in enumerate((30, 35, 40, 45)):
        ts = datetime(2026, 12, 18, 8, minute, tzinfo=_NY_TZ)
        price = 138.0 + idx_m * 0.6  # ends at 139.8
        index.append(ts)
        rows.append(
            {
                "Open": price - 0.2,
                "High": price + 0.4,
                "Low": price - 0.3,
                "Close": price,
                "Volume": 30_000,
            }
        )
    return pd.DataFrame(rows, index=pd.DatetimeIndex(index))


class TestUSIntradayAndFlowMetrics(unittest.TestCase):
    def test_compute_daily_money_flow_detects_buying_vs_selling(self) -> None:
        # Buying dominance: up days have 3x volume and close near highs
        bull_bars = []
        price = 100.0
        for i in range(22):
            if i % 3 == 0:
                price -= 0.5
                bull_bars.append({"high": price + 0.6, "low": price - 0.1, "close": price, "volume": 100_000})
            else:
                price += 1.2
                bull_bars.append({"high": price + 0.1, "low": price - 1.0, "close": price, "volume": 350_000})

        bull_flow = compute_daily_money_flow(bull_bars)
        self.assertEqual(bull_flow["status"], "ok")
        self.assertEqual(bull_flow["flow_bias"], "buying")
        self.assertGreater(bull_flow["up_down_volume_ratio"], 2.0)
        self.assertGreater(bull_flow["cmf_20d"], 0.1)

        # Insufficient bars handled gracefully
        self.assertEqual(compute_daily_money_flow([{"close": 10, "volume": 100}])["status"], "insufficient_data")

    def test_analyze_us_intraday_bars_computes_premarket_gap_vwap_and_rvol(self) -> None:
        df_5m = _build_5m_prepost_dataframe()
        now_et = datetime(2026, 12, 18, 8, 46, tzinfo=_NY_TZ)
        snap = analyze_us_intraday_bars(df_5m, now_et=now_et)

        self.assertEqual(snap["status"], "ok")
        self.assertTrue(snap["has_premarket"])
        self.assertFalse(snap["has_regular"])
        self.assertAlmostEqual(snap["prev_regular_close"], 130.0)
        self.assertAlmostEqual(snap["premarket_price"], 139.8)
        self.assertAlmostEqual(snap["premarket_gap_pct"], 7.54, places=2)
        self.assertAlmostEqual(snap["premarket_rvol"], 3.0, places=2)
        self.assertTrue(snap["above_premarket_vwap"])
        self.assertLess(snap["premarket_vwap"], snap["premarket_price"])

    def test_summarize_options_chain_finds_call_and_put_walls(self) -> None:
        calls = pd.DataFrame(
            [
                {"strike": 135.0, "volume": 2000, "openInterest": 4000},
                {"strike": 145.0, "volume": 8000, "openInterest": 25000},
                {"strike": 200.0, "volume": 100, "openInterest": 50000},  # >1.30x spot filtered out
            ]
        )
        puts = pd.DataFrame(
            [
                {"strike": 130.0, "volume": 3000, "openInterest": 18000},
                {"strike": 138.0, "volume": 1500, "openInterest": 3000},
            ]
        )
        summary = summarize_options_chain_frames([calls], [puts], spot_price=139.0, expirations=["2026-12-25"])
        self.assertEqual(summary["status"], "ok")
        self.assertEqual(summary["call_wall"], 145.0)
        self.assertEqual(summary["put_wall"], 130.0)
        self.assertLess(summary["put_call_volume_ratio"], 0.7)
        self.assertIn("偏多", summary["sentiment_label"])


class TestGapAndGoPlanAndPrompt(unittest.TestCase):
    def test_gap_and_go_plan_does_not_force_waiting_for_ma10_pullback(self) -> None:
        history = [
            {"date": f"2026-11-{i + 1:02d}", "open": 125.0, "high": 128.0, "low": 123.0, "close": 126.0}
            for i in range(25)
        ]
        context = {
            "code": "NVDA",
            "market": "us",
            "today": {"close": 139.8, "ma5": 131.0, "ma10": 128.0, "ma20": 126.0},
            "history": history,
            "trend_analysis": {"trend_status": "多头排列"},
            "extended_session": {
                "status": "ok",
                "has_premarket": True,
                "prev_regular_close": 130.0,
                "premarket_price": 139.8,
                "premarket_high": 140.2,
                "premarket_low": 137.5,
                "premarket_vwap": 138.9,
                "above_premarket_vwap": True,
                "premarket_gap_pct": 7.54,
                "premarket_rvol": 2.8,
                "effective_price": 139.8,
            },
            "options_positioning": {"status": "ok", "call_wall": 145.0, "put_wall": 135.0},
            "position_context": {"status": "long", "has_position": True, "avg_cost": 132.0, "quantity": 50},
        }
        plan = build_trade_plan(context)
        self.assertTrue(plan["ready"])
        self.assertEqual(plan["playbook_mode"], "gap_and_go")
        # Entry zone is anchored near premarket VWAP (~138.9), NOT down at MA10 (128.0)!
        self.assertGreater(plan["entry_low"], 135.0)
        self.assertEqual(plan["breakout_entry"], 140.2)
        # Position is up >4% over cost 132.0, so stop_loss is at least breakeven (>132.0)
        self.assertGreaterEqual(plan["stop_loss"], 132.0)
        self.assertIn("无需死等 MA10 回踩", plan["buy_trigger"])
        self.assertIn("成本 132.00", plan["sell_trigger"])

        # Fallback populates intraday_watch onto AnalysisResult
        res = AnalysisResult(
            code="NVDA",
            name="NVIDIA",
            sentiment_score=84,
            trend_prediction="强烈看多",
            operation_advice="买入",
            decision_type="buy",
            dashboard={"battle_plan": {"sniper_points": {}, "trade_plan": {}}},
        )
        apply_trade_plan_fallback(res, plan)
        iw = res.dashboard["battle_plan"]["intraday_watch"]
        self.assertEqual(iw["playbook_mode"], "gap_and_go")
        self.assertEqual(iw["breakout_buy"], 140.2)
        self.assertEqual(iw["take_profit_1"], 145.0)

        # Prompt rendering includes premarket VWAP, RVOL, options walls, and holding cost without forbidden emojis
        with patch.object(GeminiAnalyzer, "_init_litellm", return_value=None):
            analyzer = GeminiAnalyzer()
        context["money_flow"] = {"status": "ok", "window_days": 20, "up_down_volume_ratio": 1.85, "cmf_20d": 0.142, "flow_label": "买盘主导"}
        context["us_macro_context"] = {
            "status": "ok",
            "macro": {"vix": {"value": 15.2, "change_pct": -3.1, "unit": ""}},
            "indices": {"QQQ": {"price": 510.2, "change_pct": 1.15, "is_premarket": True, "above_vwap": True}},
            "broad_market_selloff": False,
        }
        prompt = analyzer._format_prompt(context, "NVIDIA", news_context="news")
        self.assertIn("盘前同刻量比（Pre-market RVOL）", prompt)
        self.assertIn("2.80x", prompt)
        self.assertIn("Call Wall 阻力位", prompt)
        self.assertIn("145.00 美元", prompt)
        self.assertIn("成本均价：**132.00 USD**", prompt)
        self.assertNotIn("None", prompt)
        for forbidden in ("❓", "✅", "⚠️", "⚪", "❌"):
            self.assertNotIn(forbidden, prompt)

        # validate_result_numbers accepts premarket price even if today.close was yesterday's close
        res.dashboard["data_perspective"] = {"price_position": {"current_price": 139.8}}
        ctx_stale_today = dict(context, today={"close": 130.0})
        self.assertEqual(validate_result_numbers(res, ctx_stale_today), [])


class TestPositionTrackerSentinelAndTelegramClosedLoop(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        db_path = os.path.join(self.tmp.name, "test_dsa.db")
        self.watch_state_file = os.path.join(self.tmp.name, "intraday_watch.json")
        self.lease_file = os.path.join(self.tmp.name, "tg_lease.json")
        self.env_file = Path(self.tmp.name) / ".env"
        self.env_file.write_text(
            f"STOCK_LIST=NVDA,AAPL\nTELEGRAM_BOT_TOKEN=test-token\nTELEGRAM_CHAT_ID=998877\nDATABASE_PATH={db_path}\n",
            encoding="utf-8",
        )
        os.environ["ENV_FILE"] = str(self.env_file)
        os.environ["DATABASE_PATH"] = str(db_path)
        Config.reset_instance()
        DatabaseManager.reset_instance()

        self.db = DatabaseManager.get_instance()
        self.repo = PortfolioRepository(db_manager=self.db)
        self.portfolio = PortfolioService(repo=self.repo)
        self.tracker = PositionTrackerService(portfolio_service=self.portfolio)
        self.cfg_mgr = ConfigManager(env_path=self.env_file)

        self.mock_fetcher = MagicMock()
        self.mock_fetcher.get_us_macro_and_index_context.return_value = {
            "status": "ok",
            "indices": {"QQQ": {"price": 505.0, "change_pct": 0.8, "above_vwap": True}},
            "broad_market_selloff": False,
        }
        self.mock_notifier = MagicMock()
        self.mock_notifier._is_telegram_configured.return_value = True
        self.mock_notifier.send_telegram_with_keyboard.return_value = True

        self.sentinel = IntradaySentinelService(
            state_path=self.watch_state_file,
            position_tracker=self.tracker,
            fetcher_manager=self.mock_fetcher,
            notifier=self.mock_notifier,
        )
        # 夹具快照多数不带 K 线时间：按评估时刻补成"5 分钟前的已完成 K 线"（见 tests/_sentinel_clock.py）
        attach_fresh_quote_clock(self.sentinel)

    def tearDown(self) -> None:
        DatabaseManager.reset_instance()
        Config.reset_instance()
        os.environ.pop("ENV_FILE", None)
        os.environ.pop("DATABASE_PATH", None)
        self.tmp.cleanup()

    def test_position_tracker_weighted_avg_and_oversell_clamp(self) -> None:
        b1 = self.tracker.record_buy("NVDA", price=130.0, quantity=50)
        self.assertTrue(b1["has_position"])
        self.assertAlmostEqual(b1["avg_cost"], 130.0)

        b2 = self.tracker.record_buy("NVDA", price=140.0, quantity=50)
        self.assertAlmostEqual(b2["quantity"], 100.0)
        self.assertAlmostEqual(b2["avg_cost"], 135.0)

        # Overselling 500 shares when only 100 held clamps to 100 cleanly without corrupting snapshot replay
        s1 = self.tracker.record_sell("NVDA", price=148.5, quantity=500)
        self.assertTrue(s1["ok"])
        self.assertFalse(s1["has_position"])
        self.assertAlmostEqual(s1["filled_quantity"], 100.0)
        self.assertAlmostEqual(s1["realized_pnl_pct"], 10.0)

        # Verify PortfolioService full snapshot replay still succeeds without Oversell error
        snap = self.portfolio.get_portfolio_snapshot(cost_method="avg")
        self.assertEqual(snap["account_count"], 1)

        # Selling again when flat returns friendly no_position
        s2 = self.tracker.record_sell("NVDA", price=148.5, quantity=10)
        self.assertFalse(s2["ok"])
        self.assertEqual(s2["reason"], "no_position")

    def test_intraday_sentinel_filters_opening_noise_and_switches_on_telegram_buy(self) -> None:
        # Register morning watch rules for NVDA (flat)
        morning_res = AnalysisResult(
            code="NVDA",
            name="NVIDIA",
            sentiment_score=82,
            trend_prediction="看多",
            operation_advice="买入",
            decision_type="buy",
            dashboard={
                "core_conclusion": {"one_sentence": "突破盘前高点跟进"},
                "battle_plan": {
                    "intraday_watch": {
                        "playbook_mode": "gap_and_go",
                        "breakout_buy": 140.0,
                        "pullback_buy_low": 136.0,
                        "pullback_buy_high": 137.0,
                        "hard_stop": 134.5,
                        "take_profit_1": 146.0,
                        "min_rvol": 1.3,
                    }
                },
            },
        )
        day_dt = datetime(2026, 12, 18, 9, 35, tzinfo=_NY_TZ)
        self.sentinel.register_analysis_watch("NVDA", "NVIDIA", morning_res, trading_day="2026-12-18")

        fake_cfg = MagicMock()
        fake_cfg.stock_list = ["NVDA"]
        fake_cfg.intraday_anomaly_pct = 3.0
        fake_cfg.has_search_capability_enabled.return_value = False
        fake_cfg.telegram_chat_id = "998877"
        fake_cfg.telegram_bot_token = "test-token"
        fake_cfg.bot_admin_users = []

        with patch("src.services.intraday_sentinel_service.get_config", return_value=fake_cfg), \
             patch("src.services.intraday_sentinel_service.get_market_today", return_value=date(2026, 12, 18)), \
             patch("src.services.position_tracker_service.get_market_today", return_value=date(2026, 12, 18)), \
             patch("bot.platforms.telegram_poller.get_config", return_value=fake_cfg):
            # 1) 09:35 ET (minutes_since_open = 5 < 10): opening noise filter blocks premature entry
            self.mock_fetcher.get_us_extended_session.return_value = {
                "status": "ok",
                "has_regular": True,
                "regular_price": 140.5,
                "regular_change_pct": 2.5,
                "intraday_vwap": 139.6,
                "above_intraday_vwap": True,
                "intraday_rvol": 2.0,
                "minutes_since_open": 5,
                "last_bar_is_green": True,
                "last_bar_lower_wick_ratio": 0.2,
                "return_15m_pct": 1.1,
            }
            events_early = self.sentinel.check_once(force=True, now_et=day_dt)
            self.assertEqual(events_early, [])

            # 2) 09:45 ET (minutes_since_open = 15 >= 10): confirmed volume breakout fires once
            self.mock_fetcher.get_us_extended_session.return_value["minutes_since_open"] = 15
            events_confirm = self.sentinel.check_once(
                force=True,
                now_et=datetime(2026, 12, 18, 9, 45, tzinfo=_NY_TZ),
            )
            self.assertEqual(len(events_confirm), 1)
            self.assertEqual(events_confirm[0]["kind"], "breakout_buy")

            # Repeat sweep at 09:50 ET does NOT spam duplicate breakout alert
            events_repeat = self.sentinel.check_once(
                force=True,
                now_et=datetime(2026, 12, 18, 9, 50, tzinfo=_NY_TZ),
            )
            self.assertEqual(events_repeat, [])

            # 3) User confirms purchase via Telegram Bot inline button!
            poller = TelegramBotPoller(
                config=fake_cfg,
                position_tracker=self.tracker,
                sentinel=self.sentinel,
                lease_path=self.lease_file,
                config_manager=self.cfg_mgr,
            )
            with patch.object(poller, "_reply"), patch.object(poller, "_answer_callback"):
                # Unauthorized chat_id is completely ignored
                unauth_reply = poller.process_update(
                    {"message": {"chat": {"id": "111111"}, "text": "买 NVDA 140.5 50"}}
                )
                self.assertIsNone(unauth_reply)
                self.assertFalse(self.tracker.get_position("NVDA")["has_position"])

                # Authorized user sends natural Chinese buy command
                auth_reply = poller.process_update(
                    {"message": {"chat": {"id": "998877"}, "text": "买 NVDA 140.5 50"}}
                )
                self.assertIn("已记入买入 NVDA", auth_reply)
                self.assertIn("持仓护航模式", auth_reply)

            pos_now = self.tracker.get_position("NVDA")
            self.assertTrue(pos_now["has_position"])
            self.assertAlmostEqual(pos_now["avg_cost"], 140.5)

            # 4) Intraday drop below hard_stop & below VWAP immediately triggers hard_stop exit alert!
            watch_now = self.sentinel.get_watch_for_symbol("NVDA", trading_day="2026-12-18")
            stop_line = watch_now["hard_stop"]
            self.mock_fetcher.get_us_extended_session.return_value.update(
                {
                    "regular_price": round(stop_line - 0.5, 2),
                    "regular_change_pct": -3.2,
                    "intraday_vwap": round(stop_line + 1.5, 2),
                    "above_intraday_vwap": False,
                    "return_15m_pct": -1.5,
                }
            )
            events_stop = self.sentinel.check_once(
                force=True,
                now_et=datetime(2026, 12, 18, 10, 30, tzinfo=_NY_TZ),
            )
            self.assertEqual(len(events_stop), 1)
            self.assertEqual(events_stop[0]["kind"], "hard_stop")

    def test_telegram_poller_lease_and_custom_price_dialog_and_watchlist(self) -> None:
        fake_cfg = Config(
            stock_list=["NVDA", "AAPL"],
            telegram_bot_token="test-token",
            telegram_chat_id="998877",
        )
        p1 = TelegramBotPoller(
            config=fake_cfg,
            position_tracker=self.tracker,
            sentinel=self.sentinel,
            lease_path=self.lease_file,
            config_manager=self.cfg_mgr,
        )
        p2 = TelegramBotPoller(
            config=fake_cfg,
            position_tracker=self.tracker,
            sentinel=self.sentinel,
            lease_path=self.lease_file,
            config_manager=self.cfg_mgr,
        )

        # p1 acquires lease; p2 is blocked until lease expires
        self.assertTrue(p1.acquire_or_renew_lease(now_ts=1000.0))
        self.assertFalse(p2.acquire_or_renew_lease(now_ts=1010.0))
        self.assertTrue(p2.acquire_or_renew_lease(now_ts=1070.0))

        with patch("bot.platforms.telegram_poller.get_config", return_value=fake_cfg):
            # Custom price button flow: askbuy -> reply "138.8 25"
            prompt_msg, _ = p1.handle_callback("998877", "pos:askbuy:AAPL")
            self.assertIn("AAPL", prompt_msg)
            confirm_msg, _ = p1.handle_text("998877", "138.8 25")
            self.assertIn("已记入买入 AAPL", confirm_msg)
            self.assertAlmostEqual(self.tracker.get_position("AAPL")["avg_cost"], 138.8)
            self.assertAlmostEqual(self.tracker.get_position("AAPL")["quantity"], 25.0)

            # Watchlist add & remove persisted to .env
            add_msg, _ = p1.handle_text("998877", "加自选 AMD AVGO")
            self.assertIn("AMD", add_msg)
            self.assertIn("AMD", self.cfg_mgr.read_config_map()["STOCK_LIST"])

            del_msg, _ = p1.handle_text("998877", "删自选 AAPL")
            self.assertNotIn("AAPL", self.cfg_mgr.read_config_map()["STOCK_LIST"])
            self.assertIn("NVDA", del_msg)

    def test_telegram_sender_http400_markdown_fallback_preserves_inline_keyboard(self) -> None:
        fake_cfg = Config(
            stock_list=["NVDA"],
            telegram_bot_token="test-token",
            telegram_chat_id="998877",
        )
        sender = TelegramSender(fake_cfg)
        bad_resp = MagicMock(
            status_code=400,
            text='{"ok":false,"error_code":400,"description":"Bad Request: can\'t parse entities"}',
        )
        ok_resp = MagicMock(status_code=200)
        ok_resp.json.return_value = {"ok": True}

        kb = [[{"text": "✅ 记入买入", "callback_data": "pos:buy:NVDA:140.50"}]]
        with patch("src.notification_sender.telegram_sender.requests.post", side_effect=[bad_resp, ok_resp]) as mock_post:
            ok = sender.send_telegram_with_keyboard("标题含_未闭合_下划线*测试", inline_keyboard=kb)
            self.assertTrue(ok)
            self.assertEqual(mock_post.call_count, 2)
            fallback_json = mock_post.call_args_list[1].kwargs["json"]
            self.assertNotIn("parse_mode", fallback_json)
            self.assertEqual(fallback_json["reply_markup"], {"inline_keyboard": kb})

    def test_adversarial_regressions_all_ten_audit_scenarios(self) -> None:
        # 1) Real Config serpapi_keys attribute in _check_breaking_headline (no AttributeError)
        real_cfg = Config(stock_list=["NVDA"], tavily_api_keys=["tvly-test-key-123456"])
        mock_search_resp = MagicMock(
            success=True,
            results=[
                MagicMock(
                    title="NVIDIA raises Q4 guidance on strong Blackwell contract",
                    snippet="8-K filing confirms beat",
                    source="Reuters",
                    published_date="2026-12-18",
                )
            ],
        )
        with patch("src.services.intraday_sentinel_service.get_config", return_value=real_cfg), \
             patch("src.services.intraday_sentinel_service.get_market_today", return_value=date(2026, 12, 18)), \
             patch("src.search_service.SearchService.search_stock_news", return_value=mock_search_resp):
            state_news = {"seen_news_keys": []}
            hl = self.sentinel._check_breaking_headline("NVDA", "NVIDIA", state_news)
            self.assertIsNotNone(hl)
            self.assertIn("NVIDIA raises Q4 guidance", hl)

        # 2) Telegram Markdown v1 preserves parentheses & code spans, only keeps http(s) links
        sender = TelegramSender(real_cfg)
        converted = sender._convert_to_telegram_markdown(
            "# 标题\n**NVIDIA (NVDA)** `买 NVDA (140.5)` [8-K](Filing) [公告](https://sec.gov/8k)"
        )
        self.assertIn("*NVIDIA (NVDA)*", converted)
        self.assertNotIn(r"\(", converted)
        self.assertIn("`买 NVDA (140.5)`", converted)
        self.assertIn(r"\[8-K](Filing)", converted)
        self.assertIn("[公告](https://sec.gov/8k)", converted)

        # 3) Cross-timezone WebUI buy (Asia/Shanghai 2026-12-19) -> Telegram sell (New_York 2026-12-18)
        acc = self.repo.create_account(name="US WebUI", broker="webui", market="us", base_currency="USD")
        self.portfolio.record_trade(
            account_id=acc.id,
            symbol="AMD",
            trade_date=date(2026, 12, 19),
            side="buy",
            quantity=40.0,
            price=125.0,
            market="us",
            currency="USD",
        )
        with patch("src.services.position_tracker_service.get_market_today", return_value=date(2026, 12, 18)):
            sold = self.tracker.record_sell("AMD", price=121.0, sell_ratio=1.0)
            self.assertTrue(sold["ok"])
            self.assertFalse(sold["has_position"])
            self.assertEqual(self.tracker.get_position("AMD")["quantity"], 0.0)
        # PortfolioService chronological replay must NOT raise ValueError("Oversell detected")
        snap = self.portfolio.get_portfolio_snapshot(account_id=acc.id, as_of=date(2026, 12, 20), cost_method="avg")
        self.assertEqual(len(snap["accounts"]), 1)

        # 4) Underwater held position never gets take_profit_1 below avg_cost or stop ratcheted above price
        hist = [
            {"high": 136.0, "low": 132.0, "close": 134.0, "volume": 1_000_000}
            for _ in range(25)
        ]
        underwater_plan = build_trade_plan(
            {
                "code": "TSLA",
                "market": "us",
                "today": {"close": 135.0, "ma10": 134.0, "ma20": 133.0},
                "history": hist,
                "position_context": {"has_position": True, "avg_cost": 160.0, "quantity": 20},
                "options_positioning": {"call_wall": 136.0},
            }
        )
        self.assertGreater(underwater_plan["intraday_watch_rules"]["take_profit_1"], 160.0)

        # 5) Stale Friday 5m bars not fabricated as Monday live session + postmarket priority + prior close priority
        df_5m = _build_5m_prepost_dataframe()
        stale_monday = analyze_us_intraday_bars(
            df_5m,
            prev_regular_close=110.0,  # bogus T-2 pre_close must lose to prior_days_map 130.0
            now_et=datetime(2026, 12, 21, 9, 45, tzinfo=_NY_TZ),
        )
        self.assertEqual(stale_monday["status"], "prev_close_only")
        self.assertFalse(stale_monday["has_regular"])
        self.assertAlmostEqual(stale_monday["prev_regular_close"], 130.0)

        # Postmarket price takes precedence over regular close in effective_price
        post_ts = datetime(2026, 12, 18, 16, 15, tzinfo=_NY_TZ)
        df_with_post = pd.concat(
            [
                df_5m,
                pd.DataFrame(
                    [
                        {"Open": 139.0, "High": 141.0, "Low": 138.5, "Close": 140.0, "Volume": 500_000},
                        {"Open": 140.0, "High": 148.0, "Low": 140.0, "Close": 147.5, "Volume": 300_000},
                    ],
                    index=pd.DatetimeIndex(
                        [datetime(2026, 12, 18, 10, 0, tzinfo=_NY_TZ), post_ts]
                    ),
                ),
            ]
        )
        post_snap = analyze_us_intraday_bars(df_with_post, now_et=post_ts)
        self.assertAlmostEqual(post_snap["effective_price"], 147.5)

        # 6) LLM fallback & re-analysis preserve active holding's higher breakeven stop
        be_plan = build_trade_plan(
            {
                "code": "MSFT",
                "market": "us",
                "today": {"close": 440.0, "ma10": 430.0, "ma20": 420.0},
                "history": [{"high": 435.0, "low": 425.0, "close": 430.0, "volume": 1000} for _ in range(20)],
                "position_context": {"has_position": True, "avg_cost": 400.0, "quantity": 10},
            }
        )
        res_downgrade = AnalysisResult(
            code="MSFT",
            name="Microsoft",
            sentiment_score=75,
            trend_prediction="看多",
            operation_advice="持有",
            decision_type="hold",
            dashboard={"battle_plan": {"intraday_watch": {"hard_stop": 385.0, "take_profit_1": 395.0}}},
        )
        apply_trade_plan_fallback(res_downgrade, be_plan)
        self.assertGreaterEqual(res_downgrade.dashboard["battle_plan"]["intraday_watch"]["hard_stop"], 400.0)
        self.assertGreater(res_downgrade.dashboard["battle_plan"]["intraday_watch"]["take_profit_1"], 400.0)

        # 7) Pending custom-price dialog never hijacks subsequent commands
        poller = TelegramBotPoller(
            config=Config(stock_list=["NVDA", "AAPL"], telegram_bot_token="t", telegram_chat_id="998877"),
            position_tracker=self.tracker,
            sentinel=self.sentinel,
            lease_path=self.lease_file,
            config_manager=self.cfg_mgr,
        )
        with patch("bot.platforms.telegram_poller.get_config", return_value=poller._config):
            poller.handle_callback("998877", "pos:askbuy:MSFT")
            cmd_reply, _ = poller.handle_text("998877", "加自选 00700")
            self.assertIn("00700", cmd_reply)
            self.assertFalse(self.tracker.get_position("MSFT")["has_position"])

            # 8) Canonicalization: BRK-B -> BRK.B, NASDAQ:NVDA -> NVDA, SPX -> ^GSPC, invalid rejected
            self.assertEqual(canonical_stock_code("brk-b"), "BRK.B")
            self.assertEqual(canonical_stock_code("NASDAQ:NVDA"), "NVDA")
            self.assertEqual(_to_yf_us_symbol("SPX"), "^GSPC")
            bad_reply, _ = poller.handle_text("998877", "加自选 INVALID_TOO_LONG_TICKER")
            self.assertIn("无法识别", bad_reply)

        # 9 & 10) High-ATR $1 small-cap never produces negative prices & weekend fallback is always False
        distressed_hist = [{"high": 5.0, "low": 1.0, "close": 1.2, "volume": 100_000} for _ in range(20)]
        penny_plan = build_trade_plan(
            {"code": "PENNY", "market": "us", "today": {"close": 1.0}, "history": distressed_hist}
        )
        self.assertGreater(penny_plan["entry_low"], 0.0)
        self.assertGreater(penny_plan["stop_loss"], 0.0)
        self.assertFalse(_is_us_regular_open_now(datetime(2026, 12, 19, 10, 30, tzinfo=_NY_TZ)))

    def test_institutional_social_trailing_sizing_afterhours_and_weekly_review(self) -> None:
        from src.core.us_market_intelligence import (
            calculate_position_sizing,
            clear_us_intelligence_caches,
            fetch_us_fear_greed_index,
            fetch_us_macro_calendar_alert,
            summarize_finnhub_institutional_payloads,
            summarize_sector_concentration,
        )
        from src.services.social_sentiment_service import (
            SocialSentimentService,
            clear_social_sentiment_cache,
        )
        from src.services.weekly_review_service import WeeklyReviewService

        clear_us_intelligence_caches()
        clear_social_sentiment_cache()

        # 1) Finnhub institutional trio parser (Earnings Beat + Analyst shift + Insider cashing out)
        inst_summary = summarize_finnhub_institutional_payloads(
            "NVDA",
            today_et=date(2026, 12, 18),
            earnings_raw={
                "earningsCalendar": [
                    {
                        "symbol": "NVDA",
                        "date": "2026-12-18",
                        "hour": "amc",
                        "epsEstimate": 0.80,
                        "epsActual": 0.92,
                        "revenueEstimate": 35_000_000_000,
                        "revenueActual": 37_500_000_000,
                    }
                ]
            },
            recommendations_raw=[
                {"period": "2026-12-01", "strongBuy": 22, "buy": 38, "hold": 4, "sell": 0, "strongSell": 0},
                {"period": "2026-11-01", "strongBuy": 19, "buy": 37, "hold": 6, "sell": 1, "strongSell": 0},
            ],
            insider_raw={
                "data": [
                    {"year": 2026, "month": 10, "mspr": -45.0, "change": -80000},
                    {"year": 2026, "month": 11, "mspr": -55.0, "change": -120000},
                ]
            },
        )
        self.assertEqual(inst_summary["status"], "ok")
        self.assertTrue(inst_summary["is_earnings_today"])
        self.assertAlmostEqual(inst_summary["earnings"]["eps_surprise_pct"], 15.0)
        self.assertIn("超预期", inst_summary["earnings"]["verdict"])
        self.assertIn("上调看多", inst_summary["analyst_consensus"]["shift_note"])
        self.assertTrue(inst_summary["insider_cashing_out"])

        # 2) Quota-safe Adanos SocialSentimentService (resolves from trending cache + euphoria contrarian flag)
        soc_svc = SocialSentimentService(api_key="sk_live_test", api_url="https://api.adanos.org")
        with patch("src.services.social_sentiment_service.requests.get") as mock_soc_get:
            mock_resp = MagicMock(status_code=200)
            mock_resp.json.return_value = {
                "trending": [
                    {"ticker": "NVDA", "buzz_score": 88.0, "sentiment_score": 0.52, "mentions": 3200, "trend": "rising"}
                ]
            }
            mock_soc_get.return_value = mock_resp
            s1 = soc_svc.get_ticker_sentiment("NVDA")
            s2 = soc_svc.get_ticker_sentiment("NVDA")
            self.assertEqual(s1["status"], "ok")
            self.assertTrue(s1["retail_overheated"])
            self.assertIn("极度狂热", s1["contrarian_label"])
            # 3 trending endpoints cached across repeated calls -> 0 extra per-ticker report calls!
            self.assertEqual(mock_soc_get.call_count, 3)
            self.assertEqual(s2["max_buzz"], 88.0)

            # HTTP 404 on unlisted small-cap is negative-cached (second call makes 0 HTTP requests)
            resp_404 = MagicMock(status_code=404)
            mock_soc_get.return_value = resp_404
            s_404_first = soc_svc.get_ticker_sentiment("SPCX")
            self.assertEqual(s_404_first["status"], "empty")
            self.assertEqual(mock_soc_get.call_count, 4)
            s_404_second = soc_svc.get_ticker_sentiment("SPCX")
            self.assertEqual(s_404_second["status"], "empty")
            self.assertEqual(mock_soc_get.call_count, 4)

            # 200 payload with all-null metrics must classify as empty (not 50.0/0.0 neutral signal)
            resp_null = MagicMock(status_code=200)
            resp_null.json.return_value = {
                "ticker": "LITE",
                "buzz_score": None,
                "sentiment_score": None,
                "mentions": 0,
            }
            mock_soc_get.return_value = resp_null
            self.assertEqual(soc_svc.get_ticker_sentiment("LITE")["status"], "empty")

        # 3) FOMC Macro Bomb Calendar + FRED plural /releases/dates + VIX Fear & Greed proxy fallback
        fomc_cal = fetch_us_macro_calendar_alert(date(2026, 12, 9))
        self.assertTrue(fomc_cal["is_high_risk_day"])
        self.assertIn("FOMC", fomc_cal["warning_banner"])
        clear_us_intelligence_caches()
        with patch("src.core.us_market_intelligence.requests.get") as mock_fred_get:
            fred_rel_resp = MagicMock(status_code=200)
            fred_rel_resp.json.return_value = {
                "release_dates": [{"release_id": 10, "release_name": "Consumer Price Index", "date": "2026-12-10"}]
            }
            fred_obs_resp = MagicMock(status_code=200)
            fred_obs_resp.json.return_value = {"observations": [{"value": "0.24"}]}
            mock_fred_get.side_effect = [fred_rel_resp, fred_obs_resp]
            fred_cal = fetch_us_macro_calendar_alert(date(2026, 12, 10), fred_api_key="fred_key_123")
            self.assertTrue(fred_cal["is_high_risk_day"])
            self.assertIn("/releases/dates", mock_fred_get.call_args_list[0].args[0])
            self.assertAlmostEqual(fred_cal["yield_spread_10y2y"], 0.24)
        with patch("src.core.us_market_intelligence.requests.get", side_effect=OSError("blocked")):
            fg = fetch_us_fear_greed_index(vix_value=31.0, qqq_change_pct=-2.0)
            self.assertEqual(fg["status"], "ok")
            self.assertEqual(fg["source"], "vix_proxy")
            self.assertEqual(fg["rating"], "extreme_fear")

        # 4) Sector Concentration + Stop-Distance Share Calculator
        self.tracker.record_buy("NVDA", price=100.0, quantity=20)
        self.tracker.record_buy("AMD", price=120.0, quantity=15)
        held = self.tracker.list_positions(market_filter="us")
        conc = summarize_sector_concentration("AVGO", held, max_sector_positions=2)
        self.assertTrue(conc["is_crowded"])
        self.assertEqual(conc["same_sector_peers"], ["AMD", "NVDA"])
        sizing_normal = calculate_position_sizing(200.0, 195.0, max_risk_usd=200.0, sector_crowded=False)
        sizing_crowded = calculate_position_sizing(200.0, 195.0, max_risk_usd=200.0, sector_crowded=True)
        self.assertEqual(sizing_normal["max_shares"], 40)   # $200 / $5 risk = 40 shares
        self.assertEqual(sizing_crowded["max_shares"], 20)  # halved to 20 shares when sector crowded!

        # 5) Multi-Day 3-Tier Trailing Stop Carryover + Celebratory Trailing Profit Exit
        self.sentinel.on_position_changed("NVDA", self.tracker.get_position("NVDA"), trading_day="2026-12-18")
        fake_cfg = Config(
            stock_list=["NVDA", "AVGO"],
            telegram_bot_token="test-token",
            telegram_chat_id="998877",
            max_risk_per_trade_usd=200.0,
        )
        with patch("src.services.intraday_sentinel_service.get_config", return_value=fake_cfg):
            # NVDA surges to $116 (+16% -> Tier 3 runner trail locks max(109.0, 116*0.962=111.59) = $111.59!)
            self.mock_fetcher.get_us_extended_session.side_effect = lambda code, **kw: (
                {
                    "status": "ok",
                    "session_date": "2026-12-18",
                    "has_regular": True,
                    "regular_price": 116.0,
                    "regular_change_pct": 8.0,
                    "intraday_vwap": 113.5,
                    "above_intraday_vwap": True,
                    "intraday_rvol": 2.2,
                    "minutes_since_open": 40,
                    "last_bar_is_green": True,
                    "last_bar_lower_wick_ratio": 0.1,
                    "return_15m_pct": 1.5,
                }
                if code == "NVDA"
                else {"status": "unavailable"}
            )
            ev_t3 = self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 18, 10, 15, tzinfo=_NY_TZ))
            self.assertTrue(any(e["kind"] == "trailing_stop_up" for e in ev_t3))
            locked_stop = self.sentinel.get_watch_for_symbol("NVDA", trading_day="2026-12-18")["hard_stop"]
            self.assertAlmostEqual(locked_stop, 111.59)

            # Partial 50% trim ("减半仓") must NOT reset $111.59 locked trail back to cost*0.9625 ($96.25),
            # whether called with record_sell() payload (filled_price=115.0) or get_position() snapshot!
            sold_half = self.tracker.record_sell("NVDA", price=115.0, quantity=10)
            self.sentinel.on_position_changed("NVDA", sold_half, trading_day="2026-12-18")
            self.assertAlmostEqual(
                self.sentinel.get_watch_for_symbol("NVDA", trading_day="2026-12-18")["hard_stop"],
                111.59,
            )
            self.sentinel.on_position_changed("NVDA", self.tracker.get_position("NVDA"), trading_day="2026-12-18")
            self.assertAlmostEqual(
                self.sentinel.get_watch_for_symbol("NVDA", trading_day="2026-12-18")["hard_stop"],
                111.59,
            )
            # Saturday / next-day pre-08:45 ET lookup before watches rollover must still reflect $111.59
            self.assertAlmostEqual(
                self.sentinel.get_watch_for_symbol("NVDA", trading_day="2026-12-19")["hard_stop"],
                111.59,
            )

            # Next Monday (2026-12-21): NVDA pulls back to $111.00 below VWAP -> carries over $111.59 trail & locks profit!
            self.mock_fetcher.get_us_extended_session.side_effect = lambda code, **kw: (
                {
                    "status": "ok",
                    "session_date": "2026-12-21",
                    "has_regular": True,
                    "regular_price": 111.0,
                    "regular_change_pct": -3.5,
                    "intraday_vwap": 112.4,
                    "above_intraday_vwap": False,
                    "intraday_rvol": 1.8,
                    "minutes_since_open": 25,
                    "last_bar_is_green": False,
                    "last_bar_lower_wick_ratio": 0.05,
                    "return_15m_pct": -1.2,
                }
                if code == "NVDA"
                else {"status": "unavailable"}
            )
            ev_exit = self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 21, 9, 55, tzinfo=_NY_TZ))
            self.assertEqual(len(ev_exit), 1)
            self.assertEqual(ev_exit[0]["kind"], "trailing_profit_exit")
            self.assertIn("移动止盈锁利触发", ev_exit[0]["message"])

            # 6) 16:15 ET After-Hours Earnings Flash Sentinel
            self.mock_fetcher.get_us_institutional_signals.return_value = inst_summary
            self.mock_fetcher.get_us_extended_session.side_effect = lambda code, **kw: (
                {
                    "status": "ok",
                    "session_date": "2026-12-18",
                    "has_regular": True,
                    "regular_price": 115.0,
                    "has_postmarket": True,
                    "postmarket_price": 124.2,
                }
                if code == "NVDA"
                else {"status": "unavailable"}
            )
            with patch("src.services.intraday_sentinel_service.is_market_open", return_value=True):
                ev_ah = self.sentinel.check_once(
                    force=False,
                    now_et=datetime(2026, 12, 18, 16, 15, tzinfo=_NY_TZ),
                )
            self.assertEqual(len(ev_ah), 1)
            self.assertEqual(ev_ah[0]["kind"], "afterhours_flash")
            self.assertIn("实际EPS *0.92*", ev_ah[0]["message"])

        # 7) Telegram "/risk 250", "资金 30000", "周报" + WeeklyReviewService Saturday dedup
        poller = TelegramBotPoller(
            config=fake_cfg,
            position_tracker=self.tracker,
            sentinel=self.sentinel,
            lease_path=self.lease_file,
            config_manager=self.cfg_mgr,
        )
        with patch("bot.platforms.telegram_poller.get_config", return_value=fake_cfg):
            r_msg, _ = poller.handle_text("998877", "风控 250")
            self.assertIn("$250", r_msg)
            self.assertEqual(self.cfg_mgr.read_config_map()["MAX_RISK_PER_TRADE_USD"], "250")
            c_msg, _ = poller.handle_text("998877", "资金 30000")
            self.assertIn("$30,000", c_msg)
            w_msg, _ = poller.handle_text("998877", "周报")
            self.assertIn("每周实盘与AI信号复盘周报", w_msg)
            self.assertIn("NVDA", w_msg)

        weekly_state_path = os.path.join(self.tmp.name, "weekly_state.json")
        weekly_svc = WeeklyReviewService(
            state_path=weekly_state_path,
            position_tracker=self.tracker,
            sentinel=self.sentinel,
            db_manager=self.db,
            notifier=self.mock_notifier,
        )
        sat_dt = datetime(2026, 12, 19, 9, 30, tzinfo=_NY_TZ)  # Saturday 09:30 ET
        self.assertTrue(weekly_svc.run_scheduled_check(now_et=sat_dt))
        self.assertFalse(weekly_svc.run_scheduled_check(now_et=sat_dt))  # Deduped same week!

    def test_post_fix_adversarial_reaudit_three_edge_cases(self):
        """Regression tests for the 3 post-fix re-audit edge cases (Web UI epoch reset, ratcheted stop re-arm, AH fallback)."""
        fake_cfg = SimpleNamespace(
            stock_list=["NVDA", "AAPL"],
            telegram_bot_token="test-token",
            telegram_chat_id="998877",
            max_risk_per_trade_usd=0.0,
            account_capital_usd=0.0,
            max_sector_positions=2,
            afterhours_earnings_sentinel_enabled=True,
        )
        self.mock_fetcher.get_us_macro_and_index_context.return_value = {
            "status": "ok",
            "indices": {"QQQ": {"change_pct": 0.4}, "SMH": {"change_pct": 0.8}},
            "broad_market_selloff": False,
        }

        with patch("src.services.intraday_sentinel_service.get_config", return_value=fake_cfg):
            # --- Case 1: Web UI close + immediate Web UI re-buy within 5% cost basis (position_epoch reset) ---
            bought1 = self.tracker.record_buy("NVDA", price=100.0, quantity=20)
            self.sentinel.on_position_changed("NVDA", bought1, trading_day="2026-12-18")

            # Surge to $116 -> locks Tier 3 stop at $111.59 and highest_price = $116.0
            self.mock_fetcher.get_us_extended_session.side_effect = lambda code, **kw: (
                {
                    "status": "ok",
                    "session_date": "2026-12-18",
                    "has_regular": True,
                    "regular_price": 116.0,
                    "regular_change_pct": 16.0,
                    "intraday_vwap": 113.0,
                    "above_intraday_vwap": True,
                    "intraday_rvol": 2.0,
                    "minutes_since_open": 30,
                    "last_bar_is_green": True,
                    "last_bar_lower_wick_ratio": 0.1,
                    "return_15m_pct": 1.0,
                }
                if code == "NVDA"
                else {"status": "unavailable"}
            )
            self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 18, 10, 0, tzinfo=_NY_TZ))
            self.assertAlmostEqual(
                self.sentinel.get_watch_for_symbol("NVDA", trading_day="2026-12-18")["hard_stop"],
                111.59,
            )

            # User closes ALL 20 shares directly in Web UI (PortfolioService, bypassing sentinel.on_position_changed)
            # AND immediately re-buys 15 shares at $102.00 in Web UI before any intermediate sweep!
            acc_id = bought1["account_id"]
            trade_dt = date(2026, 12, 18)
            self.tracker.portfolio.record_trade(
                account_id=acc_id,
                symbol="NVDA",
                trade_date=trade_dt,
                side="sell",
                quantity=20.0,
                price=115.0,
                market="us",
                currency="USD",
                note="webui_close",
            )
            self.tracker.portfolio.record_trade(
                account_id=acc_id,
                symbol="NVDA",
                trade_date=trade_dt,
                side="buy",
                quantity=15.0,
                price=102.0,
                market="us",
                currency="USD",
                note="webui_rebuy",
            )
            # Price at $102.50: MUST NOT falsely trigger old $111.59 trailing_profit_exit,
            # and rallying +4.8% to $106.90 MUST trigger Tier-1 breakeven (NOT phantom $116 Tier-3)!
            self.mock_fetcher.get_us_extended_session.side_effect = lambda code, **kw: (
                {
                    "status": "ok",
                    "session_date": "2026-12-18",
                    "has_regular": True,
                    "regular_price": 102.5,
                    "regular_change_pct": 0.5,
                    "intraday_vwap": 103.0,
                    "above_intraday_vwap": False,
                    "intraday_rvol": 1.4,
                    "minutes_since_open": 60,
                    "last_bar_is_green": True,
                    "last_bar_lower_wick_ratio": 0.1,
                    "return_15m_pct": 0.2,
                }
                if code == "NVDA"
                else {"status": "unavailable"}
            )
            ev_rebuy = self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 18, 10, 30, tzinfo=_NY_TZ))
            self.assertFalse(any(e["kind"] in ("trailing_profit_exit", "hard_stop") for e in ev_rebuy))

            self.mock_fetcher.get_us_extended_session.side_effect = lambda code, **kw: (
                {
                    "status": "ok",
                    "session_date": "2026-12-18",
                    "has_regular": True,
                    "regular_price": 106.9,
                    "regular_change_pct": 4.8,
                    "intraday_vwap": 105.0,
                    "above_intraday_vwap": True,
                    "intraday_rvol": 1.6,
                    "minutes_since_open": 75,
                    "last_bar_is_green": True,
                    "last_bar_lower_wick_ratio": 0.1,
                    "return_15m_pct": 0.8,
                }
                if code == "NVDA"
                else {"status": "unavailable"}
            )
            ev_be = self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 18, 10, 45, tzinfo=_NY_TZ))
            self.assertEqual([e["kind"] for e in ev_be], ["breakeven_guard"])

            # --- Case 2: Ratcheted-up stop re-arms exit alert even if an earlier lower stop fired today ---
            # Open AAPL @ $100 with TP1=$110 -> dip to $96 (fires hard_stop) -> hold & rally to $105 (breakeven $100.30)
            # -> drop to $99.50 below VWAP MUST fire hard_stop for the promised $100.30 breakeven floor!
            aapl_buy = self.tracker.record_buy("AAPL", price=100.0, quantity=10)
            self.sentinel.on_position_changed("AAPL", aapl_buy, trading_day="2026-12-18")
            self.sentinel.register_analysis_watch(
                "AAPL",
                "Apple",
                AnalysisResult(
                    code="AAPL",
                    name="Apple",
                    sentiment_score=75,
                    trend_prediction="看多",
                    operation_advice="持有",
                    decision_type="hold",
                    dashboard={
                        "battle_plan": {
                            "intraday_watch": {
                                "playbook_mode": "position_guard",
                                "hard_stop": 96.5,
                                "take_profit_1": 110.0,
                            }
                        }
                    },
                ),
                trading_day="2026-12-18",
            )

            def _aapl_snap(p: float, above_v: bool):
                return lambda code, **kw: (
                    {
                        "status": "ok",
                        "session_date": "2026-12-18",
                        "has_regular": True,
                        "regular_price": p,
                        "regular_change_pct": (p - 100.0),
                        "intraday_vwap": 100.5,
                        "above_intraday_vwap": above_v,
                        "intraday_rvol": 1.5,
                        "minutes_since_open": 90,
                        "last_bar_is_green": above_v,
                        "last_bar_lower_wick_ratio": 0.1,
                        "return_15m_pct": 0.5,
                    }
                    if code == "AAPL"
                    else {"status": "unavailable"}
                )

            self.mock_fetcher.get_us_extended_session.side_effect = _aapl_snap(96.0, False)
            ev_dip1 = self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 18, 11, 0, tzinfo=_NY_TZ))
            self.assertEqual([e["kind"] for e in ev_dip1], ["hard_stop"])

            self.mock_fetcher.get_us_extended_session.side_effect = _aapl_snap(105.0, True)
            ev_rally = self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 18, 11, 30, tzinfo=_NY_TZ))
            # quote_feed：本测试其他持仓股的替身行情一直不可用，连续两轮后会单独提示"持仓行情失联"
            self.assertEqual([e["kind"] for e in ev_rally if e["kind"] != "quote_feed"], ["breakeven_guard"])

            self.mock_fetcher.get_us_extended_session.side_effect = _aapl_snap(99.5, False)
            ev_dip2 = [
                e for e in self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 18, 12, 0, tzinfo=_NY_TZ))
                if e["kind"] != "quote_feed"
            ]
            self.assertEqual([e["kind"] for e in ev_dip2], ["hard_stop"])
            self.assertIn("$100.30", ev_dip2[0]["message"])

            # --- Case 3: After-hours ticker.info fallback without today's regular_price/session_date MUST NOT false-fire ---
            self.mock_fetcher.get_us_extended_session.side_effect = lambda code, **kw: (
                {
                    "status": "ok",
                    "has_regular": False,
                    "regular_price": None,
                    "prev_regular_close": 200.0,
                    "has_postmarket": True,
                    "postmarket_price": 209.05,
                }
                if code == "AAPL"
                else {"status": "unavailable"}
            )
            with patch("src.services.intraday_sentinel_service.is_market_open", return_value=True):
                ev_ah_fallback = self.sentinel.check_once(
                    force=False,
                    now_et=datetime(2026, 12, 18, 16, 20, tzinfo=_NY_TZ),
                )
            self.assertEqual(ev_ah_fallback, [])

    def test_live_spcx_and_nvda_twelve_regressions(self):
        """Regression suite for the 12 live SPCX/NVDA server report & debug-log fixes."""
        from data_provider.base import DataFetcherManager
        from data_provider.finnhub_fetcher import FinnhubFetcher
        from data_provider.realtime_types import RealtimeSource, UnifiedRealtimeQuote
        from data_provider.twelvedata_fetcher import TwelveDataFetcher, TwelveDataRateLimited
        from src.core.pipeline import StockAnalysisPipeline
        from src.core.us_market_intelligence import clear_us_intelligence_caches, fetch_us_macro_calendar_alert
        from src.notification import NotificationService
        from src.search_service import RSSNewsProvider, SerpAPISearchProvider
        from src.stock_analyzer import BuySignal, TrendAnalysisResult, TrendStatus, VolumeStatus

        # 1) FRED release_id=101 (daily target rate update) MUST NOT trigger false FOMC high-risk alert
        clear_us_intelligence_caches()
        with patch("src.core.us_market_intelligence.requests.get") as mock_fred_get:
            rel_resp = MagicMock(status_code=200)
            rel_resp.json.return_value = {
                "release_dates": [{"release_id": 101, "release_name": "FOMC Press Release", "date": "2026-12-18"}]
            }
            obs_resp = MagicMock(status_code=200)
            obs_resp.json.return_value = {"observations": [{"value": "0.18"}]}
            mock_fred_get.side_effect = [rel_resp, obs_resp]
            cal_1218 = fetch_us_macro_calendar_alert(date(2026, 12, 18), fred_api_key="fred_key_live")
            self.assertFalse(cal_1218["is_high_risk_day"])
            self.assertFalse(cal_1218["has_afternoon_fomc"])
            self.assertEqual(cal_1218["events"], [])
            # True FOMC decision day (2026-12-09) still triggers
            mock_fred_get.side_effect = [rel_resp, obs_resp]
            cal_1209 = fetch_us_macro_calendar_alert(date(2026, 12, 9), fred_api_key="fred_key_live")
            self.assertTrue(cal_1209["is_high_risk_day"])
            self.assertTrue(cal_1209["has_afternoon_fomc"])

        # 2) Finnhub & TwelveData skip quote supplementing; RealtimeSource display names never show "降级兜底" for real APIs
        self.assertIs(FinnhubFetcher.provides_quote_supplements, False)
        self.assertIs(TwelveDataFetcher.provides_quote_supplements, False)
        self.assertEqual(NotificationService._SOURCE_DISPLAY_NAMES.get(RealtimeSource.ALPACA.value), "Alpaca")
        self.assertEqual(NotificationService._SOURCE_DISPLAY_NAMES.get(RealtimeSource.FINNHUB.value), "Finnhub")
        self.assertEqual(NotificationService._SOURCE_DISPLAY_NAMES.get(RealtimeSource.TWELVEDATA.value), "Twelve Data")
        self.assertEqual(NotificationService._SOURCE_DISPLAY_NAMES.get(RealtimeSource.YFINANCE.value), "Yahoo Finance")

        # 3) TwelveData shares 429 cooldown across separate production instances
        td1 = TwelveDataFetcher()
        td2 = TwelveDataFetcher()
        td1._available = True
        td2._available = True
        td1._api_keys = ["shared-td-key-test-9911"]
        td2._api_keys = ["shared-td-key-test-9911"]
        try:
            td1._cool_down_key("shared-td-key-test-9911")
            self.assertTrue(td2.is_temporarily_unavailable())
            with self.assertRaises(TwelveDataRateLimited):
                td2._request("time_series", {"symbol": "META"})
        finally:
            td1._key_cooldown.pop("shared-td-key-test-9911", None)

        # 4) Fundamental pipeline reuses Step-1 realtime_quote without re-running get_realtime_quote
        mgr = DataFetcherManager(fetchers=[])
        cached_q = UnifiedRealtimeQuote(
            code="SPCX",
            source=RealtimeSource.ALPACA,
            price=152.12,
            pe_ratio=42.5,
            pb_ratio=8.1,
            total_mv=1.8e12,
        )
        with patch.object(mgr, "get_realtime_quote", side_effect=AssertionError("must not re-fetch")) as mock_rt, \
             patch.object(mgr._us_fundamental_adapter, "get_fundamental_bundle", return_value={"status": "ok", "growth": {}, "earnings": {}, "institution": {}}), \
             patch.object(mgr._us_yfinance_adapter, "get_fundamental_bundle", return_value={"status": "ok"}):
            f_ctx = mgr.get_fundamental_context("SPCX", budget_seconds=5.0, realtime_quote=cached_q)
            mock_rt.assert_not_called()
            self.assertEqual(f_ctx["valuation"]["data"]["pe_ratio"], 42.5)

        # 5) Pre-market SPCX snapshot alignment: Dec 17 bar (152.40) shifts to yesterday & history,
        #    clearing yesterday's 148.56 open (< 151.21 low), $17.18B amount, 2.43% turnover, and 0.8676 volume_ratio
        pipe = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
        pipe.config = SimpleNamespace(enable_realtime_quote=True)
        pipe.search_service = None
        pipe.fetcher_manager = MagicMock()
        stale_fh_quote = UnifiedRealtimeQuote(
            code="SPCX",
            name="SPACE EXPLORATION TECHN-CL A",
            source=RealtimeSource.FINNHUB,
            price=152.40,
            pre_close=147.21,
            open_price=148.56,
            high=153.00,
            low=148.10,
            volume=113_880_000,
            amount=17_180_000_000.0,
            volume_ratio=0.8676,
            turnover_rate=2.43,
        )
        ext_pm = {
            "status": "ok",
            "data_source": "alpaca_iex_5m",
            "session_date": "2026-12-18",
            "prev_regular_close": 152.40,
            "has_premarket": True,
            "has_regular": False,
            "premarket_open": 151.80,
            "premarket_price": 152.12,
            "premarket_high": 152.55,
            "premarket_low": 151.21,
            "premarket_volume": 450_000,
            "premarket_vwap": 152.00,
            "premarket_gap_pct": -0.18,
            "premarket_rvol": 1.42,
        }
        pm_quote = StockAnalysisPipeline._apply_us_extended_to_quote(
            code="SPCX",
            stock_name="SPACE EXPLORATION TECHN-CL A",
            market_session="pre_market",
            realtime_quote=stale_fh_quote,
            extended_session=ext_pm,
        )
        self.assertEqual(pm_quote.source, RealtimeSource.ALPACA)
        self.assertAlmostEqual(pm_quote.pre_close, 152.40)
        self.assertAlmostEqual(pm_quote.change_amount, -0.28)
        self.assertAlmostEqual(pm_quote.open_price, 151.80)
        self.assertEqual(pm_quote.volume, 450_000)
        self.assertAlmostEqual(pm_quote.volume_ratio, 1.42)
        self.assertLess(pm_quote.turnover_rate, 0.05)  # scaled to premarket volume, NOT yesterday's 2.43%!

        trend_stub = TrendAnalysisResult(
            code="SPCX",
            trend_status=TrendStatus.STRONG_BULL,
            ma_alignment="多头排列",
            trend_strength=90.0,
            ma5=149.59,
            ma10=143.32,
            ma20=138.36,
            ma60=130.0,
            bias_ma5=1.69,
            bias_ma10=6.1,
            bias_ma20=9.9,
            volume_status=VolumeStatus.NORMAL,
            volume_ratio_5d=1.0,
            volume_trend="稳定",
            buy_signal=BuySignal.STRONG_BUY,
            signal_score=75,
            signal_reasons=[],
            risk_factors=[],
        )
        raw_db_ctx = {
            "code": "SPCX",
            "date": "2026-12-17",
            "today": {
                "date": "2026-12-17",
                "open": 148.56,
                "high": 153.00,
                "low": 148.10,
                "close": 152.40,
                "volume": 113_880_000,
                "amount": 17_180_000_000.0,
                "pct_chg": 3.53,
            },
            "yesterday": {"date": "2026-12-16", "close": 147.21, "volume": 95_000_000},
            "history": [
                {"date": f"2026-12-{d:02d}", "open": 140.0, "high": 146.0, "low": 139.0, "close": 145.0, "volume": 80_000_000, "pct_chg": 1.0}
                for d in range(8, 17)
            ],
        }
        with patch("src.core.pipeline.get_market_now", return_value=datetime(2026, 12, 18, 5, 50, tzinfo=_NY_TZ)), \
             patch("src.core.pipeline.get_market_today", return_value=date(2026, 12, 18)), \
             patch("src.core.pipeline.is_market_open", return_value=True):
            enh = pipe._enhance_context(
                raw_db_ctx,
                realtime_quote=pm_quote,
                chip_data=None,
                trend_result=trend_stub,
                stock_name="SPACE EXPLORATION TECHN-CL A",
                extended_session=ext_pm,
                market_session="pre_market",
                before_regular_open=True,
            )
        self.assertEqual(enh["date"], "2026-12-18")
        self.assertAlmostEqual(enh["yesterday"]["close"], 152.40)  # Promoted from Dec 17, NOT Dec 16 (147.21)!
        self.assertEqual(enh["history"][-1]["date"], "2026-12-17")
        self.assertLessEqual(enh["today"]["low"], enh["today"]["open"])
        self.assertLessEqual(enh["today"]["open"], enh["today"]["high"])
        self.assertNotAlmostEqual(enh["today"].get("amount", 0), 17_180_000_000.0)
        self.assertAlmostEqual(enh["realtime"]["volume_ratio"], 1.42)

        # 6) NVDA inverted stop-loss (pullback=[120, 124], ideal_buy="120.00 美元", stop="126.79 美元") MUST be clamped < 120.00
        nvda_plan = build_trade_plan(
            {
                "market": "us",
                "today": {"close": 137.77, "ma5": 126.28, "ma10": 128.94, "ma20": 139.63},
                "history": [
                    {"high": 141.0, "low": 134.0, "close": 137.5}
                    for _ in range(16)
                ],
                "position_context": {"has_position": False},
            }
        )
        nvda_res = AnalysisResult(
            code="NVDA",
            name="英伟达",
            sentiment_score=42,
            trend_prediction="震荡偏空",
            operation_advice="观望",
            decision_type="hold",
            dashboard={
                "data_perspective": {
                    "chip_structure": {
                        "profit_ratio": None,
                        "avg_cost": None,
                        "concentration": None,
                        "chip_health": None,
                    }
                },
                "battle_plan": {
                    "sniper_points": {
                        "ideal_buy": "120.00 美元（下方Put墙支撑位）",
                        "secondary_buy": "130.40 美元（盘前VWAP/关键回踩位）",
                        "stop_loss": "126.79 美元",
                        "take_profit": "165.31 美元",
                    },
                    "intraday_watch": {
                        "playbook_mode": "wait_watch",
                        "breakout_buy": 139.63,
                        "pullback_buy_low": 120.00,
                        "pullback_buy_high": 124.00,
                        "hard_stop": 126.79,
                        "take_profit_1": 165.31,
                        "min_rvol": 1.3,
                    },
                },
            },
        )
        apply_trade_plan_fallback(nvda_res, nvda_plan)
        fixed_watch = nvda_res.dashboard["battle_plan"]["intraday_watch"]
        self.assertLess(fixed_watch["hard_stop"], 120.00)
        fixed_stop_str = nvda_res.dashboard["battle_plan"]["sniper_points"]["stop_loss"]
        self.assertIn("美元", fixed_stop_str)
        self.assertLess(float(fixed_stop_str.split()[0]), 120.00)

        # 7) Report template hides null US chip_structure completely (no "🚨None")
        notif = NotificationService.__new__(NotificationService)
        notif._report_summary_only = False
        notif._history_compare_cache = {}
        with patch("src.notification.get_config", return_value=SimpleNamespace(report_renderer_enabled=False)):
            md_report = notif.generate_dashboard_report([nvda_res], report_date="2026-12-18")
        self.assertNotIn("🚨None", md_report)
        self.assertNotIn("**筹码**:", md_report)

        # 8) GoogleNewsRSS drops META_TITLE_QUOTE & decodes &nbsp;; SerpAPI uses gl=us, hl=en for US English queries
        rss = RSSNewsProvider()
        xml_payload = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel>
          <item><title>META_TITLE_QUOTE - Yahoo Finance</title><link>https://finance.yahoo.com/x</link><description>META_TITLE_QUOTE &amp;nbsp;&amp;nbsp; Yahoo</description></item>
          <item><title>Nvidia Blackwell Ultra Demand Surges &amp;amp; Beats</title><link>https://example.com/nvda</link><description>Strong AI capex &amp;nbsp;&amp;nbsp; outlook</description><source>Reuters</source></item>
        </channel></rss>"""
        with patch("src.search_service.requests.get", return_value=MagicMock(content=xml_payload, raise_for_status=lambda: None)):
            rss_resp = rss._do_search("NVDA news", "rss-no-key", max_results=5)
        self.assertEqual(len(rss_resp.results), 1)
        self.assertEqual(rss_resp.results[0].title, "Nvidia Blackwell Ultra Demand Surges & Beats")
        self.assertNotIn("&nbsp;", rss_resp.results[0].snippet)

        serp = SerpAPISearchProvider(["fake-serp-key"])
        captured_params = {}

        class _FakeGoogleSearch:
            def __init__(self, params):
                captured_params.update(params)

            def get_dict(self):
                return {
                    "organic_results": [
                        {
                            "title": "SeekingAlpha Paywall Article",
                            "link": "https://seekingalpha.com/article/123",
                            "snippet": "Short snippet",
                        }
                    ]
                }

        with patch.dict(sys.modules, {"serpapi": SimpleNamespace(GoogleSearch=_FakeGoogleSearch)}), \
             patch("src.search_service.fetch_url_content", side_effect=AssertionError("must skip anti-bot domain")):
            serp_resp = serp.search("英伟达 NVDA risk lawsuit", max_results=5, days=3, stock_code="NVDA")
        self.assertTrue(serp_resp.success)
        self.assertEqual(captured_params.get("gl"), "us")
        self.assertEqual(captured_params.get("hl"), "en")
        self.assertEqual(captured_params.get("google_domain"), "google.com")

        # 9) Adversarial audit regression checks: thousands-comma prices, MA120/EMA21/15分钟/52周, and 02:30 ET overnight stale quote guard
        from src.core.trade_plan import _extract_price_bounds

        self.assertEqual(_extract_price_bounds("$1,250.50"), (1250.5, 1250.5))
        self.assertEqual(_extract_price_bounds("1,200~1,250 元"), (1200.0, 1250.0))
        self.assertEqual(_extract_price_bounds("回踩 MA120（130.40 美元）"), (130.4, 130.4))
        self.assertEqual(_extract_price_bounds("回踩 EMA21（130.40 美元）"), (130.4, 130.4))
        self.assertEqual(_extract_price_bounds("开盘 15 分钟站稳 152.00 美元"), (152.0, 152.0))
        self.assertEqual(_extract_price_bounds("突破 52 周高点 155.00 美元"), (155.0, 155.0))

        # At 02:30 ET Friday (before 04:00 ET pre-market open), stale Thursday quote MUST NOT duplicate Thursday bar onto Friday
        with patch("src.core.pipeline.get_market_now", return_value=datetime(2026, 12, 18, 2, 30, tzinfo=_NY_TZ)), \
             patch("src.core.pipeline.get_market_today", return_value=date(2026, 12, 18)), \
             patch("src.core.pipeline.is_market_open", return_value=True):
            enh_overnight = pipe._enhance_context(
                raw_db_ctx,
                realtime_quote=stale_fh_quote,
                chip_data=None,
                trend_result=trend_stub,
                stock_name="SPACE EXPLORATION TECHN-CL A",
                extended_session={"status": "prev_close_only", "has_premarket": False, "has_regular": False},
                market_session="closed",
                before_regular_open=True,
            )
        self.assertEqual(enh_overnight["date"], "2026-12-17")
        self.assertAlmostEqual(enh_overnight["yesterday"]["close"], 147.21)
        self.assertNotIn("realtime", enh_overnight)

        # 10) Alpaca SIP+IEX 5m stitching, total_mv pre-market turnover, nanosecond 0-warning parse, and macro 0-result cache guard
        import warnings
        from data_provider.alpaca_fetcher import AlpacaFetcher
        from src.core.us_market_intelligence import fetch_alpaca_5m_bars

        with warnings.catch_warnings(record=True) as caught_ns:
            warnings.simplefilter("always")
            parsed_ns = AlpacaFetcher._parse_ny_datetime("2026-12-18T12:41:44.123456789Z")
        self.assertIsNotNone(parsed_ns)
        self.assertEqual(len([w for w in caught_ns if "nanoseconds" in str(w.message)]), 0)

        sip_resp = MagicMock(status_code=200)
        sip_resp.json.return_value = {
            "bars": [
                {"t": "2026-12-18T12:20:00Z", "o": 137.0, "h": 137.4, "l": 136.8, "c": 137.1, "v": 850000},
                {"t": "2026-12-18T12:25:00Z", "o": 137.1, "h": 137.2, "l": 136.6, "c": 136.8, "v": 920000},
            ]
        }
        iex_resp = MagicMock(status_code=200)
        iex_resp.json.return_value = {
            "bars": [
                {"t": "2026-12-18T12:25:00.000000Z", "o": 137.1, "h": 137.1, "l": 136.7, "c": 136.8, "v": 12000},
                {"t": "2026-12-18T12:40:00Z", "o": 136.8, "h": 136.9, "l": 136.5, "c": 136.67, "v": 45000},
            ]
        }
        with patch("src.core.us_market_intelligence.requests.get", side_effect=[sip_resp, iex_resp]):
            stitched_5m = fetch_alpaca_5m_bars("NVDA", api_key="PK1", api_secret="SK1")
        self.assertIsNotNone(stitched_5m)
        self.assertEqual(len(stitched_5m), 3)
        # Overlap bar at 12:25Z keeps SIP consolidated volume (920,000), not thin IEX volume (12,000)
        self.assertEqual(int(stitched_5m["Volume"].iloc[1]), 920000)
        self.assertAlmostEqual(float(stitched_5m["Close"].iloc[-1]), 136.67)

        # Alpaca pre-08:00 ET quote holds yesterday's IEX volume (1.2M) + Yahoo supplemented consolidated turnover (1.6737%) & total_mv:
        # MUST derive real ~0.0102% pre-market turnover from pm_amt / total_mv instead of 340x IEX/SIP mixed ratio (3.49%)!
        alp_pm_base = UnifiedRealtimeQuote(
            code="NVDA",
            name="英伟达",
            source=RealtimeSource.ALPACA,
            price=137.78,
            pre_close=137.97,
            volume=1_200_000,
            turnover_rate=1.6737,
            total_mv=3_350_000_000_000.0,
        )
        nvda_pm_quote = StockAnalysisPipeline._apply_us_extended_to_quote(
            code="NVDA",
            stock_name="英伟达",
            market_session="pre_market",
            realtime_quote=alp_pm_base,
            extended_session={
                "status": "ok",
                "source": "alpaca_iex",
                "prev_regular_close": 137.97,
                "has_premarket": True,
                "premarket_open": 137.20,
                "premarket_price": 136.67,
                "premarket_high": 137.50,
                "premarket_low": 136.40,
                "premarket_volume": 2_500_000,
                "premarket_vwap": 136.90,
                "premarket_gap_pct": -0.94,
                "premarket_rvol": 1.35,
            },
        )
        self.assertIsNotNone(nvda_pm_quote.turnover_rate)
        self.assertGreater(nvda_pm_quote.turnover_rate, 0.0)
        self.assertLess(nvda_pm_quote.turnover_rate, 0.05)
        self.assertAlmostEqual(nvda_pm_quote.volume_ratio, 1.35)

        # 11) Early regular-open (09:40 ET) SIP+IEX stitched RVOL stays apples-to-apples (~2.0x IEX-vs-IEX, not 0.05x)
        from src.core.us_intraday_metrics import analyze_us_intraday_bars

        early_idx = pd.DatetimeIndex(
            [
                datetime(2026, 12, 16, 9, 30, tzinfo=_NY_TZ),
                datetime(2026, 12, 16, 9, 35, tzinfo=_NY_TZ),
                datetime(2026, 12, 17, 9, 30, tzinfo=_NY_TZ),
                datetime(2026, 12, 17, 9, 35, tzinfo=_NY_TZ),
                datetime(2026, 12, 18, 9, 30, tzinfo=_NY_TZ),
                datetime(2026, 12, 18, 9, 35, tzinfo=_NY_TZ),
            ]
        )
        early_open_df = pd.DataFrame(
            {
                "Open": [135.0, 135.5, 137.0, 137.5, 138.0, 139.0],
                "High": [135.6, 136.0, 137.6, 138.0, 139.2, 140.5],
                "Low": [134.8, 135.2, 136.8, 137.2, 137.9, 138.8],
                "Close": [135.5, 135.8, 137.5, 137.9, 139.0, 140.2],
                # Prior days have 100% SIP consolidated volume (~1M/bar); today 09:30-09:35 only has IEX (~50k/bar)
                "Volume": [1_000_000, 1_000_000, 1_000_000, 1_000_000, 50_000, 50_000],
                "_is_sip": [True, True, True, True, False, False],
                "_iex_vol": [25_000.0, 25_000.0, 25_000.0, 25_000.0, 50_000.0, 50_000.0],
            },
            index=early_idx,
        )
        early_parsed = analyze_us_intraday_bars(
            early_open_df,
            prev_regular_close=137.97,
            now_et=datetime(2026, 12, 18, 9, 40, tzinfo=_NY_TZ),
        )
        self.assertEqual(early_parsed["status"], "ok")
        self.assertAlmostEqual(early_parsed["intraday_rvol"], 2.0, places=2)

        # 12) macro_policy skips SerpAPI/GoogleNewsRSS in primary pool, rescues 0-result with Brave, and never poisons shared_cache with 0 results
        from src.search_service import SearchResponse, SearchResult, SearchService

        today_iso = datetime.now().date().isoformat()
        old_iso = "2024-01-01"
        svc_rescue = SearchService(
            tavily_keys=["tv1"],
            brave_keys=["br1"],
            serpapi_keys=["sp1"],
            finnhub_keys=["fh1"],
            rss_news_enabled=True,
            searxng_public_instances_enabled=False,
        )
        by_name = {p.name: p for p in svc_rescue._providers}
        # First stock: Tavily returns only stale item (filtered to 0) -> Brave rescues with fresh macro news!
        by_name["Tavily"].search = MagicMock(
            return_value=SearchResponse(
                query="q",
                results=[SearchResult(title="Stale", snippet="s", url="https://a.com/1", source="a.com", published_date=old_iso)],
                provider="Tavily",
                success=True,
            )
        )
        by_name["Brave"].search = MagicMock(
            return_value=SearchResponse(
                query="q",
                results=[SearchResult(title="Fresh Fed macro", snippet="s", url="https://b.com/1", source="b.com", published_date=today_iso)],
                provider="Brave",
                success=True,
            )
        )
        by_name["SerpAPI"].search = MagicMock(
            return_value=SearchResponse(query="q", results=[], provider="SerpAPI", success=True)
        )
        by_name["FinnhubNews"].search = MagicMock(
            return_value=SearchResponse(
                query="q",
                results=[SearchResult(title="FH news", snippet="s", url="https://c.com/1", source="c.com", published_date=today_iso)],
                provider="FinnhubNews",
                success=True,
            )
        )
        by_name["GoogleNewsRSS"].search = MagicMock(
            return_value=SearchResponse(query="q", results=[], provider="GoogleNewsRSS", success=True)
        )
        with patch.object(svc_rescue, "_direct_sec_filings", return_value=SearchResponse(query="sec", results=[], provider="SEC", success=True)), \
             patch.object(svc_rescue, "_direct_us_china_exposure", return_value=SearchResponse(query="cn", results=[], provider="SEC", success=True)), \
             patch("src.search_service.time.sleep"):
            intel_res = svc_rescue.search_comprehensive_intel("NVDA", "英伟达")
        self.assertIn("macro_policy", intel_res)
        self.assertEqual(len(intel_res["macro_policy"].results), 1)
        self.assertEqual(intel_res["macro_policy"].results[0].title, "Fresh Fed macro")
        # Neither GoogleNewsRSS nor SerpAPI was selected in primary rotation when Tavily/Brave/FinnhubNews succeeded
        by_name["GoogleNewsRSS"].search.assert_not_called()
        # _provider_search forwards stock_code to SerpAPISearchProvider (accepts_stock_code=True)
        svc_rescue._provider_search(
            by_name["SerpAPI"],
            "site:sec.gov 英伟达 NVDA",
            max_results=3,
            days=3,
            stock_code="NVDA",
        )
        self.assertEqual(by_name["SerpAPI"].search.call_args.kwargs.get("stock_code"), "NVDA")

        # Verify empty filtered macro_policy is NOT cached in shared_cache
        svc_empty_cache = SearchService(
            tavily_keys=["tv1"],
            rss_news_enabled=False,
            searxng_public_instances_enabled=False,
        )
        svc_empty_cache._providers[0].search = MagicMock(
            return_value=SearchResponse(
                query="q",
                results=[SearchResult(title="Stale", snippet="s", url="https://a.com/1", source="a.com", published_date=old_iso)],
                provider="Tavily",
                success=True,
            )
        )
        with patch.object(svc_empty_cache, "_direct_sec_filings", return_value=SearchResponse(query="sec", results=[], provider="SEC", success=True)), \
             patch.object(svc_empty_cache, "_direct_us_china_exposure", return_value=SearchResponse(query="cn", results=[], provider="SEC", success=True)), \
             patch("src.search_service.time.sleep"):
            svc_empty_cache.search_comprehensive_intel("NVDA", "英伟达")
        self.assertEqual(len(svc_empty_cache._cache), 0)

    def test_premarket_0845_live_audit_fixes(self) -> None:
        import json as _json
        from src.analyzer import GeminiAnalyzer, normalize_analysis_result_signals
        from src.search_service import SearchResponse, SearchResult, SearchService
        from src.stock_analyzer import (
            BuySignal,
            MACDStatus,
            RSIStatus,
            StockTrendAnalyzer,
            TrendAnalysisResult,
            TrendStatus,
            VolumeStatus,
        )

        analyzer = GeminiAnalyzer.__new__(GeminiAnalyzer)

        # 1) Flat position ("观望" + "震荡偏多" + "hold") MUST NOT be rewritten to "持有", and DB reload keeps "观望"
        spcx_raw = _json.dumps(
            {
                "stock_name": "SPCX",
                "sentiment_score": 75,
                "trend_prediction": "震荡偏多",
                "operation_advice": "观望",
                "decision_type": "hold",
                "dashboard": {
                    "core_conclusion": {
                        "one_sentence": "空仓者耐心等待回踩企稳",
                        "signal_type": "持有观望",
                    }
                },
            }
        )
        spcx_flat = analyzer._parse_response(spcx_raw, "SPCX", "SPCX", has_position=False)
        self.assertEqual(spcx_flat.decision_type, "hold")
        self.assertEqual(spcx_flat.operation_advice, "观望")
        self.assertEqual(spcx_flat.sentiment_score, 59)
        self.assertEqual(spcx_flat.dashboard["core_conclusion"]["signal_type"], "持有观望")
        reloaded_flat = normalize_analysis_result_signals(spcx_flat)
        self.assertEqual(reloaded_flat.operation_advice, "观望")
        self.assertEqual(reloaded_flat.dashboard["core_conclusion"]["signal_type"], "持有观望")

        # Untracked portfolio ("status": "untracked") never forces flat position or leaks USD risk sizing
        from src.analyzer import _extract_known_has_position
        untracked_ctx = {"position_context": {"status": "untracked", "has_position": False, "currency": "CNY", "max_risk_per_trade_usd": 200}}
        self.assertIsNone(_extract_known_has_position(untracked_ctx))
        self.assertEqual(analyzer._build_position_context_block(untracked_ctx), "")

        # Compound add/close advice on flat account & plain-text fallback respect has_position=False
        flat_compound_buy = analyzer._parse_response(
            _json.dumps({"sentiment_score": 78, "trend_prediction": "看多", "operation_advice": "加仓/买入", "decision_type": "buy"}),
            "NVDA", "NVDA", has_position=False,
        )
        self.assertEqual(flat_compound_buy.operation_advice, "买入")
        flat_stop_sell = analyzer._parse_response(
            _json.dumps({"sentiment_score": 25, "trend_prediction": "看空", "operation_advice": "止损", "decision_type": "sell"}),
            "NVDA", "NVDA", has_position=False,
        )
        # 空仓给"止损"：无仓可止损，表达为观望回避（决策复核：空仓清仓/止损不能翻译成卖出）
        self.assertEqual(flat_stop_sell.operation_advice, "观望")
        self.assertEqual(flat_stop_sell.decision_type, "hold")
        flat_text_fallback = analyzer._parse_text_response("趋势震荡偏多，建议等待确认。", "NVDA", "NVDA", has_position=False)
        self.assertEqual(flat_text_fallback.operation_advice, "观望")

        # Active holding with "观望" under hold becomes "持有"; active holding "减仓" at 52分+震荡 stays "减仓"
        held_hold = analyzer._parse_response(spcx_raw, "SPCX", "SPCX", has_position=True)
        self.assertEqual(held_hold.operation_advice, "持有")

        trim_raw = _json.dumps(
            {
                "stock_name": "META",
                "sentiment_score": 52,
                "trend_prediction": "震荡",
                "operation_advice": "减仓",
                "decision_type": "sell",
            }
        )
        held_trim = analyzer._parse_response(trim_raw, "META", "META", has_position=True)
        self.assertEqual(held_trim.decision_type, "sell")
        self.assertEqual(held_trim.operation_advice, "减仓")
        self.assertEqual(held_trim.sentiment_score, 52)
        reloaded_trim = normalize_analysis_result_signals(held_trim)
        self.assertEqual(reloaded_trim.operation_advice, "减仓")
        self.assertEqual(reloaded_trim.decision_type, "sell")

        flat_trim = analyzer._parse_response(trim_raw, "META", "META", has_position=False)
        self.assertEqual(flat_trim.decision_type, "hold")
        self.assertEqual(flat_trim.operation_advice, "观望")

        # 2) StockTrendAnalyzer: 空头排列 near/below MA5 must NOT emit BuySignal.HOLD ("持有")
        trend_engine = StockTrendAnalyzer()
        amzn_bear = TrendAnalysisResult(
            code="AMZN",
            trend_status=TrendStatus.BEAR,
            trend_strength=25.0,
            ma5=254.0,
            ma10=260.0,
            ma20=268.0,
            current_price=259.1,
            bias_ma5=1.77,
            volume_status=VolumeStatus.INTRADAY_UNKNOWN,
            macd_status=MACDStatus.BEARISH,
            rsi_status=RSIStatus.NEUTRAL,
            support_ma5=True,
        )
        with patch("src.stock_analyzer.get_config", return_value=SimpleNamespace(bias_threshold=5.0)):
            trend_engine._generate_signal(amzn_bear)
        self.assertNotIn(amzn_bear.buy_signal, (BuySignal.HOLD, BuySignal.BUY, BuySignal.STRONG_BUY))
        self.assertFalse(any("回踩后可考虑" in r for r in amzn_bear.signal_reasons))

        # Monotonicity under bearish alignment: deeper crash (-10%) must NOT score higher than shallow dip (-2%)
        bear_shallow = TrendAnalysisResult(
            code="AMZN", trend_status=TrendStatus.BEAR, bias_ma5=-2.0,
            volume_status=VolumeStatus.NORMAL, macd_status=MACDStatus.BEARISH, rsi_status=RSIStatus.OVERSOLD,
        )
        bear_crash = TrendAnalysisResult(
            code="AMZN", trend_status=TrendStatus.BEAR, bias_ma5=-10.0,
            volume_status=VolumeStatus.NORMAL, macd_status=MACDStatus.BEARISH, rsi_status=RSIStatus.OVERSOLD,
        )
        with patch("src.stock_analyzer.get_config", return_value=SimpleNamespace(bias_threshold=5.0)):
            trend_engine._generate_signal(bear_shallow)
            trend_engine._generate_signal(bear_crash)
        self.assertLessEqual(bear_crash.signal_score, bear_shallow.signal_score)

        # 3) IntradaySentinel: wait_watch blocks left-side pullback_buy, keeps right-side breakout_buy
        dell_res = AnalysisResult(
            code="DELL",
            name="戴尔科技",
            sentiment_score=42,
            trend_prediction="震荡偏空",
            operation_advice="观望",
            decision_type="hold",
            current_price=337.11,
            dashboard={
                "core_conclusion": {"one_sentence": "空头排列，全天观望"},
                "battle_plan": {
                    "intraday_watch": {
                        "playbook_mode": "pullback_buy",  # even if LLM mislabeled, <=49/偏空 coerces to wait_watch
                        "breakout_buy": 340.01,
                        "pullback_buy_low": 326.74,
                        "pullback_buy_high": 337.11,
                        "hard_stop": 270.14,
                        "take_profit_1": 382.03,
                        "min_rvol": 1.3,
                    }
                },
            },
        )
        watch_entry = self.sentinel.register_analysis_watch("DELL", "戴尔科技", dell_res, trading_day="2026-12-18")
        self.assertEqual(watch_entry["playbook_mode"], "wait_watch")

        fake_cfg = MagicMock()
        fake_cfg.stock_list = ["DELL"]
        fake_cfg.intraday_anomaly_pct = 5.0
        fake_cfg.has_search_capability_enabled.return_value = False
        fake_cfg.max_sector_positions = 2
        fake_cfg.max_risk_per_trade_usd = 0.0
        fake_cfg.account_capital_usd = 0.0

        self.mock_fetcher.get_us_macro_and_index_context.return_value = {"indices": {"QQQ": {"change_pct": -0.3}}}
        self.mock_fetcher.get_us_extended_session.return_value = {
            "status": "ok",
            "session_date": "2026-12-18",
            "has_regular": True,
            "regular_price": 335.0,
            "regular_change_pct": -4.1,
            "intraday_vwap": 338.0,
            "above_intraday_vwap": False,
            "intraday_rvol": 1.1,
            "minutes_since_open": 25,
            "last_bar_is_green": True,
            "last_bar_lower_wick_ratio": 0.5,
            "return_15m_pct": -0.5,
        }
        with patch("src.services.intraday_sentinel_service.get_config", return_value=fake_cfg), \
             patch("src.services.intraday_sentinel_service.get_market_today", return_value=date(2026, 12, 18)), \
             patch.object(self.sentinel, "_dispatch_alert"):
            dip_events = self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 18, 9, 55, tzinfo=_NY_TZ))
        self.assertEqual([e["kind"] for e in dip_events], [])

        # Right-side confirmed volume breakout above VWAP still triggers
        self.mock_fetcher.get_us_extended_session.return_value = {
            "status": "ok",
            "session_date": "2026-12-18",
            "has_regular": True,
            "regular_price": 341.0,
            "regular_change_pct": -2.4,
            "intraday_vwap": 339.2,
            "above_intraday_vwap": True,
            "intraday_rvol": 1.6,
            "minutes_since_open": 40,
            "last_bar_is_green": True,
            "last_bar_lower_wick_ratio": 0.2,
            "return_15m_pct": 1.2,
        }
        with patch("src.services.intraday_sentinel_service.get_config", return_value=fake_cfg), \
             patch("src.services.intraday_sentinel_service.get_market_today", return_value=date(2026, 12, 18)), \
             patch.object(self.sentinel, "_dispatch_alert"):
            bo_events = self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 18, 10, 10, tzinfo=_NY_TZ))
        self.assertEqual([e["kind"] for e in bo_events], ["breakout_buy"])

        # 4) Options Call Wall strictly >= spot, Put Wall strictly <= spot; Prompt 数据日期 fallback
        calls_df = pd.DataFrame(
            [
                {"strike": 700.0, "volume": 5000, "openInterest": 40000},
                {"strike": 720.0, "volume": 3000, "openInterest": 15000},
            ]
        )
        puts_df = pd.DataFrame(
            [
                {"strike": 710.0, "volume": 4000, "openInterest": 35000},
                {"strike": 690.0, "volume": 2000, "openInterest": 12000},
            ]
        )
        opt_meta = summarize_options_chain_frames([calls_df], [puts_df], spot_price=706.22, expirations=["2026-12-25"])
        self.assertEqual(opt_meta["call_wall"], 720.0)
        self.assertEqual(opt_meta["put_wall"], 690.0)
        opt_spotless = summarize_options_chain_frames([calls_df], [puts_df], spot_price=None, expirations=["2026-12-25"])
        self.assertIsNone(opt_spotless["call_wall"])
        self.assertIsNone(opt_spotless["put_wall"])

        with patch("src.analyzer.get_config", return_value=SimpleNamespace(bias_threshold=5.0)):
            meta_prompt = analyzer._format_prompt(
                {"code": "META", "stock_name": "META", "date": "2026-12-18", "analysis_date": "2026-12-18", "today": {"close": 706.22}},
                "META",
                None,
            )
        self.assertNotIn("| **数据日期** | **未知**", meta_prompt)
        self.assertIn("| **数据日期** | **2026-12-18**", meta_prompt)

        # 5) US pre-market session-aware window (2d on Tue-Fri, 4d on Monday), HTML tag & portal cleanup, SEC recency
        fri_d = date(2026, 12, 18)
        d0 = fri_d.isoformat()
        d1 = (fri_d - timedelta(days=1)).isoformat()
        d2 = (fri_d - timedelta(days=2)).isoformat()
        d16 = (fri_d - timedelta(days=16)).isoformat()
        d20 = (fri_d - timedelta(days=20)).isoformat()
        d240 = (fri_d - timedelta(days=240)).isoformat()

        svc_pm = SearchService(
            tavily_keys=["tv1"],
            rss_news_enabled=False,
            searxng_public_instances_enabled=False,
            news_max_age_days=3,
            news_strategy_profile="short",
        )
        svc_pm._providers[0].search = MagicMock(
            return_value=SearchResponse(
                query="q",
                results=[
                    SearchResult(title="Portal", snippet="q", url="https://ca.finance.yahoo.com/quote/META", source="yahoo.com", published_date=d0),
                    SearchResult(title="2d old", snippet="old", url="https://a.com/old", source="a.com", published_date=d2),
                    SearchResult(title="<strong>Overnight</strong><br/>Beat", snippet="<b>EPS</b><wbr/> up\nnext", url="https://a.com/new", source="a.com", published_date=d1),
                ],
                provider="Tavily",
                success=True,
            )
        )
        svc_pm._us_sec_adapter = MagicMock()
        svc_pm._us_sec_adapter.get_recent_filings.return_value = {
            "status": "ok",
            "items": [
                {"form": "4", "filed": d16, "url": "https://www.sec.gov/Archives/f4a"},
                {"form": "4", "filed": d16, "url": "https://www.sec.gov/Archives/f4b"},
                {"form": "4", "filed": d16, "url": "https://www.sec.gov/Archives/f4c"},
                {"form": "4", "filed": d16, "url": "https://www.sec.gov/Archives/f4d"},
                {"form": "10-Q", "filed": d20, "url": "https://www.sec.gov/Archives/10q"},
                {"form": "6-K", "filed": d240, "url": "https://www.sec.gov/Archives/3"},
            ],
        }
        with patch("src.core.trading_calendar.get_market_session", return_value="pre_market"), \
             patch("src.core.trading_calendar.get_market_today", return_value=fri_d), \
             patch("src.core.trading_calendar.is_market_open", side_effect=lambda m, dt: dt.weekday() < 5), \
             patch.object(svc_pm, "_direct_us_china_exposure", return_value=SearchResponse(query="cn", results=[], provider="SEC", success=True)), \
             patch("src.search_service.time.sleep"):
            pm_intel = svc_pm.search_comprehensive_intel("META", "META")
        self.assertEqual([r.title for r in pm_intel["latest_news"].results], ["Overnight Beat"])
        self.assertEqual(pm_intel["latest_news"].results[0].snippet, "EPS up next")
        # 4 stale Form 4s (16d) were dropped, revealing the valid 20-day-old 10-Q!
        self.assertEqual(len(pm_intel["official_filings"].results), 1)
        self.assertIn("10-Q", pm_intel["official_filings"].results[0].title)

        # On Monday 08:45 ET (2026-12-21), US pre-market window automatically expands to 4 days (covering Friday 12-18 post-market!)
        mon_d = date(2026, 12, 21)
        with patch("src.core.trading_calendar.get_market_session", return_value="pre_market"), \
             patch("src.core.trading_calendar.get_market_today", return_value=mon_d), \
             patch("src.core.trading_calendar.is_market_open", side_effect=lambda m, dt: dt.weekday() < 5):
            self.assertEqual(svc_pm._resolve_market_news_window_days("us"), 4)
            mon_fmt = svc_pm.format_intel_report(
                {
                    "macro_policy": SearchResponse(
                        query="q",
                        results=[SearchResult(title="Fri AMC Earnings", snippet="beat", url="https://a.com/fri", source="a.com", published_date="2026-12-18")],
                        provider="Tavily",
                        success=True,
                    )
                },
                "META",
            )
        self.assertIn("周末/休市未开盘新催化", mon_fmt)

        # Ultra-short + NEWS_MAX_AGE_DAYS=2 in Friday US pre-market resolves to 2 days (protects overnight post-market!)
        svc_ultra = SearchService(
            tavily_keys=["tv1"],
            rss_news_enabled=False,
            searxng_public_instances_enabled=False,
            news_max_age_days=2,
            news_strategy_profile="ultra_short",
        )
        with patch("src.core.trading_calendar.get_market_session", return_value="pre_market"), \
             patch("src.core.trading_calendar.get_market_today", return_value=fri_d), \
             patch("src.core.trading_calendar.is_market_open", side_effect=lambda m, dt: dt.weekday() < 5):
            self.assertEqual(svc_ultra._resolve_market_news_window_days("us"), 2)

    def test_intraday_audit_fixes_finnhub_code_query_cleanup_news_dedup_and_postmarket(self) -> None:
        from data_provider.realtime_types import RealtimeSource, UnifiedRealtimeQuote
        from scripts.check_server_env import Report as EnvReport, check_schedule
        from src.analyzer import AnalysisResult, GeminiAnalyzer
        from src.core.pipeline import StockAnalysisPipeline
        from src.search_service import (
            FinnhubNewsProvider,
            SearchResponse,
            SearchResult,
            SearchService,
            _clean_stock_name_for_search,
        )
        from src.services.intraday_sentinel_service import _matches_breaking_keyword
        from src.services.system_config_service import SystemConfigService
        from src.stock_analyzer import StockTrendAnalyzer

        # 1) Broker share-class / ADR / '-C' suffix sanitization
        self.assertEqual(_clean_stock_name_for_search("META PLATFORMS INC-CLASS A"), "META PLATFORMS")
        self.assertEqual(_clean_stock_name_for_search("TAIWAN SEMICONDUCTOR-SP ADR"), "TAIWAN SEMICONDUCTOR")
        self.assertEqual(_clean_stock_name_for_search("ASML HOLDING NV-NY REG SHS"), "ASML HOLDING")
        self.assertEqual(_clean_stock_name_for_search("DELL TECHNOLOGIES -C"), "DELL TECHNOLOGIES")
        self.assertEqual(_clean_stock_name_for_search("COCA-COLA CO"), "COCA-COLA")

        # 2) search_stock_news forwards stock_code to FinnhubNewsProvider & skips Finnhub on 'market' / A-share
        svc_free = SearchService(
            finnhub_keys=["fh-test-key"],
            rss_news_enabled=True,
            searxng_public_instances_enabled=False,
            news_max_age_days=1,
            news_strategy_profile="ultra_short",
        )
        today_us = date(2026, 12, 18)
        # 2026-12-18 15:00 UTC = 10:00 ET
        ts_10am_et = int(datetime(2026, 12, 18, 15, 0, tzinfo=ZoneInfo("UTC")).timestamp())
        fh_payload = [
            {
                "datetime": ts_10am_et,
                "headline": "Dell Technologies announces new AI server contract",
                "summary": "Enterprise order book expands",
                "url": "https://example.com/dell-ai",
                "source": "Reuters",
            }
        ]
        mock_fh_resp = MagicMock(status_code=200)
        mock_fh_resp.json.return_value = fh_payload
        mock_fh_resp.raise_for_status.return_value = None

        with patch("src.search_service.requests.get", return_value=mock_fh_resp) as mock_get, \
             patch("src.core.trading_calendar.get_market_today", return_value=today_us):
            dell_news = svc_free.search_stock_news("DELL", "DELL TECHNOLOGIES -C", max_results=2)
            self.assertTrue(dell_news.success)
            self.assertEqual(dell_news.provider, "FinnhubNews")
            self.assertEqual(len(dell_news.results), 1)
            self.assertEqual(dell_news.results[0].published_ts, float(ts_10am_et))
            self.assertNotIn(" -C", dell_news.query)
            # Only Finnhub was called; GoogleNewsRSS was NOT hit!
            self.assertEqual(mock_get.call_count, 1)
            self.assertEqual(mock_get.call_args.kwargs["params"]["symbol"], "DELL")

        self.assertIsNone(FinnhubNewsProvider._to_finnhub_symbol("market"))
        self.assertIsNone(FinnhubNewsProvider._to_finnhub_symbol("600519"))

        # 3) Word-boundary breaking-news matcher & full-batch / pre-report dedup
        self.assertFalse(_matches_breaking_keyword("Morgan Stanley Bank reiterates neutral view on memory"))
        self.assertFalse(_matches_breaking_keyword("Federal highway broadband commission upbeat on demand"))
        self.assertTrue(_matches_breaking_keyword("US Commerce Dept imposes new chip export ban"))
        self.assertTrue(_matches_breaking_keyword("Micron misses Q2 guidance in 8-K filing"))

        res_mu = AnalysisResult(
            code="MU",
            name="MICRON TECHNOLOGY INC",
            sentiment_score=45,
            trend_prediction="震荡偏空",
            operation_advice="观望",
            decision_type="hold",
            dashboard={"battle_plan": {"intraday_watch": {"playbook_mode": "wait_watch", "breakout_buy": 819.0}}},
            success=True,
        )
        self.sentinel.register_analysis_watch(
            "MU",
            "MICRON TECHNOLOGY INC",
            res_mu,
            trading_day="2026-12-18",
            known_headlines=["Pre-market MU guidance recap already in morning report"],
        )
        state = self.sentinel._load_state(trading_day="2026-12-18")
        reg_ts = float(state["watches"]["MU"]["registered_ts"])

        batch_resp = SearchResponse(
            query="MU stock latest news",
            results=[
                SearchResult(
                    title="Pre-market MU guidance recap already in morning report",
                    snippet="guidance",
                    url="https://a.com/1",
                    source="Yahoo",
                    published_date="2026-12-18",
                    published_ts=reg_ts + 10.0,
                ),
                SearchResult(
                    title="Earlier morning MU upgrade published before report",
                    snippet="upgrade",
                    url="https://a.com/2",
                    source="CNBC",
                    published_date="2026-12-18",
                    published_ts=reg_ts - 600.0,
                ),
                SearchResult(
                    title="Fresh intraday MU 8-K contract announcement #1",
                    snippet="contract",
                    url="https://a.com/3",
                    source="Reuters",
                    published_date="2026-12-18",
                    published_ts=reg_ts + 300.0,
                ),
                SearchResult(
                    title="Same-batch syndicated MU contract story #2",
                    snippet="contract",
                    url="https://a.com/4",
                    source="Bloomberg",
                    published_date="2026-12-18",
                    published_ts=reg_ts + 305.0,
                ),
            ],
            provider="FinnhubNews",
            success=True,
        )
        real_cfg = Config(stock_list=["MU"], finnhub_api_keys=["fh-key"])
        # 决策时点固定在最新一条新闻之后 10 分钟：新闻比注册晚 300s，正好落在"未来新闻"5 分钟容差边界上，
        # 用真实时钟会因 registered_ts 四舍五入而偶发被判为未来新闻
        with patch("src.services.intraday_sentinel_service.get_config", return_value=real_cfg), \
             patch("src.services.intraday_sentinel_service.get_market_today", return_value=today_us), \
             patch("src.search_service._market_now_ts", return_value=reg_ts + 905.0), \
             patch("src.search_service.SearchService.search_stock_news", return_value=batch_resp):
            first_hit = self.sentinel._check_breaking_headline(
                "MU", "MICRON TECHNOLOGY INC", state, allow_quota_search=False
            )
            self.assertIsNotNone(first_hit)
            self.assertIn("Fresh intraday MU 8-K contract announcement #1", first_hit)
            # Second call on the same batch returns None (no drip-feeding of story #2!)
            second_hit = self.sentinel._check_breaking_headline(
                "MU", "MICRON TECHNOLOGY INC", state, allow_quota_search=False
            )
            self.assertIsNone(second_hit)

        # 4) Post-market (16:20 ET) Alpaca IEX quote must NOT overwrite settled SIP full-day volume,
        #    and post-market prompt renders 收盘价 + 盘后最新价 vs regular close
        pipe = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
        pipe.config = Config(stock_list=["NVDA"], enable_realtime_technical_indicators=True)
        pipe.search_service = None
        pipe.fetcher_manager = MagicMock()
        settled_df = pd.DataFrame(
            [
                {
                    "code": "NVDA",
                    "date": date(2026, 11, 20) + timedelta(days=i),
                    "open": 135.0,
                    "high": 138.0,
                    "low": 134.0,
                    "close": 136.0,
                    "volume": 40_000_000,
                    "amount": 5_440_000_000.0,
                    "pct_chg": 0.5,
                }
                for i in range(28)
            ]
            + [
                {
                    "code": "NVDA",
                    "date": today_us,
                    "open": 136.0,
                    "high": 141.0,
                    "low": 135.5,
                    "close": 140.0,
                    "volume": 48_000_000,
                    "amount": 6_720_000_000.0,
                    "pct_chg": 2.94,
                }
            ]
        )
        alpaca_iex_quote = UnifiedRealtimeQuote(
            code="NVDA",
            name="NVIDIA",
            source=RealtimeSource.ALPACA,
            price=140.0,
            open_price=136.0,
            high=141.0,
            low=135.5,
            pre_close=136.0,
            change_pct=2.94,
            volume=1_100_000,  # ~2.3% IEX-only share
            amount=154_000_000.0,
        )
        with patch("src.core.pipeline.get_market_now", return_value=datetime(2026, 12, 18, 16, 20, tzinfo=ZoneInfo("America/New_York"))), \
             patch("src.core.pipeline.is_market_open", return_value=True):
            aug_df = pipe._augment_historical_with_realtime(settled_df, alpaca_iex_quote, "NVDA")
            self.assertEqual(int(aug_df.iloc[-1]["volume"]), 48_000_000)
            trend_res = StockTrendAnalyzer().analyze(aug_df, "NVDA")
            ext_post = {
                "status": "ok",
                "prev_regular_close": 136.0,
                "has_regular": True,
                "regular_price": 140.0,
                "intraday_vwap": 138.8,
                "above_intraday_vwap": True,
                "intraday_rvol": 1.2,
                "has_postmarket": True,
                "postmarket_price": 142.8,
                "postmarket_last_time_et": "16:20",
                "postmarket_change_pct": 5.0,  # vs yesterday 136.0, whereas vs regular 140.0 is +2.00%
            }
            enhanced_post = pipe._enhance_context(
                {
                    "code": "NVDA",
                    "date": "2026-12-18",
                    "today": settled_df.iloc[-1].to_dict(),
                    "yesterday": settled_df.iloc[-2].to_dict(),
                    "history": settled_df.to_dict("records"),
                },
                alpaca_iex_quote,
                None,
                trend_res,
                "NVIDIA",
                extended_session=ext_post,
                position_context={"symbol": "NVDA", "status": "flat", "has_position": False},
                market_session="post_market",
                before_regular_open=False,
            )
        self.assertEqual(int(enhanced_post["today"]["volume"]), 48_000_000)
        self.assertAlmostEqual(float(enhanced_post["volume_change_ratio"]), 1.2, places=2)

        analyzer_inst = GeminiAnalyzer.__new__(GeminiAnalyzer)
        post_prompt = analyzer_inst._format_prompt(enhanced_post, "NVIDIA")
        self.assertIn("| 收盘价 | 140.00 美元 |", post_prompt)
        self.assertNotIn("最新价（分析时点快照，非收盘价）", post_prompt)
        self.assertIn("今日常规盘收盘价", post_prompt)
        self.assertIn("142.80 美元（较今日收盘 +2.00%）", post_prompt)

        # 5) Multi-time SCHEDULE_TIME validation in check_server_env & SystemConfigService
        rep_ok = EnvReport()
        check_schedule({"SCHEDULE_ENABLED": "false", "SCHEDULE_TIME": "08:45,16:20"}, rep_ok)
        self.assertEqual(rep_ok.by_level("ERROR"), [])

        rep_bad = EnvReport()
        check_schedule({"SCHEDULE_ENABLED": "false", "SCHEDULE_TIME": "08:45,25:70"}, rep_bad)
        self.assertEqual(len(rep_bad.by_level("ERROR")), 1)

        issues_ok = SystemConfigService._validate_value(
            "SCHEDULE_TIME",
            "08:45,16:20",
            {"data_type": "time", "validation": {"pattern": r"^([01]\d|2[0-3]):[0-5]\d(\s*[,，]\s*([01]\d|2[0-3]):[0-5]\d)*$"}},
        )
        self.assertEqual(issues_ok, [])
        # Generic single-time schema without multi-time validation.pattern rejects comma-separated values
        issues_single = SystemConfigService._validate_value(
            "OTHER_TIME",
            "08:45,16:20",
            {"data_type": "time", "validation": {}},
        )
        self.assertEqual(len(issues_single), 1)

    def test_adversarial_audit_postmarket_and_search_edge_cases(self):
        """Regression tests for zero-bias adversarial audit findings (P0-1/P0-2/P1-1..P1-9/P2-1..P2-4)."""
        from datetime import date, datetime, timedelta
        from zoneinfo import ZoneInfo
        import pandas as pd
        from data_provider.realtime_types import RealtimeSource, UnifiedRealtimeQuote
        from src.config import Config
        from src.core.pipeline import StockAnalysisPipeline
        from src.core.trade_plan import build_trade_plan
        from src.repositories.backtest_repo import BacktestRepository
        from src.search_service import (
            FinnhubNewsProvider,
            SearchResponse,
            SearchResult,
            SearchService,
            _clean_stock_name_for_search,
        )
        from src.services.intraday_sentinel_service import _matches_breaking_keyword

        # 1) P1-3 & P1-4: Slash/ampersand/HKEX name cleaning & Finnhub symbol edge cases
        self.assertEqual(_clean_stock_name_for_search("RE/MAX HOLDINGS INC"), "RE/MAX HOLDINGS")
        self.assertEqual(_clean_stock_name_for_search("NOVO NORDISK A/S-SPONS ADR"), "NOVO NORDISK")
        self.assertEqual(_clean_stock_name_for_search("JPMORGAN CHASE & CO"), "JPMORGAN CHASE")
        self.assertEqual(_clean_stock_name_for_search("MERCK & CO INC"), "MERCK")
        self.assertEqual(_clean_stock_name_for_search("AT&T INC"), "AT&T")
        self.assertEqual(_clean_stock_name_for_search("WALT DISNEY CO/THE"), "WALT DISNEY")
        self.assertEqual(_clean_stock_name_for_search("BAIDU INC/CAYMAN ISL-A"), "BAIDU")
        self.assertEqual(_clean_stock_name_for_search("美团-W"), "美团")
        self.assertEqual(_clean_stock_name_for_search("阿里巴巴-SW"), "阿里巴巴")

        self.assertEqual(FinnhubNewsProvider._to_finnhub_symbol("BRK-B"), "BRK.B")
        self.assertEqual(FinnhubNewsProvider._to_finnhub_symbol("00700.HK"), "0700.HK")
        self.assertEqual(FinnhubNewsProvider._to_finnhub_symbol("HKD"), "HKD")
        self.assertIsNone(FinnhubNewsProvider._to_finnhub_symbol("^GSPC"))
        self.assertIsNone(FinnhubNewsProvider._to_finnhub_symbol("SPX"))
        self.assertIsNone(FinnhubNewsProvider._to_finnhub_symbol("SS600519"))
        self.assertIsNone(FinnhubNewsProvider._to_finnhub_symbol("NASDAQ:NVDA"))
        self.assertTrue(SearchService._is_foreign_stock("BRK-B"))
        self.assertTrue(SearchService._is_foreign_stock("0700.HK"))

        # 2) P1-2: FinnhubNewsProvider (supports_stock_lookup=True) skipped in search_stock_events
        svc = SearchService(
            finnhub_keys=["fh-test"],
            rss_news_enabled=True,
            searxng_public_instances_enabled=False,
        )
        with patch.object(FinnhubNewsProvider, "search") as mock_fh_events, \
             patch("src.search_service.RSSNewsProvider.search", return_value=SearchResponse(
                 query="NVDA (earnings report)",
                 results=[SearchResult(title="NVDA earnings", snippet="Q4", url="https://x.com/e", source="RSS")],
                 provider="GoogleNewsRSS",
                 success=True,
             )):
            ev_resp = svc.search_stock_events("NVDA", "NVIDIA CORP")
            self.assertTrue(ev_resp.success)
            self.assertEqual(ev_resp.provider, "GoogleNewsRSS")
            mock_fh_events.assert_not_called()

        # 3) P2-3: Clickbait / boilerplate breaking-keyword exclusions
        self.assertFalse(_matches_breaking_keyword("Don't Miss These 3 AI Stocks"))
        self.assertFalse(_matches_breaking_keyword("Unusual options contracts volume in NVDA"))
        self.assertFalse(_matches_breaking_keyword("Company expands cloud product offerings"))
        self.assertTrue(_matches_breaking_keyword("Company announces $500M secondary offering"))
        self.assertTrue(_matches_breaking_keyword("NVDA Q4 EPS missed consensus"))

        # 4) P0-2: build_trade_plan at 16:20 ET post_market must NOT resurrect 08:45 ET morning premarket_high gap_and_go!
        hist_rows = [
            {
                "date": (date(2026, 11, 20) + timedelta(days=i)).isoformat(),
                "open": 100.0,
                "high": 102.0,
                "low": 98.0,
                "close": 100.0,
                "volume": 10_000_000,
            }
            for i in range(25)
        ]
        stale_pm_ext = {
            "status": "ok",
            "session_date": "2026-12-18",
            "prev_regular_close": 100.0,
            "has_premarket": True,
            "premarket_price": 106.0,
            "premarket_high": 107.0,
            "premarket_low": 104.5,
            "premarket_change_pct": 6.0,
            "has_regular": True,
            "regular_price": 99.0,  # Faded during regular hours!
            "has_postmarket": True,
            "postmarket_price": 99.2,
            "effective_price": 99.2,
        }
        plan_post = build_trade_plan(
            {
                "code": "NVDA",
                "market": "us",
                "market_session": "post_market",
                "before_regular_open": False,
                "today": {"close": 99.0, "high": 106.5, "low": 98.5},
                "history": hist_rows,
                "extended_session": stale_pm_ext,
                "position_context": {"status": "flat", "has_position": False},
            }
        )
        self.assertNotEqual(
            (plan_post.get("intraday_watch_rules") or {}).get("playbook_mode"),
            "gap_and_go",
        )
        self.assertNotAlmostEqual(
            float((plan_post.get("intraday_watch_rules") or {}).get("breakout_buy") or 0.0),
            107.16,
            places=1,
        )

        # 5) P0-1 & P1-1: Unsettled T-1 daily table at 16:20 ET with Alpaca IEX quote must NOT score fake SHRINK_VOLUME_DOWN!
        today_us = date(2026, 12, 18)
        t_minus_1_df = pd.DataFrame(
            [
                {
                    "code": "NVDA",
                    "date": date(2026, 11, 18) + timedelta(days=i),
                    "open": 135.0,
                    "high": 138.0,
                    "low": 134.0,
                    "close": 136.0,
                    "volume": 45_000_000,
                    "amount": 6_120_000_000.0,
                    "pct_chg": 0.4,
                }
                for i in range(25)
            ]
        )  # Last row is 2026-12-12 (< 2026-12-18, simulating unsettled T-1 DB)
        alpaca_pullback_q = UnifiedRealtimeQuote(
            code="NVDA",
            name="NVIDIA",
            source=RealtimeSource.ALPACA,
            price=134.5,  # Down today
            open_price=136.2,
            high=136.8,
            low=134.0,
            pre_close=136.0,
            change_pct=-1.10,
            volume=950_000,  # Tiny ~2.1% IEX-only volume!
            amount=127_000_000.0,
        )
        from src.enums import ReportType
        from src.stock_analyzer import StockTrendAnalyzer

        pipe = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
        pipe.config = Config(stock_list=["NVDA"], enable_realtime_technical_indicators=True, enable_realtime_quote=True)
        pipe.fetcher_manager = MagicMock()
        pipe.db = MagicMock()
        pipe.trend_analyzer = StockTrendAnalyzer()
        pipe.search_service = None
        pipe.benchmark_service = MagicMock()
        pipe.benchmark_service.snapshot.return_value = {}
        pipe.calibration_service = None
        pipe.analyzer = MagicMock()
        pipe.analyzer.is_available.return_value = False
        pipe.fetcher_manager.get_realtime_quote.return_value = alpaca_pullback_q
        pipe.fetcher_manager.get_chip_distribution.return_value = None
        pipe.fetcher_manager.get_fundamental_context.return_value = {}
        pipe.fetcher_manager.get_us_extended_session.return_value = {"status": "unavailable"}
        pipe.fetcher_manager.get_us_options_positioning.return_value = {}
        pipe.fetcher_manager.get_us_macro_and_index_context.return_value = {}
        pipe.fetcher_manager.get_us_institutional_signals.return_value = {}
        pipe.fetcher_manager.get_us_social_sentiment.return_value = {}
        fake_bars = [SimpleNamespace(to_dict=lambda row=r: dict(row)) for r in t_minus_1_df.to_dict("records")]
        pipe.db.get_data_range.return_value = fake_bars
        pipe.db.get_analysis_context.return_value = {
            "code": "NVDA",
            "date": "2026-12-12",
            "today": t_minus_1_df.iloc[-1].to_dict(),
            "yesterday": t_minus_1_df.iloc[-2].to_dict(),
            "history": t_minus_1_df.to_dict("records"),
        }

        captured_trend = {}
        orig_analyze = pipe.trend_analyzer.analyze

        def _spy_trend(df_arg, code_arg, *a, **kw):
            res = orig_analyze(df_arg, code_arg, *a, **kw)
            captured_trend["intraday"] = kw.get("intraday")
            captured_trend["result"] = res
            return res

        pipe.trend_analyzer.analyze = _spy_trend

        with patch("src.core.pipeline.get_market_now", return_value=datetime(2026, 12, 18, 16, 20, tzinfo=ZoneInfo("America/New_York"))), \
             patch("src.core.pipeline.get_market_today", return_value=today_us), \
             patch("src.core.pipeline.get_market_session", return_value="post_market"), \
             patch("src.core.pipeline.is_market_open", return_value=True):
            aug_unsettled = pipe._augment_historical_with_realtime(t_minus_1_df, alpaca_pullback_q, "NVDA")
            self.assertEqual(int(aug_unsettled.iloc[-1]["volume"]), 0)
            pipe.analyze_stock("NVDA", ReportType.SIMPLE, "q-audit-1")
            self.assertTrue(captured_trend.get("intraday"))
            self.assertNotEqual(captured_trend["result"].volume_status.value, "缩量下跌")

        # 6) P1-5: Routine news suppression does NOT blind price-spike catalyst lookup, AND post-market watches carry over to next trading day
        mock_res = SimpleNamespace(
            name="NVIDIA",
            decision_type="buy",
            operation_advice="买入",
            sentiment_score=76,
            trend_prediction="看多",
            analysis_summary="Strong setup",
            current_price=140.0,
            dashboard={
                "core_conclusion": {"one_sentence": "Hold/buy"},
                "battle_plan": {
                    "intraday_watch": {
                        "playbook_mode": "pullback_or_breakout",
                        "pullback_buy_low": 137.0,
                        "pullback_buy_high": 138.5,
                        "hard_stop": 134.0,
                        "take_profit_1": 146.0,
                    }
                },
            },
        )
        with patch("src.services.intraday_sentinel_service.datetime") as mock_dt, \
             patch("src.services.intraday_sentinel_service.is_market_open", return_value=True):
            mock_dt.now.return_value = datetime(2026, 12, 18, 16, 22, tzinfo=ZoneInfo("America/New_York"))
            reg_entry = self.sentinel.register_analysis_watch(
                "NVDA",
                "NVIDIA",
                mock_res,
                trading_day="2026-12-18",
                known_headlines=["NVDA raises Q1 guidance above consensus"],
            )
            self.assertTrue(reg_entry["for_next_session"])

        # Next trading day rollover carries the 16:22 ET watch forward!
        next_day_state = self.sentinel._load_state(trading_day="2026-12-21")
        self.assertIn("NVDA", next_day_state["watches"])
        self.assertFalse(next_day_state["watches"]["NVDA"]["for_next_session"])

        # And on the same day, routine sweep ignores the seeded headline, while allow_quota_search=True (price spike) CAN still cite it!
        same_day_state = self.sentinel._load_state(trading_day="2026-12-18")
        seeded_resp = SearchResponse(
            query="NVDA stock latest news",
            results=[
                SearchResult(
                    title="NVDA raises Q1 guidance above consensus",
                    snippet="guidance",
                    url="https://cnbc.com/nvda",
                    source="CNBC",
                    published_date="2026-12-18",
                )
            ],
            provider="FinnhubNews",
            success=True,
        )
        cfg_fh = Config(stock_list=["NVDA"], finnhub_api_keys=["fh-key"])
        with patch("src.services.intraday_sentinel_service.get_config", return_value=cfg_fh), \
             patch("src.services.intraday_sentinel_service.get_market_today", return_value=today_us), \
             patch("src.search_service.SearchService.search_stock_news", return_value=seeded_resp):
            self.assertIsNone(
                self.sentinel._check_breaking_headline("NVDA", "NVIDIA", same_day_state, allow_quota_search=False)
            )
            spike_hl = self.sentinel._check_breaking_headline("NVDA", "NVIDIA", same_day_state, allow_quota_search=True)
            self.assertIsNotNone(spike_hl)
            self.assertIn("NVDA raises Q1 guidance above consensus", spike_hl)

        # 7) P1-9: Post-market reference price extraction for after-hours earnings gap backtests
        snap_json = '{"enhanced_context": {"market_session": "post_market", "extended_session": {"has_postmarket": true, "postmarket_price": 152.4, "regular_price": 140.0}}}'
        self.assertAlmostEqual(
            BacktestRepository.parse_postmarket_reference_price(snap_json),
            152.4,
        )

    def test_market_review_truncation_continuation_telegram_chunking_and_full_quick_panel(self) -> None:
        import main as main_mod
        from src.core.market_profile import US_PROFILE
        from src.core.market_strategy import get_market_strategy_blueprint
        from src.market_analyzer import MarketAnalyzer, MarketIndex, MarketOverview

        # 1) Reproduce exact mid-word cutoff ("...面临通") and verify seamless continuation + overlap dedup
        partial_part = (
            "## 2026-12-21 美股盘前大盘风向与宏观排雷晨报\n\n"
            "### 一、市场总结\n隔夜美股三大指数窄幅震荡，盘前期指微涨。\n\n"
            "### 二、指数点评\n标普500与纳指维持均线支撑。\n\n"
            "### 三、资金动向\n10Y美债收益率平稳，VIX回落。\n\n"
            "### 四、热点解读 🔍\n"
            "由于年关将至，华尔街的传统“圣诞老人行情”（Santa Claus Rally）面临通"
        )
        continuation_part = (
            "面临通胀黏性与美联储政策路径演变的双重考验。\n\n"
            "### 五、后市展望\n重点观察开盘后前15分钟 QQQ 能否站稳盘前 VWAP。\n\n"
            "### 六、风险提示\n圣诞节前流动性缩量可能放大期权调仓波动。\n\n"
            "### 七、策略计划 (Strategy Plan)\n"
            "维持均衡 Neutral 姿态，总仓位控制在 50% 以内；若 QQQ 放量跌破盘前低点则转入防守。"
            "建议仅供参考，不构成投资建议。"
        )
        self.assertTrue(MarketAnalyzer._is_review_incomplete(partial_part))

        mock_llm = MagicMock()
        mock_llm.is_available.return_value = True
        mock_llm.generate_text.side_effect = [partial_part, continuation_part]

        ma = MarketAnalyzer.__new__(MarketAnalyzer)
        ma.config = Config(report_language="zh", llm_temperature=0.3)
        ma.analyzer = mock_llm
        ma.profile = US_PROFILE
        ma.strategy = get_market_strategy_blueprint("us")
        ma.region = "us"

        overview = MarketOverview(
            date="2026-12-21",
            session="pre_market",
            indices=[MarketIndex(code="SPX", name="标普500", current=5950.0, change=12.0, change_pct=0.2)],
        )
        with patch("src.market_analyzer.get_config", return_value=ma.config):
            full_review = ma.generate_market_review(overview, [])

        self.assertEqual(mock_llm.generate_text.call_count, 2)
        self.assertIn("面临通胀黏性与美联储政策路径演变", full_review)
        self.assertNotIn("面临通面临通", full_review)
        self.assertIn("### 七、策略计划", full_review)
        self.assertFalse(MarketAnalyzer._is_review_incomplete(full_review))

        # Same-heading restart in continuation replaces the truncated section cleanly without duplicating heading
        restarted_sec4 = (
            "### 四、热点解读 🔍\n完整重写后的第四节内容。\n\n"
            "### 五、后市展望\n观望开盘量能。\n\n"
            "### 六、风险提示\n流动性偏低。\n\n"
            "### 七、策略计划\n控制仓位。建议仅供参考，不构成投资建议。"
        )
        stitched_restart = MarketAnalyzer._stitch_review_continuation(partial_part, restarted_sec4)
        self.assertEqual(stitched_restart.count("热点解读"), 1)
        self.assertNotIn("面临通", stitched_restart)

        # 2) Gemini 2.5/3 gets 16384 effective max_tokens in _call_litellm while DeepSeek keeps 8192
        gem_analyzer = GeminiAnalyzer.__new__(GeminiAnalyzer)
        gem_analyzer._router = None
        seen_max_tokens = {}

        def _capture_completion(**kwargs):
            seen_max_tokens[kwargs["model"]] = kwargs["max_tokens"]
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="ok"), finish_reason="MAX_TOKENS")],
                usage=None,
            )

        for test_model in ("gemini/gemini-3-flash-preview", "deepseek/deepseek-chat"):
            t_cfg = MagicMock()
            t_cfg.litellm_model = test_model
            t_cfg.litellm_fallback_models = []
            t_cfg.llm_model_list = []
            t_cfg.gemini_max_retries = 0
            t_cfg.gemini_retry_delay = 0.0
            meta_check: dict = {}
            with patch("src.analyzer.get_config", return_value=t_cfg), \
                 patch("src.analyzer.get_api_keys_for_model", return_value=["sk-test"]), \
                 patch("src.analyzer.extra_litellm_params", return_value={}), \
                 patch("src.analyzer.get_configured_llm_models", return_value=[]), \
                 patch("src.analyzer.get_thinking_extra_body", return_value=None), \
                 patch("src.analyzer.get_llm_rate_limiter"), \
                 patch("src.analyzer.litellm.completion", side_effect=_capture_completion):
                gem_analyzer._call_litellm(
                    "prompt",
                    generation_config={"max_tokens": 8192, "temperature": 0.3},
                    response_meta=meta_check,
                )
            self.assertTrue(meta_check.get("truncated"))

        self.assertEqual(seen_max_tokens["gemini/gemini-3-flash-preview"], 16384)
        self.assertEqual(seen_max_tokens["deepseek/deepseek-chat"], 8192)

        # 3) TelegramSender splits >4096 market review WITHOUT "\n---\n" along "### " headings & checks UTF-16 length
        tg_cfg = Config(telegram_bot_token="test-token", telegram_chat_id="998877")
        sender = TelegramSender(tg_cfg)
        long_review_no_hr = "\n\n".join(
            [f"### 第{i}节 标题 🎯\n" + ("美股盘前宏观与板块推演内容[重点观察]。" * 45) for i in range(1, 8)]
        )
        self.assertGreater(len(long_review_no_hr), 4096)
        chunks = sender._split_telegram_chunks(long_review_no_hr, 4096)
        self.assertGreaterEqual(len(chunks), 2)
        for ch in chunks:
            self.assertTrue(sender._fits_telegram_limit(ch, 4096))

        # 4) Quick panel shows ALL 10+ US stocks (no [:6] cap), holds first, STOCK_LIST order, and degraded/unlisted visibility
        self.tracker.record_buy("NVDA", price=135.0, quantity=20)
        self.tracker.record_buy("ORCL", price=175.0, quantity=10)  # Active holding NOT in requested_codes

        configured_10 = ["AAPL", "MSFT", "GOOGL", "AMZN", "META", "TSM", "SPCX", "ASML", "AVGO", "NVDA"]
        # Simulate scrambled ThreadPoolExecutor as_completed order + 1 failed LLM call (ASML)
        scrambled_results = [
            AnalysisResult(code="META", name="Meta", sentiment_score=50, trend_prediction="震荡", operation_advice="观望", success=True, current_price=600.0),
            AnalysisResult(code="TSM", name="TSMC", sentiment_score=65, trend_prediction="看多", operation_advice="买入", success=True, current_price=200.0),
            AnalysisResult(code="SPCX", name="SPCX", sentiment_score=50, trend_prediction="震荡", operation_advice="观望", success=True, current_price=25.0),
            AnalysisResult(code="ASML", name="ASML", sentiment_score=50, trend_prediction="震荡", operation_advice="持有", success=False, error_message="429 quota"),
            AnalysisResult(code="AVGO", name="Broadcom", sentiment_score=52, trend_prediction="震荡", operation_advice="观望", success=True, current_price=230.0),
            AnalysisResult(code="NVDA", name="NVIDIA", sentiment_score=78, trend_prediction="看多", operation_advice="持有", success=True, current_price=142.0),
            AnalysisResult(code="AMZN", name="Amazon", sentiment_score=68, trend_prediction="看多", operation_advice="买入", success=True, current_price=225.0),
            AnalysisResult(code="GOOGL", name="Alphabet", sentiment_score=55, trend_prediction="震荡", operation_advice="观望", success=True, current_price=190.0),
            AnalysisResult(code="MSFT", name="Microsoft", sentiment_score=60, trend_prediction="看多", operation_advice="买入", success=True, current_price=445.0),
            AnalysisResult(code="AAPL", name="Apple", sentiment_score=58, trend_prediction="震荡", operation_advice="观望", success=True, current_price=250.0),
        ]
        panel_notifier = MagicMock()
        panel_notifier._is_telegram_configured.return_value = True
        panel_cfg = Config(
            stock_list=configured_10,
            telegram_bot_token="test-token",
            telegram_chat_id="998877",
            telegram_bot_polling="auto",
            backtest_enabled=False,
        )
        with patch("src.services.position_tracker_service.get_position_tracker", return_value=self.tracker):
            main_mod._maybe_send_telegram_quick_panel(
                panel_cfg,
                panel_notifier,
                scrambled_results,
                requested_codes=configured_10,
                include_unlisted_holdings=True,
            )

        panel_notifier.send_telegram_with_keyboard.assert_called_once()
        panel_text, panel_kb = panel_notifier.send_telegram_with_keyboard.call_args.args
        # 10 configured + 1 unlisted active holding (ORCL) = 11 total, 9 AI succeeded
        self.assertIn("共 11 只｜AI完成 9 只", panel_text)
        bullet_lines = [ln for ln in panel_text.splitlines() if ln.startswith("• ")]
        self.assertEqual(len(bullet_lines), 11)
        # Active holdings (NVDA, ORCL) appear at the very top, followed by flat stocks in STOCK_LIST order (AAPL, MSFT, ...)
        self.assertTrue(bullet_lines[0].startswith("• NVDA（已持仓"))
        self.assertTrue(bullet_lines[1].startswith("• ORCL（已持仓"))
        self.assertTrue(bullet_lines[2].startswith("• AAPL（空仓观察）：观望"))
        self.assertTrue(bullet_lines[3].startswith("• MSFT（空仓观察）：买入"))
        self.assertIn("ASML（空仓观察）：⚠️ 本轮AI未完成", panel_text)
        # 1 top utility row + 11 stock rows = 12 keyboard rows (all 11 stocks have buttons, including ORCL with price=0)
        self.assertEqual(len(panel_kb), 12)

        # Poller pos:watch callback & >6 watchlist buttons work seamlessly
        poller = TelegramBotPoller(
            config=panel_cfg,
            position_tracker=self.tracker,
            sentinel=self.sentinel,
            lease_path=self.lease_file,
            config_manager=self.cfg_mgr,
        )
        self.cfg_mgr.apply_updates([("STOCK_LIST", ",".join(configured_10))], set(), "******")
        with patch("bot.platforms.telegram_poller.get_config", return_value=panel_cfg):
            watch_msg, _ = poller.handle_callback("998877", "pos:watch")
            self.assertIn("今日盘中盯盘点位总览", watch_msg)
            wl_text, wl_kb = poller._render_watchlist()
            self.assertIn("共 10 只", wl_text)
            self.assertEqual(sum(len(row) for row in (wl_kb or [])), 10)

        # 5) Adversarial edge cases:
        # 5a) Continuation starting with "## 七、策略计划" must NOT overwrite Sections 1-6
        stitched_sec7_only = MarketAnalyzer._stitch_review_continuation(
            partial_part,
            "## 七、策略计划\n维持均衡姿态，总仓位控制在50%以内。建议仅供参考，不构成投资建议",
        )
        self.assertIn("### 一、市场总结", stitched_sec7_only)
        self.assertIn("## 七、策略计划", stitched_sec7_only)
        self.assertFalse(MarketAnalyzer._is_review_incomplete(stitched_sec7_only))

        # 5b) Decimal "4.7." in Section 3 heading must NOT fool _is_review_incomplete into seeing Section 7
        dec_trunc = "### 1. Market Summary\nStocks mixed.\n\n### 3. Fund Flows (10Y at 4.7. Dollar Steady)\nYields rose."
        self.assertTrue(MarketAnalyzer._is_review_incomplete(dec_trunc))

        # 5c) Bullet-list English Section 7 without trailing period is recognized as complete (no extra LLM calls)
        en_bullets_ok = (
            "### 1. Market Summary\nMixed session.\n\n"
            "### 7. Strategy Plan\n"
            "- **Stance**: Neutral\n"
            "- **Invalidation**: QQQ 15m close below $520 VWAP"
        )
        self.assertFalse(MarketAnalyzer._is_review_incomplete(en_bullets_ok))

        # 5d) Mid-word ASCII/ticker continuation ("VW" + "AP") & 1-char CJK overlap ("面临通" + "通胀...")
        self.assertEqual(
            MarketAnalyzer._stitch_review_continuation("盘前站稳 VW", "AP 之上。"),
            "盘前站稳 VWAP 之上。",
        )
        self.assertEqual(
            MarketAnalyzer._stitch_review_continuation("面临通", "通胀考验。"),
            "面临通胀考验。",
        )

        # 5e) Trailing "\n---\n\n" on >4090-char report never emits empty/whitespace trailing chunk (preserves reply_markup)
        borderline_with_hr = ("A" * 4092) + "\n---\n\n"
        hr_chunks = sender._split_telegram_chunks(borderline_with_hr, 4096)
        self.assertEqual(len(hr_chunks), 1)
        self.assertEqual(hr_chunks[0], "A" * 4092)

        # 5f) Truncation flag on failed primary stream does NOT leak onto clean fallback model
        leak_cfg = MagicMock()
        leak_cfg.litellm_model = "openai/gemini-3-flash-preview"
        leak_cfg.litellm_fallback_models = ["deepseek/deepseek-chat"]
        leak_cfg.llm_model_list = []
        leak_cfg.gemini_max_retries = 0
        leak_cfg.gemini_retry_delay = 0.0

        def _stream_then_fallback(model, call_kwargs, **kw):
            if model == "openai/gemini-3-flash-preview":
                self.assertEqual(call_kwargs["max_tokens"], 16384)
                if call_kwargs.get("stream"):
                    return iter([{"choices": [{"delta": {"content": ""}, "finish_reason": "MAX_TOKENS"}]}])
                raise RuntimeError("primary exhausted")
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="clean fallback"), finish_reason="stop")],
                usage=None,
            )

        leak_meta: dict = {}
        with patch("src.analyzer.get_config", return_value=leak_cfg), \
             patch.object(gem_analyzer, "_dispatch_litellm_completion", side_effect=_stream_then_fallback):
            fb_txt, fb_model, _ = gem_analyzer._call_litellm(
                "prompt",
                generation_config={"max_tokens": 8192, "temperature": 0.3},
                stream=True,
                response_meta=leak_meta,
            )
        self.assertEqual(fb_txt, "clean fallback")
        self.assertEqual(fb_model, "deepseek/deepseek-chat")
        self.assertNotIn("truncated", leak_meta)

    def test_20261221_full_chain_review_regressions(self) -> None:
        """End-to-end regression suite for all 2026-12-21 pre/intraday/post-market review fixes."""
        from src.core.market_profile import US_PROFILE
        from src.core.market_review import run_market_review
        from src.core.market_strategy import get_market_strategy_blueprint
        from src.core.pipeline import StockAnalysisPipeline
        from src.core.trade_plan import apply_trade_plan_fallback, build_trade_plan
        from src.enums import ReportType
        from src.market_analyzer import MarketAnalyzer, MarketIndex, MarketOverview
        from src.search_service import SearchResponse, SearchResult
        from src.services.intraday_sentinel_service import (
            _headline_mentions_target_stock,
            _matches_breaking_keyword,
        )
        from src.stock_analyzer import MACDStatus, StockTrendAnalyzer, TrendAnalysisResult

        # 1) US Post-Market MarketAnalyzer prompt has NO pre-market "09:30 ET" / "上一交易日收盘基准" instructions
        ma = MarketAnalyzer.__new__(MarketAnalyzer)
        ma.config = Config(report_language="zh", llm_temperature=0.3)
        ma.profile = US_PROFILE
        ma.strategy = get_market_strategy_blueprint("us")
        ma.region = "us"
        post_overview = MarketOverview(
            date="2026-12-21",
            session="post_market",
            indices=[MarketIndex(code="SPX", name="标普500", current=7349.16, change=48.1, change_pct=0.66)],
        )
        with patch("src.market_analyzer.get_config", return_value=ma.config):
            post_review_prompt = ma._build_review_prompt(post_overview, [])
        self.assertIn("美股盘后大盘复盘", post_review_prompt)
        self.assertIn("今日正规盘最终收盘表现", post_review_prompt)
        self.assertNotIn("盘前时段代表上一交易日收盘基准", post_review_prompt)
        self.assertNotIn("给出今日 09:30 ET 开盘后的关键观察窗口", post_review_prompt)
        idx_tbl = ma._build_indices_block(post_overview)
        self.assertIn("↑ +0.66%", idx_tbl)
        self.assertNotIn("+ +0.66%", idx_tbl)

        # 2) Session-split archive filenames (_pre / _post) for market_review and stock report
        mock_notif = MagicMock()
        mock_notif.is_available.return_value = False
        mock_notif.save_report_to_file.side_effect = lambda content, filename=None: f"reports/{filename}"
        with patch("src.core.market_review.get_config", return_value=Config(market_review_region="us")), \
             patch("src.core.market_review.MarketAnalyzer.run_daily_review", return_value="正文"), \
             patch("src.core.trading_calendar.get_market_session", return_value="post_market"), \
             patch("src.core.trading_calendar.get_market_today", return_value=date(2026, 12, 21)):
            run_market_review(mock_notif, send_notification=False, override_region="us")
        self.assertEqual(mock_notif.save_report_to_file.call_args[0][1], "market_review_20261221_post.md")

        pipe = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
        pipe.notifier = MagicMock()
        pipe.notifier.save_report_to_file.return_value = "reports/report_20261221_pre.md"
        pipe._generate_aggregate_report = MagicMock(return_value="# report")
        us_res = AnalysisResult(code="AMZN", name="Amazon", sentiment_score=75, trend_prediction="看多", operation_advice="买入")
        with patch("src.core.pipeline.get_market_session", return_value="pre_market"), \
             patch("src.core.pipeline.get_market_today", return_value=date(2026, 12, 21)):
            pipe._save_local_report([us_res], ReportType.SIMPLE)
        self.assertEqual(pipe.notifier.save_report_to_file.call_args[0][1], "report_20261221_pre.md")

        # 3) Opening 10m elapsed check + completed_regular_bars: 09:36 ET partial 2nd bar MUST NOT fire pullback_buy
        ts_0930 = datetime(2026, 12, 21, 9, 30, tzinfo=_NY_TZ)
        ts_0935 = datetime(2026, 12, 21, 9, 35, tzinfo=_NY_TZ)
        partial_df = pd.DataFrame(
            [
                {"Open": 700.0, "High": 702.0, "Low": 698.0, "Close": 699.0, "Volume": 100000},
                {"Open": 699.0, "High": 700.5, "Low": 698.5, "Close": 700.2, "Volume": 30000},
            ],
            index=pd.DatetimeIndex([ts_0930, ts_0935]),
        )
        snap_0936 = analyze_us_intraday_bars(
            partial_df,
            prev_regular_close=697.0,
            now_et=datetime(2026, 12, 21, 9, 36, tzinfo=_NY_TZ),
        )
        self.assertEqual(snap_0936["minutes_since_open"], 6)
        self.assertEqual(snap_0936["completed_regular_bars"], 1)

        # 4) Breaking-news noise filter rejects 2026-12-21 false positives & enforces target stock mention
        self.assertFalse(_matches_breaking_keyword("Dell entering a new PC upgrade cycle in 2027"))
        self.assertFalse(_matches_breaking_keyword("Why S&P 500 equal weight beat the S&P 500 this month"))
        self.assertFalse(_headline_mentions_target_stock("Defense startup Anduril wins Pentagon contract", "SPCX", "SPACEX"))
        self.assertTrue(_headline_mentions_target_stock("Google Cloud lands $2B AI contract", "GOOGL", "Alphabet Inc"))
        self.assertTrue(_matches_breaking_keyword("Google Cloud lands $2B AI contract"))
        self.assertTrue(_matches_breaking_keyword("Morgan Stanley upgrades NVDA to Overweight"))
        self.assertFalse(_headline_mentions_target_stock("Stocks move higher on AI chip demand", "ON", "ON SEMICONDUCTOR"))
        self.assertTrue(_headline_mentions_target_stock("ON surges after automotive SiC win", "ON", "ON SEMICONDUCTOR"))

        # 5) IntradaySentinel: rvol=None blocks breakout_buy; GOOGL failed breakout invalidates pullback_buy;
        #    hold stock requires above_vwap=True AND rvol >= 1.2 for pullback_buy
        googl_morning = AnalysisResult(
            code="GOOGL",
            name="Alphabet",
            sentiment_score=68,
            trend_prediction="看多",
            operation_advice="买入",
            decision_type="buy",
            dashboard={
                "battle_plan": {
                    "intraday_watch": {
                        "playbook_mode": "pullback_or_breakout",
                        "breakout_buy": 294.0,
                        "pullback_buy_low": 291.5,
                        "pullback_buy_high": 292.5,
                        "hard_stop": 288.0,
                        "take_profit_1": 302.0,
                        "min_rvol": 1.3,
                    }
                }
            },
        )
        self.sentinel.register_analysis_watch("GOOGL", "Alphabet", googl_morning, trading_day="2026-12-21")
        meta_hold = AnalysisResult(
            code="META",
            name="Meta",
            sentiment_score=56,
            trend_prediction="震荡偏多",
            operation_advice="观望",
            decision_type="hold",
            dashboard={
                "battle_plan": {
                    "intraday_watch": {
                        "playbook_mode": "pullback_buy",
                        "pullback_buy_low": 698.0,
                        "pullback_buy_high": 701.0,
                        "hard_stop": 690.0,
                        "take_profit_1": 718.0,
                    }
                }
            },
        )
        self.sentinel.register_analysis_watch("META", "Meta", meta_hold, trading_day="2026-12-21")

        fake_cfg = MagicMock()
        fake_cfg.stock_list = ["GOOGL", "META"]
        fake_cfg.intraday_anomaly_pct = 3.0
        fake_cfg.has_search_capability_enabled.return_value = True
        fake_cfg.max_sector_positions = 2
        fake_cfg.max_risk_per_trade_usd = 0.0
        fake_cfg.account_capital_usd = 0.0
        self.mock_fetcher.get_us_macro_and_index_context.return_value = {"indices": {"QQQ": {"change_pct": 0.1}}}

        # 5a) GOOGL with rvol=None MUST NOT fire breakout_buy
        #     META (hold) below VWAP or rvol=0.9 MUST NOT fire pullback_buy, and flat quiet tape skips news LLM
        def _snap_round1(sym, **kw):
            if sym == "GOOGL":
                return {
                    "status": "ok",
                    "session_date": "2026-12-21",
                    "has_regular": True,
                    "regular_price": 294.2,
                    "regular_high": 294.5,
                    "orb_low": 293.1,
                    "regular_change_pct": 1.8,
                    "intraday_vwap": 293.5,
                    "above_intraday_vwap": True,
                    "intraday_rvol": None,
                    "minutes_since_open": 45,
                    "completed_regular_bars": 8,
                    "last_bar_is_green": True,
                    "last_bar_lower_wick_ratio": 0.2,
                    "return_15m_pct": 0.3,
                }
            return {
                "status": "ok",
                "session_date": "2026-12-21",
                "has_regular": True,
                "regular_price": 699.5,
                "regular_high": 703.0,
                "orb_low": 698.0,
                "regular_change_pct": -0.2,
                "intraday_vwap": 700.8,
                "above_intraday_vwap": False,
                "intraday_rvol": 0.9,
                "minutes_since_open": 45,
                "completed_regular_bars": 8,
                "last_bar_is_green": True,
                "last_bar_lower_wick_ratio": 0.4,
                "return_15m_pct": -0.2,
            }

        self.mock_fetcher.get_us_extended_session.side_effect = _snap_round1
        self.sentinel._last_news_sweep_ts = 0.0
        with patch("src.services.intraday_sentinel_service.get_config", return_value=fake_cfg), \
             patch("src.services.intraday_sentinel_service.get_market_today", return_value=date(2026, 12, 21)), \
             patch.object(self.sentinel, "_check_breaking_headline") as mock_hl, \
             patch.object(self.sentinel, "_dispatch_alert"):
            ev1 = self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 21, 10, 15, tzinfo=_NY_TZ))
        self.assertEqual(ev1, [])
        # Quiet flat tape (|ret_15m| < 1.2% and rvol < 1.3) did NOT even invoke breaking news sweep!
        mock_hl.assert_not_called()

        # 5b) GOOGL spikes to 296.69 (>= breakout_buy 294.0) then rolls over below orb_low (293.10) and VWAP (292.44)
        #     into pullback zone 291.99 -> anti-whipsaw circuit breaker blocks pullback_buy!
        #     Meanwhile META reclaims VWAP with RVOL=1.35 inside pullback zone -> hold pullback_buy confirmed!
        def _snap_round2(sym, **kw):
            if sym == "GOOGL":
                return {
                    "status": "ok",
                    "session_date": "2026-12-21",
                    "has_regular": True,
                    "regular_price": 291.99,
                    "regular_high": 296.69,
                    "orb_low": 293.10,
                    "regular_change_pct": 0.9,
                    "intraday_vwap": 292.44,
                    "above_intraday_vwap": False,
                    "intraday_rvol": 1.4,
                    "minutes_since_open": 115,
                    "completed_regular_bars": 22,
                    "last_bar_is_green": True,
                    "last_bar_lower_wick_ratio": 0.45,
                    "return_15m_pct": -0.8,
                }
            return {
                "status": "ok",
                "session_date": "2026-12-21",
                "has_regular": True,
                "regular_price": 700.2,
                "regular_high": 703.0,
                "orb_low": 698.0,
                "regular_change_pct": 0.5,
                "intraday_vwap": 699.6,
                "above_intraday_vwap": True,
                "intraday_rvol": 1.35,
                "minutes_since_open": 115,
                "completed_regular_bars": 22,
                "last_bar_is_green": True,
                "last_bar_lower_wick_ratio": 0.4,
                "return_15m_pct": 0.5,
            }

        self.mock_fetcher.get_us_extended_session.side_effect = _snap_round2
        with patch("src.services.intraday_sentinel_service.get_config", return_value=fake_cfg), \
             patch("src.services.intraday_sentinel_service.get_market_today", return_value=date(2026, 12, 21)), \
             patch.object(self.sentinel, "_check_breaking_headline", return_value=None), \
             patch.object(self.sentinel, "_dispatch_alert"):
            ev2 = self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 21, 11, 25, tzinfo=_NY_TZ))
        self.assertEqual([(e["symbol"], e["kind"]) for e in ev2], [("META", "pullback_buy")])
        self.assertTrue(self.sentinel.get_watch_for_symbol("GOOGL", trading_day="2026-12-21").get("pullback_invalidated"))

        # 6) Post-close Gap-and-Fade & Sniper Geometry Guard + Quantitative Prior Anchor
        fade_ctx = {
            "code": "GOOGL",
            "market": "us",
            "market_session": "post_market",
            "is_intraday": False,
            "before_regular_open": False,
            "today": {"close": 289.99, "ma5": 286.0, "ma10": 281.0, "ma20": 283.5, "ma50": 275.0},
            "trend_analysis": {"ma5": 286.0, "ma10": 281.0, "ma20": 283.5, "bias_ma5": 1.4, "rsi_12": 56.0},
            "history": [
                {"open": 282.0, "high": 286.0, "low": 279.0, "close": 282.5}
                for _ in range(20)
            ],
            "extended_session": {
                "status": "ok",
                "has_regular": True,
                "effective_price": 289.99,
                "regular_open": 294.52,
                "regular_high": 296.69,
                "regular_low": 288.48,
                "regular_price": 289.99,
                "regular_clv": 0.184,
                "opening_gap_pct": 3.77,
                "open_to_close_pct": -1.54,
                "is_gap_and_fade": True,
                "intraday_vwap": 292.44,
                "above_intraday_vwap": False,
                "intraday_rvol": 1.15,
            },
            "money_flow": {"status": "ok", "cmf_20d": -0.05, "up_down_volume_ratio": 0.92},
            "relative_strength": {"excess_20d": 1.2, "excess_60d": 2.0},
            "market_regime": {"close": 731.93, "ma200": 731.55, "above_ma200": True},
        }
        plan_ref = build_trade_plan(fade_ctx)
        self.assertEqual(plan_ref["playbook_mode"], "wait_watch")
        self.assertLess(plan_ref["entry_high"], 289.99)

        llm_bad_googl = AnalysisResult(
            code="GOOGL",
            name="Alphabet",
            sentiment_score=75,
            trend_prediction="看多",
            operation_advice="买入",
            decision_type="buy",
            dashboard={
                "core_conclusion": {"one_sentence": "突破跟进"},
                "battle_plan": {
                    "sniper_points": {
                        "ideal_buy": "290.00-293.03 美元",
                        "secondary_buy": "290.50 美元",
                        "stop_loss": "284.00 美元",
                        "take_profit": "305.00 美元",
                    },
                    "intraday_watch": {
                        "playbook_mode": "gap_and_go",
                        "pullback_buy_low": 290.00,
                        "pullback_buy_high": 293.03,
                        "breakout_buy": 297.00,
                        "hard_stop": 284.00,
                        "take_profit_1": 305.00,
                    },
                },
            },
        )
        quant_info = GeminiAnalyzer._compute_us_quant_anchor(fade_ctx)
        self.assertIsNotNone(quant_info)
        self.assertTrue(quant_info["is_gap_and_fade"])
        GeminiAnalyzer._apply_us_quant_anchor_guardrail(llm_bad_googl, quant_info, has_position=False)
        apply_trade_plan_fallback(llm_bad_googl, plan_ref)
        self.assertEqual(llm_bad_googl.decision_type, "hold")
        self.assertEqual(llm_bad_googl.operation_advice, "观望")
        self.assertLessEqual(llm_bad_googl.sentiment_score, 56)
        self.assertIn("高开低走", llm_bad_googl.dashboard["core_conclusion"]["one_sentence"])
        fixed_watch = llm_bad_googl.dashboard["battle_plan"]["intraday_watch"]
        self.assertEqual(fixed_watch["playbook_mode"], "wait_watch")
        self.assertLess(fixed_watch["pullback_buy_high"], 289.99)
        fixed_sp = llm_bad_googl.dashboard["battle_plan"]["sniper_points"]
        self.assertNotEqual(fixed_sp["ideal_buy"], fixed_sp["secondary_buy"])

        # 7) MACD bearish string explicitly names MACD instead of colliding with MA alignment
        ta = StockTrendAnalyzer()
        macd_df = pd.DataFrame(
            [{"MACD_DIF": -1.2, "MACD_DEA": -0.8, "MACD_BAR": -0.8}] * 30
        )
        tr_res = TrendAnalysisResult(code="AMD")
        ta._analyze_macd(macd_df, tr_res)
        self.assertEqual(tr_res.macd_status, MACDStatus.BEARISH)
        self.assertIn("MACD", tr_res.macd_signal)
        self.assertNotIn("空头排列", tr_res.macd_signal)

        # 8) 5m MACD(12,26,9) + 5m Candlestick Micro-Structure + Dip-and-Reclaim (eliminating RVOL>=1.2 + VWAP dead-zone)
        prior_rows = []
        prior_idx = []
        for day_num in (16, 17, 18):
            for bar_i in range(16):  # 3 * 16 = 48 prior regular 5m bars
                h = 9 + (30 + bar_i * 5) // 60
                m = (30 + bar_i * 5) % 60
                prior_idx.append(datetime(2026, 12, day_num, h, m, tzinfo=_NY_TZ))
                px = 394.0 + (bar_i % 3) * 0.2
                prior_rows.append(
                    {"Open": px - 0.1, "High": px + 0.3, "Low": px - 0.3, "Close": px, "Volume": 40_000}
                )

        # Build Dec 21 intraday pullback sequence for AVGO (pb=[388.0, 389.5], breakout=402.0):
        # 09:30 -> 09:50 (5 bars): steady slide from 394.5 down to 388.6 on accelerating negative MACD
        avgo_today_bars = [
            (9, 30, 394.5, 394.8, 393.4, 393.6, 34_000),
            (9, 35, 393.6, 393.7, 392.1, 392.2, 34_000),
            (9, 40, 392.2, 392.3, 390.6, 390.8, 34_000),
            (9, 45, 390.8, 391.0, 389.4, 389.6, 34_000),
            # 09:50: green lower-wick bounce inside [388.0, 389.5], BUT drop from 394.5 -> 388.9 still has expanding negative MACD!
            (9, 50, 388.7, 389.0, 388.1, 388.85, 34_000),
        ]

        def _make_avgo_df(today_tuples):
            r_list = list(prior_rows)
            i_list = list(prior_idx)
            for hh, mm, o, hi, lo, cl, vol in today_tuples:
                i_list.append(datetime(2026, 12, 21, hh, mm, tzinfo=_NY_TZ))
                r_list.append({"Open": o, "High": hi, "Low": lo, "Close": cl, "Volume": vol})
            return pd.DataFrame(r_list, index=pd.DatetimeIndex(i_list))

        avgo_hold = AnalysisResult(
            code="AVGO",
            name="Broadcom",
            sentiment_score=58,
            trend_prediction="震荡偏多",
            operation_advice="观望",
            decision_type="hold",
            dashboard={
                "battle_plan": {
                    "intraday_watch": {
                        "playbook_mode": "pullback_or_breakout",
                        "breakout_buy": 402.0,
                        "pullback_buy_low": 388.0,
                        "pullback_buy_high": 389.5,
                        "hard_stop": 382.0,
                        "take_profit_1": 408.0,
                    }
                }
            },
        )
        self.sentinel.register_analysis_watch("AVGO", "Broadcom", avgo_hold, trading_day="2026-12-21")
        fake_cfg.stock_list = ["AVGO"]

        # 8a) At 09:55 ET: inside support (388.85) with lower wick, but 5m MACD is still bearish_accelerating -> BLOCKED!
        snap_falling = analyze_us_intraday_bars(
            _make_avgo_df(avgo_today_bars),
            now_et=datetime(2026, 12, 21, 9, 55, tzinfo=_NY_TZ),
        )
        self.assertEqual(snap_falling["macd_5m_state"], "bearish_accelerating")
        self.assertFalse(snap_falling["above_intraday_vwap"])
        self.assertLess(snap_falling["intraday_rvol"], 1.0)  # healthy low-volume pullback (~0.85x)
        self.mock_fetcher.get_us_extended_session.side_effect = lambda sym, **kw: snap_falling
        with patch("src.services.intraday_sentinel_service.get_config", return_value=fake_cfg), \
             patch("src.services.intraday_sentinel_service.get_market_today", return_value=date(2026, 12, 21)), \
             patch.object(self.sentinel, "_check_breaking_headline", return_value=None), \
             patch.object(self.sentinel, "_dispatch_alert"):
            ev_knife = self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 21, 9, 55, tzinfo=_NY_TZ))
        self.assertEqual(ev_knife, [])

        # 8b) At 10:05 ET: 2 more bars stabilize at support (low-volume RVOL ~0.85x, STILL below intraday VWAP!),
        #     printing a 5m bullish engulfing/solid bull candle while negative 5m MACD histogram shrinks (converging_up)
        #     -> Hold stock pullback_buy CONFIRMED without needing impossible above_vwap + RVOL>=1.2!
        avgo_stabilized_bars = avgo_today_bars + [
            (9, 55, 388.85, 389.1, 388.5, 388.95, 32_000),
            (10, 0, 388.90, 389.45, 388.75, 389.38, 36_000),
        ]
        snap_turn = analyze_us_intraday_bars(
            _make_avgo_df(avgo_stabilized_bars),
            now_et=datetime(2026, 12, 21, 10, 5, tzinfo=_NY_TZ),
        )
        self.assertEqual(snap_turn["macd_5m_state"], "converging_up")
        self.assertTrue(snap_turn["last_bar_bullish_reversal"])
        self.assertFalse(snap_turn["above_intraday_vwap"])
        self.assertLess(snap_turn["intraday_rvol"], 1.0)
        self.mock_fetcher.get_us_extended_session.side_effect = lambda sym, **kw: snap_turn
        with patch("src.services.intraday_sentinel_service.get_config", return_value=fake_cfg), \
             patch("src.services.intraday_sentinel_service.get_market_today", return_value=date(2026, 12, 21)), \
             patch.object(self.sentinel, "_check_breaking_headline", return_value=None), \
             patch.object(self.sentinel, "_dispatch_alert"):
            ev_turn = self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 21, 10, 5, tzinfo=_NY_TZ))
        self.assertEqual([(e["symbol"], e["kind"]) for e in ev_turn], [("AVGO", "pullback_buy")])
        self.assertIn("5m MACD", ev_turn[0]["message"])
        self.assertNotIn("_", ev_turn[0]["message"])

        # 8c) Dip-and-Reclaim (B2b) + Shooting-Star Breakout Rejection on TSM:
        #     TSM dips to 189.20 (inside [188.0, 189.5]), then reclaims VWAP & 5m EMA20 at 190.40 (+0.47% > pb_high)
        tsm_hold = AnalysisResult(
            code="TSM",
            name="TSMC",
            sentiment_score=59,
            trend_prediction="震荡偏多",
            operation_advice="观望",
            decision_type="hold",
            dashboard={
                "battle_plan": {
                    "intraday_watch": {
                        "playbook_mode": "pullback_or_breakout",
                        "breakout_buy": 196.0,
                        "pullback_buy_low": 188.0,
                        "pullback_buy_high": 189.5,
                        "hard_stop": 184.5,
                        "take_profit_1": 200.0,
                        "min_rvol": 1.3,
                    }
                }
            },
        )
        self.sentinel.register_analysis_watch("TSM", "TSMC", tsm_hold, trading_day="2026-12-21")
        fake_cfg.stock_list = ["TSM"]

        # Shooting-star fakeout at 196.30 (green tiny body, huge upper wick to 199.0, bar_clv=0.10) MUST NOT fire breakout_buy
        snap_star = {
            "status": "ok",
            "session_date": "2026-12-21",
            "has_regular": True,
            "regular_price": 196.30,
            "regular_high": 199.00,
            "regular_low": 192.00,
            "orb_low": 192.00,
            "regular_change_pct": 2.1,
            "intraday_vwap": 194.80,
            "above_intraday_vwap": True,
            "intraday_rvol": 1.7,
            "minutes_since_open": 40,
            "completed_regular_bars": 8,
            "last_bar_is_green": True,
            "last_bar_lower_wick_ratio": 0.05,
            "last_bar_upper_wick_ratio": 0.85,
            "last_bar_clv": 0.10,
            "last_bar_bullish_reversal": False,
            "last_bar_pattern_5m": "shooting_star",
            "ema20_5m": 194.20,
            "above_ema20_5m": True,
            "macd_5m_state": "bullish",
            "return_15m_pct": 0.6,
        }
        self.mock_fetcher.get_us_extended_session.side_effect = lambda sym, **kw: snap_star
        with patch("src.services.intraday_sentinel_service.get_config", return_value=fake_cfg), \
             patch("src.services.intraday_sentinel_service.get_market_today", return_value=date(2026, 12, 21)), \
             patch.object(self.sentinel, "_check_breaking_headline", return_value=None), \
             patch.object(self.sentinel, "_dispatch_alert"):
            ev_star = self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 21, 10, 10, tzinfo=_NY_TZ))
        self.assertEqual(ev_star, [])

        # Dip-and-Reclaim (never hit breakout_buy; dipped to 189.20, now 190.40 reclaiming VWAP 189.90 & EMA20 189.80)
        snap_reclaim = {
            "status": "ok",
            "session_date": "2026-12-21",
            "has_regular": True,
            "regular_price": 190.40,
            "regular_high": 191.00,
            "regular_low": 189.20,
            "orb_low": 189.20,
            "regular_change_pct": 0.4,
            "intraday_vwap": 189.90,
            "above_intraday_vwap": True,
            "intraday_rvol": 0.95,
            "minutes_since_open": 55,
            "completed_regular_bars": 11,
            "last_bar_is_green": True,
            "last_bar_lower_wick_ratio": 0.20,
            "last_bar_upper_wick_ratio": 0.15,
            "last_bar_clv": 0.80,
            "last_bar_bullish_reversal": True,
            "last_bar_pattern_5m": "solid_bull",
            "ema20_5m": 189.80,
            "above_ema20_5m": True,
            "macd_5m_state": "golden_cross",
            "return_15m_pct": 0.5,
        }
        self.mock_fetcher.get_us_extended_session.side_effect = lambda sym, **kw: snap_reclaim
        with patch("src.services.intraday_sentinel_service.get_config", return_value=fake_cfg), \
             patch("src.services.intraday_sentinel_service.get_market_today", return_value=date(2026, 12, 21)), \
             patch.object(self.sentinel, "_check_breaking_headline", return_value=None), \
             patch.object(self.sentinel, "_dispatch_alert"):
            ev_reclaim = self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 21, 10, 25, tzinfo=_NY_TZ))
        self.assertEqual([(e["symbol"], e["kind"]) for e in ev_reclaim], [("TSM", "pullback_buy")])
        self.assertIn("回踩后高于支撑区上沿（参考低点 $189.20）", ev_reclaim[0]["message"])
        self.assertIn("不低于 VWAP $189.90", ev_reclaim[0]["message"])
        self.assertEqual(ev_reclaim[0]["details"]["setup"], "dip_reclaim")
        self.assertIn("5m MACD 金叉转多", ev_reclaim[0]["message"])

        # 8d) Adversarial Repro 1: Partial-bar flash crash at 10:03 ET (tail_is_partial=True) MUST NOT fire
        #     pullback_buy using 09:55's bullish candle ($103.50) while 10:00 partial bar crashes to $100.80!
        amd_hold = AnalysisResult(
            code="AMD",
            name="AMD",
            sentiment_score=58,
            trend_prediction="震荡偏多",
            operation_advice="观望",
            decision_type="hold",
            dashboard={
                "battle_plan": {
                    "intraday_watch": {
                        "playbook_mode": "pullback_or_breakout",
                        "breakout_buy": 106.0,
                        "pullback_buy_low": 100.0,
                        "pullback_buy_high": 101.5,
                        "hard_stop": 97.5,
                        "take_profit_1": 110.0,
                    }
                }
            },
        )
        self.sentinel.register_analysis_watch("AMD", "AMD", amd_hold, trading_day="2026-12-21")
        fake_cfg.stock_list = ["AMD"]
        amd_prior_rows = []
        amd_prior_idx = []
        for day_num in (16, 17, 18):
            for bar_i in range(16):
                h = 9 + (30 + bar_i * 5) // 60
                m = (30 + bar_i * 5) % 60
                amd_prior_idx.append(datetime(2026, 12, day_num, h, m, tzinfo=_NY_TZ))
                amd_prior_rows.append({"Open": 102.0, "High": 102.3, "Low": 101.9, "Close": 102.1, "Volume": 50_000})

        def _make_amd_df(today_tuples):
            r_list = list(amd_prior_rows)
            i_list = list(amd_prior_idx)
            for hh, mm, o, hi, lo, cl, vol in today_tuples:
                i_list.append(datetime(2026, 12, 21, hh, mm, tzinfo=_NY_TZ))
                r_list.append({"Open": o, "High": hi, "Low": lo, "Close": cl, "Volume": vol})
            return pd.DataFrame(r_list, index=pd.DatetimeIndex(i_list))

        amd_partial_crash = [
            (9, 30, 102.5, 102.8, 102.4, 102.6, 50_000),
            (9, 35, 102.6, 102.9, 102.5, 102.7, 50_000),
            (9, 40, 102.7, 102.9, 102.6, 102.8, 50_000),
            (9, 45, 102.8, 102.9, 102.7, 102.75, 50_000),
            (9, 50, 102.75, 102.85, 102.70, 102.80, 50_000),
            (9, 55, 102.80, 103.60, 102.75, 103.50, 55_000),  # bullish completed bar far above support
            (10, 0, 103.50, 103.50, 100.80, 100.80, 120_000),  # 10:03 partial flash crash into [100.0, 101.5]
        ]
        snap_pcrash = analyze_us_intraday_bars(
            _make_amd_df(amd_partial_crash),
            now_et=datetime(2026, 12, 21, 10, 3, tzinfo=_NY_TZ),
        )
        self.assertTrue(snap_pcrash["tail_bar_is_partial"])
        self.assertTrue(snap_pcrash["live_bar_is_red"])
        self.mock_fetcher.get_us_extended_session.side_effect = lambda sym, **kw: snap_pcrash
        with patch("src.services.intraday_sentinel_service.get_config", return_value=fake_cfg), \
             patch("src.services.intraday_sentinel_service.get_market_today", return_value=date(2026, 12, 21)), \
             patch.object(self.sentinel, "_check_breaking_headline", return_value=None), \
             patch.object(self.sentinel, "_dispatch_alert"):
            self.assertEqual(
                self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 21, 10, 3, tzinfo=_NY_TZ)),
                [],
            )

        # 8e) Adversarial Repro 2: Overnight +7% Gap-and-Fade (102.1 -> 109.5 open -> continuous dump to 104.2)
        #     Gap-adjusted 5m EMA20/MACD + is_gap_and_fade guard MUST block false bullish pullback_buy!
        amd_gap_fade = [
            (9, 30, 109.5, 109.7, 107.8, 108.0, 110_000),
            (9, 35, 108.0, 108.1, 106.4, 106.5, 110_000),
            (9, 40, 106.5, 106.6, 105.0, 105.1, 110_000),
            (9, 45, 104.05, 104.25, 104.00, 104.20, 110_000),
        ]
        amd_gap_watch = AnalysisResult(
            code="AMD",
            name="AMD",
            sentiment_score=58,
            trend_prediction="震荡偏多",
            operation_advice="观望",
            decision_type="hold",
            dashboard={
                "battle_plan": {
                    "intraday_watch": {
                        "playbook_mode": "pullback_buy",
                        "pullback_buy_low": 103.5,
                        "pullback_buy_high": 104.5,
                        "hard_stop": 101.0,
                        "take_profit_1": 112.0,
                    }
                }
            },
        )
        self.sentinel.register_analysis_watch("AMD", "AMD", amd_gap_watch, trading_day="2026-12-21")
        snap_gf = analyze_us_intraday_bars(
            _make_amd_df(amd_gap_fade),
            now_et=datetime(2026, 12, 21, 9, 50, tzinfo=_NY_TZ),
        )
        self.assertTrue(snap_gf["is_gap_and_fade"])
        self.assertFalse(snap_gf["above_ema20_5m"])
        self.assertNotIn(snap_gf["macd_5m_state"], ("bullish", "golden_cross"))
        self.mock_fetcher.get_us_extended_session.side_effect = lambda sym, **kw: snap_gf
        with patch("src.services.intraday_sentinel_service.get_config", return_value=fake_cfg), \
             patch("src.services.intraday_sentinel_service.get_market_today", return_value=date(2026, 12, 21)), \
             patch.object(self.sentinel, "_check_breaking_headline", return_value=None), \
             patch.object(self.sentinel, "_build_emergency_diagnosis", return_value="急跌观察"), \
             patch.object(self.sentinel, "_dispatch_alert"):
            ev_gf = self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 21, 9, 50, tzinfo=_NY_TZ))
        self.assertFalse(any(e["kind"] in ("pullback_buy", "breakout_buy") for e in ev_gf))
        self.assertEqual([e["kind"] for e in ev_gf], ["intraday_emergency"])
        self.assertEqual(len(ev_gf[0]["inline_keyboard"]), 1)  # observe_only button, NEVER entry_buy!

        # 8f) Adversarial Repro 3 & 4: Failed breakout ($199 > breakout_buy $196) crashing back to $190.2
        #     MUST NOT trigger dip_reclaim_entry even when orb_low ($189.2) was set at 09:30!
        asml_buy = AnalysisResult(
            code="ASML",
            name="ASML",
            sentiment_score=74,
            trend_prediction="看多",
            operation_advice="买入",
            decision_type="buy",
            dashboard={
                "battle_plan": {
                    "intraday_watch": {
                        "playbook_mode": "pullback_or_breakout",
                        "breakout_buy": 196.0,
                        "pullback_buy_low": 188.0,
                        "pullback_buy_high": 189.5,
                        "hard_stop": 184.5,
                        "take_profit_1": 205.0,
                        "min_rvol": 1.3,
                    }
                }
            },
        )
        self.sentinel.register_analysis_watch("ASML", "ASML", asml_buy, trading_day="2026-12-21")
        fake_cfg.stock_list = ["ASML"]
        snap_failed_bo = dict(
            snap_reclaim,
            regular_price=190.20,
            regular_high=199.00,  # earlier bull-trap spike above 196.0!
            regular_low=189.20,
            completed_regular_low=189.20,
            orb_low=189.20,
            intraday_vwap=190.00,
            above_intraday_vwap=True,
            return_15m_pct=-2.6,
        )
        self.mock_fetcher.get_us_extended_session.side_effect = lambda sym, **kw: snap_failed_bo
        with patch("src.services.intraday_sentinel_service.get_config", return_value=fake_cfg), \
             patch("src.services.intraday_sentinel_service.get_market_today", return_value=date(2026, 12, 21)), \
             patch.object(self.sentinel, "_check_breaking_headline", return_value=None), \
             patch.object(self.sentinel, "_dispatch_alert"):
            self.assertEqual(
                self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 21, 10, 0, tzinfo=_NY_TZ)),
                [],
            )

        # 8g) Adversarial Repro 5 & 6: Duplicate 09:35 timestamp deduplication + COST word-ticker & uninspected item #2
        dup_df = pd.DataFrame(
            [
                {"Open": 700.0, "High": 702.0, "Low": 698.0, "Close": 699.0, "Volume": 100000},
                {"Open": 699.0, "High": 700.5, "Low": 698.5, "Close": 700.1, "Volume": 30000},
                {"Open": 699.0, "High": 700.6, "Low": 698.5, "Close": 700.2, "Volume": 31000},
            ],
            index=pd.DatetimeIndex([ts_0930, ts_0935, ts_0935]),
        )
        snap_dup = analyze_us_intraday_bars(
            dup_df,
            prev_regular_close=697.0,
            now_et=datetime(2026, 12, 21, 9, 36, tzinfo=_NY_TZ),
        )
        self.assertEqual(snap_dup["completed_regular_bars"], 1)
        self.assertEqual(snap_dup["regular_volume"], 131000)  # deduplicated (100k + 31k, NOT 161k!)

        self.assertFalse(_headline_mentions_target_stock("Tariffs raise cost for US importers", "COST", "Costco Wholesale"))
        self.assertTrue(_headline_mentions_target_stock("COST beats Q2 earnings estimates", "COST", "Costco Wholesale"))
        self.assertTrue(_headline_mentions_target_stock("Costco raises membership guidance", "COST", "Costco Wholesale"))

        multi_news_resp = SearchResponse(
            query="NVDA stock latest news",
            results=[
                SearchResult(
                    title="NVIDIA wins $3B sovereign AI contract",
                    snippet="contract",
                    url="https://cnbc.com/1",
                    source="CNBC",
                    published_date="2026-12-21",
                ),
                SearchResult(
                    title="NVIDIA files 8-K raising Q4 revenue guidance",
                    snippet="8-K guidance",
                    url="https://sec.gov/2",
                    source="SEC",
                    published_date="2026-12-21",
                ),
            ],
            provider="FinnhubNews",
            success=True,
        )
        state_multi: dict = {"seen_news_keys": [], "seen_spike_news_keys": []}
        with patch("src.services.intraday_sentinel_service.get_config", return_value=Config(stock_list=["NVDA"], finnhub_api_keys=["fh-key"])), \
             patch("src.services.intraday_sentinel_service.get_market_today", return_value=date(2026, 12, 21)), \
             patch("src.search_service.SearchService.search_stock_news", return_value=multi_news_resp):
            hl_first = self.sentinel._check_breaking_headline("NVDA", "NVIDIA", state_multi, allow_quota_search=False)
            hl_second = self.sentinel._check_breaking_headline("NVDA", "NVIDIA", state_multi, allow_quota_search=False)
        # 同批命中一起看：SEC 8-K（官方来源）排在前面，另一条一并列出；两条都已读过，第二次不再逐条补发
        self.assertTrue((hl_first or "").startswith("NVIDIA files 8-K raising Q4 revenue guidance (SEC)"))
        self.assertIn("sovereign AI contract", hl_first or "")
        self.assertIsNone(hl_second)

        # 8h) Plunge -> Fake V-turn / Bear-Flag vs True Higher-Low Turn + Broken-Support Retest + Post-Stopout Whipsaw Lockout
        mu_buy = AnalysisResult(
            code="MU",
            name="Micron",
            sentiment_score=74,
            trend_prediction="看多",
            operation_advice="买入",
            decision_type="buy",
            dashboard={
                "battle_plan": {
                    "intraday_watch": {
                        "playbook_mode": "pullback_or_breakout",
                        "breakout_buy": 106.5,
                        "pullback_buy_low": 99.8,
                        "pullback_buy_high": 100.8,
                        "hard_stop": 97.5,
                        "take_profit_1": 108.0,
                        "min_rvol": 1.3,
                    }
                }
            },
        )
        self.sentinel.register_analysis_watch("MU", "Micron", mu_buy, trading_day="2026-12-21")
        fake_cfg.stock_list = ["MU"]

        mu_prior_rows = []
        mu_prior_idx = []
        for day_num in (16, 17, 18):
            for bar_i in range(16):
                h = 9 + (30 + bar_i * 5) // 60
                m = (30 + bar_i * 5) % 60
                mu_prior_idx.append(datetime(2026, 12, day_num, h, m, tzinfo=_NY_TZ))
                mu_prior_rows.append({"Open": 103.5, "High": 103.7, "Low": 103.3, "Close": 103.5, "Volume": 50_000})

        def _make_mu_df(today_tuples):
            r_list = list(mu_prior_rows)
            i_list = list(mu_prior_idx)
            for hh, mm, o, hi, lo, cl, vol in today_tuples:
                i_list.append(datetime(2026, 12, 21, hh, mm, tzinfo=_NY_TZ))
                r_list.append({"Open": o, "High": hi, "Low": lo, "Close": cl, "Volume": vol})
            return pd.DataFrame(r_list, index=pd.DatetimeIndex(i_list))

        # Step 1: Steep -3.1% waterfall plunge (103.5 -> 99.6) + 1-bar V-bounce (100.25) -> MUST NOT catch falling knife!
        mu_dive_1bar = [
            (9, 30, 103.5, 103.6, 103.3, 103.5, 50_000),
            (9, 35, 103.5, 103.6, 103.4, 103.5, 50_000),
            (9, 40, 103.5, 103.5, 101.7, 101.8, 140_000),
            (9, 45, 101.8, 101.8, 99.55, 99.60, 160_000),
            (9, 50, 99.60, 100.35, 99.55, 100.25, 85_000),
        ]
        snap_mu_1bar = analyze_us_intraday_bars(_make_mu_df(mu_dive_1bar), now_et=datetime(2026, 12, 21, 9, 55, tzinfo=_NY_TZ))
        self.assertLessEqual(snap_mu_1bar["return_15m_pct"], -3.0)
        self.mock_fetcher.get_us_extended_session.side_effect = lambda sym, **kw: dict(snap_mu_1bar, intraday_rvol=1.15)
        with patch("src.services.intraday_sentinel_service.get_config", return_value=fake_cfg), \
             patch("src.services.intraday_sentinel_service.get_market_today", return_value=date(2026, 12, 21)), \
             patch.object(self.sentinel, "_check_breaking_headline", return_value=None), \
             patch.object(self.sentinel, "_dispatch_alert"):
            self.assertEqual(self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 21, 9, 55, tzinfo=_NY_TZ)), [])

        # Step 2: Heavy-volume Bear Flag making LOWER LOWS (100.05 -> 99.95) below VWAP & EMA20 -> MUST stay blocked!
        mu_bear_flag = mu_dive_1bar + [
            (9, 55, 100.25, 100.35, 100.05, 100.15, 65_000),
            (10, 0, 100.15, 100.30, 99.95, 100.18, 55_000),
        ]
        snap_mu_bflag = analyze_us_intraday_bars(_make_mu_df(mu_bear_flag), now_et=datetime(2026, 12, 21, 10, 5, tzinfo=_NY_TZ))
        self.assertFalse(snap_mu_bflag["last_bar_higher_low"])
        self.mock_fetcher.get_us_extended_session.side_effect = lambda sym, **kw: snap_mu_bflag
        with patch("src.services.intraday_sentinel_service.get_config", return_value=fake_cfg), \
             patch("src.services.intraday_sentinel_service.get_market_today", return_value=date(2026, 12, 21)), \
             patch.object(self.sentinel, "_check_breaking_headline", return_value=None), \
             patch.object(self.sentinel, "_dispatch_alert"):
            self.assertEqual(self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 21, 10, 5, tzinfo=_NY_TZ)), [])

        # Step 3: Genuine 2-bar Higher-Low + Bullish Engulfing turn (99.95 -> 100.12 -> 100.55) with converging_up MACD -> FIRES!
        mu_true_turn = mu_bear_flag + [
            (10, 5, 100.12, 100.62, 100.10, 100.55, 60_000),
        ]
        snap_mu_turn = analyze_us_intraday_bars(_make_mu_df(mu_true_turn), now_et=datetime(2026, 12, 21, 10, 10, tzinfo=_NY_TZ))
        self.assertTrue(snap_mu_turn["last_bar_higher_low"])
        self.assertEqual(snap_mu_turn["macd_5m_state"], "converging_up")
        self.mock_fetcher.get_us_extended_session.side_effect = lambda sym, **kw: snap_mu_turn
        with patch("src.services.intraday_sentinel_service.get_config", return_value=fake_cfg), \
             patch("src.services.intraday_sentinel_service.get_market_today", return_value=date(2026, 12, 21)), \
             patch.object(self.sentinel, "_check_breaking_headline", return_value=None), \
             patch.object(self.sentinel, "_dispatch_alert"):
            ev_mu_buy = self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 21, 10, 10, tzinfo=_NY_TZ))
        self.assertEqual([(e["symbol"], e["kind"]) for e in ev_mu_buy], [("MU", "pullback_buy")])

        # Step 4: User buys MU @ $100.55 -> MU resumes plunging to $97.10 (<= hard_stop) -> user stops out & clears @ $97.10
        #         -> Bounce 10m later MUST NOT whipsaw user into re-buying on the same day!
        with patch("src.services.position_tracker_service.get_market_today", return_value=date(2026, 12, 21)):
            mu_pos_buy = self.tracker.record_buy("MU", price=100.55, quantity=10)
            self.sentinel.on_position_changed("MU", mu_pos_buy, trading_day="2026-12-21")
            mu_pos_clear = self.tracker.clear_position("MU", price=97.10)
            watch_after_stop = self.sentinel.on_position_changed("MU", mu_pos_clear, trading_day="2026-12-21")
        self.assertEqual(watch_after_stop["playbook_mode"], "wait_watch")
        self.assertTrue(watch_after_stop["pullback_invalidated"])
        self.assertTrue(watch_after_stop["stopped_out_today"])
        self.assertAlmostEqual(watch_after_stop["pullback_buy_low"], 99.8)  # preserved morning level, NOT lowered to ~$96!
        with patch("src.services.intraday_sentinel_service.get_config", return_value=fake_cfg), \
             patch("src.services.intraday_sentinel_service.get_market_today", return_value=date(2026, 12, 21)), \
             patch.object(self.sentinel, "_check_breaking_headline", return_value=None), \
             patch.object(self.sentinel, "_dispatch_alert"):
            self.assertEqual(self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 21, 10, 25, tzinfo=_NY_TZ)), [])

        # Step 5: Broken-support ("顶底转换") on flat watch + next-session rollover reset:
        #         SNDK dips on quiet RVOL=1.0x below hard_stop ($97.50 -> $97.10), then bounces from underwater back to $100.20
        #         -> MUST fire knife_intercept at $97.10 and BLOCK underwater retest at $100.20, then reset cleanly next session!
        sndk_watch = AnalysisResult(
            code="SNDK",
            name="SanDisk",
            sentiment_score=68,
            trend_prediction="震荡偏多",
            operation_advice="买入",
            decision_type="buy",
            dashboard={
                "battle_plan": {
                    "intraday_watch": {
                        "playbook_mode": "pullback_or_breakout",
                        "breakout_buy": 106.5,
                        "pullback_buy_low": 99.8,
                        "pullback_buy_high": 100.8,
                        "hard_stop": 97.5,
                        "take_profit_1": 108.0,
                    }
                }
            },
        )
        self.sentinel.register_analysis_watch("SNDK", "SanDisk", sndk_watch, trading_day="2026-12-21")
        fake_cfg.stock_list = ["SNDK"]
        snap_sndk_break = dict(
            snap_mu_turn,
            # 快照时间须与评估时刻一致，否则会被行情时效校验当作过时行情跳过
            regular_last_time_et="11:25",
            regular_price=97.10,
            regular_low=97.10,
            completed_regular_low=97.10,
            last_completed_bar_close=97.10,
            last_completed_bar_low=97.10,
            intraday_vwap=99.80,
            above_intraday_vwap=False,
            intraday_rvol=1.0,
            last_bar_is_green=False,
            return_15m_pct=-2.2,
        )
        self.mock_fetcher.get_us_extended_session.side_effect = lambda sym, **kw: snap_sndk_break
        with patch("src.services.intraday_sentinel_service.get_config", return_value=fake_cfg), \
             patch("src.services.intraday_sentinel_service.get_market_today", return_value=date(2026, 12, 21)), \
             patch.object(self.sentinel, "_check_breaking_headline", return_value=None), \
             patch.object(self.sentinel, "_dispatch_alert"):
            ev_sndk_break = self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 21, 11, 30, tzinfo=_NY_TZ))
        self.assertEqual([(e["symbol"], e["kind"]) for e in ev_sndk_break], [("SNDK", "knife_intercept")])
        self.assertTrue(self.sentinel.get_watch_for_symbol("SNDK", trading_day="2026-12-21").get("pullback_invalidated"))

        # Afternoon dead-cat bounce back to $100.20 (from $97.10 underwater) MUST NOT fire pullback_buy!
        snap_sndk_retest = dict(
            snap_mu_turn,
            regular_last_time_et="13:55",
            regular_price=100.20,
            regular_low=97.10,
            completed_regular_low=97.10,
            last_completed_bar_close=100.20,
            last_completed_bar_low=99.90,
            intraday_vwap=100.80,
            above_intraday_vwap=False,
            intraday_rvol=1.0,
            return_15m_pct=0.8,
        )
        self.mock_fetcher.get_us_extended_session.side_effect = lambda sym, **kw: snap_sndk_retest
        with patch("src.services.intraday_sentinel_service.get_config", return_value=fake_cfg), \
             patch("src.services.intraday_sentinel_service.get_market_today", return_value=date(2026, 12, 21)), \
             patch.object(self.sentinel, "_check_breaking_headline", return_value=None), \
             patch.object(self.sentinel, "_dispatch_alert"):
            self.assertEqual(self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 21, 14, 0, tzinfo=_NY_TZ)), [])

        # Post-close 16:25 ET registration for next session MUST clear today's pullback_invalidated flag!
        with patch("src.services.intraday_sentinel_service.datetime") as mock_dt, \
             patch("src.services.intraday_sentinel_service.is_market_open", return_value=True):
            mock_dt.now.return_value = datetime(2026, 12, 21, 16, 25, tzinfo=_NY_TZ)
            next_entry = self.sentinel.register_analysis_watch("SNDK", "SanDisk", sndk_watch, trading_day="2026-12-21")
        self.assertTrue(next_entry["for_next_session"])
        self.assertFalse(next_entry.get("pullback_invalidated", False))
        carried_tomorrow = self.sentinel.get_watch_for_symbol("SNDK", trading_day="2026-12-22")
        self.assertFalse(carried_tomorrow.get("pullback_invalidated", False))

        # 8i) Adversarial Audit Round-3 Reproducers (all 5 edge cases):
        #     (1) Partial tail tick at 10:01 ET MUST NOT shift 15m crash window into a 10m flat reading
        mu_partial_1001 = mu_dive_1bar + [
            (9, 55, 100.25, 100.27, 100.24, 100.26, 20_000),  # 09:55 completed, 10:00 partial below
        ]
        mu_partial_1001_ticks = [
            (9, 30, 105.5, 105.6, 102.2, 102.3, 50_000),
            (9, 35, 102.3, 102.4, 102.2, 102.25, 50_000),
            (9, 40, 102.25, 102.3, 102.15, 102.20, 50_000),
            (9, 45, 102.20, 102.20, 100.25, 100.30, 130_000),
            (9, 50, 100.30, 100.30, 99.80, 99.85, 140_000),
            (9, 55, 99.85, 100.30, 99.85, 100.25, 60_000),
            (10, 0, 100.25, 100.27, 100.24, 100.26, 10_000),  # 1m partial bar at 10:01 ET!
        ]
        snap_1001 = analyze_us_intraday_bars(_make_mu_df(mu_partial_1001_ticks), now_et=datetime(2026, 12, 21, 10, 1, tzinfo=_NY_TZ))
        self.assertTrue(snap_1001["tail_bar_is_partial"])
        self.assertLessEqual(snap_1001["return_15m_pct"], -1.85)  # anchored on completed 09:40 close, NOT 09:45 close!

        #     (2) 1-bar weak inside dead-cat bounce right after a red crash bar MUST NOT set last_bar_higher_low=True
        mu_inside_deadcat = [
            (9, 30, 104.5, 104.5, 101.6, 101.7, 140_000),
            (9, 35, 101.7, 101.8, 101.4, 101.5, 130_000),
            (9, 40, 101.5, 101.6, 101.3, 101.4, 110_000),
            (9, 45, 101.4, 101.4, 100.55, 100.60, 130_000),
            (9, 50, 100.60, 100.60, 99.82, 99.85, 140_000),
            (9, 55, 99.85, 100.20, 99.83, 100.15, 55_000),  # weak inside reflex (<40% of prior red bar)
        ]
        snap_deadcat = analyze_us_intraday_bars(_make_mu_df(mu_inside_deadcat), now_et=datetime(2026, 12, 21, 10, 0, tzinfo=_NY_TZ))
        self.assertFalse(snap_deadcat["last_bar_higher_low"])
        del mu_partial_1001

        #     (3) Web UI close after hard_stop + intermediate get_watch_for_symbol MUST still lock pullback & sub-cost breakout!
        #     (4) Friday post-close watch survives Saturday state save into Monday open!
        #     (5) Partial 50% trim ("减半仓") after take_profit_1 MUST NOT re-fire duplicate take_profit_1 5m later!
        with patch("src.services.intraday_sentinel_service.datetime") as mock_dt, \
             patch("src.services.intraday_sentinel_service.is_market_open", side_effect=lambda m, d=None: d.weekday() < 5 if d else True):
            mock_dt.now.return_value = datetime(2026, 12, 18, 16, 25, tzinfo=_NY_TZ)  # Friday post-close
            fri_entry = self.sentinel.register_analysis_watch("SNDK", "SanDisk", sndk_watch, trading_day="2026-12-18")
            self.assertTrue(fri_entry["for_next_session"])
            # Trigger a state save on Saturday 2026-12-19 -> Friday's for_next_session MUST stay True until Monday 2026-12-21!
            sat_w = self.sentinel.get_watch_for_symbol("SNDK", trading_day="2026-12-19")
            self.assertTrue(sat_w.get("for_next_session"))
            self.sentinel._save_state(self.sentinel._load_state(trading_day="2026-12-19"))
            mon_w = self.sentinel.get_watch_for_symbol("SNDK", trading_day="2026-12-21")
            self.assertEqual(mon_w.get("symbol"), "SNDK")
            self.assertFalse(mon_w.get("for_next_session", True))

        with patch("src.services.position_tracker_service.get_market_today", return_value=date(2026, 12, 21)):
            dell_buy = self.tracker.record_buy("DELL", price=100.0, quantity=10)
            self.sentinel.on_position_changed("DELL", dell_buy, trading_day="2026-12-21")
        fake_cfg.stock_list = ["DELL"]
        snap_dell_tp1 = dict(snap_mu_turn, regular_last_time_et="10:30", regular_price=108.5, intraday_vwap=106.0, above_intraday_vwap=True, return_15m_pct=0.8)
        self.mock_fetcher.get_us_extended_session.side_effect = lambda sym, **kw: snap_dell_tp1
        with patch("src.services.intraday_sentinel_service.get_config", return_value=fake_cfg), \
             patch("src.services.intraday_sentinel_service.get_market_today", return_value=date(2026, 12, 21)), \
             patch.object(self.sentinel, "_check_breaking_headline", return_value=None), \
             patch.object(self.sentinel, "_dispatch_alert"):
            ev_tp1_first = self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 21, 10, 30, tzinfo=_NY_TZ))
        self.assertEqual([e["kind"] for e in ev_tp1_first], ["take_profit_1"])

        with patch("src.services.position_tracker_service.get_market_today", return_value=date(2026, 12, 21)):
            dell_half = self.tracker.record_sell("DELL", price=108.5, sell_ratio=0.5)
            self.sentinel.on_position_changed("DELL", dell_half, trading_day="2026-12-21")
        with patch("src.services.intraday_sentinel_service.get_config", return_value=fake_cfg), \
             patch("src.services.intraday_sentinel_service.get_market_today", return_value=date(2026, 12, 21)), \
             patch.object(self.sentinel, "_check_breaking_headline", return_value=None), \
             patch.object(self.sentinel, "_dispatch_alert"):
            ev_tp1_after_trim = self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 21, 10, 35, tzinfo=_NY_TZ))
        self.assertEqual(ev_tp1_after_trim, [])  # MUST NOT spam duplicate take_profit_1 after clicking 减半仓!

        # Clean up DELL remaining shares in Web UI after firing hard_stop -> intermediate get_watch_for_symbol MUST still lock!
        with patch("src.services.position_tracker_service.get_market_today", return_value=date(2026, 12, 21)):
            self.tracker.clear_position("DELL", price=108.5)
            uber_buy = self.tracker.record_buy("UBER", price=100.5, quantity=10)
            self.sentinel.on_position_changed("UBER", uber_buy, trading_day="2026-12-21")
        uber_plan = AnalysisResult(
            code="UBER",
            name="Uber",
            sentiment_score=70,
            trend_prediction="看多",
            operation_advice="买入",
            decision_type="buy",
            dashboard={
                "battle_plan": {
                    "intraday_watch": {
                        "playbook_mode": "pullback_or_breakout",
                        "breakout_buy": 100.0,
                        "pullback_buy_low": 94.0,
                        "pullback_buy_high": 95.0,
                        "hard_stop": 96.8,
                        "take_profit_1": 108.0,
                    }
                }
            },
        )
        self.sentinel.register_analysis_watch("UBER", "Uber", uber_plan, trading_day="2026-12-21")
        fake_cfg.stock_list = ["UBER"]
        snap_uber_stop = dict(snap_mu_turn, regular_last_time_et="10:55", regular_price=96.5, intraday_vwap=98.5, above_intraday_vwap=False, return_15m_pct=-1.0)
        self.mock_fetcher.get_us_extended_session.side_effect = lambda sym, **kw: snap_uber_stop
        with patch("src.services.intraday_sentinel_service.get_config", return_value=fake_cfg), \
             patch("src.services.intraday_sentinel_service.get_market_today", return_value=date(2026, 12, 21)), \
             patch.object(self.sentinel, "_check_breaking_headline", return_value=None), \
             patch.object(self.sentinel, "_dispatch_alert"):
            ev_uber_stop = self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 21, 11, 0, tzinfo=_NY_TZ))
        self.assertEqual([e["kind"] for e in ev_uber_stop], ["hard_stop"])
        # User closes UBER in Web UI (bypassing on_position_changed), then queries get_watch_for_symbol BEFORE next sweep!
        acc_u = uber_buy["account_id"]
        self.tracker.portfolio.record_trade(
            account_id=acc_u, symbol="UBER", trade_date=date(2026, 12, 21),
            side="sell", quantity=10.0, price=96.5, market="us", currency="USD", note="webui_stopout",
        )
        reconciled_u = self.sentinel.get_watch_for_symbol("UBER", trading_day="2026-12-21")
        self.assertEqual(reconciled_u["playbook_mode"], "wait_watch")
        self.assertTrue(reconciled_u["pullback_invalidated"])
        snap_uber_whipsaw = dict(
            snap_mu_turn,
            regular_last_time_et="11:15",
            regular_price=100.2,
            regular_high=100.3,
            regular_low=96.5,
            completed_regular_low=96.5,
            intraday_vwap=99.0,
            above_intraday_vwap=True,
            intraday_rvol=1.6,
            return_15m_pct=0.8,
        )
        self.mock_fetcher.get_us_extended_session.side_effect = lambda sym, **kw: snap_uber_whipsaw
        with patch("src.services.intraday_sentinel_service.get_config", return_value=fake_cfg), \
             patch("src.services.intraday_sentinel_service.get_market_today", return_value=date(2026, 12, 21)), \
             patch.object(self.sentinel, "_check_breaking_headline", return_value=None), \
             patch.object(self.sentinel, "_dispatch_alert"):
            self.assertEqual(self.sentinel.check_once(force=True, now_et=datetime(2026, 12, 21, 11, 20, tzinfo=_NY_TZ)), [])


if __name__ == "__main__":
    unittest.main()
