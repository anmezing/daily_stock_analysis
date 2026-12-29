# -*- coding: utf-8 -*-
"""Decision layer v2: separate "is the stock strong" from "is the current price worth acting on".

The external enum stays ``buy / hold / sell``. Internally each analysis gets a
decision record with these dimensions:

- trend: direction of the model's view (up / down / flat)
- strength: the model's evidence score (0-100; not a probability)
- position: flat / held / unknown
- data_confidence: high / medium / low (quality gate, missing price, missing factors)
- risk: active stop for holders, entry guards (gap-and-fade, thin pre-market gap ...)
- reward_risk: net reward/risk at the executable price (fees + slippage) to the plan levels
- regime: broad-market selloff flag
- extension: short-term over-extension (bias vs MA5)
- plan_validity: trade-plan level order
- action: buy / add / hold / wait / avoid / trim / exit / abstain

Rules are deterministic and reuse existing thresholds only:
``INTRADAY_MIN_REWARD_RISK`` (shared minimum net reward/risk) and the quant anchor's
``bias_ma5 > 8%`` over-extension flag. A strong view never bypasses entry conditions;
an active holder stop always wins over trend; insufficient data is recorded as
``abstain`` (shown as hold) so it is counted separately from a normal hold.

``DECISION_ENGINE=legacy`` (default) only records the v2 decision as a shadow next
to the legacy one; ``v2`` applies it. Pure computation: no network, no database.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional

ENGINE_LEGACY = "legacy"
ENGINE_V2 = "v2"
_OVER_EXTENSION_BIAS_MA5 = 8.0  # 与美股量化先验"短期乖离率偏高、追高赔率差"同一阈值
_DEFAULT_MIN_REWARD_RISK = 1.0

# 内部动作 -> 对外枚举
ACTION_TO_SIGNAL = {
    "buy": "buy",
    "add": "buy",
    "hold": "hold",
    "wait": "hold",
    "avoid": "hold",
    "abstain": "hold",
    "risk_check": "hold",
    "trim": "sell",
    "exit": "sell",
}


def decision_engine_mode(config: Any) -> str:
    raw = str(getattr(config, "decision_engine", ENGINE_LEGACY) or ENGINE_LEGACY).strip().lower()
    return ENGINE_V2 if raw == ENGINE_V2 else ENGINE_LEGACY


def _f(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(str(value).replace(",", "").replace("$", "").strip()) if isinstance(value, str) else float(value)
    except (TypeError, ValueError):
        return None
    if num != num or num in (float("inf"), float("-inf")):
        return None
    return num


def _get(source: Any, key: str, default: Any = None) -> Any:
    if isinstance(source, Mapping):
        return source.get(key, default)
    return getattr(source, key, default)


def cost_fraction(config: Any) -> float:
    total = 0.0
    for name in ("backtest_commission_bps", "backtest_slippage_bps"):
        raw = getattr(config, name, None)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
            total += float(raw)
    return total / 10_000.0


def net_reward_risk(entry: Optional[float], stop: Optional[float], target: Optional[float], cost: float) -> Optional[float]:
    """(target - entry) / (entry - stop) after paying ``cost`` on each side; None if levels are invalid."""
    if not entry or not stop or not target or stop >= entry or target <= entry:
        return None
    buy = entry * (1 + cost)
    risk = buy - stop * (1 - cost)
    if risk <= 0:
        return None
    return round(max(0.0, target * (1 - cost) - buy) / risk, 2)


def _min_reward_risk(config: Any) -> float:
    raw = getattr(config, "intraday_min_reward_risk", None)
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
        return float(raw)
    return _DEFAULT_MIN_REWARD_RISK


def _unwrap(context: Any) -> Dict[str, Any]:
    if not isinstance(context, dict):
        return {}
    inner = context.get("enhanced_context")
    return inner if isinstance(inner, dict) else context


def _position_state(context: Dict[str, Any], has_position: Optional[bool]) -> str:
    if has_position is True:
        return "held"
    if has_position is False:
        return "flat"
    pos = context.get("position_context") if isinstance(context.get("position_context"), dict) else {}
    status = str(pos.get("status") or "").strip().lower()
    if status == "long":
        return "held"
    if status == "flat":
        return "flat"
    return "unknown"


def _current_price(result: Any, context: Dict[str, Any]) -> Optional[float]:
    ext = context.get("extended_session") if isinstance(context.get("extended_session"), dict) else {}
    realtime = context.get("realtime") if isinstance(context.get("realtime"), dict) else {}
    today = context.get("today") if isinstance(context.get("today"), dict) else {}
    for candidate in (
        ext.get("effective_price"),
        realtime.get("price"),
        _get(result, "current_price"),
        today.get("close"),
    ):
        num = _f(candidate)
        if num and num > 0:
            return num
    return None


def _entry_timing(price: Optional[float], plan: Dict[str, Any], battle: Dict[str, Any], ctx: Dict[str, Any]) -> str:
    """Where the current price sits relative to the plan's entry setups.

    ``in_zone`` (inside the pullback zone), ``below_zone`` (support zone broken),
    ``breakout_confirmed`` (above the breakout level with a settled close above it),
    ``breakout_unconfirmed`` (above the level, no settled close yet),
    ``above_zone_unconfirmed`` (above the zone without any breakout setup),
    ``no_zone`` (the plan has no entry zone; only reward/risk applies).
    """
    low = _f(plan.get("entry_low"))
    high = _f(plan.get("entry_high")) or low
    if price is None or not low or not high:
        return "no_zone"
    lo, hi = min(low, high), max(low, high)
    if lo <= price <= hi:
        return "in_zone"
    if price < lo:
        return "below_zone"
    watch = battle.get("intraday_watch") if isinstance(battle.get("intraday_watch"), dict) else {}
    breakout = _f(watch.get("breakout_buy")) or _f(plan.get("breakout_entry"))
    if breakout and price >= breakout:
        today = ctx.get("today") if isinstance(ctx.get("today"), dict) else {}
        close = _f(today.get("close"))
        settled = (
            str(ctx.get("market_session") or "") in ("post_market", "closed")
            and not ctx.get("is_intraday")
            and not ctx.get("before_regular_open")
        )
        return "breakout_confirmed" if (settled and close and close >= breakout) else "breakout_unconfirmed"
    return "above_zone_unconfirmed"


def _trend_direction(result: Any) -> str:
    text = str(_get(result, "trend_prediction", "") or "")
    if "看多" in text or "偏多" in text:
        return "up"
    if "看空" in text or "偏空" in text:
        return "down"
    return "flat"


def evaluate_decision(
    result: Any,
    context: Any = None,
    *,
    has_position: Optional[bool] = None,
    config: Any = None,
    protection_line: Optional[float] = None,
) -> Dict[str, Any]:
    """Build the v2 decision record for one analysis (object or stored payload dict).

    For a held position the stop is the **highest** of: the plan stop, the holding
    guard in ``intraday_watch.hard_stop`` (never lowered by the model) and the live
    protection line of the same holding period (``protection_line``, e.g. a raised
    trailing stop from the intraday sentinel, which the pipeline puts in
    ``position_context.trailing_stop``). Replays use the line recorded at decision
    time (the saved context snapshot, else ``dashboard.decision_v2.protection_line``),
    never today's.
    """
    from src.core.signal_semantics import analysis_quality_issues

    ctx = _unwrap(context)
    dashboard = _get(result, "dashboard") if isinstance(_get(result, "dashboard"), dict) else {}
    battle = dashboard.get("battle_plan") if isinstance(dashboard.get("battle_plan"), dict) else {}
    plan = battle.get("trade_plan") if isinstance(battle.get("trade_plan"), dict) else {}
    sniper = battle.get("sniper_points") if isinstance(battle.get("sniper_points"), dict) else {}
    guard = dashboard.get("entry_guard") if isinstance(dashboard.get("entry_guard"), dict) else None

    model_signal = str(_get(result, "decision_type", "hold") or "hold").strip().lower()
    if model_signal not in ("buy", "hold", "sell"):
        model_signal = "hold"
    advice = str(_get(result, "operation_advice", "") or "")
    score = _f(_get(result, "sentiment_score"))
    position = _position_state(ctx, has_position)
    price = _current_price(result, ctx)

    stop = _f(plan.get("stop_loss")) or _f(sniper.get("stop_loss"))
    target = _f(plan.get("target_1")) or _f(sniper.get("take_profit"))
    watch_rules = battle.get("intraday_watch") if isinstance(battle.get("intraday_watch"), dict) else {}
    if protection_line is None:
        # 流水线在持仓上下文里带入哨兵当前的保护线（position_context.trailing_stop），快照随分析保存，
        # 离线重放读到的是当时的值；旧记录退回 decision_v2.protection_line
        pos_ctx = ctx.get("position_context") if isinstance(ctx.get("position_context"), dict) else {}
        protection_line = _f(pos_ctx.get("trailing_stop"))
    if protection_line is None:
        recorded = dashboard.get("decision_v2") if isinstance(dashboard.get("decision_v2"), dict) else {}
        protection_line = _f(recorded.get("protection_line"))
    cost = cost_fraction(config)
    plan_stop = stop
    rr_exec = net_reward_risk(price, stop, target, cost)
    min_rr = _min_reward_risk(config)

    quality = analysis_quality_issues(result)
    numeric_issues = [str(i) for i in (_get(result, "numeric_issues") or [])]
    plan_invalid = bool(plan.get("plan_invalid")) or any(
        i in ("target_order_invalid", "trade_plan_order_invalid") for i in numeric_issues
    )
    trend_ctx = ctx.get("trend_analysis") if isinstance(ctx.get("trend_analysis"), dict) else {}
    bias_ma5 = _f(trend_ctx.get("bias_ma5"))
    over_extended = bias_ma5 is not None and bias_ma5 > _OVER_EXTENSION_BIAS_MA5
    macro = ctx.get("us_macro_context") if isinstance(ctx.get("us_macro_context"), dict) else {}
    broad_selloff = bool(macro.get("broad_market_selloff"))
    missing = list(dashboard.get("missing_factors") or ctx.get("quant_missing_factors") or [])

    if quality or price is None:
        data_confidence = "low"
    elif len(missing) >= 3:
        data_confidence = "medium"
    else:
        data_confidence = "high"

    stop_source = "plan"
    if position == "held":
        # 同一持仓周期的有效保护线：计划止损、持仓保护（盯盘计划）、已上移的移动保护，取最高者
        candidates = [
            ("plan", stop),
            ("holding_guard", _f(watch_rules.get("hard_stop"))),
            ("protection_line", _f(protection_line)),
        ]
        best = max(((name, val) for name, val in candidates if val), key=lambda item: item[1], default=None)
        if best is not None:
            stop_source, stop = best
    stop_active = bool(position == "held" and stop and price is not None and price <= stop)
    entry_timing = _entry_timing(price, plan, battle, ctx)

    entry_blockers: List[str] = []
    if guard:
        entry_blockers.append(f"买入禁令：{guard.get('reason') or guard.get('kind')}")
    if plan_invalid:
        entry_blockers.append("入场计划价位顺序不合法")
    if stop is None or target is None:
        entry_blockers.append("缺少有效止损或第一目标")
    elif rr_exec is None or rr_exec < min_rr:
        entry_blockers.append(
            f"按现价含成本盈亏比 {rr_exec if rr_exec is not None else '无效'} < {min_rr:g}"
        )
    if over_extended:
        entry_blockers.append(f"短期乖离偏高（bias_ma5={bias_ma5:+.1f}%），属追高")
    if entry_timing == "above_zone_unconfirmed":
        entry_blockers.append("现价高于计划入场区，且没有已收线的突破确认（追高）")
    elif entry_timing == "breakout_unconfirmed":
        entry_blockers.append("现价在突破位上方但尚未收线确认，交给盘中按收线确认")
    elif entry_timing == "below_zone":
        entry_blockers.append("现价已跌破计划入场区下沿，原支撑失效，等待重新企稳")
    if broad_selloff:
        entry_blockers.append("大盘急跌")

    reasons: List[str] = []
    if data_confidence == "low" and stop_active:
        # 持仓现价已低于计划止损，但本次分析数据不可信：不当作正常持有，提示核验保护线
        action = "risk_check"
        reasons.append(
            f"持仓风险待核验：现价 {price:.2f} 低于计划止损 {stop:.2f}，但本次分析数据不足（"
            + ("、".join(quality) if quality else "缺少可用现价") + "），请核对保护线后执行"
        )
    elif data_confidence == "low":
        action = "abstain"
        reasons.append("数据不足：" + ("、".join(quality) if quality else "缺少可用现价"))
    elif position == "held":
        if stop_active:
            action = "exit"
            reasons.append(f"现价 {price:.2f} 已在止损 {stop:.2f} 下方，保护优先于趋势")
        elif model_signal == "sell":
            action = "trim" if any(k in advice for k in ("减仓", "止盈", "减半")) else "exit"
            reasons.append("模型给出退出/减仓")
        elif model_signal == "buy":
            if entry_blockers:
                action = "hold"
                reasons.append("加仓条件未满足：" + "；".join(entry_blockers))
            else:
                action = "add"
                reasons.append("趋势与入场条件均满足")
        else:
            action = "hold"
    else:
        if model_signal == "buy":
            if entry_blockers:
                action = "wait"
                reasons.append("看好方向但当前价格不值得买：" + "；".join(entry_blockers))
            else:
                action = "buy"
                reasons.append("入场条件、风险边界与盈亏比均满足")
        elif model_signal == "sell":
            if position == "flat":
                action = "avoid"
                reasons.append("空仓看空：回避，不建仓")
            else:
                action = "exit"
                reasons.append("持仓未知：持仓者按退出处理，空仓者回避")
        else:
            action = "wait" if _trend_direction(result) == "up" else "hold"

    return {
        "engine": ENGINE_V2,
        "action": action,
        "signal": ACTION_TO_SIGNAL[action],
        "model_signal": model_signal,
        "trend": _trend_direction(result),
        "strength": score,
        "position": position,
        "data_confidence": data_confidence,
        "data_insufficient": action in ("abstain", "risk_check"),
        "price": price,
        "stop": stop,
        "stop_source": stop_source,
        "protection_line": _f(protection_line),
        "target": target,
        "reward_risk_exec": rr_exec,
        # 盈亏比的计算依据：入场/加仓判断按计划止损（新增仓位的风险）；持仓的有效保护线另记，
        # 两者不一致时只记录、不改判（是否改口径需单独对照）
        "reward_risk_stop": plan_stop,
        "reward_risk_stop_source": "plan",
        "reward_risk_active_stop": (
            net_reward_risk(price, stop, target, cost) if position == "held" and stop != plan_stop else None
        ),
        "min_reward_risk": min_rr,
        "cost_fraction": cost,
        "stop_active": stop_active,
        "entry_guard": guard.get("kind") if guard else None,
        "plan_valid": not plan_invalid,
        "over_extended": over_extended,
        "entry_timing": entry_timing,
        "broad_selloff": broad_selloff,
        "missing_factors": missing,
        "entry_blockers": entry_blockers,
        "reasons": reasons,
    }


_ACTION_ADVICE = {
    "buy": "买入",
    "add": "加仓",
    "hold": "持有",
    "wait": "观望",
    "avoid": "观望",
    "abstain": "观望",
    "risk_check": "持有",
    "trim": "减仓",
    "exit": "卖出",
}


def _action_fields(action: str, record: Dict[str, Any], score: Optional[float], has_position: Optional[bool]) -> Dict[str, Any]:
    """Top-level fields that express the v2 action consistently, so the generic
    normalization cannot reinterpret an exit through the old trend or score."""
    advice = _ACTION_ADVICE.get(action, "观望")
    raw_score = int(score) if isinstance(score, (int, float)) else 50
    if action == "exit":
        advice = "止损" if record.get("stop_active") else ("卖出" if has_position is False else "减仓/卖出")
        return {"operation_advice": advice, "trend_prediction": "看空", "sentiment_score": min(raw_score, 39)}
    if action == "trim":
        return {"operation_advice": "减仓", "trend_prediction": "震荡偏空", "sentiment_score": max(40, min(raw_score, 47))}
    if action in ("buy", "add"):
        return {"operation_advice": advice, "sentiment_score": max(60, raw_score)}
    if action in ("hold", "abstain", "risk_check") and has_position is True:
        advice = "持有"
    elif action in ("hold",) and has_position is False:
        advice = "观望"
    return {"operation_advice": advice, "sentiment_score": max(40, min(raw_score, 59))}


_TIME_SENSITIVITY = {"buy": "本周内", "hold": "不急", "sell": "今日内"}
_SELL_LIKE = ("exit", "trim", "avoid")


def _price_text(value: Any) -> Optional[str]:
    num = _f(value)
    return f"{num:.2f}" if num else None


def _position_advice_for_action(action: str, record: Dict[str, Any]) -> Dict[str, str]:
    """Flat / holder advice written from the final v2 action only (never from the model's texts)."""
    stop = _price_text(record.get("stop"))
    stop_clause = f"跌破止损 {stop} 按计划离场" if stop else "跌破原止损按计划离场"
    if action == "exit":
        holder = (
            f"现价已跌破有效止损 {stop}，保护优先：按计划止损离场，不加仓。"
            if record.get("stop_active") and stop
            else "按计划减仓或离场，优先控制回撤，不加仓。"
        )
        return {"no_position": "暂不参与，等待风险释放并重新分析后再评估。", "has_position": holder}
    if action == "trim":
        return {"no_position": "暂不参与，不新开仓。", "has_position": f"按计划减仓，不加仓；剩余仓位{stop_clause}。"}
    if action == "avoid":
        return {"no_position": "回避，不建仓。", "has_position": "以防守为主，按计划减仓或离场，不加仓。"}
    if action == "abstain":
        return {
            "no_position": "本次数据不足，不给买入结论；数据恢复并重新分析后再决定。",
            "has_position": f"本次数据不足，不加仓；继续按原保护线执行，{stop_clause}。",
        }
    if action == "risk_check":
        return {
            "no_position": "本次数据不足，暂不参与。",
            "has_position": f"现价已低于止损 {stop}，但本次数据不足：先核对行情与保护线，确认跌破后按计划止损，不加仓。",
        }
    # hold / wait：方向可以看好，但当前价格或条件不支持买入
    timing = record.get("entry_timing")
    if record.get("entry_guard"):
        flat = "暂不买入：买入禁令生效中，解除条件满足并重新分析后再考虑。"
    elif timing == "below_zone":
        flat = "暂不买入：现价已跌破计划入场区，等待重新企稳后再考虑。"
    else:
        flat = "暂不买入：等待回踩计划入场区或突破位收线确认后再考虑，不追高。"
    return {"no_position": flat, "has_position": f"继续持有，不加仓；{stop_clause}。"}


def _entry_trigger_text(action: str, record: Dict[str, Any], plan: Dict[str, Any], guard: Optional[Dict[str, Any]]) -> str:
    if action in _SELL_LIKE:
        return "决策层：当前不建议买入或加仓"
    if action in ("abstain", "risk_check"):
        return "决策层：本次数据不足，不按原计划买入；数据恢复并重新分析后再考虑"
    if guard:
        lift = str(guard.get("lift_condition") or "").strip()
        return "决策层：买入禁令生效，暂不买入" + (f"；解除条件：{lift}" if lift else "")
    if record.get("entry_timing") == "below_zone":
        return "决策层：现价已跌破计划入场区，原买点失效；重新企稳并重新分析后再考虑"
    low, high = _price_text(plan.get("entry_low")), _price_text(plan.get("entry_high"))
    zone = f"回踩 {low}–{high} 企稳" if low and high else "回踩计划入场区企稳"
    return f"决策层：当前不买；{zone}或突破位收线确认后，再按盘中提醒考虑（不追高）"


def _rewrite_report_texts(
    result: Any, dash: Dict[str, Any], action: str, record: Dict[str, Any], note: str, original_advice: Any
) -> Dict[str, Any]:
    """Rewrite every user-facing action text so the report body agrees with the v2 action.

    Analysis facts (intelligence, data perspective, price levels) stay; the texts that
    were written for the model's own conclusion ("继续加仓"/"立即买入"/"现价买入") are
    replaced and returned so the caller can keep them in ``decision_v2.original``.
    """
    saved: Dict[str, Any] = {
        "analysis_summary": getattr(result, "analysis_summary", None),
        "buy_reason": getattr(result, "buy_reason", None),
    }
    signal = str(record.get("signal") or "hold")
    label = str(getattr(result, "operation_advice", "") or "")
    orig_label = str(original_advice or "").strip() or "原始结论"
    reason = note or "决策层改写了当前行动"
    rewritten = f"决策层：{label}。{reason}（原模型结论“{orig_label}”不再作为当前操作依据，原文保留在审计记录）"
    result.analysis_summary = rewritten
    if getattr(result, "buy_reason", None):
        result.buy_reason = f"决策层：{reason}"

    core = dash.get("core_conclusion") if isinstance(dash.get("core_conclusion"), dict) else None
    if core is not None:
        pos = core.get("position_advice")
        saved["position_advice"] = dict(pos) if isinstance(pos, dict) else pos
        saved["time_sensitivity"] = core.get("time_sensitivity")
        core["position_advice"] = _position_advice_for_action(action, record)
        core["time_sensitivity"] = "今日内" if action == "risk_check" else _TIME_SENSITIVITY.get(signal, "不急")

    battle = dash.get("battle_plan") if isinstance(dash.get("battle_plan"), dict) else None
    if battle is None:
        return saved
    guard = dash.get("entry_guard") if isinstance(dash.get("entry_guard"), dict) else None
    plan = battle.get("trade_plan") if isinstance(battle.get("trade_plan"), dict) else None
    if plan is not None:
        saved["buy_trigger"] = plan.get("buy_trigger")
        plan["buy_trigger"] = _entry_trigger_text(action, record, plan, guard)
    strategy = battle.get("position_strategy") if isinstance(battle.get("position_strategy"), dict) else None
    if strategy is not None:
        saved["position_strategy"] = dict(strategy)
        if action in _SELL_LIKE or action in ("abstain", "risk_check"):
            strategy["suggested_position"] = "不新增仓位（决策层）"
            strategy["entry_plan"] = "原建仓计划已失效"
        else:
            strategy["suggested_position"] = "暂不新增仓位，入场条件满足后再按计划分批"
            strategy["entry_plan"] = "原建仓计划暂停：等待回踩入场区或突破位收线确认"
    watch = battle.get("intraday_watch") if isinstance(battle.get("intraday_watch"), dict) else None
    if watch is not None and action in _SELL_LIKE:
        # 方向转为离场/回避：空仓盯盘不再给入场点（持仓者在哨兵里仍按持仓保护处理）
        saved["playbook_mode"] = watch.get("playbook_mode")
        watch["playbook_mode"] = "trim_or_exit"
    return saved


_ACTION_CLASS = {
    "buy": "buy", "add": "buy", "hold": "hold", "wait": "hold", "avoid": "hold",
    "abstain": "abstain", "risk_check": "risk_check", "trim": "trim", "exit": "exit",
}


def _original_action_class(signal: str, advice: Any) -> str:
    """The model's own action in the same classes as ``_ACTION_CLASS`` (sell split into trim / exit)."""
    if signal == "sell":
        return "trim" if any(k in str(advice or "") for k in ("减仓", "止盈", "减半")) else "exit"
    return signal if signal in ("buy", "hold") else "hold"


def apply_decision(result: Any, record: Dict[str, Any], *, has_position: Optional[bool]) -> Any:
    """Apply a v2 record to an AnalysisResult; report, plan and watch fields follow the action.

    The original trend / strength stay in ``dashboard.decision_v2.original``; the
    top-level fields are rewritten to agree with the action first, and the final
    signal is re-checked after normalization so a confirmed exit can never come
    back as "hold".
    """
    from src.analyzer import normalize_analysis_result_signals

    target_signal = record.get("signal")
    action = str(record.get("action"))
    current = str(getattr(result, "decision_type", "") or "").lower()
    dashboard = getattr(result, "dashboard", None)
    if not isinstance(dashboard, dict):
        dashboard = {}
        result.dashboard = dashboard
    if target_signal == current and action not in ("abstain", "avoid", "wait", "risk_check", "exit", "trim"):
        dashboard["decision_v2"] = dict(record, applied=True, changed=False)
        return result

    original = {
        "decision_type": current,
        "operation_advice": getattr(result, "operation_advice", None),
        "sentiment_score": getattr(result, "sentiment_score", None),
        "trend_prediction": getattr(result, "trend_prediction", None),
    }
    fields = _action_fields(action, record, getattr(result, "sentiment_score", None), has_position)
    result.decision_type = target_signal
    for key, value in fields.items():
        setattr(result, key, value)
    normalized = normalize_analysis_result_signals(result, has_position=has_position)
    if normalized.decision_type != target_signal:
        # 归一化不得推翻 v2 行动（例如旧的看多高分把已确认的离场改回持有）
        normalized.decision_type = target_signal
        for key, value in fields.items():
            setattr(normalized, key, value)
    dash = normalized.dashboard if isinstance(normalized.dashboard, dict) else {}
    note = "；".join(record.get("reasons") or [])
    # 同一方向内的语义变化也算改写：减仓升级为止损离场、普通观望变为数据不足 / 风险待核验
    changed = target_signal != current or _ACTION_CLASS.get(action, action) != _original_action_class(
        current, original.get("operation_advice")
    )
    core = dash.get("core_conclusion") if isinstance(dash.get("core_conclusion"), dict) else None
    if core is not None and note and changed:
        original["one_sentence"] = core.get("one_sentence")
        core["one_sentence"] = note
        core["signal_type"] = {"buy": "买入信号", "sell": "卖出信号"}.get(target_signal, core.get("signal_type"))
    battle = dash.get("battle_plan") if isinstance(dash.get("battle_plan"), dict) else None
    plan = battle.get("trade_plan") if battle and isinstance(battle.get("trade_plan"), dict) else None
    if plan is not None and note and changed:
        plan["decision_note"] = f"决策层：{note}"
    if changed:
        # 正文（持仓/空仓建议、摘要、操作理由、买入条件、仓位策略）只从最终行动生成，原文进审计记录
        original.update(_rewrite_report_texts(normalized, dash, action, record, note, original.get("operation_advice")))
    dash["decision_v2"] = dict(record, applied=True, changed=changed, original=original)
    normalized.dashboard = dash
    return normalized
