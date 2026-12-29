# -*- coding: utf-8 -*-
"""Tests for the screener self-learning loop."""

import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.services.screener_learning_service import (
    ScreenerLearningService,
    _HistoryRow,
    compute_adjustments,
)


def _record(state: str, excess: float, sector: str = "XLK") -> dict:
    return {
        "screen_date": "2026-01-01",
        "symbol": "AAA",
        "sector_etf": sector,
        "state": state,
        "outcomes": {"d10": {"v": 2, "status": "ok", "excess_spy": excess}},
    }


class ComputeAdjustmentsTest(unittest.TestCase):
    def test_good_state_gets_bonus_and_bad_state_is_disabled(self) -> None:
        records = [_record("pullback", 2.0) for _ in range(25)]
        records += [_record("breakout", -3.0) for _ in range(35)]

        adjustments = compute_adjustments(records, min_samples=20)

        self.assertEqual(adjustments["state_bonus"].get("pullback"), 3.0)
        self.assertIn("breakout", adjustments["disabled_states"])

    def test_small_sample_does_not_change_weights(self) -> None:
        records = [_record("pullback", 5.0) for _ in range(5)]
        adjustments = compute_adjustments(records, min_samples=20)
        self.assertEqual(adjustments["state_bonus"], {})
        self.assertEqual(adjustments["disabled_states"], [])

    def test_low_overall_hit_rate_raises_min_score(self) -> None:
        records = [_record("watch", -1.0) for _ in range(25)]
        adjustments = compute_adjustments(records, min_samples=20)
        self.assertEqual(adjustments["min_score_delta"], 5.0)


class LearningLedgerTest(unittest.TestCase):
    def test_record_evaluate_and_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            ledger = Path(temp_dir) / "picks.jsonl"
            state = Path(temp_dir) / "learning.json"
            pick_day = date.today() - timedelta(days=40)
            rows = [
                _HistoryRow(day=pick_day + timedelta(days=index), close=100.0 + index)
                for index in range(35)
            ]
            history = {"AAA": rows, "XLK": rows, "SPY": rows}
            service = ScreenerLearningService(
                ledger_path=str(ledger),
                state_path=str(state),
                history_provider=lambda symbols: history,
                min_samples=5,
            )

            written = service.record_picks(
                {
                    "status": "ok",
                    "picks": [
                        {
                            "symbol": "AAA",
                            "name": "Alpha",
                            "sector_etf": "XLK",
                            "sector_name": "科技",
                            "state": "pullback",
                            "score": 80,
                            "close": 100,
                        }
                    ],
                },
                screen_date=pick_day.isoformat(),
            )
            self.assertEqual(written, 1)

            evaluated = service.evaluate_pending()
            self.assertEqual(evaluated, 1)
            records = service._read_ledger()
            self.assertIn("d5", records[0]["outcomes"])
            self.assertIn("excess_spy", records[0]["outcomes"]["d10"])

            adjustments = service.refresh_adjustments()
            self.assertEqual(adjustments["overall"]["samples"], 1)
            self.assertTrue(state.exists())

    def _evaluate(self, temp_dir, history, pick_day):
        service = ScreenerLearningService(
            ledger_path=str(Path(temp_dir) / "picks.jsonl"),
            state_path=str(Path(temp_dir) / "learning.json"),
            history_provider=lambda symbols: history,
        )
        service.record_picks(
            {"status": "ok", "picks": [{"symbol": "AAA", "sector_etf": "XLK", "state": "pullback"}]},
            screen_date=pick_day.isoformat(),
        )
        service.evaluate_pending()
        return service._read_ledger()[0]["outcomes"]

    def test_benchmark_is_matched_by_date_not_array_position(self) -> None:
        """SPY 比个股多一条更早的记录：两边信号日后都持平，超额应为 0 而不是 -25。"""
        with tempfile.TemporaryDirectory() as temp_dir:
            base = date.today() - timedelta(days=60)
            days = [base + timedelta(days=index) for index in range(40)]
            spy = [_HistoryRow(day=day, close=80.0 if index == 0 else 100.0) for index, day in enumerate(days)]
            stock = [_HistoryRow(day=day, close=100.0) for day in days[1:]]
            outcomes = self._evaluate(temp_dir, {"AAA": stock, "SPY": spy, "XLK": spy}, days[1])
            for key in ("d5", "d10", "d20"):
                self.assertEqual(outcomes[key]["excess_spy"], 0.0, key)
                self.assertEqual(outcomes[key]["excess_sector"], 0.0, key)
            self.assertEqual(outcomes["d5"]["end_day"], days[6].isoformat())

    def test_missing_target_day_is_not_filled_with_previous_close(self) -> None:
        """目标日缺价、前一日 120、后一日 101：不能把 120 当成目标日价格记 +20%。"""
        with tempfile.TemporaryDirectory() as temp_dir:
            base = date.today() - timedelta(days=60)
            days = [base + timedelta(days=index) for index in range(40)]
            spy = [_HistoryRow(day=day, close=100.0) for day in days]
            stock = [
                _HistoryRow(day=day, close=120.0 if index == 9 else (101.0 if index == 11 else 100.0))
                for index, day in enumerate(days)
                if index != 10
            ]
            outcomes = self._evaluate(temp_dir, {"AAA": stock, "SPY": spy}, days[0])
            self.assertEqual(outcomes["d10"]["status"], "missing_end")
            self.assertIsNone(outcomes["d10"]["return"])
            self.assertIsNone(outcomes["d10"]["excess_spy"])
            self.assertEqual(outcomes["d5"]["status"], "ok")
            self.assertEqual(outcomes["d5"]["price_day"], days[5].isoformat())

    def test_missing_target_day_waits_for_backfill_then_recomputes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            base = date.today() - timedelta(days=60)
            days = [base + timedelta(days=index) for index in range(14)]  # SPY 只到 T+13
            spy = [_HistoryRow(day=day, close=100.0) for day in days]
            gappy = [_HistoryRow(day=day, close=100.0) for index, day in enumerate(days) if index != 10]
            history = {"AAA": gappy, "SPY": spy}
            service = ScreenerLearningService(
                ledger_path=str(Path(temp_dir) / "picks.jsonl"),
                state_path=str(Path(temp_dir) / "learning.json"),
                history_provider=lambda symbols: history,
            )
            service.record_picks(
                {"status": "ok", "picks": [{"symbol": "AAA", "sector_etf": "XLK", "state": "pullback"}]},
                screen_date=days[0].isoformat(),
            )
            service.evaluate_pending()
            self.assertNotIn("d10", service._read_ledger()[0]["outcomes"])  # 目标日后仅 3 个交易日：等补数
            history["AAA"] = [_HistoryRow(day=day, close=105.0 if index == 10 else 100.0) for index, day in enumerate(days)]
            service.evaluate_pending()
            outcome = service._read_ledger()[0]["outcomes"]["d10"]
            self.assertEqual((outcome["status"], outcome["return"]), ("ok", 5.0))

    def test_halted_stock_is_valued_at_last_close_and_labelled(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            base = date.today() - timedelta(days=60)
            days = [base + timedelta(days=index) for index in range(40)]
            spy = [_HistoryRow(day=day, close=100.0) for day in days]
            # 第 3 个交易日后停牌且之后一直无成交
            stock = [_HistoryRow(day=day, close=110.0 if index == 3 else 100.0) for index, day in enumerate(days[:4])]
            outcomes = self._evaluate(temp_dir, {"AAA": stock, "SPY": spy}, days[0])
            self.assertEqual(outcomes["d5"]["status"], "halt_last_close")
            self.assertEqual(outcomes["d5"]["price_day"], days[3].isoformat())
            self.assertEqual(outcomes["d5"]["halt_return"], 10.0)
            self.assertIsNone(outcomes["d5"]["excess_spy"])  # 停牌估值不进入学习调整

    def test_old_version_labels_are_recomputed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            base = date.today() - timedelta(days=60)
            days = [base + timedelta(days=index) for index in range(40)]
            rows = [_HistoryRow(day=day, close=100.0) for day in days]
            service = ScreenerLearningService(
                ledger_path=str(Path(temp_dir) / "picks.jsonl"),
                state_path=str(Path(temp_dir) / "learning.json"),
                history_provider=lambda symbols: {"AAA": rows, "SPY": rows},
            )
            service._write_ledger([{
                "screen_date": days[0].isoformat(), "symbol": "AAA", "state": "pullback",
                "outcomes": {"d5": {"return": 20.0, "excess_spy": 20.0},
                             "d10": {"return": 20.0, "excess_spy": 20.0},
                             "d20": {"return": 20.0, "excess_spy": 20.0}},
            }])
            self.assertIsNone(compute_adjustments(service._read_ledger(), min_samples=1)["overall"]["avg_excess_10d"])
            service.evaluate_pending()
            outcome = service._read_ledger()[0]["outcomes"]["d10"]
            self.assertEqual((outcome["v"], outcome["excess_spy"]), (2, 0.0))

    def test_waits_when_benchmark_has_not_reached_target_day(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            base = date.today() - timedelta(days=60)
            days = [base + timedelta(days=index) for index in range(40)]
            stock = [_HistoryRow(day=day, close=100.0) for day in days]
            spy = [_HistoryRow(day=day, close=100.0) for day in days[:8]]  # 基准只更新到 T+7
            outcomes = self._evaluate(temp_dir, {"AAA": stock, "SPY": spy}, days[0])
            self.assertIn("d5", outcomes)
            self.assertNotIn("d10", outcomes)
            self.assertNotIn("d20", outcomes)

    def test_apply_adjustments_filters_disabled_state(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            ledger = Path(temp_dir) / "picks.jsonl"
            state = Path(temp_dir) / "learning.json"
            state.write_text(
                '{"state_bonus":{"pullback":3},"sector_bonus":{},"disabled_states":["weak"],'
                '"disabled_sectors":[],"min_score_delta":5}',
                encoding="utf-8",
            )
            service = ScreenerLearningService(
                ledger_path=str(ledger),
                state_path=str(state),
                history_provider=lambda symbols: {},
            )
            picks, stats = service.apply_adjustments(
                [
                    {"symbol": "AAA", "state": "pullback", "sector_etf": "XLK", "score": 80},
                    {"symbol": "BBB", "state": "weak", "sector_etf": "XLK", "score": 90},
                ]
            )
            self.assertEqual([pick["symbol"] for pick in picks], ["AAA"])
            self.assertEqual(picks[0]["score"], 83)
            self.assertEqual(stats["adjustment_removed"], 1)
            self.assertEqual(stats["min_score_delta"], 5)


if __name__ == "__main__":
    unittest.main()
