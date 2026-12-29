# -*- coding: utf-8 -*-
"""Integration tests for backtest service and repository.

These tests run against a temporary SQLite DB (same approach as other tests)
and validate idempotency/force semantics, result field correctness,
summary creation, and query methods.
"""

import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from src.config import Config, parse_backtest_min_age_days
from src.core.backtest_engine import EXECUTION_LOGIC_REVISION, OVERALL_SENTINEL_CODE
from src.services.backtest_service import BacktestService
from src.repositories.backtest_repo import BacktestRepository
from src.storage import AnalysisHistory, BacktestResult, BacktestSummary, DatabaseManager, StockDaily


class BacktestServiceTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._temp_dir = tempfile.TemporaryDirectory()
        self._db_path = os.path.join(self._temp_dir.name, "test_backtest_service.db")
        self._old_env = {
            key: os.environ.get(key)
            for key in (
                "ENV_FILE",
                "DATABASE_URL",
                "DATABASE_PATH",
                "BACKTEST_ENTRY_MODE",
                "BACKTEST_EVAL_WINDOW_DAYS",
                "BACKTEST_EXTRA_WINDOWS",
                "BACKTEST_SLIPPAGE_BPS",
                "BACKTEST_BENCHMARK_ENABLED",
                "BACKTEST_MIN_AGE_DAYS",
            )
        }
        os.environ["ENV_FILE"] = os.path.join(self._temp_dir.name, "empty.env")
        os.environ.pop("DATABASE_URL", None)
        os.environ.pop("BACKTEST_ENTRY_MODE", None)
        os.environ["DATABASE_PATH"] = self._db_path
        os.environ["BACKTEST_EVAL_WINDOW_DAYS"] = "3"
        os.environ["BACKTEST_EXTRA_WINDOWS"] = ""
        # 这些用例验证执行逻辑，不把成本模型混进来；成本单独测。
        os.environ["BACKTEST_SLIPPAGE_BPS"] = "0"
        os.environ["BACKTEST_BENCHMARK_ENABLED"] = "false"

        Config._instance = None
        DatabaseManager.reset_instance()
        self.db = DatabaseManager.get_instance()

        # Ensure analysis is old enough for default min_age_days=14
        old_created_at = datetime(2024, 1, 1, 0, 0, 0)

        with self.db.get_session() as session:
            session.add(
                AnalysisHistory(
                    query_id="q1",
                    code="600519",
                    name="贵州茅台",
                    report_type="simple",
                    sentiment_score=80,
                    operation_advice="买入",
                    trend_prediction="看多",
                    analysis_summary="test",
                    raw_result='{"model_used": "gemini/gemini-2.5-flash", "success": true, "parse_mode": "structured", "decision_type": "buy"}',
                    stop_loss=95.0,
                    take_profit=110.0,
                    strategy_id="bull_trend",
                    created_at=old_created_at,
                    context_snapshot='{"enhanced_context": {"date": "2024-01-01"}}',
                )
            )

            # Analysis day close
            session.add(
                StockDaily(
                    code="600519",
                    date=date(2024, 1, 1),
                    open=100.0,
                    high=101.0,
                    low=99.0,
                    close=100.0,
                )
            )

            # Forward bars (3 days) that hit take-profit on day1
            session.add_all(
                [
                    StockDaily(code="600519", date=date(2024, 1, 2), open=100.0, high=111.0, low=100.0, close=105.0),
                    StockDaily(code="600519", date=date(2024, 1, 3), open=105.0, high=108.0, low=103.0, close=106.0),
                    StockDaily(code="600519", date=date(2024, 1, 4), open=106.0, high=109.0, low=104.0, close=107.0),
                ]
            )
            session.commit()

    def tearDown(self) -> None:
        DatabaseManager.reset_instance()
        Config._instance = None
        for key, value in self._old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._temp_dir.cleanup()

    def _count_results(self) -> int:
        with self.db.get_session() as session:
            return session.query(BacktestResult).count()

    def test_force_semantics(self) -> None:
        service = BacktestService(self.db)

        stats1 = service.run_backtest(code="600519", force=False, eval_window_days=3, min_age_days=0, limit=10)
        self.assertEqual(stats1["saved"], 1)
        self.assertEqual(self._count_results(), 1)

        # Non-force should be idempotent
        stats2 = service.run_backtest(code="600519", force=False, eval_window_days=3, min_age_days=0, limit=10)
        self.assertEqual(stats2["saved"], 0)
        self.assertEqual(self._count_results(), 1)

        # Force should replace existing result without unique constraint errors
        stats3 = service.run_backtest(code="600519", force=True, eval_window_days=3, min_age_days=0, limit=10)
        self.assertEqual(stats3["saved"], 1)
        self.assertEqual(self._count_results(), 1)

    def test_incomplete_results_are_retried(self) -> None:
        """Rows left as insufficient_data are retried instead of being skipped forever."""
        with self.db.get_session() as session:
            history = session.query(AnalysisHistory).one()
            session.add(
                BacktestResult(
                    analysis_history_id=history.id,
                    code=history.code,
                    eval_window_days=3,
                    engine_version=f"v1@no-{EXECUTION_LOGIC_REVISION}",
                    eval_status="insufficient_data",
                    evaluated_at=datetime.now(),
                )
            )
            session.commit()

        service = BacktestService(self.db)
        stats = service.run_backtest(code="600519", force=False, eval_window_days=3, min_age_days=0, limit=10)

        self.assertEqual(stats["saved"], 1)
        self.assertEqual(stats["completed"], 1)
        with self.db.get_session() as session:
            rows = session.query(BacktestResult).all()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].eval_status, "completed")

    def test_entry_mode_changes_backtest_identity(self) -> None:
        service = BacktestService(self.db)
        stats1 = service.run_backtest(code="600519", force=False, eval_window_days=3, min_age_days=0, limit=10)
        self.assertEqual(stats1["saved"], 1)

        os.environ["BACKTEST_ENTRY_MODE"] = "analysis_close"
        Config._instance = None
        stats2 = service.run_backtest(code="600519", force=False, eval_window_days=3, min_age_days=0, limit=10)

        self.assertEqual(stats2["saved"], 1)
        with self.db.get_session() as session:
            versions = {
                row.engine_version
                for row in session.query(BacktestResult).order_by(BacktestResult.engine_version).all()
            }
        self.assertEqual(
            versions,
            {
                f"v1@ac-{EXECUTION_LOGIC_REVISION}",
                f"v1@no-{EXECUTION_LOGIC_REVISION}",
            },
        )

    def _run_and_get_result(self) -> BacktestResult:
        """Helper: run backtest and return the single BacktestResult row."""
        service = BacktestService(self.db)
        service.run_backtest(code="600519", force=False, eval_window_days=3, min_age_days=0, limit=10)
        with self.db.get_session() as session:
            return session.query(BacktestResult).one()

    def test_result_fields_correct(self) -> None:
        """Verify BacktestResult row contains correct evaluation values."""
        result = self._run_and_get_result()

        self.assertEqual(result.eval_status, "completed")
        self.assertEqual(result.engine_version, f"v1@no-{EXECUTION_LOGIC_REVISION}")
        self.assertEqual(result.code, "600519")
        self.assertEqual(result.analysis_date, date(2024, 1, 1))
        self.assertEqual(result.operation_advice, "买入")
        self.assertEqual(result.position_recommendation, "long")
        self.assertEqual(result.direction_expected, "up")

        # Prices
        self.assertAlmostEqual(result.start_price, 100.0)
        self.assertAlmostEqual(result.end_close, 107.0)
        self.assertAlmostEqual(result.stock_return_pct, 7.0)

        # Direction & outcome
        self.assertEqual(result.outcome, "win")
        self.assertTrue(result.direction_correct)

        # Target hits -- day2 high=111 >= take_profit=110
        self.assertTrue(result.hit_take_profit)
        self.assertFalse(result.hit_stop_loss)
        self.assertEqual(result.first_hit, "take_profit")
        self.assertEqual(result.first_hit_trading_days, 1)
        self.assertEqual(result.first_hit_date, date(2024, 1, 2))

        # Simulated execution
        self.assertAlmostEqual(result.simulated_entry_price, 100.0)
        self.assertAlmostEqual(result.simulated_exit_price, 110.0)
        self.assertEqual(result.simulated_exit_reason, "take_profit")
        self.assertAlmostEqual(result.simulated_return_pct, 10.0)

    def test_summaries_created_after_run(self) -> None:
        """Verify both overall and per-stock BacktestSummary rows are created."""
        service = BacktestService(self.db)
        service.run_backtest(code="600519", force=False, eval_window_days=3, min_age_days=0, limit=10)

        with self.db.get_session() as session:
            # Overall summary uses sentinel code
            overall = session.query(BacktestSummary).filter(
                BacktestSummary.scope == "overall",
                BacktestSummary.code == OVERALL_SENTINEL_CODE,
            ).first()
            self.assertIsNotNone(overall)
            self.assertEqual(overall.total_evaluations, 1)
            self.assertEqual(overall.completed_count, 1)
            self.assertEqual(overall.win_count, 1)
            self.assertEqual(overall.loss_count, 0)
            self.assertAlmostEqual(overall.win_rate_pct, 100.0)

            # Stock-level summary
            stock = session.query(BacktestSummary).filter(
                BacktestSummary.scope == "stock",
                BacktestSummary.code == "600519",
            ).first()
            self.assertIsNotNone(stock)
            self.assertEqual(stock.total_evaluations, 1)
            self.assertEqual(stock.completed_count, 1)
            self.assertEqual(stock.win_count, 1)

    def test_get_summary_overall_returns_sentinel_as_none(self) -> None:
        """Verify get_summary translates __overall__ sentinel back to None."""
        service = BacktestService(self.db)
        service.run_backtest(code="600519", force=False, eval_window_days=3, min_age_days=0, limit=10)

        summary = service.get_summary(scope="overall", code=None)
        self.assertIsNotNone(summary)
        self.assertIsNone(summary["code"])
        self.assertEqual(summary["scope"], "overall")
        self.assertEqual(summary["win_count"], 1)

    def test_agent_learning_summary_helpers_return_normalized_ratios(self) -> None:
        service = BacktestService(self.db)
        service.run_backtest(code="600519", force=False, eval_window_days=3, min_age_days=0, limit=10)

        global_summary = service.get_global_summary(eval_window_days=3)
        stock_summary = service.get_stock_summary("600519", eval_window_days=3)
        strategy_summary = service.get_strategy_summary("bull_trend", eval_window_days=3)

        self.assertIsNotNone(global_summary)
        self.assertEqual(global_summary["total_evaluations"], 1)
        self.assertAlmostEqual(global_summary["win_rate"], 1.0)
        self.assertAlmostEqual(global_summary["direction_accuracy"], 1.0)
        self.assertAlmostEqual(global_summary["avg_return"], 0.10)

        self.assertIsNotNone(stock_summary)
        self.assertEqual(stock_summary["code"], "600519")
        self.assertAlmostEqual(stock_summary["win_rate"], 1.0)

        self.assertIsNotNone(strategy_summary)
        self.assertEqual(strategy_summary["strategy_id"], "bull_trend")
        self.assertEqual(strategy_summary["source_scope"], "strategy")
        self.assertFalse(strategy_summary["is_fallback"])
        self.assertAlmostEqual(strategy_summary["win_rate"], 1.0)

        fallback_summary = service.get_strategy_summary("new_strategy", eval_window_days=3)
        self.assertIsNotNone(fallback_summary)
        self.assertEqual(fallback_summary["strategy_id"], "new_strategy")
        self.assertEqual(fallback_summary["source_scope"], "overall")
        self.assertTrue(fallback_summary["is_fallback"])

    def test_get_recent_evaluations(self) -> None:
        """Verify get_recent_evaluations returns correct paginated results."""
        service = BacktestService(self.db)
        service.run_backtest(code="600519", force=False, eval_window_days=3, min_age_days=0, limit=10)

        data = service.get_recent_evaluations(code="600519", limit=10, page=1)
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["page"], 1)
        self.assertEqual(data["limit"], 10)
        self.assertEqual(len(data["items"]), 1)

        item = data["items"][0]
        self.assertEqual(item["code"], "600519")
        self.assertEqual(item["outcome"], "win")
        self.assertEqual(item["direction_expected"], "up")
        self.assertTrue(item["direction_correct"])

    def test_calibration_lift_is_measured_against_raw_advice(self) -> None:
        """同一条分析同时评估校准前/后：结论变对是校准救回来的，还是本来就对。"""
        with self.db.get_session() as session:
            session.add(
                AnalysisHistory(
                    query_id="q-calibrated",
                    code="000004",
                    name="国华网安",
                    report_type="simple",
                    sentiment_score=50,
                    # 校准后：卖出→持有；股票上涨后持有正确、原始卖出错误
                    operation_advice="持有",
                    trend_prediction="震荡",
                    analysis_summary="calibrated",
                    raw_result=json.dumps(
                        {
                            "model_used": "gemini/gemini-2.5-flash",
                            "success": True,
                            "decision_type": "hold",
                            "operation_advice": "持有",
                            "calibration_info": {
                                "applied": True,
                                "current_signal": "sell",
                                "original_advice": "卖出",
                            },
                        },
                        ensure_ascii=False,
                    ),
                    created_at=datetime(2024, 1, 1, 0, 0, 0),
                    context_snapshot='{"enhanced_context": {"date": "2024-01-01"}}',
                )
            )
            session.add(
                StockDaily(code="000004", date=date(2024, 1, 1), open=10.0, high=10.2, low=9.8, close=10.0)
            )
            session.add_all([
                StockDaily(code="000004", date=date(2024, 1, 2), open=10.2, high=10.5, low=10.1, close=10.4),
                StockDaily(code="000004", date=date(2024, 1, 3), open=10.4, high=10.7, low=10.3, close=10.6),
                StockDaily(code="000004", date=date(2024, 1, 4), open=10.6, high=10.9, low=10.5, close=10.7),
            ])
            session.commit()

        service = BacktestService(db_manager=self.db)
        service.run_backtest()

        with self.db.get_session() as session:
            row = (
                session.query(BacktestResult)
                .filter(BacktestResult.code == "000004")
                .one()
            )
            self.assertEqual(row.raw_operation_advice, "卖出")
            self.assertEqual(row.raw_direction_expected, "down")
            self.assertFalse(row.raw_direction_correct)
            self.assertTrue(row.direction_correct)

        summary = service.get_summary(scope="overall", code=None)
        self.assertIsNotNone(summary)
        # 600519（买入，上涨）原始与最终一致，不计入归因；
        # 000004 校准把"卖出"改成"持有"，最终对、原始错 → lift +100
        self.assertEqual(summary["raw_direction_accuracy_pct"], 50.0)
        self.assertEqual(summary["direction_accuracy_pct"], 100.0)
        self.assertEqual(summary["calibration_lift_pct"], 100.0)
        self.assertEqual(summary["calibration_sample_count"], 1)

    def test_paused_calibration_keeps_shadow_arm_for_recovery(self) -> None:
        """暂停校准时仍记录影子建议，回测能继续判断它是否重新有效。"""
        with self.db.get_session() as session:
            session.add(
                AnalysisHistory(
                    query_id="q-shadow",
                    code="000005",
                    name="世纪星源",
                    report_type="simple",
                    sentiment_score=50,
                    # 暂停：实际结论保持原始"观望"
                    operation_advice="观望",
                    trend_prediction="震荡",
                    analysis_summary="paused",
                    raw_result=json.dumps(
                        {
                            "model_used": "gemini/gemini-2.5-flash",
                            "success": True,
                            "decision_type": "hold",
                            "operation_advice": "观望",
                            "calibration_info": {
                                "applied": False,
                                "paused": True,
                                "current_signal": "hold",
                                "suggested_signal": "buy",
                                "original_advice": "观望",
                            },
                        },
                        ensure_ascii=False,
                    ),
                    created_at=datetime(2024, 1, 1, 0, 0, 0),
                    context_snapshot='{"enhanced_context": {"date": "2024-01-01"}}',
                )
            )
            session.add(
                StockDaily(code="000005", date=date(2024, 1, 1), open=10.0, high=10.2, low=9.8, close=10.0)
            )
            session.add_all([
                StockDaily(code="000005", date=date(2024, 1, 2), open=10.2, high=10.5, low=10.1, close=10.4),
                StockDaily(code="000005", date=date(2024, 1, 3), open=10.4, high=10.7, low=10.3, close=10.6),
                StockDaily(code="000005", date=date(2024, 1, 4), open=10.6, high=10.9, low=10.5, close=10.7),
            ])
            session.commit()

        service = BacktestService(db_manager=self.db)
        service.run_backtest()

        with self.db.get_session() as session:
            row = (
                session.query(BacktestResult)
                .filter(BacktestResult.code == "000005")
                .one()
            )
            self.assertEqual(row.calibration_arm_operation_advice, "买入")
            self.assertTrue(row.calibration_arm_direction_correct)
            self.assertFalse(row.raw_direction_correct)

        summary = service.get_summary(scope="overall", code=None)
        self.assertEqual(summary["calibration_lift_pct"], 100.0)
        self.assertEqual(summary["calibration_sample_count"], 1)

    def test_transaction_costs_reduce_net_return(self) -> None:
        """佣金/滑点必须从模拟收益里扣掉，而不是只展示毛收益。"""
        from src.config import get_config

        cfg = get_config()
        with patch("src.services.backtest_service.get_config", return_value=cfg), \
             patch.object(cfg, "backtest_slippage_bps", 5.0):
            BacktestService(db_manager=self.db).run_backtest()

        with self.db.get_session() as session:
            row = (
                session.query(BacktestResult)
                .filter(BacktestResult.code == "600519")
                .one()
            )
            self.assertAlmostEqual(row.simulated_return_pct_gross, 10.0)
            self.assertAlmostEqual(row.simulated_return_pct, 9.9)

    def test_path_metrics_record_mfe_and_mae(self) -> None:
        BacktestService(db_manager=self.db).run_backtest()

        with self.db.get_session() as session:
            row = (
                session.query(BacktestResult)
                .filter(BacktestResult.code == "600519")
                .one()
            )
            self.assertIsNotNone(row.mfe_pct)
            self.assertIsNotNone(row.mae_pct)
            self.assertGreaterEqual(row.days_to_mfe or 0, 1)
            self.assertGreater(row.mfe_pct, 0)

    def test_benchmark_excess_return_is_recorded(self) -> None:
        with patch(
            "src.services.benchmark_service.BenchmarkService.return_pct",
            return_value=3.0,
        ):
            service = BacktestService(db_manager=self.db)
            service.run_backtest()

        with self.db.get_session() as session:
            row = (
                session.query(BacktestResult)
                .filter(BacktestResult.code == "600519")
                .one()
            )
            self.assertEqual(row.benchmark_return_pct, 3.0)
            self.assertAlmostEqual(row.excess_return_pct, round(row.stock_return_pct - 3.0, 2))

        summary = service.get_summary(scope="overall", code=None)
        self.assertEqual(summary["avg_benchmark_return_pct"], 3.0)
        self.assertIsNotNone(summary["avg_excess_return_pct"])
        self.assertIsNotNone(summary["excess_win_rate_pct"])

    def test_multi_window_evaluates_each_horizon(self) -> None:
        """同一批信号按 1/3/5 日分别评估，短窗口完成、长窗口数据不足。"""
        from src.config import get_config

        cfg = get_config()
        with patch.object(cfg, "backtest_extra_windows", "1,5"), \
             patch.object(BacktestService, "_try_fill_daily_data", return_value=None):
            stats = BacktestService(db_manager=self.db).run_backtest()

        self.assertEqual(stats["windows"], [1, 3, 5])
        self.assertEqual(stats["processed"], 3)
        self.assertEqual(stats["completed"], 2)
        self.assertEqual(stats["insufficient"], 1)

    def test_split_sized_jump_is_not_backtested_as_return(self) -> None:
        """2:1 拆股会在日线里留下 -50%，不能当成真实亏损/收益回测。"""
        with self.db.get_session() as session:
            session.add(
                AnalysisHistory(
                    query_id="q-split",
                    code="000006",
                    name="拆股样本",
                    report_type="simple",
                    sentiment_score=70,
                    operation_advice="买入",
                    trend_prediction="看多",
                    analysis_summary="split",
                    raw_result='{"model_used": "gemini/gemini-2.5-flash", "success": true}',
                    created_at=datetime(2024, 1, 1, 0, 0, 0),
                    context_snapshot='{"enhanced_context": {"date": "2024-01-01"}}',
                )
            )
            session.add(
                StockDaily(code="000006", date=date(2024, 1, 1), open=100.0, high=101.0, low=99.0, close=100.0)
            )
            session.add_all([
                StockDaily(code="000006", date=date(2024, 1, 2), open=50.0, high=51.0, low=49.0, close=50.0),
                StockDaily(code="000006", date=date(2024, 1, 3), open=50.0, high=52.0, low=50.0, close=51.0),
                StockDaily(code="000006", date=date(2024, 1, 4), open=51.0, high=53.0, low=51.0, close=52.0),
            ])
            session.commit()

        stats = BacktestService(db_manager=self.db).run_backtest()

        self.assertEqual(stats["data_quality"], 1)
        with self.db.get_session() as session:
            row = (
                session.query(BacktestResult)
                .filter(BacktestResult.code == "000006")
                .one()
            )
            self.assertEqual(row.eval_status, "data_quality")
            self.assertIsNone(row.stock_return_pct)

    def test_agent_snapshot_analysis_date_is_parsed(self) -> None:
        """Agent 链路没有 enhanced_context，也要能从 analysis_date 定位信号日。"""
        parsed = BacktestRepository.parse_analysis_date_from_snapshot(
            '{"analysis_date": "2026-03-23", "stock_code": "AAPL"}'
        )

        self.assertEqual(parsed, date(2026, 3, 23))

    def test_same_signal_day_is_evaluated_once(self) -> None:
        """同一只股票同一天重复分析，不能按多条独立样本重复加权。"""
        with self.db.get_session() as session:
            session.add(
                AnalysisHistory(
                    query_id="q-dup",
                    code="600519",
                    name="贵州茅台",
                    report_type="simple",
                    sentiment_score=75,
                    operation_advice="买入",
                    trend_prediction="看多",
                    analysis_summary="同一天第二次分析",
                    raw_result='{"model_used": "gemini/gemini-2.5-flash", "success": true}',
                    stop_loss=95.0,
                    take_profit=110.0,
                    created_at=datetime(2024, 1, 1, 12, 0, 0),
                    context_snapshot='{"enhanced_context": {"date": "2024-01-01"}}',
                )
            )
            session.commit()

        stats = BacktestService(db_manager=self.db).run_backtest()

        self.assertEqual(stats["processed"], 1)

    def _add_same_day_analysis(self, created_at: datetime) -> int:
        with self.db.get_session() as session:
            row = AnalysisHistory(
                query_id=f"q-dup-{created_at.isoformat()}",
                code="600519",
                name="贵州茅台",
                report_type="simple",
                sentiment_score=75,
                operation_advice="买入",
                trend_prediction="看多",
                analysis_summary="同一天另一条分析",
                raw_result='{"model_used": "gemini/gemini-2.5-flash", "success": true}',
                stop_loss=95.0,
                take_profit=110.0,
                created_at=created_at,
                context_snapshot='{"enhanced_context": {"date": "2024-01-01"}}',
            )
            session.add(row)
            session.commit()
            return row.id

    def _result_ids(self) -> list:
        with self.db.get_session() as session:
            return sorted(row.analysis_history_id for row in session.query(BacktestResult).all())

    def test_repeated_incremental_runs_keep_one_result_per_signal(self) -> None:
        """第二次非强制增量回测不能把上次去重掉的旧分析再算一遍。"""
        newest = self._add_same_day_analysis(datetime(2024, 1, 1, 12, 0, 0))
        service = BacktestService(db_manager=self.db)

        service.run_backtest(eval_window_days=3, min_age_days=0)
        self.assertEqual(self._result_ids(), [newest])
        second = service.run_backtest(eval_window_days=3, min_age_days=0)
        third = service.run_backtest(eval_window_days=3, min_age_days=0)

        self.assertEqual(second["processed"], 0)
        self.assertEqual(third["processed"], 0)
        self.assertEqual(self._result_ids(), [newest])
        summary = service.get_summary(scope="overall", code=None, eval_window_days=3)
        self.assertEqual(summary["completed_count"], 1)

    def test_newer_same_day_analysis_replaces_older_result(self) -> None:
        """旧分析先回测完、同信号日又来一条新分析：结果收敛为新的一条，而不是两条。"""
        service = BacktestService(db_manager=self.db)
        service.run_backtest(eval_window_days=3, min_age_days=0)
        with self.db.get_session() as session:
            original = session.query(AnalysisHistory).one().id
        self.assertEqual(self._result_ids(), [original])

        newest = self._add_same_day_analysis(datetime(2024, 1, 1, 12, 0, 0))
        service.run_backtest(eval_window_days=3, min_age_days=0)
        service.run_backtest(eval_window_days=3, min_age_days=0)

        self.assertEqual(self._result_ids(), [newest])
        summary = service.get_summary(scope="overall", code=None, eval_window_days=3)
        self.assertEqual(summary["completed_count"], 1)

    def test_superseded_duplicates_do_not_starve_older_signals(self) -> None:
        """最新代表已结算、旧重复项不会再结算：limit=1 时也要找到更早的独立信号。"""
        self._add_same_day_analysis(datetime(2024, 1, 1, 12, 0, 0))
        service = BacktestService(db_manager=self.db)
        service.run_backtest(eval_window_days=3, min_age_days=0)
        with self.db.get_session() as session:
            session.add(
                AnalysisHistory(
                    query_id="older",
                    code="600519",
                    name="older",
                    report_type="simple",
                    operation_advice="买入",
                    raw_result='{"model_used": "mock", "success": true}',
                    created_at=datetime(2023, 12, 29),
                    context_snapshot='{"analysis_date": "2023-12-29"}',
                )
            )
            session.commit()
        version = BacktestService._effective_engine_version("v1", "next_open")
        for _ in range(2):
            candidates = service.repo.get_candidates(
                code=None, min_age_days=0, limit=1, eval_window_days=3, engine_version=version, force=False
            )
            self.assertEqual([row.query_id for row in candidates], ["older"])

    def test_missing_entry_open_is_retried_not_filled_with_close(self) -> None:
        with self.db.get_session() as session:
            bar = session.query(StockDaily).filter_by(date=date(2024, 1, 2)).one()
            bar.open = None
            session.commit()
        service = BacktestService(db_manager=self.db)
        with patch.object(service, "_try_fill_daily_data"):
            stats = service.run_backtest(eval_window_days=3, min_age_days=0)
        self.assertEqual(stats["missing_open"], 1)
        self.assertEqual(stats["completed"], 0)

        with self.db.get_session() as session:
            bar = session.query(StockDaily).filter_by(date=date(2024, 1, 2)).one()
            bar.open = 100.0
            session.commit()
        retry = service.run_backtest(eval_window_days=3, min_age_days=0)
        self.assertEqual(retry["completed"], 1)
        with self.db.get_session() as session:
            self.assertEqual(session.query(BacktestResult).count(), 1)

    def test_benchmark_uses_same_entry_and_exit_as_stock(self) -> None:
        """个股和基准走同一条路径（前收 100 → 开盘 110 → 收盘 110），超额应为 0。"""
        with self.db.get_session() as session:
            session.add_all(
                [
                    StockDaily(code="510300", date=date(2024, 1, 1), open=100.0, high=100.0, low=100.0, close=100.0),
                    StockDaily(code="510300", date=date(2024, 1, 2), open=110.0, high=110.0, low=110.0, close=110.0),
                    StockDaily(code="510300", date=date(2024, 1, 3), open=110.0, high=110.0, low=110.0, close=110.0),
                    StockDaily(code="510300", date=date(2024, 1, 4), open=110.0, high=110.0, low=110.0, close=110.0),
                ]
            )
            for day in (2, 3, 4):
                bar = session.query(StockDaily).filter_by(code="600519", date=date(2024, 1, day)).one()
                bar.open, bar.high, bar.low, bar.close = 110.0, 110.0, 110.0, 110.0
            session.commit()

        service = BacktestService(db_manager=self.db)
        service.benchmark.config = SimpleNamespace(
            backtest_benchmark_enabled=True, backtest_benchmark_cn="510300"
        )
        with patch.object(service.benchmark, "_download", return_value=None):
            service.run_backtest(eval_window_days=3, min_age_days=0)
        with self.db.get_session() as session:
            row = session.query(BacktestResult).one()
        self.assertAlmostEqual(row.stock_return_pct, 0.0)
        self.assertAlmostEqual(row.benchmark_return_pct, 0.0)
        self.assertAlmostEqual(row.excess_return_pct, 0.0)

    def _scoreboard_rows(self, window: int = 10):
        # 三笔买入净收益 +1%、+1%、-3%：±2% 中性带下为 中性、中性、亏损
        return [
            SimpleNamespace(
                eval_status="completed",
                eval_window_days=window,
                position_recommendation="long",
                simulated_return_pct=ret,
                outcome=outcome,
                direction_correct=correct,
            )
            for ret, outcome, correct in ((1.0, "neutral", None), (1.0, "neutral", None), (-3.0, "loss", False))
        ]

    def test_summary_without_window_uses_primary_window(self) -> None:
        """未指定期限时取主回测窗口（与 Telegram、周报一致），而不是最近算过的任意窗口。"""
        service = BacktestService(db_manager=self.db)
        service.run_backtest(eval_window_days=3, min_age_days=0)
        service.run_backtest(eval_window_days=1, min_age_days=0)  # 1 日汇总后算，computed_at 更新
        summary = service.get_summary(scope="overall", code=None)
        self.assertEqual(summary["eval_window_days"], 3)

    def test_missing_benchmark_is_backfilled_on_later_run(self) -> None:
        with self.db.get_session() as session:
            for day, price in ((2, 100.0), (3, 101.0), (4, 102.0)):
                session.add(StockDaily(code="510300", date=date(2024, 1, day), open=price, high=price,
                                       low=price, close=price))
            session.commit()
        service = BacktestService(db_manager=self.db)
        service.benchmark.config = SimpleNamespace(backtest_benchmark_enabled=True, backtest_benchmark_cn="510300")
        with patch.object(service.benchmark, "_download", return_value=None):
            service.run_backtest(eval_window_days=3, min_age_days=0)
        with self.db.get_session() as session:
            row = session.query(BacktestResult).one()
            self.assertIsNotNone(row.benchmark_return_pct)
            # 模拟评估时基准还没到位：清空后由下一次运行补算
            row.benchmark_return_pct = None
            row.excess_return_pct = None
            session.commit()
        with patch.object(service.benchmark, "_download", return_value=None):
            stats = service.run_backtest(eval_window_days=3, min_age_days=0)
        self.assertEqual(stats["per_window"]["3"].get("benchmark_backfilled"), 1)
        with self.db.get_session() as session:
            row = session.query(BacktestResult).one()
        self.assertEqual(row.benchmark_return_pct, 2.0)
        self.assertEqual(row.window_end_date, date(2024, 1, 4))

    def test_scoreboard_separates_positive_rate_win_rate_and_denominators(self) -> None:
        from src.core.backtest_engine import BacktestEngine

        board = BacktestEngine.signal_scoreboard(self._scoreboard_rows())
        self.assertEqual((board["positive_count"], board["long_count"], board["positive_rate_pct"]), (2, 3, 66.7))
        self.assertEqual((board["win_count"], board["loss_count"], board["win_rate_pct"]), (0, 1, 0.0))
        self.assertEqual(board["neutral_count"], 2)
        self.assertEqual((board["direction_hits"], board["direction_decidable"]), (0, 1))
        text = BacktestEngine.format_scoreboard(board, window_days=10)
        self.assertIn("做多正收益 2/3（66.7%）", text)
        self.assertIn("区间胜率 0/1（0.0%）", text)
        self.assertIn("中性/歧义 2 笔不计胜负", text)
        self.assertIn("期限 10 日", text)

    def test_weekly_review_uses_one_window_and_shared_wording(self) -> None:
        from src.core.backtest_engine import BacktestEngine
        from src.services.weekly_review_service import WeeklyReviewService

        today = date.today()
        version = BacktestService._effective_engine_version("v1", BacktestEngine._normalize_entry_mode("next_open"))
        with self.db.get_session() as session:
            for offset, (window, ret, outcome) in enumerate(
                [(10, 1.0, "neutral"), (10, 1.0, "neutral"), (10, -3.0, "loss"), (1, 5.0, "win")]
            ):
                history = AnalysisHistory(
                    query_id=f"weekly-{offset}",
                    code="AAPL",
                    name="Apple",
                    report_type="simple",
                    sentiment_score=70,
                    operation_advice="买入",
                    trend_prediction="看多",
                    analysis_summary="weekly",
                    created_at=datetime.now(),
                )
                session.add(history)
                session.flush()
                session.add(
                    BacktestResult(
                        analysis_history_id=history.id,
                        code="AAPL",
                        analysis_date=today - timedelta(days=3),
                        eval_window_days=window,
                        engine_version=version,
                        eval_status="completed",
                        evaluated_at=datetime.now(),
                        position_recommendation="long",
                        simulated_return_pct=ret,
                        outcome=outcome,
                    )
                )
            session.commit()

        tracker = SimpleNamespace(list_positions=lambda **kw: {}, portfolio=None)
        service = WeeklyReviewService(
            state_path=os.path.join(self._temp_dir.name, "weekly.json"),
            position_tracker=tracker,
            sentinel=SimpleNamespace(),
            db_manager=self.db,
            notifier=SimpleNamespace(),
        )
        with patch("src.services.weekly_review_service.get_config", return_value=SimpleNamespace(
            backtest_eval_window_days=10, backtest_entry_mode="next_open", backtest_engine_version="v1"
        )):
            report = service.build_weekly_report(as_of_date=today)
        self.assertIn("近3周已结算 3 笔独立信号", report)
        self.assertIn("期限 10 日", report)
        self.assertIn("做多正收益 2/3", report)

    def test_placeholder_analyses_are_not_backtested(self) -> None:
        """LLM 未参与 / 文本降级的记录不参与回测，否则准确率被占位结论稀释。"""
        with self.db.get_session() as session:
            session.add_all(
                [
                    AnalysisHistory(
                        query_id="q-stub",
                        code="000002",
                        name="万科A",
                        report_type="simple",
                        sentiment_score=50,
                        operation_advice="持有",
                        trend_prediction="震荡",
                        analysis_summary="LLM 未配置",
                        raw_result='{"success": false, "operation_advice": "持有"}',
                        created_at=datetime(2024, 1, 1, 0, 0, 0),
                        context_snapshot='{"enhanced_context": {"date": "2024-01-01"}}',
                    ),
                    AnalysisHistory(
                        query_id="q-degraded",
                        code="000003",
                        name="国农科技",
                        report_type="simple",
                        sentiment_score=50,
                        operation_advice="持有",
                        trend_prediction="震荡",
                        analysis_summary="JSON 解析失败",
                        raw_result=(
                            '{"model_used": "gemini/gemini-2.5-flash",'
                            ' "success": true, "parse_mode": "text_fallback"}'
                        ),
                        created_at=datetime(2024, 1, 1, 0, 0, 0),
                        context_snapshot='{"enhanced_context": {"date": "2024-01-01"}}',
                    ),
                ]
            )
            session.commit()

        stats = BacktestService(db_manager=self.db).run_backtest()

        self.assertEqual(stats["processed"], 1)
        self.assertEqual(stats["saved"], 1)

    def test_multi_stock_summaries(self) -> None:
        """Verify separate summaries for multiple stocks + correct overall aggregate."""
        old_created_at = datetime(2024, 1, 1, 0, 0, 0)

        with self.db.get_session() as session:
            # Second stock with sell advice -- price drops (win for cash/down)
            session.add(
                AnalysisHistory(
                    query_id="q2",
                    code="000001",
                    name="平安银行",
                    report_type="simple",
                    sentiment_score=30,
                    operation_advice="卖出",
                    trend_prediction="看空",
                    analysis_summary="test2",
                    raw_result='{"model_used": "gemini/gemini-2.5-flash", "success": true, "parse_mode": "structured", "decision_type": "sell"}',
                    stop_loss=None,
                    take_profit=None,
                    created_at=old_created_at,
                    context_snapshot='{"enhanced_context": {"date": "2024-01-01"}}',
                )
            )
            session.add(
                StockDaily(code="000001", date=date(2024, 1, 1), open=10.0, high=10.2, low=9.8, close=10.0)
            )
            session.add_all([
                StockDaily(code="000001", date=date(2024, 1, 2), open=10.0, high=10.0, low=9.5, close=9.6),
                StockDaily(code="000001", date=date(2024, 1, 3), open=9.6, high=9.7, low=9.3, close=9.4),
                StockDaily(code="000001", date=date(2024, 1, 4), open=9.4, high=9.5, low=9.0, close=9.1),
            ])
            session.commit()

        service = BacktestService(self.db)
        stats = service.run_backtest(code=None, force=False, eval_window_days=3, min_age_days=0, limit=10)
        self.assertEqual(stats["saved"], 2)
        self.assertEqual(stats["completed"], 2)

        with self.db.get_session() as session:
            # Each stock has its own summary
            s1 = session.query(BacktestSummary).filter(
                BacktestSummary.scope == "stock", BacktestSummary.code == "600519"
            ).first()
            s2 = session.query(BacktestSummary).filter(
                BacktestSummary.scope == "stock", BacktestSummary.code == "000001"
            ).first()
            self.assertIsNotNone(s1)
            self.assertIsNotNone(s2)
            self.assertEqual(s1.win_count, 1)
            # Cash advice has no simulated trade, so it is not counted as a trade win.
            self.assertEqual(s2.win_count, 0)
            self.assertEqual(s2.cash_count, 1)

            # Overall aggregates both
            overall = session.query(BacktestSummary).filter(
                BacktestSummary.scope == "overall",
                BacktestSummary.code == OVERALL_SENTINEL_CODE,
            ).first()
            self.assertIsNotNone(overall)
            self.assertEqual(overall.total_evaluations, 2)
            self.assertEqual(overall.completed_count, 2)
            self.assertEqual(overall.win_count, 1)


    def _make_recent_analysis(self, created_at: datetime) -> None:
        """Move the fixture analysis to ``created_at`` (signal day stays 2024-01-01)."""
        with self.db.get_session() as session:
            row = session.query(AnalysisHistory).filter(AnalysisHistory.code == "600519").one()
            row.created_at = created_at
            session.commit()

    def test_min_age_days_scale_with_window(self) -> None:
        expected = {1: 1, 2: 2, 4: 4, 5: 7, 10: 14, 20: 28}
        for window, age in expected.items():
            self.assertEqual(BacktestService.min_age_days_for_window(window), age, window)

    def test_parse_backtest_min_age_days(self) -> None:
        self.assertIsNone(parse_backtest_min_age_days(None))
        self.assertIsNone(parse_backtest_min_age_days(""))
        self.assertIsNone(parse_backtest_min_age_days(" AUTO "))
        self.assertIsNone(parse_backtest_min_age_days("soon"))
        self.assertEqual(parse_backtest_min_age_days("0"), 0)
        self.assertEqual(parse_backtest_min_age_days("14"), 14)

    def test_short_window_scored_next_day_by_default(self) -> None:
        # Analysed late yesterday: a 1-day window is due today even though less
        # than 24 hours may have passed, while the 3-day primary window is not.
        yesterday = datetime.combine(date.today() - timedelta(days=1), datetime.max.time())
        self._make_recent_analysis(yesterday)
        os.environ["BACKTEST_EXTRA_WINDOWS"] = "1"
        Config._instance = None
        service = BacktestService(self.db)

        with patch.dict(os.environ, {"BACKTEST_MIN_AGE_DAYS": "auto"}):
            Config._instance = None
            stats = service.run_backtest(code="600519", limit=10)

        self.assertEqual(stats["per_window"]["1"]["processed"], 1)
        self.assertEqual(stats["per_window"]["1"]["completed"], 1)
        self.assertEqual(stats["per_window"]["3"]["processed"], 0)

    def test_explicit_min_age_applies_to_every_window(self) -> None:
        self._make_recent_analysis(datetime.now() - timedelta(days=2))
        os.environ["BACKTEST_EXTRA_WINDOWS"] = "1"
        Config._instance = None
        service = BacktestService(self.db)

        with patch.dict(os.environ, {"BACKTEST_MIN_AGE_DAYS": "14"}):
            Config._instance = None
            stats = service.run_backtest(code="600519", limit=10)

        self.assertEqual(stats["processed"], 0)

    def test_unsettled_today_bar_is_ignored_during_session(self) -> None:
        today = date(2024, 1, 4)
        bars = [
            StockDaily(code="AAPL", date=date(2024, 1, 3), close=1.0),
            StockDaily(code="AAPL", date=today, close=2.0),
        ]
        with patch("src.services.backtest_service.get_market_today", return_value=today):
            with patch("src.services.backtest_service.get_market_session", return_value="trading"):
                self.assertEqual([b.date for b in BacktestService._settled_bars("AAPL", bars)], [date(2024, 1, 3)])
            with patch("src.services.backtest_service.get_market_session", return_value="post_market"):
                self.assertEqual(len(BacktestService._settled_bars("AAPL", bars)), 2)

    def test_premarket_analysis_evaluates_on_same_trading_day_open_not_next_day(self) -> None:
        """08:45 ET pre-market signal on day T must enter at day T's 09:30 ET open (not day T+1)."""
        with self.db.get_session() as session:
            # Monday 2024-01-08 settled close = 100.0; Tuesday 2024-01-09 gaps to 106.0 pre-market, opens 106.5, hits 113.0 TP
            session.add_all(
                [
                    StockDaily(code="NVDA", date=date(2024, 1, 8), open=98.0, high=101.0, low=97.5, close=100.0),
                    StockDaily(code="NVDA", date=date(2024, 1, 9), open=106.5, high=113.0, low=105.8, close=111.5),
                    StockDaily(code="NVDA", date=date(2024, 1, 10), open=111.0, high=112.0, low=108.0, close=109.0),
                ]
            )
            session.add(
                AnalysisHistory(
                    query_id="q-premarket",
                    code="NVDA",
                    name="NVIDIA",
                    report_type="simple",
                    sentiment_score=84,
                    operation_advice="买入",
                    trend_prediction="看多",
                    analysis_summary="盘前强催化跳空跟进",
                    raw_result=json.dumps(
                        {
                            "model_used": "gemini/gemini-2.5-flash",
                            "success": True,
                            "parse_mode": "structured",
                            "current_price": 106.0,
                        }
                    ),
                    stop_loss=103.5,
                    take_profit=112.0,
                    created_at=datetime(2024, 1, 9, 8, 45, 0),
                    context_snapshot=json.dumps(
                        {
                            "enhanced_context": {
                                "date": "2024-01-09",
                                "analysis_date": "2024-01-09",
                                "market_session": "pre_market",
                                "before_regular_open": True,
                                "extended_session": {"premarket_price": 106.0},
                            }
                        }
                    ),
                )
            )
            # Same-day post-close analysis (16:30 ET Tuesday) targets Wednesday 2024-01-10 and must coexist
            session.add(
                AnalysisHistory(
                    query_id="q-postmarket",
                    code="NVDA",
                    name="NVIDIA",
                    report_type="simple",
                    sentiment_score=40,
                    operation_advice="减仓",
                    trend_prediction="震荡",
                    analysis_summary="收盘冲高锁利",
                    raw_result=json.dumps(
                        {
                            "model_used": "gemini/gemini-2.5-flash",
                            "success": True,
                            "parse_mode": "structured",
                            "current_price": 111.5,
                        }
                    ),
                    created_at=datetime(2024, 1, 9, 16, 30, 0),
                    context_snapshot=json.dumps(
                        {
                            "enhanced_context": {
                                "date": "2024-01-09",
                                "analysis_date": "2024-01-09",
                                "market_session": "post_market",
                                "before_regular_open": False,
                            }
                        }
                    ),
                )
            )
            session.commit()

        service = BacktestService(self.db)
        with patch("src.services.backtest_service.get_market_session", return_value="post_market"):
            stats = service.run_backtest(code="NVDA", force=False, eval_window_days=1, min_age_days=1, limit=10)

        self.assertEqual(stats["completed"], 2)
        with self.db.get_session() as session:
            rows = (
                session.query(BacktestResult)
                .filter(BacktestResult.code == "NVDA", BacktestResult.eval_window_days == 1)
                .order_by(BacktestResult.analysis_history_id.asc())
                .all()
            )
            self.assertEqual(len(rows), 2)
            pre_res, post_res = rows[0], rows[1]
            self.assertEqual(pre_res.analysis_date, date(2024, 1, 9))
            self.assertAlmostEqual(pre_res.simulated_entry_price, 106.5)
            self.assertTrue(pre_res.hit_take_profit)
            self.assertAlmostEqual(pre_res.simulated_exit_price, 112.0)
            self.assertEqual(pre_res.first_hit_date, date(2024, 1, 9))

            # Post-market Tuesday signal enters on Wednesday 2024-01-10 (open 111.0 -> close 109.0 < 0 -> win for 减仓)
            self.assertEqual(post_res.analysis_date, date(2024, 1, 9))
            self.assertAlmostEqual(post_res.start_price, 111.0)
            self.assertAlmostEqual(post_res.end_close, 109.0)
            self.assertTrue(post_res.direction_correct)

        # Even if BACKTEST_ENTRY_MODE=analysis_close is configured, pre-market signals must NOT time-travel
        # back to Monday's close ($100.0); they still enter at Tuesday's regular open ($106.5)!
        os.environ["BACKTEST_ENTRY_MODE"] = "analysis_close"
        Config._instance = None
        with patch("src.services.backtest_service.get_market_session", return_value="post_market"):
            stats_ac = service.run_backtest(code="NVDA", force=False, eval_window_days=1, min_age_days=1, limit=10)
        self.assertEqual(stats_ac["completed"], 2)
        with self.db.get_session() as session:
            ac_pre = (
                session.query(BacktestResult)
                .filter(
                    BacktestResult.code == "NVDA",
                    BacktestResult.engine_version == f"v1@ac-{EXECUTION_LOGIC_REVISION}",
                )
                .order_by(BacktestResult.analysis_history_id.asc())
                .first()
            )
            self.assertIsNotNone(ac_pre)
            self.assertAlmostEqual(ac_pre.simulated_entry_price, 106.5)

if __name__ == "__main__":
    unittest.main()
