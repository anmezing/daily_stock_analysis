# -*- coding: utf-8 -*-
"""Signal ledger report: facts only, look-ahead rules, read-only DB access."""
import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import MagicMock

if "litellm" not in sys.modules:
    sys.modules["litellm"] = MagicMock()
if "json_repair" not in sys.modules:
    sys.modules["json_repair"] = MagicMock()

from sqlalchemy import text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from src.config import Config  # noqa: E402
from src.services import signal_ledger_report as report  # noqa: E402
from src.storage import AnalysisHistory, BacktestResult, DatabaseManager, SentinelAlertLog, StockDaily  # noqa: E402


def _bar(day, o, h, low, c):
    return report.Bar(day, o, h, low, c, "AlpacaFetcher", None)


class PureFactsTest(unittest.TestCase):
    def test_d0_is_never_compared_with_stop_or_target(self) -> None:
        # D0 的最高/最低可能发生在提醒之前，日线无法证明先后
        for hi in (160.0, 160.004999, 170.0):
            facts = report.intraday_d0_facts(_bar(date(2026, 12, 18), 150, hi, 140, 158), price=152.0,
                                             reg_high=160.0, reg_low=148.0, stop=145.0, target=159.0)
            text = "\n".join(facts)
            self.assertNotIn("≥ 展示目标", text)
            self.assertNotIn("≤ 展示止损", text)
            self.assertNotIn("提醒后创出", text)
            self.assertIn("不与展示止损/目标比较", text)
            self.assertIn("D0 收盘 158.00，相对提醒价 +3.95%", facts)

    def test_d0_float_noise_is_not_flagged_as_inconsistent(self) -> None:
        facts = report.intraday_d0_facts(_bar(date(2026, 12, 18), 150, 159.995, 148.004, 151), price=152.0,
                                         reg_high=160.0, reg_low=148.0)
        self.assertFalse(any("日线口径不一致" in f for f in facts))

    def test_d0_inconsistent_daily_bar_is_flagged(self) -> None:
        facts = report.intraday_d0_facts(_bar(date(2026, 12, 18), 150, 154, 149, 151), price=152.0,
                                         reg_high=155.0, reg_low=148.0)
        self.assertTrue(any("日线口径不一致" in f for f in facts))

    def test_bar_written_before_close_is_flagged_partial(self) -> None:
        intraday = report.Bar(date(2026, 12, 18), 150, 155, 149, 152, "AlpacaFetcher", datetime(2026, 12, 18, 11, 30))
        settled = report.Bar(date(2026, 12, 18), 150, 160, 148, 158, "AlpacaFetcher", datetime(2026, 12, 19, 8, 45))
        self.assertIn("可能为未收盘 K 线", report.day_line("D0", intraday))
        self.assertNotIn("可能为未收盘 K 线", report.day_line("D0", settled))
        self.assertNotIn("可能为未收盘 K 线", report.day_line("D0", _bar(date(2026, 12, 18), 1, 2, 1, 2)))

    def test_same_day_target_and_stop(self) -> None:
        facts = report.level_facts(_bar(date(2026, 12, 19), 150, 161, 139, 150), stop=140.0, target=160.0)
        self.assertEqual(facts[-1], "同日先后不可判定（仅有日线）")

    def test_classify_sessions(self) -> None:
        pre = json.dumps({"enhanced_context": {"analysis_date": "2026-12-18", "before_regular_open": True,
                                               "market_session": "pre_market"}})
        intraday = json.dumps({"enhanced_context": {"analysis_date": "2026-12-18", "before_regular_open": False,
                                                    "market_session": "trading"}})
        post = json.dumps({"enhanced_context": {"analysis_date": "2026-12-18", "before_regular_open": False,
                                                "market_session": "post_market"}})
        agent_pre = json.dumps({"analysis_date": "2026-12-18", "market_session": "pre_market"})
        self.assertEqual(report.classify_analysis(pre, {}, None)[1:3], ("盘前", "D0"))
        self.assertEqual(report.classify_analysis(intraday, {}, None)[1:3], ("盘中", "D0_partial"))
        self.assertEqual(report.classify_analysis(post, {}, None)[1:3], ("盘后", "D1"))
        self.assertEqual(report.classify_analysis(agent_pre, {}, None)[:3], (date(2026, 12, 18), "盘前", "D0"))
        day, label, rule, notes = report.classify_analysis(None, {}, datetime(2026, 12, 18, 21, 50))
        self.assertEqual((day, label, rule), (date(2026, 12, 18), "未知", "D1"))
        self.assertTrue(any("本地时间推断" in n for n in notes))
        self.assertEqual(report.classify_analysis(None, {"analysis_date": "2026-12-17"}, None)[0], date(2026, 12, 17))
        # 旧快照只有最后一根 K 线日期：不能当作盘前 D0
        legacy = json.dumps({"enhanced_context": {"date": "2026-12-17", "before_regular_open": True}})
        day, label, rule, notes = report.classify_analysis(legacy, {}, None)
        self.assertEqual((day, rule), (date(2026, 12, 17), "D1"))
        self.assertTrue(any("缺少 analysis_date" in n for n in notes))
        # 盘中旧记录：最后一根 K 线是 T-1，参照日取最晚的 created_at 日期，D1 才不会落在分析当天
        legacy_intraday = json.dumps({"enhanced_context": {"date": "2026-12-17", "market_session": "trading"}})
        day, _, rule, _ = report.classify_analysis(legacy_intraday, {}, datetime(2026, 12, 18, 11, 0))
        self.assertEqual((day, rule), (date(2026, 12, 18), "D1"))

    def test_multiline_errors_stay_inside_header_comments(self) -> None:
        csv_text = report.render_csv([], header=["读取失败：OperationalError: no such table\n[SQL: SELECT 1]\n(x)"])
        first, second = csv_text.splitlines()[:2]
        self.assertTrue(first.startswith("# 读取失败") and "[SQL: SELECT 1]" in first)
        self.assertTrue(second.startswith("type,"))


class ReportDatabaseTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "report.db")
        env_file = Path(self.tmp.name) / ".env"
        env_file.write_text(f"DATABASE_PATH={self.db_path}\n", encoding="utf-8")
        self._env_backup = {k: os.environ.get(k) for k in ("ENV_FILE", "DATABASE_PATH")}
        os.environ["ENV_FILE"] = str(env_file)
        os.environ["DATABASE_PATH"] = self.db_path
        Config.reset_instance()
        DatabaseManager.reset_instance()
        self.db = DatabaseManager.get_instance()
        self._seed()
        DatabaseManager.reset_instance()  # report must work without DatabaseManager

    def tearDown(self) -> None:
        DatabaseManager.reset_instance()
        Config.reset_instance()
        for key, value in self._env_backup.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()

    def _seed(self) -> None:
        with self.db.get_session() as s:
            for d, o, h, low, c in [
                (date(2026, 12, 18), 150, 160, 148, 158),
                (date(2026, 12, 19), 158, 162, 139, 150),
                (date(2026, 12, 22), 150, 151, 145, 146),
            ]:
                s.add(StockDaily(code="NVDA", date=d, open=o, high=h, low=low, close=c, data_source="AlpacaFetcher"))
            s.add(SentinelAlertLog(
                triggered_at_utc=datetime(2026, 12, 18, 14, 45), trading_day="2026-12-18", symbol="NVDA",
                kind="pullback_buy", price=152.0, message="🟢 *【盘中回踩低吸触发】* NVIDIA (NVDA)\n• 现价",
                details_json=json.dumps({"shown_stop": 140.0, "shown_target": 159.0, "reg_high": 155.0, "reg_low": 148.0}),
                trigger_level_origin="analysis", source_query_id="q-missing", sent_with_keyboard=True, sent_broadcast=False,
            ))
            s.add(SentinelAlertLog(
                triggered_at_utc=datetime(2026, 12, 18, 21, 10), trading_day="2026-12-18", symbol="NVDA",
                kind="afterhours_flash", price=165.0, message="📢 盘后", details_json=json.dumps({}),
            ))
            history = AnalysisHistory(
                query_id="q-pre", code="NVDA", name="NVIDIA", report_type="full", sentiment_score=70,
                operation_advice="买入", trend_prediction="看多", stop_loss=145.0, take_profit=161.0,
                raw_result=json.dumps({"current_price": 151.0, "dashboard": {"battle_plan": {"intraday_watch": {
                    "breakout_buy": 155.0, "pullback_buy_low": 148.0, "pullback_buy_high": 150.0,
                    "playbook_mode": "pullback_or_breakout"}}}}),
                context_snapshot=json.dumps({"enhanced_context": {"analysis_date": "2026-12-18",
                                                                  "before_regular_open": True}}),
                created_at=datetime(2026, 12, 18, 8, 50),
            )
            s.add(history)
            s.flush()
            s.add(BacktestResult(analysis_history_id=history.id, code="NVDA", analysis_date=date(2026, 12, 18),
                                 eval_window_days=10, engine_version="v1", eval_status="completed",
                                 direction_correct=True, stock_return_pct=3.2))
            s.commit()

    def _engine(self):
        return report.open_readonly_engine(f"sqlite:///{self.db_path}")

    def test_readonly_engine_reads_but_refuses_writes(self) -> None:
        engine = self._engine()
        with engine.connect() as conn:
            self.assertEqual(conn.execute(text("SELECT COUNT(*) FROM stock_daily")).scalar(), 3)
            with self.assertRaises(Exception) as ctx:
                conn.execute(text("CREATE TABLE should_fail (x INTEGER)"))
            self.assertIn("readonly", str(ctx.exception).lower())

    def test_retries_of_one_event_are_one_record_and_candidates_are_marked(self) -> None:
        """盘中复核 21/25：失败后重试成功是同一事件的两次尝试，报表只算一条；只记录的候选单独标注。"""
        db = DatabaseManager.get_instance()
        with db.get_session() as s:
            for minute, ok, attempt in ((0, False, 1), (5, True, 2)):
                s.add(SentinelAlertLog(
                    triggered_at_utc=datetime(2026, 12, 19, 16, minute), trading_day="2026-12-19", symbol="AMD",
                    kind="breakout_buy", price=101.0, message="🟢 *【盘中突破买点触发】* AMD",
                    details_json=json.dumps({"shown_stop": 98.0, "shown_target": 108.0}),
                    sent_with_keyboard=ok, sent_broadcast=False, event_id="ev000001", attempt=attempt,
                    record_only=False,
                ))
            s.add(SentinelAlertLog(
                triggered_at_utc=datetime(2026, 12, 19, 16, 10), trading_day="2026-12-19", symbol="AMD",
                kind="pullback_buy", sub_kind="rejected_reward_risk", price=99.0, message="",
                details_json=json.dumps({"record_only": True, "reward_risk": 0.4}),
                event_id="ev000002", attempt=1, record_only=True,
            ))
            s.commit()
        DatabaseManager.reset_instance()
        with Session(self._engine()) as session:
            recs = report.build_alert_records(session, since=date(2026, 12, 19), until=date(2026, 12, 19),
                                              symbol="AMD", days=1)
        self.assertEqual([r["kind"] for r in recs], ["breakout_buy", "pullback_buy/rejected_reward_risk"])
        self.assertEqual(recs[0]["attempts"], 2)
        self.assertIn("第 2 次尝试", recs[0]["sent"])
        self.assertTrue(recs[1]["record_only"])
        self.assertIn("仅记录", recs[1]["sent"])

    def test_alert_records(self) -> None:
        with Session(self._engine()) as session:
            recs = report.build_alert_records(session, since=date(2026, 12, 18), until=date(2026, 12, 18),
                                              symbol=None, days=2)
        pullback, flash = recs
        self.assertEqual(pullback["time"], "2026-12-18 09:45 ET")
        self.assertEqual(pullback["link"], "分析未入库")
        self.assertEqual(pullback["sent"], "已发送（带按钮）")
        facts = "\n".join(pullback["facts"])
        self.assertIn("D0 2026-12-18", facts)
        self.assertIn("不与展示止损/目标比较", facts)
        self.assertNotIn("最高 160.00 ≥ 展示目标", facts)
        self.assertIn("D1 2026-12-19", facts)
        self.assertIn("最低 139.00 ≤ 展示止损 140.00", facts)
        # 盘后提醒从下一交易日开始
        self.assertTrue(flash["facts"][0].startswith("盘后提醒"))
        self.assertTrue(flash["facts"][1].startswith("D1 2026-12-19"))

    def test_analysis_records_premarket_d0_and_backtest_verbatim(self) -> None:
        with Session(self._engine()) as session:
            recs = report.build_analysis_records(session, since=date(2026, 12, 18), until=date(2026, 12, 18),
                                                 symbol="nvda", days=2)
        self.assertEqual(len(recs), 1)
        facts = "\n".join(recs[0]["facts"])
        self.assertIn("D0 2026-12-18", facts)
        self.assertNotIn("最高 160.00 ≥", facts)  # 目标 161 未触及
        self.assertIn("D0 收盘相对分析时价格 151.00：+4.64%", facts)
        self.assertIn("系统现有回测（v1，10 日，起点价", facts)
        self.assertIn("方向判断 True", facts)
        self.assertIn("突破 155.00", recs[0]["headline"])

    def test_cli_writes_markdown(self) -> None:
        out = Path(self.tmp.name) / "out.md"
        Config.reset_instance()
        code = report.run(["--since", "2026-12-18", "--until", "2026-12-18", "--days", "2", "--output", str(out)])
        self.assertEqual(code, 0)
        body = out.read_text(encoding="utf-8")
        self.assertIn("## 一、哨兵提醒（含发送结果）", body)
        self.assertIn("NVDA pullback_buy @ 152.00", body)
        self.assertIn("系统生成的分析（不保证已推送", body)
        self.assertIsNone(DatabaseManager._instance)

    def test_cli_csv_keeps_header_and_sample_limits_rows(self) -> None:
        out = Path(self.tmp.name) / "out.csv"
        Config.reset_instance()
        report.run(["--since", "2026-12-18", "--until", "2026-12-18", "--format", "csv", "--sample", "1",
                    "--output", str(out)])
        lines = out.read_text(encoding="utf-8").splitlines()
        comments = [ln for ln in lines if ln.startswith("# ")]
        self.assertTrue(any("日线说明" in ln for ln in comments))
        self.assertTrue(any("随机抽样 1 条" in ln for ln in comments))
        data_rows = [ln for ln in lines if not ln.startswith("#")]
        self.assertEqual(len(data_rows), 2)  # CSV 表头 + 1 条抽样


if __name__ == "__main__":
    unittest.main()
