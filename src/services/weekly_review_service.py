# -*- coding: utf-8 -*-
"""WeeklyReviewService — Saturday automatic & on-demand Telegram weekly trading review.

Summarizes:
1. Active open positions, average cost, current price & unrealized PnL, active
   trailing-stop / hard-stop floors, and sector concentration exposure.
2. Past 7 days' executed buy / sell trades recorded via Telegram or Web UI.
3. Past 14 days' completed AI backtest direction accuracy, win rate, and excess
   return versus benchmark (`SPY`).
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from threading import RLock
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from src.config import get_config
from src.core.us_market_intelligence import classify_us_sector
from src.notification_sender.telegram_sender import (
    escape_telegram_markdown_v1,
    sanitize_telegram_code_span,
)
from src.services.intraday_sentinel_service import IntradaySentinelService, get_intraday_sentinel
from src.services.position_tracker_service import PositionTrackerService, get_position_tracker
from src.storage import BacktestResult, DatabaseManager, get_db

logger = logging.getLogger(__name__)

_NY_TZ = ZoneInfo("America/New_York")
_WEEKLY_LOCK = RLock()
DEFAULT_WEEKLY_STATE_PATH = os.path.join("data", ".weekly_review_state.json")


class WeeklyReviewService:
    """Generates & dispatches weekly trading + AI signal performance reviews."""

    def __init__(
        self,
        *,
        state_path: Optional[str] = None,
        position_tracker: Optional[PositionTrackerService] = None,
        sentinel: Optional[IntradaySentinelService] = None,
        db_manager: Optional[DatabaseManager] = None,
        notifier: Optional[Any] = None,
    ) -> None:
        self._state_path = Path(
            state_path or os.getenv("WEEKLY_REVIEW_STATE_PATH") or DEFAULT_WEEKLY_STATE_PATH
        )
        self._tracker = position_tracker
        self._sentinel = sentinel
        self._db = db_manager
        self._notifier = notifier

    @property
    def tracker(self) -> PositionTrackerService:
        if self._tracker is None:
            self._tracker = get_position_tracker()
        return self._tracker

    @property
    def sentinel(self) -> IntradaySentinelService:
        if self._sentinel is None:
            self._sentinel = get_intraday_sentinel()
        return self._sentinel

    @property
    def db(self) -> DatabaseManager:
        if self._db is None:
            self._db = get_db()
        return self._db

    @property
    def notifier(self) -> Any:
        if self._notifier is None:
            from src.notification import NotificationService

            self._notifier = NotificationService()
        return self._notifier

    def _load_state(self) -> Dict[str, Any]:
        try:
            if self._state_path.exists():
                raw = json.loads(self._state_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return raw
        except Exception:
            pass
        return {}

    def _save_state(self, state: Dict[str, Any]) -> None:
        tmp_path: Optional[Path] = None
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self._state_path.with_name(
                f".{self._state_path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
            )
            tmp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp_path, self._state_path)
        except Exception as exc:
            logger.debug("[WeeklyReview] Save state failed: %s", exc)
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except Exception:
                    pass

    def _lookup_latest_close(self, symbol: str) -> Optional[float]:
        try:
            today = datetime.now(_NY_TZ).date()
            bars = self.db.get_data_range(symbol, today - timedelta(days=14), today + timedelta(days=1))
            if bars:
                val = getattr(bars[-1], "close", None)
                if val and float(val) > 0:
                    return float(val)
        except Exception:
            pass
        return None

    def build_weekly_report(self, as_of_date: Optional[date] = None) -> str:
        """Render a concise, Telegram-safe Markdown v1 weekly review."""
        today = as_of_date or datetime.now(_NY_TZ).date()
        week_start = today - timedelta(days=7)

        lines: List[str] = [
            f"📈 *【每周实盘与AI信号复盘周报】*（截至 {today.isoformat()}）",
        ]

        # 1. Open Holdings & Sector Exposure
        positions = self.tracker.list_positions()
        if not positions:
            lines.append("\n1️⃣ *当前持仓总览*：空仓待机（无隔夜敞口风险）")
        else:
            lines.append(f"\n1️⃣ *当前持仓与防守线（共 {len(positions)} 只）*")
            sector_counts: Counter = Counter()
            for sym, pos in sorted(positions.items()):
                qty = float(pos["quantity"])
                cost = float(pos["avg_cost"])
                ccy = str(pos.get("currency") or "USD").upper()
                ccy_sym = {"USD": "$", "HKD": "HK$", "CNY": "¥"}.get(ccy, "$")
                last_p = self._lookup_latest_close(sym)
                pnl_txt = ""
                if last_p and cost > 0:
                    pnl_pct = (last_p - cost) / cost * 100.0
                    pnl_txt = f"｜最新 {ccy_sym}{last_p:.2f} (*{pnl_pct:+.2f}%*)"
                watch = self.sentinel.get_watch_for_symbol(sym)
                stop_p = watch.get("hard_stop")
                stop_txt = f"{ccy_sym}{float(stop_p):.2f}" if stop_p else "盘前自动生成"
                if (pos.get("market") or "us") == "us":
                    sec_id, sec_label = classify_us_sector(sym)
                    if sec_id != "general_us_equity":
                        sector_counts[sec_label] += 1
                lines.append(
                    f"• `{sanitize_telegram_code_span(sym)}`：{qty:g}股｜成本 {ccy_sym}{cost:.2f}{pnl_txt}｜防守线 `{stop_txt}`"
                )
            crowded = [f"{sec}({cnt}只)" for sec, cnt in sector_counts.items() if cnt >= 3]
            if crowded:
                lines.append(f"⚠️ *板块集中度提醒*：{', '.join(crowded)} 持仓高度相关，下周注意分批控仓。")

        # 2. Past 7 Days Executed Trades
        buy_count = 0
        sell_count = 0
        traded_syms: List[str] = []
        try:
            accounts = self.tracker.portfolio.repo.list_accounts(include_inactive=False)
            for acc in accounts:
                trades = self.tracker.portfolio.repo.list_trades(
                    acc.id,
                    as_of=today + timedelta(days=1),
                )
                for tr in trades:
                    if tr.trade_date and tr.trade_date >= week_start:
                        if (tr.side or "").lower() == "buy":
                            buy_count += 1
                        elif (tr.side or "").lower() == "sell":
                            sell_count += 1
                        if tr.symbol and tr.symbol not in traded_syms:
                            traded_syms.append(tr.symbol)
        except Exception as exc:
            logger.debug("[WeeklyReview] Trade history summary skipped: %s", exc)

        if buy_count == 0 and sell_count == 0:
            lines.append("\n2️⃣ *近7日交易动作*：本周无新增买卖记录（保持耐心，不见兔子不撒鹰）")
        else:
            syms_txt = ", ".join(sanitize_telegram_code_span(s) for s in traded_syms[:8])
            lines.append(
                f"\n2️⃣ *近7日交易动作*：共记录买入 *{buy_count}* 笔、卖出/减仓 *{sell_count}* 笔（涉及 `{syms_txt}`）"
            )

        # 3. Recent AI Signal Backtest Scoreboard (deduplicated to 1 window per analysis_history_id)
        bt_line = "\n3️⃣ *AI信号近期回测成绩单*：新策略样本积累中（满 1/5/10 个交易日后自动出胜率）"
        try:
            from src.core.backtest_engine import BacktestEngine
            from src.services.backtest_service import BacktestService

            cfg_now = get_config()
            cutoff_dt = today - timedelta(days=21)
            pref_window = int(getattr(cfg_now, "backtest_eval_window_days", 10) or 10)
            entry_mode = BacktestEngine._normalize_entry_mode(
                getattr(cfg_now, "backtest_entry_mode", "next_open")
            )
            eff_ver = BacktestService._effective_engine_version(
                str(getattr(cfg_now, "backtest_engine_version", "v1")),
                entry_mode,
            )
            with self.db.get_session() as session:
                all_rows = (
                    session.query(BacktestResult)
                    .filter(
                        BacktestResult.eval_status == "completed",
                        BacktestResult.engine_version == eff_ver,
                        BacktestResult.analysis_date >= cutoff_dt,
                    )
                    .all()
                )
                by_hist: Dict[Any, Any] = {}
                for r in all_rows:
                    key = r.analysis_history_id or r.id
                    prev = by_hist.get(key)
                    if prev is None:
                        by_hist[key] = r
                    elif r.eval_window_days == pref_window and prev.eval_window_days != pref_window:
                        by_hist[key] = r
                    elif prev.eval_window_days != pref_window and (r.eval_window_days or 0) > (prev.eval_window_days or 0):
                        by_hist[key] = r
                rows = list(by_hist.values())
                if rows:
                    total = len(rows)
                    dir_scored = [r for r in rows if r.direction_correct is not None]
                    dir_hits = sum(1 for r in dir_scored if r.direction_correct is True)
                    dir_acc = round(dir_hits / len(dir_scored) * 100.0, 1) if dir_scored else None
                    long_rows = [r for r in rows if (r.position_recommendation or "") == "long" and r.simulated_return_pct is not None]
                    excess_vals = [float(r.excess_return_pct) for r in rows if r.excess_return_pct is not None]
                    avg_excess = round(sum(excess_vals) / len(excess_vals), 2) if excess_vals else None
                    dir_txt = f"方向准确率：*{dir_acc}%*" if dir_acc is not None else "方向待结算"
                    long_txt = ""
                    if long_rows:
                        wins = sum(1 for r in long_rows if float(r.simulated_return_pct or 0.0) > 0)
                        win_rate = round(wins / len(long_rows) * 100.0, 1)
                        long_txt = f"｜做多胜率 *{win_rate}%*（{wins}/{len(long_rows)}）"
                    ex_txt = f"｜平均跑赢基准 *{avg_excess:+.2f}%*" if avg_excess is not None else ""
                    bt_line = (
                        f"\n3️⃣ *近期AI信号回测（近3周已结算 {total} 笔独立信号）*：\n"
                        f"• {dir_txt}{long_txt}{ex_txt}"
                    )
        except Exception as exc:
            logger.debug("[WeeklyReview] Backtest summary skipped: %s", exc)
        lines.append(bt_line)

        lines.append(
            "\n💡 *下周纪律锦囊*：盘前 `08:45 ET` 看新催化与 VWAP 剧本，开盘前 10 分钟不追单，买完必点按钮挂好阶梯移动止损！"
        )
        return "\n".join(lines)

    def run_scheduled_check(self, now_et: Optional[datetime] = None) -> bool:
        """Auto-send once every Saturday morning (>= 09:00 ET). Returns True if sent."""
        current = now_et or datetime.now(_NY_TZ)
        if current.tzinfo is None:
            current = current.replace(tzinfo=_NY_TZ)
        else:
            current = current.astimezone(_NY_TZ)

        if current.weekday() != 5 or current.hour < 9:
            return False

        iso_year, iso_week, _ = current.isocalendar()
        week_key = f"{iso_year}-W{iso_week:02d}"

        with _WEEKLY_LOCK:
            state = self._load_state()
            if state.get("last_sent_week") == week_key:
                return False

            report = self.build_weekly_report(as_of_date=current.date())
            sent = False
            try:
                notifier = self.notifier
                kb = [[{"text": "📊 查看当前持仓 & 防守线", "callback_data": "pos:list"}]]
                if hasattr(notifier, "send_telegram_with_keyboard") and notifier._is_telegram_configured():
                    sent = bool(notifier.send_telegram_with_keyboard(report, kb))
                else:
                    sent = bool(notifier.send(report))
            except Exception as exc:
                logger.warning("[WeeklyReview] 自动发送周报失败: %s", exc)
                return False

            if sent:
                state["last_sent_week"] = week_key
                state["sent_at"] = current.isoformat()
                self._save_state(state)
            return sent


_WEEKLY_SINGLETON: Optional[WeeklyReviewService] = None


def get_weekly_review_service() -> WeeklyReviewService:
    global _WEEKLY_SINGLETON
    if _WEEKLY_SINGLETON is None:
        _WEEKLY_SINGLETON = WeeklyReviewService()
    return _WEEKLY_SINGLETON
