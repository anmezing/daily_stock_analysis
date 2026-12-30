"""回踩影子分层。仅解释事件当时的 v1 快照，不生成交易指令或读取后续行情。"""

from __future__ import annotations

import math
from statistics import median
from typing import Any


_PATTERNS = ("solid_bull", "bullish_engulfing", "hammer", "shooting_star", "bearish", "neutral")
_POSITIVE_MACD = ("golden_cross", "bullish")
_MACD_STATES = (*_POSITIVE_MACD, "converging_up", "stabilizing", "bullish_fading", "bearish_accelerating")


def _number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _positive(value: Any) -> bool:
    return _number(value) and value > 0


def _unknown(reason: str) -> dict:
    return {"version": 1, "stage": "unknown", "reasons": [reason]}


def _matches_ratio(recorded: float, actual: float) -> bool:
    # 两位小数的最大舍入误差为半个末位单位，容许浮点表示误差。
    return math.isclose(recorded, actual, abs_tol=0.005 + 1e-12)


def _formation_strength(
    pattern: str, reversal: bool, clv: float, signed_body: float, upper: float, lower: float, span: float,
) -> tuple[bool, str]:
    if not reversal:
        return False, "no_bullish_reversal"
    if pattern == "hammer":
        # 锤头的证据是下影拒跌，允许小实体或阴线。沿用解析器的影线和收盘位置条件。
        if clv >= 0.50 and round(lower / span, 2) >= 0.38 and round(upper / span, 2) <= 0.35:
            return True, "hammer_rejection"
        return False, "weak_hammer"
    if pattern not in ("solid_bull", "bullish_engulfing") or signed_body <= 0:
        return False, "no_bullish_reversal"
    # 两根反转已有前根结构支持，单根则要求实体不短于任一影线。
    two_bar = pattern == "bullish_engulfing"
    if clv < (0.55 if two_bar else 0.60):
        return False, "weak_close"
    wick = upper if two_bar else max(upper, lower)
    if signed_body < wick and not math.isclose(signed_body, wick):
        return False, "body_shorter_than_wick"
    return True, "two_bar_turn" if two_bar else "body_dominant"


def evaluate_pullback_shadow(snap: dict, *, price: float, setup: str) -> dict:
    """独立评估已识别的支撑企稳或回踩收复事件，旧快照不从尾根或平铺字段推断。

    observe 只观察，candidate 有形态、局部量能和动能支持，confirmed 还需
    量能与价格位置确认、MACD 已转多。必要证据缺失或无法复算时返回 unknown。
    """
    try:
        return _evaluate(snap, price, setup)
    except Exception:
        # 影子统计失败不得影响原始事件，错误与普通缺字段分开计数。
        return _unknown("evaluation_error")


def _evaluate(snap: dict, price: float, setup: str) -> dict:
    evidence = snap.get("pullback_evidence") if isinstance(snap, dict) else None
    if not isinstance(evidence, dict) or type(evidence.get("version")) is not int or evidence["version"] != 1:
        return _unknown("missing_or_unsupported_evidence")
    if setup not in ("support_stabilized", "dip_reclaim") or not _positive(price):
        return _unknown("invalid_setup_or_price")

    bar = evidence.get("bar")
    if not isinstance(bar, dict) or not bar.get("start_et"):
        return _unknown("missing_completed_bar")
    tail = evidence.get("tail")
    if isinstance(tail, dict) and tail.get("partial") is True and tail.get("start_et") == bar["start_et"]:
        return _unknown("partial_bar_as_completed")
    opening, high, low, close = (bar.get(key) for key in ("open", "high", "low", "close"))
    if not all(map(_positive, (opening, high, low, close))) or not (low <= opening <= high and low <= close <= high):
        return _unknown("invalid_ohlc")
    span = high - low
    if span <= 1e-6:
        return _unknown("no_bar_range")
    pattern, reversal = bar.get("pattern"), bar.get("bullish_reversal")
    clv, body = bar.get("clv"), bar.get("body_ratio")
    if pattern not in _PATTERNS or not isinstance(reversal, bool):
        return _unknown("missing_or_invalid_pattern")
    if not all(_number(x) and 0 <= x <= 1 for x in (clv, body)):
        return _unknown("missing_or_invalid_bar_ratios")
    # 解析器的 CLV 和影线比例保留两位。相对力度用 OHLC 原值，避免小实体被舍入放大。
    body_size = abs(close - opening)
    upper = high - max(close, opening)
    lower = min(close, opening) - low
    if not _matches_ratio(clv, (close - low) / span) or not _matches_ratio(body, body_size / span):
        return _unknown("inconsistent_bar_ratios")

    volume = evidence.get("volume")
    if not isinstance(volume, dict):
        return _unknown("missing_volume")
    current, peers, ratio = (volume.get(key) for key in ("current", "peers", "ratio"))
    if not isinstance(peers, list) or not 3 <= len(peers) <= 5 or not all(map(_positive, peers)):
        return _unknown("invalid_volume_peers")
    if not _positive(current) or not _positive(ratio):
        return _unknown("missing_or_invalid_bar_volume")
    peer_mean, peer_median = sum(peers) / len(peers), median(peers)
    raw_ratio = current / peer_mean
    if not _positive(raw_ratio) or not _positive(peer_median):
        return _unknown("invalid_volume_baseline")
    # 兼容原始商及 us_intraday_metrics 限幅后保留两位的量比。
    if ratio != round(max(0.05, min(25.0, raw_ratio)), 2) and not math.isclose(ratio, raw_ratio):
        return _unknown("inconsistent_volume_ratio")

    indicators = evidence.get("indicators")
    if not isinstance(indicators, dict):
        return _unknown("missing_indicators")
    macd = indicators.get("macd_state")
    ema, vwap, rvol = (indicators.get(key) for key in ("ema20", "vwap", "rvol"))
    if indicators.get("ema20_raw") is not None:
        ema = indicators["ema20_raw"]  # 与哨兵 above_ema20_5m 的比较精度一致
    if macd not in _MACD_STATES:
        return _unknown("missing_or_invalid_macd")
    if not all(map(_positive, (ema, vwap, rvol))):
        return _unknown("missing_or_invalid_ema_vwap_rvol")

    strong, formation = _formation_strength(pattern, reversal, clv, close - opening, upper, lower, span)

    # 以同源前棒中位数衡量典型成交量，避免单根巨量左右候选。累计同刻量比另行比较。
    local_support = current >= peer_median
    positive = macd in _POSITIVE_MACD
    above_vwap, above_ema = price >= vwap, price >= ema
    holds_vwap, holds_ema = above_vwap and close >= vwap, above_ema and close >= ema
    reclaim = setup == "dip_reclaim"
    holds_anchor = (holds_vwap and holds_ema) if reclaim else (holds_vwap or holds_ema)
    reasons = [
        pattern, formation, macd,
        "bar_at_or_above_median" if local_support else "bar_below_median",
        "bar_at_or_above_mean" if current >= peer_mean else "bar_below_mean",
        "rvol_at_or_above_normal" if rvol >= 1 else "rvol_below_normal",
        "price_at_or_above_vwap" if above_vwap else "price_below_vwap",
        "price_at_or_above_ema20" if above_ema else "price_below_ema20",
        "anchor_held" if holds_anchor else "anchor_unconfirmed",
    ]
    candidate = strong and local_support and (positive or macd == "converging_up")
    if price < low:
        candidate = False
        reasons.append("lost_bar_low")
    if reclaim and not (above_vwap and above_ema):
        candidate = False
        reasons.append("incomplete_dip_reclaim")
    if candidate and positive and holds_anchor and current >= peer_mean and rvol >= 1:
        stage = "confirmed"
    else:
        stage = "candidate" if candidate else "observe"
    return {
        "version": 1, "stage": stage, "reasons": reasons, "setup": setup, "price": price,
        "metrics": {
            "clv": clv, "ema20": ema, "vwap": vwap, "rvol": rvol, "bar_ratio": ratio,
            "body_ratio": body_size / span, "upper_wick_ratio": upper / span, "lower_wick_ratio": lower / span,
            "peer_mean": peer_mean, "peer_median": peer_median, "raw_bar_ratio": raw_ratio,
        },
    }
