# -*- coding: utf-8 -*-
"""Unit tests for backtest engine."""

import unittest
from dataclasses import dataclass
from datetime import date, timedelta

from src.core.backtest_engine import BacktestEngine, EvaluationConfig


@dataclass
class Bar:
    date: date
    high: float
    low: float
    close: float
    open: float | None = None


class BacktestEngineTestCase(unittest.TestCase):
    def _bars(self, start: date, closes, highs=None, lows=None, opens=None):
        highs = highs or closes
        lows = lows or closes
        bars = []
        for i, c in enumerate(closes):
            bars.append(
                Bar(
                    date=start + timedelta(days=i + 1),
                    high=highs[i],
                    low=lows[i],
                    close=c,
                    # 未指定开盘价时取收盘价：这些用例原本靠"缺开盘价改用收盘价"的兜底入场，
                    # 现在缺开盘价会被标为 missing_open 待补（见 test_missing_open_waits_for_data）
                    open=opens[i] if opens else c,
                )
            )
        return bars

    def test_buy_win_when_up(self):
        cfg = EvaluationConfig(eval_window_days=3, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [102, 104, 105], highs=[103, 105, 106], lows=[101, 103, 104])
        res = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=95,
            take_profit=110,
            config=cfg,
        )
        self.assertEqual(res["eval_status"], "completed")
        self.assertEqual(res["outcome"], "win")
        self.assertTrue(res["direction_correct"])  # up

    def test_sell_win_when_down_cash(self):
        cfg = EvaluationConfig(eval_window_days=3, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [98, 97, 96], highs=[99, 98, 97], lows=[97, 96, 95])
        res = BacktestEngine.evaluate_single(
            operation_advice="卖出",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=95,
            take_profit=110,
            config=cfg,
        )
        self.assertEqual(res["position_recommendation"], "cash")
        self.assertEqual(res["outcome"], "win")
        self.assertEqual(res["simulated_return_pct"], 0.0)
        self.assertEqual(res["first_hit"], "not_applicable")

    def test_wait_is_scored_as_avoiding_a_rally_not_as_flat(self):
        """观望/减仓属于仓位管理：下跌时应记为防守成功，而不是判失败。"""
        cfg = EvaluationConfig(eval_window_days=3, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [98, 96, 95], highs=[99, 97, 96], lows=[97, 95, 94])
        res = BacktestEngine.evaluate_single(
            operation_advice="观望",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=95,
            take_profit=110,
            config=cfg,
        )
        self.assertEqual(res["position_recommendation"], "cash")
        self.assertEqual(res["direction_expected"], "not_up")
        # 股价跌了 5%，空仓等于避免了亏损
        self.assertEqual(res["outcome"], "win")
        self.assertTrue(res["direction_correct"])

    def test_wait_loses_when_stock_rallies(self):
        cfg = EvaluationConfig(eval_window_days=3, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [103, 105, 106], highs=[104, 106, 107], lows=[102, 104, 105])
        res = BacktestEngine.evaluate_single(
            operation_advice="观望",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=None,
            take_profit=None,
            config=cfg,
        )
        self.assertEqual(res["direction_expected"], "not_up")
        self.assertEqual(res["outcome"], "loss")

    def test_hold_win_when_flat(self):
        cfg = EvaluationConfig(eval_window_days=3, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [100.5, 100.2, 101], highs=[101, 101, 101], lows=[99.8, 99.9, 100])
        res = BacktestEngine.evaluate_single(
            operation_advice="持有",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=None,
            take_profit=None,
            config=cfg,
        )
        self.assertEqual(res["outcome"], "win")

    def test_hold_win_when_up(self):
        cfg = EvaluationConfig(eval_window_days=3, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [102, 103, 104], highs=[103, 104, 105], lows=[101, 102, 103])
        res = BacktestEngine.evaluate_single(
            operation_advice="持有",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=None,
            take_profit=None,
            config=cfg,
        )
        self.assertEqual(res["outcome"], "win")

    def test_stop_loss_hit_first(self):
        cfg = EvaluationConfig(eval_window_days=3, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [99, 98, 97], highs=[101, 100, 99], lows=[94, 97, 96])
        res = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=95,
            take_profit=110,
            config=cfg,
        )
        self.assertTrue(res["hit_stop_loss"])
        self.assertEqual(res["first_hit"], "stop_loss")
        self.assertEqual(res["simulated_exit_reason"], "stop_loss")

    def test_take_profit_hit_first(self):
        cfg = EvaluationConfig(eval_window_days=3, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [105, 106, 107], highs=[111, 107, 108], lows=[103, 105, 106])
        res = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=95,
            take_profit=110,
            config=cfg,
        )
        self.assertTrue(res["hit_take_profit"])
        self.assertEqual(res["first_hit"], "take_profit")
        self.assertEqual(res["simulated_exit_reason"], "take_profit")

    def test_ambiguous_same_day(self):
        cfg = EvaluationConfig(eval_window_days=2, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [100, 100], highs=[111, 100], lows=[94, 99])
        res = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=95,
            take_profit=110,
            config=cfg,
        )
        self.assertEqual(res["first_hit"], "ambiguous")
        self.assertEqual(res["simulated_exit_reason"], "ambiguous_stop_loss")
        self.assertEqual(res["outcome"], "ambiguous")

    def test_buy_loss_when_down(self):
        cfg = EvaluationConfig(eval_window_days=3, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [98, 96, 95], highs=[99, 97, 96], lows=[97, 95, 94])
        res = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=93,
            take_profit=110,
            config=cfg,
        )
        self.assertEqual(res["eval_status"], "completed")
        self.assertEqual(res["outcome"], "loss")
        self.assertFalse(res["direction_correct"])

    def test_hold_loss_when_down(self):
        cfg = EvaluationConfig(eval_window_days=3, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [98, 96, 95], highs=[99, 97, 96], lows=[97, 95, 94])
        res = BacktestEngine.evaluate_single(
            operation_advice="持有",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=None,
            take_profit=None,
            config=cfg,
        )
        self.assertEqual(res["direction_expected"], "not_down")
        self.assertEqual(res["outcome"], "loss")
        self.assertFalse(res["direction_correct"])

    def test_sell_loss_when_up(self):
        cfg = EvaluationConfig(eval_window_days=3, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [102, 104, 106], highs=[103, 105, 107], lows=[101, 103, 105])
        res = BacktestEngine.evaluate_single(
            operation_advice="卖出",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=None,
            take_profit=None,
            config=cfg,
        )
        self.assertEqual(res["position_recommendation"], "cash")
        self.assertEqual(res["direction_expected"], "down")
        self.assertEqual(res["outcome"], "loss")
        self.assertFalse(res["direction_correct"])

    def test_neutral_outcome(self):
        cfg = EvaluationConfig(eval_window_days=3, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [100.5, 100.2, 100.8], highs=[101, 101, 101], lows=[100, 100, 100])
        res = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=None,
            take_profit=None,
            config=cfg,
        )
        self.assertEqual(res["direction_expected"], "up")
        self.assertEqual(res["outcome"], "neutral")
        self.assertIsNone(res["direction_correct"])

    def test_direction_correct_false_buy_down(self):
        cfg = EvaluationConfig(eval_window_days=3, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [97, 95, 94], highs=[98, 96, 95], lows=[96, 94, 93])
        res = BacktestEngine.evaluate_single(
            operation_advice="buy",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=None,
            take_profit=None,
            config=cfg,
        )
        self.assertEqual(res["direction_expected"], "up")
        self.assertEqual(res["outcome"], "loss")
        self.assertFalse(res["direction_correct"])

    def test_insufficient_data(self):
        cfg = EvaluationConfig(eval_window_days=5, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [100, 101])
        res = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=None,
            take_profit=None,
            config=cfg,
        )
        self.assertEqual(res["eval_status"], "insufficient_data")

    def test_unrecognized_advice_defaults_to_cash(self):
        cfg = EvaluationConfig(eval_window_days=3, neutral_band_pct=2.0)
        bars = self._bars(date(2024, 1, 1), [102, 104, 105], highs=[103, 105, 106], lows=[101, 103, 104])
        res = BacktestEngine.evaluate_single(
            operation_advice="some gibberish text",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=None,
            take_profit=None,
            config=cfg,
        )
        self.assertEqual(res["position_recommendation"], "cash")
        self.assertEqual(res["direction_expected"], "flat")

    def test_none_empty_advice_defaults_to_cash(self):
        for advice in [None, "", "   "]:
            pos = BacktestEngine.infer_position_recommendation(advice)
            direction = BacktestEngine.infer_direction_expected(advice)
            self.assertEqual(pos, "cash", f"Expected cash for advice={advice!r}")
            self.assertEqual(direction, "flat", f"Expected flat for advice={advice!r}")

    def test_negated_sell_not_classified_bearish(self):
        # "do not sell" negates "sell" — should NOT be direction=down
        self.assertNotEqual(BacktestEngine.infer_direction_expected("do not sell"), "down")

    def test_chinese_negated_sell_not_bearish(self):
        # "不要卖出" = "don't sell" — should NOT be direction=down
        self.assertNotEqual(BacktestEngine.infer_direction_expected("不要卖出"), "down")

    def test_wait_then_buy_classified_as_cash(self):
        # "wait" matches first in priority order → cash
        pos = BacktestEngine.infer_position_recommendation("wait for a dip then buy")
        self.assertEqual(pos, "cash")

    def test_gap_down_through_stop_exits_at_open(self):
        cfg = EvaluationConfig(eval_window_days=2, neutral_band_pct=2.0)
        bars = self._bars(
            date(2024, 1, 1),
            [91, 100],
            highs=[92, 101],
            lows=[88, 99],
            opens=[90, 95],
        )
        res = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=95,
            take_profit=120,
            config=cfg,
        )
        self.assertEqual(res["simulated_exit_reason"], "gap_stop")
        self.assertAlmostEqual(res["simulated_exit_price"], 90.0)
        self.assertAlmostEqual(res["simulated_return_pct"], 0.0)
        self.assertTrue(res["hit_stop_loss"])
        self.assertEqual(res["first_hit"], "stop_loss")
        # The gap fill is flat, so the trade itself is neutral even though the
        # stock later rallied.
        self.assertEqual(res["outcome"], "neutral")
        self.assertTrue(res["direction_correct"])

    def test_gap_up_through_take_profit_exits_at_open(self):
        cfg = EvaluationConfig(eval_window_days=2, neutral_band_pct=2.0)
        bars = self._bars(
            date(2024, 1, 1),
            [115, 116],
            highs=[118, 117],
            lows=[114, 115],
            opens=[112, 115],
        )
        res = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=95,
            take_profit=110,
            config=cfg,
        )
        self.assertEqual(res["simulated_exit_reason"], "gap_take_profit")
        self.assertAlmostEqual(res["simulated_exit_price"], 112.0)
        self.assertAlmostEqual(res["simulated_return_pct"], 0.0)
        self.assertTrue(res["hit_take_profit"])
        self.assertEqual(res["first_hit"], "take_profit")

    def test_open_inside_targets_still_exits_at_target(self):
        cfg = EvaluationConfig(eval_window_days=2, neutral_band_pct=2.0)
        bars = self._bars(
            date(2024, 1, 1),
            [96, 97],
            highs=[97, 98],
            lows=[94, 95],
            opens=[100, 96],
        )
        res = BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=95,
            take_profit=120,
            config=cfg,
        )
        self.assertEqual(res["simulated_exit_reason"], "stop_loss")
        self.assertAlmostEqual(res["simulated_exit_price"], 95.0)
        self.assertAlmostEqual(res["simulated_return_pct"], -5.0)

    def test_cash_position_ignores_gap_targets(self):
        cfg = EvaluationConfig(eval_window_days=2, neutral_band_pct=2.0)
        bars = self._bars(
            date(2024, 1, 1),
            [89, 88],
            highs=[90, 89],
            lows=[87, 86],
            opens=[90, 88],
        )
        res = BacktestEngine.evaluate_single(
            operation_advice="卖出",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=95,
            take_profit=120,
            config=cfg,
        )
        self.assertEqual(res["position_recommendation"], "cash")
        self.assertEqual(res["first_hit"], "not_applicable")
        self.assertIsNone(res["hit_stop_loss"])
        self.assertEqual(res["direction_expected"], "down")
        self.assertTrue(res["direction_correct"])

    def _buy(self, bars, *, entry_mode="next_open", stop=95, target=110):
        return BacktestEngine.evaluate_single(
            operation_advice="买入",
            analysis_date=date(2024, 1, 1),
            start_price=100,
            forward_bars=bars,
            stop_loss=stop,
            take_profit=target,
            config=EvaluationConfig(eval_window_days=len(bars), neutral_band_pct=2.0, entry_mode=entry_mode),
        )

    def test_missing_open_waits_for_data(self):
        """缺开盘价不能改用收盘价入场，更不能用当天更早的最低价触发止损。"""
        bars = [Bar(date=date(2024, 1, 2), high=101, low=90, close=100, open=None)]
        res = self._buy(bars)
        self.assertEqual(res["eval_status"], "missing_open")
        self.assertNotIn("simulated_return_pct", res)

    def test_overnight_gap_through_stop_exits_at_that_open(self):
        """持有期第二天跳空跌到 80、全天最高 85：只能按 80 离场，不是按 95 止损。"""
        bars = self._bars(
            date(2024, 1, 1),
            [100, 84],
            highs=[101, 85],
            lows=[99, 78],
            opens=[100, 80],
        )
        res = self._buy(bars)
        self.assertEqual(res["simulated_exit_reason"], "gap_stop")
        self.assertAlmostEqual(res["simulated_exit_price"], 80.0)
        self.assertAlmostEqual(res["simulated_return_pct"], -20.0)
        self.assertEqual(res["first_hit_trading_days"], 2)
        self.assertEqual(res["outcome"], "loss")

    def test_overnight_gap_through_target_exits_at_that_open(self):
        bars = self._bars(
            date(2024, 1, 1),
            [101, 116],
            highs=[102, 118],
            lows=[99, 114],
            opens=[100, 115],
        )
        res = self._buy(bars)
        self.assertEqual(res["simulated_exit_reason"], "gap_take_profit")
        self.assertAlmostEqual(res["simulated_exit_price"], 115.0)

    def test_analysis_close_entry_checks_first_bar_open_gap(self):
        bars = self._bars(date(2024, 1, 1), [84], highs=[85], lows=[78], opens=[80])
        res = self._buy(bars, entry_mode="analysis_close")
        self.assertEqual(res["simulated_exit_reason"], "gap_stop")
        self.assertAlmostEqual(res["simulated_exit_price"], 80.0)

    def test_ambiguous_day_is_not_counted_as_win_or_loss(self):
        bars = self._bars(date(2024, 1, 1), [100, 100], highs=[111, 100], lows=[94, 99])
        res = self._buy(bars)
        self.assertEqual(res["outcome"], "ambiguous")
        summary = BacktestEngine.compute_summary(
            results=[_Row(res)],
            scope="overall",
            code=None,
            eval_window_days=2,
            engine_version="test",
        )
        self.assertEqual(summary["win_count"] + summary["loss_count"] + summary["neutral_count"], 0)
        self.assertIsNone(summary["win_rate_pct"])
        self.assertEqual(summary["ambiguous_rate"], 100.0)


class _Row:
    """Minimal BacktestResult stand-in built from an evaluate_single() payload."""

    def __init__(self, payload):
        self.__dict__.update(payload)
        for name in ("excess_return_pct", "benchmark_return_pct", "raw_direction_correct"):
            self.__dict__.setdefault(name, None)

    def __getattr__(self, name):
        return None


if __name__ == "__main__":
    unittest.main()
