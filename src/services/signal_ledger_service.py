# -*- coding: utf-8 -*-
"""Record-only fact ledger for US intraday-sentinel alerts.

Every alert the sentinel builds is written to ``sentinel_alert_log`` *after* it has been
sent: the message text, the stop/target/sizing shown in it, and the watch plan in force
before that round's evaluation. Nothing here feeds back into any decision, and every
failure is swallowed so that recording can never block or alter an alert.
See docs/signal-ledger.md.
"""

from __future__ import annotations

import copy
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# Max cumulative seconds one sentinel sweep may spend writing ledger rows before it stops recording
ROUND_TIME_BUDGET_S = 10.0
_monotonic = time.monotonic  # module-level alias so tests can stub the clock without touching time.monotonic

# Which watch["level_origin"] key describes the entry level that triggered each entry alert
_ENTRY_LEVEL_ORIGIN_KEY = {"breakout_buy": "breakout_buy", "pullback_buy": "pullback"}


def ledger_enabled(config: Any = None) -> bool:
    try:
        if config is None:
            from src.config import get_config

            config = get_config()
        return bool(getattr(config, "signal_ledger_enabled", True))
    except Exception:
        return False


def snapshot(value: Any) -> Any:
    """Deep copy for the ledger; never raises."""
    if value is None:
        return None
    try:
        return copy.deepcopy(value)
    except Exception:
        return None


def annotate_events(
    events: List[Dict[str, Any]],
    *,
    trading_day: Optional[str],
    triggered_at: Optional[datetime],
    watch_before: Any = None,
    trail_before: Any = None,
    extra_details: Optional[Dict[str, Any]] = None,
) -> None:
    """Attach ledger-only fields to already-built events; never raises."""
    for ev in events or []:
        try:
            ev["ledger_trading_day"] = trading_day
            ev["ledger_triggered_at"] = triggered_at
            ev["ledger_watch_before"] = watch_before
            ev["ledger_trail_before"] = trail_before
            if extra_details:
                own = ev.get("details") if isinstance(ev.get("details"), dict) else {}
                ev["details"] = {**extra_details, **own}
        except Exception:  # pragma: no cover - defensive
            continue


def _dumps(value: Any) -> Optional[str]:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, default=str)


def _opt_bool(value: Any) -> Optional[bool]:
    return value if isinstance(value, bool) else None


def _opt_float(value: Any) -> Optional[float]:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _opt_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _clip(value: Any, limit: int) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text[:limit] if text else None


def _to_utc_naive(value: Any) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return datetime.now(timezone.utc).replace(tzinfo=None)


def build_row(event: Dict[str, Any]) -> Dict[str, Any]:
    """Map one sentinel event dict to SentinelAlertLog column values."""
    from data_provider.base import canonical_stock_code

    kind = str(event.get("kind") or "")
    watch = event.get("ledger_watch_before") if isinstance(event.get("ledger_watch_before"), dict) else None
    origin: Optional[str] = None
    if kind in _ENTRY_LEVEL_ORIGIN_KEY:
        level_origin = (watch or {}).get("level_origin")
        origin = "unknown"
        if isinstance(level_origin, dict):
            origin = str(level_origin.get(_ENTRY_LEVEL_ORIGIN_KEY[kind]) or "unknown")
    symbol = str(event.get("symbol") or "")
    details = event.get("details")
    dispatched = event.get("dispatched_at_ts")
    triggered = event.get("ledger_triggered_at")
    if isinstance(dispatched, (int, float)) and not isinstance(dispatched, bool) and isinstance(triggered, datetime):
        # 推送耗时：本轮哨兵时刻 -> 发送调用结束（含新闻检索与模型诊断的等待），供回测统计推送延迟
        trig_ts = triggered.timestamp() if triggered.tzinfo else triggered.replace(tzinfo=timezone.utc).timestamp()
        details = dict(details or {})
        details["dispatch_latency_s"] = round(max(0.0, float(dispatched) - trig_ts), 2)
    return {
        "triggered_at_utc": _to_utc_naive(event.get("ledger_triggered_at")),
        "trading_day": _clip(event.get("ledger_trading_day"), 10),
        "symbol": (canonical_stock_code(symbol) or symbol)[:32],
        "kind": kind[:32],
        "sub_kind": _clip(event.get("sub_kind"), 32),
        "price": _opt_float(event.get("price")),
        "message": str(event.get("message") or ""),
        "details_json": _dumps(details),
        "watch_before_json": _dumps(watch),
        "trail_before_json": _dumps(event.get("ledger_trail_before")),
        "trigger_level_origin": _clip(origin, 16),
        "source_query_id": _clip((watch or {}).get("source_query_id"), 64),
        "buttons_mode": _clip(event.get("buttons_mode"), 32),
        "sent_with_keyboard": _opt_bool(event.get("sent_with_keyboard")),
        "sent_broadcast": _opt_bool(event.get("sent_broadcast")),
        "event_id": _clip(event.get("event_id"), 16),
        "attempt": _opt_int(event.get("attempt")),
        "record_only": bool(event.get("record_only")),
    }


def record_sentinel_alerts(events: List[Dict[str, Any]], round_state: Optional[Dict[str, Any]] = None) -> int:
    """Write already-dispatched events. Returns rows written; never raises.

    ``round_state`` is shared across one sentinel sweep: after the first database error
    the rest of the sweep is skipped (logged) so a broken DB cannot slow every symbol.
    """
    try:
        if not events or not ledger_enabled():
            return 0
        state = round_state if isinstance(round_state, dict) else {}
        labels = [f"{ev.get('symbol')}:{ev.get('kind')}" for ev in events]
        if state.get("db_failed"):
            logger.warning(
                "[SignalLedger] 本轮已停止记录（%s），跳过 %d 条：%s",
                state.get("stop_reason") or "数据库写入失败",
                len(events),
                ", ".join(labels),
            )
            return 0

        rows: List[Dict[str, Any]] = []
        for ev, label in zip(events, labels):
            try:
                rows.append(build_row(ev))
            except Exception as exc:
                logger.warning("[SignalLedger] 跳过无法序列化的提醒 %s: %s", label, exc)
        if not rows:
            return 0

        started = _monotonic()
        try:
            from src.storage import DatabaseManager, SentinelAlertLog

            db = DatabaseManager.get_instance()

            def _worker(session) -> int:
                for row in rows:
                    session.add(SentinelAlertLog(**row))
                return len(rows)

            return int(db._run_write_transaction(_worker, operation_name="记录哨兵提醒", default=0) or 0)
        except Exception as exc:
            state["db_failed"] = True
            state["stop_reason"] = "数据库写入失败"
            logger.warning(
                "[SignalLedger] 写入失败，本轮后续提醒不再记录；本次跳过 %d 条：%s（%s）",
                len(rows),
                ", ".join(labels),
                exc,
            )
            return 0
        finally:
            # Bounded total cost per sweep: slow-but-successful writes (e.g. SQLite lock waits) must not keep
            # delaying every later symbol's alerts in the same round.
            state["elapsed_s"] = float(state.get("elapsed_s") or 0.0) + (_monotonic() - started)
            if state["elapsed_s"] > ROUND_TIME_BUDGET_S and not state.get("db_failed"):
                state["db_failed"] = True
                state["stop_reason"] = f"写入累计耗时超过 {ROUND_TIME_BUDGET_S:.0f}s"
                logger.warning(
                    "[SignalLedger] 本轮写入累计耗时 %.1fs 超过 %.0fs，本轮后续提醒不再记录",
                    state["elapsed_s"],
                    ROUND_TIME_BUDGET_S,
                )
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("[SignalLedger] 记录异常: %s", exc)
        return 0
