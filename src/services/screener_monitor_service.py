# -*- coding: utf-8 -*-
"""Post-selection monitor for screener picks.

The screener cannot predict a fraud or an overnight guidance cut.  What it can
do is watch every selected name after the fact and raise an alert when:

- price breaks the planned stop or reaches target 1
- earnings are within 3 days
- a new 8-K / secondary offering / 13D appears after the pick date
- the pick has been open for 30 days without resolution

Alerts are deduplicated per symbol/date and pushed through the normal
notification channels.  This runs inside the screener line only.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# 这些关闭原因代表计划真正结束；superseded 只是被同一计划的新流水取代
_TERMINAL_REASONS = ("stop_loss", "target_hit", "time_stop")
# 未送达的风险告警在这么多天内持续重试
_PENDING_ALERT_TTL_DAYS = 3
_ALERTS_PER_MESSAGE = 20


def _record_day(record: Dict[str, Any]) -> Optional[date]:
    try:
        return date.fromisoformat(str(record.get("screen_date"))[:10])
    except ValueError:
        return None


class ScreenerMonitorService:
    def __init__(
        self,
        learning_service: Any,
        filing_provider: Any = None,
        notify: bool = True,
        active_days: int = 30,
        min_alert_days: int = 2,
    ) -> None:
        self._learning = learning_service
        self._filing_provider = filing_provider
        self._notify = notify
        self._active_days = max(5, int(active_days))
        self._min_alert_days = max(1, int(min_alert_days))

    def check(self) -> Dict[str, Any]:
        records = self._learning._read_ledger()
        if not records:
            return {"status": "empty", "alerts": []}

        today = date.today()
        # The ledger holds one row per (screen_date, symbol), so a name picked on
        # several days has several open rows. Group them per symbol: the newest
        # row carries the plan in force, older rows are superseded, and the alert
        # state is shared so one plan alerts once instead of once per row.
        sent_by_symbol: Dict[str, Dict[str, Any]] = {}
        # 当前计划的全部入选日：未关闭的流水 + 被新流水取代(superseded)的旧流水，
        # 截止到该股上一次真正退出（止损/目标/时间止损）之后。旧流水在上一轮被标记 superseded，
        # 若只数未关闭流水，下一轮就只剩 1 天、跌破止损也不再告警。
        terminal_day_by_symbol: Dict[str, date] = {}
        for record in records:
            symbol = str(record.get("symbol") or "").upper()
            if symbol and isinstance(record.get("alerts_sent"), dict):
                sent_by_symbol.setdefault(symbol, {}).update(record["alerts_sent"])
            if symbol and record.get("closed") and record.get("closed_reason") in _TERMINAL_REASONS:
                day = _record_day(record)
                if day is not None and day > terminal_day_by_symbol.get(symbol, date.min):
                    terminal_day_by_symbol[symbol] = day
        plan_days_by_symbol: Dict[str, set] = {}
        for record in records:
            symbol = str(record.get("symbol") or "").upper()
            day = _record_day(record)
            if not symbol or day is None:
                continue
            if record.get("closed") and record.get("closed_reason") != "superseded":
                continue
            if day <= terminal_day_by_symbol.get(symbol, date.min):
                continue
            plan_days_by_symbol.setdefault(symbol, set()).add(day)

        groups: Dict[str, List[Tuple[date, Dict[str, Any]]]] = {}
        for record in records:
            if record.get("closed"):
                continue
            raw_day = record.get("screen_date")
            try:
                pick_day = date.fromisoformat(str(raw_day)[:10])
            except ValueError:
                continue
            if (today - pick_day).days > self._active_days:
                try:
                    from src.core.trading_calendar import count_trading_sessions

                    elapsed_sessions = count_trading_sessions(pick_day, today, "us")
                except Exception:
                    elapsed_sessions = (today - pick_day).days
                if elapsed_sessions > self._active_days:
                    record["closed"] = True
                    record["closed_reason"] = "time_stop"
                    continue
            symbol = str(record.get("symbol") or "").upper()
            if not symbol:
                continue
            groups.setdefault(symbol, []).append((pick_day, record))

        if not groups:
            delivery = self._deliver_pending(records, today)
            self._learning._write_ledger(records)
            return {"status": "ok", "alerts": [], **delivery}

        symbols = sorted(groups)
        history = self._learning._default_history(symbols) or {}
        alerts: List[Dict[str, Any]] = []

        for symbol in symbols:
            group = sorted(groups[symbol], key=lambda item: item[0])
            plan_days = plan_days_by_symbol.get(symbol) or {day for day, _ in group}
            first_pick_day = min(plan_days)
            record = group[-1][1]
            for _, older in group[:-1]:
                older["closed"] = True
                older["closed_reason"] = "superseded"
            record["alerts_sent"] = dict(sent_by_symbol.get(symbol) or {})
            # 监控资格随计划保存，直到真正退出
            record["plan_first_day"] = first_pick_day.isoformat()
            record["plan_runs"] = len(plan_days)

            # Day-one picks are still noisy; only alert once the name has
            # persisted for at least two runs. The ledger itself is the source:
            # record_picks() does not carry the pool's consecutive_days.
            persisted_runs = max(int(record.get("consecutive_days") or 0), len(plan_days))
            if persisted_runs < self._min_alert_days:
                continue
            rows = history.get(symbol) or []
            if not rows:
                continue
            latest = rows[-1]
            plan = record.get("plan") or {}

            def _number(key: str) -> Optional[float]:
                try:
                    return float(plan.get(key))
                except (TypeError, ValueError):
                    return None

            stop = _number("stop_loss")
            target = _number("target_1")
            sent = record.get("alerts_sent") or {}
            day_key = today.isoformat()

            def emit(kind: str, message: str) -> None:
                key = f"{kind}:{day_key}"
                if sent.get(key):
                    return
                # sent 只表示"今天已产生过该事件"；是否送达由 pending_alerts 单独跟踪
                sent[key] = day_key
                alert = {
                    "id": f"{symbol}:{key}",
                    "symbol": symbol,
                    "name": record.get("name"),
                    "kind": kind,
                    "message": message,
                    "date": day_key,
                }
                alerts.append(alert)
                if self._notify:
                    record.setdefault("pending_alerts", []).append(dict(alert))

            if stop is not None and latest.close <= stop:
                emit("stop_breach", f"现价 {latest.close:.2f} 跌破止损 {stop:.2f}")
                record["closed"] = True
                record["closed_reason"] = "stop_loss"
            elif target is not None and latest.close >= target:
                emit("target_hit", f"现价 {latest.close:.2f} 触及目标1 {target:.2f}")
                record["closed"] = True
                record["closed_reason"] = "target_hit"

            earnings_date = record.get("earnings_date")
            if earnings_date:
                try:
                    earnings_day = date.fromisoformat(str(earnings_date)[:10])
                    days = (earnings_day - today).days
                    if 0 <= days <= 3:
                        emit("earnings_soon", f"距财报 {days} 天，注意事件风险")
                except ValueError:
                    pass

            if self._filing_provider is not None:
                try:
                    response = self._filing_provider.get_recent_filings(symbol, limit=10) or {}
                    items = response.get("items") or []
                except Exception:
                    items = []
                for item in items:
                    form = str(item.get("form") or "").upper()
                    filed = str(item.get("filed") or "")[:10]
                    try:
                        filed_day = date.fromisoformat(filed)
                    except ValueError:
                        continue
                    # Filings are "new" relative to this symbol's own first open pick,
                    # not whatever pick_day the previous loop left behind.
                    if filed_day < first_pick_day:
                        continue
                    if form in ("424B5", "424B3"):
                        emit("dilution", f"{form} {filed} 新增发行/增发")
                    elif form == "8-K":
                        emit("material_event", f"8-K {filed} 重大事项")
                    elif form in ("SC 13D", "SC 13D/A"):
                        emit("activist_stake", f"{form} {filed} activist/并购披露")

            record["alerts_sent"] = sent

        self._write_alerts(alerts)
        delivery = self._deliver_pending(records, today)
        self._learning._write_ledger(records)
        return {"status": "ok", "alerts": alerts, **delivery}

    def _deliver_pending(self, records: List[Dict[str, Any]], today: date) -> Dict[str, Any]:
        """Send every undelivered alert (this run's and earlier failures); keep the rest queued.

        Plan closure (stop/target) and message delivery are tracked separately: a
        closed plan keeps its pending risk alert until a channel accepts it or it
        expires after ``_PENDING_ALERT_TTL_DAYS``.
        """
        if not self._notify:
            return {"delivered": 0, "undelivered": 0}
        outbox: List[Dict[str, Any]] = []
        seen_ids: set = set()
        for record in records:
            pending = record.get("pending_alerts")
            if not isinstance(pending, list) or not pending:
                continue
            fresh: List[Dict[str, Any]] = []
            for alert in pending:
                try:
                    alert_day = date.fromisoformat(str(alert.get("date"))[:10])
                except ValueError:
                    alert_day = today
                if (today - alert_day).days > _PENDING_ALERT_TTL_DAYS:
                    logger.warning("[选股监控] 告警多次发送失败已过期，放弃: %s", alert.get("id"))
                    continue
                fresh.append(alert)
                if alert.get("id") not in seen_ids:
                    seen_ids.add(alert.get("id"))
                    outbox.append(alert)
            record["pending_alerts"] = fresh
        if not outbox:
            return {"delivered": 0, "undelivered": 0}

        delivered_ids = self._send(outbox)
        for record in records:
            pending = record.get("pending_alerts")
            if isinstance(pending, list):
                remaining = [alert for alert in pending if alert.get("id") not in delivered_ids]
                if remaining:
                    record["pending_alerts"] = remaining
                else:
                    record.pop("pending_alerts", None)
        undelivered = len(outbox) - len(delivered_ids & seen_ids)
        if undelivered:
            logger.warning("[选股监控] %s 条告警未送达，下一轮重试", undelivered)
        return {"delivered": len(outbox) - undelivered, "undelivered": undelivered}

    @staticmethod
    def _write_alerts(alerts: List[Dict[str, Any]]) -> None:
        try:
            path = Path(__file__).resolve().parents[2] / "data" / "screener_alerts.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    {
                        "generated_at": datetime.now().isoformat(timespec="seconds"),
                        "alerts": alerts,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.debug("[选股监控] 告警写入失败: %s", exc)

    @staticmethod
    def _send(alerts: List[Dict[str, Any]]) -> set:
        """Send all alerts in chunks; return the ids of alerts a channel accepted."""
        delivered: set = set()
        try:
            from src.notification import NotificationService

            notifier = NotificationService()
        except Exception as exc:
            logger.warning("[选股监控] 通知服务不可用: %s", exc)
            return delivered
        total = len(alerts)
        for start in range(0, total, _ALERTS_PER_MESSAGE):
            chunk = alerts[start:start + _ALERTS_PER_MESSAGE]
            title = "## 🚨 股池风险告警（选后监控，不是新选股）"
            if total > _ALERTS_PER_MESSAGE:
                title += f"（{start // _ALERTS_PER_MESSAGE + 1}/{-(-total // _ALERTS_PER_MESSAGE)}）"
            lines = [title, ""]
            for item in chunk:
                name = str(item.get("name") or "").strip()
                if not re.search(r"[\u4e00-\u9fff]", name):
                    name = ""
                suffix = f" {name}" if name else ""
                retry_note = "（补发）" if str(item.get("date") or "") < date.today().isoformat() else ""
                lines.append(
                    f"- **{item.get('symbol')}**{suffix}：{item.get('message')}{retry_note}"
                )
            try:
                accepted = bool(notifier.send("\n".join(lines)))
            except Exception as exc:
                logger.warning("[选股监控] 告警推送失败: %s", exc)
                accepted = False
            if accepted:
                delivered.update(item.get("id") for item in chunk)
        return delivered
