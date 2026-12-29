# -*- coding: utf-8 -*-
"""Tests for the backtest-driven evolution loop."""

import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

for _mod in ("litellm", "json_repair", "markdown2", "newspaper"):
    if _mod not in sys.modules:
        sys.modules[_mod] = MagicMock()

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.analyzer import AnalysisResult
from src.core.backtest_engine import BacktestEngine
from src.core.pipeline import StockAnalysisPipeline
from src.enums import ReportType
from src.services.analysis_calibration_model import SmallCalibrationModel
from src.services.analysis_calibration_service import AnalysisCalibrationService
from src.services.backtest_service import BacktestService
from src.storage import AnalysisHistory, BacktestResult, DatabaseManager


def _learning_engine_version() -> str:
    """与 BacktestService 写入时一致的引擎版本号（学习样本只吃当前版本）。"""
    return BacktestService._effective_engine_version(
        "v1",
        BacktestEngine._normalize_entry_mode("next_open"),
    )


class AnalysisCalibrationServiceTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._temp_dir = tempfile.TemporaryDirectory()
        self._db_path = os.path.join(self._temp_dir.name, "learning_loop.db")
        self._old_env = {
            key: os.environ.get(key)
            for key in ("ENV_FILE", "DATABASE_URL", "DATABASE_PATH")
        }
        os.environ["ENV_FILE"] = os.path.join(self._temp_dir.name, "empty.env")
        os.environ.pop("DATABASE_URL", None)
        os.environ["DATABASE_PATH"] = self._db_path

        from src.config import Config

        Config._instance = None
        DatabaseManager.reset_instance()
        self.db = DatabaseManager.get_instance()
        self.config = SimpleNamespace(
            backtest_enabled=True,
            analysis_learning_min_samples=3,
            analysis_learning_history_limit=100,
            analysis_learning_auto_backtest_limit=50,
            analysis_learning_refresh_interval_minutes=60,
            analysis_learning_model_enabled=True,
            analysis_learning_model_path=os.path.join(self._temp_dir.name, "analysis_calibration_model.json"),
            analysis_learning_model_backend="tree",
            analysis_learning_model_market_split=True,
            analysis_learning_model_scope_min_samples=6,
            analysis_learning_model_retrain_interval_minutes=60,
            analysis_learning_model_train_min_samples=6,
            analysis_learning_model_confidence_threshold=0.55,
            analysis_learning_label_band_pct=2.0,
            backtest_neutral_band_pct=2.0,
            # 这些用例验证"校准生效时"的改写机制：显式开启应用，并给出跑赢原始判断的回测证据。
            # 默认只记录、不生效的行为见 CalibrationRecordOnlyTestCase。
            analysis_calibration_apply_enabled=True,
        )
        self._lift_patch = patch(
            "src.services.analysis_calibration_service.BacktestService.get_summary",
            return_value={"calibration_lift_pct": 5.0, "calibration_sample_count": 40, "completed_count": 40},
        )
        self._lift_patch.start()

    def tearDown(self) -> None:
        self._lift_patch.stop()
        DatabaseManager.reset_instance()
        from src.config import Config

        Config._instance = None
        for key, value in self._old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._temp_dir.cleanup()

    def _insert_learning_record(
        self,
        *,
        query_id: str,
        code: str,
        signal: str,
        direction_correct: bool,
        simulated_return_pct: float,
        stock_return_pct: float,
        model_used: str = "gemini/gemini-2.5-flash",
        market: str = "us",
        sentiment_score: int | None = None,
        change_pct: float | None = None,
        trend_strength: float | None = None,
        signal_score: int | None = None,
        bias_ma5: float | None = None,
        china_exposure_level: str = "",
        analysis_day: date | None = None,
        parse_mode: str = "structured",
    ) -> None:
        advice_map = {
            "buy": "买入",
            "hold": "观望",
            "sell": "减仓/卖出",
        }
        trend_map = {
            "buy": "看多",
            "hold": "震荡",
            "sell": "看空",
        }
        created_at = datetime(2024, 1, 1, 0, 0, 0)
        score_value = sentiment_score if sentiment_score is not None else (
            72 if signal == "buy" else 28 if signal == "sell" else 50
        )
        context_snapshot = self._make_context_snapshot(
            market=market,
            signal=signal,
            change_pct=change_pct,
            trend_strength=trend_strength,
            signal_score=signal_score,
            bias_ma5=bias_ma5,
            china_exposure_level=china_exposure_level,
        )

        with self.db.get_session() as session:
            history = AnalysisHistory(
                query_id=query_id,
                code=code,
                name=code,
                report_type="simple",
                sentiment_score=score_value,
                operation_advice=advice_map[signal],
                trend_prediction=trend_map[signal],
                analysis_summary="test",
                raw_result=json.dumps({
                    "decision_type": signal,
                    "operation_advice": advice_map[signal],
                    "trend_prediction": trend_map[signal],
                    "model_used": model_used,
                    "sentiment_score": score_value,
                    "parse_mode": parse_mode,
                }, ensure_ascii=False),
                context_snapshot=json.dumps(context_snapshot, ensure_ascii=False),
                created_at=created_at,
            )
            session.add(history)
            session.flush()
            session.add(
                BacktestResult(
                    analysis_history_id=history.id,
                    code=code,
                    analysis_date=analysis_day or date(2024, 1, 1),
                    eval_window_days=10,
                    engine_version=_learning_engine_version(),
                    eval_status="completed",
                    evaluated_at=created_at,
                    operation_advice=advice_map[signal],
                    direction_correct=direction_correct,
                    simulated_return_pct=simulated_return_pct,
                    stock_return_pct=stock_return_pct,
                )
            )
            session.commit()

    @staticmethod
    def _make_context_snapshot(
        *,
        market: str,
        signal: str,
        change_pct: float | None = None,
        trend_strength: float | None = None,
        signal_score: int | None = None,
        bias_ma5: float | None = None,
        china_exposure_level: str = "",
    ) -> dict:
        bullish = signal == "buy"
        bearish = signal == "sell"
        return {
            "enhanced_context": {
                "market": market,
                "market_context": {
                    "market": market,
                    "china_exposure": {"level": china_exposure_level} if china_exposure_level else {},
                },
                "realtime": {
                    "change_pct": change_pct if change_pct is not None else (3.6 if bullish else -3.8 if bearish else 0.4),
                    "volume_ratio": 1.4 if bullish else 0.7 if bearish else 1.0,
                    "turnover_rate": 6.0 if bullish else 2.0 if bearish else 3.0,
                },
                "trend_analysis": {
                    "trend_strength": trend_strength if trend_strength is not None else (86 if bullish else 24 if bearish else 50),
                    "signal_score": signal_score if signal_score is not None else (88 if bullish else 22 if bearish else 50),
                    "bias_ma5": bias_ma5 if bias_ma5 is not None else (0.8 if bullish else -0.9 if bearish else 0.0),
                    "bias_ma10": 0.5 if bullish else -0.6 if bearish else 0.0,
                },
                "chip": {
                    "profit_ratio": 78 if bullish else 28 if bearish else 50,
                    "concentration_90": 12 if bullish else 28 if bearish else 18,
                    "concentration_70": 8 if bullish else 20 if bearish else 12,
                },
                "is_index_etf": False,
            }
        }

    def test_calibrate_result_uses_historical_counter_evidence(self) -> None:
        # US market: sell signals have been wrong, buy signals have been right.
        for idx, code in enumerate(("AAPL", "MSFT", "NVDA"), start=1):
            self._insert_learning_record(
                query_id=f"sell-{idx}",
                code=code,
                signal="sell",
                direction_correct=False,
                simulated_return_pct=-6.0,
                stock_return_pct=6.0,
                china_exposure_level="high",
            )
        for idx, code in enumerate(("META", "GOOGL", "AMZN", "TSLA"), start=1):
            self._insert_learning_record(
                query_id=f"buy-{idx}",
                code=code,
                signal="buy",
                direction_correct=True,
                simulated_return_pct=8.0,
                stock_return_pct=8.0,
                china_exposure_level="high",
            )

        service = AnalysisCalibrationService(db_manager=self.db, config=self.config)
        result = AnalysisResult(
            code="AAPL",
            name="Apple Inc.",
            sentiment_score=38,
            trend_prediction="看空",
            operation_advice="减仓/卖出",
            decision_type="sell",
            analysis_summary="原始分析认为短线应减仓。",
            success=True,
            model_used="gemini/gemini-2.5-flash",
        )

        calibrated = service.calibrate_result(result)

        self.assertEqual(calibrated.decision_type, "buy")
        self.assertIn("回测校准", calibrated.analysis_summary)
        self.assertIsInstance(calibrated.calibration_info, dict)
        self.assertTrue(calibrated.calibration_info.get("applied"))
        self.assertEqual(calibrated.calibration_info.get("source_scope"), "市场+模型")
        self.assertGreaterEqual(calibrated.sentiment_score, 60)

    def test_learning_rows_exclude_old_engine_versions(self) -> None:
        """旧引擎版本的回测样本不能进入学习集，否则新旧口径互相矛盾。"""
        current_code = "AAPL"
        stale_code = "TSLA"
        self._insert_learning_record(
            query_id="q-current",
            code=current_code,
            signal="buy",
            direction_correct=True,
            simulated_return_pct=3.0,
            stock_return_pct=3.0,
        )
        self._insert_learning_record(
            query_id="q-stale",
            code=stale_code,
            signal="buy",
            direction_correct=False,
            simulated_return_pct=-4.0,
            stock_return_pct=-4.0,
        )

        # 把其中一条改写成旧口径版本号
        with self.db.get_session() as session:
            stale = (
                session.query(BacktestResult)
                .filter(BacktestResult.code == stale_code)
                .one()
            )
            stale.engine_version = "v1"
            session.commit()

        service = AnalysisCalibrationService(db_manager=self.db, config=self.config)
        rows = service._load_learning_rows()

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["code"], current_code)

    def test_learning_rows_exclude_placeholder_analyses(self) -> None:
        """LLM 未参与时落库的「持有/震荡/50」占位结果不能进入学习集。"""
        self._insert_learning_record(
            query_id="q-real",
            code="AAPL",
            signal="buy",
            direction_correct=True,
            simulated_return_pct=3.0,
            stock_return_pct=3.0,
            model_used="gemini/gemini-2.5-flash",
        )
        self._insert_learning_record(
            query_id="q-stub",
            code="TSLA",
            signal="hold",
            direction_correct=True,
            simulated_return_pct=0.0,
            stock_return_pct=0.0,
            model_used="",
        )

        service = AnalysisCalibrationService(db_manager=self.db, config=self.config)
        rows = service._load_learning_rows()

        self.assertEqual([row["code"] for row in rows], ["AAPL"])

    def _seed_training_timeline(
        self, *, days: int = 60, start: date | None = None, raw_signal: str | None = None
    ) -> None:
        """按日铺一条可训练时间线：特征与标签强相关，且日期跨度足够留出隔离期。

        ``raw_signal`` 固定原始信号（如全为 hold），用于构造"原始信号没有信息、特征有信息"的场景。
        """
        base = start or date(2024, 1, 1)
        for index in range(days):
            bullish = index % 2 == 0
            self._insert_learning_record(
                query_id=f"seed-{index}",
                code=f"SYM{index:02d}",
                signal=raw_signal or ("buy" if bullish else "sell"),
                direction_correct=True,
                simulated_return_pct=6.0 if bullish else 0.0,
                stock_return_pct=6.0 if bullish else -6.0,
                change_pct=4.0 if bullish else -4.0,
                trend_strength=90 if bullish else 20,
                signal_score=92 if bullish else 18,
                bias_ma5=1.1 if bullish else -1.2,
                china_exposure_level="high" if bullish else "low",
                analysis_day=base + timedelta(days=index),
            )

    def test_learning_labels_use_net_absolute_return_independent_of_cohort(self) -> None:
        """动作标签只看本股扣费后的绝对收益：同组加入其他股票不能改变它的标签。"""
        service = AnalysisCalibrationService(db_manager=self.db, config=self.config)

        def labels(returns):
            rows = [
                dict(code=c, market="us", analysis_date="2025-03-05", signal="hold", window_days=10, stock_return_pct=v)
                for c, v in zip(("AAA", "BBB", "CCC"), returns)
            ]
            return [sample["label"] for sample in service._build_training_samples(rows)]

        # 决策复核反例：旧口径在同组 ≥3 只时减中位数，-3% 会从 sell 变成 buy
        self.assertEqual(labels([-3, -8]), ["sell", "sell"])
        self.assertEqual(labels([-3, -8, -9]), ["sell", "sell", "sell"])
        self.assertEqual(labels([3, 8]), ["buy", "buy"])
        self.assertEqual(labels([3, 8, 9]), ["buy", "buy", "buy"])

    def test_learning_label_deducts_round_trip_cost_and_keeps_relative_separately(self) -> None:
        self.config.backtest_commission_bps = 5.0
        self.config.backtest_slippage_bps = 10.0  # 往返 0.30%
        service = AnalysisCalibrationService(db_manager=self.db, config=self.config)
        rows = [
            dict(code="AAA", market="us", analysis_date="2025-03-05", signal="hold", window_days=10,
                 stock_return_pct=2.2, excess_return_pct=-3.0, mae_pct=-4.0),
            dict(code="BBB", market="us", analysis_date="2025-03-05", signal="hold", window_days=10,
                 stock_return_pct=2.4, excess_return_pct=None),
        ]
        samples = service._build_training_samples(rows)
        # 2.2% - 0.3% = 1.9% < 2% 带宽 → hold；2.4% - 0.3% = 2.1% → buy
        self.assertEqual([s["label"] for s in samples], ["hold", "buy"])
        self.assertEqual([s["label_relative"] for s in samples], ["underperform", "unknown"])
        self.assertEqual(samples[0]["mae_pct"], -4.0)
        self.assertAlmostEqual(samples[0]["net_return_pct"], 1.9)

    def test_learning_rows_use_one_horizon_regardless_of_settle_order(self) -> None:
        """同一条分析：10 日上涨先结算、1 日下跌后结算，标签仍取主期限（10 日）。"""
        self._insert_learning_record(
            query_id="horizon-1",
            code="AAPL",
            signal="buy",
            direction_correct=True,
            simulated_return_pct=6.0,
            stock_return_pct=6.0,
        )
        with self.db.get_session() as session:
            row = session.query(BacktestResult).one()
            session.add(
                BacktestResult(
                    analysis_history_id=row.analysis_history_id,
                    code=row.code,
                    analysis_date=row.analysis_date,
                    eval_window_days=1,
                    engine_version=row.engine_version,
                    eval_status="completed",
                    evaluated_at=datetime(2030, 1, 1),
                    operation_advice=row.operation_advice,
                    direction_correct=False,
                    stock_return_pct=-8.0,
                )
            )
            session.commit()
        service = AnalysisCalibrationService(db_manager=self.db, config=self.config)
        rows = service._load_learning_rows()
        self.assertEqual([(r["window_days"], r["stock_return_pct"]) for r in rows], [(10, 6.0)])

    def test_learning_rows_dedupe_same_signal_day(self) -> None:
        """同一股票同一天分析两次，收益相同，只能算一条样本。"""
        for index in range(2):
            self._insert_learning_record(
                query_id=f"q-dup-{index}",
                code="AAPL",
                signal="buy",
                direction_correct=True,
                simulated_return_pct=3.0,
                stock_return_pct=3.0,
            )

        service = AnalysisCalibrationService(db_manager=self.db, config=self.config)
        rows = service._load_learning_rows()

        self.assertEqual(len(rows), 1)

    def test_learning_rows_exclude_degraded_text_parses(self) -> None:
        """JSON 解析失败时按关键词猜的方向，不能当成模型判断去训练。"""
        self._insert_learning_record(
            query_id="q-structured",
            code="AAPL",
            signal="buy",
            direction_correct=True,
            simulated_return_pct=3.0,
            stock_return_pct=3.0,
        )
        self._insert_learning_record(
            query_id="q-degraded",
            code="TSLA",
            signal="sell",
            direction_correct=False,
            simulated_return_pct=-3.0,
            stock_return_pct=-3.0,
            parse_mode="text_fallback",
        )

        service = AnalysisCalibrationService(db_manager=self.db, config=self.config)
        rows = service._load_learning_rows()

        self.assertEqual([row["code"] for row in rows], ["AAPL"])

    def test_calibration_does_not_promote_hold_from_market_drift(self) -> None:
        """牛市里 buy 的高准确率只是市场漂移，不能据此把观望改成买入。"""
        self.config.analysis_learning_model_enabled = False
        service = AnalysisCalibrationService(db_manager=self.db, config=self.config)

        rows = []
        # 20 个样本里 18 个上涨：buy 全对，但基准率也是 90%
        for index in range(14):
            rows.append(
                {
                    "signal": "buy",
                    "direction_correct": True,
                    "simulated_return_pct": 5.0,
                    "stock_return_pct": 5.0,
                }
            )
        for index in range(4):
            rows.append(
                {
                    "signal": "hold",
                    "direction_correct": False,
                    "simulated_return_pct": 0.0,
                    "stock_return_pct": 5.0,
                }
            )
        for index in range(2):
            rows.append(
                {
                    "signal": "hold",
                    "direction_correct": True,
                    "simulated_return_pct": 0.0,
                    "stock_return_pct": -5.0,
                }
            )

        decision = service._decide_adjustment(
            rows=rows,
            current_signal="hold",
            threshold=14,
            score=50,
        )

        self.assertIsNone(decision)

    def test_calibration_promotes_hold_when_edge_beats_base_rate(self) -> None:
        self.config.analysis_learning_model_enabled = False
        service = AnalysisCalibrationService(db_manager=self.db, config=self.config)

        rows = []
        for index in range(16):
            rows.append(
                {
                    "signal": "buy",
                    "direction_correct": True,
                    "simulated_return_pct": 5.0,
                    "stock_return_pct": 5.0,
                }
            )
        for index in range(14):
            rows.append(
                {
                    "signal": "hold",
                    "direction_correct": True,
                    "simulated_return_pct": 0.0,
                    "stock_return_pct": -3.0,
                }
            )

        decision = service._decide_adjustment(
            rows=rows,
            current_signal="hold",
            threshold=14,
            score=50,
        )

        self.assertIsNotNone(decision)
        self.assertEqual(decision["suggested_signal"], "buy")

    def test_calibration_ignores_edge_that_only_exists_in_old_samples(self) -> None:
        """近期已经不再成立的历史优势，不能拿来强化当前信号。"""
        self.config.analysis_learning_model_enabled = False
        service = AnalysisCalibrationService(db_manager=self.db, config=self.config)

        rows = []
        day = date(2024, 1, 1)
        # 旧样本：buy 全部正确，强势优势明显
        for index in range(14):
            rows.append(
                {
                    "signal": "buy",
                    "direction_correct": True,
                    "simulated_return_pct": 5.0,
                    "stock_return_pct": 5.0,
                    "analysis_date": (day + timedelta(days=index)).isoformat(),
                }
            )
        # 基准样本：下跌
        for index in range(14):
            rows.append(
                {
                    "signal": "hold",
                    "direction_correct": True,
                    "simulated_return_pct": 0.0,
                    "stock_return_pct": -5.0,
                    "analysis_date": (day + timedelta(days=index)).isoformat(),
                }
            )
        # 近期样本：buy 一半对一半错，优势消失
        for index in range(12):
            won = index % 2 == 0
            rows.append(
                {
                    "signal": "buy",
                    "direction_correct": won,
                    "simulated_return_pct": 5.0 if won else -5.0,
                    "stock_return_pct": 5.0 if won else -5.0,
                    "analysis_date": (day + timedelta(days=30 + index)).isoformat(),
                }
            )

        decision = service._decide_adjustment(
            rows=rows,
            current_signal="buy",
            threshold=20,
            score=65,
        )

        self.assertFalse(decision["applied"])

    def test_calibration_stores_pre_calibration_signal_for_training(self) -> None:
        """校准信息要保留校准前的分数/趋势，学习环节才能用原始判断训练。"""
        for idx, code in enumerate(("AAPL", "MSFT", "NVDA"), start=1):
            self._insert_learning_record(
                query_id=f"bad-sell-{idx}",
                code=code,
                signal="sell",
                direction_correct=False,
                simulated_return_pct=-6.0,
                stock_return_pct=6.0,
            )
        for idx, code in enumerate(("META", "GOOGL", "AMZN", "TSLA"), start=1):
            self._insert_learning_record(
                query_id=f"good-buy-{idx}",
                code=code,
                signal="buy",
                direction_correct=True,
                simulated_return_pct=8.0,
                stock_return_pct=8.0,
            )

        service = AnalysisCalibrationService(db_manager=self.db, config=self.config)
        result = AnalysisResult(
            code="AAPL",
            name="Apple Inc.",
            sentiment_score=38,
            trend_prediction="看空",
            operation_advice="减仓/卖出",
            decision_type="sell",
            analysis_summary="原始判断偏空。",
            success=True,
            model_used="gemini/gemini-2.5-flash",
        )

        calibrated = service.calibrate_result(result)
        info = calibrated.calibration_info or {}

        self.assertEqual(info.get("current_signal"), "sell")
        self.assertEqual(info.get("original_score"), 38)
        self.assertEqual(info.get("original_trend"), "看空")
        # 结论可以被校准，但原始判断必须保留
        self.assertEqual(calibrated.decision_type, "buy")

    def test_training_features_use_raw_signal_not_calibrated_signal(self) -> None:
        service = AnalysisCalibrationService(db_manager=self.db, config=self.config)
        rows = [
            {
                "code": "AAPL",
                "market": "us",
                "model_used": "gemini/gemini-2.5-flash",
                "signal": "buy",
                "raw_signal": "sell",
                "sentiment_score": 75,
                "raw_score": 30,
                "trend_prediction": "看多",
                "raw_trend": "看空",
                "direction_correct": True,
                "simulated_return_pct": 5.0,
                "stock_return_pct": 5.0,
                "analysis_date": "2024-01-02",
                "window_days": 10,
                "context_payload": {},
            }
        ]

        samples = service._build_training_samples(rows)

        self.assertEqual(len(samples), 1)
        self.assertEqual(samples[0]["features"]["current_signal_bias"], -1.0)
        self.assertAlmostEqual(samples[0]["features"]["score_norm"], 0.30, places=2)

    def test_calibration_pauses_itself_when_lift_is_negative(self) -> None:
        """历史回测显示校准不如原始判断时，自动停止纠偏。"""
        service = AnalysisCalibrationService(db_manager=self.db, config=self.config)
        result = AnalysisResult(
            code="AAPL",
            name="Apple Inc.",
            sentiment_score=62,
            trend_prediction="看多",
            operation_advice="买入",
            decision_type="buy",
            analysis_summary="原始分析偏多。",
            success=True,
            model_used="gemini/gemini-2.5-flash",
        )

        with patch(
            "src.services.analysis_calibration_service.BacktestService.get_summary",
            return_value={
                "direction_accuracy_pct": 48.0,
                "raw_direction_accuracy_pct": 55.0,
                "calibration_lift_pct": -7.0,
                "calibration_sample_count": 40,
                "completed_count": 40,
            },
        ):
            calibrated = service.calibrate_result(result)

        self.assertFalse(calibrated.calibration_info.get("applied"))
        self.assertIn("暂停", calibrated.calibration_info.get("reason", ""))
        self.assertEqual(calibrated.decision_type, "buy")
        self.assertEqual(calibrated.sentiment_score, 62)

    def test_maybe_refresh_backtests_respects_cooldown(self) -> None:
        service = AnalysisCalibrationService(db_manager=self.db, config=self.config, time_fn=lambda: 1000.0)
        with patch("src.services.analysis_calibration_service.BacktestService.run_backtest", return_value={"processed": 0, "saved": 0, "completed": 0, "insufficient": 0, "errors": 0}) as mock_run:
            service.maybe_refresh_backtests()
            service.maybe_refresh_backtests()
        self.assertEqual(mock_run.call_count, 1)

    def test_learning_model_trains_tree_backend_and_calibrates_hold_to_buy(self) -> None:
        self.config.analysis_learning_min_samples = 10
        self.config.analysis_learning_model_train_min_samples = 6
        self.config.analysis_learning_model_scope_min_samples = 6

        # 按日铺 90 天：70% 训练、按训练标签实际结束交易日隔离（10 日窗口约 15 个自然日）、其余做验证集
        # 原始信号全为 hold（没有方向信息），模型才可能在验证集上跑赢"不校准"的原始信号
        self._seed_training_timeline(days=90, raw_signal="hold")

        service = AnalysisCalibrationService(db_manager=self.db, config=self.config)
        train_stats = service.maybe_refresh_model()
        self.assertTrue(train_stats.get("success"))
        self.assertTrue(os.path.exists(self.config.analysis_learning_model_path))
        self.assertEqual(train_stats.get("backend"), "hist_gradient_boosting")
        self.assertIn("us", train_stats.get("scopes", []))

        result = AnalysisResult(
            code="AAPL",
            name="Apple Inc.",
            sentiment_score=54,
            trend_prediction="震荡",
            operation_advice="观望",
            decision_type="hold",
            analysis_summary="原始分析偏中性。",
            success=True,
            model_used="gemini/gemini-2.5-flash",
        )
        calibrated = service.calibrate_result(
            result,
            context_snapshot=self._make_context_snapshot(
                market="us",
                signal="buy",
                change_pct=4.5,
                trend_strength=94,
                signal_score=95,
                bias_ma5=1.2,
                china_exposure_level="high",
            ),
        )

        self.assertEqual(calibrated.decision_type, "buy")
        self.assertEqual(calibrated.operation_advice, "买入")
        self.assertIsInstance(calibrated.calibration_info, dict)
        self.assertIn("model_prediction", calibrated.calibration_info)
        # 原始信号无信息时启发式没有可用分组，单独由学习模型给出（"学习校准模型"），否则为"xx+学习模型"
        self.assertRegex(calibrated.calibration_info.get("source_scope"), "学习(校准)?模型")
        self.assertEqual(calibrated.calibration_info["model_prediction"].get("engine"), "hist_gradient_boosting")
        self.assertEqual(calibrated.calibration_info["model_prediction"].get("scope"), "us")

    def test_split_purges_by_label_end_trading_day(self) -> None:
        """5 日标签：3/7 盘后信号用到 3/14 行情，验证集不能从 3/13 开始。"""
        days = [date(2025, 3, d) for d in (3, 4, 5, 6, 7, 10, 11, 12, 13, 14, 17, 18, 19, 20, 21, 24, 25, 26)]
        samples = [{"analysis_date": d.isoformat(), "window_days": 5, "market": "us"} for d in days]
        train, valid = SmallCalibrationModel._split_by_date(samples, train_ratio=0.3)
        self.assertEqual(train[-1]["analysis_date"], "2025-03-07")
        self.assertTrue(valid)
        # 最后一条训练标签覆盖 3/10–3/14（再留 1 个交易日给盘后信号），首个验证决策须晚于 3/17
        self.assertGreater(valid[0]["analysis_date"], "2025-03-17")

    def test_split_uses_recorded_label_end_when_stock_missed_bars(self) -> None:
        """个股缺 3/10、3/11 两根：3/7 的 5 日标签实际止于 3/18，验证集必须晚于 3/18。"""
        import pandas as pd

        sessions = [d.date() for d in pd.bdate_range("2025-03-03", periods=20)]
        samples = [{"analysis_date": d.isoformat(), "window_days": 5, "market": "us"} for d in sessions]
        samples[4]["label_end_date"] = "2025-03-18"
        train, valid = SmallCalibrationModel._split_by_date(samples, train_ratio=0.25)
        self.assertEqual(train[-1]["analysis_date"], "2025-03-07")
        self.assertTrue(valid)
        self.assertGreater(valid[0]["analysis_date"], "2025-03-18")

    def test_backtest_window_end_reaches_training_samples(self) -> None:
        self._insert_learning_record(
            query_id="end-1", code="AAPL", signal="buy", direction_correct=True,
            simulated_return_pct=6.0, stock_return_pct=6.0,
        )
        with self.db.get_session() as session:
            row = session.query(BacktestResult).one()
            row.window_end_date = date(2024, 1, 18)
            session.commit()
        service = AnalysisCalibrationService(db_manager=self.db, config=self.config)
        samples = service._build_training_samples(service._load_learning_rows())
        self.assertEqual(samples[0]["label_end_date"], "2024-01-18")

    def test_model_from_other_engine_revision_is_archived_not_used(self) -> None:
        self.config.analysis_learning_min_samples = 10
        self.config.analysis_learning_model_train_min_samples = 6
        self.config.analysis_learning_model_scope_min_samples = 6
        self._seed_training_timeline(days=90)
        service = AnalysisCalibrationService(db_manager=self.db, config=self.config)
        self.assertTrue(service.maybe_refresh_model().get("success"))
        reloaded = AnalysisCalibrationService(db_manager=self.db, config=self.config)
        self.assertIsNotNone(reloaded._small_model)

        payload = json.loads(open(self.config.analysis_learning_model_path, encoding="utf-8").read())
        payload["provenance"] = {"engine_version": "v1@no-x3", "label_window_days": 10}
        with open(self.config.analysis_learning_model_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        stale = AnalysisCalibrationService(db_manager=self.db, config=self.config)
        self.assertIsNone(stale._small_model)
        self.assertFalse(os.path.exists(self.config.analysis_learning_model_path))
        archived = [name for name in os.listdir(self._temp_dir.name) if ".stale-" in name]
        self.assertEqual(len(archived), 1)

    def test_no_model_without_a_clean_validation_set(self) -> None:
        """没有日期信息 / 无法切出隔离验证集时不出模型，而不是硬训练。"""
        samples = []
        for idx in range(18):
            samples.append(
                {
                    "features": {"score_norm": 0.85, "current_signal_bias": 1.0, "change_pct_norm": 0.4},
                    "label": "buy",
                    "market": "us",
                }
            )
        for idx in range(2):
            samples.append(
                {
                    "features": {"score_norm": 0.18, "current_signal_bias": -1.0, "change_pct_norm": -0.5},
                    "label": "sell",
                    "market": "us",
                }
            )

        model = SmallCalibrationModel.fit(
            samples,
            preferred_backend="tree",
            market_split=True,
            min_scope_samples=12,
        )

        # 样本没有 analysis_date，无法按日期切分并留出隔离期 → 不出模型
        self.assertIsNone(model)

    def test_single_class_training_side_yields_no_model(self) -> None:
        samples = []
        for idx, day in enumerate(
            (date(2024, 1, 1) + timedelta(days=i)).isoformat() for i in range(40)
        ):
            samples.append(
                {
                    "features": {"score_norm": 0.85, "current_signal_bias": 1.0},
                    "label": "buy",
                    "market": "us",
                    "analysis_date": day,
                    "window_days": 10,
                }
            )

        model = SmallCalibrationModel.fit(
            samples,
            preferred_backend="tree",
            market_split=True,
            min_scope_samples=12,
        )

        self.assertIsNone(model)

    def test_calibration_hold_downgrade_keeps_bullish_hold_bias(self) -> None:
        self.config.analysis_learning_model_enabled = False

        for idx, code in enumerate(("AAPL", "MSFT", "NVDA"), start=1):
            self._insert_learning_record(
                query_id=f"weak-buy-{idx}",
                code=code,
                signal="buy",
                direction_correct=False,
                simulated_return_pct=-5.0,
                stock_return_pct=-5.0,
                market="us",
            )

        service = AnalysisCalibrationService(db_manager=self.db, config=self.config)
        result = AnalysisResult(
            code="AAPL",
            name="Apple Inc.",
            sentiment_score=67,
            trend_prediction="看多",
            operation_advice="买入",
            decision_type="buy",
            analysis_summary="原始分析偏多。",
            success=True,
            model_used="gemini/gemini-2.5-flash",
        )

        calibrated = service.calibrate_result(result)

        self.assertEqual(calibrated.decision_type, "hold")
        self.assertEqual(calibrated.operation_advice, "持有")
        self.assertEqual(calibrated.trend_prediction, "震荡偏多")
        self.assertTrue(52 <= calibrated.sentiment_score <= 59)

    def _calibrate_buy_to_hold(self) -> AnalysisResult:
        from src.services.analysis_calibration_service import CalibrationProfile

        service = AnalysisCalibrationService(db_manager=self.db, config=self.config)
        result = AnalysisResult(
            code="AAPL",
            name="Apple Inc.",
            sentiment_score=82,
            trend_prediction="看多",
            operation_advice="买入",
            decision_type="buy",
            analysis_summary="立即买入，放量突破。",
            success=True,
            model_used="gemini/gemini-2.5-flash",
            buy_reason="放量突破，立即买入",
            dashboard={
                "core_conclusion": {
                    "one_sentence": "立即买入",
                    "time_sensitivity": "立即行动",
                    "position_advice": {"no_position": "立即买入", "has_position": "加仓"},
                },
                "battle_plan": {
                    "sniper_points": {"ideal_buy": 100, "stop_loss": 95},
                    "intraday_watch": {"playbook_mode": "pullback_or_breakout", "breakout_buy": 101},
                    "trade_plan": {
                        "buy_trigger": "现在立即买入全部仓位",
                        "sell_trigger": "跌破 95 止损",
                        "invalidation": "跌破 93 逻辑失效",
                    },
                    "position_strategy": {
                        "suggested_position": "满仓",
                        "entry_plan": "立即买入全部仓位",
                        "risk_control": "跌破 95 止损",
                    },
                },
            },
        )
        profile = CalibrationProfile(
            enabled=True,
            applied=True,
            current_signal="buy",
            suggested_signal="hold",
            score_adjustment=-12,
        )
        with patch.object(service, "_build_profile", return_value=profile), \
             patch.object(service, "_calibration_is_helping", return_value=True):
            return service.calibrate_result(result, {"position_context": {"status": "flat", "has_position": False}})

    def test_direction_change_rewrites_action_texts_and_keeps_original_as_reference(self) -> None:
        calibrated = self._calibrate_buy_to_hold()

        self.assertEqual(calibrated.decision_type, "hold")
        self.assertEqual(calibrated.operation_advice, "观望")
        core = calibrated.dashboard["core_conclusion"]
        self.assertNotIn("立即买入", core["one_sentence"])
        self.assertTrue(core["one_sentence"].startswith("回测校准：原判断买入"))
        self.assertNotIn("立即买入", str(core["position_advice"]))
        self.assertNotEqual(core["time_sensitivity"], "立即行动")
        # 盯盘模式跟随校准方向；点位不动
        watch = calibrated.dashboard["battle_plan"]["intraday_watch"]
        self.assertEqual(watch["playbook_mode"], "wait_watch")
        self.assertEqual(watch["breakout_buy"], 101)
        # 原始观点只在明确标注的对照区
        original = calibrated.dashboard["learning_calibration"]["original_view"]
        self.assertEqual(original["decision_type"], "buy")
        self.assertEqual(original["one_sentence"], "立即买入")
        self.assertEqual(original["position_advice"]["no_position"], "立即买入")
        self.assertEqual(original["playbook_mode"], "pullback_or_breakout")
        self.assertTrue(calibrated.analysis_summary.startswith("回测校准"))
        self.assertIn("校准前原始分析：立即买入", calibrated.analysis_summary)

    def test_direction_change_invalidates_buy_instructions_in_detailed_reports(self) -> None:
        from src.core.trade_plan import render_trade_plan_lines
        from src.notification import NotificationService

        calibrated = self._calibrate_buy_to_hold()
        plan_text = "\n".join(render_trade_plan_lines(calibrated.dashboard))
        self.assertNotIn("立即买入", plan_text)
        self.assertIn("原买入计划已失效", plan_text)
        self.assertIn("跌破 95 止损", plan_text)  # 持仓者的卖出条件保留

        notifier = NotificationService.__new__(NotificationService)
        notifier._report_summary_only = False
        with patch("src.notification.get_config", return_value=SimpleNamespace(report_renderer_enabled=False)):
            single = notifier.generate_single_stock_report(calibrated)
            dashboard_report = notifier.generate_dashboard_report([calibrated])
        for text in (single, dashboard_report):
            self.assertNotIn("立即买入全部仓位", text)
            self.assertNotIn("满仓", text)
        self.assertNotIn("立即买入", calibrated.buy_reason)

        original = calibrated.dashboard["learning_calibration"]["original_view"]
        self.assertEqual(original["trade_plan"]["buy_trigger"], "现在立即买入全部仓位")
        self.assertEqual(original["position_strategy"]["suggested_position"], "满仓")
        self.assertEqual(original["buy_reason"], "放量突破，立即买入")

    def test_direction_change_report_and_reload_stay_consistent(self) -> None:
        from src.analyzer import normalize_analysis_result_signals
        from src.notification import NotificationService

        calibrated = self._calibrate_buy_to_hold()

        notifier = NotificationService.__new__(NotificationService)
        with patch("src.notification.get_config", return_value=SimpleNamespace(report_renderer_enabled=False)):
            brief = notifier.generate_brief_report([calibrated])
        stock_line = next(line for line in brief.splitlines() if "(AAPL)" in line)
        self.assertIn("观望", stock_line)
        self.assertNotIn("立即买入", stock_line)

        # 历史重载（history_service._rebuild_analysis_result 同款）：不应把文本改回或改出矛盾
        payload = calibrated.to_dict()
        reloaded = normalize_analysis_result_signals(
            AnalysisResult(
                code=payload["code"],
                name=payload["name"],
                sentiment_score=payload["sentiment_score"],
                trend_prediction=payload["trend_prediction"],
                operation_advice=payload["operation_advice"],
                decision_type=payload["decision_type"],
                dashboard=json.loads(json.dumps(payload["dashboard"], ensure_ascii=False)),
                analysis_summary=payload["analysis_summary"],
            )
        )
        self.assertEqual(reloaded.decision_type, "hold")
        self.assertEqual(
            reloaded.dashboard["core_conclusion"]["one_sentence"],
            calibrated.dashboard["core_conclusion"]["one_sentence"],
        )
        self.assertEqual(
            reloaded.dashboard["core_conclusion"]["position_advice"],
            calibrated.dashboard["core_conclusion"]["position_advice"],
        )

    def test_same_direction_calibration_keeps_model_texts(self) -> None:
        from src.services.analysis_calibration_service import CalibrationProfile

        service = AnalysisCalibrationService(db_manager=self.db, config=self.config)
        result = AnalysisResult(
            code="AAPL",
            name="Apple Inc.",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="买入",
            decision_type="buy",
            analysis_summary="趋势向上。",
            success=True,
            model_used="gemini/gemini-2.5-flash",
            dashboard={"core_conclusion": {"one_sentence": "回踩分批买入"}},
        )
        profile = CalibrationProfile(
            enabled=True, applied=True, current_signal="buy", suggested_signal="buy", score_adjustment=3
        )
        with patch.object(service, "_build_profile", return_value=profile), \
             patch.object(service, "_calibration_is_helping", return_value=True):
            calibrated = service.calibrate_result(result)
        self.assertEqual(calibrated.dashboard["core_conclusion"]["one_sentence"], "回踩分批买入")
        self.assertNotIn("original_view", calibrated.dashboard["learning_calibration"])
        self.assertTrue(calibrated.analysis_summary.startswith("趋势向上。"))

    def test_strategy_profile_conflict_does_not_short_circuit_ml(self) -> None:
        service = AnalysisCalibrationService(db_manager=self.db, config=self.config)

        class FakePrediction:
            predicted_signal = "sell"
            confidence = 0.9
            sample_count = 80
            # 分市场子模型也必须有自己的样本外证据（≥6 条验证、跑赢多数类基准）才参与校准
            validation_accuracy = 0.7
            validation_count = 10
            baseline_accuracy = 0.5
            engine = "hist_gradient_boosting"
            scope = "us"
            validation_metrics = None

            def to_dict(self) -> dict:
                return {
                    "predicted_signal": self.predicted_signal,
                    "confidence": self.confidence,
                    "probabilities": {"sell": self.confidence, "buy": 0.1},
                    "sample_count": self.sample_count,
                    "engine": self.engine,
                    "scope": self.scope,
                }

        class FakeModel:
            validation_accuracy = 0.70
            validation_count = 20
            baseline_accuracy = 0.50

            def predict(self, features, *, scope_hint=None):
                return FakePrediction()

        service._small_model = FakeModel()

        with patch(
            "src.services.analysis_calibration_service.BacktestService.get_strategy_summary",
            return_value={
                "strategy_id": "bull_trend",
                "source_scope": "strategy",
                "is_fallback": False,
                "total_evaluations": 30,
                "win_rate": 0.8,
                "direction_accuracy": 0.8,
                "avg_return": 0.05,
            },
        ):
            profile = service._build_profile(
                stock_code="AAPL",
                current_signal="buy",
                model_used="gemini/gemini-2.5-flash",
                score=62,
                trend_prediction="看多",
                context_snapshot=self._make_context_snapshot(market="us", signal="buy"),
                strategy_id="bull_trend",
            )

        self.assertTrue(profile.applied)
        self.assertEqual(profile.suggested_signal, "hold")
        self.assertEqual(profile.source_scope, "策略+学习模型")
        self.assertIsNotNone(profile.model_prediction)

    def test_strategy_fallback_summary_does_not_short_circuit_heuristic_profile(self) -> None:
        self.config.analysis_learning_model_enabled = False
        service = AnalysisCalibrationService(db_manager=self.db, config=self.config)
        rows = [
            {
                "code": code,
                "market": "us",
                "model_used": "gemini/gemini-2.5-flash",
                "signal": "buy",
                "direction_correct": False,
                "simulated_return_pct": -5.0,
                "stock_return_pct": -5.0,
                "evaluated_at_ts": idx,
                "context_payload": {},
            }
            for idx, code in enumerate(("AAPL", "MSFT", "NVDA"), start=1)
        ]

        with patch(
            "src.services.analysis_calibration_service.BacktestService.get_strategy_summary",
            return_value={
                "strategy_id": "new_strategy",
                "source_scope": "overall",
                "is_fallback": True,
                "total_evaluations": 50,
                "win_rate": 0.9,
                "direction_accuracy": 0.9,
                "avg_return": 0.1,
            },
        ), patch.object(service, "_load_learning_rows", return_value=rows):
            profile = service._build_profile(
                stock_code="AAPL",
                current_signal="buy",
                model_used="gemini/gemini-2.5-flash",
                score=62,
                trend_prediction="看多",
                context_snapshot=self._make_context_snapshot(market="us", signal="buy"),
                strategy_id="new_strategy",
            )

        self.assertTrue(profile.applied)
        self.assertEqual(profile.suggested_signal, "hold")
        self.assertEqual(profile.source_scope, "市场+模型")
        self.assertIsNone(profile.strategy_id)


class PipelineLearningLoopTestCase(unittest.TestCase):
    @patch("src.core.pipeline.get_market_today", return_value=date(2026, 3, 24))
    @patch("src.core.pipeline.get_market_for_stock", return_value="us")
    def test_pipeline_calls_refresh_and_calibration_on_standard_path(
        self, _mock_market, _mock_market_today
    ) -> None:
        with patch("src.core.pipeline.get_config") as mock_config, \
             patch("src.core.pipeline.get_db"), \
             patch("src.core.pipeline.DataFetcherManager"), \
             patch("src.core.pipeline.GeminiAnalyzer"), \
             patch("src.core.pipeline.NotificationService"), \
             patch("src.core.pipeline.SearchService"):

            mock_cfg = MagicMock()
            mock_cfg.max_workers = 1
            mock_cfg.agent_mode = False
            mock_cfg.agent_skills = []
            mock_cfg.bocha_api_keys = []
            mock_cfg.tavily_api_keys = []
            mock_cfg.brave_api_keys = []
            mock_cfg.serpapi_keys = []
            mock_cfg.minimax_api_keys = []
            mock_cfg.news_max_age_days = 3
            mock_cfg.enable_realtime_quote = False
            mock_cfg.enable_chip_distribution = False
            mock_cfg.realtime_source_priority = []
            mock_cfg.save_context_snapshot = False
            mock_cfg.backtest_enabled = True
            mock_config.return_value = mock_cfg

            pipeline = StockAnalysisPipeline(config=mock_cfg)
            pipeline.calibration_service = MagicMock()
            pipeline.calibration_service.enabled = True
            pipeline.calibration_service.refresh_interval_seconds = 0
            pipeline.calibration_service._last_refresh_ts = 0.0
            pipeline.calibration_service.maybe_refresh_model = MagicMock()

            pipeline.fetcher_manager.get_stock_name.return_value = "Apple Inc."
            pipeline.fetcher_manager.get_realtime_quote.return_value = None
            pipeline.fetcher_manager.get_chip_distribution.return_value = None
            pipeline.fetcher_manager.get_fundamental_context.return_value = {"source_chain": [], "coverage": {}}
            pipeline.search_service.can_run_comprehensive_intel.return_value = False
            pipeline.search_service.build_market_intel_summary.return_value = {"market": "us", "market_label": "美股"}
            pipeline.db.get_data_range.return_value = []
            pipeline.db.get_analysis_context.return_value = {
                "code": "AAPL",
                "stock_name": "Apple Inc.",
                "date": "2026-03-24",
                "today": {},
                "yesterday": {},
            }

            raw_result = AnalysisResult(
                code="AAPL",
                name="Apple Inc.",
                sentiment_score=62,
                trend_prediction="看多",
                operation_advice="买入",
                decision_type="buy",
                analysis_summary="test",
            )
            pipeline.analyzer.analyze.return_value = raw_result
            pipeline.calibration_service.calibrate_result.side_effect = (
                lambda result, context_snapshot=None: result
            )

            result = pipeline.analyze_stock("AAPL", ReportType.SIMPLE, "q-learn")

            self.assertIsNotNone(result)
            pipeline.db.get_analysis_context.assert_called_once()
            call_args = pipeline.db.get_analysis_context.call_args
            self.assertEqual(call_args[0][0], "AAPL")
            self.assertEqual(call_args[1]["target_date"], date(2026, 3, 24))
            pipeline.calibration_service.maybe_refresh_backtests.assert_called_once()
            pipeline.calibration_service.maybe_refresh_model.assert_called_once()
            pipeline.calibration_service.calibrate_result.assert_called_once()


if __name__ == "__main__":
    unittest.main()

    def test_learning_rows_exclude_placeholder_analyses(self) -> None:
        """LLM 未参与时落库的「持有/震荡/50」占位结果不能进入学习集。"""
        self._insert_learning_record(
            query_id="q-real",
            code="AAPL",
            signal="buy",
            direction_correct=True,
            simulated_return_pct=3.0,
            stock_return_pct=3.0,
            model_used="gemini/gemini-2.5-flash",
        )
        self._insert_learning_record(
            query_id="q-stub",
            code="TSLA",
            signal="hold",
            direction_correct=True,
            simulated_return_pct=0.0,
            stock_return_pct=0.0,
            model_used="",
        )

        service = AnalysisCalibrationService(db_manager=self.db, config=self.config)
        rows = service._load_learning_rows()

        self.assertEqual([row["code"] for row in rows], ["AAPL"])
