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


if __name__ == "__main__":
    unittest.main()
