# -*- coding: utf-8 -*-
"""Backtest repository.

Provides database access helpers for backtest tables.
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import and_, delete, desc, func, select

from src.core.signal_semantics import analysis_quality_issues
from src.storage import BacktestResult, BacktestSummary, DatabaseManager, AnalysisHistory

logger = logging.getLogger(__name__)

# 候选查询最多扫描的页数（每页 limit 条）：跳过无效/被取代记录后继续往前找有效信号
_CANDIDATE_SCAN_PAGES = 20


class BacktestRepository:
    """DB access layer for backtesting."""

    def __init__(self, db_manager: Optional[DatabaseManager] = None):
        self.db = db_manager or DatabaseManager.get_instance()

    _PLACEHOLDER_ADVICES = {"", "待补充", "仅拉取数据", "未分析"}

    @staticmethod
    def _is_evaluable(analysis: AnalysisHistory) -> bool:
        """Return True only for analyses that carry a real, structured LLM verdict.

        Placeholder rows (LLM key missing), degraded keyword-only parses and
        "待补充" advisories must never enter direction accuracy or win rate:
        they have no model_used and no structured conclusion, so counting them
        silently drags every metric toward the placeholder "持有/震荡/50".
        """
        raw = getattr(analysis, "raw_result", None)
        payload: Dict[str, Any] = {}
        if isinstance(raw, dict):
            payload = raw
        elif isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    payload = parsed
            except (TypeError, ValueError):
                payload = {}

        if not str(payload.get("model_used") or "").strip():
            return False
        # 与盘中盯盘挂载共用同一口径（src/core/signal_semantics.py）
        if analysis_quality_issues(payload):
            return False

        advice = str(
            getattr(analysis, "operation_advice", "")
            or payload.get("operation_advice")
            or ""
        ).strip()
        return advice not in BacktestRepository._PLACEHOLDER_ADVICES

    def get_candidates(
        self,
        *,
        code: Optional[str],
        min_age_days: int,
        limit: int,
        eval_window_days: int,
        engine_version: str,
        force: bool,
    ) -> List[AnalysisHistory]:
        """Return AnalysisHistory rows eligible for backtest."""
        # 按日期而不是精确时刻截断：1 日窗口在次日同一时段运行时，昨天 16:35 的分析
        # 不应因为"还差几分钟满 24 小时"被漏掉。
        cutoff_dt = datetime.combine(
            date.today() - timedelta(days=max(0, int(min_age_days)) - 1),
            time.min,
        )

        with self.db.get_session() as session:
            conditions = [AnalysisHistory.created_at < cutoff_dt]
            if code:
                conditions.append(AnalysisHistory.code == code)

            query = select(AnalysisHistory).where(and_(*conditions))

            if not force:
                existing_ids = select(BacktestResult.analysis_history_id).where(
                    and_(
                        BacktestResult.eval_window_days == eval_window_days,
                        BacktestResult.engine_version == engine_version,
                        BacktestResult.eval_status.in_(["completed", "data_quality"]),
                    )
                )
                query = query.where(AnalysisHistory.id.not_in(existing_ids))

            # 稳定顺序 + 分页：被取代的旧分析、占位/降级记录永远不会结算，若先 LIMIT 再过滤，
            # 它们会一直占住批次名额，挡住更早的有效信号。这里按页读取，直到凑满 limit 条
            # 有效代表或读完（最多扫描 _CANDIDATE_SCAN_PAGES 页）。
            query = query.order_by(desc(AnalysisHistory.created_at), desc(AnalysisHistory.id))

        page_size = max(int(limit), 1)
        deduped: List[AnalysisHistory] = []
        seen: set = set()
        skipped_invalid = 0
        skipped_duplicate = 0
        for page in range(_CANDIDATE_SCAN_PAGES):
            with self.db.get_session() as session:
                rows = list(session.execute(query.offset(page * page_size).limit(page_size)).scalars().all())
            if not rows:
                break
            evaluable = [row for row in rows if self._is_evaluable(row)]
            skipped_invalid += len(rows) - len(evaluable)
            if not evaluable:
                continue
            # 同一天同一只股票可能被手动/定时重复分析多次，结论和收益完全相同。
            # 全部计入会让某一天在统计里被重复加权（还可能是同一天里矛盾的结论）。
            # 先在"全部可评估分析"（含已回测完的）里为每个信号选出最新一条，再排除已完成项：
            # 只在本批未完成记录里去重时，上次被去重掉的旧分析会在下一轮变成候选，重复计数。
            latest_by_key, peers_by_key = self._signal_representatives(evaluable, cutoff_dt)
            for row in evaluable:
                key = self._signal_key(row)
                representative = latest_by_key.get(key)
                if (representative is not None and representative.id != row.id) or key in seen:
                    skipped_duplicate += 1
                    continue
                seen.add(key)
                row.superseded_analysis_ids = [
                    peer_id for peer_id in peers_by_key.get(key, []) if peer_id != row.id
                ]
                deduped.append(row)
                if len(deduped) >= int(limit):
                    break
            if len(deduped) >= int(limit) or len(rows) < page_size:
                break

        if skipped_invalid:
            logger.info(
                "回测跳过 %s 条占位/降级分析记录（无 model_used、解析失败或待补充）",
                skipped_invalid,
            )
        if skipped_duplicate:
            logger.info("回测跳过 %s 条同一信号日的重复分析", skipped_duplicate)
        return deduped

    def _signal_key(self, row: AnalysisHistory) -> Tuple[Any, Any, bool]:
        snap_raw = getattr(row, "context_snapshot", None)
        signal_day = self.parse_analysis_date_from_snapshot(snap_raw) or (
            row.created_at.date() if getattr(row, "created_at", None) else None
        )
        return (getattr(row, "code", None), signal_day, self.is_premarket_analysis(snap_raw))

    def _signal_representatives(
        self,
        evaluable: List[AnalysisHistory],
        cutoff_dt: datetime,
    ) -> Tuple[Dict[Any, AnalysisHistory], Dict[Any, List[int]]]:
        """Latest evaluable analysis per (code, signal day, session) among all eligible rows.

        Looks at already-evaluated peers too, so the chosen representative does
        not depend on which rows a previous run happened to complete.
        """
        codes = sorted({row.code for row in evaluable if getattr(row, "code", None)})
        created = [row.created_at for row in evaluable if getattr(row, "created_at", None)]
        if not codes or not created:
            return {}, {}
        # 信号日可能与服务器本地 created_at 相差一天（跨时区），多取几天的同股分析
        window_start = min(created) - timedelta(days=3)
        with self.db.get_session() as session:
            peers = session.execute(
                select(AnalysisHistory)
                .where(
                    and_(
                        AnalysisHistory.code.in_(codes),
                        AnalysisHistory.created_at >= window_start,
                        AnalysisHistory.created_at < cutoff_dt,
                    )
                )
                .order_by(desc(AnalysisHistory.created_at), desc(AnalysisHistory.id))
            ).scalars().all()

        latest_by_key: Dict[Any, AnalysisHistory] = {}
        peers_by_key: Dict[Any, List[int]] = {}
        for peer in peers:
            if not self._is_evaluable(peer):
                continue
            key = self._signal_key(peer)
            latest_by_key.setdefault(key, peer)
            peers_by_key.setdefault(key, []).append(peer.id)
        return latest_by_key, peers_by_key

    def delete_results_for_analyses(
        self,
        analysis_ids: List[int],
        *,
        eval_window_days: int,
        engine_version: str,
    ) -> int:
        """Remove results of analyses superseded by a newer same-signal analysis."""
        if not analysis_ids:
            return 0
        with self.db.get_session() as session:
            result = session.execute(
                delete(BacktestResult).where(
                    and_(
                        BacktestResult.analysis_history_id.in_(list(analysis_ids)),
                        BacktestResult.eval_window_days == int(eval_window_days),
                        BacktestResult.engine_version == engine_version,
                    )
                )
            )
            session.commit()
            return int(result.rowcount or 0)

    def save_result(self, result: BacktestResult) -> None:
        with self.db.get_session() as session:
            session.add(result)
            session.commit()

    def save_results_batch(self, results: List[BacktestResult], *, replace_existing: bool = False) -> int:
        if not results:
            return 0

        with self.db.get_session() as session:
            try:
                analysis_ids = sorted({r.analysis_history_id for r in results if r.analysis_history_id is not None})
                key_pairs = sorted({(r.eval_window_days, r.engine_version) for r in results})

                if replace_existing:
                    if analysis_ids and key_pairs:
                        for window_days, engine_version in key_pairs:
                            session.execute(
                                delete(BacktestResult).where(
                                    and_(
                                        BacktestResult.analysis_history_id.in_(analysis_ids),
                                        BacktestResult.eval_window_days == window_days,
                                        BacktestResult.engine_version == engine_version,
                                    )
                                )
                            )
                elif analysis_ids and key_pairs:
                    # Retried rows (insufficient_data/error) are written again on the
                    # same unique key, so clear the stale non-completed rows first.
                    for window_days, engine_version in key_pairs:
                        session.execute(
                            delete(BacktestResult).where(
                                and_(
                                    BacktestResult.analysis_history_id.in_(analysis_ids),
                                    BacktestResult.eval_window_days == window_days,
                                    BacktestResult.engine_version == engine_version,
                                    BacktestResult.eval_status != "completed",
                                )
                            )
                        )

                session.add_all(results)
                session.commit()
                return len(results)
            except Exception as exc:
                session.rollback()
                logger.error(f"批量保存回测结果失败: {exc}")
                raise

    def get_results_paginated(
        self,
        *,
        code: Optional[str],
        eval_window_days: Optional[int] = None,
        days: Optional[int],
        offset: int,
        limit: int,
        engine_version: Optional[str] = None,
    ) -> Tuple[List[BacktestResult], int]:
        with self.db.get_session() as session:
            conditions = []
            if code:
                conditions.append(BacktestResult.code == code)
            if engine_version:
                conditions.append(BacktestResult.engine_version == engine_version)
            if eval_window_days is not None:
                conditions.append(BacktestResult.eval_window_days == eval_window_days)
            if days:
                cutoff = datetime.now() - timedelta(days=int(days))
                conditions.append(BacktestResult.evaluated_at >= cutoff)

            where_clause = and_(*conditions) if conditions else True

            total = session.execute(select(func.count(BacktestResult.id)).where(where_clause)).scalar() or 0
            rows = session.execute(
                select(BacktestResult)
                .where(where_clause)
                .order_by(desc(BacktestResult.evaluated_at))
                .offset(offset)
                .limit(limit)
            ).scalars().all()
            return list(rows), int(total)

    def upsert_summary(self, summary: BacktestSummary) -> None:
        """Insert or replace summary row by unique key."""
        with self.db.get_session() as session:
            existing = session.execute(
                select(BacktestSummary)
                .where(
                    and_(
                        BacktestSummary.scope == summary.scope,
                        BacktestSummary.code == summary.code,
                        BacktestSummary.eval_window_days == summary.eval_window_days,
                        BacktestSummary.engine_version == summary.engine_version,
                    )
                )
                .limit(1)
            ).scalar_one_or_none()

            if existing:
                for attr in (
                    "computed_at",
                    "total_evaluations",
                    "completed_count",
                    "insufficient_count",
                    "long_count",
                    "cash_count",
                    "win_count",
                    "loss_count",
                    "neutral_count",
                    "direction_accuracy_pct",
                    "raw_direction_accuracy_pct",
                    "calibration_lift_pct",
                    "calibration_sample_count",
                    "win_rate_pct",
                    "neutral_rate_pct",
                    "avg_stock_return_pct",
                    "avg_simulated_return_pct",
                    # 以下字段此前漏在更新列表外：汇总首次写入后基准/超额/路径指标不再刷新
                    "avg_simulated_return_pct_gross",
                    "avg_mfe_pct",
                    "avg_mae_pct",
                    "avg_benchmark_return_pct",
                    "avg_excess_return_pct",
                    "excess_win_rate_pct",
                    "stop_loss_trigger_rate",
                    "take_profit_trigger_rate",
                    "ambiguous_rate",
                    "avg_days_to_first_hit",
                    "advice_breakdown_json",
                    "diagnostics_json",
                ):
                    setattr(existing, attr, getattr(summary, attr))
                session.commit()
                return

            session.add(summary)
            session.commit()

    def get_summary(
        self,
        *,
        scope: str,
        code: Optional[str],
        eval_window_days: Optional[int] = None,
        engine_version: str,
    ) -> Optional[BacktestSummary]:
        with self.db.get_session() as session:
            conditions = [
                BacktestSummary.scope == scope,
                BacktestSummary.code == code,
                BacktestSummary.engine_version == engine_version,
            ]
            if eval_window_days is not None:
                conditions.append(BacktestSummary.eval_window_days == eval_window_days)

            row = session.execute(
                select(BacktestSummary)
                .where(and_(*conditions))
                .order_by(desc(BacktestSummary.computed_at))
                .limit(1)
            ).scalar_one_or_none()
            return row

    @staticmethod
    def parse_analysis_date_from_snapshot(context_snapshot: Optional[str]) -> Optional[date]:
        if not context_snapshot:
            return None

        try:
            payload = json.loads(context_snapshot)
        except (TypeError, json.JSONDecodeError):
            return None

        if not isinstance(payload, dict):
            return None

        enhanced = payload.get("enhanced_context")
        if isinstance(enhanced, dict):
            date_str = enhanced.get("analysis_date") or enhanced.get("date")
        else:
            date_str = None
        if not date_str:
            # Agent 链路保存的是 initial_context，没有 enhanced_context，
            # 但会显式带上 analysis_date；缺少它就只能退回到 created_at，
            # 而 created_at 是服务器本地时间，跨时区时会错一天。
            date_str = payload.get("analysis_date") or payload.get("date")
        if not date_str:
            return None

        try:
            return datetime.strptime(str(date_str)[:10], "%Y-%m-%d").date()
        except (TypeError, ValueError):
            return None

    @staticmethod
    def is_premarket_analysis(context_snapshot: Optional[str]) -> bool:
        """Return True if the analysis was produced before that trading day's regular session opened."""
        if not context_snapshot:
            return False
        try:
            payload = json.loads(context_snapshot)
        except (TypeError, json.JSONDecodeError):
            return False
        if not isinstance(payload, dict):
            return False

        enhanced = payload.get("enhanced_context") if isinstance(payload.get("enhanced_context"), dict) else {}
        if enhanced.get("before_regular_open") is True or payload.get("before_regular_open") is True:
            return True
        if enhanced.get("before_regular_open") is False or payload.get("before_regular_open") is False:
            return False

        sess = str(enhanced.get("market_session") or payload.get("market_session") or "").strip().lower()
        if sess == "pre_market":
            return True
        if sess in {"trading", "post_market"}:
            return False

        label = str(enhanced.get("session_label") or payload.get("session_label") or "")
        return ("盘前" in label) or ("尚未开盘" in label)

    @staticmethod
    def parse_signal_reference_price(
        context_snapshot: Optional[str],
        raw_result: Optional[Any] = None,
    ) -> Optional[float]:
        """Extract the live pre-market / signal-time price anchor when stop/target were set."""
        candidates: List[Any] = []
        if isinstance(raw_result, dict):
            candidates.append(raw_result.get("current_price"))
        elif isinstance(raw_result, str) and raw_result.strip():
            try:
                parsed_raw = json.loads(raw_result)
                if isinstance(parsed_raw, dict):
                    candidates.append(parsed_raw.get("current_price"))
            except (TypeError, ValueError):
                pass

        if context_snapshot:
            try:
                payload = json.loads(context_snapshot)
                if isinstance(payload, dict):
                    enhanced = payload.get("enhanced_context") if isinstance(payload.get("enhanced_context"), dict) else {}
                    ext = enhanced.get("extended_session") or payload.get("extended_session") or {}
                    if isinstance(ext, dict):
                        candidates.extend([ext.get("premarket_price"), ext.get("effective_price")])
                    rt = enhanced.get("realtime") or payload.get("realtime_quote") or payload.get("realtime_quote_raw") or {}
                    if isinstance(rt, dict):
                        candidates.append(rt.get("price"))
            except (TypeError, ValueError):
                pass

        for val in candidates:
            if val is None or isinstance(val, bool):
                continue
            try:
                num = float(val)
                if num > 0 and num == num and num not in (float("inf"), float("-inf")):
                    return num
            except (TypeError, ValueError):
                continue
        return None

    @staticmethod
    def parse_postmarket_reference_price(
        context_snapshot: Optional[str],
    ) -> Optional[float]:
        """Return live post-market price if the analysis ran during US post-market with an after-hours quote."""
        if not context_snapshot:
            return None
        try:
            payload = json.loads(context_snapshot)
        except (TypeError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict):
            return None
        enhanced = payload.get("enhanced_context") if isinstance(payload.get("enhanced_context"), dict) else {}
        sess = str(enhanced.get("market_session") or payload.get("market_session") or "").strip().lower()
        if sess != "post_market":
            return None
        ext = enhanced.get("extended_session") or payload.get("extended_session")
        if not isinstance(ext, dict) or not ext.get("has_postmarket"):
            return None
        for val in (ext.get("postmarket_price"), ext.get("effective_price")):
            if val is None or isinstance(val, bool):
                continue
            try:
                num = float(val)
                if num > 0 and num == num and num not in (float("inf"), float("-inf")):
                    return num
            except (TypeError, ValueError):
                continue
        return None
