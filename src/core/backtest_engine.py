# -*- coding: utf-8 -*-
"""Backtesting evaluation engine (pure logic).

This module is intentionally DB-agnostic: it operates on plain values or
objects that look like daily OHLC bars.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Dict, Iterable, List, Optional, Protocol, Sequence

from src.core.signal_semantics import infer_direction, infer_position


OVERALL_SENTINEL_CODE = "__overall__"
# x4: 持有期每天先判开盘跳空再判日内区间；缺开盘价待补而不是改用收盘价；
#     同日同时触及止损止盈记为 ambiguous、不计胜负；基准与个股共用入场/退出时点；
#     同股同信号日同时段只保留最新一条分析的回测结果。
EXECUTION_LOGIC_REVISION = "x4"
# 入场 K 线缺开盘价：保持待补，下一次增量回测重试（不并入 insufficient_data，单独计数）
MISSING_OPEN_STATUS = "missing_open"


class DailyBarLike(Protocol):
    """Protocol for objects representing a daily OHLC bar."""

    date: date
    open: Optional[float]
    high: Optional[float]
    low: Optional[float]
    close: Optional[float]


class BacktestResultLike(Protocol):
    """Protocol for objects that behave like a stored BacktestResult."""

    eval_status: str
    position_recommendation: Optional[str]
    outcome: Optional[str]
    direction_correct: Optional[bool]
    stock_return_pct: Optional[float]
    simulated_return_pct: Optional[float]
    hit_stop_loss: Optional[bool]
    hit_take_profit: Optional[bool]
    first_hit: Optional[str]
    first_hit_trading_days: Optional[int]
    operation_advice: Optional[str]


@dataclass(frozen=True)
class EvaluationConfig:
    eval_window_days: int
    neutral_band_pct: float = 2.0
    engine_version: str = "v1"
    entry_mode: str = "next_open"
    commission_bps: float = 0.0
    slippage_bps: float = 0.0

    @property
    def round_trip_cost_pct(self) -> float:
        """Commission + slippage applied on both entry and exit, in percent."""
        return 2.0 * (float(self.commission_bps) + float(self.slippage_bps)) / 100.0


class BacktestEngine:
    """Long-only daily-bar backtesting engine."""

    # Operation advice keywords (Chinese + English)
    _BULLISH_KEYWORDS = (
        "买入",
        "加仓",
        "强烈买入",
        "增持",
        "建仓",
        "strong buy",
        "buy",
        "add",
    )
    _BEARISH_KEYWORDS = (
        "卖出",
        "减仓",
        "强烈卖出",
        "清仓",
        "strong sell",
        "sell",
        "reduce",
    )
    _HOLD_KEYWORDS = (
        "持有",
        "hold",
    )
    _WAIT_KEYWORDS = (
        "观望",
        "等待",
        "wait",
    )

    # Negation prefixes (trailing spaces stripped for suffix-matching against prefix text).
    # English patterns include trailing space in their canonical form; rstrip is
    # applied during matching so "do not" matches prefix "do not " or "do not".
    _NEGATION_PATTERNS = (
        "not", "don't", "do not", "no", "never", "avoid",  # English
        "不要", "不", "别", "勿", "没有",  # Chinese
    )

    @classmethod
    def infer_direction_expected(cls, operation_advice: Optional[str]) -> str:
        """Infer expected direction: up/down/not_down/not_up/flat.

        词表与 analyzer 共用 ``signal_semantics``，避免两套关键词互相错位。
        """
        return infer_direction(operation_advice)

    @classmethod
    def infer_position_recommendation(cls, operation_advice: Optional[str]) -> str:
        """Infer recommended position: long/cash (long-only system)."""
        return infer_position(operation_advice)

    @classmethod
    def evaluate_single(
        cls,
        *,
        operation_advice: Optional[str],
        analysis_date: date,
        start_price: float,
        forward_bars: Sequence[DailyBarLike],
        stop_loss: Optional[float],
        take_profit: Optional[float],
        config: EvaluationConfig,
    ) -> Dict[str, Any]:
        """Evaluate one historical analysis against forward daily bars.

        Notes:
        - Daily bars cannot determine intraday ordering. If stop-loss and
          take-profit are both touched in the same bar, we record
          first_hit="ambiguous" and outcome="ambiguous" (excluded from
          win/loss); the simulated exit conservatively assumes stop-loss first.
        - Each holding day checks the open before the intraday range: an open
          that gaps through a level exits at that open, not at the level.
        - ``next_open`` entries whose first bar has no open are returned as
          ``missing_open`` (retried later) instead of silently entering at close.
        - A next-bar open that gaps through a target valid versus the analysis
          close exits at that open. The target is not discarded.
        - Long outcome follows the simulated fill. direction_correct still
          follows the end-of-window move.
        """

        if start_price is None or start_price <= 0:
            return {
                "analysis_date": analysis_date,
                "operation_advice": operation_advice,
                "position_recommendation": cls.infer_position_recommendation(operation_advice),
                "direction_expected": cls.infer_direction_expected(operation_advice),
                "eval_status": "error",
            }

        eval_days = int(config.eval_window_days)
        if eval_days <= 0:
            raise ValueError("eval_window_days must be positive")

        if len(forward_bars) < eval_days:
            return {
                "analysis_date": analysis_date,
                "operation_advice": operation_advice,
                "position_recommendation": cls.infer_position_recommendation(operation_advice),
                "direction_expected": cls.infer_direction_expected(operation_advice),
                "eval_status": "insufficient_data",
                "eval_window_days": eval_days,
            }

        window_bars = list(forward_bars[:eval_days])
        entry_mode = cls._normalize_entry_mode(config.entry_mode)
        if entry_mode == "next_open":
            first_open = getattr(window_bars[0], "open", None)
            if first_open is None or first_open <= 0:
                # 改用收盘价入场等于换了交易策略，且会让当天更早的高低点误判止损止盈
                return {
                    "analysis_date": analysis_date,
                    "operation_advice": operation_advice,
                    "position_recommendation": cls.infer_position_recommendation(operation_advice),
                    "direction_expected": cls.infer_direction_expected(operation_advice),
                    "eval_status": MISSING_OPEN_STATUS,
                    "eval_window_days": eval_days,
                    "entry_mode": entry_mode,
                }
        entry_price = cls._resolve_entry_price(
            entry_mode=entry_mode,
            analysis_close=start_price,
            window_bars=window_bars,
        )
        if entry_price is None or entry_price <= 0:
            return {
                "analysis_date": analysis_date,
                "operation_advice": operation_advice,
                "position_recommendation": cls.infer_position_recommendation(operation_advice),
                "direction_expected": cls.infer_direction_expected(operation_advice),
                "eval_status": "insufficient_data",
                "eval_window_days": eval_days,
                "entry_mode": entry_mode,
            }

        end_close = window_bars[-1].close
        highs = [b.high for b in window_bars if b.high is not None]
        lows = [b.low for b in window_bars if b.low is not None]
        max_high = max(highs) if highs else None
        min_low = min(lows) if lows else None

        direction_expected = cls.infer_direction_expected(operation_advice)
        position = cls.infer_position_recommendation(operation_advice)

        raw_stop_loss = stop_loss
        raw_take_profit = take_profit
        gap_exit = None
        if position == "long":
            gap_exit = cls._resolve_gap_exit(
                analysis_close=float(start_price),
                entry_price=entry_price,
                stop_loss=raw_stop_loss,
                take_profit=raw_take_profit,
                entry_date=window_bars[0].date,
            )
        if gap_exit is None:
            stop_loss, take_profit = cls._sanitize_long_targets(
                entry_price=entry_price,
                stop_loss=raw_stop_loss,
                take_profit=raw_take_profit,
            )
        else:
            stop_loss, take_profit = cls._targets_valid_vs_analysis_close(
                analysis_close=float(start_price),
                stop_loss=raw_stop_loss,
                take_profit=raw_take_profit,
            )

        stock_return_pct: Optional[float]
        if end_close is None:
            stock_return_pct = None
        else:
            stock_return_pct = (end_close - entry_price) / entry_price * 100

        _, direction_correct = cls._classify_outcome(
            stock_return_pct=stock_return_pct,
            direction_expected=direction_expected,
            neutral_band_pct=config.neutral_band_pct,
        )

        if gap_exit is None:
            (
                hit_stop_loss,
                hit_take_profit,
                first_hit,
                first_hit_date,
                first_hit_days,
                simulated_exit_price,
                simulated_exit_reason,
            ) = cls._evaluate_targets(
                position=position,
                stop_loss=stop_loss,
                take_profit=take_profit,
                window_bars=window_bars,
                end_close=end_close,
                # next_close 模式在首根 K 线收盘价入场，该 K 线的
                # 最高/最低发生在入场之前，不能用来判断止盈止损。
                skip_first_bar=(entry_mode == "next_close"),
                # next_open 在首根 K 线开盘入场：这根的开盘跳空已由 _resolve_gap_exit 处理
                entry_at_first_open=(entry_mode == "next_open"),
            )
        else:
            (
                hit_stop_loss,
                hit_take_profit,
                first_hit,
                first_hit_date,
                first_hit_days,
                simulated_exit_price,
                simulated_exit_reason,
            ) = gap_exit

        simulated_entry_price = entry_price if position == "long" else None
        simulated_return_pct_gross: Optional[float]
        if position != "long":
            simulated_return_pct_gross = 0.0
        elif simulated_exit_price is None:
            simulated_return_pct_gross = None
        else:
            simulated_return_pct_gross = (simulated_exit_price - entry_price) / entry_price * 100

        round_trip_cost_pct = config.round_trip_cost_pct if position == "long" else 0.0
        simulated_return_pct: Optional[float]
        if simulated_return_pct_gross is None:
            simulated_return_pct = None
        else:
            simulated_return_pct = simulated_return_pct_gross - round_trip_cost_pct

        # 路径指标：窗口内最大浮盈/浮亏，用来看"方向对但中途回撤多深"
        mfe_pct: Optional[float] = None
        mae_pct: Optional[float] = None
        days_to_mfe: Optional[int] = None
        days_to_mae: Optional[int] = None
        if position == "long":
            path_bars = window_bars[1:] if entry_mode == "next_close" else window_bars
            highs = [(idx, b.high) for idx, b in enumerate(path_bars, start=1) if b.high is not None]
            lows = [(idx, b.low) for idx, b in enumerate(path_bars, start=1) if b.low is not None]
            if highs:
                mfe_idx, mfe_value = max(highs, key=lambda item: item[1])
                mfe_pct = (mfe_value - entry_price) / entry_price * 100
                days_to_mfe = mfe_idx
            if lows:
                mae_idx, mae_value = min(lows, key=lambda item: item[1])
                mae_pct = (mae_value - entry_price) / entry_price * 100
                days_to_mae = mae_idx

        if position == "long" and first_hit == "ambiguous":
            # 日线无法判断同一天先碰止损还是止盈：收益按先止损的保守口径记录，但不计入胜负
            outcome = "ambiguous"
        elif position == "long" and simulated_return_pct is not None:
            outcome, _ = cls._classify_outcome(
                stock_return_pct=simulated_return_pct,
                direction_expected=direction_expected,
                neutral_band_pct=config.neutral_band_pct,
            )
        else:
            outcome, _ = cls._classify_outcome(
                stock_return_pct=stock_return_pct,
                direction_expected=direction_expected,
                neutral_band_pct=config.neutral_band_pct,
            )

        return {
            "analysis_date": analysis_date,
            "eval_window_days": eval_days,
            "engine_version": config.engine_version,
            "eval_status": "completed",
            "operation_advice": operation_advice,
            "position_recommendation": position,
            "start_price": entry_price,
            "end_close": end_close,
            "max_high": max_high,
            "min_low": min_low,
            "stock_return_pct": stock_return_pct,
            "direction_expected": direction_expected,
            "direction_correct": direction_correct,
            "outcome": outcome,
            "stop_loss": stop_loss,
            "take_profit": take_profit,
            "hit_stop_loss": hit_stop_loss,
            "hit_take_profit": hit_take_profit,
            "first_hit": first_hit,
            "first_hit_date": first_hit_date,
            "first_hit_trading_days": first_hit_days,
            "simulated_entry_price": simulated_entry_price,
            "simulated_exit_price": simulated_exit_price,
            "simulated_exit_reason": simulated_exit_reason,
            "simulated_return_pct": simulated_return_pct,
            "simulated_return_pct_gross": simulated_return_pct_gross,
            "round_trip_cost_pct": round_trip_cost_pct,
            "mfe_pct": mfe_pct,
            "mae_pct": mae_pct,
            "days_to_mfe": days_to_mfe,
            "days_to_mae": days_to_mae,
        }

    @classmethod
    def compute_summary(
        cls,
        *,
        results: Iterable[BacktestResultLike],
        scope: str,
        code: Optional[str],
        eval_window_days: int,
        engine_version: str,
    ) -> Dict[str, Any]:
        """Aggregate BacktestResult rows into summary metrics."""
        results_list = list(results)

        total = len(results_list)
        completed = [r for r in results_list if (r.eval_status or "") == "completed"]
        insufficient_count = sum(1 for r in results_list if (r.eval_status or "") == "insufficient_data")

        long_count = sum(1 for r in completed if (r.position_recommendation or "") == "long")
        cash_count = sum(1 for r in completed if (r.position_recommendation or "") == "cash")

        execution_rows = [r for r in completed if (r.position_recommendation or "") == "long"]
        win_count = sum(1 for r in execution_rows if (r.outcome or "") == "win")
        loss_count = sum(1 for r in execution_rows if (r.outcome or "") == "loss")
        neutral_count = sum(1 for r in execution_rows if (r.outcome or "") == "neutral")

        direction_denominator = sum(1 for r in completed if r.direction_correct is not None)
        direction_numerator = sum(1 for r in completed if r.direction_correct is True)
        direction_accuracy_pct = (
            round(direction_numerator / direction_denominator * 100, 2) if direction_denominator else None
        )

        # 校准前的原始判断（用于归因：最终结论是不是校准救回来的）
        raw_denominator = sum(
            1 for r in completed if getattr(r, "raw_direction_correct", None) is not None
        )
        raw_numerator = sum(
            1 for r in completed if getattr(r, "raw_direction_correct", None) is True
        )
        raw_direction_accuracy_pct = (
            round(raw_numerator / raw_denominator * 100, 2) if raw_denominator else None
        )

        # 提升幅度只在"校准器会改变方向结论"的样本上比较（影子对照也算）：
        # 未调整样本会把 lift 稀释到 0，闸门就会误判并永久停用校准。
        changed_rows = [
            r
            for r in completed
            if getattr(r, "raw_direction_correct", None) is not None
            and getattr(r, "calibration_arm_direction_correct", None) is not None
            and str(getattr(r, "calibration_arm_direction_expected", "") or "")
            != str(getattr(r, "raw_direction_expected", "") or "")
        ]
        calibration_lift_pct = None
        if changed_rows:
            changed_arm = sum(
                1 for r in changed_rows if r.calibration_arm_direction_correct is True
            ) / len(changed_rows)
            changed_raw = sum(1 for r in changed_rows if r.raw_direction_correct is True) / len(changed_rows)
            calibration_lift_pct = round((changed_arm - changed_raw) * 100, 2)

        win_loss_denominator = win_count + loss_count
        win_rate_pct = round(win_count / win_loss_denominator * 100, 2) if win_loss_denominator else None
        neutral_rate_pct = round(neutral_count / len(execution_rows) * 100, 2) if execution_rows else None

        avg_stock_return_pct = cls._average([r.stock_return_pct for r in completed])
        avg_simulated_return_pct = cls._average([r.simulated_return_pct for r in execution_rows])
        avg_simulated_return_pct_gross = cls._average(
            [getattr(r, "simulated_return_pct_gross", None) for r in execution_rows]
        )
        avg_mfe_pct = cls._average([getattr(r, "mfe_pct", None) for r in execution_rows])
        avg_mae_pct = cls._average([getattr(r, "mae_pct", None) for r in execution_rows])
        avg_benchmark_return_pct = cls._average(
            [getattr(r, "benchmark_return_pct", None) for r in completed]
        )
        excess_rows = [
            r for r in execution_rows if getattr(r, "excess_return_pct", None) is not None
        ]
        avg_excess_return_pct = cls._average(
            [r.excess_return_pct for r in excess_rows]
        )
        excess_win_rate_pct = (
            round(sum(1 for r in excess_rows if r.excess_return_pct > 0) / len(excess_rows) * 100, 2)
            if excess_rows
            else None
        )

        stop_applicable = [
            r
            for r in completed
            if (r.position_recommendation or "") == "long" and r.hit_stop_loss is not None
        ]
        stop_loss_trigger_rate = (
            round(sum(1 for r in stop_applicable if r.hit_stop_loss is True) / len(stop_applicable) * 100, 2)
            if stop_applicable
            else None
        )

        take_profit_applicable = [
            r
            for r in completed
            if (r.position_recommendation or "") == "long" and r.hit_take_profit is not None
        ]
        take_profit_trigger_rate = (
            round(
                sum(1 for r in take_profit_applicable if r.hit_take_profit is True) / len(take_profit_applicable) * 100,
                2,
            )
            if take_profit_applicable
            else None
        )

        any_target_applicable = [
            r
            for r in completed
            if (r.position_recommendation or "") == "long"
            and (r.hit_stop_loss is not None or r.hit_take_profit is not None)
        ]
        ambiguous_rate = (
            round(
                sum(1 for r in any_target_applicable if (r.first_hit or "") == "ambiguous")
                / len(any_target_applicable)
                * 100,
                2,
            )
            if any_target_applicable
            else None
        )
        avg_days_to_first_hit = cls._average(
            [
                float(r.first_hit_trading_days)
                for r in any_target_applicable
                if r.first_hit_trading_days is not None and (r.first_hit or "") in ("stop_loss", "take_profit", "ambiguous")
            ]
        )

        advice_breakdown = cls._compute_advice_breakdown(completed)
        diagnostics = cls._compute_diagnostics(results_list)
        # Web / Telegram / 周报共用的口径说明：分母、中性数量、正收益率分开给
        diagnostics["scoreboard"] = cls.signal_scoreboard(completed)

        return {
            "scope": scope,
            "code": code,
            "eval_window_days": int(eval_window_days),
            "engine_version": engine_version,
            "total_evaluations": total,
            "completed_count": len(completed),
            "insufficient_count": insufficient_count,
            "long_count": long_count,
            "cash_count": cash_count,
            "win_count": win_count,
            "loss_count": loss_count,
            "neutral_count": neutral_count,
            "direction_accuracy_pct": direction_accuracy_pct,
            "raw_direction_accuracy_pct": raw_direction_accuracy_pct,
            "calibration_lift_pct": calibration_lift_pct,
            "calibration_sample_count": len(changed_rows),
            "win_rate_pct": win_rate_pct,
            "neutral_rate_pct": neutral_rate_pct,
            "avg_stock_return_pct": avg_stock_return_pct,
            "avg_simulated_return_pct": avg_simulated_return_pct,
            "avg_simulated_return_pct_gross": avg_simulated_return_pct_gross,
            "avg_mfe_pct": avg_mfe_pct,
            "avg_mae_pct": avg_mae_pct,
            "avg_benchmark_return_pct": avg_benchmark_return_pct,
            "avg_excess_return_pct": avg_excess_return_pct,
            "excess_win_rate_pct": excess_win_rate_pct,
            "stop_loss_trigger_rate": stop_loss_trigger_rate,
            "take_profit_trigger_rate": take_profit_trigger_rate,
            "ambiguous_rate": ambiguous_rate,
            "avg_days_to_first_hit": avg_days_to_first_hit,
            "advice_breakdown": advice_breakdown,
            "diagnostics": diagnostics,
        }

    @staticmethod
    def signal_scoreboard(rows: Iterable[Any]) -> Dict[str, Any]:
        """One shared definition of the headline numbers for completed rows of ONE horizon.

        - ``positive_rate_pct``: long trades whose net simulated return > 0 (any size).
        - ``win_rate_pct``: long trades scored win / (win + loss) by the neutral band;
          small moves inside the band are ``neutral`` and excluded.
        - ``direction_rate_pct``: hits / decidable signals; ``direction_undecided`` are
          signals whose move stayed inside the band (not a miss, not a hit).
        Each rate ships with its denominator so a 0/1 and a 2/3 are not compared blindly.
        """
        rows = [row for row in rows if (getattr(row, "eval_status", None) or "completed") == "completed"]
        long_rows = [
            row for row in rows
            if (getattr(row, "position_recommendation", None) or "") == "long"
            and getattr(row, "simulated_return_pct", None) is not None
        ]
        positive = sum(1 for row in long_rows if float(row.simulated_return_pct) > 0)
        wins = sum(1 for row in long_rows if (getattr(row, "outcome", None) or "") == "win")
        losses = sum(1 for row in long_rows if (getattr(row, "outcome", None) or "") == "loss")
        neutral = sum(1 for row in long_rows if (getattr(row, "outcome", None) or "") == "neutral")
        ambiguous = sum(1 for row in long_rows if (getattr(row, "outcome", None) or "") == "ambiguous")
        decidable = [row for row in rows if getattr(row, "direction_correct", None) is not None]
        hits = sum(1 for row in decidable if row.direction_correct is True)

        def _rate(numerator: int, denominator: int) -> Optional[float]:
            return round(numerator / denominator * 100.0, 1) if denominator else None

        windows = sorted({int(getattr(row, "eval_window_days", 0) or 0) for row in rows} - {0})
        days = sorted(
            str(getattr(row, "analysis_date", None))[:10]
            for row in rows
            if getattr(row, "analysis_date", None)
        )
        with_benchmark = sum(1 for row in rows if getattr(row, "excess_return_pct", None) is not None)
        return {
            "total": len(rows),
            "windows": windows,
            "date_from": days[0] if days else None,
            "date_to": days[-1] if days else None,
            "benchmark_count": with_benchmark,
            "benchmark_coverage_pct": _rate(with_benchmark, len(rows)),
            "long_count": len(long_rows),
            "positive_count": positive,
            "positive_rate_pct": _rate(positive, len(long_rows)),
            "win_count": wins,
            "loss_count": losses,
            "neutral_count": neutral,
            "ambiguous_count": ambiguous,
            "win_rate_pct": _rate(wins, wins + losses),
            "direction_hits": hits,
            "direction_decidable": len(decidable),
            "direction_undecided": len(rows) - len(decidable),
            "direction_rate_pct": _rate(hits, len(decidable)),
        }

    @staticmethod
    def format_scoreboard(board: Dict[str, Any], *, window_days: Optional[int] = None) -> str:
        """Plain-text headline shared by Telegram panel and weekly review."""
        parts: List[str] = []
        if window_days:
            parts.append(f"期限 {window_days} 日")
        if board.get("long_count"):
            parts.append(
                f"做多正收益 {board['positive_count']}/{board['long_count']}（{board['positive_rate_pct']}%）"
            )
            decided = int(board.get("win_count") or 0) + int(board.get("loss_count") or 0)
            if decided:
                parts.append(f"区间胜率 {board['win_count']}/{decided}（{board['win_rate_pct']}%）")
            skipped = int(board.get("neutral_count") or 0) + int(board.get("ambiguous_count") or 0)
            if skipped:
                parts.append(f"中性/歧义 {skipped} 笔不计胜负")
        if board.get("direction_decidable"):
            parts.append(
                f"方向命中 {board['direction_hits']}/{board['direction_decidable']}（{board['direction_rate_pct']}%）"
            )
        total = int(board.get("total") or 0)
        if total and int(board.get("benchmark_count") or 0) < total:
            parts.append(f"基准覆盖 {board.get('benchmark_count') or 0}/{total}")
        if board.get("date_from"):
            span = board["date_from"] if board["date_from"] == board.get("date_to") else (
                f"{board['date_from']}~{board.get('date_to')}"
            )
            parts.append(f"信号日 {span}")
        return "｜".join(parts)

    @classmethod
    def classify_direction(
        cls,
        *,
        stock_return_pct: Optional[float],
        direction_expected: str,
        neutral_band_pct: float,
    ) -> tuple[str, Optional[bool]]:
        """Public wrapper around the direction classifier.

        Used to score the pre-calibration signal against the same forward
        window, so calibration lift can be measured instead of assumed.
        """
        return cls._classify_outcome(
            stock_return_pct=stock_return_pct,
            direction_expected=direction_expected,
            neutral_band_pct=neutral_band_pct,
        )

    @staticmethod
    def _normalize_text(value: Optional[str]) -> str:
        return str(value or "").strip().lower()

    @classmethod
    def _matches_intent(cls, text: str, keywords: Sequence[str]) -> bool:
        """Check if text expresses the intent of any keyword, accounting for negation.

        Tier 1: exact match (covers clean labels like "买入", "hold").
        Tier 2: substring match with negation guard.
        Keywords are assumed to be lowercase (matching _normalize_text output).
        """
        if not text:
            return False
        for kw in keywords:
            if text == kw:
                return True
        for kw in keywords:
            idx = text.find(kw)
            if idx == -1:
                continue
            if not cls._is_negated(text[:idx]):
                return True
        return False

    @classmethod
    def _is_negated(cls, prefix: str) -> bool:
        """Check if the prefix text ends with a negation pattern."""
        stripped = prefix.rstrip()
        return any(stripped.endswith(neg) for neg in cls._NEGATION_PATTERNS)

    @staticmethod
    def _normalize_entry_mode(entry_mode: Optional[str]) -> str:
        mode = str(entry_mode or "next_open").strip().lower()
        if mode in {"analysis_close", "same_close", "close"}:
            return "analysis_close"
        if mode in {"next_close", "forward_close"}:
            return "next_close"
        return "next_open"

    @staticmethod
    def _resolve_entry_price(
        *,
        entry_mode: str,
        analysis_close: float,
        window_bars: Sequence[DailyBarLike],
    ) -> Optional[float]:
        if entry_mode == "analysis_close":
            return float(analysis_close) if analysis_close and analysis_close > 0 else None
        if not window_bars:
            return None
        first_bar = window_bars[0]
        if entry_mode == "next_close":
            next_close = getattr(first_bar, "close", None)
            return float(next_close) if next_close and next_close > 0 else None
        next_open = getattr(first_bar, "open", None)
        if next_open and next_open > 0:
            return float(next_open)
        next_close = getattr(first_bar, "close", None)
        return float(next_close) if next_close and next_close > 0 else None

    @staticmethod
    def _sanitize_long_targets(
        *,
        entry_price: float,
        stop_loss: Optional[float],
        take_profit: Optional[float],
    ) -> tuple[Optional[float], Optional[float]]:
        if entry_price is None or entry_price <= 0:
            return None, None

        clean_stop_loss: Optional[float] = None
        clean_take_profit: Optional[float] = None

        if stop_loss is not None:
            value = float(stop_loss)
            if 0 < value < entry_price:
                clean_stop_loss = value

        if take_profit is not None:
            value = float(take_profit)
            if value > entry_price:
                clean_take_profit = value

        return clean_stop_loss, clean_take_profit

    @staticmethod
    def _targets_valid_vs_analysis_close(
        *,
        analysis_close: float,
        stop_loss: Optional[float],
        take_profit: Optional[float],
    ) -> tuple[Optional[float], Optional[float]]:
        clean_stop_loss: Optional[float] = None
        clean_take_profit: Optional[float] = None
        if analysis_close is None or analysis_close <= 0:
            return None, None
        if stop_loss is not None:
            value = float(stop_loss)
            if 0 < value < analysis_close:
                clean_stop_loss = value
        if take_profit is not None:
            value = float(take_profit)
            if value > analysis_close:
                clean_take_profit = value
        return clean_stop_loss, clean_take_profit

    @classmethod
    def _resolve_gap_exit(
        cls,
        *,
        analysis_close: float,
        entry_price: float,
        stop_loss: Optional[float],
        take_profit: Optional[float],
        entry_date: date,
    ) -> Optional[tuple]:
        """Exit at the entry open when that open already gaps through a valid target."""
        if analysis_close is None or analysis_close <= 0 or entry_price is None or entry_price <= 0:
            return None

        valid_stop, valid_take_profit = cls._targets_valid_vs_analysis_close(
            analysis_close=analysis_close,
            stop_loss=stop_loss,
            take_profit=take_profit,
        )
        stop_gap = valid_stop is not None and entry_price <= valid_stop
        take_profit_gap = valid_take_profit is not None and entry_price >= valid_take_profit
        if not stop_gap and not take_profit_gap:
            return None

        hit_stop_loss: Optional[bool] = None if valid_stop is None else stop_gap
        hit_take_profit: Optional[bool] = None if valid_take_profit is None else take_profit_gap
        if stop_gap and take_profit_gap:
            first_hit = "ambiguous"
            exit_reason = "gap_stop"
        elif stop_gap:
            first_hit = "stop_loss"
            exit_reason = "gap_stop"
        else:
            first_hit = "take_profit"
            exit_reason = "gap_take_profit"

        return (
            hit_stop_loss,
            hit_take_profit,
            first_hit,
            entry_date,
            1,
            entry_price,
            exit_reason,
        )

    @classmethod
    def _classify_outcome(
        cls,
        *,
        stock_return_pct: Optional[float],
        direction_expected: str,
        neutral_band_pct: float,
    ) -> tuple[Optional[str], Optional[bool]]:
        if stock_return_pct is None:
            return None, None

        band = abs(float(neutral_band_pct))
        r = float(stock_return_pct)

        if direction_expected == "up":
            if r >= band:
                return "win", True
            if r <= -band:
                return "loss", False
            return "neutral", None

        if direction_expected == "down":
            if r <= -band:
                return "win", True
            if r >= band:
                return "loss", False
            return "neutral", None

        if direction_expected == "not_down":
            if r >= 0:
                return "win", True
            if r <= -band:
                return "loss", False
            return "neutral", None

        if direction_expected == "not_up":
            # 减仓/止盈/止损/观望属于仓位管理：只要没继续大涨就算防守成功，
            # 不能再用"必须横盘"去判它失败。
            if r <= 0:
                return "win", True
            if r >= band:
                return "loss", False
            return "neutral", None

        # flat
        if abs(r) <= band:
            return "win", True
        return "loss", False

    @classmethod
    def _evaluate_targets(
        cls,
        *,
        position: str,
        stop_loss: Optional[float],
        take_profit: Optional[float],
        window_bars: List[DailyBarLike],
        end_close: Optional[float],
        skip_first_bar: bool = False,
        entry_at_first_open: bool = False,
    ) -> tuple[
        Optional[bool],
        Optional[bool],
        str,
        Optional[date],
        Optional[int],
        Optional[float],
        str,
    ]:
        if position != "long":
            return (
                None,
                None,
                "not_applicable",
                None,
                None,
                None,
                "cash",
            )

        has_any_target = stop_loss is not None or take_profit is not None
        if not has_any_target:
            return (
                None,
                None,
                "neither",
                None,
                None,
                end_close,
                "window_end",
            )

        hit_sl: Optional[bool] = None if stop_loss is None else False
        hit_tp: Optional[bool] = None if take_profit is None else False
        first_hit = "neither"
        first_hit_date: Optional[date] = None
        first_hit_days: Optional[int] = None
        exit_price: Optional[float] = end_close
        exit_reason = "window_end"

        for idx, bar in enumerate(window_bars, start=1):
            if skip_first_bar and idx == 1:
                # 入场发生在该 bar 收盘，盘中的高低点不可用
                continue
            # 持仓过夜后先看开盘：跳空越过止损/止盈时只能按开盘价成交，
            # 不能假装在更有利的止损价/止盈价离场
            bar_open = getattr(bar, "open", None)
            if bar_open is not None and bar_open > 0 and not (entry_at_first_open and idx == 1):
                gap_stop = stop_loss is not None and bar_open <= stop_loss
                gap_tp = take_profit is not None and bar_open >= take_profit
                if gap_stop or gap_tp:
                    if gap_stop:
                        hit_sl = True
                        first_hit = "stop_loss"
                        exit_reason = "gap_stop"
                    else:
                        hit_tp = True
                        first_hit = "take_profit"
                        exit_reason = "gap_take_profit"
                    first_hit_date = bar.date
                    first_hit_days = idx
                    exit_price = float(bar_open)
                    break
            low = bar.low
            high = bar.high
            stop_hit = stop_loss is not None and low is not None and low <= stop_loss
            tp_hit = take_profit is not None and high is not None and high >= take_profit

            if stop_hit:
                hit_sl = True
            if tp_hit:
                hit_tp = True

            if not stop_hit and not tp_hit:
                continue

            first_hit_date = bar.date
            first_hit_days = idx

            if stop_hit and tp_hit:
                first_hit = "ambiguous"
                exit_price = stop_loss
                exit_reason = "ambiguous_stop_loss"
                break

            if stop_hit:
                first_hit = "stop_loss"
                exit_price = stop_loss
                exit_reason = "stop_loss"
                break

            first_hit = "take_profit"
            exit_price = take_profit
            exit_reason = "take_profit"
            break

        return (
            hit_sl,
            hit_tp,
            first_hit,
            first_hit_date,
            first_hit_days,
            exit_price,
            exit_reason,
        )

    @staticmethod
    def _average(values: Iterable[Optional[float]]) -> Optional[float]:
        items = [float(v) for v in values if v is not None]
        if not items:
            return None
        return round(sum(items) / len(items), 4)

    @staticmethod
    def _compute_advice_breakdown(results: List[BacktestResultLike]) -> Dict[str, Any]:
        breakdown: Dict[str, Dict[str, int]] = {}
        for row in results:
            raw_advice = row.operation_advice
            advice = (raw_advice if isinstance(raw_advice, str) else str(raw_advice or "")).strip() or "(unknown)"
            bucket = breakdown.setdefault(advice, {"total": 0, "win": 0, "loss": 0, "neutral": 0})
            bucket["total"] += 1
            outcome = (row.outcome or "").strip()
            if outcome in ("win", "loss", "neutral"):
                bucket[outcome] += 1

        enriched: Dict[str, Any] = {}
        for advice, bucket in breakdown.items():
            win = bucket["win"]
            loss = bucket["loss"]
            denom = win + loss
            win_rate = round(win / denom * 100, 2) if denom else None
            enriched[advice] = {**bucket, "win_rate_pct": win_rate}
        return enriched

    @staticmethod
    def _compute_diagnostics(results: List[BacktestResultLike]) -> Dict[str, Any]:
        status_counts: Dict[str, int] = {}
        first_hit_counts: Dict[str, int] = {}
        for row in results:
            status = (row.eval_status or "").strip() or "(unknown)"
            status_counts[status] = status_counts.get(status, 0) + 1
            first_hit = (row.first_hit or "").strip() or "(none)"
            first_hit_counts[first_hit] = first_hit_counts.get(first_hit, 0) + 1
        return {
            "eval_status": status_counts,
            "first_hit": first_hit_counts,
            "metric_scope": {
                "win_rate": "long_simulated",
                "avg_simulated_return": "long_only",
                "direction_accuracy": "all_completed",
            },
        }
