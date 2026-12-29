# -*- coding: utf-8 -*-
"""Offline A/B/C/D experiments for analysis decisions, on the same stored snapshots.

Arms (calibration is a separate variable, ``+cal``):

- **A**  old prompt + old algorithm: the stored raw decision (before calibration and
  before an applied v2 decision layer) of rows produced with prompt ``v1``
- **C**  old prompt + new algorithm: ``decision_engine.evaluate_decision`` replayed on
  the same raw model output and context snapshot
- **B**  new prompt + old algorithm and **D** new prompt + new algorithm: rows stored
  with prompt ``v2``, or the model re-run on a ``v1`` row's snapshot with prompt
  ``v2`` (``--regenerate``; cached per row and bound to a fingerprint of stock,
  decision date, snapshot, model and prompt version)
- ``A+cal`` / ``C+cal``: the calibration candidate recorded at decision time, only
  where it could actually have been applied (``blocked_by`` empty); never recomputed
  later, because a calibrator trained on today's backtests would leak outcomes

Validity: empty payloads, failed analyses (``success=false``), rows without a model
or decision, failed regenerations and Agent-chain rows re-run through the normal
chain are excluded from the affected arms and counted in ``excluded``.

Scoring depends on the position at decision time:

- flat: buy vs. wait (missed opportunity / avoided loss)
- held: keep holding vs. trim/exit (kept return / loss avoided / early exit)
- unknown: reported separately, no right/wrong

Comparisons with A use the **common rows** where both arms are available and
evaluable, and a per-row strategy return (flat buy = net return, flat wait = 0,
held hold = window return, held exit = 0, held add = window return + net return).
Calendar-month folds show stability only; nothing is fitted here.

Run: ``python -m src.services.decision_experiment_service --since 2026-01-01 [--until ...]``
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import statistics
import sys
from datetime import date, datetime
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

ARMS = ("A", "A+cal", "B", "C", "C+cal", "D")
_BUY_ACTIONS = ("buy", "add")
_SELL_ACTIONS = ("trim", "exit")
_REGEN_PROMPT = "v2"


def _loads(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            value = json.loads(raw)
            return value if isinstance(value, dict) else {}
        except (TypeError, ValueError):
            return {}
    return {}


def _has_position(snapshot: Dict[str, Any]) -> Optional[bool]:
    from src.analyzer import _extract_known_has_position

    return _extract_known_has_position(snapshot)


def _position_label(snapshot: Dict[str, Any]) -> str:
    has_pos = _has_position(snapshot)
    return "held" if has_pos is True else ("flat" if has_pos is False else "unknown")


def _chain(snapshot: Dict[str, Any], payload: Optional[Dict[str, Any]] = None) -> str:
    """Which chain produced the row: ``decision_meta.chain`` when recorded, else the snapshot shape
    (normal-chain snapshots wrap ``enhanced_context``; the Agent chain stores its flat context)."""
    dashboard = (payload or {}).get("dashboard") if isinstance((payload or {}).get("dashboard"), dict) else {}
    meta = dashboard.get("decision_meta") if isinstance(dashboard.get("decision_meta"), dict) else {}
    if meta.get("chain") in ("normal", "agent"):
        return str(meta["chain"])
    return "normal" if isinstance(snapshot.get("enhanced_context"), dict) else "agent"


def payload_issue(payload: Dict[str, Any]) -> Optional[str]:
    """Why a stored or regenerated analysis cannot represent a decision (None = usable)."""
    if not isinstance(payload, dict) or not payload:
        return "empty_payload"
    if payload.get("success") is False:
        return "not_success"
    if not str(payload.get("model_used") or "").strip():
        return "no_model"
    if str(payload.get("decision_type") or "").strip().lower() not in ("buy", "hold", "sell"):
        return "no_decision"
    return None


def stored_versions(payload: Dict[str, Any]) -> Tuple[str, str]:
    dashboard = payload.get("dashboard") if isinstance(payload.get("dashboard"), dict) else {}
    meta = dashboard.get("decision_meta") if isinstance(dashboard.get("decision_meta"), dict) else {}
    prompt = "v2" if str(meta.get("prompt_version") or "v1").lower() == "v2" else "v1"
    engine = "v2" if str(meta.get("decision_engine") or "legacy").lower() == "v2" else "legacy"
    return prompt, engine


def _legacy_action(signal: str, advice: str) -> str:
    signal = (signal or "hold").lower()
    if signal == "buy":
        return "buy"
    if signal == "sell":
        return "trim" if any(k in (advice or "") for k in ("减仓", "止盈")) else "exit"
    return "hold"


def _raw_decision(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Model decision before calibration and before an applied v2 decision layer."""
    out = copy.deepcopy(payload)
    dashboard = out.get("dashboard") if isinstance(out.get("dashboard"), dict) else {}
    applied = dashboard.get("decision_v2") if isinstance(dashboard.get("decision_v2"), dict) else {}
    original = applied.get("original") if isinstance(applied.get("original"), dict) else None
    if applied.get("applied") and applied.get("changed") and original:
        for key in ("decision_type", "operation_advice", "sentiment_score", "trend_prediction"):
            if original.get(key) is not None:
                out[key] = original[key]
    info = out.get("calibration_info") if isinstance(out.get("calibration_info"), dict) else {}
    pre = info.get("pre_calibration") if isinstance(info.get("pre_calibration"), dict) else None
    if pre:
        out["decision_type"] = pre.get("signal") or out.get("decision_type")
        out["operation_advice"] = pre.get("advice") or out.get("operation_advice")
        out["sentiment_score"] = pre.get("score", out.get("sentiment_score"))
        out["trend_prediction"] = pre.get("trend") or out.get("trend_prediction")
    elif info.get("applied") and info.get("current_signal"):
        out["decision_type"] = info.get("current_signal")
        out["operation_advice"] = info.get("original_advice") or out.get("operation_advice")
    return out


def _calibration_candidate(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The recorded candidate, or None when it could not have been applied."""
    info = payload.get("calibration_info") if isinstance(payload.get("calibration_info"), dict) else {}
    if not info:
        return None
    raw = _raw_decision(payload)
    if info.get("blocked_by"):
        # 被风控/止损/数据质量拦下的候选不会真正生效：+cal 组与无校准一致
        return raw
    cand = info.get("candidate") if isinstance(info.get("candidate"), dict) else None
    signal = (cand or {}).get("signal") or info.get("suggested_signal")
    if signal not in ("buy", "hold", "sell"):
        return None
    raw["decision_type"] = signal
    raw["operation_advice"] = (cand or {}).get("advice") or info.get("suggested_advice") or raw.get("operation_advice")
    return raw


def arm_actions(
    payload: Dict[str, Any],
    snapshot: Dict[str, Any],
    *,
    config: Any,
    regenerated: Optional[Dict[str, Any]] = None,
) -> Dict[str, Optional[str]]:
    """Internal action per arm for one stored analysis (None = arm not available)."""
    from src.core.decision_engine import evaluate_decision

    actions: Dict[str, Optional[str]] = {arm: None for arm in ARMS}
    if payload_issue(payload):
        return actions
    has_pos = _has_position(snapshot)
    prompt, _ = stored_versions(payload)
    raw = _raw_decision(payload)
    old_arm, new_arm = ("A", "C") if prompt == "v1" else ("B", "D")
    actions[old_arm] = _legacy_action(raw.get("decision_type"), raw.get("operation_advice"))
    actions[new_arm] = evaluate_decision(raw, snapshot, has_position=has_pos, config=config)["action"]
    if prompt == "v1":
        cand = _calibration_candidate(payload)
        if cand is not None:
            actions["A+cal"] = _legacy_action(cand.get("decision_type"), cand.get("operation_advice"))
            actions["C+cal"] = evaluate_decision(cand, snapshot, has_position=has_pos, config=config)["action"]
        if isinstance(regenerated, dict) and not payload_issue(regenerated):
            regen_raw = _raw_decision(regenerated)
            actions["B"] = _legacy_action(regen_raw.get("decision_type"), regen_raw.get("operation_advice"))
            actions["D"] = evaluate_decision(regen_raw, snapshot, has_position=has_pos, config=config)["action"]
    return actions


def score_outcome(
    action: Optional[str],
    ret_pct: Optional[float],
    *,
    band: float,
    cost_pct: float,
    position: str = "unknown",
) -> Dict[str, Any]:
    """Classify one decision against the window return (positive = stock went up)."""
    if action is None:
        return {"available": False}
    if ret_pct is None:
        return {"available": True, "evaluable": False, "action": action, "position": position}
    out: Dict[str, Any] = {"available": True, "evaluable": True, "action": action, "ret": ret_pct, "position": position}
    net = ret_pct - cost_pct
    if action in ("abstain", "risk_check"):
        # 数据不足 / 持仓风险待核验：不是主动建议，单列；持仓者未离场时仍承担窗口损益
        strategy = ret_pct if position == "held" else (0.0 if position == "flat" else None)
        out.update(group=action, strategy_return=strategy)
        return out
    if position == "unknown":
        # 持仓状态未知：先分流，不判对错、不进入买入/持有统计
        category = "buy" if action in _BUY_ACTIONS else ("sell" if action in _SELL_ACTIONS else "hold")
        out.update(group=f"unknown_{category}", strategy_return=None)
        return out
    if action in _BUY_ACTIONS:
        group = "held_add" if position == "held" else "buy"
        strategy = (ret_pct + net) if position == "held" else (net if position == "flat" else None)
        out.update(group=group, net=net, correct=net > 0, wrong=net <= -band, strategy_return=strategy)
        return out
    if position == "held":
        if action in _SELL_ACTIONS:
            out.update(group="held_exit", avoided=-ret_pct, early=ret_pct >= band, correct=ret_pct < band,
                       strategy_return=0.0)
        else:
            # 已持仓继续持有：下跌是持有的损失，不是"避免的亏损"
            out.update(group="held_hold", kept=ret_pct, correct=ret_pct > -band, wrong=ret_pct <= -band,
                       strategy_return=ret_pct)
        return out
    if position == "flat":
        out.update(group="flat_wait", missed=ret_pct >= band, avoided=max(0.0, -ret_pct), correct=ret_pct < band,
                   strategy_return=0.0)
        return out
    out.update(group="unknown_sell" if action in _SELL_ACTIONS else "unknown_hold", strategy_return=None)
    return out


def _rate(values: Sequence[bool]) -> Optional[float]:
    return round(sum(1 for v in values if v) / len(values) * 100.0, 1) if values else None


def _mean(values: Sequence[float]) -> Optional[float]:
    return round(statistics.fmean(values), 3) if values else None


def summarize_arm(outcomes: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    avail = [o for o in outcomes if o.get("available")]
    evaluable = [o for o in avail if o.get("evaluable")]

    def grp(*names: str) -> List[Dict[str, Any]]:
        return [o for o in evaluable if o.get("group") in names]

    buys = grp("buy", "held_add")
    nets = [o["net"] for o in buys]
    wins = [n for n in nets if n > 0]
    losses = [n for n in nets if n <= 0]
    equity = peak = max_dd = 0.0
    for n in nets:
        equity += n
        peak = max(peak, equity)
        max_dd = min(max_dd, equity - peak)
    waits, held_holds, exits = grp("flat_wait"), grp("held_hold"), grp("held_exit")
    strat = [o["strategy_return"] for o in evaluable if o.get("strategy_return") is not None]
    return {
        "decisions": len(avail),
        "evaluable": len(evaluable),
        "coverage_pct": _rate([o.get("evaluable", False) for o in avail]),
        "data_insufficient_rate_pct": _rate([
            o.get("action") in ("abstain", "risk_check") or not o.get("evaluable") for o in avail
        ]),
        "buy_count": len(buys),
        "buy_success_rate_pct": _rate([o["correct"] for o in buys]),
        "avg_net_return_after_buy_pct": _mean(nets),
        "wrong_buy_rate_pct": _rate([o["wrong"] for o in buys]),
        "payoff_ratio": round(statistics.fmean(wins) / abs(statistics.fmean(losses)), 2) if wins and losses and statistics.fmean(losses) != 0 else None,
        "expectancy_per_buy_pct": _mean(nets),
        # 每笔等名义本金、百分点直接累加的回撤，不是组合资金回撤
        "buy_equal_notional_cum_drawdown_pts": round(max_dd, 3) if nets else None,
        "flat_wait_count": len(waits),
        "missed_opportunity_rate_pct": _rate([o["missed"] for o in waits]),
        "loss_avoided_by_waiting_avg_pct": _mean([o["avoided"] for o in waits]),
        "held_hold_count": len(held_holds),
        "held_hold_avg_return_pct": _mean([o["kept"] for o in held_holds]),
        "held_hold_wrong_rate_pct": _rate([o["wrong"] for o in held_holds]),
        "held_exit_count": len(exits),
        "loss_avoided_by_exit_avg_pct": _mean([o["avoided"] for o in exits]),
        "early_exit_rate_pct": _rate([o["early"] for o in exits]),
        "unknown_position_count": len(grp("unknown_buy", "unknown_hold", "unknown_sell")),
        "abstain_count": len([o for o in avail if o.get("action") == "abstain"]),
        "risk_check_count": len([o for o in avail if o.get("action") == "risk_check"]),
        "hold_share_pct": _rate([o.get("group") in ("flat_wait", "held_hold", "unknown_hold") for o in evaluable]),
        "avg_strategy_return_pct": _mean(strat),
    }


def _common(a: Sequence[Dict[str, Any]], b: Sequence[Dict[str, Any]]) -> List[int]:
    return [
        i for i, (x, y) in enumerate(zip(a, b))
        if x.get("evaluable") and y.get("evaluable")
        and x.get("strategy_return") is not None and y.get("strategy_return") is not None
    ]


def paired_vs_a(base: Sequence[Dict[str, Any]], other: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Same rows only: flips and per-row strategy return difference."""
    idx = _common(base, other)
    flips = {"right_to_wrong": 0, "wrong_to_right": 0, "same": 0}
    for i in idx:
        a, b = base[i], other[i]
        if "correct" not in a or "correct" not in b:
            continue
        if a["correct"] and not b["correct"]:
            flips["right_to_wrong"] += 1
        elif b["correct"] and not a["correct"]:
            flips["wrong_to_right"] += 1
        else:
            flips["same"] += 1
    a_ret = [base[i]["strategy_return"] for i in idx]
    b_ret = [other[i]["strategy_return"] for i in idx]
    return {
        "common_rows": len(idx),
        "flips": flips,
        "avg_strategy_return_A_pct": _mean(a_ret),
        "avg_strategy_return_arm_pct": _mean(b_ret),
        "avg_strategy_return_diff_pct": round(statistics.fmean(b_ret) - statistics.fmean(a_ret), 3) if idx else None,
        "A_on_common": summarize_arm([base[i] for i in idx]),
        "arm_on_common": summarize_arm([other[i] for i in idx]),
    }


def run_experiment(
    rows: Sequence[Dict[str, Any]],
    *,
    config: Any,
    regenerated: Optional[Dict[Any, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """``rows``: dicts with ``id``, ``analysis_date``, ``payload``, ``snapshot``, ``stock_return_pct``."""
    from src.core.decision_engine import cost_fraction

    band = float(getattr(config, "backtest_neutral_band_pct", 2.0) or 2.0)
    cost_pct = 2.0 * cost_fraction(config) * 100.0
    per_arm: Dict[str, List[Dict[str, Any]]] = {arm: [] for arm in ARMS}
    folds_of_row: List[str] = []
    excluded: Dict[str, int] = {}
    for row in rows:
        payload, snapshot = row.get("payload") or {}, row.get("snapshot") or {}
        issue = payload_issue(payload)
        if issue:
            excluded[issue] = excluded.get(issue, 0) + 1
        regen = (regenerated or {}).get(row["id"])
        if regen is not None:
            regen_issue = payload_issue(regen)
            if regen_issue:
                excluded[f"regenerated_{regen_issue}"] = excluded.get(f"regenerated_{regen_issue}", 0) + 1
                regen = None
            elif _chain(snapshot, payload) != "normal":
                excluded["regenerated_chain_mismatch"] = excluded.get("regenerated_chain_mismatch", 0) + 1
                regen = None
        actions = arm_actions(payload, snapshot, config=config, regenerated=regen)
        position = _position_label(snapshot)
        folds_of_row.append(str(row.get("analysis_date") or "")[:7] or "unknown")
        for arm in ARMS:
            per_arm[arm].append(
                score_outcome(actions[arm], row.get("stock_return_pct"), band=band, cost_pct=cost_pct, position=position)
            )
    summary = {arm: summarize_arm(items) for arm, items in per_arm.items()}
    paired = {arm: paired_vs_a(per_arm["A"], per_arm[arm]) for arm in ARMS if arm != "A"}
    folds: Dict[str, Dict[str, Optional[float]]] = {}
    stability: Dict[str, Dict[str, Any]] = {}
    for arm in ARMS:
        if arm == "A":
            continue
        diffs: List[float] = []
        for fold in sorted(set(folds_of_row)):
            pos = [i for i, f in enumerate(folds_of_row) if f == fold]
            a_items = [per_arm["A"][i] for i in pos]
            b_items = [per_arm[arm][i] for i in pos]
            # 每折只比较双方都可评价的共同样本，避免样本数量不同造成的虚假优势
            res = paired_vs_a(a_items, b_items)
            folds.setdefault(fold, {})[arm] = res["avg_strategy_return_diff_pct"]
            if res["avg_strategy_return_diff_pct"] is not None:
                diffs.append(res["avg_strategy_return_diff_pct"])
        stability[arm] = {
            "folds_compared": len(diffs),
            "folds_better_than_A": sum(1 for d in diffs if d > 0),
            "folds_worse_than_A": sum(1 for d in diffs if d < 0),
            "median_strategy_return_diff_pct": round(statistics.median(diffs), 3) if diffs else None,
        }
    return {
        "arms": summary,
        "paired_vs_A": paired,
        "flips_vs_A": {arm: res["flips"] for arm, res in paired.items()},
        "folds_strategy_return_diff_vs_A": folds,
        "stability_vs_A": stability,
        "excluded": excluded,
        "band_pct": band,
        "round_trip_cost_pct": round(cost_pct, 4),
        "rows": len(rows),
    }


def load_rows(session: Any, *, since: date, until: date, window_days: int, engine_version: str) -> List[Dict[str, Any]]:
    from sqlalchemy import and_, select

    from src.storage import AnalysisHistory, BacktestResult

    pairs = session.execute(
        select(BacktestResult, AnalysisHistory)
        .join(AnalysisHistory, AnalysisHistory.id == BacktestResult.analysis_history_id)
        .where(and_(
            BacktestResult.analysis_date >= since,
            BacktestResult.analysis_date <= until,
            BacktestResult.eval_window_days == window_days,
            BacktestResult.engine_version == engine_version,
        ))
        .order_by(BacktestResult.analysis_date, AnalysisHistory.id)
    ).all()
    rows: List[Dict[str, Any]] = []
    for bt, history in pairs:
        completed = str(getattr(bt, "eval_status", "") or "") == "completed"
        rows.append({
            "id": history.id,
            "code": history.code,
            "analysis_date": bt.analysis_date.isoformat() if bt.analysis_date else None,
            "payload": _loads(history.raw_result),
            "snapshot": _loads(history.context_snapshot),
            "stock_return_pct": bt.stock_return_pct if completed else None,
        })
    return rows


def row_fingerprint(row: Dict[str, Any], *, prompt_version: str = _REGEN_PROMPT) -> str:
    """Identity of a regeneration: stock, decision date, exact snapshot, original model, prompt version."""
    payload = row.get("payload") or {}
    basis = {
        "code": row.get("code") or payload.get("code"),
        "analysis_date": row.get("analysis_date"),
        "snapshot": row.get("snapshot"),
        "model": payload.get("model_used"),
        "prompt_version": prompt_version,
        "chain": "normal",
    }
    return hashlib.sha256(json.dumps(basis, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()[:24]


def _read_cache(row: Dict[str, Any], cache_dir: str) -> Optional[Dict[str, Any]]:
    path = os.path.join(cache_dir, f"{row['id']}.json")
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as handle:
        cached = _loads(handle.read())
    if cached.get("fingerprint") != row_fingerprint(row):
        return None  # 同一 ID 换了股票、快照、模型或提示词：缓存作废
    return cached if isinstance(cached.get("payload"), dict) else None


def load_cached(row: Dict[str, Any], cache_dir: str) -> Optional[Dict[str, Any]]:
    """Cached regeneration payload (a failed one is returned too, so the report counts it as failed)."""
    record = _read_cache(row, cache_dir)
    return record.get("payload") if record else None


def regenerate_with_prompt_v2(
    rows: Sequence[Dict[str, Any]],
    *,
    cache_dir: str,
    analyze: Callable[[Dict[str, Any], Optional[str]], Any],
    limit: int,
) -> Dict[Any, Dict[str, Any]]:
    """Re-run the model (normal chain) on stored snapshots with prompt v2; cached per row fingerprint."""
    os.makedirs(cache_dir, exist_ok=True)
    out: Dict[Any, Dict[str, Any]] = {}
    calls = 0
    for row in rows:
        previous = _read_cache(row, cache_dir)
        if previous is not None and not payload_issue(previous["payload"]):
            out[row["id"]] = previous["payload"]
            continue
        if calls >= limit:
            if previous is not None:
                out[row["id"]] = previous["payload"]  # 失败结果保留，报告按失败排除计数
            continue
        snapshot = row["snapshot"]
        context = snapshot.get("enhanced_context") if isinstance(snapshot.get("enhanced_context"), dict) else snapshot
        result = analyze(context, snapshot.get("news_content"))
        calls += 1
        payload = result.to_dict() if hasattr(result, "to_dict") else dict(result or {})
        failed_attempts = list((previous or {}).get("failed_attempts") or [])
        if previous is not None and payload_issue(previous["payload"]):
            # 上次重跑失败：保留审计记录，本次在额度内重试
            failed_attempts.append({
                "regenerated_at": previous.get("regenerated_at"),
                "issue": payload_issue(previous["payload"]),
                "error": str(previous["payload"].get("error_message") or "")[:200],
            })
        record = {
            "fingerprint": row_fingerprint(row),
            "regenerated_at": datetime.now().isoformat(),
            "original_model": (row.get("payload") or {}).get("model_used"),
            "regenerated_model": payload.get("model_used"),
            "original_chain": _chain(snapshot, row.get("payload")),
            "prompt_version": _REGEN_PROMPT,
            "failed_attempts": failed_attempts,
            "payload": payload,
        }
        with open(os.path.join(cache_dir, f"{row['id']}.json"), "w", encoding="utf-8") as handle:
            json.dump(record, handle, ensure_ascii=False, default=str)
        out[row["id"]] = payload
    return out


def run(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="分析决策 A/B/C/D 离线对照（只读数据库）")
    parser.add_argument("--since", required=True)
    parser.add_argument("--until")
    parser.add_argument("--regenerate", action="store_true", help="用 v2 提示词在同一快照上重跑模型（会调用 LLM）")
    parser.add_argument("--regenerate-limit", type=int, default=20)
    parser.add_argument("--cache-dir", default=os.path.join("data", "experiments", "prompt_v2"))
    args = parser.parse_args(argv)

    from sqlalchemy.orm import Session

    from src.config import get_config, setup_env
    from src.core.backtest_engine import BacktestEngine
    from src.services.backtest_service import BacktestService
    from src.services.signal_ledger_report import open_readonly_engine

    setup_env()
    config = get_config()
    since = date.fromisoformat(args.since)
    until = date.fromisoformat(args.until) if args.until else date.today()
    window = int(getattr(config, "backtest_eval_window_days", 10) or 10)
    # 与学习样本同一口径：当前引擎修订 + 入场方式
    version = BacktestService._effective_engine_version(
        str(getattr(config, "backtest_engine_version", "v1") or "v1"),
        BacktestEngine._normalize_entry_mode(str(getattr(config, "backtest_entry_mode", "next_open") or "next_open")),
    )
    with Session(open_readonly_engine(config.get_db_url())) as session:
        rows = load_rows(session, since=since, until=until, window_days=window, engine_version=version)

    v1_rows = [r for r in rows if stored_versions(r["payload"])[0] == "v1" and not payload_issue(r["payload"])]
    regenerated: Dict[Any, Dict[str, Any]] = {}
    if args.regenerate:
        from src.analyzer import GeminiAnalyzer

        analyzer = GeminiAnalyzer()
        previous = getattr(config, "analysis_prompt_version", "v1")
        config.analysis_prompt_version = "v2"
        try:
            regenerated = regenerate_with_prompt_v2(
                [r for r in v1_rows if _chain(r["snapshot"], r["payload"]) == "normal"],
                cache_dir=args.cache_dir, limit=max(0, args.regenerate_limit),
                analyze=lambda ctx, news: analyzer.analyze(ctx, news_context=news),
            )
        finally:
            config.analysis_prompt_version = previous
    elif os.path.isdir(args.cache_dir):
        for row in v1_rows:
            hit = load_cached(row, args.cache_dir)
            if hit is not None:
                regenerated[row["id"]] = hit
    report = run_experiment(rows, config=config, regenerated=regenerated)
    report["window_days"] = window
    report["engine_version"] = version
    report["note"] = (
        "与 A 组的比较只用双方都可评价的共同样本；B/D 组来自 v2 提示词存档或 --regenerate 重跑（仅普通链）。"
        "模型训练数据可能晚于样本期，在线重跑存在模型层面的前视风险；严格对照应使用训练截止早于样本期的同一模型。"
    )
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(run())
