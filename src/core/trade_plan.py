# -*- coding: utf-8 -*-
"""Deterministic trade-plan reference.

The LLM is good at synthesising news and technical context, but it is
inconsistent at turning "trend is bullish" into concrete entry / stop / target
levels.  This module derives a reference plan from data the system already
has (daily K-lines, ATR, moving averages, recent swing high/low) so that:

1. the prompt always carries actionable price levels to anchor the model;
2. the report always answers "when to buy / when to wait / when to sell",
   even if the model omits the trade-plan fields;
3. the backtest receives stop-loss / take-profit levels for every buy verdict.

Everything here is pure computation: no network, no LLM, no database.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple


# Minimum pullback entry-zone width, in ATR multiples.
MIN_ENTRY_ZONE_ATR = 0.3
# Holding horizon of the plan's time stop, in trading sessions.  The screener
# imports this so its earnings filter covers the whole holding period.
TIME_STOP_TRADING_DAYS = 10


def _to_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _round_price(value: Optional[float]) -> Optional[float]:
    if value is None:
        return None
    return round(float(value), 2)


def _empty_text(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        normalized = value.strip()
        return normalized in ("", "-", "—", "N/A", "n/a", "NA", "null", "None", "待补充", "无")
    return False


_PRICE_NUM_TOKEN = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_LEADING_PRICE_RE = re.compile(
    rf"(?<![A-Za-z0-9_.,])(?:[\$¥￥]\s*)?({_PRICE_NUM_TOKEN})"
    rf"(?:\s*(?:[-~–—至到])\s*(?:[\$¥￥]\s*)?({_PRICE_NUM_TOKEN}))?"
    r"(?![\s]*[,0-9]|[\s]*(?:分钟|小时|个|日|天|周|月|年|分|秒|%|成|股|倍|档|层|批|次))"
)


def _extract_price_bounds(value: Any) -> Optional[Tuple[float, float]]:
    """Extract the first plausible (low, high) price token from a sniper point value."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = _to_float(value)
        return (num, num) if (num is not None and num > 0) else None
    text = str(value).strip()
    if _empty_text(text):
        return None
    for match in _LEADING_PRICE_RE.finditer(text):
        g1 = match.group(1).replace(",", "") if match.group(1) else None
        g2 = match.group(2).replace(",", "") if match.group(2) else None
        low = _to_float(g1)
        high = _to_float(g2) if g2 else low
        if low is not None and low > 0 and high is not None and high > 0:
            return (min(low, high), max(low, high))
    return None


def _detect_currency_suffix(value: Any) -> str:
    text = str(value or "")
    for unit in (" 美元", "美元", " 港元", "港元", " 元", "元"):
        if unit in text:
            return unit if unit.startswith(" ") else f" {unit}"
    return ""


def _derive_long_stop_below(anchor_low: float, atr: Optional[float]) -> float:
    eff_atr = atr if (atr is not None and atr > 0) else (anchor_low * 0.025)
    raw = min(anchor_low - 0.8 * eff_atr, anchor_low * 0.985)
    floored = max(0.01, anchor_low * 0.92, raw)
    return round(min(floored, max(0.01, anchor_low * 0.992)), 2)


def compute_atr(history: Sequence[Dict[str, Any]], period: int = 14) -> Optional[float]:
    """Average true range over the last *period* bars.

    Returns ``None`` when fewer than two usable bars are available.
    """
    bars: List[Tuple[float, float, float]] = []
    for bar in history or []:
        if not isinstance(bar, dict):
            continue
        high = _to_float(bar.get("high"))
        low = _to_float(bar.get("low"))
        close = _to_float(bar.get("close"))
        if high is None or low is None or close is None:
            continue
        bars.append((high, low, close))

    if len(bars) < 2:
        return None

    true_ranges: List[float] = []
    for (_, prev_low, prev_close), (high, low, close) in zip(bars, bars[1:]):
        true_ranges.append(
            max(high - low, abs(high - prev_close), abs(low - prev_close))
        )

    window = true_ranges[-max(1, period):]
    if not window:
        return None
    return sum(window) / len(window)


def _swing_levels(
    history: Sequence[Dict[str, Any]],
    lookback: int = 20,
) -> Tuple[Optional[float], Optional[float]]:
    """Return (recent swing high, recent swing low)."""
    highs: List[float] = []
    lows: List[float] = []
    for bar in list(history or [])[-max(2, lookback):]:
        if not isinstance(bar, dict):
            continue
        high = _to_float(bar.get("high"))
        low = _to_float(bar.get("low"))
        if high is not None:
            highs.append(high)
        if low is not None:
            lows.append(low)
    swing_high = max(highs) if highs else None
    swing_low = min(lows) if lows else None
    return swing_high, swing_low


def _fallback_atr_pct(market: str) -> float:
    return {"us": 0.025, "hk": 0.02}.get(market, 0.02)


@dataclass
class TradePlan:
    """Reference entry/exit plan derived from price data."""

    ready: bool = False
    entry_low: Optional[float] = None
    entry_high: Optional[float] = None
    stop_loss: Optional[float] = None
    target_1: Optional[float] = None
    target_2: Optional[float] = None
    risk_reward: Optional[float] = None
    atr: Optional[float] = None
    atr_pct: Optional[float] = None
    buy_trigger: str = ""
    wait_condition: str = ""
    sell_trigger: str = ""
    invalidation: str = ""
    time_stop: str = ""
    basis: str = ""
    playbook_mode: str = "pullback_or_breakout"
    breakout_entry: Optional[float] = None
    breakout_stop: Optional[float] = None
    breakout_target: Optional[float] = None
    intraday_watch_rules: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def build_trade_plan(context: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Build a reference trade plan from an analysis context.

    The context is the same dict passed to ``GeminiAnalyzer._format_prompt``:
    ``today`` (latest OHLC), ``history`` (previous K-lines) and an optional
    ``trend_analysis`` block with moving averages.
    """
    context = context if isinstance(context, dict) else {}
    today = context.get("today") if isinstance(context.get("today"), dict) else {}
    realtime = context.get("realtime") if isinstance(context.get("realtime"), dict) else {}
    trend = context.get("trend_analysis") if isinstance(context.get("trend_analysis"), dict) else {}
    history = context.get("history") if isinstance(context.get("history"), list) else []
    extended = context.get("extended_session") if isinstance(context.get("extended_session"), dict) else {}
    options_ctx = context.get("options_positioning") if isinstance(context.get("options_positioning"), dict) else {}
    position_ctx = context.get("position_context") if isinstance(context.get("position_context"), dict) else {}

    code = str(context.get("code") or "")
    market = str(context.get("market") or "").strip().lower()
    if market not in ("cn", "hk", "us"):
        try:
            from src.core.trading_calendar import get_market_for_stock

            market = get_market_for_stock(code) or "cn"
        except Exception:
            market = "cn"

    close = (
        _to_float(extended.get("effective_price"))
        or _to_float(realtime.get("price"))
        or _to_float(today.get("close"))
    )
    if close is None or close <= 0:
        return TradePlan(
            basis="缺少最新价格，无法推算交易计划",
        ).to_dict()

    ma5 = _to_float(today.get("ma5")) or _to_float(trend.get("ma5"))
    ma10 = _to_float(today.get("ma10")) or _to_float(trend.get("ma10"))
    ma20 = _to_float(today.get("ma20")) or _to_float(trend.get("ma20"))
    ma50 = _to_float(today.get("ma50")) or _to_float(trend.get("ma50"))

    raw_atr = compute_atr(history, 14)
    if raw_atr is None or raw_atr <= 0:
        raw_atr = close * _fallback_atr_pct(market)
    atr_pct = round(raw_atr / close * 100.0, 2)
    # Cap effective planning ATR at 25% of spot so distressed small-caps with
    # historical high ATR never produce zero or negative entry/stop prices.
    atr = min(raw_atr, close * 0.25)

    swing_high, swing_low = _swing_levels(history, 20)
    call_wall = _to_float(options_ctx.get("call_wall"))
    put_wall = _to_float(options_ctx.get("put_wall"))

    pm_price = _to_float(extended.get("premarket_price"))
    pm_high = _to_float(extended.get("premarket_high"))
    pm_low = _to_float(extended.get("premarket_low"))
    pm_vwap = _to_float(extended.get("premarket_vwap"))
    pm_gap_pct = _to_float(extended.get("premarket_gap_pct"))
    pm_rvol = _to_float(extended.get("premarket_rvol"))
    above_pm_vwap = extended.get("above_premarket_vwap")

    supports = [value for value in (ma10, ma20, ma50, swing_low, put_wall) if value and value < close * 0.998]
    support = max(supports) if supports else None
    resistance = swing_high if swing_high and swing_high > close * 1.002 else None
    if resistance is None and call_wall and call_wall > close * 1.01:
        resistance = call_wall
    if resistance is None and ma50 and ma50 > close * 1.02:
        resistance = ma50

    trend_status = str(trend.get("trend_status") or "")
    bullish = (
        "多头" in trend_status
        or (ma20 is not None and close >= ma20)
    )
    if not trend_status and ma20 is None:
        bullish = False

    sess_tag = str(context.get("market_session") or "").strip().lower()
    is_post_close_window = (
        sess_tag in ("post_market", "closed")
        and not bool(context.get("is_intraday"))
        and not bool(context.get("before_regular_open"))
    )
    is_premarket_window = (
        sess_tag == "pre_market"
        or (
            sess_tag not in ("trading", "post_market", "closed")
            and not extended.get("has_regular")
            and not extended.get("has_postmarket")
        )
    )
    is_gap_and_fade = bool(market == "us" and is_post_close_window and extended.get("is_gap_and_fade"))
    reg_vwap_ref = _to_float(extended.get("intraday_vwap"))
    reg_high_ref = _to_float(extended.get("regular_high"))
    reg_close_ref = _to_float(extended.get("regular_price"))
    post_price_ref = _to_float(extended.get("postmarket_price"))
    # Exempt after-hours >= 2.5% earnings/catalyst breakouts from regular-session Gap-and-Fade penalty
    if (
        is_gap_and_fade
        and extended.get("has_postmarket")
        and post_price_ref
        and reg_close_ref
        and reg_close_ref > 0
        and (post_price_ref - reg_close_ref) / reg_close_ref * 100.0 >= 2.5
    ):
        is_gap_and_fade = False

    # Pre-market momentum / Gap & Go detection: strong overnight gap holding above
    # pre-market VWAP with active pre-market RVOL should NOT force waiting for MA10.
    # Strictly gated to the pre-market window so 16:20 ET post-market / midday runs
    # never resurrect 7-hour-old pre-market gap levels after regular trading has progressed.
    is_gap_and_go = bool(
        market == "us"
        and is_premarket_window
        and extended.get("has_premarket")
        and pm_price is not None
        and pm_gap_pct is not None
        and pm_gap_pct >= 1.5
        and above_pm_vwap is not False
        and (pm_rvol is not None and pm_rvol >= 1.25)
        and (ma20 is None or close >= ma20 * 0.985)
    )

    playbook_mode = "pullback_or_breakout"
    breakout_level: Optional[float] = None
    breakout_stop: Optional[float] = None
    breakout_target: Optional[float] = None

    # --- entry zone -----------------------------------------------------
    if is_gap_and_go:
        playbook_mode = "gap_and_go"
        vwap_anchor = pm_vwap if (pm_vwap and pm_vwap > 0) else (close - 0.25 * atr)
        entry_low = min(vwap_anchor - 0.15 * atr, close - 0.30 * atr)
        entry_high = max(vwap_anchor + 0.10 * atr, min(close, vwap_anchor + 0.25 * atr))
        if entry_high - entry_low < MIN_ENTRY_ZONE_ATR * atr:
            entry_low = entry_high - MIN_ENTRY_ZONE_ATR * atr
        breakout_level = max(pm_high or close, close * 1.002)
        breakout_stop = min(pm_low or (entry_low - 0.5 * atr), breakout_level - 0.9 * atr)
        breakout_target = breakout_level + 2.0 * atr
        buy_trigger = (
            f"【盘前强势跳空跟进】① 开盘 15 分钟回踩盘前 VWAP 区间 {entry_low:.2f}–{entry_high:.2f} 不破直接分批买；"
            f"② 或开盘放量（同刻量比≥1.3）有效站稳盘前高点 {breakout_level:.2f} 右侧跟进"
            f"（突破仓止损 {breakout_stop:.2f}，目标 {breakout_target:.2f}，无需死等 MA10 回踩）"
        )
        wait_condition = (
            f"开盘冲高高于 {breakout_level + 0.8 * atr:.2f} 且量能跟不上时不追；"
            f"若高开低走放量跌破盘前低点 {(pm_low or entry_low):.2f} 且收不回日内 VWAP → 判定假突破，全天观望"
        )
    elif is_gap_and_fade:
        playbook_mode = "wait_watch"
        fade_support = support if (support and support < close * 0.992) else (close - 0.8 * atr)
        entry_high = max(0.01, min(close * 0.99, max(fade_support + 0.15 * atr, close - 0.35 * atr)))
        entry_low = max(0.01, min(entry_high - MIN_ENTRY_ZONE_ATR * atr, fade_support))
        reclaim_anchor = max(
            [v for v in (reg_vwap_ref, reg_high_ref, close + 0.6 * atr) if v is not None and v > close]
            or [close + 0.8 * atr]
        )
        breakout_level = reclaim_anchor
        breakout_stop = max(0.01, breakout_level - 0.9 * atr)
        breakout_target = breakout_level + 2.0 * atr
        resistance_cap = reg_vwap_ref if (reg_vwap_ref and reg_vwap_ref > close) else breakout_level
        buy_trigger = (
            f"【今日高开低走假突破，次日先观望】禁止平开追买；仅当：① 缩量回踩支撑带 {entry_low:.2f}–{entry_high:.2f} 止跌，"
            f"或 ② 放量（同刻量比≥1.3）重新收复今日分时高点/均价压制 {breakout_level:.2f} 后右侧试仓"
        )
        wait_condition = (
            f"今日呈现跳空派发阴线且收于日内 VWAP 下方，次日反弹受制于 {resistance_cap:.2f} 时一律观望不接刀"
        )
    elif bullish and ma20 is not None:
        playbook_mode = "pullback_or_breakout"
        anchor = ma10 if (ma10 and ma10 < close) else ma20
        cap_high = (close * 0.992) if is_post_close_window else close
        entry_low = max(anchor, close - 1.0 * atr)
        entry_high = min(cap_high, anchor + 0.5 * atr)
        if entry_high <= entry_low:
            entry_low = close - 0.8 * atr
            entry_high = min(cap_high, close - 0.15 * atr)
        elif entry_high - entry_low < MIN_ENTRY_ZONE_ATR * atr:
            # close - ATR landed right next to anchor + 0.5 ATR: the zone
            # collapses to a few cents.  Widen it downward toward support.
            entry_low = entry_high - MIN_ENTRY_ZONE_ATR * atr
        entry_low = max(0.01, entry_low)
        entry_high = max(entry_low, entry_high)
        breakout_level = resistance if resistance else close + atr
        if is_premarket_window and pm_high and pm_high > close * 1.003 and pm_high < breakout_level:
            breakout_level = pm_high
        # The breakout path enters at breakout_level, so it needs its own
        # stop/target: the pullback target_1 below can sit under the trigger.
        breakout_stop = breakout_level - 1.0 * atr
        breakout_target = breakout_level + 2.0 * atr
        buy_trigger = (
            f"回踩 {entry_low:.2f}–{entry_high:.2f} 区间止跌（收阳或缩量）后分批买入；"
            f"若放量突破 {breakout_level:.2f}，等回踩不破 {breakout_level:.2f} 再买"
            f"（突破仓止损 {breakout_stop:.2f}，目标 {breakout_target:.2f}）"
        )
        wait_condition = (
            f"现价高于 {entry_high + 0.8 * atr:.2f}（追高区），"
            f"或回踩跌破 {support:.2f}（若无支撑则跌破 {entry_low - atr:.2f}）未收回 → 继续观望"
            if support
            else f"现价高于 {entry_high + 0.8 * atr:.2f} 时不追，等回踩到买入区间"
        )
    elif ma20 is not None:
        playbook_mode = "wait_below_ma20"
        entry_low = ma20 - 0.3 * atr
        entry_high = ma20 + 0.3 * atr
        breakout_level = ma20 + 0.3 * atr
        breakout_stop = ma20 - 0.8 * atr
        breakout_target = breakout_level + 1.8 * atr
        buy_trigger = (
            f"先不买；等收盘重新站上 MA20（{ma20:.2f}）并维持 2 个交易日，"
            f"回踩 {entry_low:.2f}–{entry_high:.2f} 不破再买"
        )
        wait_condition = (
            f"价格在 MA20（{ma20:.2f}）下方运行时一律观望，"
            f"不接下跌；只有站回 MA20 且量能不放大才重新评估"
        )
    else:
        playbook_mode = "insufficient_ma_wait"
        entry_low = close - 0.8 * atr
        entry_high = close - 0.1 * atr
        if swing_high:
            breakout_level = swing_high
            breakout_stop = swing_high - 1.0 * atr
            breakout_target = swing_high + 2.0 * atr
        buy_trigger = (
            f"均线数据不足；等回踩 {entry_low:.2f}–{entry_high:.2f} 且出现止跌信号后再买，"
            f"或放量突破 {swing_high:.2f} 后回踩确认"
            if swing_high
            else f"均线数据不足；等回踩 {entry_low:.2f}–{entry_high:.2f} 出现止跌信号后再买"
        )
        wait_condition = "趋势结构不清晰，先观望，等价格与均线关系明确"

    entry_low = max(0.01, entry_low)
    entry_high = max(entry_low, entry_high)
    if breakout_stop is not None:
        breakout_stop = max(0.01, breakout_stop)
    entry_mid = (entry_low + entry_high) / 2.0

    # --- stop / targets -------------------------------------------------
    stop_from_support = max(0.01, support - 0.3 * atr) if support else None
    stop = min(entry_low - 0.8 * atr, stop_from_support) if stop_from_support else entry_low - 0.8 * atr
    if stop >= entry_low:
        stop = entry_low - 0.5 * atr
    # Never let a single stop exceed ~12% of entry: that is a position-sizing
    # problem, not a trading signal.
    if entry_mid > 0 and (entry_mid - stop) / entry_mid > 0.12:
        stop = entry_mid * 0.88
    stop = max(0.01, min(stop, max(0.01, entry_low * 0.995)))

    risk = max(entry_mid - stop, atr * 0.5)
    target_1 = entry_mid + 2.0 * risk
    target_2 = entry_mid + 3.0 * risk
    if resistance and resistance > entry_mid:
        target_1 = min(target_1, max(resistance, entry_mid + 1.2 * risk))
    risk_reward = round((target_1 - entry_mid) / risk, 2) if risk > 0 else None

    ma_reference = ma20 if ma20 is not None else (ma10 or close)
    has_pos = bool(position_ctx.get("has_position"))
    avg_cost = _to_float(position_ctx.get("avg_cost"))
    effective_stop = stop
    if has_pos and avg_cost and avg_cost > 0:
        pnl_pct = (close - avg_cost) / avg_cost * 100.0
        if pnl_pct >= 4.0:
            # Lock in breakeven / trailing profit once up >= 4%
            effective_stop = max(stop, min(close - 0.8 * atr, avg_cost * 1.003))
        elif pnl_pct < 0:
            # Cap single-position downside from cost at ~8% unless structural stop is tighter
            effective_stop = max(stop, avg_cost * 0.92)
        saved_trail = _to_float(position_ctx.get("trailing_stop"))
        if saved_trail and saved_trail > effective_stop and saved_trail < close * 0.995:
            effective_stop = saved_trail
        if effective_stop >= close:
            effective_stop = close - 0.5 * atr
        effective_stop = max(0.01, min(effective_stop, max(0.01, close * 0.995)))
        sell_trigger = (
            f"【已持仓｜成本 {avg_cost:.2f}，浮盈亏 {pnl_pct:+.2f}%】"
            f"盘中跌破 {effective_stop:.2f}（且处于日内 VWAP 下方）无条件防守离场；"
            f"收盘跌破 MA20（{ma_reference:.2f}）减仓；"
            f"上冲 {target_1:.2f} 止盈减半，{target_2:.2f} 再减"
        )
    else:
        sell_trigger = (
            f"持仓者：收盘跌破 {stop:.2f} 无条件止损；"
            f"收盘跌破 MA20（{ma_reference:.2f}）且 3 个交易日未收回 → 减仓/离场；"
            f"触及 {target_1:.2f} 减半，{target_2:.2f} 再减"
        )
    invalidation = (
        f"论点失效：放量跌破 {support:.2f}（近期支撑）；财报不及预期或 guidance 下修；"
        f"出现监管调查、做空报告等重大利空"
        if support
        else "论点失效：放量跌破近期低点；财报不及预期或 guidance 下修；出现重大利空"
    )
    time_stop = (
        f"买入后 {TIME_STOP_TRADING_DAYS} 个交易日仍未突破 {target_1:.2f}，且收盘跌破 MA10"
        f"（{ma10:.2f}）→ 退出，不占用资金"
        if ma10
        else f"买入后 {TIME_STOP_TRADING_DAYS} 个交易日仍未突破 {target_1:.2f} → 重新评估，避免长期占用资金"
    )
    basis = f"ATR14={atr:.2f}（{atr_pct:.1f}%）"
    if ma20:
        basis += f" | MA20={ma20:.2f}"
    if support:
        basis += f" | 支撑≈{support:.2f}"
    if resistance:
        basis += f" | 压力≈{resistance:.2f}"
    if pm_vwap:
        basis += f" | 盘前VWAP={pm_vwap:.2f}"
    if call_wall:
        basis += f" | Call墙={call_wall:.2f}"
    if put_wall:
        basis += f" | Put墙={put_wall:.2f}"

    tp1_watch = target_1
    min_call_tp = max(close + 0.8 * atr, entry_mid + 1.0 * risk)
    if call_wall and min_call_tp <= call_wall < target_1:
        if not (has_pos and avg_cost and avg_cost > 0) or call_wall >= avg_cost * 1.015:
            tp1_watch = call_wall
    if has_pos and avg_cost and avg_cost > 0:
        # An active holder's take-profit alert must never sit below cost basis.
        tp1_watch = max(tp1_watch, avg_cost * 1.015, close + 1.0 * atr)

    watch_rules: Dict[str, Any] = {
        "playbook_mode": playbook_mode,
        "has_position": has_pos,
        "avg_cost": _round_price(avg_cost),
        "breakout_buy": _round_price(breakout_level) if playbook_mode != "wait_below_ma20" else None,
        "breakout_stop": _round_price(breakout_stop),
        "breakout_target": _round_price(breakout_target),
        "pullback_buy_low": _round_price(entry_low) if playbook_mode != "wait_below_ma20" else None,
        "pullback_buy_high": _round_price(entry_high) if playbook_mode != "wait_below_ma20" else None,
        "hard_stop": _round_price(effective_stop),
        "take_profit_1": _round_price(tp1_watch),
        "take_profit_2": _round_price(max(target_2, tp1_watch * 1.02)),
        "min_rvol": 1.3,
        "reference_close": _round_price(close),
        "is_post_close": is_post_close_window,
        "is_gap_and_fade": is_gap_and_fade,
    }

    return TradePlan(
        ready=True,
        entry_low=_round_price(entry_low),
        entry_high=_round_price(entry_high),
        stop_loss=_round_price(effective_stop),
        target_1=_round_price(target_1),
        target_2=_round_price(target_2),
        risk_reward=risk_reward,
        atr=_round_price(atr),
        atr_pct=atr_pct,
        buy_trigger=buy_trigger,
        wait_condition=wait_condition,
        sell_trigger=sell_trigger,
        invalidation=invalidation,
        time_stop=time_stop,
        basis=basis,
        playbook_mode=playbook_mode,
        breakout_entry=_round_price(breakout_level),
        breakout_stop=_round_price(breakout_stop),
        breakout_target=_round_price(breakout_target),
        intraday_watch_rules=watch_rules,
    ).to_dict()


def apply_trade_plan_fallback(
    result: Any,
    plan: Optional[Dict[str, Any]],
) -> Any:
    """Fill missing trade-plan / sniper fields from the reference plan.

    Only missing or empty values are filled; anything the model produced is
    preserved verbatim so the report still reflects the model's own judgement.
    """
    if result is None or not isinstance(plan, dict) or not plan.get("ready"):
        return result

    dashboard = getattr(result, "dashboard", None)
    if not isinstance(dashboard, dict):
        dashboard = {}
    battle = dashboard.get("battle_plan")
    if not isinstance(battle, dict):
        battle = {}

    trade_plan = battle.get("trade_plan")
    if not isinstance(trade_plan, dict):
        trade_plan = {}

    for key in ("buy_trigger", "wait_condition", "sell_trigger", "invalidation", "time_stop"):
        if _empty_text(trade_plan.get(key)) and plan.get(key):
            trade_plan[key] = plan[key]
    for key in ("entry_low", "entry_high", "stop_loss", "target_1", "target_2"):
        if trade_plan.get(key) is None and plan.get(key) is not None:
            trade_plan[key] = plan[key]
    battle["trade_plan"] = trade_plan

    sniper = battle.get("sniper_points")
    if not isinstance(sniper, dict):
        sniper = {}
    if _empty_text(sniper.get("stop_loss")) and plan.get("stop_loss") is not None:
        sniper["stop_loss"] = f"{plan['stop_loss']:.2f}"
    if _empty_text(sniper.get("take_profit")) and plan.get("target_1") is not None:
        sniper["take_profit"] = f"{plan['target_1']:.2f}"

    decision_type = str(getattr(result, "decision_type", "") or "").strip().lower()
    if decision_type == "buy":
        if _empty_text(sniper.get("ideal_buy")) and plan.get("entry_low") is not None:
            sniper["ideal_buy"] = f"{plan['entry_low']:.2f}–{plan['entry_high']:.2f}"
        if _empty_text(sniper.get("secondary_buy")) and plan.get("entry_low") is not None:
            secondary = max(
                float(plan["entry_low"]) - float(plan.get("atr") or 0.0),
                float(plan.get("entry_low") or 0.0) * 0.9,
            )
            sniper["secondary_buy"] = f"{secondary:.2f}"

    battle["sniper_points"] = sniper

    # Merge machine-readable intraday_watch thresholds (model output + rule fallback)
    ref_watch = plan.get("intraday_watch_rules")
    if isinstance(ref_watch, dict) and ref_watch:
        model_watch = battle.get("intraday_watch")
        if not isinstance(model_watch, dict):
            model_watch = {}
        merged_watch = dict(ref_watch)
        for w_key, w_val in model_watch.items():
            if w_key in ("playbook_mode",):
                if not _empty_text(w_val):
                    merged_watch[w_key] = str(w_val).strip()
            elif w_key in ("has_position",):
                if isinstance(w_val, bool):
                    merged_watch[w_key] = w_val
            else:
                num = _to_float(w_val)
                if num is not None and num > 0:
                    merged_watch[w_key] = _round_price(num)
        # Never allow an LLM structural stop to downgrade an active holding's breakeven/max-loss guard
        if ref_watch.get("has_position"):
            ref_stop = _to_float(ref_watch.get("hard_stop"))
            cur_stop = _to_float(merged_watch.get("hard_stop"))
            if ref_stop and (cur_stop is None or cur_stop < ref_stop):
                merged_watch["hard_stop"] = _round_price(ref_stop)
            ref_tp = _to_float(ref_watch.get("take_profit_1"))
            ref_cost = _to_float(ref_watch.get("avg_cost"))
            cur_tp = _to_float(merged_watch.get("take_profit_1"))
            if ref_cost and ref_cost > 0 and ref_tp and (cur_tp is None or cur_tp < ref_cost * 1.01):
                merged_watch["take_profit_1"] = _round_price(ref_tp)
        elif decision_type != "sell":
            # Flat long-entry geometric invariants:
            # 1) pullback_buy_low <= pullback_buy_high, and hard_stop MUST sit strictly below pullback_buy_low
            #    (fixes inverted LLM outputs such as pullback=[120, 124] with stop=126.79).
            # 2) breakout_stop < breakout_buy < breakout_target.
            # 3) take_profit_1 > pullback_buy_high (and > breakout_buy on breakout-only plans).
            plan_atr = _to_float(plan.get("atr"))
            ref_close = _to_float(ref_watch.get("reference_close"))
            is_post_close_plan = bool(ref_watch.get("is_post_close"))
            is_gap_fade_plan = bool(ref_watch.get("is_gap_and_fade"))

            # Post-close anti-hallucination guard:
            # 1) Never allow LLM to emit gap_and_go after the session has already closed (especially on a red fade day).
            # 2) Never allow a "pullback_buy" zone to sit AT or ABOVE today's settled close (which would immediately
            #    misfire on a flat/down open tomorrow, as seen on GOOGL pullback=[290, 293.03] vs close=289.99).
            if is_post_close_plan:
                if str(merged_watch.get("playbook_mode") or "").strip().lower() == "gap_and_go":
                    merged_watch["playbook_mode"] = "wait_watch" if is_gap_fade_plan else "pullback_or_breakout"
                elif is_gap_fade_plan and str(merged_watch.get("playbook_mode") or "").strip().lower() in (
                    "pullback_buy",
                    "pullback_or_breakout",
                ):
                    merged_watch["playbook_mode"] = "wait_watch"

            pb_low = _to_float(merged_watch.get("pullback_buy_low"))
            pb_high = _to_float(merged_watch.get("pullback_buy_high"))
            if pb_low and pb_high and pb_low > pb_high:
                pb_low, pb_high = pb_high, pb_low
                merged_watch["pullback_buy_low"] = _round_price(pb_low)
                merged_watch["pullback_buy_high"] = _round_price(pb_high)
            if is_post_close_plan and ref_close and ref_close > 0:
                eff_atr = plan_atr if (plan_atr and plan_atr > 0) else (ref_close * 0.025)
                if pb_high and pb_high >= ref_close * 0.998:
                    ref_pb_low = _to_float(ref_watch.get("pullback_buy_low"))
                    ref_pb_high = _to_float(ref_watch.get("pullback_buy_high"))
                    if ref_pb_high and ref_pb_high < ref_close * 0.998 and ref_pb_low and ref_pb_low <= ref_pb_high:
                        pb_low, pb_high = max(0.01, ref_pb_low), max(0.01, ref_pb_high)
                    else:
                        pb_high = max(0.01, round(ref_close * 0.992, 2))
                        pb_low = max(0.01, round(min(pb_low or pb_high, pb_high - MIN_ENTRY_ZONE_ATR * eff_atr), 2))
                    merged_watch["pullback_buy_low"] = _round_price(pb_low)
                    merged_watch["pullback_buy_high"] = _round_price(pb_high)
                    trade_plan["entry_low"] = _round_price(pb_low)
                    trade_plan["entry_high"] = _round_price(pb_high)
                if pb_low and pb_high:
                    bo_chk = _to_float(merged_watch.get("breakout_buy"))
                    ideal_bounds_chk = _extract_price_bounds(sniper.get("ideal_buy"))
                    if ideal_bounds_chk and ideal_bounds_chk[1] >= ref_close * 0.998:
                        if not (bo_chk and ideal_bounds_chk[0] >= bo_chk * 0.985):
                            i_unit = _detect_currency_suffix(sniper.get("ideal_buy"))
                            sniper["ideal_buy"] = f"{pb_low:.2f}–{pb_high:.2f}{i_unit}"
                    sec_bounds_chk = _extract_price_bounds(sniper.get("secondary_buy"))
                    deeper_sec = max(0.01, round(max(pb_low - 0.8 * eff_atr, pb_low * 0.95), 2))
                    if deeper_sec >= pb_low and pb_low > 0.02:
                        deeper_sec = round(pb_low - 0.01, 2)
                    if sec_bounds_chk and sec_bounds_chk[1] >= ref_close * 0.998:
                        s_unit = _detect_currency_suffix(sniper.get("secondary_buy"))
                        sniper["secondary_buy"] = f"{deeper_sec:.2f}{s_unit}"
                    elif (
                        not _empty_text(sniper.get("ideal_buy"))
                        and str(sniper.get("ideal_buy") or "").strip() == str(sniper.get("secondary_buy") or "").strip()
                    ):
                        s_unit = _detect_currency_suffix(sniper.get("secondary_buy")) or _detect_currency_suffix(sniper.get("ideal_buy"))
                        sniper["secondary_buy"] = f"{deeper_sec:.2f}{s_unit}"

            cur_stop = _to_float(merged_watch.get("hard_stop"))
            if pb_low and pb_low > 0 and (cur_stop is None or cur_stop >= pb_low):
                cur_stop = _derive_long_stop_below(pb_low, plan_atr)
                merged_watch["hard_stop"] = cur_stop

            bo_buy = _to_float(merged_watch.get("breakout_buy"))
            if bo_buy and bo_buy > 0:
                bo_atr = plan_atr if (plan_atr and plan_atr > 0) else (bo_buy * 0.025)
                bo_stop = _to_float(merged_watch.get("breakout_stop"))
                if bo_stop is None or bo_stop >= bo_buy or (bo_buy - bo_stop) / bo_buy > 0.12:
                    merged_watch["breakout_stop"] = _derive_long_stop_below(bo_buy, bo_atr)
                bo_tp = _to_float(merged_watch.get("breakout_target"))
                if bo_tp is None or bo_tp <= bo_buy * 1.015:
                    merged_watch["breakout_target"] = _round_price(max(bo_buy + 2.0 * bo_atr, bo_buy * 1.04))

            cur_tp1 = _to_float(merged_watch.get("take_profit_1"))
            if pb_high and pb_high > 0:
                eff_atr = plan_atr if (plan_atr and plan_atr > 0) else (pb_high * 0.025)
                if cur_tp1 is None or cur_tp1 <= pb_high * 1.01:
                    cur_tp1 = _round_price(max(pb_high + 1.5 * eff_atr, pb_high * 1.03))
                    merged_watch["take_profit_1"] = cur_tp1
            elif bo_buy and bo_buy > 0:
                if cur_tp1 is None or cur_tp1 <= bo_buy * 1.015:
                    merged_watch["take_profit_1"] = merged_watch.get("breakout_target")

            # Reconcile human-readable sniper_points so report never displays stop_loss >= buy point
            ideal_b = _extract_price_bounds(sniper.get("ideal_buy"))
            sec_b = _extract_price_bounds(sniper.get("secondary_buy"))
            stop_b = _extract_price_bounds(sniper.get("stop_loss"))
            tp_b = _extract_price_bounds(sniper.get("take_profit"))
            buy_bounds = [b for b in (ideal_b, sec_b) if b is not None]
            unit = (
                _detect_currency_suffix(sniper.get("stop_loss"))
                or _detect_currency_suffix(sniper.get("ideal_buy"))
                or _detect_currency_suffix(sniper.get("secondary_buy"))
                or _detect_currency_suffix(sniper.get("take_profit"))
            )
            if buy_bounds and stop_b is not None:
                stop_val = stop_b[0]
                lowest_entry = min(b[0] for b in buy_bounds)
                primary_b = ideal_b if ideal_b is not None else sec_b
                if primary_b is not None and stop_val >= primary_b[0]:
                    watch_stop = _to_float(merged_watch.get("hard_stop"))
                    fixed_sniper_stop = (
                        watch_stop
                        if (watch_stop is not None and 0 < watch_stop < lowest_entry)
                        else _derive_long_stop_below(lowest_entry, plan_atr)
                    )
                    sniper["stop_loss"] = f"{fixed_sniper_stop:.2f}{unit}"
                    if pb_low is None or fixed_sniper_stop < pb_low:
                        merged_watch["hard_stop"] = fixed_sniper_stop
                    tp_num_stop = _to_float(trade_plan.get("stop_loss"))
                    if tp_num_stop is not None and tp_num_stop >= lowest_entry:
                        trade_plan["stop_loss"] = fixed_sniper_stop
                elif (
                    ideal_b is not None
                    and sec_b is not None
                    and sec_b[0] <= stop_val < ideal_b[0]
                ):
                    watch_stop = _to_float(merged_watch.get("hard_stop"))
                    pb_sniper_stop = (
                        watch_stop
                        if (watch_stop is not None and 0 < watch_stop < sec_b[0])
                        else _derive_long_stop_below(sec_b[0], plan_atr)
                    )
                    is_breakout_ideal = bool(bo_buy and ideal_b[0] >= bo_buy * 0.985)
                    if is_breakout_ideal:
                        sniper["stop_loss"] = f"{pb_sniper_stop:.2f}{unit}（突破仓止损 {stop_val:.2f}）"
                    else:
                        sniper["stop_loss"] = f"{pb_sniper_stop:.2f}{unit}"
                    tp_num_stop = _to_float(trade_plan.get("stop_loss"))
                    if tp_num_stop is not None and tp_num_stop >= sec_b[0]:
                        trade_plan["stop_loss"] = pb_sniper_stop

            if buy_bounds and tp_b is not None:
                highest_entry = max(b[1] for b in buy_bounds)
                if tp_b[1] <= highest_entry:
                    eff_atr = plan_atr if (plan_atr and plan_atr > 0) else (highest_entry * 0.025)
                    fixed_tp = round(max(highest_entry + 2.0 * eff_atr, highest_entry * 1.04), 2)
                    tp_unit = _detect_currency_suffix(sniper.get("take_profit")) or unit
                    sniper["take_profit"] = f"{fixed_tp:.2f}{tp_unit}"

        battle["sniper_points"] = sniper
        battle["intraday_watch"] = merged_watch

    # 所有修正（含盘后入场区下移、止损修复）完成之后，再按最终价位重算盈亏比与有效性
    _finalize_plan_levels(trade_plan)
    battle["trade_plan"] = trade_plan
    dashboard["battle_plan"] = battle
    result.dashboard = dashboard
    return result


def _finalize_plan_levels(trade_plan: Dict[str, Any]) -> None:
    """Recompute ``risk_reward`` and ``plan_invalid`` from the plan's final levels.

    Never inherits the reference plan's ratio (a model target of 101 next to a
    reference ratio of 2 contradicts itself).
    """
    trade_plan["risk_reward"] = None
    trade_plan.pop("plan_invalid", None)
    entry_low = _to_float(trade_plan.get("entry_low"))
    entry_high = _to_float(trade_plan.get("entry_high")) or entry_low
    stop = _to_float(trade_plan.get("stop_loss"))
    target = _to_float(trade_plan.get("target_1"))
    if entry_low and entry_high and stop and target:
        entry_mid = (entry_low + entry_high) / 2.0
        if stop < min(entry_low, entry_high) and target > max(entry_low, entry_high):
            trade_plan["risk_reward"] = round((target - entry_mid) / (entry_mid - stop), 2)
        else:
            # 止损不在入场区下方或目标不在上方：入场计划结构不合法，暂停该入场计划
            trade_plan["plan_invalid"] = "level_order"


def render_trade_plan_lines(dashboard: Optional[Dict[str, Any]]) -> List[str]:
    """Render the trade plan as markdown lines for reports."""
    if not isinstance(dashboard, dict):
        return []
    battle = dashboard.get("battle_plan")
    plan = battle.get("trade_plan") if isinstance(battle, dict) else None
    if not isinstance(plan, dict):
        return []

    rows = [
        ("🟢 买入", plan.get("buy_trigger")),
        ("🟡 观望", plan.get("wait_condition")),
        ("🔴 卖出", plan.get("sell_trigger")),
        ("⛔ 失效", plan.get("invalidation")),
    ]
    rows = [(label, str(text).strip()) for label, text in rows if not _empty_text(text)]
    if not rows:
        return []

    lines = [
        "**🧭 交易计划（什么时候买 / 卖 / 等）**",
        "",
    ]
    note = plan.get("calibration_note")
    if not _empty_text(note):
        # 回测校准改变了方向：先写明原计划已失效，避免与校准后的结论冲突
        lines.extend([f"> ⚠️ {str(note).strip()}", ""])
    decision_note = plan.get("decision_note")
    if not _empty_text(decision_note):
        # 决策层（DECISION_ENGINE=v2）改变了当前行动：说明原因，表中买入条件只作为将来的触发条件
        lines.extend([f"> ⚠️ {str(decision_note).strip()}", ""])
    lines.extend([
        "| 场景 | 触发条件 |",
        "|------|----------|",
    ])
    for label, text in rows:
        lines.append(f"| {label} | {text} |")
    lines.append("")

    if not _empty_text(plan.get("time_stop")):
        lines.append(f"- ⏱ **时间止损**: {str(plan['time_stop']).strip()}")
    risk_reward = _to_float(plan.get("risk_reward"))
    if risk_reward is not None:
        lines.append(f"- ⚖️ **盈亏比**: 1 : {risk_reward:g}（按入场区中点、止损与第一目标计算）")
    if plan.get("plan_invalid"):
        lines.append("- ⚠ **入场计划暂停**: 止损/目标与入场区顺序不合法，盘中不按此计划提示买点")
    lines.append("")
    return lines
