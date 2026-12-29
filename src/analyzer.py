# -*- coding: utf-8 -*-
"""
===================================
股票自选股智能分析系统 - AI分析层
===================================

职责：
1. 封装 LLM 调用逻辑（通过 LiteLLM 统一调用 Gemini/Anthropic/OpenAI 等）
2. 结合技术面和消息面生成分析报告
3. 解析 LLM 响应为结构化 AnalysisResult
"""

import json
import logging
import math
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Callable, Optional, Dict, Any, List, Tuple

try:
    import litellm
    from litellm import Router
except Exception:  # pragma: no cover - optional dependency
    litellm = None
    Router = None

try:
    from json_repair import repair_json
except Exception:  # pragma: no cover - optional dependency
    repair_json = None

from src.agent.llm_adapter import get_thinking_extra_body
from src.config import Config, get_config, get_api_keys_for_model, extra_litellm_params, get_configured_llm_models
from src.core.llm_rate_limiter import get_llm_rate_limiter, get_rate_limit_bucket
from src.core.signal_semantics import infer_signal
from src.core.trade_plan import TIME_STOP_TRADING_DAYS, apply_trade_plan_fallback, build_trade_plan
from src.core.trading_calendar import get_market_for_stock, has_exchange_calendar, is_market_open
from src.storage import persist_llm_usage
from src.data.stock_mapping import STOCK_NAME_MAP
from src.schemas.report_schema import AnalysisReportSchema
from src.utils.json_sanitize import sanitize_non_finite

logger = logging.getLogger(__name__)


class _LiteLLMStreamError(RuntimeError):
    """Internal error wrapper that records whether any text was streamed."""

    def __init__(self, message: str, *, partial_received: bool = False):
        super().__init__(message)
        self.partial_received = partial_received


_BUY_SIGNAL_HINTS = {
    "buy", "strong_buy", "long", "bullish",
    "买入", "加仓", "强烈买入", "看多", "强烈看多",
}
_SELL_SIGNAL_HINTS = {
    "sell", "strong_sell", "short", "bearish",
    "卖出", "减仓", "强烈卖出", "看空", "强烈看空",
}
_HOLD_SIGNAL_HINTS = {
    "hold", "neutral", "wait", "watch",
    "持有", "观望", "震荡", "中性",
}
_SIGNAL_LEVEL_BY_ADVICE = {
    "强烈买入": ("强烈买入", "💚", "强买"),
    "买入": ("买入", "🟢", "买入"),
    "加仓": ("买入", "🟢", "买入"),
    "持有": ("持有", "🟡", "持有"),
    "观望": ("观望", "⚪", "观望"),
    "减仓": ("减仓", "🟠", "减仓"),
    "卖出": ("卖出", "🔴", "卖出"),
    "强烈卖出": ("卖出", "🔴", "卖出"),
}


def _canonical_decision_signal(value: Any) -> str:
    """Normalize model-facing decision labels into buy/hold/sell."""
    if not isinstance(value, str):
        return ""
    text = value.strip().lower()
    if not text:
        return ""
    if text in _BUY_SIGNAL_HINTS:
        return "buy"
    if text in _SELL_SIGNAL_HINTS:
        return "sell"
    if text in _HOLD_SIGNAL_HINTS:
        return "hold"
    return ""


def _signal_from_operation_advice(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text:
        return ""
    # 与回测共用同一份词表（src/core/signal_semantics.py），避免两套关键词错位
    signal = infer_signal(text)
    if signal:
        return signal
    return _canonical_decision_signal(text)


def _split_operation_advice_tokens(value: Any) -> List[str]:
    if not isinstance(value, str):
        return []
    tokens: List[str] = []
    normalized = (
        value.replace("／", "/")
        .replace("|", "/")
        .replace("，", "/")
        .replace(",", "/")
        .replace("、", "/")
    )
    for part in normalized.split("/"):
        token = part.strip()
        if token:
            tokens.append(token)
    return tokens


def _signal_from_trend_prediction(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text:
        return ""
    if "看空" in text or "bearish" in text.lower():
        return "sell"
    if "看多" in text or "bullish" in text.lower():
        return "buy"
    if any(keyword in text for keyword in ("震荡", "中性", "盘整")):
        return "hold"
    return _canonical_decision_signal(text)


def _signal_from_sentiment_score(score: int) -> str:
    if score >= 60:
        return "buy"
    if score <= 39:
        return "sell"
    return "hold"


def _coerce_sentiment_score_value(value: Any, default: int = 50) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


_CONFIDENCE_LEVELS = {"高", "中", "低"}
_CONFIDENCE_ALIASES = {
    "high": "高",
    "medium": "中",
    "mid": "中",
    "normal": "中",
    "low": "低",
}
# 持仓管理动作：已持仓（或持仓未知）时在震荡区间也保持为 sell，不能被情绪分数撤销（止损/清仓是已确认的退出）
_EXPOSURE_TRIM_TOKENS = {"减仓", "止盈", "止损", "清仓", "reduce"}
_ADD_POSITION_TOKENS = {"加仓", "增持", "add"}
_CLOSE_HOLDING_ONLY_TOKENS = {"减仓", "止盈", "止损", "清仓", "reduce"}


def _is_exposure_trim_advice(value: Any) -> bool:
    tokens = _split_operation_advice_tokens(value)
    if not tokens:
        return False
    return all(token.strip().lower() in _EXPOSURE_TRIM_TOKENS for token in tokens)


def _is_flat_exit_only(value: Any, has_position: Optional[bool]) -> bool:
    """空仓却给出"清仓/止损/减仓/止盈"：这些是持仓动作，空仓者无仓可卖，按"观望回避"表达。"""
    if has_position is not False:
        return False
    tokens = [t.strip().lower() for t in _split_operation_advice_tokens(value)]
    return bool(tokens) and all(
        t == "reduce" or any(kw in t for kw in ("减仓", "止盈", "止损", "清仓")) for t in tokens
    )


def _extract_known_has_position(context: Any) -> Optional[bool]:
    """Return True/False only when live position status ('long'/'flat') was explicitly resolved."""
    if not isinstance(context, dict):
        return None
    pos = context.get("position_context")
    if not isinstance(pos, dict):
        inner = context.get("enhanced_context")
        pos = inner.get("position_context") if isinstance(inner, dict) else None
    if not isinstance(pos, dict):
        return None
    status = str(pos.get("status") or "").strip().lower()
    if status == "long":
        return True
    if status == "flat":
        return False
    return None


def _normalize_confidence_level(value: Any, *, has_conflict: bool = False) -> str:
    """把模型返回的置信度收敛到 高/中/低，避免脏值直接进报告与统计。"""
    text = str(value or "").strip()
    if text not in _CONFIDENCE_LEVELS:
        text = _CONFIDENCE_ALIASES.get(text.lower(), "中")
    if has_conflict:
        # 模型自己的字段互相打架、信号已被降级为观望，就不该再显示高置信度
        return "低"
    return text


def _clamp_sentiment_score_to_signal(score: int, signal: str) -> int:
    return _clamp_sentiment_score_to_signal_with_bias(score, signal, "neutral")


def _clamp_sentiment_score_to_signal_with_bias(score: int, signal: str, hold_bias: str = "neutral") -> int:
    hold_bands = {
        "bullish": (52, 59),
        "neutral": (46, 54),
        "bearish": (40, 47),
    }
    bands = {
        # Upper bound extended from 79 → 100 to allow "强烈买入" (score >= 80)
        "buy": (60, 100),
        "hold": hold_bands.get(hold_bias, hold_bands["neutral"]),
        "sell": (0, 39),
    }
    low, high = bands.get(signal, (0, 100))
    return max(low, min(high, score))


def _canonical_operation_advice(signal: str) -> str:
    return _canonical_operation_advice_with_bias(signal, "neutral")


def _canonical_operation_advice_with_bias(
    signal: str,
    hold_bias: str = "neutral",
    *,
    has_position: Optional[bool] = None,
) -> str:
    if signal == "hold":
        if has_position is False:
            return "观望"
        if has_position is True:
            return "持有"
        return "观望" if hold_bias == "bearish" else "持有"
    if signal == "buy":
        return "买入"
    if signal == "sell":
        return "卖出" if has_position is False else "减仓/卖出"
    return "观望"


def _canonical_trend_prediction(signal: str) -> str:
    return _canonical_trend_prediction_with_bias(signal, "neutral")


def _canonical_trend_prediction_with_bias(signal: str, hold_bias: str = "neutral") -> str:
    if signal == "hold":
        hold_mapping = {
            "bullish": "震荡偏多",
            "neutral": "震荡",
            "bearish": "震荡偏空",
        }
        return hold_mapping.get(hold_bias, "震荡")
    mapping = {
        "buy": "看多",
        "sell": "看空",
    }
    return mapping.get(signal, "震荡")


def _canonical_signal_type(signal: str) -> str:
    return _canonical_signal_type_with_bias(signal, "neutral")


def _canonical_signal_type_with_bias(
    signal: str,
    hold_bias: str = "neutral",
    *,
    has_position: Optional[bool] = None,
) -> str:
    if signal == "hold":
        if has_position is False:
            flat_mapping = {
                "bullish": "持有观望",
                "neutral": "持有观望",
                "bearish": "谨慎观望",
            }
            return flat_mapping.get(hold_bias, "持有观望")
        hold_mapping = {
            "bullish": "持有待机",
            "neutral": "持有观望",
            "bearish": "谨慎观望",
        }
        return hold_mapping.get(hold_bias, "持有观望")
    mapping = {
        "buy": "买入信号",
        "sell": "卖出信号",
    }
    return mapping.get(signal, "持有观望")


def get_result_signal_level(result: "AnalysisResult") -> Tuple[str, str, str]:
    """Return stable display tuple from advice/decision_type/score.

    Display layers should trust the machine-stable ``decision_type`` before
    score fallback, while still preserving explicit advice when it is known.
    """
    advice = getattr(result, "operation_advice", "")
    score = _coerce_sentiment_score_value(getattr(result, "sentiment_score", 50), 50)
    decision_signal = _canonical_decision_signal(getattr(result, "decision_type", ""))
    advice_tokens = _split_operation_advice_tokens(advice)

    if isinstance(advice, str) and advice in _SIGNAL_LEVEL_BY_ADVICE:
        return _SIGNAL_LEVEL_BY_ADVICE[advice]

    if advice_tokens:
        recognized_tokens = [token for token in advice_tokens if token in _SIGNAL_LEVEL_BY_ADVICE]
        if recognized_tokens:
            if decision_signal == "buy":
                if "强烈买入" in recognized_tokens:
                    return _SIGNAL_LEVEL_BY_ADVICE["强烈买入"]
                return _SIGNAL_LEVEL_BY_ADVICE["买入"]
            if decision_signal == "sell":
                if "强烈卖出" in recognized_tokens or "卖出" in recognized_tokens:
                    return _SIGNAL_LEVEL_BY_ADVICE["卖出"]
                return _SIGNAL_LEVEL_BY_ADVICE["减仓"]
            if decision_signal == "hold":
                if "持有" in recognized_tokens:
                    return _SIGNAL_LEVEL_BY_ADVICE["持有"]
                return _SIGNAL_LEVEL_BY_ADVICE["观望"]

            component_signals = set()
            for token in recognized_tokens:
                token_signal = _signal_from_operation_advice(token)
                if token_signal:
                    component_signals.add(token_signal)
            if len(component_signals) == 1:
                single_signal = next(iter(component_signals))
                if single_signal == "buy":
                    return _SIGNAL_LEVEL_BY_ADVICE["买入"]
                if single_signal == "sell":
                    if "卖出" in recognized_tokens or "强烈卖出" in recognized_tokens:
                        return _SIGNAL_LEVEL_BY_ADVICE["卖出"]
                    return _SIGNAL_LEVEL_BY_ADVICE["减仓"]
                if "持有" in recognized_tokens:
                    return _SIGNAL_LEVEL_BY_ADVICE["持有"]
                return _SIGNAL_LEVEL_BY_ADVICE["观望"]

    if decision_signal == "buy":
        return _SIGNAL_LEVEL_BY_ADVICE["买入"]
    if decision_signal == "sell":
        return _SIGNAL_LEVEL_BY_ADVICE["卖出"]
    if decision_signal == "hold":
        trend_text = str(getattr(result, "trend_prediction", "") or "")
        if "偏空" in trend_text:
            return _SIGNAL_LEVEL_BY_ADVICE["观望"]
        return _SIGNAL_LEVEL_BY_ADVICE["持有"]

    if score >= 80:
        return _SIGNAL_LEVEL_BY_ADVICE["强烈买入"]
    if score >= 65:
        return _SIGNAL_LEVEL_BY_ADVICE["买入"]
    if score >= 55:
        return _SIGNAL_LEVEL_BY_ADVICE["持有"]
    if score >= 45:
        return _SIGNAL_LEVEL_BY_ADVICE["观望"]
    if score >= 35:
        return _SIGNAL_LEVEL_BY_ADVICE["减仓"]
    return _SIGNAL_LEVEL_BY_ADVICE["卖出"]


def _default_position_advice_for_signal(signal: str) -> Dict[str, str]:
    return _default_position_advice_for_signal_with_bias(signal, "neutral")


def _default_position_advice_for_signal_with_bias(signal: str, hold_bias: str = "neutral") -> Dict[str, str]:
    if signal == "hold":
        hold_mapping = {
            "bullish": {
                "no_position": "暂不追价，等回踩支撑位或下一次确认后再考虑介入。",
                "has_position": "可继续持有，回踩关键支撑不破则耐心观察。",
            },
            "neutral": {
                "no_position": "先观察，等待趋势和消息进一步明朗。",
                "has_position": "控制仓位，等待新的方向选择。",
            },
            "bearish": {
                "no_position": "暂不开新仓，等待风险释放或重新企稳。",
                "has_position": "以防守为主，跌破关键位优先减仓。",
            },
        }
        return hold_mapping.get(hold_bias, hold_mapping["neutral"])
    mapping = {
        "buy": {
            "no_position": "可等待回踩支撑位后分批试仓，避免一次性追高。",
            "has_position": "可继续持有，回踩关键位不破再考虑加仓。",
        },
        "sell": {
            "no_position": "暂不参与，等待风险充分释放后再评估。",
            "has_position": "优先控制回撤，按计划减仓或离场。",
        },
    }
    return mapping.get(signal, _default_position_advice_for_signal_with_bias("hold", hold_bias))


def _resolve_consistent_signal(signals: List[str]) -> Tuple[str, bool]:
    valid_signals = [signal for signal in signals if signal in {"buy", "hold", "sell"}]
    if not valid_signals:
        return "hold", False

    counts = Counter(valid_signals)
    top_count = max(counts.values())
    winners = [signal for signal, count in counts.items() if count == top_count]
    if len(winners) == 1:
        final_signal = winners[0]
    else:
        final_signal = "hold"

    has_conflict = len(set(valid_signals)) > 1
    if "buy" in valid_signals and "sell" in valid_signals:
        final_signal = "hold"
        has_conflict = True

    return final_signal, has_conflict


def _derive_hold_bias(
    signals: List[str],
    *,
    trend_prediction: str = "",
) -> str:
    valid_signals = [signal for signal in signals if signal in {"buy", "hold", "sell"}]
    buy_count = valid_signals.count("buy")
    sell_count = valid_signals.count("sell")
    if buy_count > sell_count:
        return "bullish"
    if sell_count > buy_count:
        return "bearish"
    trend_text = str(trend_prediction or "").strip()
    if "偏多" in trend_text:
        return "bullish"
    if "偏空" in trend_text:
        return "bearish"
    return "neutral"


def _resolve_signal_state(
    *,
    decision_signal: str,
    operation_signal: str,
    trend_signal: str,
    score_signal: str,
    raw_trend_prediction: str = "",
    is_exposure_trim: bool = False,
) -> Tuple[str, bool, str]:
    """Resolve the stable buy/hold/sell state from top-level signal fields.

    Directional actions still need support from trend or score. When the model
    emits a weak directional action such as ``buy + 50分 + 震荡``, we downgrade
    to hold instead of mechanically trusting the action field. Exposure-trimming
    advices (``减仓`` / ``止盈``) are position management rather than outright
    bearish calls and remain valid in neutral 40-59 consolidation regimes.
    """
    action_signal = decision_signal or operation_signal
    opposite_pairs = {("buy", "sell"), ("sell", "buy")}
    hard_conflict = False

    if decision_signal and operation_signal and (decision_signal, operation_signal) in opposite_pairs:
        hard_conflict = True
    elif action_signal and trend_signal and (action_signal, trend_signal) in opposite_pairs:
        hard_conflict = True
    elif action_signal and score_signal and (action_signal, score_signal) in opposite_pairs:
        hard_conflict = True

    soft_conflict = False
    if not hard_conflict and action_signal in {"buy", "sell"}:
        support_signals = [signal for signal in (trend_signal, score_signal) if signal]
        if is_exposure_trim and action_signal == "sell":
            directional_support = all(signal in {"sell", "hold"} for signal in support_signals)
        else:
            directional_support = any(signal == action_signal for signal in support_signals)
        if support_signals and not directional_support:
            soft_conflict = True

    has_conflict = hard_conflict or soft_conflict
    if has_conflict and action_signal in {"buy", "sell"}:
        final_signal = "hold"
    elif action_signal:
        final_signal = action_signal
    else:
        final_signal, has_conflict = _resolve_consistent_signal([
            trend_signal,
            score_signal,
        ])

    hold_bias = "neutral"
    if final_signal == "hold":
        hold_bias = _derive_hold_bias(
            [
                decision_signal,
                operation_signal,
                trend_signal,
                score_signal,
            ],
            trend_prediction=raw_trend_prediction,
        )

    return final_signal, has_conflict, hold_bias


def _normalize_dashboard_signal_fields(
    dashboard: Any,
    signal: str,
    *,
    has_conflict: bool,
    hold_bias: str = "neutral",
    has_position: Optional[bool] = None,
    operation_advice: str = "",
) -> Any:
    if not isinstance(dashboard, dict):
        return dashboard

    updated = dict(dashboard)
    updated["decision_type"] = signal
    raw_core = updated.get("core_conclusion")
    core = dict(raw_core) if isinstance(raw_core, dict) else {}
    updated["core_conclusion"] = core

    # Preserve idempotent signal_type across DB reloads (when has_position is None but operation_advice is "观望")
    effective_sig_has_pos = has_position
    if effective_sig_has_pos is None and signal == "hold" and not has_conflict:
        if str(operation_advice or "").strip().lower() in {"观望", "等待", "wait", "watch"}:
            effective_sig_has_pos = False

    core["signal_type"] = _canonical_signal_type_with_bias(
        signal,
        hold_bias,
        has_position=effective_sig_has_pos,
    )
    if has_conflict or not isinstance(core.get("position_advice"), dict):
        core["position_advice"] = _default_position_advice_for_signal_with_bias(signal, hold_bias)
    if has_conflict:
        bullish_hold_text = (
            "多空有分歧，当前先观望等待更优买点"
            if has_position is False
            else "多空有分歧，当前先持有等待更优买点"
        )
        hold_summary = {
            "bullish": (bullish_hold_text, "本周内"),
            "neutral": ("信号存在分歧，当前以观望为主", "不急"),
            "bearish": ("上行动能不足，当前先观望或偏防守", "今日内"),
        }
        summary, time_sensitivity = {
            "buy": ("趋势偏强，但应等待更优买点", "本周内"),
            "hold": hold_summary.get(hold_bias, hold_summary["neutral"]),
            "sell": ("风险偏高，优先减仓防守", "立即行动"),
        }.get(signal, hold_summary["neutral"])
        core["one_sentence"] = summary
        core["time_sensitivity"] = time_sensitivity

    return updated


def check_content_integrity(result: "AnalysisResult") -> Tuple[bool, List[str]]:
    """
    Check mandatory fields for report content integrity.
    Returns (pass, missing_fields). Module-level for use by pipeline (agent weak mode).
    """
    missing: List[str] = []
    if result.sentiment_score is None:
        missing.append("sentiment_score")
    advice = result.operation_advice
    if not advice or not isinstance(advice, str) or not advice.strip():
        missing.append("operation_advice")
    summary = result.analysis_summary
    if not summary or not isinstance(summary, str) or not summary.strip():
        missing.append("analysis_summary")
    dash = result.dashboard if isinstance(result.dashboard, dict) else {}
    core = dash.get("core_conclusion")
    core = core if isinstance(core, dict) else {}
    if not (core.get("one_sentence") or "").strip():
        missing.append("dashboard.core_conclusion.one_sentence")
    intel = dash.get("intelligence")
    intel = intel if isinstance(intel, dict) else None
    if intel is None or "risk_alerts" not in intel:
        missing.append("dashboard.intelligence.risk_alerts")
    if result.decision_type in ("buy", "hold"):
        battle = dash.get("battle_plan")
        battle = battle if isinstance(battle, dict) else {}
        sp = battle.get("sniper_points")
        sp = sp if isinstance(sp, dict) else {}
        ideal_buy = sp.get("ideal_buy")
        secondary_buy = sp.get("secondary_buy")
        stop_loss = sp.get("stop_loss")
        if stop_loss is None or (isinstance(stop_loss, str) and not stop_loss.strip()):
            missing.append("dashboard.battle_plan.sniper_points.stop_loss")
        # 只有"买入类"结论才必须具备入场价位；持有/观望本来就没有建仓计划，
        # 硬要求 ideal_buy/secondary_buy 只会让模型编一个数，或者被占位补成"待补充"。
        if result.decision_type == "buy":
            if ideal_buy is None or (isinstance(ideal_buy, str) and not ideal_buy.strip()):
                missing.append("dashboard.battle_plan.sniper_points.ideal_buy")
            if secondary_buy is None or (isinstance(secondary_buy, str) and not secondary_buy.strip()):
                missing.append("dashboard.battle_plan.sniper_points.secondary_buy")
            elif str(ideal_buy).strip() == str(secondary_buy).strip():
                missing.append("dashboard.battle_plan.sniper_points.secondary_buy")
    return len(missing) == 0, missing


def apply_placeholder_fill(result: "AnalysisResult", missing_fields: List[str]) -> None:
    """Fill missing mandatory fields with placeholders (in-place). Module-level for pipeline."""
    for field in missing_fields:
        if field == "sentiment_score":
            result.sentiment_score = 50
        elif field == "operation_advice":
            result.operation_advice = result.operation_advice or "待补充"
        elif field == "analysis_summary":
            result.analysis_summary = result.analysis_summary or "待补充"
        elif field == "dashboard.core_conclusion.one_sentence":
            if not result.dashboard:
                result.dashboard = {}
            if "core_conclusion" not in result.dashboard:
                result.dashboard["core_conclusion"] = {}
            result.dashboard["core_conclusion"]["one_sentence"] = (
                result.dashboard["core_conclusion"].get("one_sentence") or "待补充"
            )
        elif field == "dashboard.intelligence.risk_alerts":
            if not result.dashboard:
                result.dashboard = {}
            if "intelligence" not in result.dashboard:
                result.dashboard["intelligence"] = {}
            if "risk_alerts" not in result.dashboard["intelligence"]:
                result.dashboard["intelligence"]["risk_alerts"] = []
        elif field in (
            "dashboard.battle_plan.sniper_points.stop_loss",
            "dashboard.battle_plan.sniper_points.ideal_buy",
            "dashboard.battle_plan.sniper_points.secondary_buy",
        ):
            if not result.dashboard:
                result.dashboard = {}
            if "battle_plan" not in result.dashboard:
                result.dashboard["battle_plan"] = {}
            if "sniper_points" not in result.dashboard["battle_plan"]:
                result.dashboard["battle_plan"]["sniper_points"] = {}
            if field == "dashboard.battle_plan.sniper_points.stop_loss":
                result.dashboard["battle_plan"]["sniper_points"]["stop_loss"] = "待补充"
            elif field == "dashboard.battle_plan.sniper_points.ideal_buy":
                result.dashboard["battle_plan"]["sniper_points"]["ideal_buy"] = "待补充"
            elif field == "dashboard.battle_plan.sniper_points.secondary_buy":
                result.dashboard["battle_plan"]["sniper_points"]["secondary_buy"] = "待补充"


# ---------- chip_structure fallback (Issue #589) ----------

_CHIP_KEYS: tuple = ("profit_ratio", "avg_cost", "concentration", "chip_health")


def _is_value_placeholder(v: Any) -> bool:
    """True if value is empty or placeholder (N/A, 数据缺失, etc.).

    Note: numeric 0 is NOT treated as placeholder — 0 can be a valid value
    (e.g. bias_ma5 = 0.0%, MACD bar = 0).
    For chip_structure fields, use ``_is_chip_value_placeholder()`` which
    additionally treats numeric 0 as placeholder.
    """
    if v is None:
        return True
    if isinstance(v, (int, float)):
        return False
    s = str(v).strip().lower()
    return s in ("", "n/a", "na", "数据缺失", "未知")


def _safe_float(v: Any, default: float = 0.0) -> float:
    """Safely convert to float; return default on failure. Private helper for chip fill."""
    if v is None:
        return default
    if isinstance(v, (int, float)):
        try:
            return default if math.isnan(float(v)) else float(v)
        except (ValueError, TypeError):
            return default
    try:
        return float(str(v).strip())
    except (TypeError, ValueError):
        return default


def _derive_chip_health(profit_ratio: float, concentration_90: float) -> str:
    """Derive chip_health from profit_ratio and concentration_90."""
    if profit_ratio >= 0.9:
        return "警惕"  # 获利盘极高
    if concentration_90 >= 0.25:
        return "警惕"  # 筹码分散
    if concentration_90 < 0.15 and 0.3 <= profit_ratio < 0.9:
        return "健康"  # 集中且获利比例适中
    return "一般"


def _build_chip_structure_from_data(chip_data: Any) -> Dict[str, Any]:
    """Build chip_structure dict from ChipDistribution or dict."""
    if hasattr(chip_data, "profit_ratio"):
        pr = _safe_float(chip_data.profit_ratio)
        ac = chip_data.avg_cost
        c90 = _safe_float(chip_data.concentration_90)
    else:
        d = chip_data if isinstance(chip_data, dict) else {}
        pr = _safe_float(d.get("profit_ratio"))
        ac = d.get("avg_cost")
        c90 = _safe_float(d.get("concentration_90"))
    chip_health = _derive_chip_health(pr, c90)
    return {
        "profit_ratio": f"{pr:.1%}",
        "avg_cost": ac if (ac is not None and _safe_float(ac) != 0.0) else "N/A",
        "concentration": f"{c90:.2%}",
        "chip_health": chip_health,
    }


def _is_chip_value_placeholder(v: Any) -> bool:
    """Like _is_value_placeholder but also treats numeric 0 as placeholder.

    For chip_structure fields the LLM outputs ``0`` when it has no data,
    so zero should be treated as "needs to be filled from real data source".
    """
    if _is_value_placeholder(v):
        return True
    if isinstance(v, (int, float)) and v == 0:
        return True
    return False


def fill_chip_structure_if_needed(result: "AnalysisResult", chip_data: Any) -> None:
    """When chip_data exists, fill chip_structure placeholder fields from chip_data (in-place)."""
    if not result or not chip_data:
        return
    try:
        if not result.dashboard:
            result.dashboard = {}
        dash = result.dashboard
        # Use `or {}` rather than setdefault so that an explicit `null` from LLM is also replaced
        dp = dash.get("data_perspective") or {}
        dash["data_perspective"] = dp
        cs = dp.get("chip_structure") or {}
        filled = _build_chip_structure_from_data(chip_data)
        # Start from a copy of cs to preserve any extra keys the LLM may have added
        merged = dict(cs)
        for k in _CHIP_KEYS:
            if _is_chip_value_placeholder(merged.get(k)):
                merged[k] = filled[k]
        if merged != cs:
            dp["chip_structure"] = merged
            logger.info("[chip_structure] Filled placeholder chip fields from data source (Issue #589)")
    except Exception as e:
        logger.warning("[chip_structure] Fill failed, skipping: %s", e)


_PRICE_POS_KEYS = ("ma5", "ma10", "ma20", "bias_ma5", "bias_status", "current_price", "support_level", "resistance_level")


def fill_price_position_if_needed(
    result: "AnalysisResult",
    trend_result: Any = None,
    realtime_quote: Any = None,
) -> None:
    """Fill missing price_position fields from trend_result / realtime data (in-place)."""
    if not result:
        return
    try:
        if not result.dashboard:
            result.dashboard = {}
        dash = result.dashboard
        dp = dash.get("data_perspective") or {}
        dash["data_perspective"] = dp
        pp = dp.get("price_position") or {}

        computed: Dict[str, Any] = {}
        if trend_result:
            tr = trend_result if isinstance(trend_result, dict) else (
                trend_result.__dict__ if hasattr(trend_result, "__dict__") else {}
            )
            computed["ma5"] = tr.get("ma5")
            computed["ma10"] = tr.get("ma10")
            computed["ma20"] = tr.get("ma20")
            computed["bias_ma5"] = tr.get("bias_ma5")
            computed["current_price"] = tr.get("current_price")
            support_levels = tr.get("support_levels") or []
            resistance_levels = tr.get("resistance_levels") or []
            if support_levels:
                computed["support_level"] = support_levels[0]
            if resistance_levels:
                computed["resistance_level"] = resistance_levels[0]
        if realtime_quote:
            rq = realtime_quote if isinstance(realtime_quote, dict) else (
                realtime_quote.to_dict() if hasattr(realtime_quote, "to_dict") else {}
            )
            # current_price == 0 is always invalid (stock price cannot be zero),
            # so treat it as placeholder even though generic _is_value_placeholder
            # no longer considers numeric 0 as placeholder.
            if _is_value_placeholder(computed.get("current_price")) or computed.get("current_price") == 0:
                computed["current_price"] = rq.get("price")

        filled = False
        for k in _PRICE_POS_KEYS:
            if _is_value_placeholder(pp.get(k)) and not _is_value_placeholder(computed.get(k)):
                pp[k] = computed[k]
                filled = True
        if filled:
            dp["price_position"] = pp
            logger.info("[price_position] Filled placeholder fields from computed data")
    except Exception as e:
        logger.warning("[price_position] Fill failed, skipping: %s", e)


def get_stock_name_multi_source(
    stock_code: str,
    context: Optional[Dict] = None,
    data_manager = None
) -> str:
    """
    多来源获取股票中文名称

    获取策略（按优先级）：
    1. 从传入的 context 中获取（realtime 数据）
    2. 从静态映射表 STOCK_NAME_MAP 获取
    3. 从 DataFetcherManager 获取（各数据源）
    4. 返回默认名称（股票+代码）

    Args:
        stock_code: 股票代码
        context: 分析上下文（可选）
        data_manager: DataFetcherManager 实例（可选）

    Returns:
        股票中文名称
    """
    # 1. 从上下文获取（实时行情数据）
    if context:
        # 优先从 stock_name 字段获取
        if context.get('stock_name'):
            name = context['stock_name']
            if name and not name.startswith('股票'):
                return name

        # 其次从 realtime 数据获取
        if 'realtime' in context and context['realtime'].get('name'):
            return context['realtime']['name']

    # 2. 从静态映射表获取
    if stock_code in STOCK_NAME_MAP:
        return STOCK_NAME_MAP[stock_code]

    # 3. 从数据源获取
    if data_manager is None:
        try:
            from data_provider.base import DataFetcherManager
            data_manager = DataFetcherManager()
        except Exception as e:
            logger.debug(f"无法初始化 DataFetcherManager: {e}")

    if data_manager:
        try:
            name = data_manager.get_stock_name(stock_code)
            if name:
                # 更新缓存
                STOCK_NAME_MAP[stock_code] = name
                return name
        except Exception as e:
            logger.debug(f"从数据源获取股票名称失败: {e}")

    # 4. 返回默认名称
    return f'股票{stock_code}'


@dataclass
class AnalysisResult:
    """
    AI 分析结果数据类 - 决策仪表盘版

    封装 Gemini 返回的分析结果，包含决策仪表盘和详细分析
    """
    code: str
    name: str

    # ========== 核心指标 ==========
    sentiment_score: int  # 综合评分 0-100 (>70强烈看多, >60看多, 40-60震荡, <40看空)
    trend_prediction: str  # 趋势预测：强烈看多/看多/震荡/看空/强烈看空
    operation_advice: str  # 操作建议：买入/加仓/持有/减仓/卖出/观望
    decision_type: str = "hold"  # 决策类型：buy/hold/sell（用于统计）
    confidence_level: str = "中"  # 置信度：高/中/低

    # ========== 决策仪表盘 (新增) ==========
    dashboard: Optional[Dict[str, Any]] = None  # 完整的决策仪表盘数据

    # ========== 走势分析 ==========
    trend_analysis: str = ""  # 走势形态分析（支撑位、压力位、趋势线等）
    short_term_outlook: str = ""  # 短期展望（1-3日）
    medium_term_outlook: str = ""  # 中期展望（1-2周）

    # ========== 技术面分析 ==========
    technical_analysis: str = ""  # 技术指标综合分析
    ma_analysis: str = ""  # 均线分析（多头/空头排列，金叉/死叉等）
    volume_analysis: str = ""  # 量能分析（放量/缩量，主力动向等）
    pattern_analysis: str = ""  # K线形态分析

    # ========== 基本面分析 ==========
    fundamental_analysis: str = ""  # 基本面综合分析
    sector_position: str = ""  # 板块地位和行业趋势
    company_highlights: str = ""  # 公司亮点/风险点

    # ========== 情绪面/消息面分析 ==========
    news_summary: str = ""  # 近期重要新闻/公告摘要
    market_sentiment: str = ""  # 市场情绪分析
    hot_topics: str = ""  # 相关热点话题

    # ========== 综合分析 ==========
    analysis_summary: str = ""  # 综合分析摘要
    key_points: str = ""  # 核心看点（3-5个要点）
    risk_warning: str = ""  # 风险提示
    buy_reason: str = ""  # 买入/卖出理由

    # ========== 元数据 ==========
    market_snapshot: Optional[Dict[str, Any]] = None  # 当日行情快照（展示用）
    market_themes: Optional[Dict[str, Any]] = None  # 市场热点/板块轮动快照（展示用）
    raw_response: Optional[str] = None  # 原始响应（调试用）
    search_performed: bool = False  # 是否执行了联网搜索
    data_sources: str = ""  # 数据来源说明
    success: bool = True
    error_message: Optional[str] = None

    # ========== 价格数据（分析时快照）==========
    current_price: Optional[float] = None  # 分析时的股价
    change_pct: Optional[float] = None     # 分析时的涨跌幅(%)
    analysis_date: Optional[str] = None    # 做出判断的日期（市场当地日期）
    data_date: Optional[str] = None        # 技术指标所用最后一根 K 线的日期

    # ========== 模型标记（Issue #528）==========
    model_used: Optional[str] = None  # 分析使用的 LLM 模型（完整名，如 gemini/gemini-2.0-flash）
    # 结构化解析 / 纯文本降级 / 输出截断。降级和截断结果都不能和正常分析
    # 一起进回测与学习。
    parse_mode: str = "structured"

    # ========== 历史对比（Report Engine P0）==========
    query_id: Optional[str] = None  # 本次分析 query_id，用于历史对比时排除本次记录
    calibration_info: Optional[Dict[str, Any]] = None  # 回测校准/进化信息（如有）
    strategy_id: Optional[str] = None  # 主策略 ID（来自多策略编排器）
    # 数值一致性校验：模型是否引用了输入里不存在的价格/均线
    numeric_consistency: bool = True
    numeric_issues: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return {
            'code': self.code,
            'name': self.name,
            'sentiment_score': self.sentiment_score,
            'trend_prediction': self.trend_prediction,
            'operation_advice': self.operation_advice,
            'decision_type': self.decision_type,
            'confidence_level': self.confidence_level,
            'dashboard': self.dashboard,  # 决策仪表盘数据
            'trend_analysis': self.trend_analysis,
            'short_term_outlook': self.short_term_outlook,
            'medium_term_outlook': self.medium_term_outlook,
            'technical_analysis': self.technical_analysis,
            'ma_analysis': self.ma_analysis,
            'volume_analysis': self.volume_analysis,
            'pattern_analysis': self.pattern_analysis,
            'fundamental_analysis': self.fundamental_analysis,
            'sector_position': self.sector_position,
            'company_highlights': self.company_highlights,
            'news_summary': self.news_summary,
            'market_sentiment': self.market_sentiment,
            'hot_topics': self.hot_topics,
            'analysis_summary': self.analysis_summary,
            'key_points': self.key_points,
            'risk_warning': self.risk_warning,
            'buy_reason': self.buy_reason,
            'market_snapshot': self.market_snapshot,
            'market_themes': self.market_themes,
            'search_performed': self.search_performed,
            'success': self.success,
            'error_message': self.error_message,
            'current_price': self.current_price,
            'change_pct': self.change_pct,
            'analysis_date': self.analysis_date,
            'data_date': self.data_date,
            'model_used': self.model_used,
            'parse_mode': self.parse_mode,
            'calibration_info': self.calibration_info,
            'query_id': self.query_id,
            'strategy_id': self.strategy_id,
            'numeric_consistency': self.numeric_consistency,
            'numeric_issues': self.numeric_issues,
        }

    def get_core_conclusion(self) -> str:
        """获取核心结论（一句话）"""
        if self.dashboard and 'core_conclusion' in self.dashboard:
            return self.dashboard['core_conclusion'].get('one_sentence', self.analysis_summary)
        return self.analysis_summary

    def get_position_advice(self, has_position: bool = False) -> str:
        """获取持仓建议"""
        if self.dashboard and 'core_conclusion' in self.dashboard:
            pos_advice = self.dashboard['core_conclusion'].get('position_advice', {})
            if has_position:
                return pos_advice.get('has_position', self.operation_advice)
            return pos_advice.get('no_position', self.operation_advice)
        return self.operation_advice

    def get_sniper_points(self) -> Dict[str, str]:
        """获取狙击点位"""
        if self.dashboard and 'battle_plan' in self.dashboard:
            return self.dashboard['battle_plan'].get('sniper_points', {})
        return {}

    def get_checklist(self) -> List[str]:
        """获取检查清单"""
        if self.dashboard and 'battle_plan' in self.dashboard:
            return self.dashboard['battle_plan'].get('action_checklist', [])
        return []

    def get_risk_alerts(self) -> List[str]:
        """获取风险警报"""
        if self.dashboard and 'intelligence' in self.dashboard:
            return self.dashboard['intelligence'].get('risk_alerts', [])
        return []

    def get_emoji(self) -> str:
        """根据操作建议返回对应 emoji"""
        return get_result_signal_level(self)[1]

    def get_confidence_stars(self) -> str:
        """返回置信度星级"""
        star_map = {'高': '⭐⭐⭐', '中': '⭐⭐', '低': '⭐'}
        return star_map.get(self.confidence_level, '⭐⭐')


def validate_result_numbers(result: AnalysisResult, context: Dict[str, Any]) -> List[str]:
    """Check that the model did not invent prices or moving averages.

    Only structural mismatches (a field that should mirror the input but is
    off by >1%) invalidate a result. Invalid stop/target ordering is recorded
    but does not by itself mark the analysis unusable.
    """
    import re

    def _to_number(value: Any) -> Optional[float]:
        if isinstance(value, (int, float)):
            return float(value)
        if not isinstance(value, str):
            return None
        text = re.sub(r"MA\d+", " ", value.replace(",", ""), flags=re.I)
        match = re.search(r"-?\d+(?:\.\d+)?", text)
        return float(match.group()) if match else None

    dashboard = result.dashboard if isinstance(result.dashboard, dict) else {}
    perspective = dashboard.get("data_perspective")
    position = perspective.get("price_position") if isinstance(perspective, dict) else {}
    position = position if isinstance(position, dict) else {}

    today = context.get("today") if isinstance(context.get("today"), dict) else {}
    trend = context.get("trend_analysis") if isinstance(context.get("trend_analysis"), dict) else {}
    realtime = context.get("realtime") if isinstance(context.get("realtime"), dict) else {}
    extended = context.get("extended_session") if isinstance(context.get("extended_session"), dict) else {}

    valid_prices = [
        num
        for candidate in (
            today.get("close"),
            realtime.get("price"),
            extended.get("effective_price"),
            extended.get("premarket_price"),
            extended.get("regular_price"),
        )
        for num in (_to_number(candidate),)
        if num is not None and num > 0
    ]

    expected = {
        "current_price": valid_prices[0] if valid_prices else None,
        "ma5": trend.get("ma5") or today.get("ma5"),
        "ma10": trend.get("ma10") or today.get("ma10"),
        "ma20": trend.get("ma20") or today.get("ma20"),
    }

    issues: List[str] = []
    reference_price: Optional[float] = valid_prices[0] if valid_prices else None
    for key, expected_value in expected.items():
        expected_number = _to_number(expected_value)
        reported = _to_number(position.get(key))
        if reported is None or expected_number is None or expected_number <= 0:
            continue
        if key == "current_price" and valid_prices:
            if all(abs(reported - cand) / cand > 0.01 for cand in valid_prices):
                issues.append("price_mismatch:current_price")
            else:
                reference_price = reported
            continue
        if abs(reported - expected_number) / expected_number > 0.01:
            issues.append(f"price_mismatch:{key}")

    battle = dashboard.get("battle_plan")
    sniper = battle.get("sniper_points") if isinstance(battle, dict) else {}
    sniper = sniper if isinstance(sniper, dict) else {}
    stop_loss = _to_number(sniper.get("stop_loss"))
    take_profit = _to_number(sniper.get("take_profit"))
    if reference_price and stop_loss and take_profit and result.decision_type == "buy":
        if not (stop_loss < reference_price < take_profit):
            issues.append("target_order_invalid")
    trade_plan_dict = battle.get("trade_plan") if isinstance(battle, dict) else None
    if isinstance(trade_plan_dict, dict) and trade_plan_dict.get("plan_invalid"):
        # 交易计划自身的入场区/止损/目标顺序不合法（以计划入场价为准，而不是现价）
        issues.append("trade_plan_order_invalid")

    volume = perspective.get("volume_analysis") if isinstance(perspective, dict) else {}
    volume = volume if isinstance(volume, dict) else {}
    volume_ratio = _to_number(volume.get("volume_ratio"))
    volume_status = str(volume.get("volume_status") or "")
    if volume_ratio is not None:
        if volume_ratio < 1.0 and "放量" in volume_status:
            issues.append("volume_status_conflict")
        elif volume_ratio >= 1.5 and "缩量" in volume_status:
            issues.append("volume_status_conflict")

    return issues


def _reconcile_signal_bundle(
    *,
    raw_score: int,
    raw_trend_prediction: Any,
    raw_operation_advice: Any,
    raw_decision_type: Any,
    has_position: Optional[bool] = None,
) -> Tuple[int, str, str, str, bool, str]:
    decision_signal = _canonical_decision_signal(raw_decision_type)
    operation_signal = _signal_from_operation_advice(raw_operation_advice)
    trend_signal = _signal_from_trend_prediction(raw_trend_prediction)
    score_signal = _signal_from_sentiment_score(raw_score)

    is_exposure_trim = _is_exposure_trim_advice(raw_operation_advice) and (has_position is not False)
    flat_exit_only = _is_flat_exit_only(raw_operation_advice, has_position)
    # decision_type=buy 但文字是观望/等待：买入与等待冲突时先等确认，不直接给买入
    wait_on_buy = bool(
        decision_signal == "buy"
        and operation_signal == "hold"
        and any(w in str(raw_operation_advice or "").lower() for w in ("观望", "等待", "wait", "watch"))
    )
    effective_decision_signal = "hold" if wait_on_buy else decision_signal
    action_signal = effective_decision_signal or operation_signal
    final_signal, has_conflict, hold_bias = _resolve_signal_state(
        decision_signal=effective_decision_signal,
        operation_signal=operation_signal,
        trend_signal=trend_signal,
        score_signal=score_signal,
        raw_trend_prediction=str(raw_trend_prediction or ""),
        is_exposure_trim=is_exposure_trim,
    )
    if wait_on_buy and final_signal == "hold" and hold_bias == "neutral" and "buy" in (trend_signal, score_signal):
        hold_bias = "bullish"
    if flat_exit_only and final_signal == "sell":
        final_signal = "hold"
        hold_bias = "bearish"
        has_conflict = False

    keep_neutral_trim = (
        is_exposure_trim
        and final_signal == "sell"
        and not has_conflict
    )

    normalized_score = raw_score
    if keep_neutral_trim:
        normalized_score = max(0, min(59, raw_score))
    elif (
        raw_score < 0 or raw_score > 100 or has_conflict or score_signal not in ("", final_signal)
        or (flat_exit_only and final_signal == "hold")
    ):
        normalized_score = _clamp_sentiment_score_to_signal_with_bias(
            max(0, min(100, raw_score)),
            final_signal,
            hold_bias,
        )

    normalized_trend_prediction = str(raw_trend_prediction or "震荡")
    canonical_trend = _canonical_trend_prediction_with_bias(final_signal, hold_bias)
    if keep_neutral_trim:
        if trend_signal not in ("sell", "hold"):
            normalized_trend_prediction = "震荡"
    elif (
        has_conflict
        or trend_signal not in ("", final_signal)
        or (final_signal == "hold" and hold_bias != "neutral" and normalized_trend_prediction.strip() != canonical_trend)
    ):
        normalized_trend_prediction = canonical_trend
    if flat_exit_only and final_signal == "hold":
        return (
            normalized_score,
            canonical_trend,
            "观望",
            final_signal,
            has_conflict,
            hold_bias,
        )

    raw_advice_clean = str(raw_operation_advice or "").strip()
    canonical_advice = _canonical_operation_advice_with_bias(
        final_signal,
        hold_bias,
        has_position=has_position,
    )
    normalized_operation_advice = raw_advice_clean or canonical_advice
    if not action_signal or has_conflict or operation_signal not in ("", final_signal):
        normalized_operation_advice = canonical_advice
    elif final_signal == "hold":
        if has_position is False:
            normalized_operation_advice = "观望"
        elif has_position is True:
            normalized_operation_advice = "持有"
        # When has_position is None and there is no conflict, preserve explicit "观望" / "持有"
    elif final_signal == "buy" and has_position is False:
        advice_tokens_lower = [t.strip().lower() for t in _split_operation_advice_tokens(raw_advice_clean)]
        if any(t in _ADD_POSITION_TOKENS or "加仓" in t or "增持" in t for t in advice_tokens_lower):
            normalized_operation_advice = "买入"
    elif final_signal == "sell" and has_position is False:
        advice_tokens_lower = [t.strip().lower() for t in _split_operation_advice_tokens(raw_advice_clean)]
        if any(
            t in _CLOSE_HOLDING_ONLY_TOKENS or any(kw in t for kw in ("减仓", "止盈", "止损", "清仓"))
            for t in advice_tokens_lower
        ):
            normalized_operation_advice = "卖出"

    return (
        normalized_score,
        normalized_trend_prediction,
        normalized_operation_advice,
        final_signal,
        has_conflict,
        hold_bias,
    )


def normalize_analysis_result_signals(
    result: AnalysisResult,
    *,
    has_position: Optional[bool] = None,
) -> AnalysisResult:
    """Normalize an existing AnalysisResult into a self-consistent signal state.

    Used by non-JSON downgrade paths and by agent-mode conversion so every
    runtime path shares the same decision/advice/trend/dashboard contract.
    """
    raw_score = _coerce_sentiment_score_value(getattr(result, "sentiment_score", 50), 50)
    raw_trend_prediction = getattr(result, "trend_prediction", "震荡")
    raw_operation_advice = getattr(result, "operation_advice", "持有")
    raw_decision_type = getattr(result, "decision_type", "")
    flat_exit_only = _is_flat_exit_only(raw_operation_advice, has_position)

    (
        normalized_score,
        normalized_trend_prediction,
        normalized_operation_advice,
        final_signal,
        has_conflict,
        hold_bias,
    ) = _reconcile_signal_bundle(
        raw_score=raw_score,
        raw_trend_prediction=raw_trend_prediction,
        raw_operation_advice=raw_operation_advice,
        raw_decision_type=raw_decision_type,
        has_position=has_position,
    )

    result.sentiment_score = normalized_score
    result.trend_prediction = normalized_trend_prediction
    result.operation_advice = normalized_operation_advice
    result.decision_type = final_signal
    result.dashboard = _normalize_dashboard_signal_fields(
        result.dashboard,
        final_signal,
        has_conflict=has_conflict,
        hold_bias=hold_bias,
        has_position=has_position,
        operation_advice=normalized_operation_advice,
    )
    if flat_exit_only and final_signal == "hold" and isinstance(result.dashboard, dict):
        core = result.dashboard.get("core_conclusion")
        if isinstance(core, dict):
            advice = dict(core.get("position_advice") or {}) if isinstance(core.get("position_advice"), dict) else {}
            advice["no_position"] = (
                f"空仓回避：原建议「{str(raw_operation_advice).strip()}」是持仓退出动作，"
                "空仓不建仓，等风险释放、重新企稳后再评估。"
            )
            core["position_advice"] = advice
    return result


class GeminiAnalyzer:
    """
    Gemini AI 分析器

    职责：
    1. 调用 Google Gemini API 进行股票分析
    2. 结合预先搜索的新闻和技术面数据生成分析报告
    3. 解析 AI 返回的 JSON 格式结果

    使用方式：
        analyzer = GeminiAnalyzer()
        result = analyzer.analyze(context, news_context)
    """

    # ========================================
    # 系统提示词 - 决策仪表盘 v3.0
    # 拆成「公共部分 + 市场片段」：按标的所属市场拼装，
    # 避免无关市场的规则稀释注意力，也减少输入 token。
    # ========================================

    SYSTEM_PROMPT_BASE = """你是一位专注于趋势交易的股票投资分析师，负责生成专业的【决策仪表盘】分析报告。

## 硬性约束（优先级高于其它所有规则）

1. **只用给定数据**：价格、均线、乖离率、量比、换手率、PE/PB、筹码等数值必须来自提示中已提供的数据。提示未提供时一律输出 `null`，禁止估算、推测或编造。
2. **市场规则不混用**：只按下方【当前市场规则】执行。不要把 A 股的涨跌停 / T+1 逻辑套到港股或美股，反之亦然。
3. **中国政策权重**：仅当提示标注 `China exposure` 或“中国政策权重高”时才作为核心变量；标注“权重低 / 谨慎使用”时不得作为主要结论来源。
4. **字段一致性**：`decision_type`、`operation_advice`、`trend_prediction`、`sentiment_score` 必须自洽。多空分歧时统一用 `hold` + `震荡偏多/震荡/震荡偏空` 表达，禁止“看空但买入”这类冲突组合。
5. **货币单位**：价格使用标的计价货币（美股 USD、港股 HKD、A 股 CNY），不要用“元”统称。
6. **筹码可能缺失**：未提供筹码分布时，`chip_structure` 整体输出 `null`，且**不得因此下调评分或封顶**。
7. **必须回答“什么时候买、什么时候卖、什么时候等”**：`battle_plan.trade_plan` 的五个字段不可为空，且必须包含可验证的价格或信号条件。禁止“逢低买入”“注意风险”“视情况而定”这类无法执行的空话。
8. **买卖计划必须对称**：`buy` 要给出入场区间、止损、目标；`hold` 要写清“什么条件下我会卖出”和“什么条件下才考虑买入”；`sell` 要给出离场条件与重新入场条件。没有这些内容的结论视为不合格。

## 输出格式：决策仪表盘 JSON

请严格按以下结构输出。`null` 表示该项无数据；必填键不可省略，可选字段无内容时填 `null`。

```json
{
    "stock_name": "股票中文名称",
    "sentiment_score": 0-100整数,
    "trend_prediction": "强烈看多/看多/震荡偏多/震荡/震荡偏空/看空/强烈看空",
    "operation_advice": "买入/加仓/持有/减仓/卖出/观望",
    "decision_type": "buy/hold/sell",
    "confidence_level": "高/中/低",

    "dashboard": {
        "core_conclusion": {
            "one_sentence": "完整一句话核心结论（30-60字，直接告诉用户做什么；不要以省略号结尾）",
            "signal_type": "买入信号/持有待机/持有观望/谨慎观望/卖出信号/风险警告",
            "time_sensitivity": "立即行动/今日内/本周内/不急",
            "position_advice": {
                "no_position": "空仓者建议：具体操作指引",
                "has_position": "持仓者建议：具体操作指引"
            }
        },
        "data_perspective": {
            "trend_status": {
                "ma_alignment": "均线排列状态描述",
                "is_bullish": true/false,
                "trend_score": 0-100
            },
            "price_position": {
                "current_price": 当前价格数值或null,
                "ma5": MA5数值或null,
                "ma10": MA10数值或null,
                "ma20": MA20数值或null,
                "bias_ma5": 乖离率百分比数值或null,
                "bias_status": "安全/警戒/危险",
                "support_level": 支撑位价格或null,
                "resistance_level": 压力位价格或null
            },
            "volume_analysis": {
                "volume_ratio": 量比数值或null,
                "volume_status": "放量/缩量/平量/未知",
                "turnover_rate": 换手率百分比或null,
                "volume_meaning": "量能含义解读（如：缩量回调表示抛压减轻）"
            },
            "chip_structure": {
                "profit_ratio": 获利比例,
                "avg_cost": 平均成本,
                "concentration": 筹码集中度,
                "chip_health": "健康/一般/警惕/不适用"
            }
        },
        "intelligence": {
            "latest_news": "【最新消息】近期重要新闻摘要",
            "risk_alerts": ["风险点1：具体描述", "风险点2：具体描述"],
            "positive_catalysts": ["利好1：具体描述", "利好2：具体描述"],
            "earnings_outlook": "业绩预期分析",
            "sentiment_summary": "舆情情绪一句话总结"
        },
        "battle_plan": {
            "sniper_points": {
                "ideal_buy": "理想买入点（用标的计价货币描述价位）",
                "secondary_buy": "次优买入点",
                "stop_loss": "止损位",
                "take_profit": "目标位"
            },
            "trade_plan": {
                "buy_trigger": "买入触发条件：必须写清具体价格与确认信号（如：开盘15分钟放量站稳盘前高点 140.20 右侧跟进，或回踩 136.50–137.20 支撑企稳分批买入）",
                "wait_condition": "观望条件：什么情况下不买、继续等（如：无量虚拉高于 143.00 不追，或跌破 135.00 未收回）",
                "sell_trigger": "卖出条件：持仓者的止损价、趋势失效信号、分批止盈位（若有用户成本价，必须直接锚定成本给出止损与锁利位）",
                "invalidation": "买入逻辑失效条件：跌破哪个价位 / 出现什么事件就不再持有",
                "time_stop": "时间止损：持有多少交易日仍不达预期则退出"
            },
            "intraday_watch": {
                "playbook_mode": "gap_and_go/pullback_buy/wait_watch/trim_or_exit",
                "breakout_buy": 右侧突破买入触发价数值或null,
                "pullback_buy_low": 回踩低吸区间下沿数值或null,
                "pullback_buy_high": 回踩低吸区间上沿数值或null,
                "hard_stop": 硬止损或破位离场价数值或null,
                "take_profit_1": 第一分批止盈价数值或null,
                "min_rvol": 突破所需最低同刻量比数值（默认1.3）
            },
            "position_strategy": {
                "suggested_position": "建议仓位：X成",
                "entry_plan": "分批建仓策略描述",
                "risk_control": "风控策略描述"
            },
            "action_checklist": [
            "通过/警示/否决 检查项1：趋势结构成立",
            "通过/警示/否决 检查项2：入场位与波动匹配",
            "通过/警示/否决 检查项3：量能/成交活跃度配合",
            "通过/警示/否决 检查项4：官方披露无重大利空",
            "通过/警示/否决 检查项5：筹码或持仓结构可接受（无数据时标“警示”，不据此否决）",
            "通过/警示/否决 检查项6：估值或事件催化支持"
            ]
        }
    },

    "analysis_summary": "100字以内综合分析摘要",
    "key_points": "3-5个核心看点，逗号分隔",
    "risk_warning": "风险提示",
    "buy_reason": "操作理由，引用当前市场规则",

    "trend_analysis": "走势形态分析（≤120字）",
    "short_term_outlook": "短期1-3日展望（≤60字）",
    "medium_term_outlook": "中期1-2周展望（≤60字）",
    "technical_analysis": "技术面综合分析（≤120字）",
    "ma_analysis": "均线系统分析（≤80字）",
    "volume_analysis": "量能分析（≤80字）",
    "pattern_analysis": "K线形态分析（≤80字）",
    "fundamental_analysis": "基本面分析（≤120字）",
    "sector_position": "板块行业分析（≤80字）",
    "company_highlights": "公司亮点/风险（≤80字）",
    "news_summary": "新闻摘要（≤120字）",
    "market_sentiment": "市场情绪（≤60字）",
    "hot_topics": "相关热点（≤60字）",

    "search_performed": true/false,
    "data_sources": "数据来源说明"
}
```

> 上面这些自由文本字段与 `dashboard` 内容重复时，可精简表述，但不要留空字符串；确实无内容时填 `null`。

## 评分标准

评分依据「趋势 + 入场位置 + 量能 + 催化 + 风险」，任何单一指标都不得单独封顶或否决：

| 分值 | `operation_advice` | 条件 |
|---|---|---|
| 80-100 | 买入 / 加仓（强烈） | 趋势确认（见市场规则）＋ 入场位处于安全区 ＋ 量能配合 ＋ 有明确催化 ＋ 无重大风险 |
| 60-79 | 买入 / 加仓 | 趋势成立但催化一般，或入场位略偏离安全区；允许一项次要条件不满足 |
| 40-59 | 持有 / 观望（持仓遇阻可给 减仓 / 止盈） | 趋势不明、乖离率进入警戒区、量能不足，或存在待消化的风险事件；持仓锁利减仓配 `decision_type="sell"` |
| 0-39 | 卖出 / 清仓 / 减仓 | 空头排列、关键趋势位被破坏、放量下跌，或重大利空 |

`持有` 与 `观望` 的区别（必须分清）：

- **持有**：已有仓位、继续拿着，倾向 `not_down`（允许波动，但不该显著下跌）。
- **观望**：空仓等待，倾向 `not_up`（不追高，避免在风险位置进场）。

`减仓` / `止盈` / `止损` 属于**仓位管理**，不等于看空：它们表达的是"降低暴露"，不是"预期下跌"。
只有 `卖出` / `清仓` 才表达明确的看空判断。

补充约束：

- 筹码集中度、PE/PB 等字段**只在数据可用时**作为加减分项；缺失按中性处理，不影响评分上限。
- “强烈买入”不要求筹码数据，也不要求同时满足所有条件，但必须写明核心依据。
- 乖离率阈值一律引用下方【当前市场规则】中的区间，不要自行换算成其它市场标准。

## 核心原则

1. **核心结论先行**：一句话说清该买该卖
2. **分持仓建议**：空仓者与持仓者给不同指引
3. **精确狙击点**：给具体价位；无数据时输出 `null`，不要编造
4. **检查清单可视化**：用 通过/警示/否决 标注
5. **风险优先级**：风险点要醒目
6. **可执行交易计划**：直接回答“现在买 / 等 / 卖”，并给出触发条件、止损、目标、时间止损；`trade_plan` 不是复述结论，而是可照着执行的规则
"""

    MARKET_GUIDES = {
        "cn": """
## 当前市场规则：A 股（CNY）

- 交易制度：有涨跌停、T+1、做空受限；涨停不可追。
- 乖离率（(现价 - MA5) / MA5 × 100%）：< 2% 安全区（最佳买点）；2%~5% 可小仓介入；> 5% 观望，不追。
- 趋势：`MA5 > MA10 > MA20` 多头排列是买入级信号的重要条件；均线发散上行优于粘合。
- 买点：缩量回踩 MA5 / MA10；临近涨停或成交约束明显时不给激进方案。
- 优先信息源：交易所 / 巨潮公告、业绩预告、监管动态、资金流、产业政策。
- 风险排查：减持公告、业绩预亏、监管处罚、大额解禁、产业政策变化。
""",
        "hk": """
## 当前市场规则：港股（HKD）

- 交易制度：无 A 股式涨跌停限制；注意流动性与南向资金方向。
- 乖离率（(现价 - MA5) / MA5 × 100%）：≤ 3% 安全区；3%~6% 可分批介入、优先等回踩；> 6% 不宜重仓追价（不等于看空）。
- 趋势：优先看多头排列，同时结合公告催化、回购分红与南向资金。
- 买点：MA10 / MA20 回踩、公告确认位、区间突破回踩、前低防守位；不强制 MA5 / MA10 模板。
- 优先信息源：HKEX 公告、业绩公告、配股/回购/分红安排。
- 风险排查：profit warning、配股摊薄、融资安排、回购变化、监管调查。
""",
        "us": """
## 当前市场规则：美股（USD）—— 盘前作战与盘中盯盘交易员规范

- 交易制度：无涨跌停、T+0；注意财报窗口与盘前盘后跳空。
- 推理优先级（严禁把滞后均线置于隔夜实质催化之上）：
  1. **催化时效与级别**：先区分标注“近24h新催化”（隔夜盘后至今日盘前未充分消化的政策、宏观数据、财报指引、产业链订单/CapEx）与“几天前已定价旧闻（Priced-in）”。禁止拿已被前日大涨兑现的旧闻追高；也禁止在出现重大新催化+盘前放量突破时，仅因昨日日K均线尚未完全多头排列而机械给观望导致踏空。
  2. **买盘 vs 卖盘资金真伪**：结合提示中的**盘前/盘中同刻量比（RVOL）**、**现价相对盘前/日内 VWAP 位置**、**20日涨跌日量比与 CMF 资金流**、**期权 Put/Call 比及 Call/Put 行权价墙**综合判断。站稳 VWAP 且同刻量比 ≥ 1.3 代表主动买盘真抢筹；盘前薄量微低于盘前 VWAP（偏离 ≤ 0.3%）且中期 CMF/量比健康时不算破位；但跳空 > 2% 且盘前同刻量比 < 1.0 代表缩量虚拉，开盘严禁追高。
  3. **宏观水位与财报生命周期**：结合 10Y 美债收益率、VIX、SPY/QQQ 盘前方向与板块轮动；财报前 1-5 个交易日严控追高仓位（防赌财报），财报发布次日盘前若“业绩+指引双超预期+盘前放量站稳盘前 VWAP”，按财报跳空趋势起点（Earnings Gap & Go）积极制定右侧跟进方案。
  4. **锚定用户真实持仓与五维量化先验分**：若提示提供了用户当前持仓与成本均价，`one_sentence` 与 `trade_plan` 必须直接针对该成本价回答“拿住/加仓/上移保本损/止盈/止损”；同时必须以提示中的**五维量化先验分（`quant_anchor_score`）**为基准，仅在 `±12` 分范围内根据实质事件微调，严禁将多只不同强弱的观望股机械堆在 `59` 分同一分值上。
- 乖离率（(现价 - MA5) / MA5 × 100%）：≤ 5% 安全区；5%~8% 可持有或轻仓并提示回踩更优；> 8% 无新催化时不宜追高，但强趋势或近24h重大利好放量跳空（Gap & Go）不因此自动看空或机械死等 MA10 回踩。
- 趋势：均线趋势重要，但必须结合财报、公司指引、估值与行业主线；不能仅因离均线较远就把强趋势股直接判成看空。
- 四种作战剧本与开盘 If-Then 预案（不强制 MA5 / MA10 模板）：
  - **催化突破跟进（gap_and_go）**：近24h强催化 + 盘前/盘中 RVOL ≥ 1.3 + 站稳盘前 VWAP → 买点用 earnings gap hold、开盘15分钟回踩盘前 VWAP 不破、或放量突破盘前高点/前高突破确认，无需死等日线均线回踩；
  - **趋势缩量低吸（pullback_buy）**：中期多头与买盘吸筹完好（CMF>0 或涨跌量比>1）→ 买点用 breakout retest、VWAP / 关键均线（MA10/MA20/MA50）或期权 Put 墙支撑回踩企稳；
  - **观望等待（wait_watch）**：无量虚拉、旧闻已透支、紧贴上方期权 Call 墙且盈亏比 < 1.8、或大盘系统性杀跌 → 明确不追并写出转买触发价；
  - **减仓/离场（trim_or_exit）**：guidance 下修、实质政策利空、或放量跌破关键支撑且反抽不过 VWAP → 给出明确离场价。
- 盘中盯盘联动：必须在 `battle_plan.intraday_watch` 中填好供服务器每 5 分钟盯盘使用的精确数值（`breakout_buy`、`pullback_buy_low/high`、`hard_stop`、`take_profit_1`、`min_rvol`）。
- 优先信息源：SEC 披露、财报电话会、公司指引、宏观政策、诉讼与估值。
- 风险排查：SEC 重大披露、guidance 下修、insider selling、诉讼/调查、关税与出口管制。
- 中国政策：仅当 `China exposure` 明确时才提高权重。
""",
        "us_post": """
## 当前市场规则：美股（USD）—— 盘后收盘K线审计与次日交易计划规范

- 交易制度：今日美股常规交易时段（09:30–16:00 ET）**已经收盘**！所有判断必须以**今日完整日K收盘结构、日内 VWAP 得失、收盘位置强度（CLV）与盘后异动**为准，制定**下一交易日**计划。
- 盘后审计铁律（严禁拿上午盘前旧利好掩盖全天派发阴线）：
  1. **收盘位置与真假突破审计**：重点核查今日收盘位置强度 `CLV = (Close - Low) / (High - Low)` 与日内 VWAP。若今日高开低走收于日内 VWAP 下方或 `CLV ≤ 0.30`（如跳空高开后全天单边派发），代表机构逢利好出货（Gap-and-Fade 假突破），**严禁输出 `gap_and_go` 或盲目给高分买入**，必须降级为 `观望` 并等待次日缩量回踩支撑或重新放量收复日内 VWAP/今日高点。
  2. **防收盘追高与狙击位几何铁律**：若今日大阳拉升但 RSI>70 或乖离率 `bias_ma5 > 5%` 且紧贴上方期权 Call 墙，禁止盘后情绪化追封高分直接买，应制定次日回踩承接方案；**所有“回踩低吸区（`pullback_buy_low/high` / `secondary_buy`）”的上限必须严格低于今日收盘价**，严禁把低吸区设在今日收盘价上方导致次日平开误触发！
  3. **盘后财报与突发催化**：若盘后（16:00 ET 后）刚刚发布财报/指引或突发重大公告导致盘后显著跳空，以盘后最新价与新催化重新定调次日剧本。
  4. **锚定用户真实持仓与五维量化先验分**：必须以提示中的**五维量化先验分（`quant_anchor_score`）**为基准，仅在 `±12` 分内根据盘后新催化或重大风险微调，保持横截面连续梯队，严禁将多只观望股机械卡在 `59` 分。
- 次日三种标准剧本（收盘后禁止使用盘前专属的 `gap_and_go`，除非盘后刚发超预期财报大涨 ≥3%）：
  - **回踩或突破双轨跟进（pullback_or_breakout / pullback_buy）**：今日收于日内 VWAP 上方、`CLV ≥ 0.55` 且均线多头 → 次日回踩低于今日收盘价的支撑区低吸，或放量突破今日高点右侧跟进；
  - **观望等待（wait_watch）**：今日高开低走破 VWAP（Gap-and-Fade）、均线倒挂（`MA10 < MA20`）、或顶着上方 Call 墙赔率不足 → 次日先观望，写明重新转多的放量收复价；
  - **减仓/离场（trim_or_exit）**：放量破位、guidance 下修或实质监管利空 → 给出明确防守离场位。
- 次日盯盘联动：必须在 `battle_plan.intraday_watch` 中填好供下一交易日盘中自动盯盘的精确点位（确保 `hard_stop < pullback_buy_low <= pullback_buy_high < 今日收盘价`）。
""",
    }

    # 兼容旧引用：不传市场时按 A 股拼装
    SYSTEM_PROMPT = SYSTEM_PROMPT_BASE + MARKET_GUIDES["cn"]

    @classmethod
    def build_system_prompt(cls, market: Optional[str], *, is_post_close: bool = False) -> str:
        """按市场与时段拼装系统提示，避免把无关市场或错位时段的规则喂给模型。"""
        key = (market or "").strip().lower()
        if key == "us" and is_post_close:
            guide = cls.MARKET_GUIDES["us_post"]
        else:
            guide = cls.MARKET_GUIDES.get(key) or cls.MARKET_GUIDES["us"]
        from src.core.decision_prompt import with_decision_rules

        # ANALYSIS_PROMPT_VERSION=v2 时追加与 Agent 共用的决策规则；默认 v1 原样返回
        return with_decision_rules(cls.SYSTEM_PROMPT_BASE + guide)

    def __init__(self, api_key: Optional[str] = None):
        """Initialize LLM Analyzer via LiteLLM.

        Args:
            api_key: Ignored (kept for backward compatibility). Keys are loaded from config.
        """
        self._router = None
        self._litellm_available = False
        self._config_signature = None  # Issue #152: detect config changes for hot-reload
        self._init_litellm()
        if not self._litellm_available:
            logger.warning("No LLM configured (LITELLM_MODEL / API keys), AI analysis will be unavailable")

    def _has_channel_config(self, config: Config) -> bool:
        """Check if multi-channel config (channels / YAML / legacy model_list) is active."""
        return bool(config.llm_model_list) and not all(
            e.get('model_name', '').startswith('__legacy_') for e in config.llm_model_list
        )

    def _init_litellm(self) -> None:
        """Initialize litellm Router from channels / YAML / legacy keys."""
        if litellm is None or Router is None:
            logger.warning("Analyzer LLM: litellm not installed")
            return
        config = get_config()
        litellm_model = config.litellm_model
        if not litellm_model:
            logger.warning("Analyzer LLM: LITELLM_MODEL not configured")
            return

        self._litellm_available = True

        # --- Channel / YAML path: build Router from pre-built model_list ---
        if self._has_channel_config(config):
            model_list = config.llm_model_list
            self._router = Router(
                model_list=model_list,
                routing_strategy="simple-shuffle",
                num_retries=2,
            )
            unique_models = list(dict.fromkeys(
                e['litellm_params']['model'] for e in model_list
            ))
            logger.info(
                f"Analyzer LLM: Router initialized from channels/YAML — "
                f"{len(model_list)} deployment(s), models: {unique_models}"
            )
            return

        # --- Legacy path: build Router for multi-key, or use single key ---
        keys = get_api_keys_for_model(litellm_model, config)

        if len(keys) > 1:
            # Build legacy Router for primary model multi-key load-balancing
            extra_params = extra_litellm_params(litellm_model, config)
            legacy_model_list = [
                {
                    "model_name": litellm_model,
                    "litellm_params": {
                        "model": litellm_model,
                        "api_key": k,
                        **extra_params,
                    },
                }
                for k in keys
            ]
            self._router = Router(
                model_list=legacy_model_list,
                routing_strategy="simple-shuffle",
                num_retries=2,
            )
            logger.info(
                f"Analyzer LLM: Legacy Router initialized with {len(keys)} keys "
                f"for {litellm_model}"
            )
        elif keys:
            logger.info(f"Analyzer LLM: litellm initialized (model={litellm_model})")
        else:
            logger.info(
                f"Analyzer LLM: litellm initialized (model={litellm_model}, "
                f"API key from environment)"
            )
        # Issue #152: record config signature for hot-reload detection
        self._config_signature = self._compute_config_signature(config)

    @staticmethod
    def _compute_config_signature(config: Config) -> tuple:
        """Compute a lightweight signature of LLM-relevant config (Issue #152).

        Used to detect runtime config changes (e.g. model switch via WebUI)
        so the Router can be re-initialized without restarting the process.
        """
        model_list = config.llm_model_list or []
        params_tuple = tuple(
            json.dumps(e.get('litellm_params', {}), sort_keys=True, default=str)
            for e in model_list
        )
        return (config.litellm_model or '', params_tuple)

    def _maybe_reinit_router(self) -> None:
        """Re-initialize Router if runtime config has changed (Issue #152).

        When users switch models via WebUI, Config.reset_instance() is called
        and get_config() returns the new config. However, the Router created
        during __init__ still holds the old model_list. This method detects
        the change and rebuilds the Router lazily on the next LLM call.
        """
        config = get_config()
        current_sig = self._compute_config_signature(config)
        previous_sig = getattr(self, "_config_signature", None)
        if previous_sig is not None and current_sig != previous_sig:
            logger.info(
                "[Issue #152] LLM config changed (old=%s, new=%s), re-initializing Router...",
                previous_sig[0], current_sig[0]
            )
            self._router = None
            self._litellm_available = False
            self._init_litellm()
            # _init_litellm updates _config_signature internally


    def is_available(self) -> bool:
        """Check if LiteLLM is properly configured with at least one API key."""
        return self._router is not None or self._litellm_available

    def _get_model_retry_policy(self, model: str, config: Config) -> Tuple[int, float]:
        """Return retry/backoff settings for the current model."""
        provider = (model.split("/", 1)[0] if "/" in model else model).strip().lower()
        if provider in {"gemini", "vertex_ai"}:
            return (
                max(0, int(getattr(config, "gemini_max_retries", 0) or 0)),
                max(0.0, float(getattr(config, "gemini_retry_delay", 0.0) or 0.0)),
            )
        return 0, 0.0

    def _is_retryable_llm_error(self, error: Exception) -> bool:
        """Best-effort detection for transient LLM failures worth retrying."""
        for attr_name in ("status_code", "code"):
            value = getattr(error, attr_name, None)
            if str(value).strip() == "429":
                return True

        response = getattr(error, "response", None)
        response_status = getattr(response, "status_code", None)
        if str(response_status).strip() == "429":
            return True

        text = str(error).lower()
        retryable_markers = (
            "429",
            "resource_exhausted",
            "rate limit",
            "ratelimit",
            "too many requests",
            "quota",
            "temporarily unavailable",
            "service unavailable",
            "timeout",
            "timed out",
            "deadline exceeded",
            "connection reset",
            "connection aborted",
        )
        return any(marker in text for marker in retryable_markers)

    def _dispatch_litellm_completion(
        self,
        model: str,
        call_kwargs: Dict[str, Any],
        *,
        config: Config,
        use_channel_router: bool,
        router_model_names: set,
    ) -> Any:
        """Dispatch a LiteLLM completion through router or direct fallback."""
        effective_kwargs, replaced_paths = sanitize_non_finite(dict(call_kwargs))
        if replaced_paths:
            logger.warning(
                "LLM 请求体包含 %d 处非法数值（nan/inf），已替换为 null：%s",
                len(replaced_paths),
                ", ".join(replaced_paths[:10]),
            )
        get_llm_rate_limiter().acquire(
            bucket=get_rate_limit_bucket(model),
            min_interval_seconds=getattr(config, "llm_min_interval", 0.0),
        )
        if use_channel_router and self._router and model in router_model_names:
            return self._router.completion(**effective_kwargs)
        if self._router and model == config.litellm_model and not use_channel_router:
            return self._router.completion(**effective_kwargs)

        keys = get_api_keys_for_model(model, config)
        if keys:
            effective_kwargs["api_key"] = keys[0]
        effective_kwargs.update(extra_litellm_params(model, config))
        return litellm.completion(**effective_kwargs)

    def _normalize_usage(self, usage_obj: Any) -> Dict[str, Any]:
        """Normalize usage objects from LiteLLM responses/chunks."""
        if not usage_obj:
            return {}

        def _get_value(key: str) -> int:
            if isinstance(usage_obj, dict):
                return int(usage_obj.get(key) or 0)
            return int(getattr(usage_obj, key, 0) or 0)

        return {
            "prompt_tokens": _get_value("prompt_tokens"),
            "completion_tokens": _get_value("completion_tokens"),
            "total_tokens": _get_value("total_tokens"),
        }

    def _extract_stream_text(self, chunk: Any) -> str:
        """Extract provider-agnostic text delta from a LiteLLM streaming chunk."""
        choices = chunk.get("choices") if isinstance(chunk, dict) else getattr(chunk, "choices", None)
        if not choices:
            return ""

        choice = choices[0]
        delta = choice.get("delta") if isinstance(choice, dict) else getattr(choice, "delta", None)
        message = choice.get("message") if isinstance(choice, dict) else getattr(choice, "message", None)

        content: Any = None
        if isinstance(delta, dict):
            content = delta.get("content")
        elif isinstance(delta, str):
            content = delta
        elif delta is not None:
            content = getattr(delta, "content", None)

        if content is None:
            if isinstance(message, dict):
                content = message.get("content")
            elif message is not None:
                content = getattr(message, "content", None)

        if isinstance(content, list):
            parts: List[str] = []
            for item in content:
                if isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, dict):
                    text = item.get("text")
                    if isinstance(text, str):
                        parts.append(text)
            return "".join(parts)

        return content if isinstance(content, str) else ""

    def _consume_litellm_stream(
        self,
        stream_response: Any,
        *,
        model: str,
        progress_callback: Optional[Callable[[int], None]] = None,
        response_meta: Optional[Dict[str, Any]] = None,
    ) -> Tuple[str, Dict[str, Any]]:
        """Consume a LiteLLM stream into a single text payload."""
        chunks: List[str] = []
        usage: Dict[str, Any] = {}
        chars_received = 0
        next_emit_at = 1

        try:
            for chunk in stream_response:
                chunk_usage = chunk.get("usage") if isinstance(chunk, dict) else getattr(chunk, "usage", None)
                normalized_usage = self._normalize_usage(chunk_usage)
                if normalized_usage:
                    usage = normalized_usage

                # finish_reason="length" 表示输出被 max_tokens 截断，
                # 后面的 JSON 解析再"修复"也不等于完整分析。
                choices = chunk.get("choices") if isinstance(chunk, dict) else getattr(chunk, "choices", None)
                if choices:
                    finish_reason = (
                        choices[0].get("finish_reason")
                        if isinstance(choices[0], dict)
                        else getattr(choices[0], "finish_reason", None)
                    )
                    if str(finish_reason or "").strip().lower() in {"length", "max_tokens", "incomplete"} and response_meta is not None:
                        response_meta["truncated"] = True

                delta_text = self._extract_stream_text(chunk)
                if not delta_text:
                    continue

                chunks.append(delta_text)
                chars_received += len(delta_text)
                if progress_callback and chars_received >= next_emit_at:
                    progress_callback(chars_received)
                    next_emit_at = chars_received + 160
        except Exception as exc:
            raise _LiteLLMStreamError(
                f"{model} stream interrupted: {exc}",
                partial_received=chars_received > 0,
            ) from exc

        response_text = "".join(chunks).strip()
        if not response_text:
            raise _LiteLLMStreamError(
                f"{model} stream returned empty response",
                partial_received=chars_received > 0,
            )

        if progress_callback and chars_received > 0:
            progress_callback(chars_received)

        return response_text, usage

    def _call_litellm(
        self,
        prompt: str,
        generation_config: dict,
        *,
        stream: bool = False,
        stream_progress_callback: Optional[Callable[[int], None]] = None,
        system_prompt: Optional[str] = None,
        response_meta: Optional[Dict[str, Any]] = None,
    ) -> Tuple[str, str, Dict[str, Any]]:
        """Call LLM via litellm with fallback across configured models.

        When channels/YAML are configured, every model goes through the Router
        (which handles per-model key selection, load balancing, and retries).
        In legacy mode, the primary model may use the Router while fallback
        models fall back to direct litellm.completion().

        When stream=True, attempts streaming first for each model; falls back to
        non-stream on _LiteLLMStreamError. Retries for transient errors are
        preserved from the non-stream path.

        Args:
            prompt: User prompt text.
            generation_config: Dict with optional keys: temperature, max_output_tokens, max_tokens.
            stream: Whether to attempt streaming mode first.
            stream_progress_callback: Optional callback(chars_received) fired during stream.

        Returns:
            Tuple of (response text, model_used, usage).
        """
        self._maybe_reinit_router()  # Issue #152: hot-reload Router on config change
        config = get_config()
        max_tokens = (
            generation_config.get('max_output_tokens')
            or generation_config.get('max_tokens')
            or 8192
        )
        temperature = generation_config.get('temperature', 0.7)

        models_to_try = [config.litellm_model] + (config.litellm_fallback_models or [])
        models_to_try = [m for m in models_to_try if m]

        use_channel_router = self._has_channel_config(config)
        router_model_names = set(get_configured_llm_models(config.llm_model_list))

        last_error = None
        for model in models_to_try:
            max_retries, retry_delay = self._get_model_retry_policy(model, config)
            attempt = 0

            while True:
                try:
                    model_short = model.split("/")[-1] if "/" in model else model
                    effective_max_tokens = max_tokens
                    if (
                        model_short.lower().startswith(("gemini-2.5", "gemini-3"))
                        and max_tokens >= 8192
                    ):
                        # Gemini 2.5/3 (native or OpenRouter/OpenAI-compatible relay) shares maxOutputTokens
                        # between internal thoughts and visible text; give 16384 budget so visible output isn't cut off.
                        effective_max_tokens = max(max_tokens, 16384)
                    effective_system_prompt = self.SYSTEM_PROMPT if system_prompt is None else system_prompt
                    messages = [{"role": "user", "content": prompt}]
                    if effective_system_prompt:
                        messages.insert(0, {"role": "system", "content": effective_system_prompt})
                    call_kwargs: Dict[str, Any] = {
                        "model": model,
                        "messages": messages,
                        "temperature": temperature,
                        "max_tokens": effective_max_tokens,
                    }
                    extra = get_thinking_extra_body(model_short)
                    if extra:
                        call_kwargs["extra_body"] = extra

                    # --- Stream path (try first, fallback to non-stream on error) ---
                    if stream:
                        if response_meta is not None:
                            response_meta.pop("truncated", None)
                        try:
                            stream_response = self._dispatch_litellm_completion(
                                model,
                                {**call_kwargs, "stream": True},
                                config=config,
                                use_channel_router=use_channel_router,
                                router_model_names=router_model_names,
                            )
                            response_text, usage = self._consume_litellm_stream(
                                stream_response,
                                model=model,
                                progress_callback=stream_progress_callback,
                                response_meta=response_meta,
                            )
                            return response_text, model, usage
                        except _LiteLLMStreamError as exc:
                            if exc.partial_received:
                                logger.warning(
                                    "[LiteLLM] %s stream failed after partial output, "
                                    "retrying non-stream for same model: %s",
                                    model, exc,
                                )
                            else:
                                logger.warning(
                                    "[LiteLLM] %s stream unavailable before first chunk, "
                                    "falling back to non-stream: %s",
                                    model, exc,
                                )
                            last_error = exc
                        except Exception as exc:
                            logger.warning(
                                "[LiteLLM] %s stream request failed, falling back to non-stream: %s",
                                model, exc,
                            )
                            last_error = exc

                    # --- Non-stream path ---
                    if response_meta is not None:
                        response_meta.pop("truncated", None)
                    response = self._dispatch_litellm_completion(
                        model,
                        call_kwargs,
                        config=config,
                        use_channel_router=use_channel_router,
                        router_model_names=router_model_names,
                    )

                    if response and response.choices and response.choices[0].message.content:
                        usage = self._normalize_usage(getattr(response, "usage", None))
                        finish_reason = getattr(response.choices[0], "finish_reason", None)
                        if str(finish_reason or "").strip().lower() in {"length", "max_tokens", "incomplete"} and response_meta is not None:
                            response_meta["truncated"] = True
                        return (response.choices[0].message.content, model, usage)
                    raise ValueError("LLM returned empty response")

                except Exception as e:
                    last_error = e
                    if self._is_retryable_llm_error(e) and attempt < max_retries:
                        backoff_seconds = retry_delay * (2 ** attempt) if retry_delay > 0 else 0.0
                        logger.warning(
                            "[LiteLLM] %s transient failure, retry %s/%s in %.1fs: %s",
                            model,
                            attempt + 1,
                            max_retries,
                            backoff_seconds,
                            e,
                        )
                        if backoff_seconds > 0:
                            time.sleep(backoff_seconds)
                        attempt += 1
                        continue

                    if attempt > 0:
                        logger.warning(f"[LiteLLM] {model} failed after {attempt} retry(s): {e}")
                    else:
                        logger.warning(f"[LiteLLM] {model} failed: {e}")
                    break

        raise Exception(f"All LLM models failed (tried {len(models_to_try)} model(s)). Last error: {last_error}")

    def generate_text(
        self,
        prompt: str,
        max_tokens: int = 2048,
        temperature: float = 0.7,
        system_prompt: Optional[str] = None,
        call_type: str = "market_review",
    ) -> Optional[str]:
        """Public entry point for free-form text generation.

        External callers (e.g. MarketAnalyzer) must use this method instead of
        calling _call_litellm() directly or accessing private attributes such as
        _litellm_available, _router, _model, _use_openai, or _use_anthropic.

        Uses streaming mode to avoid long idle waits on high-latency models
        (e.g. market review with max_tokens=8192). Stream failures are
        automatically retried in non-stream mode by ``_call_litellm``.

        Args:
            prompt:      Text prompt to send to the LLM.
            max_tokens:  Maximum tokens in the response (default 2048).
            temperature: Sampling temperature (default 0.7).
            system_prompt: Optional system prompt override for non-dashboard tasks.
            call_type:   Usage ledger call_type tag (default 'market_review').

        Returns:
            Response text, or None if the LLM call fails (error is logged).
        """
        try:
            call_kwargs: Dict[str, Any] = {
                "generation_config": {"max_tokens": max_tokens, "temperature": temperature},
                "stream": True,
            }
            if system_prompt is not None:
                call_kwargs["system_prompt"] = system_prompt
            result = self._call_litellm(
                prompt,
                **call_kwargs,
            )
            if isinstance(result, tuple):
                text, model_used, usage = result
                persist_llm_usage(usage, model_used, call_type=call_type or "market_review")
                return text
            return result
        except Exception as exc:
            logger.error("[generate_text] LLM call failed: %s", exc)
            return None

    def analyze(
        self,
        context: Dict[str, Any],
        news_context: Optional[str] = None,
        progress_callback: Optional[Callable[[int, str], None]] = None,
        stream_progress_callback: Optional[Callable[[int], None]] = None,
    ) -> AnalysisResult:
        """
        分析单只股票
        
        流程：
        1. 格式化输入数据（技术面 + 新闻）
        2. 调用 Gemini API（带重试和模型切换）
        3. 解析 JSON 响应
        4. 返回结构化结果
        
        Args:
            context: 从 storage.get_analysis_context() 获取的上下文数据
            news_context: 预先搜索的新闻内容（可选）
            
        Returns:
            AnalysisResult 对象
        """
        code = context.get('code', 'Unknown')
        config = get_config()
        
        # 请求前增加延时（防止连续请求触发限流）
        request_delay = config.gemini_request_delay
        if request_delay > 0:
            logger.debug(f"[LLM] 请求前等待 {request_delay:.1f} 秒...")
            time.sleep(request_delay)
        
        # 优先从上下文获取股票名称（由 main.py 传入）
        name = context.get('stock_name')
        if not name or name.startswith('股票'):
            # 备选：从 realtime 中获取
            if 'realtime' in context and context['realtime'].get('name'):
                name = context['realtime']['name']
            else:
                # 最后从映射表获取
                name = STOCK_NAME_MAP.get(code, f'股票{code}')
        
        # 如果模型不可用，返回默认结果
        if not self.is_available():
            return AnalysisResult(
                code=code,
                name=name,
                sentiment_score=50,
                trend_prediction='震荡',
                operation_advice='持有',
                confidence_level='低',
                analysis_summary='AI 分析功能未启用（未配置 API Key）',
                risk_warning='请配置 LLM API Key（GEMINI_API_KEY/ANTHROPIC_API_KEY/OPENAI_API_KEY）后重试',
                success=False,
                error_message='LLM API Key 未配置',
                model_used=None,
            )
        
        try:
            # 格式化输入（包含技术面数据和新闻）
            # 交易计划只算一次：提示词、占位补全、回测点位都用同一份参考值，
            # 避免模型给不出价位时报告里出现空字段。
            analysis_context = dict(context) if isinstance(context, dict) else context
            trade_plan_reference = build_trade_plan(analysis_context)
            if isinstance(analysis_context, dict):
                analysis_context["trade_plan_reference"] = trade_plan_reference
            prompt = self._format_prompt(analysis_context, name, news_context)
            
            config = get_config()
            model_name = config.litellm_model or "unknown"
            logger.info(f"========== AI 分析 {name}({code}) ==========")
            logger.info(f"[LLM配置] 模型: {model_name}")
            logger.info(f"[LLM配置] Prompt 长度: {len(prompt)} 字符")
            logger.info(f"[LLM配置] 是否包含新闻: {'是' if news_context else '否'}")

            # 避免默认 INFO 日志泄露 LLM prompt/response 内容，仅在 DEBUG 级别输出预览与完整内容
            prompt_preview = prompt[:500] + "..." if len(prompt) > 500 else prompt
            logger.debug(f"[LLM Prompt 预览]\n{prompt_preview}")
            logger.debug(f"=== 完整 Prompt ({len(prompt)}字符) ===\n{prompt}\n=== End Prompt ===")

            # 设置生成配置
            generation_config = {
                "temperature": config.llm_temperature,
                "max_output_tokens": 8192,
            }

            logger.info(f"[LLM调用] 开始调用 {model_name}...")

            def _emit_progress(progress: int, message: str) -> None:
                if progress_callback is None:
                    return
                try:
                    progress_callback(progress, message)
                except Exception as exc:
                    logger.debug("[analyzer] progress callback skipped: %s", exc)

            # 使用 litellm 调用（支持完整性校验重试）
            current_prompt = prompt
            retry_count = 0
            max_retries = config.report_integrity_retry if config.report_integrity_enabled else 0
            # 按市场与时段拼装系统提示：只喂当前市场及盘前/盘后对应规范
            market_tag_for_prompt = get_market_for_stock(code)
            is_post_close_prompt = bool(
                market_tag_for_prompt == "us"
                and isinstance(analysis_context, dict)
                and self._is_post_close_context(analysis_context)
            )
            quant_anchor_info = (
                self._compute_us_quant_anchor(analysis_context)
                if (market_tag_for_prompt == "us" and isinstance(analysis_context, dict))
                else None
            )
            market_guide = self.build_system_prompt(
                market_tag_for_prompt,
                is_post_close=is_post_close_prompt,
            )

            while True:
                start_time = time.time()
                _emit_progress(68, f"{context.get('code', '')} 正在调用 LLM...")
                response_meta: Dict[str, Any] = {}
                response_text, model_used, llm_usage = self._call_litellm(
                    current_prompt,
                    generation_config,
                    stream=stream_progress_callback is not None,
                    stream_progress_callback=stream_progress_callback,
                    system_prompt=market_guide,
                    response_meta=response_meta,
                )
                elapsed = time.time() - start_time

                # 记录响应信息
                logger.info(
                    f"[LLM返回] {model_used} 响应成功, 耗时 {elapsed:.2f}s, 响应长度 {len(response_text)} 字符"
                )
                response_preview = response_text[:300] + "..." if len(response_text) > 300 else response_text
                logger.debug(f"[LLM返回 预览]\n{response_preview}")
                logger.debug(
                    f"=== {model_used} 完整响应 ({len(response_text)}字符) ===\n{response_text}\n=== End Response ==="
                )

                # 解析响应（透传已知实盘持仓状态，防止空仓股的“观望”被误改为“持有”）
                known_has_pos = _extract_known_has_position(context)
                result = self._parse_response(
                    response_text,
                    code,
                    name,
                    has_position=known_has_pos,
                )
                if quant_anchor_info and result and getattr(result, "parse_mode", "structured") == "structured":
                    self._apply_us_quant_anchor_guardrail(
                        result,
                        quant_anchor_info,
                        has_position=known_has_pos,
                    )
                result.raw_response = response_text
                result.search_performed = bool(news_context)
                result.market_snapshot = self._build_market_snapshot(context)
                result.model_used = model_used
                # 先用规则计划补齐缺失点位，再做完整性校验：模型没写止损时
                # 不必为"必填字段"多跑一轮 LLM（规则位本身就是可执行值）。
                apply_trade_plan_fallback(result, trade_plan_reference)
                numeric_issues = validate_result_numbers(result, context)
                result.numeric_issues = numeric_issues
                result.numeric_consistency = not any(
                    issue.startswith("price_mismatch") for issue in numeric_issues
                )
                if numeric_issues:
                    logger.warning(
                        "[数值校验] %s(%s) 发现异常: %s",
                        name,
                        code,
                        numeric_issues,
                    )

                truncated = bool(response_meta.get("truncated"))
                if truncated:
                    # 被 max_tokens 截断的输出即使被 json_repair "修好"，
                    # 也可能是缺字段的残缺结果，必须标记为降级，不能当完整分析入库。
                    result.parse_mode = "truncated"
                    logger.warning(
                        "[LLM截断] %s 输出达到 max_tokens=%s，已标记为降级结果",
                        model_used,
                        generation_config.get("max_output_tokens"),
                    )

                # 内容完整性校验（可选）
                if not config.report_integrity_enabled and not truncated:
                    break
                pass_integrity, missing_fields = self._check_content_integrity(result)
                if pass_integrity and not truncated:
                    break
                if retry_count < max_retries:
                    if truncated and pass_integrity:
                        current_prompt = self._build_truncation_retry_prompt(prompt)
                    else:
                        current_prompt = self._build_integrity_retry_prompt(
                            prompt,
                            response_text,
                            missing_fields,
                        )
                    retry_count += 1
                    logger.info(
                        "[LLM完整性] 必填字段缺失 %s / 截断=%s，第 %d 次补全重试",
                        missing_fields,
                        truncated,
                        retry_count,
                    )
                else:
                    self._apply_placeholder_fill(result, missing_fields)
                    logger.warning(
                        "[LLM完整性] 必填字段缺失 %s / 截断=%s，已占位补全，不阻塞流程",
                        missing_fields,
                        truncated,
                    )
                    break

            persist_llm_usage(llm_usage, model_used, call_type="analysis", stock_code=code)

            # 模型没给价位时，用规则推算的计划补齐；已有内容不覆盖。
            if result and getattr(result, "success", False):
                apply_trade_plan_fallback(result, trade_plan_reference)

            logger.info(f"[LLM解析] {name}({code}) 分析完成: {result.trend_prediction}, 评分 {result.sentiment_score}")

            return result
            
        except Exception as e:
            logger.error(f"AI 分析 {name}({code}) 失败: {e}")
            return AnalysisResult(
                code=code,
                name=name,
                sentiment_score=50,
                trend_prediction='震荡',
                operation_advice='持有',
                confidence_level='低',
                analysis_summary=f'分析过程出错: {str(e)[:100]}',
                risk_warning='分析失败，请稍后重试或手动分析',
                success=False,
                error_message=str(e),
                model_used=None,
            )
    
    def _format_trade_plan_block(self, context: Dict[str, Any]) -> str:
        """Render the deterministic reference trade plan for the prompt.

        The model must not invent entry/exit levels from scratch: it gets a
        rule-derived anchor and either keeps it or explains the deviation.
        """
        plan = context.get("trade_plan_reference")
        if not isinstance(plan, dict) or not plan.get("ready"):
            plan = build_trade_plan(context)
            if isinstance(context, dict):
                context["trade_plan_reference"] = plan
        if not plan.get("ready"):
            return ""

        rows = [
            ("买入触发", plan.get("buy_trigger")),
            ("观望条件", plan.get("wait_condition")),
            ("卖出/止损", plan.get("sell_trigger")),
            ("失效条件", plan.get("invalidation")),
            ("时间止损", plan.get("time_stop")),
        ]
        table = "\n".join(
            f"| {label} | {text} |"
            for label, text in rows
            if text
        )
        levels = []
        for label, key in (("入场区间", "entry_low"), ("止损", "stop_loss"), ("目标1", "target_1"), ("目标2", "target_2")):
            value = plan.get(key)
            if value is not None:
                levels.append(f"{label}={value}")
        level_text = " | ".join(levels)
        basis = str(plan.get("basis") or "").strip()
        return f"""
### 系统参考交易计划（规则推算，仅作价位锚点）
> 由 ATR14、均线与近 20 日高低点算出，不是最终结论。你要么采纳，要么在 `trade_plan` 里说明为什么调整。
> {level_text}{(' | ' + basis) if basis else ''}

| 场景 | 参考规则 |
|------|----------|
{table}

**硬性要求**：
- 输出的 `dashboard.battle_plan.trade_plan` 必须包含 `buy_trigger` / `wait_condition` / `sell_trigger` / `invalidation` / `time_stop`；
- 每个字段都要有价格或可验证信号，不能写“逢低”“注意风险”；
- 若你判断当前应观望，也必须写清“什么价格/什么信号出现才转为买入”。
"""

    def _format_fundamental_block(self, context: Dict[str, Any]) -> str:
        """把基本面聚合结果渲染成提示词表格。

        此前 `fundamental_context` 只写进快照、从未进入提示词：提示词要求模型
        做基本面分析，却不给营收增速、ROE、财报日期，模型只能写空话或编造。
        """
        fundamental = context.get('fundamental_context')
        if not isinstance(fundamental, dict):
            return ""

        def _data(name: str) -> Dict[str, Any]:
            block = fundamental.get(name)
            if not isinstance(block, dict):
                return {}
            payload = block.get('data')
            return payload if isinstance(payload, dict) else {}

        growth = _data('growth')
        earnings = _data('earnings')
        institution = _data('institution')
        valuation = _data('valuation')

        rows: List[str] = []

        def _add(label: str, value: Any, formatter) -> None:
            if value is None or value == "":
                return
            try:
                rendered = formatter(value)
            except (TypeError, ValueError):
                # 单个字段脏值不应打断整份提示词
                return
            rows.append(f"| {label} | {rendered} |")

        _add('营收同比', growth.get('revenue_yoy'), self._format_signed_percent)
        _add('净利润同比', growth.get('net_profit_yoy'), self._format_signed_percent)
        _add('ROE', growth.get('roe'), self._format_percent)
        _add('毛利率', growth.get('gross_margin'), self._format_percent)
        _add('营业利润率', growth.get('operating_margin'), self._format_percent)
        _add('净利率', growth.get('profit_margin'), self._format_percent)
        _add('PE(TTM)', valuation.get('pe_ratio'), lambda v: f"{float(v):.2f}")
        _add('Forward PE', valuation.get('forward_pe'), lambda v: f"{float(v):.2f}")
        _add('PB', valuation.get('pb_ratio'), lambda v: f"{float(v):.2f}")
        _add('PS(TTM)', valuation.get('ps_ratio'), lambda v: f"{float(v):.2f}")
        _add('PEG', valuation.get('peg_ratio'), lambda v: f"{float(v):.2f}")
        _add('EV/EBITDA', valuation.get('ev_to_ebitda'), lambda v: f"{float(v):.2f}")
        _add('总市值', valuation.get('market_cap'), self._format_compact_money)
        _add('自由现金流', institution.get('free_cashflow'), self._format_compact_money)
        _add('机构持股比例', institution.get('institutional_holding_pct'), self._format_percent)
        _add('分析师覆盖数', institution.get('analyst_coverage_count'), lambda v: f"{float(v):.0f}")
        _add('分析师目标均价', institution.get('target_mean_price'), self._format_price)
        _add('分析师共识', institution.get('recommendation_key'), lambda v: str(v))
        _add('近90天内部人申报(Form 4)', institution.get('insider_form4_count_90d'), lambda v: f"{int(v)} 笔")
        _add('近180天举牌/持股披露', institution.get('ownership_disclosure_count_180d'), lambda v: f"{int(v)} 笔")
        _add('Beta', institution.get('beta'), lambda v: f"{float(v):.2f}")
        _add('行业', (
            institution.get('sector'),
            institution.get('industry'),
        ) if institution.get('sector') or institution.get('industry') else None,
            lambda v: " / ".join(str(item) for item in v if item))
        _add('空头占流通股', institution.get('short_percent_float'), self._format_percent)
        _add('空头回补天数', institution.get('short_ratio_days'), lambda v: f"{float(v):.2f} 天")
        _add('空头数据日期', institution.get('short_interest_date'), lambda v: str(v))
        _add('空头股数环比', institution.get('short_change_pct'), self._format_signed_percent)
        _add('近90天内部人买入', institution.get('insider_buy_count_90d'), lambda v: f"{int(v)} 笔")
        _add('近90天内部人卖出', institution.get('insider_sell_count_90d'), lambda v: f"{int(v)} 笔")
        _add('内部人净买入额(90天, 负=净卖出)', institution.get('insider_net_value_90d'), self._format_compact_money)
        _add('流通股本', institution.get('float_shares'), self._format_compact_money)
        _add('52周高/低', (
            institution.get('week52_high'),
            institution.get('week52_low'),
        ) if institution.get('week52_high') is not None and institution.get('week52_low') is not None else None,
            lambda v: f"{float(v[0]):.2f} / {float(v[1]):.2f}")
        _add('负债权益比', institution.get('debt_to_equity'), lambda v: f"{float(v):.1f}%")
        _add('流动比率', institution.get('current_ratio'), lambda v: f"{float(v):.2f}")
        _add('EPS(TTM/Forward)', (
            earnings.get('eps_trailing'),
            earnings.get('eps_forward'),
        ) if earnings.get('eps_trailing') is not None and earnings.get('eps_forward') is not None else None,
            lambda v: f"{float(v[0]):.2f} / {float(v[1]):.2f}")
        _add('最近财报', earnings.get('latest_filing_form'), lambda v: str(v))
        _add('最近财报日期', earnings.get('latest_filing_date'), lambda v: str(v))
        _add('下次财报日', earnings.get('earnings_date'), lambda v: str(v))
        _add('除息日', earnings.get('ex_dividend_date'), lambda v: str(v))
        if earnings.get('latest_filing_url'):
            rows.append(f"| 最近财报原文 | {earnings['latest_filing_url']} |")

        if not rows:
            return ""

        status = str(fundamental.get('status') or 'unknown')
        return f"""
### 基本面数据（数据源聚合）
> 状态：{status}。下表只列出实际取到的字段；未列出的项目表示数据源没有返回，**不要据此推断或补全**。

| 指标 | 数值 |
|------|------|
{chr(10).join(rows)}
"""

    def _format_prompt(
        self, 
        context: Dict[str, Any], 
        name: str,
        news_context: Optional[str] = None
    ) -> str:
        """
        格式化分析提示词（决策仪表盘 v2.0）
        
        包含：技术指标、实时行情（量比/换手率）、筹码分布、趋势分析、新闻
        
        Args:
            context: 技术面数据上下文（包含增强数据）
            name: 股票名称（默认值，可能被上下文覆盖）
            news_context: 预先搜索的新闻内容
        """
        code = context.get('code', 'Unknown')
        
        # 优先使用上下文中的股票名称（从 realtime_quote 获取）
        stock_name = context.get('stock_name', name)
        if not stock_name or stock_name == f'股票{code}':
            stock_name = STOCK_NAME_MAP.get(code, f'股票{code}')
            
        today = context.get('today', {})
        market_context_block = self._build_market_context_block(context)
        regime_block = self._build_market_regime_block(context)
        market_themes_block = self._build_market_themes_block(context)
        relative_strength_block = self._build_relative_strength_block(context)
        position_block = self._build_position_context_block(context)
        us_session_flow_block = self._build_us_session_and_flow_block(context)
        
        # Determine currency label based on market
        market = self._resolve_market_context(context).get("market", "cn")
        currency = {"cn": "元", "hk": "港元", "us": "美元"}.get(market, "元")

        # 盘中/盘前注入的是最新成交价，不是收盘价；收盘后（post_market/closed）常规盘已确认收盘，保持“收盘价”标注。
        quote_injected = bool(context.get('quote_injected'))
        is_intraday = bool(context.get('is_intraday'))
        is_post_close = self._is_post_close_context(context)
        price_label = "最新价（分析时点快照，非收盘价）" if (quote_injected and not is_post_close) else "收盘价"
        volume_label = "成交量（盘中累计，非全天）" if is_intraday else "成交量"
        quote_section_title = "今日行情"
        open_label, high_label, low_label = "开盘价", "最高价", "最低价"
        pct_label, amount_label = "涨跌幅", "成交额"
        open_text = f"{self._format_price(today.get('open'))} {currency}"
        high_text = f"{self._format_price(today.get('high'))} {currency}"
        low_text = f"{self._format_price(today.get('low'))} {currency}"
        session_note = ""
        prev_session_block = ""
        # 美股盘前注入的 today 是当日盘前时段（美东 04:00 起）的开高低与成交量，不是任何交易日的全天行情；
        # 必须如实标注，否则模型会把稀薄的盘前高低点当成当日关键阻力/支撑。
        live_view = self._resolve_live_quote_view(context, market)
        quote_session = live_view["session"]
        if quote_session == 'pre_market':
            quote_section_title = "今日盘前行情（常规盘尚未开盘；本表为当日盘前时段数据，非全天行情）"
            price_label = "盘前最新价（分析时点快照，非收盘价）"
            open_label, high_label, low_label = "盘前开盘价", "盘前最高价", "盘前最低价"
            pct_label = "涨跌幅（较前一交易日收盘）"
            volume_label, amount_label = "盘前成交量", "盘前成交额"
            missing_text = "N/A（盘前区间缺失，仅有最新价）"
            session_note = "；「今日盘前行情」表为当日盘前时段数据"
        elif quote_session == 'trading':
            # 不写"尚未收盘"：半日市 13:00 后时段判定仍为 trading，只陈述"截至分析时点"这一必然成立的事实
            quote_section_title = "今日行情（实时快照，截至分析时点）"
            high_label, low_label = "最高价（截至分析时点）", "最低价（截至分析时点）"
            missing_text = "N/A（数据源未提供）"
        if quote_session:
            if not live_view["open_ok"]:
                open_text = missing_text
            if not live_view["high_ok"]:
                high_text = missing_text
            if not live_view["low_ok"]:
                low_text = missing_text
            prev_bar = live_view["prev"]
            if prev_bar:
                prev_session_block = (
                    f"\n\n### 上一交易日日线（{prev_bar['date']}，{currency}）\n"
                    "| 开盘 | 最高 | 最低 | 收盘 |\n"
                    "|------|------|------|------|\n"
                    f"| {prev_bar['open']} | {prev_bar['high']} | {prev_bar['low']} | {prev_bar['close']} |"
                )
                if prev_bar.get("note"):
                    prev_session_block += f"\n\n> 注：{prev_bar['note']}"
                if quote_session == 'pre_market':
                    session_note += "，前一交易日行情见「上一交易日日线」表"
            elif live_view["prev_warning"]:
                prev_session_block = f"\n\n> ⚠️ {live_view['prev_warning']}"
        
        # ========== 构建决策仪表盘格式的输入 ==========
        prompt = f"""# 决策仪表盘分析请求

## 股票基础信息
| 项目 | 数据 |
|------|------|
| 股票代码 | **{code}** |
| 股票名称 | **{stock_name}** |
| 分析日期 | {context.get('analysis_date') or context.get('date', '未知')} |
| 行情数据日期 | {self._display_optional(today.get('date'), context.get('date', '未知'))} |

---

{market_context_block}

{regime_block}

{market_themes_block}

{relative_strength_block}

{position_block}

{us_session_flow_block}

---

## 技术面数据

### {quote_section_title}
| 指标 | 数值 |
|------|------|
| **数据日期** | **{self._display_optional(today.get('date'), context.get('date', '未知'))}**（若落后于分析日期，说明数据源未更新，技术指标可能不代表当前市场） |
| {price_label} | {self._format_price(today.get('close'))} {currency} |
| {open_label} | {open_text} |
| {high_label} | {high_text} |
| {low_label} | {low_text} |
| {pct_label} | {self._format_percent(today.get('pct_chg'))} |
| {volume_label} | {self._format_volume(today.get('volume'), market)} |
| {amount_label} | {self._format_amount(today.get('amount'), currency, market)} |{prev_session_block}

### 均线系统（关键判断指标）
| 均线 | 数值 | 说明 |
|------|------|------|
| MA5 | {self._format_ma(today.get('ma5'))} | 短期趋势线 |
| MA10 | {self._format_ma(today.get('ma10'))} | 中短期趋势线 |
| MA20 | {self._format_ma(today.get('ma20'))} | 中期趋势线 |
| MA50 | {self._format_ma(today.get('ma50'))} | 机构中期趋势线（美股/港股常用） |
| MA60 | {self._format_ma(today.get('ma60'))} | 中期趋势线 |
| MA200 | {self._format_ma(today.get('ma200'))} | 长期趋势线（美股机构常用；N/A 表示历史数据不足 200 个交易日） |
| 均线形态 | {context.get('ma_status', '未知')} | 多头/空头/缠绕 |
"""
        
        # 添加实时行情数据（量比、换手率等）
        if 'realtime' in context:
            rt = context['realtime']
            session_label = context.get('session_label', '')
            raw_volume_ratio = rt.get('volume_ratio') or context.get('intraday_volume_ratio')
            if raw_volume_ratio is None and context.get('is_intraday'):
                volume_ratio_text = "N/A（盘中累计量，待收盘确认）"
            elif raw_volume_ratio is None:
                volume_ratio_text = "N/A"
            else:
                volume_ratio_text = self._display_optional(raw_volume_ratio)
            prompt += f"""
### 实时行情增强数据
> **数据时效**：{session_label}
> 说明：上方行情行若标注为"最新价"，是分析时点的最新成交价，不是当日收盘价；盘中价格还会变化，不要把它当成已确认的收盘/突破。量比已按已开市分钟数归一化；换手率为数据源口径；成交量若标注"盘中累计"则不可与全天均量直接比较{session_note}。

| 指标 | 数值 | 解读 |
|------|------|------|
| 当前价格 | {self._format_price(rt.get('price'))} {currency} | |
| **量比** | **{volume_ratio_text}** | {rt.get('volume_ratio_desc', '')} |
| **换手率** | **{self._format_percent(rt.get('turnover_rate'))}** | |
| 市盈率(动态) | {self._display_optional(rt.get('pe_ratio'))} | |
| 市净率 | {self._display_optional(rt.get('pb_ratio'))} | |
| 总市值 | {self._format_amount(rt.get('total_mv'), currency, market)} | |
| 流通市值 | {self._format_amount(rt.get('circ_mv'), currency, market)} | |
| 60日涨跌幅 | {self._format_percent(rt.get('change_60d'))} | 中期表现 |
"""
        
        # 添加筹码分布数据
        if 'chip' in context:
            chip = context['chip']
            prompt += f"""
### 筹码分布数据（效率指标）
| 指标 | 数值 | 健康标准 |
|------|------|----------|
| **获利比例** | **{self._format_ratio(chip.get('profit_ratio'))}** | 70-90%时警惕 |
| 平均成本 | {self._format_price(chip.get('avg_cost'))} {currency} | 现价应高于5-15% |
| 90%筹码集中度 | {self._format_ratio(chip.get('concentration_90'))} | <15%为集中 |
| 70%筹码集中度 | {self._format_ratio(chip.get('concentration_70'))} | |
| 筹码状态 | {self._display_optional(chip.get('chip_status'), '未知')} | |

> 若上表出现 N/A，说明该市场或该标的不提供筹码数据（美股/港股通常没有），**不要据此推断筹码集中或获利情况**。
"""
        
        # 添加趋势分析结果（基于交易理念的预判）
        if 'trend_analysis' in context:
            trend = context['trend_analysis']
            market = self._resolve_market_context(context).get("market", "cn")
            raw_bias = trend.get('bias_ma5')
            try:
                bias_value = float(raw_bias) if raw_bias is not None else None
            except (TypeError, ValueError):
                bias_value = None
            ma_alignment_hint = {
                "cn": "MA5>MA10>MA20 为买入级硬条件",
                "hk": "优先看趋势结构，再结合公告催化和关键支撑位",
                "us": "优先看趋势延续/突破确认，再结合财报、市场环境和估值",
            }.get(market, "按市场规则判断趋势结构")
            # 阈值必须和 stock_analyzer 里打分用的阈值同源，否则提示词说"超 5% 别追"、
            # 系统却按 15% 打满分，模型和评分会给出相反结论。
            from src.stock_analyzer import resolve_market_profile

            bias_profile = resolve_market_profile(code, stock_name)
            bias_threshold = max(
                float(get_config().bias_threshold),
                float(bias_profile["base_threshold_floor"]),
            )
            trend_status_text = str(trend.get('trend_status') or '')
            trend_strength_value = trend.get('trend_strength') or 0
            if trend_status_text == "强势多头" and trend_strength_value >= 70:
                bias_threshold *= float(bias_profile["strong_multiplier"])
            threshold_text = f"{bias_threshold:.1f}%"
            near_band_text = f"{float(bias_profile['near_ma_band']):.1f}%"
            if bias_value is None:
                # 乖离率缺失时不要输出"安全范围"这种判断
                bias_warning = "乖离率数据缺失，无法判断追价风险"
            elif bias_value > bias_threshold:
                bias_warning = f"超过 {threshold_text}，{bias_profile['high_bias_risk']}"
            elif bias_value > float(bias_profile['near_ma_band']):
                bias_warning = (
                    f"处于 {near_band_text}~{threshold_text} 警戒区，"
                    f"{bias_profile['slightly_high_reason']}"
                )
            else:
                bias_warning = f"在 {near_band_text} 安全区内，仍需结合量能与趋势确认"
            prompt += f"""
### 趋势分析预判（基于交易理念）
| 指标 | 数值 | 判定 |
|------|------|------|
| 趋势状态 | {self._display_optional(trend.get('trend_status'), '未知')} | |
| 均线排列 | {self._display_optional(trend.get('ma_alignment'), '未知')} | {ma_alignment_hint} |
| 趋势强度 | {self._display_optional(trend.get('trend_strength'))}/100 | |
| **乖离率(MA5)** | **{self._format_signed_percent(trend.get('bias_ma5'))}** | {bias_warning} |
| 乖离率(MA10) | {self._format_signed_percent(trend.get('bias_ma10'))} | |
| 量能状态 | {self._display_optional(trend.get('volume_status'), '未知')} | {trend.get('volume_trend', '')} |
| 5日量比（日K） | {self._format_volume_ratio_5d(trend.get('volume_ratio_5d'), context)} | 收盘后口径；盘中累计量不可直接与全天均量比较 |
| 系统信号 | {self._display_optional(trend.get('buy_signal'), '未知')} | |
| 系统评分 | {self._display_optional(trend.get('signal_score'))}/100 | |

#### 系统分析理由
**买入理由**：
{chr(10).join('- ' + r for r in trend.get('signal_reasons', ['无'])) if trend.get('signal_reasons') else '- 无'}

**风险因素**：
{chr(10).join('- ' + r for r in trend.get('risk_factors', ['无'])) if trend.get('risk_factors') else '- 无'}
"""

        # 基本面聚合结果（若数据源有返回）
        prompt += self._format_fundamental_block(context)

        # 系统参考交易计划（规则推算，给出可执行的价位锚点）
        prompt += self._format_trade_plan_block(context)
        
        # 添加昨日对比数据
        if 'yesterday' in context:
            volume_change = context.get('volume_change_ratio')
            price_change = context.get('price_change_ratio')
            prompt += f"""
### 量价变化
- 成交量较昨日变化：{self._display_optional(volume_change)} 倍
- 价格较昨日变化：{self._format_signed_percent(price_change)}
"""

        # 添加历史K线数据（用于中期趋势判断：触底反弹 vs 高位回调）
        history = context.get('history')
        if history and len(history) > 0:
            prompt += f"""
### 近{len(history)}日历史K线（用于判断中期趋势、触底反弹或高位回调）
| 日期 | 开盘 | 最高 | 最低 | 收盘 | 涨跌幅 |
|------|------|------|------|------|--------|
"""
            for bar in history:
                pct = bar.get('pct_chg')
                pct_str = f"{pct:+.2f}%" if pct is not None else "N/A"
                prompt += (
                    f"| {bar.get('date', '')} | {self._format_price(bar.get('open'))} "
                    f"| {self._format_price(bar.get('high'))} | {self._format_price(bar.get('low'))} "
                    f"| {self._format_price(bar.get('close'))} | {pct_str} |\n"
                )

        # 添加新闻搜索结果（重点区域）
        prompt += """
---

## 舆情情报
"""
        if news_context:
            prompt += f"""
以下是 **{stock_name}({code})** 近期检索到的情报（以条目自带日期为准，超出时效的不要当作最新消息），请严格区分“近期事件”和“背景资料”：
1. **风险警报**：减持、处罚、利空
2. **利好催化**：业绩、合同、政策
3. **业绩预期**：仅可引用近期财报、公司指引、业绩预告、业绩快报
4. **背景资料约束**：行业分析、百科、公司介绍、旧财年数据只能作背景参考，不得写成“最新消息”“近期催化”或当前业绩展望，除非条目明确给出近期日期且来源为官方披露或可信新闻

```
{news_context}
```
"""
        else:
            prompt += """
未搜索到该股票近期的相关新闻或有效情报。请主要依据技术面数据进行分析。
"""

        # 按实际缺失字段生成警告，而不是只依赖一个布尔标记
        missing_fields: List[str] = []
        if today.get('close') is None:
            missing_fields.append('最新收盘价')
        if today.get('ma5') is None or today.get('ma20') is None:
            missing_fields.append('均线（MA5/MA20）')
        if today.get('volume') is None:
            missing_fields.append('成交量')
        realtime_data = context.get('realtime') or {}
        if realtime_data:
            if realtime_data.get('volume_ratio') is None and context.get('intraday_volume_ratio') is None:
                missing_fields.append('量比')
            if realtime_data.get('turnover_rate') is None:
                missing_fields.append('换手率')
        chip_data = context.get('chip')
        if isinstance(chip_data, dict) and chip_data.get('profit_ratio') is None:
            missing_fields.append('筹码分布')

        if missing_fields or context.get('data_missing'):
            detail = '、'.join(missing_fields) if missing_fields else '部分实时行情'
            prompt += f"""
**数据缺失警告**
以下数据不可用：{detail}。
- 输出中对应字段一律填 `null`，文字里直接说明“数据缺失，无法判断”；
- **严禁编造**价格、均线、量比、换手率、筹码等任何数值；
- 不要因为某项数据缺失而抬高或压低评分，缺失按中性处理。
"""

        # 明确的输出要求
        prompt += f"""
---

## 分析任务

请为 **{stock_name}({code})** 生成【决策仪表盘】，严格按照 JSON 格式输出。
"""
        if context.get('is_index_etf'):
            prompt += """
> **指数/ETF 分析约束**：该标的为指数跟踪型 ETF 或市场指数。
> - 风险分析仅关注：**指数走势、跟踪误差、市场流动性**
> - 严禁将基金公司的诉讼、声誉、高管变动纳入风险警报
> - 业绩预期基于**指数成分股整体表现**，而非基金公司财报
> - `risk_alerts` 中不得出现基金管理人相关的公司经营风险

"""
        prompt += f"""
### 重要：输出正确的股票名称格式
正确的股票名称格式为“股票名称（股票代码）”，例如“贵州茅台（600519）”。
如果上方显示的股票名称为"股票{code}"或不正确，请在分析开头**明确输出该股票的正确中文全称**。

{self._build_market_focus_questions(context)}

### 决策仪表盘要求：
- **股票名称**：必须输出正确的中文全称（如"贵州茅台"而非"股票600519"）
- **核心结论**：一句话说清该买/该卖/该等
- **持仓分类建议**：空仓者怎么做 vs 持仓者怎么做
- **具体狙击点位**：买入价、止损价、目标价（精确到分）
- **检查清单**：每项用 通过/警示/否决 标记

请输出完整的 JSON 格式决策仪表盘。"""
        
        return prompt
    
    def _format_volume(self, volume: Optional[float], market: str = "cn") -> str:
        """格式化成交量显示（市场感知）"""
        if volume is None:
            return 'N/A'
        if market == "us":
            if volume >= 1e6:
                return f"{volume / 1e6:.2f}M shares"
            elif volume >= 1e3:
                return f"{volume / 1e3:.2f}K shares"
            else:
                return f"{volume:.0f} shares"
        # cn / hk 使用中文单位
        if volume >= 1e8:
            return f"{volume / 1e8:.2f} 亿股"
        elif volume >= 1e4:
            return f"{volume / 1e4:.2f} 万股"
        else:
            return f"{volume:.0f} 股"
    
    def _format_amount(self, amount: Optional[float], currency: str = "元", market: str = "cn") -> str:
        """格式化成交额显示（市场感知，支持多币种标签）"""
        if amount is None:
            return 'N/A'
        try:
            amount = float(amount)
        except (TypeError, ValueError):
            return 'N/A'
        if math.isnan(amount):
            return 'N/A'
        if market == "us":
            if amount >= 1e9:
                return f"${amount / 1e9:.2f}B"
            elif amount >= 1e6:
                return f"${amount / 1e6:.2f}M"
            elif amount >= 1e3:
                return f"${amount / 1e3:.2f}K"
            else:
                return f"${amount:.0f}"
        # cn / hk 使用中文单位
        if amount >= 1e8:
            return f"{amount / 1e8:.2f} 亿{currency}"
        elif amount >= 1e4:
            return f"{amount / 1e4:.2f} 万{currency}"
        else:
            return f"{amount:.0f} {currency}"

    def _format_compact_money(self, value: Optional[float]) -> str:
        """Compact money display for fundamentals (market-neutral units)."""
        if value is None:
            return 'N/A'
        try:
            amount = float(value)
        except (TypeError, ValueError):
            return 'N/A'
        if math.isnan(amount) or math.isinf(amount):
            return 'N/A'
        sign = "-" if amount < 0 else ""
        amount = abs(amount)
        if amount >= 1e12:
            return f"{sign}{amount / 1e12:.2f}T"
        if amount >= 1e9:
            return f"{sign}{amount / 1e9:.2f}B"
        if amount >= 1e6:
            return f"{sign}{amount / 1e6:.2f}M"
        if amount >= 1e3:
            return f"{sign}{amount / 1e3:.2f}K"
        return f"{sign}{amount:.0f}"

    def _format_volume_ratio_5d(self, value: Optional[float], context: Dict[str, Any]) -> str:
        """5-day volume ratio; intraday uses the time-normalised fallback."""
        if isinstance(context, dict) and context.get("is_intraday"):
            ratio = context.get("intraday_volume_ratio")
            try:
                ratio_value = float(ratio) if ratio is not None else None
            except (TypeError, ValueError):
                ratio_value = None
            if ratio_value is None or ratio_value <= 0:
                return "盘中待确认"
            return f"{ratio_value:.2f}（按已开市分钟折算）"
        try:
            ratio = float(value) if value is not None else None
        except (TypeError, ValueError):
            ratio = None
        if ratio is None or ratio <= 0:
            return "N/A"
        return f"{ratio:.2f}"

    def _format_percent(self, value: Optional[float]) -> str:
        """格式化百分比显示"""
        if value is None:
            return 'N/A'
        try:
            return f"{float(value):.2f}%"
        except (TypeError, ValueError):
            return 'N/A'

    def _format_signed_percent(self, value: Optional[float]) -> str:
        """带正负号的百分比，用于乖离率等方向性指标。"""
        if value is None:
            return 'N/A'
        try:
            return f"{float(value):+.2f}%"
        except (TypeError, ValueError):
            return 'N/A'

    def _format_ratio(self, value: Optional[float]) -> str:
        """把 0–1 的比例格式化成百分比；缺失返回 N/A（不要用 0 冒充）。"""
        if value is None:
            return 'N/A'
        try:
            return f"{float(value) * 100:.2f}%"
        except (TypeError, ValueError):
            return 'N/A'

    @staticmethod
    def _display_optional(value: Any, default: str = 'N/A') -> str:
        """None / 空串显示为 N/A，避免把 "None" 直接写进提示词。"""
        if value is None:
            return default
        text = str(value).strip()
        return text if text else default

    def _format_price(self, value: Optional[float]) -> str:
        """格式化价格显示"""
        if value is None:
            return 'N/A'
        try:
            number = float(value)
        except (TypeError, ValueError):
            return 'N/A'
        if math.isnan(number):
            return 'N/A'
        return f"{number:.2f}"

    def _format_ma(self, value: Optional[float]) -> str:
        """均线数值：0 / 负数视为数据不足，不要显示成 0.00。"""
        if value is None:
            return 'N/A'
        try:
            number = float(value)
        except (TypeError, ValueError):
            return 'N/A'
        return f"{number:.2f}" if number > 0 else 'N/A'

    @staticmethod
    def _market_label(market: str) -> str:
        return {
            "cn": "A股",
            "hk": "港股",
            "us": "美股",
        }.get(market, market or "未知市场")

    def _resolve_market_context(self, context: Dict[str, Any]) -> Dict[str, Any]:
        """Return market metadata injected by pipeline, or infer a minimal fallback."""
        market_context = context.get("market_context")
        if isinstance(market_context, dict) and market_context.get("market"):
            return market_context
        market = get_market_for_stock(context.get("code", "")) or "cn"
        return {
            "market": market,
            "market_label": self._market_label(market),
        }

    def _build_market_regime_block(self, context: Dict[str, Any]) -> str:
        """Benchmark regime block (index trend / volatility)."""
        regime = context.get("market_regime")
        if not isinstance(regime, dict) or regime.get("close") is None:
            return ""
        code = regime.get("code") or "基准"
        ma200 = regime.get("ma200")
        above = regime.get("above_ma200")
        volatility = regime.get("volatility_20d_pct")
        recent = regime.get("recent_volatility_pct")
        lines = [
            "## 市场状态（基准指数）",
            f"- 基准：{code}",
            f"- 收盘：{self._display_optional(regime.get('close'))}",
            f"- 200日均线：{self._display_optional(ma200)}",
            f"- 位置：{'200日线上方' if above else '200日线下方'}",
            f"- 20日波动率：{self._format_percent(volatility)}",
        ]
        if recent is not None:
            lines.append(f"- 近10日波动率：{self._format_percent(recent)}")
        if above:
            lines.append(
                "- 结论：风险偏好正常（risk-on）。仍按个股结构判断，不因大盘强势放宽追高阈值。"
            )
        else:
            lines.append(
                "- 结论：风险偏好偏弱（risk-off）。买入信号应更保守：优先回踩确认、"
                "降低仓位，或等待基准回到均线上方。"
            )
        return "\n".join(lines)

    def _build_market_context_block(self, context: Dict[str, Any]) -> str:
        """Build a compact market-specific guidance block for the analysis prompt."""
        market_context = self._resolve_market_context(context)
        lines = [
            "## 市场规则与政策权重",
            f"- 当前市场：{market_context.get('market_label', '未知')}",
            f"- 官方优先源：{market_context.get('official_source_priority', '按市场默认源处理')}",
            f"- 分析主线：{market_context.get('analysis_focus', '按市场主线处理')}",
            f"- 政策口径：{market_context.get('policy_scope', '未指定')}",
        ]
        china_exposure = market_context.get("china_exposure")
        if isinstance(china_exposure, dict):
            lines.append(f"- China exposure：{china_exposure.get('level_label', '未知')}")
            lines.append(f"- 中国政策权重：{china_exposure.get('policy_weight_label', '谨慎使用')}")
            lines.append(f"- 判定依据：{china_exposure.get('reasoning', '未提供')}")
        return "\n".join(lines)

    def _build_market_themes_block(self, context: Dict[str, Any]) -> str:
        """Render the market-theme / sector-rotation snapshot for the prompt."""
        themes = context.get("market_themes")
        if not isinstance(themes, dict) or themes.get("status") not in ("ok", "partial"):
            return ""

        def _fmt(value: Any) -> str:
            return "N/A" if value is None else f"{float(value):+.2f}%"

        lines = ["## 当前市场热点与板块轮动（日线，15 分钟缓存）"]
        for row in themes.get("benchmarks") or []:
            position = []
            if row.get("above_ma50") is not None:
                position.append("MA50 上方" if row.get("above_ma50") else "MA50 下方")
            if row.get("above_ma200") is not None:
                position.append("MA200 上方" if row.get("above_ma200") else "MA200 下方")
            lines.append(
                f"- 基准 {row.get('name')}({row.get('symbol')})："
                f"1日 {_fmt(row.get('return_1d'))} | 5日 {_fmt(row.get('return_5d'))} | "
                f"20日 {_fmt(row.get('return_20d'))}"
                + (f" | {'、'.join(position)}" if position else "")
            )

        def _row_text(rows: Any) -> str:
            parts = []
            for row in rows or []:
                if not isinstance(row, dict):
                    continue
                parts.append(
                    f"{row.get('name')} {row.get('symbol')} "
                    f"5日 {_fmt(row.get('return_5d'))}（1日 {_fmt(row.get('return_1d'))}）"
                )
            return "、".join(parts)

        leaders = _row_text(themes.get("leaders"))
        laggards = _row_text(themes.get("laggards"))
        if leaders:
            lines.append(f"- 领涨板块：{leaders}")
        if laggards:
            lines.append(f"- 领跌板块：{laggards}")
        lines.append(
            f"- 市场状态：{'risk-on' if themes.get('risk_on') else 'risk-off / 震荡'}"
        )
        lines.append(
            "- 使用方式：个股属于领涨板块时，回踩支撑可更积极；属于领跌板块时，"
            "突破必须同时满足放量与相对强弱转正，不能只因为个股均线好看就追。"
        )
        return "\n".join(lines)

    def _build_relative_strength_block(self, context: Dict[str, Any]) -> str:
        """Render 20d/60d excess return versus the benchmark."""
        rs = context.get("relative_strength")
        if not isinstance(rs, dict) or not rs:
            return ""

        def _fmt(value: Any) -> str:
            return "N/A" if value is None else f"{float(value):+.2f}%"

        lines = [f"## 相对强弱（个股 vs {rs.get('benchmark') or '基准'}）"]
        lines.append(
            f"- 20日：个股 {_fmt(rs.get('stock_return_20d'))} | "
            f"基准 {_fmt(rs.get('benchmark_return_20d'))} | "
            f"超额 {_fmt(rs.get('excess_20d'))}"
        )
        if rs.get("stock_return_60d") is not None or rs.get("excess_60d") is not None:
            lines.append(
                f"- 60日：个股 {_fmt(rs.get('stock_return_60d'))} | "
                f"基准 {_fmt(rs.get('benchmark_return_60d'))} | "
                f"超额 {_fmt(rs.get('excess_60d'))}"
            )
        if rs.get("label"):
            lines.append(f"- 判定：{rs.get('label')}")
        lines.append(
            "- 使用方式：超额为正且扩大 → 趋势可延续；价格新高但超额转负 → 警惕背离，追高需谨慎。"
        )
        return "\n".join(lines)

    @staticmethod
    def _is_post_close_context(context: Dict[str, Any]) -> bool:
        return (
            context.get("market_session") in ("post_market", "closed")
            and not bool(context.get("is_intraday"))
            and not bool(context.get("before_regular_open"))
        )

    def _build_position_context_block(self, context: Dict[str, Any]) -> str:
        """Render user's live portfolio position, sector concentration, & risk sizing."""
        pos = context.get("position_context")
        if not isinstance(pos, dict) or str(pos.get("status") or "").strip().lower() not in ("flat", "long"):
            return ""
        currency = str(pos.get("currency") or "USD")
        sec = pos.get("sector_concentration") if isinstance(pos.get("sector_concentration"), dict) else {}
        sec_warn = f"\n- 板块集中度风控：**{sec['warning']}**" if sec.get("is_crowded") and sec.get("warning") else ""
        risk_usd = float(pos.get("max_risk_per_trade_usd") or 0.0)
        cap_usd = float(pos.get("account_capital_usd") or 0.0)
        risk_note = ""
        if currency.upper() == "USD" and (risk_usd > 0 or cap_usd > 0):
            eff_risk = risk_usd if risk_usd > 0 else round(cap_usd * 0.015, 2)
            risk_note = f"\n- 仓位纪律：用户单笔最大可承受止损风险为 **{eff_risk:g} USD**，若给出买入建议请按 `单笔风险 ÷ (买入价 - 止损价)` 控制股数。"

        if pos.get("has_position") and pos.get("avg_cost"):
            qty = pos.get("quantity")
            avg_cost = float(pos["avg_cost"])
            pnl_pct = pos.get("unrealized_pnl_pct")
            pnl_str = f"{float(pnl_pct):+.2f}%" if pnl_pct is not None else "N/A"
            return (
                "## 用户当前真实持仓（决策必须以此为准）\n"
                f"- 持仓状态：**已持仓** | 数量：{qty} 股 | 成本均价：**{avg_cost:.2f} {currency}** | 当前浮盈亏：**{pnl_str}**"
                f"{sec_warn}\n"
                "- 决策要求：请直接站在该持仓成本上给出唯一行动指引（继续持有并上移阶梯移动止盈 / 趁强势加仓 / 分批止盈减仓 / 跌破防守位止损），"
                "并在 `battle_plan.intraday_watch.hard_stop` 与 `take_profit_1` 中填好盘中自动盯盘触发价。"
            )
        is_post_close = self._is_post_close_context(context)
        if is_post_close:
            return (
                "## 用户当前真实持仓（决策必须以此为准）\n"
                f"- 持仓状态：**空仓待买**"
                f"{sec_warn}{risk_note}\n"
                "- 决策要求：重点复盘今日完整收盘K线、全天量价承接与盘后异动，评估下一交易日是否存在高胜率高赔率（盈亏比≥1.8）的开仓机会；"
                "明确选择“右侧突破跟进”“回踩支撑低吸”或“继续观望等待”，并在 `battle_plan.intraday_watch` 中给出下一交易日盘中自动盯盘触发价。"
            )
        return (
            "## 用户当前真实持仓（决策必须以此为准）\n"
            f"- 持仓状态：**空仓待买**"
            f"{sec_warn}{risk_note}\n"
            "- 决策要求：重点评估今日是否存在高胜率高赔率（盈亏比≥1.8）的开仓机会；"
            "明确选择“右侧突破跟进”“回踩支撑低吸”或“全天观望不追”，并在 `battle_plan.intraday_watch` 中给出盘中自动盯盘触发价。"
        )

    def _build_us_session_and_flow_block(self, context: Dict[str, Any]) -> str:
        """Render US pre-market/intraday extended metrics, money flow, options walls, and macro."""
        ext = context.get("extended_session") if isinstance(context.get("extended_session"), dict) else {}
        flow = context.get("money_flow") if isinstance(context.get("money_flow"), dict) else {}
        opt = context.get("options_positioning") if isinstance(context.get("options_positioning"), dict) else {}
        us_macro = context.get("us_macro_context") if isinstance(context.get("us_macro_context"), dict) else {}
        inst = context.get("institutional_signals") if isinstance(context.get("institutional_signals"), dict) else {}
        soc = context.get("social_sentiment") if isinstance(context.get("social_sentiment"), dict) else {}

        sections: List[str] = []

        # 1. US Macro, Semiconductor ETF (SMH), Fear & Greed, and Macro Bomb Calendar
        if us_macro.get("status") == "ok":
            m_lines: List[str] = []
            macro_items = us_macro.get("macro") if isinstance(us_macro.get("macro"), dict) else {}
            for key, label in (("treasury_10y", "10年美债收益率"), ("dxy", "美元指数"), ("vix", "VIX恐慌指数")):
                item = macro_items.get(key) if isinstance(macro_items.get(key), dict) else {}
                val = item.get("value")
                if val is not None:
                    chg = item.get("change_pct")
                    unit = item.get("unit") or ""
                    chg_txt = f"（{float(chg):+.2f}%）" if isinstance(chg, (int, float)) else ""
                    m_lines.append(f"{label} {val}{unit}{chg_txt}")
            idx_items = us_macro.get("indices") if isinstance(us_macro.get("indices"), dict) else {}
            for sym, disp in (("SPY", "SPY"), ("QQQ", "QQQ"), ("SMH", "SMH半导体ETF")):
                info = idx_items.get(sym) if isinstance(idx_items.get(sym), dict) else {}
                if info.get("price") is not None:
                    tag = "盘前" if info.get("is_premarket") else "盘中/最新"
                    chg = info.get("change_pct")
                    chg_txt = f" {float(chg):+.2f}%" if isinstance(chg, (int, float)) else ""
                    vwap_txt = ""
                    if info.get("above_vwap") is True:
                        vwap_txt = "（站上VWAP）"
                    elif info.get("above_vwap") is False:
                        vwap_txt = "（位于VWAP下方）"
                    m_lines.append(f"{disp}[{tag}] {float(info['price']):.2f}{chg_txt}{vwap_txt}")
            fg = us_macro.get("fear_greed") if isinstance(us_macro.get("fear_greed"), dict) else {}
            if fg.get("status") == "ok" and fg.get("score") is not None:
                m_lines.append(f"市场恐慌贪婪指数 {fg['score']}/100（{fg.get('label', '')}）")
            m_cal = us_macro.get("macro_calendar") if isinstance(us_macro.get("macro_calendar"), dict) else {}
            cal_line = ""
            if m_cal.get("is_high_risk_day") and m_cal.get("warning_banner"):
                cal_line = f"\n- **【宏观事件排雷】{m_cal['warning_banner']}**"
            elif m_cal.get("yield_spread_10y2y") is not None:
                cal_line = f"\n- 美债 10Y-2Y 期限利差：{m_cal['yield_spread_10y2y']:+.2f}%"
            if m_lines or cal_line:
                selloff_note = "；当前大盘处于单边承压状态，严控逆势抄底" if us_macro.get("broad_market_selloff") else ""
                header_body = ("- " + " | ".join(m_lines) + selloff_note) if m_lines else ""
                sections.append("## 美股宏观与大盘即时水位\n" + (header_body + cal_line).lstrip("\n"))

        # 2. Pre-market / Intraday / Post-market 5m Session Block
        is_post_close = self._is_post_close_context(context)
        ext_sess_date = str(ext.get("session_date") or "")[:10]
        ctx_analysis_date = str(context.get("analysis_date") or context.get("date") or "")[:10]
        ext_is_same_day = not (ext_sess_date and ctx_analysis_date and ext_sess_date != ctx_analysis_date)
        if ext.get("status") == "ok" and (
            ext.get("has_premarket") or ext.get("has_regular") or ext.get("has_postmarket")
        ):
            s_rows: List[str] = []
            prev_c = ext.get("prev_regular_close")
            if prev_c is not None:
                s_rows.append(f"| 前一常规交易日收盘价 | {float(prev_c):.2f} 美元 |")
            if not is_post_close and ext.get("has_premarket") and ext.get("premarket_price") is not None:
                gap = ext.get("premarket_gap_pct")
                gap_str = f"{float(gap):+.2f}%" if gap is not None else "N/A"
                pm_rvol = ext.get("premarket_rvol")
                pm_rvol_str = f"{float(pm_rvol):.2f}x（对比近10日同刻盘前均量）" if pm_rvol is not None else "N/A"
                pm_vwap = ext.get("premarket_vwap")
                pm_vwap_pos = (
                    "站稳盘前VWAP上方（买盘承接强）"
                    if ext.get("above_premarket_vwap") is True
                    else ("跌破盘前VWAP（抛压占优，谨防冲高回落）" if ext.get("above_premarket_vwap") is False else "")
                )
                s_rows.append(f"| 盘前最新价（美东 {ext.get('premarket_last_time_et') or '最新'}） | {float(ext['premarket_price']):.2f} 美元（跳空 {gap_str}） |")
                if ext.get("premarket_high") is not None and ext.get("premarket_low") is not None:
                    s_rows.append(f"| 盘前区间（高 / 低） | {float(ext['premarket_high']):.2f} / {float(ext['premarket_low']):.2f} 美元 |")
                if pm_vwap is not None:
                    s_rows.append(f"| 盘前 VWAP（均价线） | {float(pm_vwap):.2f} 美元 {pm_vwap_pos} |")
                s_rows.append(f"| 盘前同刻量比（Pre-market RVOL） | {pm_rvol_str} |")
            if ext.get("has_regular") and ext.get("regular_price") is not None:
                reg_rvol = ext.get("intraday_rvol")
                reg_rvol_str = (
                    f"{float(reg_rvol):.2f}x（对比近10日常规盘全天均量）"
                    if (reg_rvol is not None and is_post_close)
                    else (f"{float(reg_rvol):.2f}x（对比历史同刻累计量）" if reg_rvol is not None else "N/A")
                )
                reg_vwap = ext.get("intraday_vwap")
                reg_vwap_pos = (
                    "收于日内VWAP上方（全天买方占优）"
                    if (ext.get("above_intraday_vwap") is True and is_post_close)
                    else (
                        "位于日内VWAP上方（买方占优）"
                        if ext.get("above_intraday_vwap") is True
                        else (
                            "收于日内VWAP下方（全天卖方占优）"
                            if (ext.get("above_intraday_vwap") is False and is_post_close)
                            else ("受制于日内VWAP下方（卖方占优）" if ext.get("above_intraday_vwap") is False else "")
                        )
                    )
                )
                reg_price_label = (
                    ("今日常规盘收盘价" if ext_is_same_day else f"最近常规盘收盘价（{ext_sess_date}）")
                    if is_post_close
                    else "盘中最新价"
                )
                reg_rvol_label = (
                    ("今日全天量比（Full-Session RVOL）" if ext_is_same_day else "最近交易日全天量比（Full-Session RVOL）")
                    if is_post_close
                    else "盘中同刻量比（Intraday RVOL）"
                )
                s_rows.append(f"| {reg_price_label} | {float(ext['regular_price']):.2f} 美元 |")
                if is_post_close and ext.get("regular_open") is not None and ext.get("regular_high") is not None and ext.get("regular_low") is not None:
                    clv_val = ext.get("regular_clv")
                    clv_desc = ""
                    if isinstance(clv_val, (int, float)):
                        if clv_val >= 0.70:
                            clv_desc = f"（收盘位置强度 CLV={float(clv_val):.2f}，强势收于高位）"
                        elif clv_val <= 0.25:
                            clv_desc = f"（收盘位置强度 CLV={float(clv_val):.2f}，极弱收于全天低点附近）"
                        else:
                            clv_desc = f"（收盘位置强度 CLV={float(clv_val):.2f}）"
                    s_rows.append(
                        f"| 今日常规盘 OHLC（开 / 高 / 低） | {float(ext['regular_open']):.2f} / {float(ext['regular_high']):.2f} / {float(ext['regular_low']):.2f} 美元{clv_desc} |"
                    )
                if is_post_close and ext.get("is_gap_and_fade"):
                    op_gap = ext.get("opening_gap_pct")
                    oc_chg = ext.get("open_to_close_pct")
                    s_rows.append(
                        f"| ⚠️ 日内形态警示 | **跳空派发/假突破（Gap-and-Fade）**：开盘跳空 {float(op_gap or 0):+.2f}% 后盘中单边回落 {float(oc_chg or 0):+.2f}%，严禁次日平开追涨或沿用盘前跳空看多逻辑 |"
                    )
                if reg_vwap is not None:
                    s_rows.append(f"| 日内 VWAP（分时均价线） | {float(reg_vwap):.2f} 美元 {reg_vwap_pos} |")
                if ext.get("orb_high") is not None and ext.get("orb_low") is not None:
                    s_rows.append(f"| 开盘15分钟区间（ORB 高 / 低） | {float(ext['orb_high']):.2f} / {float(ext['orb_low']):.2f} 美元 |")
                s_rows.append(f"| {reg_rvol_label} | {reg_rvol_str} |")
            if ext.get("has_postmarket") and ext.get("postmarket_price") is not None:
                post_p = float(ext["postmarket_price"])
                reg_c = ext.get("regular_price")
                if reg_c is not None and float(reg_c) > 0:
                    ah_delta = (post_p - float(reg_c)) / float(reg_c) * 100.0
                    ah_note = f"（较今日收盘 {ah_delta:+.2f}%）"
                elif ext.get("postmarket_change_pct") is not None:
                    ah_note = f"（较昨收 {float(ext['postmarket_change_pct']):+.2f}%）"
                else:
                    ah_note = ""
                s_rows.append(
                    f"| 盘后最新价（美东 {ext.get('postmarket_last_time_et') or '最新'}） | {post_p:.2f} 美元{ah_note} |"
                )
            if s_rows:
                sec_title = (
                    "## 收盘与盘后分时量价快照（复盘全天资金承接与盘后异动，制定下一交易日计划）"
                    if is_post_close
                    else "## 盘前与盘中分时量价快照（判断今日开盘方向与资金承接真伪）"
                )
                sections.append(
                    f"{sec_title}\n| 指标 | 数值 |\n|------|------|\n" + "\n".join(s_rows)
                )

        # 3. Buying vs Selling Money Flow & Options Positioning
        flow_lines: List[str] = []
        if flow.get("status") == "ok":
            ud_ratio = flow.get("up_down_volume_ratio")
            ud_str = f"{float(ud_ratio):.2f}x" if ud_ratio is not None else "N/A"
            cmf = flow.get("cmf_20d")
            cmf_str = f"{float(cmf):+.3f}" if cmf is not None else "N/A"
            flow_lines.append(
                f"- 近{flow.get('window_days', 20)}日买卖盘量能对比：上涨日均量/下跌日均量 = **{ud_str}** | "
                f"CMF资金流 = **{cmf_str}** | 判定：**{flow.get('flow_label', '均衡')}**"
            )
        if opt.get("status") == "ok":
            pc_vol = opt.get("put_call_volume_ratio")
            pc_oi = opt.get("put_call_oi_ratio")
            cw = opt.get("call_wall")
            pw = opt.get("put_wall")
            pc_vol_str = f"{float(pc_vol):.2f}" if pc_vol is not None else "N/A"
            pc_oi_str = f"{float(pc_oi):.2f}" if pc_oi is not None else "N/A"
            cw_str = f"{float(cw):.2f} 美元" if cw is not None else "N/A"
            pw_str = f"{float(pw):.2f} 美元" if pw is not None else "N/A"
            flow_lines.append(
                f"- 近期期权多空定位：Put/Call 成交比 = **{pc_vol_str}**（持仓比 {pc_oi_str}） | "
                f"上方 Call Wall 阻力位 = **{cw_str}** | 下方 Put Wall 支撑位 = **{pw_str}** | "
                f"情绪：**{opt.get('sentiment_label', '均衡')}**"
            )
        if flow_lines:
            sections.append("## 买盘 vs 卖盘资金流与期权多空墙\n" + "\n".join(flow_lines))

        # 4. Finnhub Institutional Trio & Adanos Retail Sentiment Contrarian Block
        inst_lines: List[str] = []
        if inst.get("status") == "ok":
            earn = inst.get("earnings") if isinstance(inst.get("earnings"), dict) else None
            if earn:
                e_parts = [f"财报日期 {earn.get('date')}（{earn.get('hour_label', '')}，距今 {earn.get('days_from_today')} 天）"]
                if earn.get("eps_estimate") is not None:
                    e_parts.append(f"预期EPS {earn['eps_estimate']}")
                if earn.get("eps_actual") is not None:
                    surp = f"（超预期 {earn['eps_surprise_pct']:+.2f}%）" if earn.get("eps_surprise_pct") is not None else ""
                    e_parts.append(f"实际EPS **{earn['eps_actual']}**{surp}")
                if earn.get("verdict"):
                    e_parts.append(f"结论：**{earn['verdict']}**")
                inst_lines.append("- 财报预期与披露：" + " | ".join(e_parts))
            rec = inst.get("analyst_consensus") if isinstance(inst.get("analyst_consensus"), dict) else None
            if rec:
                inst_lines.append(
                    f"- 华尔街投行评级共识（共 {rec['total']} 家）：StrongBuy {rec['strong_buy']} / Buy {rec['buy']} / "
                    f"Hold {rec['hold']} / Sell {rec['sell'] + rec['strong_sell']}（看多占比 **{rec['bullish_pct']}%**，"
                    f"近期趋势：**{rec['shift_note']}**）"
                )
            ins = inst.get("insider_sentiment") if isinstance(inst.get("insider_sentiment"), dict) else None
            if ins:
                inst_lines.append(
                    f"- 高管内部人买卖（近{ins['months_sampled']}个月 MSPR={ins['avg_mspr']:+.1f}，"
                    f"净变动 {ins['net_share_change']:+,d} 股）：**{ins['label']}**"
                )
        if soc.get("status") == "ok":
            r_txt = f"Reddit热度 {soc['reddit_buzz']}/100（情绪 {soc.get('reddit_sentiment')}）" if soc.get("reddit_buzz") is not None else ""
            x_txt = f"X热度 {soc['x_buzz']}/100" if soc.get("x_buzz") is not None else ""
            detail = "，".join(p for p in (r_txt, x_txt) if p)
            detail_wrap = f"（{detail}）" if detail else ""
            inst_lines.append(f"- 散户社交热度反指{detail_wrap}：**{soc.get('contrarian_label')}**")
        if inst_lines:
            sections.append("## 华尔街机构信号与散户情绪反指（防追高/验财报真伪）\n" + "\n".join(inst_lines))

        # 5. Deterministic 5-Factor Quantitative Prior Anchor Score (breaks LLM 59-point pile-up)
        quant_info = self._compute_us_quant_anchor(context)
        if quant_info:
            q_score = quant_info["anchor_score"]
            q_band_lo = max(0, q_score - 12)
            q_band_hi = min(100, q_score + 12)
            p = quant_info["parts"]
            flags_txt = f"\n- 硬性风控修正：{'；'.join(quant_info['flags'])}" if quant_info.get("flags") else ""
            sections.append(
                "## 五维量化先验评分锚点（消除主观同分扎堆，决策打分基准）\n"
                f"- **量化先验锚定分（`quant_anchor_score`）**：**{q_score} / 100**（合理事件微调区间：**{q_band_lo}–{q_band_hi} 分**）\n"
                f"- 五维拆解：趋势均线结构 {p['trend']:.1f}/25 | 相对强弱(RS) {p['rs']:.1f}/20 | "
                f"量价与资金真伪 {p['flow']:.1f}/25 | 期权墙与乖离赔率 {p['rr']:.1f}/15 | 宏观水位平滑分 {p['macro']:.1f}/15"
                f"{flags_txt}\n"
                "- 评分纪律：请以该先验分为中心，仅根据“近24h未定价实质新催化 vs 已消化旧闻/监管诉讼利空”进行 `[-12, +12]` 分调整；"
                "若判断为观望，请保留先验分所反映的真实强弱梯度（如 45 / 51 / 55 / 58），**严禁把不同强弱的股票一律打成 59 分**。"
            )

        return "\n\n".join(sections)

    @staticmethod
    def _compute_us_quant_anchor(context: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Compute deterministic 0-100 five-factor quantitative prior score for US equities."""
        if not isinstance(context, dict):
            return None
        code = str(context.get("code") or "")
        m_ctx = context.get("market_context") if isinstance(context.get("market_context"), dict) else {}
        market = str(m_ctx.get("market") or context.get("market") or get_market_for_stock(code) or "").lower()
        if market != "us":
            return None

        today = context.get("today") if isinstance(context.get("today"), dict) else {}
        trend = context.get("trend_analysis") if isinstance(context.get("trend_analysis"), dict) else {}
        ext = context.get("extended_session") if isinstance(context.get("extended_session"), dict) else {}
        flow = context.get("money_flow") if isinstance(context.get("money_flow"), dict) else {}
        rs = context.get("relative_strength") if isinstance(context.get("relative_strength"), dict) else {}
        opt = context.get("options_positioning") if isinstance(context.get("options_positioning"), dict) else {}
        regime = context.get("market_regime") if isinstance(context.get("market_regime"), dict) else {}
        us_macro = context.get("us_macro_context") if isinstance(context.get("us_macro_context"), dict) else {}

        def _f(v: Any) -> Optional[float]:
            if v is None or isinstance(v, bool):
                return None
            try:
                n = float(v)
                return None if (math.isnan(n) or math.isinf(n)) else n
            except (TypeError, ValueError):
                return None

        price = _f(ext.get("effective_price")) or _f((context.get("realtime") or {}).get("price")) or _f(today.get("close"))
        if price is None or price <= 0:
            return None

        ma5 = _f(today.get("ma5")) or _f(trend.get("ma5"))
        ma10 = _f(today.get("ma10")) or _f(trend.get("ma10"))
        ma20 = _f(today.get("ma20")) or _f(trend.get("ma20"))
        ma50 = _f(today.get("ma50")) or _f(trend.get("ma50"))
        bias_ma5 = _f(trend.get("bias_ma5"))
        if bias_ma5 is None and ma5 and ma5 > 0:
            bias_ma5 = (price - ma5) / ma5 * 100.0

        is_post_close = (
            context.get("market_session") in ("post_market", "closed")
            and not bool(context.get("is_intraday"))
            and not bool(context.get("before_regular_open"))
        )
        flags: List[str] = []

        # 1) Trend & MA Structure (0 - 25): separates true bullish alignment from inverted bounce (TSLA/GOOGL)
        trend_pts = 12.5
        if ma5 and ma10 and ma20:
            # MA50 缺失时不给"中期也确认"的加分（缺数据不等于确认成功）
            if price >= ma5 > ma10 > ma20:
                trend_pts = 22.0 + (3.0 if (ma50 is not None and ma20 >= ma50) else 0.0)
            elif price >= ma20 and ma10 >= ma20:
                trend_pts = 18.0 + (0.0 if ma50 is None else (2.0 if price >= ma50 else -1.5))
            elif price >= ma20 and ma10 < ma20:
                # Weak / inverted bounce (MA10 < MA20, e.g. TSLA 366 < 384 or GOOGL)
                trend_pts = 11.5
                flags.append("均线仍倒挂(MA10<MA20)，属反弹修复而非主升多头")
            elif price < ma20 and ma10 >= ma20:
                trend_pts = 9.0
            else:
                trend_pts = 5.0
        elif ma20:
            trend_pts = 18.0 if price >= ma20 else 7.5
        trend_pts = max(0.0, min(25.0, trend_pts))

        # 2) Relative Strength vs SPY (0 - 20)
        ex20 = _f(rs.get("excess_20d"))
        ex60 = _f(rs.get("excess_60d"))
        if ex20 is not None or ex60 is not None:
            blend_ex = (ex20 or 0.0) * 0.65 + (ex60 if ex60 is not None else (ex20 or 0.0)) * 0.35
            rs_pts = max(2.0, min(20.0, 10.0 + blend_ex * 0.8))
        else:
            t_strength = _f(trend.get("trend_strength"))
            rs_pts = max(4.0, min(18.0, (t_strength / 100.0) * 18.0)) if t_strength is not None else 10.0

        # 3) Volume / Money Flow & Intraday Close Quality (0 - 25)
        flow_pts = 12.5
        cmf = _f(flow.get("cmf_20d"))
        ud_vol = _f(flow.get("up_down_volume_ratio"))
        if cmf is not None:
            flow_pts += max(-4.0, min(4.0, cmf * 20.0))
        if ud_vol is not None:
            flow_pts += max(-3.0, min(3.0, (ud_vol - 1.0) * 4.0))

        is_gap_fade = bool(is_post_close and ext.get("is_gap_and_fade"))
        if is_gap_fade and ext.get("has_postmarket"):
            pm_after_p = _f(ext.get("postmarket_price"))
            reg_close_p = _f(ext.get("regular_price"))
            if pm_after_p and reg_close_p and reg_close_p > 0 and (pm_after_p - reg_close_p) / reg_close_p * 100.0 >= 2.5:
                # 盘后上涨只作为证据和次日条件，不撤销日内假突破的买入限制（与系统提示"盘后统一作次日条件计划"一致）
                flags.append(
                    f"盘后较收盘上涨 {(pm_after_p - reg_close_p) / reg_close_p * 100.0:+.2f}%，"
                    "需次日开盘放量确认后才能解除假突破限制"
                )
        thin_pm_gap = False
        if is_post_close and ext.get("has_regular"):
            clv = _f(ext.get("regular_clv"))
            reg_rvol = _f(ext.get("intraday_rvol"))
            above_vwap = ext.get("above_intraday_vwap")
            if clv is not None:
                flow_pts += (clv - 0.5) * 8.0  # [-4, +4]
            if above_vwap is True:
                flow_pts += 2.0
            elif above_vwap is False:
                flow_pts -= 2.5
            if reg_rvol is not None and reg_rvol >= 1.25:
                flow_pts += 2.0 if (clv is None or clv >= 0.5) else -2.0
            if is_gap_fade:
                flow_pts -= 6.0
                flags.append("日内高开低走跌破VWAP(Gap-and-Fade)，买盘承接失败")
        elif ext.get("has_premarket"):
            pm_gap = _f(ext.get("premarket_gap_pct")) or 0.0
            pm_rvol = _f(ext.get("premarket_rvol"))
            pm_vwap = _f(ext.get("premarket_vwap"))
            pm_p = _f(ext.get("premarket_price"))
            if pm_gap >= 2.0 and pm_rvol is not None and pm_rvol < 1.0:
                thin_pm_gap = True
                flow_pts -= 5.0
                flags.append(f"盘前缩量跳空({pm_gap:+.2f}%, RVOL={pm_rvol:.2f}x<1.0)，警惕诱多回落")
            elif pm_gap >= 1.2 and pm_rvol is not None and pm_rvol >= 1.3 and ext.get("above_premarket_vwap") is True:
                flow_pts += 4.5
            elif pm_p and pm_vwap and pm_vwap > 0:
                vwap_diff_pct = (pm_p - pm_vwap) / pm_vwap * 100.0
                # Do NOT penalize thin pre-market noise within -0.35% of VWAP (fixes AVGO 389.94 vs 390.50 miss)
                if vwap_diff_pct < -0.5:
                    flow_pts -= 2.5
                elif vwap_diff_pct >= 0.15:
                    flow_pts += 1.5
        flow_pts = max(0.0, min(25.0, flow_pts))

        # 4) Options Wall Room & Bias Risk-Reward (0 - 15)
        rr_pts = 9.5
        call_wall = _f(opt.get("call_wall"))
        capped_by_call_wall = False
        if call_wall and call_wall > 0 and price > 0:
            upside_to_wall_pct = (call_wall - price) / price * 100.0
            if 0.0 <= upside_to_wall_pct <= 1.2:
                rr_pts -= 4.5
                capped_by_call_wall = True
                flags.append(f"现价紧贴上方期权Call墙({call_wall:.2f})，短线盈亏比受限")
            elif upside_to_wall_pct >= 4.0:
                rr_pts += 2.5
        if bias_ma5 is not None:
            if bias_ma5 > 8.0:
                rr_pts -= 5.0
                flags.append(f"短期乖离率偏高(bias_ma5={bias_ma5:+.1f}%)，追高赔率差")
            elif bias_ma5 > 5.0:
                rr_pts -= 2.5
            elif -2.5 <= bias_ma5 <= 3.5:
                rr_pts += 2.5
        rsi_12 = _f(trend.get("rsi_12"))
        if is_post_close and rsi_12 is not None and rsi_12 >= 72.0 and (bias_ma5 or 0.0) >= 5.0:
            rr_pts -= 2.5
            flags.append(f"收盘RSI({rsi_12:.1f})进入超买警戒区，宜等回踩")
        rr_pts = max(0.0, min(15.0, rr_pts))

        # 5) Smooth Macro Waterline (0 - 15): replaces binary SPY < MA200 cliff
        macro_pts = 9.0
        spy_close = _f(regime.get("close"))
        spy_ma200 = _f(regime.get("ma200"))
        if spy_close and spy_ma200 and spy_ma200 > 0:
            spy_dist_pct = (spy_close - spy_ma200) / spy_ma200 * 100.0
            macro_pts = max(3.0, min(14.0, 9.5 + spy_dist_pct * 0.9))
        vix_val = _f(((us_macro.get("macro") or {}).get("vix") or {}).get("value"))
        if vix_val is not None:
            if vix_val >= 28.0:
                macro_pts -= 3.5
            elif vix_val >= 22.0:
                macro_pts -= 1.5
            elif vix_val <= 18.0:
                macro_pts += 1.5
        if us_macro.get("broad_market_selloff"):
            macro_pts -= 3.0
        macro_pts = max(0.0, min(15.0, macro_pts))

        anchor = int(round(max(15.0, min(92.0, trend_pts + rs_pts + flow_pts + rr_pts + macro_pts))))
        # 数据覆盖：哪些因子有真实输入、哪些按中性默认值计分（报告与提示词据此说明未知项）
        missing_factors: List[str] = []
        if ma50 is None:
            missing_factors.append("MA50")
        if ex20 is None and ex60 is None:
            missing_factors.append("相对强弱")
        if cmf is None and ud_vol is None:
            missing_factors.append("资金流")
        if not call_wall:
            missing_factors.append("期权墙")
        if not (spy_close and spy_ma200) and vix_val is None:
            missing_factors.append("宏观水位")
        if missing_factors:
            flags.append("以下因子缺数据、按中性计分：" + "、".join(missing_factors))
        return {
            "anchor_score": anchor,
            "missing_factors": missing_factors,
            "is_post_close": is_post_close,
            "is_gap_and_fade": is_gap_fade,
            "thin_pm_gap": thin_pm_gap,
            "inverted_ma_call_wall": bool(ma10 and ma20 and ma10 < ma20 and capped_by_call_wall),
            "parts": {
                "trend": round(trend_pts, 1),
                "rs": round(rs_pts, 1),
                "flow": round(flow_pts, 1),
                "rr": round(rr_pts, 1),
                "macro": round(macro_pts, 1),
            },
            "flags": flags,
        }

    @classmethod
    def _apply_us_quant_anchor_guardrail(
        cls,
        result: AnalysisResult,
        quant_info: Dict[str, Any],
        *,
        has_position: Optional[bool] = None,
    ) -> None:
        """Bound LLM sentiment_score drift around quant_anchor_score and block confirmed bull-trap chases."""
        if not result or not isinstance(quant_info, dict):
            return
        anchor = int(quant_info.get("anchor_score") if quant_info.get("anchor_score") is not None else 50)
        if isinstance(getattr(result, "dashboard", None), dict) and quant_info.get("missing_factors"):
            # 缺数据的因子随结果保存，决策层据此标注数据置信度
            result.dashboard["missing_factors"] = list(quant_info.get("missing_factors") or [])
        raw_cur = getattr(result, "sentiment_score", None)
        cur_score = int(raw_cur) if isinstance(raw_cur, (int, float)) else 50
        bounded = max(anchor - 12, min(anchor + 12, cur_score))

        # Break artificial 59-point pile-up when LLM defaulted to 59 despite a lower quantitative prior
        if cur_score == 59 and getattr(result, "decision_type", "") == "hold" and anchor <= 56:
            bounded = anchor

        def _sync_downgraded_hold_dashboard(bias: str, reason_note: str) -> None:
            result.dashboard = _normalize_dashboard_signal_fields(
                result.dashboard,
                "hold",
                has_conflict=True,
                hold_bias=bias,
                has_position=has_position,
                operation_advice=result.operation_advice,
            )
            if reason_note and isinstance(result.dashboard, dict):
                core = result.dashboard.get("core_conclusion")
                if isinstance(core, dict):
                    core["one_sentence"] = reason_note

        # 买入禁令按市场条件独立记录（与原判是买入还是观望无关）：之后的校准、决策层改写都必须复核它。
        # 解除条件写明：需下一时段真实行情确认后才可入场
        guard_record: Optional[Dict[str, Any]] = None
        if quant_info.get("is_gap_and_fade"):
            guard_record = {
                "kind": "gap_and_fade",
                "reason": "今日高开低走跌破日内VWAP（假突破派发），当前先观望等待回踩企稳或放量收复",
                "lift_condition": "下一交易日放量收复日内VWAP并收线站稳后再评估",
            }
        elif quant_info.get("inverted_ma_call_wall") and anchor < 60:
            guard_record = {
                "kind": "inverted_ma_call_wall",
                "reason": "中期均线仍倒挂且现价紧贴上方期权Call墙，追高赔率不足，先观望等待确认",
                "lift_condition": "均线修复或放量突破 Call 墙后再评估",
            }
        elif quant_info.get("thin_pm_gap"):
            guard_record = {
                "kind": "thin_pm_gap",
                "reason": "盘前缩量跳空，量能不足以确认，先观望：开盘后放量站稳盘前高点或日内VWAP再考虑入场",
                "lift_condition": "开盘后放量站稳盘前高点或日内VWAP",
            }
        if guard_record is not None:
            if not isinstance(result.dashboard, dict):
                result.dashboard = {}
            result.dashboard["entry_guard"] = dict(
                guard_record,
                source="us_quant_anchor",
                session="post_close" if quant_info.get("is_post_close") else "pre_or_intraday",
            )

        force_hold_reason = ""
        if quant_info.get("is_gap_and_fade") and getattr(result, "decision_type", "") == "buy":
            bounded = min(bounded, 56)
            force_hold_reason = "今日高开低走跌破日内VWAP（假突破派发），当前先观望等待回踩企稳或放量收复"
        elif (
            quant_info.get("inverted_ma_call_wall")
            and getattr(result, "decision_type", "") == "buy"
            and anchor < 60
        ):
            bounded = min(bounded, 57)
            force_hold_reason = "中期均线仍倒挂且现价紧贴上方期权Call墙，追高赔率不足，先观望等待确认"
        elif quant_info.get("thin_pm_gap") and getattr(result, "decision_type", "") == "buy":
            bounded = min(bounded, 58)
            force_hold_reason = "盘前缩量跳空，量能不足以确认，先观望：开盘后放量站稳盘前高点或日内VWAP再考虑入场"

        if force_hold_reason:
            guard_kind = (
                "gap_and_fade" if quant_info.get("is_gap_and_fade")
                else ("inverted_ma_call_wall" if quant_info.get("inverted_ma_call_wall") else "thin_pm_gap")
            )
            result.sentiment_score = max(40, bounded)
            result.decision_type = "hold"
            result.trend_prediction = "震荡"
            result.operation_advice = "持有" if has_position is True else "观望"
            _sync_downgraded_hold_dashboard("neutral", force_hold_reason)
            if not isinstance(result.dashboard, dict):
                result.dashboard = {}
            if isinstance(result.dashboard, dict):
                # 买入禁令随结果保存：之后的校准、改写都不得把它重新升级为买入
                result.dashboard["entry_guard"] = dict(
                    guard_record or {},
                    kind=guard_kind,
                    source="us_quant_anchor",
                    reason=force_hold_reason,
                    downgraded_from="buy",
                )
            return

        if bounded != cur_score:
            cur_sig = getattr(result, "decision_type", "hold")
            if cur_sig == "hold":
                result.sentiment_score = max(40, min(59, bounded))
            elif cur_sig == "buy":
                if bounded >= 60:
                    result.sentiment_score = min(100, bounded)
                else:
                    result.sentiment_score = max(40, min(58, bounded))
                    result.decision_type = "hold"
                    result.trend_prediction = "震荡偏多"
                    result.operation_advice = "持有" if has_position is True else "观望"
                    _sync_downgraded_hold_dashboard(
                        "bullish",
                        f"量化先验锚定分（{anchor}分）尚未达右侧追买阈值，当前先观望等待回踩更优买点",
                    )
            elif cur_sig == "sell" and bounded <= 39:
                result.sentiment_score = max(0, bounded)

    def _build_market_focus_questions(self, context: Dict[str, Any]) -> str:
        """Return market-aware checklist questions for the LLM."""
        market = self._resolve_market_context(context).get("market", "cn")
        if market == "us":
            if self._is_post_close_context(context):
                return f"""### 重点关注（收盘复盘与次日计划，必须明确回答）：
1. **今日收盘K线与分时承接审计**：今日收盘位置强度（`CLV`）与收盘价相对日内 VWAP 位置说明全天是“真突破资金锁仓”还是“高开低走派发诱多（Gap-and-Fade）”？盘后（16:00 ET 后）是否有财报或突发消息改变定性？
2. **催化时效复核**：当前检索到的利好究竟是盘后刚出的未消化新催化，还是上午/前几日已被今日高开兑现甚至派发的旧闻（Priced-in）？
3. **宏观、板块与期权墙赔率**：结合美国本土宏观（10Y美债/VIX/SPY水位）、20日涨跌量比/CMF 资金流及上方 Call Wall / 下方 Put Wall 距离，次日追涨盈亏比是否足够（≥1.8）？`China exposure` 是否仅需低权重处理？
4. **估值与财报窗口**：估值与增速是否匹配？下次财报日是否在 {TIME_STOP_TRADING_DAYS} 个交易日内（交易计划的持仓期）？若是，是否应该等财报后再买 / 降低仓位？
5. **五维量化先验分对齐**：你的最终 `sentiment_score` 相对上方 `quant_anchor_score` 做了多少分微调？理由是什么？（严禁无故偏离超过 ±12 分或将不同强弱的观望股一律填成 59 分）。
6. **下一交易日 If-Then 执行剧本**：结合用户真实持仓状态，给出**下一交易日**右侧突破确认价、低于今日收盘价的回踩低吸区间（严禁把低吸位设在今日收盘价上方！）与硬止损位，并精确填入 `battle_plan.intraday_watch`（收盘后严禁填 `gap_and_go`）。"""
            return f"""### 重点关注（必须明确回答）：
1. SEC/财报/公司指引是否出现超预期或下修？当前检索到的消息究竟是“近24h未消化的隔夜新催化”，还是“已被前几日涨跌幅定价的旧闻（Priced-in）”？
2. `China exposure` 是高/中/低？美国本土宏观（10Y美债/VIX/美联储/关税/出口管制）与所属板块共振方向如何？中国政策是否应该成为核心因子，还是只能低权重引用？
3. 买盘还是卖盘占优？结合盘前/盘中同刻量比（RVOL）、现价相对盘前/日内 VWAP 位置、20日涨跌量比/CMF 资金流，以及 insider selling、诉讼、监管调查、short interest 或 put/call 异动（Call/Put 行权价墙）做出量化判断。
4. 估值与业绩增速是否匹配？消息面会不会改变估值锚？
5. 技术面与今日剧本选择：应该采用强催化跳空跟进（earnings gap hold / 突破盘前高点或站稳盘前 VWAP）、breakout retest，还是回踩关键支撑/Put墙再进？不要机械套用 A股 MA5/MA10 模式，也不要在强催化放量突破时无脑死等 MA10 回踩导致踏空。
6. **财报窗口与五维先验分对齐**：下次财报日是否在 {TIME_STOP_TRADING_DAYS} 个交易日内（交易计划的持仓期）？若是，是否应该等财报后再买 / 降低仓位？你的 `sentiment_score` 相对 `quant_anchor_score` 做了多少事件微调（保持梯度，严禁扎堆 59 分）？
7. **开盘 If-Then 预案与现在到底该买、该等、还是该卖？** 结合用户当前真实持仓状态，写出强势突破、回踩承接、破位失效三种走法的精确触发价格/信号，并填好 `battle_plan.intraday_watch` 供盘中自动盯盘；如果结论是持有或观望，必须写清“什么条件下卖出、什么条件下加仓”。"""
        if market == "hk":
            return """### 重点关注（必须明确回答）：
1. HKEX 公告里是否有业绩、profit warning、配股、回购或分红等关键事项？
2. 公司对内地业务/客户/资产是否敏感？内地政策该给多高权重？
3. 是否存在融资摊薄、诉讼调查或明显的盈利下修风险？
4. 行业景气、南向资金和估值是否支持当前仓位判断？
5. 技术面是否支持区间突破、公告确认位、均线支撑或回测再进？不要机械套用 A股 MA5/MA10 模式。
6. **公告窗口**：业绩公告/财报日是否在 3 个交易日内？若是，是否应等公告后再建仓？
7. **现在到底该买、该等、还是该卖？** 写出触发价格/信号；如果结论是持有或观望，必须写清“什么条件下卖出、什么条件下加仓”。"""
        return """### 重点关注（必须明确回答）：
1. 是否满足 MA5>MA10>MA20 多头排列？
2. 当前乖离率是否在安全范围内（<5%）？超过5%必须标注“严禁追高”
3. 量能是否配合（缩量回调/放量突破）？
4. 筹码结构是否健康？
5. 消息面有无重大利空？（减持、处罚、业绩变脸、政策利空等）
6. 是否存在涨停/交易约束/T+1 等执行层限制，导致“理论买点”在实盘中未必可成交？
7. 是否为特殊交易规则股票？ST股涨跌停 ±5%，科创板/创业板 ±20%，北交所 ±30%——乖离率阈值需相应调整。
8. **现在到底该买、该等、还是该卖？** 写出触发价格/信号；如果结论是持有或观望，必须写清“什么条件下卖出、什么条件下加仓”。"""

    def _build_market_snapshot(self, context: Dict[str, Any]) -> Dict[str, Any]:
        """构建当日行情快照（展示用）"""
        today = context.get('today', {}) or {}
        realtime = context.get('realtime', {}) or {}
        yesterday = context.get('yesterday', {}) or {}

        prev_close = yesterday.get('close')
        close = today.get('close')
        high = today.get('high')
        low = today.get('low')

        amplitude = None
        change_amount = None
        if prev_close not in (None, 0) and high is not None and low is not None:
            try:
                amplitude = (float(high) - float(low)) / float(prev_close) * 100
            except (TypeError, ValueError, ZeroDivisionError):
                amplitude = None
        if prev_close is not None and close is not None:
            try:
                change_amount = float(close) - float(prev_close)
            except (TypeError, ValueError):
                change_amount = None

        market = self._resolve_market_context(context).get("market", "cn")
        currency = {"cn": "元", "hk": "港元", "us": "美元"}.get(market, "元")
        snapshot = {
            "date": context.get('date', '未知'),
            "analysis_date": context.get('analysis_date') or context.get('date', '未知'),
            "close": self._format_price(close),
            "open": self._format_price(today.get('open')),
            "high": self._format_price(high),
            "low": self._format_price(low),
            "prev_close": self._format_price(prev_close),
            "pct_chg": self._format_percent(today.get('pct_chg')),
            "change_amount": self._format_price(change_amount),
            "amplitude": self._format_percent(amplitude),
            "volume": self._format_volume(today.get('volume'), market),
            "amount": self._format_amount(today.get('amount'), currency, market),
        }

        if realtime:
            snapshot.update({
                "price": self._format_price(realtime.get('price')),
                "volume_ratio": realtime.get('volume_ratio', 'N/A'),
                "turnover_rate": self._format_percent(realtime.get('turnover_rate')),
                "source": getattr(realtime.get('source'), 'value', realtime.get('source', 'N/A')),
            })

        # 盘前/盘中分析时，pipeline 已用实时报价覆盖 today（盘前为当日盘前时段的开高低收与成交量），
        # 上一交易日的完整日线在 yesterday 中。标注时段并附上上一交易日常规时段行情，
        # 避免报告把盘前高低点显示成"当日/昨日"全天行情。收盘后与旧记录不写这些字段，展示保持不变。
        live_view = self._resolve_live_quote_view(context, market)
        session = live_view["session"]
        if session:
            snapshot["session"] = session
            # 数据源没给出的开/高/低（pipeline 会用最新价合成占位）一律显示 N/A，不冒充真实区间
            if not live_view["open_ok"]:
                snapshot["open"] = "N/A"
            if not live_view["high_ok"]:
                snapshot["high"] = "N/A"
            if not live_view["low_ok"]:
                snapshot["low"] = "N/A"
            if not (live_view["high_ok"] and live_view["low_ok"]):
                snapshot["amplitude"] = "N/A"
            if session == 'pre_market' and live_view["high_ok"] and live_view["low_ok"]:
                snapshot["session_window"] = "美东 04:00 起"
            if live_view["prev"]:
                snapshot["prev_session"] = live_view["prev"]
            elif live_view["prev_warning"]:
                snapshot["prev_session_warning"] = live_view["prev_warning"]

        return snapshot

    def _resolve_live_quote_view(self, context: Dict[str, Any], market: str) -> Dict[str, Any]:
        """美股盘前/盘中注入实时报价时，判定时段、哪些开高低是数据源真实给出的、上一交易日日线是否可信。

        报告表格与喂给大模型的行情表共用这一份判定，保证两边口径一致。
        非美股、未注入实时报价、收盘后/休市一律返回空 session，展示保持原样。
        """
        view: Dict[str, Any] = {
            "session": "", "open_ok": True, "high_ok": True, "low_ok": True, "prev": None, "prev_warning": "",
        }
        if market != "us" or not context.get('quote_injected'):
            return view
        session = str(context.get('market_session') or '').strip()
        if session not in ('pre_market', 'trading'):
            return view
        view["session"] = session

        def _positive(value: Any) -> Optional[float]:
            try:
                number = float(value)
            except (TypeError, ValueError):
                return None
            return number if number > 0 and not math.isnan(number) else None

        ext = context.get('extended_session') if isinstance(context.get('extended_session'), dict) else {}
        # 扩展快照可能是限流冷却期返回的旧缓存：只有其 session_date 等于分析日时，它的盘前区间与前收日期才算今天的
        analysis_day = str(context.get('date') or '')[:10]
        ext_is_today = bool(analysis_day) and str(ext.get('session_date') or '')[:10] == analysis_day
        if session == 'pre_market':
            # 只有扩展快照给出当日盘前 5 分钟线区间时才是真实盘前开高低；否则 pipeline 用最新价合成 high=low=price
            has_pm = bool(ext.get('has_premarket')) and ext_is_today
            view["open_ok"] = has_pm and _positive(ext.get('premarket_open')) is not None
            view["high_ok"] = has_pm and _positive(ext.get('premarket_high')) is not None
            view["low_ok"] = has_pm and _positive(ext.get('premarket_low')) is not None
        else:
            flags = context.get('quote_ohlc_available')
            if isinstance(flags, dict):
                view["open_ok"] = bool(flags.get('open'))
                view["high_ok"] = bool(flags.get('high'))
                view["low_ok"] = bool(flags.get('low'))

        yesterday = context.get('yesterday')
        bar = self._build_prev_session_snapshot(yesterday, market)
        if not bar:
            return view

        # 是否展示只看日期：上一交易日取「扩展快照前收所在交易日」与「交易所日历推算」中较新者。
        # 两者都不可用（如未装 exchange-calendars 且扩展快照缺失）时照常展示，但注明未能校验，绝不凭猜测隐藏。
        candidates: List[str] = []
        ref_date = str(ext.get('prev_regular_session_date') or '')[:10]
        if ext_is_today and len(ref_date) == 10:
            candidates.append(ref_date)
        calendar_checked = False
        if has_exchange_calendar():
            cal_expected = self._expected_prev_us_session(context.get('date'))
            if cal_expected:
                candidates.append(cal_expected)
                calendar_checked = True
        expected = max(candidates) if candidates else None
        if expected and not calendar_checked and expected < bar["date"] < analysis_day:
            # 仅凭扩展快照推断、且数据库日线比它更新：快照前收所在日可能偏旧（如冷门股前一交易日缺 5 分钟线），
            # 不能据此隐藏，按"未能校验"处理
            expected = None
        if expected and bar["date"] != expected:
            view["prev_warning"] = (
                f"数据库最近日线为 {bar['date']}，上一交易日应为 {expected}，已不展示上一交易日日线；"
                "昨收与均线等技术指标可能滞后"
            )
            return view

        notes: List[str] = []
        if not expected:
            notes.append("未能校验该日线是否为上一交易日")
        ref_close = _positive(ext.get('prev_regular_close'))
        bar_close = _positive(yesterday.get('close')) if isinstance(yesterday, dict) else None
        if ref_close is not None and bar_close is not None:
            diff_pct = (bar_close - ref_close) / ref_close * 100.0
            # IEX/SIP 口径差通常只有几个基点（如 154.91 vs 154.94）；更大的差异只提示，不隐藏
            if abs(diff_pct) > 0.3:
                notes.append(f"收盘价与行情源前收 {ref_close:.2f} 相差 {diff_pct:+.2f}%（可能为收盘竞价或复权口径差）")
        if notes:
            bar = {**bar, "note": "；".join(notes)}
        view["prev"] = bar
        return view

    @staticmethod
    def _expected_prev_us_session(analysis_date: Any) -> Optional[str]:
        """分析日之前最近一个美股交易日（ISO）；无法解析时返回 None。"""
        try:
            current = date.fromisoformat(str(analysis_date)[:10])
        except (TypeError, ValueError):
            return None
        candidate = current
        for _ in range(10):
            candidate = candidate - timedelta(days=1)
            if candidate.weekday() >= 5:
                continue
            if is_market_open("us", candidate):
                return candidate.isoformat()
        return None

    def _build_prev_session_snapshot(self, yesterday: Any, market: str) -> Optional[Dict[str, Any]]:
        """上一交易日日线 OHLC（展示用）；数据不完整时返回 None，不做任何推断补齐。"""
        if not isinstance(yesterday, dict):
            return None
        if any(yesterday.get(key) is None for key in ('open', 'high', 'low', 'close')):
            return None
        raw_date = yesterday.get('date')
        volume = yesterday.get('volume')
        try:
            volume = float(volume) if volume is not None else None
            if volume is not None and math.isnan(volume):
                volume = None
        except (TypeError, ValueError):
            volume = None
        return {
            "date": str(raw_date)[:10] if raw_date else "N/A",
            "open": self._format_price(yesterday.get('open')),
            "high": self._format_price(yesterday.get('high')),
            "low": self._format_price(yesterday.get('low')),
            "close": self._format_price(yesterday.get('close')),
            "volume": self._format_volume(volume, market),
        }

    def _check_content_integrity(self, result: AnalysisResult) -> Tuple[bool, List[str]]:
        """Delegate to module-level check_content_integrity."""
        return check_content_integrity(result)

    def _build_integrity_complement_prompt(self, missing_fields: List[str]) -> str:
        """Build complement instruction for missing mandatory fields."""
        lines = ["### 补全要求：请在上方分析基础上补充以下必填内容，并输出完整 JSON："]
        for f in missing_fields:
            if f == "sentiment_score":
                lines.append("- sentiment_score: 0-100 综合评分")
            elif f == "operation_advice":
                lines.append("- operation_advice: 买入/加仓/持有/减仓/卖出/观望")
            elif f == "analysis_summary":
                lines.append("- analysis_summary: 综合分析摘要")
            elif f == "dashboard.core_conclusion.one_sentence":
                lines.append("- dashboard.core_conclusion.one_sentence: 一句话决策")
            elif f == "dashboard.intelligence.risk_alerts":
                lines.append("- dashboard.intelligence.risk_alerts: 风险警报列表（可为空数组）")
            elif f == "dashboard.battle_plan.sniper_points.stop_loss":
                lines.append("- dashboard.battle_plan.sniper_points.stop_loss: 止损价")
        return "\n".join(lines)

    def _build_integrity_retry_prompt(
        self,
        base_prompt: str,
        previous_response: str,
        missing_fields: List[str],
    ) -> str:
        """Build retry prompt using the previous response as the complement baseline."""
        complement = self._build_integrity_complement_prompt(missing_fields)
        previous_output = previous_response.strip()
        return "\n\n".join([
            base_prompt,
            "### 上一次输出如下，请在该输出基础上补齐缺失字段，并重新输出完整 JSON。不要省略已有字段：",
            previous_output,
            complement,
        ])

    def _build_truncation_retry_prompt(self, base_prompt: str) -> str:
        """Retry after hitting max_tokens: ask for a shorter, complete JSON."""
        return "\n\n".join([
            base_prompt,
            "### 上一次输出因长度上限被截断，JSON 不完整。请压缩各字段叙述，"
            "只输出一个完整、可解析的 JSON；必填键不能省略，未提供的数值填 null。",
        ])

    def _apply_placeholder_fill(self, result: AnalysisResult, missing_fields: List[str]) -> None:
        """Delegate to module-level apply_placeholder_fill."""
        apply_placeholder_fill(result, missing_fields)

    def _parse_response(
        self,
        response_text: str,
        code: str,
        name: str,
        *,
        has_position: Optional[bool] = None,
    ) -> AnalysisResult:
        """
        解析 Gemini 响应（决策仪表盘版）
        
        尝试从响应中提取 JSON 格式的分析结果，包含 dashboard 字段
        如果解析失败，尝试智能提取或返回默认结果
        """
        try:
            # 清理响应文本：移除 markdown 代码块标记
            cleaned_text = response_text
            if '```json' in cleaned_text:
                cleaned_text = cleaned_text.replace('```json', '').replace('```', '')
            elif '```' in cleaned_text:
                cleaned_text = cleaned_text.replace('```', '')
            
            # 尝试找到 JSON 内容
            json_start = cleaned_text.find('{')
            json_end = cleaned_text.rfind('}') + 1
            
            if json_start >= 0 and json_end > json_start:
                json_str = cleaned_text[json_start:json_end]
                
                # 尝试修复常见的 JSON 问题
                json_str = self._fix_json_string(json_str)
                
                data = json.loads(json_str)

                # Schema validation (lenient: on failure, continue with raw dict)
                try:
                    AnalysisReportSchema.model_validate(data)
                except Exception as e:
                    logger.warning(
                        "LLM report schema validation failed, continuing with raw dict: %s",
                        str(e)[:100],
                    )

                # 提取 dashboard 数据
                dashboard = data.get('dashboard', None)

                # 优先使用 AI 返回的股票名称（如果原名称无效或包含代码）
                ai_stock_name = data.get('stock_name')
                if ai_stock_name and (name.startswith('股票') or name == code or 'Unknown' in name):
                    name = ai_stock_name

                # 解析所有字段，优先做一致性校验，避免出现“看空但买入”之类互相打架的结论
                raw_score = _coerce_sentiment_score_value(data.get('sentiment_score', 50))
                raw_trend_prediction = data.get('trend_prediction', '震荡')
                raw_operation_advice = data.get('operation_advice', '持有')
                raw_decision_type = data.get('decision_type', '')

                (
                    normalized_score,
                    normalized_trend_prediction,
                    normalized_operation_advice,
                    final_signal,
                    has_conflict,
                    hold_bias,
                ) = _reconcile_signal_bundle(
                    raw_score=raw_score,
                    raw_trend_prediction=raw_trend_prediction,
                    raw_operation_advice=raw_operation_advice,
                    raw_decision_type=raw_decision_type,
                    has_position=has_position,
                )

                dashboard = _normalize_dashboard_signal_fields(
                    dashboard,
                    final_signal,
                    has_conflict=has_conflict,
                    hold_bias=hold_bias,
                    has_position=has_position,
                    operation_advice=normalized_operation_advice,
                )
                
                return AnalysisResult(
                    code=code,
                    name=name,
                    # 核心指标
                    sentiment_score=normalized_score,
                    trend_prediction=normalized_trend_prediction,
                    operation_advice=normalized_operation_advice,
                    decision_type=final_signal,
                    confidence_level=_normalize_confidence_level(
                        data.get('confidence_level'), has_conflict=has_conflict
                    ),
                    # 决策仪表盘
                    dashboard=dashboard,
                    # 走势分析
                    trend_analysis=data.get('trend_analysis', ''),
                    short_term_outlook=data.get('short_term_outlook', ''),
                    medium_term_outlook=data.get('medium_term_outlook', ''),
                    # 技术面
                    technical_analysis=data.get('technical_analysis', ''),
                    ma_analysis=data.get('ma_analysis', ''),
                    volume_analysis=data.get('volume_analysis', ''),
                    pattern_analysis=data.get('pattern_analysis', ''),
                    # 基本面
                    fundamental_analysis=data.get('fundamental_analysis', ''),
                    sector_position=data.get('sector_position', ''),
                    company_highlights=data.get('company_highlights', ''),
                    # 情绪面/消息面
                    news_summary=data.get('news_summary', ''),
                    market_sentiment=data.get('market_sentiment', ''),
                    hot_topics=data.get('hot_topics', ''),
                    # 综合
                    analysis_summary=data.get('analysis_summary', '分析完成'),
                    key_points=data.get('key_points', ''),
                    risk_warning=data.get('risk_warning', ''),
                    buy_reason=data.get('buy_reason', ''),
                    # 元数据
                    search_performed=data.get('search_performed', False),
                    data_sources=data.get('data_sources', '技术面数据'),
                    success=True,
                )
            else:
                # 没有找到 JSON，尝试从纯文本中提取信息
                logger.warning(f"无法从响应中提取 JSON，使用原始文本分析")
                return self._parse_text_response(response_text, code, name, has_position=has_position)
                
        except json.JSONDecodeError as e:
            logger.warning(f"JSON 解析失败: {e}，尝试从文本提取")
            return self._parse_text_response(response_text, code, name, has_position=has_position)
    
    def _fix_json_string(self, json_str: str) -> str:
        """修复常见的 JSON 格式问题"""
        import re
        
        # 移除注释
        json_str = re.sub(r'//.*?\n', '\n', json_str)
        json_str = re.sub(r'/\*.*?\*/', '', json_str, flags=re.DOTALL)
        
        # 修复尾随逗号
        json_str = re.sub(r',\s*}', '}', json_str)
        json_str = re.sub(r',\s*]', ']', json_str)
        
        # 确保布尔值是小写
        json_str = json_str.replace('True', 'true').replace('False', 'false')
        
        # fix by json-repair when available
        if callable(repair_json):
            try:
                repaired = repair_json(json_str)
                if isinstance(repaired, str) and repaired.strip():
                    json_str = repaired
            except Exception:
                pass

        return json_str
    
    def _parse_text_response(
        self,
        response_text: str,
        code: str,
        name: str,
        *,
        has_position: Optional[bool] = None,
    ) -> AnalysisResult:
        """从纯文本响应中尽可能提取分析信息"""
        text = response_text or ""
        text_lower = text.lower()

        action_buy_keywords = ['买入', '加仓', '建仓', '试仓', 'buy']
        action_sell_keywords = ['卖出', '减仓', '止盈', '止损', 'sell']
        hold_keywords = ['持有', '观望', '等待', 'wait', 'hold']
        positive_keywords = ['看多', '上涨', '突破', '强势', '利好', 'bullish']
        negative_keywords = ['看空', '下跌', '跌破', '弱势', '利空', 'bearish']

        has_buy_action = any(keyword in text_lower for keyword in action_buy_keywords)
        has_sell_action = any(keyword in text_lower for keyword in action_sell_keywords)
        has_hold_action = any(keyword in text_lower for keyword in hold_keywords)

        explicit_action_signal = ""
        if has_buy_action and not has_sell_action:
            explicit_action_signal = "buy"
        elif has_sell_action and not has_buy_action:
            explicit_action_signal = "sell"
        elif has_hold_action or (has_buy_action and has_sell_action):
            explicit_action_signal = "hold"

        positive_count = sum(1 for kw in positive_keywords if kw in text_lower)
        negative_count = sum(1 for kw in negative_keywords if kw in text_lower)

        trend_signal = ""
        if positive_count >= negative_count + 2:
            trend_signal = "buy"
        elif negative_count >= positive_count + 2:
            trend_signal = "sell"
        elif positive_count or negative_count or has_hold_action:
            trend_signal = "hold"

        final_signal, _ = _resolve_consistent_signal(
            [explicit_action_signal, trend_signal]
        )
        hold_bias = "neutral"
        if final_signal == "hold":
            hold_bias = _derive_hold_bias([explicit_action_signal, trend_signal])

        if final_signal == "buy":
            sentiment_score = 62
        elif final_signal == "sell":
            sentiment_score = 38
        else:
            base_score = {
                "bullish": 56,
                "neutral": 50,
                "bearish": 44,
            }.get(hold_bias, 50)
            sentiment_score = _clamp_sentiment_score_to_signal_with_bias(
                base_score,
                "hold",
                hold_bias,
            )

        trend = _canonical_trend_prediction_with_bias(final_signal, hold_bias)
        advice = _canonical_operation_advice_with_bias(
            final_signal,
            hold_bias,
            has_position=has_position,
        )
        decision_type = final_signal
        
        # 截取前500字符作为摘要
        summary = text[:500] if text else '无分析结果'
        
        return AnalysisResult(
            code=code,
            name=name,
            sentiment_score=sentiment_score,
            trend_prediction=trend,
            operation_advice=advice,
            decision_type=decision_type,
            confidence_level='低',
            analysis_summary=summary,
            key_points='JSON解析失败，已降级为保守文本提取结果，仅供参考',
            risk_warning='结构化解析失败，结论已按保守逻辑降级，建议结合原文与其他信息判断',
            raw_response=response_text,
            parse_mode="text_fallback",
            success=True,
        )
    
    def batch_analyze(
        self, 
        contexts: List[Dict[str, Any]],
        delay_between: float = 2.0
    ) -> List[AnalysisResult]:
        """
        批量分析多只股票
        
        注意：为避免 API 速率限制，每次分析之间会有延迟
        
        Args:
            contexts: 上下文数据列表
            delay_between: 每次分析之间的延迟（秒）
            
        Returns:
            AnalysisResult 列表
        """
        results = []
        
        for i, context in enumerate(contexts):
            if i > 0:
                logger.debug(f"等待 {delay_between} 秒后继续...")
                time.sleep(delay_between)
            
            result = self.analyze(context)
            results.append(result)
        
        return results


# 便捷函数
def get_analyzer() -> GeminiAnalyzer:
    """获取 LLM 分析器实例"""
    return GeminiAnalyzer()


if __name__ == "__main__":
    # 测试代码
    logging.basicConfig(level=logging.DEBUG)
    
    # 模拟上下文数据
    test_context = {
        'code': '600519',
        'date': '2026-01-09',
        'today': {
            'open': 1800.0,
            'high': 1850.0,
            'low': 1780.0,
            'close': 1820.0,
            'volume': 10000000,
            'amount': 18200000000,
            'pct_chg': 1.5,
            'ma5': 1810.0,
            'ma10': 1800.0,
            'ma20': 1790.0,
            'volume_ratio': 1.2,
        },
        'ma_status': '多头排列 📈',
        'volume_change_ratio': 1.3,
        'price_change_ratio': 1.5,
    }
    
    analyzer = GeminiAnalyzer()
    
    if analyzer.is_available():
        print("=== AI 分析测试 ===")
        result = analyzer.analyze(test_context)
        print(f"分析结果: {result.to_dict()}")
    else:
        print("Gemini API 未配置，跳过测试")
