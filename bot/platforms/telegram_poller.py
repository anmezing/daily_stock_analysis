# -*- coding: utf-8 -*-
"""TelegramBotPoller — two-way Telegram Bot assistant for live trade/position sync,
watchlist management, and on-demand stock diagnosis.

Uses the existing ``TELEGRAM_BOT_TOKEN`` and ``TELEGRAM_CHAT_ID`` from ``.env`` via
``getUpdates`` long-polling (no public webhook domain or SSL certificate required).

Safety & Multi-Container Guarantees:
1. Strict Chat-ID whitelist: only messages / button clicks from ``TELEGRAM_CHAT_ID``
   (or ``BOT_ADMIN_USERS``) are processed; unauthorized senders are ignored.
2. Single-poller lease + HTTP 409 backoff: uses a heartbeat lease file in ``data/``
   and automatic 60-second backoff on HTTP 409 so split-container deployments
   (``stock-server`` + ``stock-analyzer``) never fight over ``getUpdates``.
3. Instant Closed-Loop Sync: recording a buy/sell/clear immediately updates
   ``PositionTrackerService`` (PostgreSQL / SQLite) AND ``IntradaySentinelService``
   so intraday stop-loss / take-profit monitoring switches in the same second.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import requests

from data_provider.base import canonical_stock_code
from src.config import Config, get_config
from src.core.config_manager import ConfigManager
from src.core.trading_calendar import get_market_for_stock
from src.notification_sender.telegram_sender import (
    TelegramSender,
    escape_telegram_markdown_v1,
    sanitize_telegram_code_span,
)
from src.services.intraday_sentinel_service import IntradaySentinelService, get_intraday_sentinel
from src.services.portfolio_service import PortfolioConflictError
from src.services.position_tracker_service import PositionTrackerService, get_position_tracker

logger = logging.getLogger(__name__)

DEFAULT_LEASE_PATH = os.path.join("data", ".telegram_poller_lease.json")
LEASE_TTL_SECONDS = 55.0
PENDING_INPUT_TTL_SECONDS = 300.0


class TelegramBotPoller:
    """Background Telegram getUpdates poller with trade/position/watchlist handlers."""

    def __init__(
        self,
        config: Optional[Config] = None,
        position_tracker: Optional[PositionTrackerService] = None,
        sentinel: Optional[IntradaySentinelService] = None,
        lease_path: Optional[str] = None,
        config_manager: Optional[ConfigManager] = None,
        analyze_runner: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._config = config or get_config()
        self._tracker = position_tracker
        self._sentinel = sentinel
        self._config_manager = config_manager
        self._analyze_runner = analyze_runner
        self._lease_path = Path(
            lease_path or os.getenv("TELEGRAM_POLLER_LEASE_PATH") or DEFAULT_LEASE_PATH
        )
        self._owner_id = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._offset: int = 0
        # chat_id -> (mode, symbol, created_ts)
        self._pending_inputs: Dict[str, Tuple[str, str, float]] = {}
        # chat_id -> alert event id of a pending custom-price buy (binds the fill to that alert's plan)
        self._pending_event_ids: Dict[str, str] = {}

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
    def config_manager(self) -> ConfigManager:
        if self._config_manager is None:
            self._config_manager = ConfigManager()
        return self._config_manager

    # ------------------------------------------------------------------
    # Authorization & Single-Owner Lease
    # ------------------------------------------------------------------

    def _authorized_chat_ids(self) -> Set[str]:
        cfg = get_config()
        allowed: Set[str] = set()
        primary = str(getattr(cfg, "telegram_chat_id", "") or "").strip()
        if primary:
            allowed.add(primary)
        for admin in (getattr(cfg, "bot_admin_users", None) or []):
            cleaned = str(admin or "").strip()
            if cleaned:
                allowed.add(cleaned)
        return allowed

    def is_authorized(self, chat_id: Any, user_id: Any = None) -> bool:
        allowed = self._authorized_chat_ids()
        if not allowed:
            return False
        cid = str(chat_id or "").strip()
        uid = str(user_id or "").strip()
        return bool((cid and cid in allowed) or (uid and uid in allowed))

    def acquire_or_renew_lease(self, now_ts: Optional[float] = None) -> bool:
        """Acquire or renew single-poller lease so two containers never clash."""
        now = now_ts if now_ts is not None else time.time()
        tmp_path: Optional[Path] = None
        try:
            if self._lease_path.exists():
                raw = json.loads(self._lease_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    holder = str(raw.get("owner_id") or "")
                    expires_at = float(raw.get("expires_at") or 0.0)
                    if holder and holder != self._owner_id and expires_at > now:
                        return False
            self._lease_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "owner_id": self._owner_id,
                "pid": os.getpid(),
                "expires_at": now + LEASE_TTL_SECONDS,
            }
            tmp_path = self._lease_path.with_name(
                f".{self._lease_path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
            )
            tmp_path.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp_path, self._lease_path)
            return True
        except Exception as exc:
            logger.debug("[TelegramPoller] Lease acquire contention/error: %s", exc)
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except Exception:
                    pass
            return False

    def release_lease(self) -> None:
        try:
            if self._lease_path.exists():
                raw = json.loads(self._lease_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and raw.get("owner_id") == self._owner_id:
                    self._lease_path.unlink(missing_ok=True)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start_background(self) -> bool:
        cfg = get_config()
        token = str(getattr(cfg, "telegram_bot_token", "") or "").strip()
        chat_id = str(getattr(cfg, "telegram_chat_id", "") or "").strip()
        if not token or not chat_id:
            return False
        if self._thread and self._thread.is_alive():
            return True

        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._poll_loop,
            name="telegram-bot-poller",
            daemon=True,
        )
        self._thread.start()
        logger.info("[TelegramPoller] 已启动 Telegram 双向持仓与盯盘交互监听 (owner=%s)", self._owner_id)
        return True

    def stop(self) -> None:
        self._stop_event.set()
        self.release_lease()

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            cfg = get_config()
            token = str(getattr(cfg, "telegram_bot_token", "") or "").strip()
            if not token or not self._authorized_chat_ids():
                self._stop_event.wait(15.0)
                continue

            if not self.acquire_or_renew_lease():
                self._stop_event.wait(20.0)
                continue

            api_url = f"https://api.telegram.org/bot{token}/getUpdates"
            params: Dict[str, Any] = {
                "timeout": 20,
                "allowed_updates": json.dumps(["message", "callback_query"]),
            }
            if self._offset > 0:
                params["offset"] = self._offset

            try:
                resp = requests.get(api_url, params=params, timeout=28)
                if resp.status_code == 409:
                    logger.warning(
                        "[TelegramPoller] 检测到另一个进程正在轮询 getUpdates (HTTP 409)，自动退避 60s"
                    )
                    self.release_lease()
                    self._stop_event.wait(60.0)
                    continue
                if resp.status_code != 200:
                    self._stop_event.wait(5.0)
                    continue
                payload = resp.json()
                if not payload.get("ok"):
                    self._stop_event.wait(5.0)
                    continue
                for update in (payload.get("result") or []):
                    update_id = int(update.get("update_id") or 0)
                    if update_id >= self._offset:
                        self._offset = update_id + 1
                    try:
                        self.process_update(update)
                    except Exception as exc:
                        logger.warning("[TelegramPoller] 处理消息异常: %s", exc)
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
                self._stop_event.wait(2.0)
            except Exception as exc:
                logger.debug("[TelegramPoller] 轮询异常: %s", exc)
                self._stop_event.wait(5.0)

    # ------------------------------------------------------------------
    # Update & Command Routing (pure-testable via process_update / handle_text)
    # ------------------------------------------------------------------

    def process_update(self, update: Dict[str, Any]) -> Optional[str]:
        """Process one Telegram Update dict; returns reply text if sent."""
        if not isinstance(update, dict):
            return None

        if "callback_query" in update and isinstance(update["callback_query"], dict):
            cb = update["callback_query"]
            cb_id = str(cb.get("id") or "")
            msg = cb.get("message") if isinstance(cb.get("message"), dict) else {}
            chat = msg.get("chat") if isinstance(msg.get("chat"), dict) else {}
            sender = cb.get("from") if isinstance(cb.get("from"), dict) else {}
            chat_id = str(chat.get("id") or "")
            user_id = str(sender.get("id") or "")
            if not self.is_authorized(chat_id, user_id):
                return None
            data = str(cb.get("data") or "").strip()
            self._answer_callback(cb_id)
            reply, keyboard = self.handle_callback(chat_id, data)
            if reply:
                self._reply(chat_id, reply, keyboard)
            return reply

        if "message" in update and isinstance(update["message"], dict):
            msg = update["message"]
            chat = msg.get("chat") if isinstance(msg.get("chat"), dict) else {}
            sender = msg.get("from") if isinstance(msg.get("from"), dict) else {}
            chat_id = str(chat.get("id") or "")
            user_id = str(sender.get("id") or "")
            if not self.is_authorized(chat_id, user_id):
                return None
            text = str(msg.get("text") or "").strip()
            if not text:
                return None
            reply, keyboard = self.handle_text(chat_id, text)
            if reply:
                self._reply(chat_id, reply, keyboard)
            return reply

        return None

    def handle_callback(
        self,
        chat_id: str,
        data: str,
    ) -> Tuple[Optional[str], Optional[List[List[Dict[str, str]]]]]:
        parts = (data or "").split(":")
        if len(parts) < 2 or parts[0] != "pos":
            return None, None

        action = parts[1]
        if action == "list":
            return self._render_positions_summary()
        if action == "watch":
            return self._render_watch_summary(), None
        if action == "weekly":
            return self._render_weekly_review(), None

        sym = canonical_stock_code(parts[2]) if len(parts) >= 3 else ""
        price = self._parse_positive_float(parts[3]) if len(parts) >= 4 else None
        # 盘中提醒的按钮带事件号：pos:buy|half|clear:SYM:PRICE:EID，pos:askbuy:SYM:EID
        if action == "askbuy":
            event_id = parts[3] if len(parts) >= 4 and parts[3] else None
        else:
            event_id = parts[4] if len(parts) >= 5 and parts[4] else None

        if action == "buy" and sym and price:
            return self._execute_buy(sym, price, quantity=1.0, quick_button=True, event_id=event_id)
        if action == "askbuy" and sym:
            self._pending_inputs[chat_id] = ("buy", sym, time.time())
            if event_id:
                self._pending_event_ids[chat_id] = event_id
            else:
                self._pending_event_ids.pop(chat_id, None)
            return (
                f"✏️ 请直接回复 *{sym}* 的实际买入价格（可附带股数，例如：`140.6` 或 `140.6 50`，发 `取消` 退出）：",
                None,
            )
        if action in ("half", "clear") and sym and event_id:
            status, event_plan = self._claim(event_id, action, sym)
            if status == "duplicate":
                # 已入账：只补做尚未完成的盯盘同步，不重复卖出
                return self._duplicate_reply(event_id, action, sym, event_plan), None
            refusal = self._claim_refusal(status, action, sym)
            if refusal:
                return refusal, None
            ended = self._button_holding_ended(event_plan, sym)
            if ended:
                self.sentinel.release_event_action(event_id, action)
                return ended, None
            uid = f"tg:{event_id}:{action}"
            if action == "half" and price:
                return self._execute_sell(sym, price, sell_ratio=0.5, trade_uid=uid, event_id=event_id)
            return self._execute_clear(sym, price=price, trade_uid=uid, event_id=event_id)
        if action == "half" and sym and price:
            return self._execute_sell(sym, price, sell_ratio=0.5)
        if action == "clear" and sym:
            return self._execute_clear(sym, price=price)
        if action == "analyze" and sym:
            self._trigger_async_analysis(sym)
            return f"🔍 已在服务器后台启动 *{sym}* 深度分析，约 15–30 秒后推送最新报告…", None

        return None, None

    def handle_text(
        self,
        chat_id: str,
        raw_text: str,
    ) -> Tuple[Optional[str], Optional[List[List[Dict[str, str]]]]]:
        text = (raw_text or "").strip()
        if not text:
            return None, None

        # Strip @botname suffix on slash commands (e.g. /pos@my_stock_bot)
        if text.startswith("/"):
            first, *rest = text.split(maxsplit=1)
            first = first.split("@", 1)[0]
            text = f"{first} {rest[0]}" if rest else first

        # 1. Check pending custom-price dialog first (only match pure numeric price/qty replies;
        # any subsequent command cancels the pending dialog and falls through to normal routing).
        pending = self._pending_inputs.get(chat_id)
        if pending is not None:
            mode, sym, created_ts = pending
            if text in ("取消", "cancel", "/cancel"):
                self._pending_inputs.pop(chat_id, None)
                self._pending_event_ids.pop(chat_id, None)
                return f"已取消 {sym} 的价格录入。", None
            if (time.time() - created_ts) > PENDING_INPUT_TTL_SECONDS:
                self._pending_inputs.pop(chat_id, None)
                self._pending_event_ids.pop(chat_id, None)
            else:
                m_pure_nums = re.fullmatch(
                    r"\$?\s*(\d+(?:\.\d+)?)(?:[\s,，]+(\d+(?:\.\d+)?))?\s*",
                    text,
                )
                if m_pure_nums:
                    self._pending_inputs.pop(chat_id, None)
                    pending_eid = self._pending_event_ids.pop(chat_id, None)
                    price = float(m_pure_nums.group(1))
                    qty = float(m_pure_nums.group(2)) if m_pure_nums.group(2) else 1.0
                    if mode == "buy":
                        return self._execute_buy(sym, price, quantity=qty, event_id=pending_eid)
                    return self._execute_sell(sym, price, quantity=qty)
                # User sent a new command instead of a price — clear stale dialog and route normally
                self._pending_inputs.pop(chat_id, None)
                self._pending_event_ids.pop(chat_id, None)

        # 2. Help / Start
        if text.lower() in ("/start", "/help", "帮助", "菜单", "help"):
            return self._help_message(), [
                [
                    {"text": "📊 查看持仓 & 防守线", "callback_data": "pos:list"},
                    {"text": "📈 本周复盘周报", "callback_data": "pos:weekly"},
                ]
            ]

        # 3. Positions, Intraday Watch Status & Weekly Review
        if text.lower() in ("/pos", "/positions", "持仓", "我的持仓", "仓位"):
            return self._render_positions_summary()
        if text.lower() in ("/watch", "/watch_status", "盯盘", "盯盘状态"):
            return self._render_watch_summary(), None
        if text.lower() in ("/weekly", "周报", "复盘周报", "本周复盘"):
            return self._render_weekly_review(), None

        # 3b. Risk Budget & Account Capital Settings: "风控 200" / "/risk 200" / "资金 20000"
        if text.lower() in ("/risk", "风控", "仓位风控"):
            return self._render_or_update_risk_settings(), None
        m_risk = re.match(r"^(?:/risk|风控)\s+(\d+(?:\.\d+)?)\s*$", text, flags=re.IGNORECASE)
        if m_risk:
            return self._render_or_update_risk_settings(new_risk_usd=float(m_risk.group(1))), None
        m_cap = re.match(r"^(?:/capital|资金|总资金)\s+(\d+(?:\.\d+)?)\s*$", text, flags=re.IGNORECASE)
        if m_cap:
            return self._render_or_update_risk_settings(new_capital_usd=float(m_cap.group(1))), None

        # 4. Buy command: "买 NVDA 140.6 [50]" or "/buy NVDA 140.6 [50]"
        m_buy = re.match(
            r"^(?:/buy|买入?|加仓)\s+([A-Za-z0-9.:_-]+)\s+(\d+(?:\.\d+)?)(?:\s+(\d+(?:\.\d+)?))?\s*$",
            text,
            flags=re.IGNORECASE,
        )
        if m_buy:
            sym = canonical_stock_code(m_buy.group(1))
            price = float(m_buy.group(2))
            qty = float(m_buy.group(3)) if m_buy.group(3) else 1.0
            return self._execute_buy(sym, price, quantity=qty)

        # 5. Sell command: "卖 NVDA 146.5 [50]" or "/sell NVDA 146.5 [50]"
        m_sell = re.match(
            r"^(?:/sell|卖出?|减仓)\s+([A-Za-z0-9.:_-]+)\s+(\d+(?:\.\d+)?)(?:\s+(\d+(?:\.\d+)?))?\s*$",
            text,
            flags=re.IGNORECASE,
        )
        if m_sell:
            sym = canonical_stock_code(m_sell.group(1))
            price = float(m_sell.group(2))
            qty = float(m_sell.group(3)) if m_sell.group(3) else None
            return self._execute_sell(sym, price, quantity=qty)

        # 6. Clear position: "清 NVDA [146.5]" or "/clear NVDA [146.5]"
        m_clear = re.match(
            r"^(?:/clear|清仓?)\s+([A-Za-z0-9.:_-]+)(?:\s+(\d+(?:\.\d+)?))?\s*$",
            text,
            flags=re.IGNORECASE,
        )
        if m_clear:
            sym = canonical_stock_code(m_clear.group(1))
            price = float(m_clear.group(2)) if m_clear.group(2) else None
            return self._execute_clear(sym, price=price)

        # 7. Watchlist View / Add / Remove
        if text.lower() in ("/watchlist", "/list", "自选", "自选股"):
            return self._render_watchlist()

        m_wadd = re.match(r"^(?:/watch_add|加自选)\s+(.+)$", text, flags=re.IGNORECASE)
        if m_wadd:
            codes = [canonical_stock_code(c) for c in re.split(r"[\s,，]+", m_wadd.group(1)) if c.strip()]
            return self._update_watchlist(add_codes=codes), None

        m_wdel = re.match(r"^(?:/watch_del|删自选)\s+(.+)$", text, flags=re.IGNORECASE)
        if m_wdel:
            codes = [canonical_stock_code(c) for c in re.split(r"[\s,，]+", m_wdel.group(1)) if c.strip()]
            return self._update_watchlist(remove_codes=codes), None

        # 8. On-demand Single-Stock Analysis: "分析 NVDA" or "/analyze NVDA"
        m_ana = re.match(r"^(?:/analyze|分析|诊股)\s+([A-Za-z0-9.:_-]+)\s*$", text, flags=re.IGNORECASE)
        if m_ana:
            sym = canonical_stock_code(m_ana.group(1))
            if not sym or get_market_for_stock(sym) is None:
                return f"❌ 无法识别股票代码：`{sanitize_telegram_code_span(m_ana.group(1))}`（支持如 NVDA、BRK.B、00700、600519）", None
            self._trigger_async_analysis(sym)
            return f"🔍 已启动 *{sym}* 实时多维分析（含最新盘前/盘中分时、期权墙与新闻催化），稍后推送结果…", None

        return None, None

    # ------------------------------------------------------------------
    # Action Executors
    # ------------------------------------------------------------------

    def _execute_buy(
        self,
        sym: str,
        price: float,
        quantity: float = 1.0,
        quick_button: bool = False,
        event_id: Optional[str] = None,
    ) -> Tuple[str, Optional[List[List[Dict[str, str]]]]]:
        if not sym or get_market_for_stock(sym) is None or ":" in sym:
            return f"❌ 无法识别股票代码：`{sanitize_telegram_code_span(sym)}`", None
        event_plan: Optional[Dict[str, Any]] = None
        trade_uid: Optional[str] = None
        if event_id:
            status, event_plan = self._claim(event_id, "buy", sym)
            if status == "duplicate":
                return self._duplicate_reply(event_id, "buy", sym, event_plan), None
            refusal = self._claim_refusal(status, "buy", sym)
            if refusal:
                return refusal, None
            if isinstance(event_plan, dict):
                event_plan["event_id"] = event_id
            # 同一提醒的同一动作在持仓表里有唯一 trade_uid：与成交写入在同一事务内去重，进程重启后仍有效
            trade_uid = f"tg:{event_id}:buy"
        try:
            updated = self.tracker.record_buy(sym, price=price, quantity=quantity, trade_uid=trade_uid)
        except PortfolioConflictError:
            return self._duplicate_reply(event_id, "buy", sym, event_plan), None
        except Exception as exc:
            # 写入本身失败（事务回滚、没有成交入账）：释放按钮，允许重试
            if event_id:
                self.sentinel.release_event_action(event_id, "buy")
            return f"❌ 记入买入失败：{escape_telegram_markdown_v1(exc)}", None

        sync_note = ""
        try:
            watch = self.sentinel.on_position_changed(sym, updated, event_plan=event_plan)
            if event_id:
                self.sentinel.mark_event_sync(event_id, "buy", pending=False)
        except Exception as exc:
            # 已入账：不释放按钮、不回滚成交，只标记盯盘同步待重试
            logger.warning("[TelegramPoller] %s 买入已入账但盯盘同步失败: %s", sym, exc)
            watch = {}
            sync_note = "\n• ⚠️ 已入账，但盯盘保护同步失败：再点一次同一按钮会只补做同步，不会重复记入"
            if event_id:
                try:
                    self.sentinel.mark_event_sync(event_id, "buy", pending=True)
                except Exception:
                    pass
        stop_p = watch.get("hard_stop")
        tp_p = watch.get("take_profit_1")
        stop_txt = f"${float(stop_p):.2f}" if stop_p else "自动跟踪"
        tp_txt = f"${float(tp_p):.2f}" if tp_p else "自动跟踪"
        tip = f"\n💡 如需补充股数或加仓，可随时发：`买 {sym} 价格 股数`" if quick_button else ""
        plan_line = self._fill_plan_line(watch, event_plan, event_id, price)
        msg = (
            f"✅ *已记入买入 {sym}*\n"
            f"• 本次成交：${price:.2f} × {quantity:g} 股\n"
            f"• 当前总持仓：*{updated['quantity']:g} 股*｜最新加权成本：*${updated['avg_cost']:.2f}*\n"
            f"• 盘中盯盘已实时切换为【持仓护航模式】：\n"
            f"  - 硬止损告警线：*{stop_txt}*\n"
            f"  - 第一止盈目标：*{tp_txt}*"
            f"{plan_line}"
            f"{sync_note}"
            f"{tip}"
        )
        clear_cb = f"pos:clear:{sym}"
        kb = [
            [
                {"text": "📊 查看全部持仓", "callback_data": "pos:list"},
                *([{"text": f"🔴 一键清仓 {sym}", "callback_data": clear_cb}] if len(clear_cb.encode("utf-8")) <= 64 else []),
            ]
        ]
        return msg, kb

    @staticmethod
    def _fill_plan_line(watch: Dict[str, Any], event_plan: Optional[Dict[str, Any]], event_id: Optional[str], price: float) -> str:
        fill_plan = watch.get("fill_plan") if isinstance(watch.get("fill_plan"), dict) else None
        if event_plan and fill_plan and fill_plan.get("event_id") == event_id:
            alert_p = fill_plan.get("alert_price")
            alert_rr = fill_plan.get("alert_reward_risk")
            fill_rr = fill_plan.get("fill_reward_risk")
            rr_txt = f"{fill_rr:.2f}" if isinstance(fill_rr, (int, float)) else "无有效目标"
            line = f"\n• 止损/目标沿用该提醒的计划；按成交价含成本盈亏比 {rr_txt}"
            if isinstance(alert_p, (int, float)) and abs(float(alert_p) - price) >= 0.01:
                alert_rr_txt = f"{alert_rr:.2f}" if isinstance(alert_rr, (int, float)) else "N/A"
                line += f"（提醒价 ${float(alert_p):.2f} 时为 {alert_rr_txt}）"
            return line
        if event_plan and watch:
            return "\n• ⚠️ 成交价已不在该提醒的止损/目标之间，改按持仓规则重算保护线，请核对"
        return ""

    def _button_holding_ended(self, event_plan: Optional[Dict[str, Any]], sym: str) -> Optional[str]:
        """Refusal text when a sell button belongs to an earlier, already ended holding of ``sym``.

        The alert stores the holding period it was issued for; if the current holding is a
        different one (all lots of the old one closed), the old button must not sell the
        new position. Plans without a recorded period (written before this check) keep
        the previous behaviour.
        """
        plan_epoch = (event_plan or {}).get("position_epoch")
        if not plan_epoch:
            return None
        try:
            from src.services.intraday_sentinel_service import is_new_position_epoch

            current = self.tracker.get_position(sym)
        except Exception as exc:
            logger.warning("[TelegramPoller] %s 未能核对按钮的持仓周期: %s", sym, exc)
            return f"⚠️ 暂时无法核对 {sym} 的持仓，未登记卖出。请稍后重试。"
        if current.get("has_position") and not current.get("position_epoch"):
            return f"⚠️ 暂时无法核对 {sym} 的持仓周期，未登记卖出。请稍后重试。"
        if current.get("has_position") and is_new_position_epoch(plan_epoch, current.get("position_epoch")):
            return (
                f"⚠️ 这条提醒属于已经结束的上一笔 {sym} 持仓，当前是新开的仓位，按钮未改动持仓。"
                f"\n如新仓确有卖出成交，请发 `卖 {sym} 价格 股数` 按实际成交单独登记。"
            )
        return None

    def _claim(self, event_id: str, action: str, sym: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        """Claim one button action of one alert. A state error does not block the trade:
        the portfolio ``trade_uid`` still guarantees one fill per alert action."""
        try:
            return self.sentinel.claim_event_action(event_id, action, sym)
        except Exception as exc:
            logger.warning("[TelegramPoller] 提醒事件校验失败 %s %s（改由成交唯一号去重）: %s", sym, event_id, exc)
            return "unchecked", None

    @staticmethod
    def _claim_refusal(status: str, action: str, sym: str) -> Optional[str]:
        verb_buy = action == "buy"
        if status == "duplicate":
            verb = {"buy": "买入", "half": "减半仓", "clear": "清仓"}.get(action, action)
            return (
                f"ℹ️ 这条提醒的「{verb}」已登记过，本次未重复记入 {sym}。"
                f"\n如确有追加成交，请发 `{'买' if verb_buy else '卖'} {sym} 价格 股数` 单独登记。"
            )
        if status == "expired":
            return (
                f"⏳ 这条提醒的按钮已过期（跨交易日或提醒已失效），未改动 {sym} 的持仓。"
                f"\n如确已成交，请发 `{'买' if verb_buy else '卖'} {sym} 价格 股数` 手动登记。"
            )
        if status == "mismatch":
            return f"❌ 按钮与股票 {sym} 不匹配，未改动持仓。"
        return None

    def _duplicate_reply(
        self,
        event_id: Optional[str],
        action: str,
        sym: str,
        event_plan: Optional[Dict[str, Any]],
    ) -> str:
        """Second press of an already-recorded alert action: never re-record; finish a pending watch sync."""
        base = self._claim_refusal("duplicate", action, sym) or ""
        pending = isinstance(event_plan, dict) and bool((event_plan.get("sync_pending") or {}).get(action))
        if not (event_id and pending):
            return base
        try:
            position = self.tracker.get_position(sym)
            fill = ((event_plan or {}).get("sync_fill") or {}).get(action)
            if action != "buy" and isinstance(fill, dict) and not position.get("has_position") \
                    and position.get("status") == "flat":
                # 已确认空仓：补上这次卖出入账时返回的成交事实（前成本、所属持仓周期、入账时刻），
                # 补同步与即时同步得到同一个止损记录；剩余股数只用真实回读，不用估算值。
                # 这次卖出没有结束持仓（如减半）时，它的成交价不是离场价，不补
                facts = {k: v for k, v in fill.items() if v is not None and k != "closes_position"}
                if not fill.get("closes_position"):
                    facts = {k: v for k, v in facts.items() if k not in self._CLOSING_ONLY_FACTS}
                position = {**position, **facts}
            plan = dict(event_plan or {}, event_id=event_id)
            watch = self.sentinel.on_position_changed(sym, position, event_plan=plan if action == "buy" else None)
            self.sentinel.mark_event_sync(event_id, action, pending=False)
        except Exception as exc:
            logger.warning("[TelegramPoller] %s 盯盘同步重试失败: %s", sym, exc)
            return base + "\n• ⚠️ 盯盘保护同步仍未成功，请稍后再试"
        stop_p = watch.get("hard_stop")
        stop_txt = f"${float(stop_p):.2f}" if stop_p else "自动跟踪"
        return base + f"\n• 已补做盯盘保护同步：当前保护线 *{stop_txt}*"

    def _execute_sell(
        self,
        sym: str,
        price: float,
        quantity: Optional[float] = None,
        sell_ratio: Optional[float] = None,
        trade_uid: Optional[str] = None,
        event_id: Optional[str] = None,
    ) -> Tuple[str, Optional[List[List[Dict[str, str]]]]]:
        action = "half" if sell_ratio == 0.5 and trade_uid else "sell"
        try:
            updated = self.tracker.record_sell(
                sym, price=price, quantity=quantity, sell_ratio=sell_ratio, trade_uid=trade_uid
            )
        except PortfolioConflictError:
            return self._duplicate_reply(event_id, action, sym, None), None
        except Exception as exc:
            if event_id:
                self.sentinel.release_event_action(event_id, action)
            return f"❌ 记入卖出失败：{escape_telegram_markdown_v1(exc)}", None
        if not updated.get("ok"):
            if event_id:
                self.sentinel.release_event_action(event_id, action)
            return f"ℹ️ {escape_telegram_markdown_v1(updated.get('message') or f'当前未持有 {sym}')}", None
        if updated.get("position_refresh_failed"):
            return self._refresh_pending_reply(sym, price, updated, event_id, action), None
        sync_note = ""
        try:
            watch = self.sentinel.on_position_changed(sym, updated)
        except Exception as exc:
            logger.warning("[TelegramPoller] %s 卖出已入账但盯盘同步失败: %s", sym, exc)
            watch = {}
            sync_note = self._sell_sync_note(event_id, action, updated)
        pnl_pct = updated.get("realized_pnl_pct")
        pnl_txt = f"（本笔盈亏 *{pnl_pct:+.2f}%*）" if pnl_pct is not None else ""
        if updated.get("has_position"):
            stop_p = watch.get("hard_stop")
            stop_txt = f"${float(stop_p):.2f}" if stop_p else "自动跟踪"
            msg = (
                f"🟠 *已记入减仓 {sym}* {pnl_txt}\n"
                f"• 本次卖出：${price:.2f} × {updated['filled_quantity']:g} 股\n"
                f"• 剩余持仓：*{updated['quantity']:g} 股*（成本均价 ${updated['avg_cost']:.2f}）\n"
                f"• 剩余仓位盘中防守止损线：*{stop_txt}*"
            )
        else:
            msg = (
                f"🔴 *已清仓 {sym}* {pnl_txt}\n"
                f"• 卖出均价：${price:.2f}（原成本 ${updated.get('prev_avg_cost', 0):.2f}）\n"
                f"• 盘中盯盘已自动切回【空仓观察买点模式】"
            )
        return msg + sync_note, None

    _FILL_FACTS = ("prev_avg_cost", "filled_price", "filled_quantity", "realized_pnl_pct", "realized_pnl_amount",
                   "sold_position_epoch")
    # 只有结束了这笔持仓的卖出才能提供离场价与实现盈亏；部分卖出（减半）只提供成本与所属周期
    _CLOSING_ONLY_FACTS = ("filled_price", "filled_quantity", "realized_pnl_pct", "realized_pnl_amount")

    def _mark_sell_sync_pending(
        self, event_id: Optional[str], action: str, updated: Optional[Dict[str, Any]] = None
    ) -> bool:
        """A recorded sell whose watch sync failed: keep the button claimed, retry only the sync.

        The facts of the recorded fill are kept with the pending mark so the retry can
        rebuild the same stop-out record (an estimated remaining quantity is never kept).
        """
        if not event_id:
            return False
        fill = {k: (updated or {}).get(k) for k in self._FILL_FACTS if (updated or {}).get(k) is not None}
        if fill:
            fill["closes_position"] = (updated or {}).get("action") == "clear"
            fill["fill_recorded_at"] = time.time()
        try:
            self.sentinel.mark_event_sync(event_id, action, pending=True, fill=fill or None)
            return True
        except Exception:
            return False

    def _sell_sync_note(self, event_id: Optional[str], action: str, updated: Optional[Dict[str, Any]] = None) -> str:
        if self._mark_sell_sync_pending(event_id, action, updated):
            return "\n• ⚠️ 已入账，但盯盘保护同步失败：再点一次同一按钮只补做同步，不会重复记入"
        return "\n• ⚠️ 已入账，但盯盘保护同步失败，下一轮哨兵会按最新持仓接管"

    def _refresh_pending_reply(
        self,
        sym: str,
        price: Optional[float],
        updated: Dict[str, Any],
        event_id: Optional[str],
        action: str,
    ) -> str:
        """Sell committed but the position could not be re-read: report it as recorded, never as failed."""
        retry = self._mark_sell_sync_pending(event_id, action, updated)
        price_txt = f"${float(price):.2f}" if isinstance(price, (int, float)) else "成交价"
        est = updated.get("estimated_quantity")
        est_txt = f"（按入账前持仓估算剩余约 {float(est):g} 股）" if isinstance(est, (int, float)) else ""
        return (
            f"🟠 *已记入卖出 {sym}*，最新仓位待刷新\n"
            f"• 本次卖出：{price_txt} × {float(updated.get('filled_quantity') or 0):g} 股{est_txt}\n"
            "• 读取最新持仓失败，未同步盯盘保护"
            + (
                "：再点一次同一按钮只会重新查询并同步，不会重复记入"
                if retry
                else "：可发 `持仓` 重新查询，下一轮哨兵会按最新持仓接管"
            )
        )

    def _execute_clear(
        self,
        sym: str,
        price: Optional[float] = None,
        trade_uid: Optional[str] = None,
        event_id: Optional[str] = None,
    ) -> Tuple[str, Optional[List[List[Dict[str, str]]]]]:
        try:
            updated = self.tracker.clear_position(sym, price=price, trade_uid=trade_uid)
        except PortfolioConflictError:
            return self._duplicate_reply(event_id, "clear", sym, None), None
        except Exception as exc:
            if event_id:
                self.sentinel.release_event_action(event_id, "clear")
            return f"❌ 清仓记录失败：{escape_telegram_markdown_v1(exc)}", None
        if not updated.get("ok"):
            if event_id:
                self.sentinel.release_event_action(event_id, "clear")
            return f"ℹ️ {escape_telegram_markdown_v1(updated.get('message') or f'{sym} 当前已是空仓')}", None
        if updated.get("position_refresh_failed"):
            return self._refresh_pending_reply(sym, updated.get("filled_price"), updated, event_id, "clear"), None
        sync_note = ""
        try:
            self.sentinel.on_position_changed(sym, updated)
        except Exception as exc:
            logger.warning("[TelegramPoller] %s 清仓已入账但盯盘同步失败: %s", sym, exc)
            sync_note = self._sell_sync_note(event_id, "clear", updated)
        pnl_pct = updated.get("realized_pnl_pct")
        pnl_txt = f"（实现盈亏 *{pnl_pct:+.2f}%*）" if pnl_pct is not None else ""
        msg = (
            f"🔴 *已全部清仓 {sym}* {pnl_txt}\n"
            f"• 结算价：${updated['filled_price']:.2f}（原成本 ${updated.get('prev_avg_cost', 0):.2f}）\n"
            f"• 盘中盯盘已自动切回【空仓观察买点模式】"
        )
        return msg + sync_note, None

    def _render_positions_summary(self) -> Tuple[str, Optional[List[List[Dict[str, str]]]]]:
        positions = self.tracker.list_positions()
        if not positions:
            return (
                "📭 *当前暂无登记持仓（全部自选股按空仓寻找买点）*\n\n"
                "买入成交后可直接发送：`买 NVDA 140.6 50`（或只发 `买 NVDA 140.6`），"
                "服务器会立即为你开启盘中止损/止盈护航。",
                None,
            )

        lines = ["📊 *当前持仓与盘中自动防守线*"]
        buttons: List[List[Dict[str, str]]] = []
        for sym, pos in sorted(positions.items()):
            avg_cost = float(pos["avg_cost"])
            qty = float(pos["quantity"])
            watch = self.sentinel.get_watch_for_symbol(sym)
            stop_p = watch.get("hard_stop")
            tp_p = watch.get("take_profit_1")
            stop_txt = f"${float(stop_p):.2f}" if stop_p else "待盘前生成"
            tp_txt = f"${float(tp_p):.2f}" if tp_p else "待盘前生成"
            safe_sym = escape_telegram_markdown_v1(sym)
            lines.append(
                f"\n• *{safe_sym}*：{qty:g} 股｜成本 *${avg_cost:.2f}*\n"
                f"  防守止损：`{stop_txt}` ｜ 第一止盈：`{tp_txt}`"
            )
            if len(buttons) < 45 and ":" not in sym:
                ana_cb = f"pos:analyze:{sym}"
                clr_cb = f"pos:clear:{sym}"
                if len(ana_cb.encode("utf-8")) <= 64 and len(clr_cb.encode("utf-8")) <= 64:
                    buttons.append(
                        [
                            {"text": f"🔍 分析 {sym}", "callback_data": ana_cb},
                            {"text": f"🔴 清仓 {sym}", "callback_data": clr_cb},
                        ]
                    )
        return "\n".join(lines), (buttons or None)

    def _get_current_watchlist(self, cfg: Config) -> List[str]:
        try:
            if self.config_manager.env_path.exists():
                cmap = self.config_manager.read_config_map()
                if "STOCK_LIST" in cmap:
                    raw = str(cmap.get("STOCK_LIST") or "")
                    return [canonical_stock_code(c) for c in raw.split(",") if c.strip()]
        except Exception:
            pass
        if hasattr(cfg, "refresh_stock_list") and type(cfg).__name__ == "Config":
            cfg.refresh_stock_list()
        return [canonical_stock_code(c) for c in (cfg.stock_list or []) if c]

    def _render_watch_summary(self) -> str:
        cfg = get_config()
        codes = self._get_current_watchlist(cfg)
        positions = self.tracker.list_positions()
        all_syms = list(dict.fromkeys(codes + list(positions.keys())))
        if not all_syms:
            return "当前未配置自选股。可发送 `加自选 NVDA AAPL` 添加。"

        lines = ["🎯 *今日盘中盯盘点位总览*"]
        for sym in all_syms:
            safe_sym = escape_telegram_markdown_v1(sym)
            w = self.sentinel.get_watch_for_symbol(sym)
            pos = positions.get(sym)
            tag = f"已持仓(成本${pos['avg_cost']:.2f})" if pos else "空仓等买点"
            if not w:
                lines.append(f"• *{safe_sym}* [{tag}]：待下一次盘前分析或盘中首轮扫描自动生成")
                continue
            bo = f"${w['breakout_buy']:.2f}" if w.get("breakout_buy") else "—"
            pb = (
                f"${w['pullback_buy_low']:.2f}–${w['pullback_buy_high']:.2f}"
                if (w.get("pullback_buy_low") and w.get("pullback_buy_high"))
                else "—"
            )
            st = f"${w['hard_stop']:.2f}" if w.get("hard_stop") else "—"
            tp = f"${w['take_profit_1']:.2f}" if w.get("take_profit_1") else "—"
            lines.append(
                f"• *{safe_sym}* [{tag}]\n"
                f"  突破买 `{bo}` | 低吸 `{pb}` | 止损 `{st}` | 止盈 `{tp}`"
            )
        return "\n".join(lines)

    def _render_watchlist(self) -> Tuple[str, Optional[List[List[Dict[str, str]]]]]:
        cfg = get_config()
        codes = self._get_current_watchlist(cfg)
        if not codes:
            return "当前自选股列表为空。发送 `加自选 NVDA MSFT` 即可添加。", None
        text = (
            f"📋 *当前自选股列表（共 {len(codes)} 只）*\n"
            f"`{', '.join(codes)}`\n\n"
            "• 添加：`加自选 AMD`\n"
            "• 删除：`删自选 INTC`\n"
            "• 单股急诊：`分析 NVDA`"
        )
        rows: List[List[Dict[str, str]]] = []
        row: List[Dict[str, str]] = []
        for sym in codes[:80]:
            cb = f"pos:analyze:{sym}"
            if ":" in sym or len(cb.encode("utf-8")) > 64:
                continue
            row.append({"text": f"🔍 分析 {sym}", "callback_data": cb})
            if len(row) == 2:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        return text, (rows or None)

    def _update_watchlist(
        self,
        add_codes: Optional[List[str]] = None,
        remove_codes: Optional[List[str]] = None,
    ) -> str:
        cfg = get_config()
        current = self._get_current_watchlist(cfg)
        invalid_added: List[str] = []
        for code in (add_codes or []):
            if not code:
                continue
            if ":" in code or get_market_for_stock(code) is None:
                invalid_added.append(code)
                continue
            if code not in current:
                current.append(code)
        if invalid_added and not [c for c in (add_codes or []) if c and c not in invalid_added]:
            bad_txt = ", ".join(escape_telegram_markdown_v1(x) for x in invalid_added)
            return f"❌ 无法识别股票代码：{bad_txt}（支持如 `NVDA`、`BRK.B`、`00700`、`600519`）"
        remove_set = set(remove_codes or [])
        if remove_set:
            current = [c for c in current if c not in remove_set]
        new_value = ",".join(current)
        try:
            self.config_manager.apply_updates([("STOCK_LIST", new_value)], set(), "******")
            os.environ["STOCK_LIST"] = new_value
            cfg.stock_list = list(current)
            note = (
                f"\n（已忽略无效代码：{', '.join(escape_telegram_markdown_v1(x) for x in invalid_added)}）"
                if invalid_added
                else ""
            )
            return f"✅ 自选股列表已更新（共 {len(current)} 只）：\n`{new_value or '空'}`{note}"
        except Exception as exc:
            return f"❌ 更新配置文件 `STOCK_LIST` 失败：{escape_telegram_markdown_v1(exc)}"

    def _render_weekly_review(self) -> str:
        from src.services.weekly_review_service import WeeklyReviewService

        svc = WeeklyReviewService(position_tracker=self.tracker, sentinel=self.sentinel)
        return svc.build_weekly_report()

    def _render_or_update_risk_settings(
        self,
        *,
        new_risk_usd: Optional[float] = None,
        new_capital_usd: Optional[float] = None,
    ) -> str:
        cfg = get_config()
        if hasattr(cfg, "refresh_runtime_settings") and type(cfg).__name__ == "Config":
            cfg.refresh_runtime_settings()
        updates: List[Tuple[str, str]] = []
        r_val: Optional[float] = None
        c_val: Optional[float] = None
        if new_risk_usd is not None:
            r_val = max(0.0, round(float(new_risk_usd), 2))
            updates.append(("MAX_RISK_PER_TRADE_USD", f"{r_val:g}"))
        if new_capital_usd is not None:
            c_val = max(0.0, round(float(new_capital_usd), 2))
            updates.append(("ACCOUNT_CAPITAL_USD", f"{c_val:g}"))

        if updates:
            try:
                self.config_manager.apply_updates(updates, set(), "******")
            except Exception as exc:
                return f"❌ 保存风控参数失败：{escape_telegram_markdown_v1(exc)}"
            if r_val is not None:
                os.environ["MAX_RISK_PER_TRADE_USD"] = f"{r_val:g}"
                cfg.max_risk_per_trade_usd = r_val
            if c_val is not None:
                os.environ["ACCOUNT_CAPITAL_USD"] = f"{c_val:g}"
                cfg.account_capital_usd = c_val

        risk_now = float(getattr(cfg, "max_risk_per_trade_usd", 0.0) or 0.0)
        cap_now = float(getattr(cfg, "account_capital_usd", 0.0) or 0.0)
        sec_max = int(getattr(cfg, "max_sector_positions", 2) or 2)
        prefix = "✅ *仓位风控参数已更新*\n" if updates else "🛡️ *当前仓位与定仓风控参数*\n"
        return (
            f"{prefix}"
            f"• 单笔最大止损亏损额：`{f'${risk_now:g}' if risk_now > 0 else '未设（默认按每$100风险提示）'}`\n"
            f"• 账户参考总资金：`{f'${cap_now:,.0f}' if cap_now > 0 else '未设'}`\n"
            f"• 同板块集中度预警阈值：`≥ {sec_max} 只`\n\n"
            "💡 修改指令：\n"
            "• `风控 200`（设置每笔交易最多亏 $200，盘中推买点时自动反推最多买几股）\n"
            "• `资金 20000`（可选，限制单只股票最高不超过总资金 25%）"
        )

    def _trigger_async_analysis(self, sym: str) -> None:
        if self._analyze_runner is not None:
            threading.Thread(target=self._analyze_runner, args=(sym,), daemon=True).start()
            return

        def _worker() -> None:
            try:
                from src.core.pipeline import StockAnalysisPipeline
                from src.enums import ReportType

                cfg = get_config()
                pipeline = StockAnalysisPipeline(config=cfg, query_source="bot")
                pipeline.fetch_and_save_stock_data(sym, force_refresh=True)
                res = pipeline.analyze_stock(sym, ReportType.FULL, query_id=uuid.uuid4().hex[:12])
                if res and res.success:
                    report = pipeline.notifier.generate_dashboard_report([res])
                    pos = self.tracker.get_position(sym, current_price=res.current_price)
                    price_val = float(res.current_price or 0.0)
                    kb: List[List[Dict[str, str]]] = []
                    if price_val > 0:
                        if pos.get("has_position"):
                            kb = [[
                                {"text": f"🟠 按 ${price_val:.2f} 减半仓", "callback_data": f"pos:half:{sym}:{price_val:.2f}"},
                                {"text": f"🔴 按 ${price_val:.2f} 已清仓", "callback_data": f"pos:clear:{sym}:{price_val:.2f}"},
                            ]]
                        else:
                            kb = [[
                                {"text": f"✅ 按 ${price_val:.2f} 记入买入", "callback_data": f"pos:buy:{sym}:{price_val:.2f}"},
                                {"text": "✏️ 自定义价买入", "callback_data": f"pos:askbuy:{sym}"},
                            ]]
                    pipeline.notifier.send_telegram_with_keyboard(report, kb or None)
                else:
                    err = escape_telegram_markdown_v1(getattr(res, "error_message", None) or "未知错误")
                    pipeline.notifier.send_to_telegram(f"⚠️ {sym} 分析未成功：{err}")
            except Exception as exc:
                logger.error("[TelegramPoller] 单股异步分析失败 %s: %s", sym, exc)

        threading.Thread(target=_worker, name=f"tg-analyze-{sym}", daemon=True).start()

    @staticmethod
    def _help_message() -> str:
        return (
            "🤖 *美股盘前作战 & 盘中盯盘助手指令*\n\n"
            "1️⃣ *记录买入 / 加仓*（自动加权算成本并开启盘中止损护航）：\n"
            "• `买 NVDA 140.6 50`（或省略股数：`买 NVDA 140.6`）\n\n"
            "2️⃣ *记录卖出 / 清仓*（自动切回空仓观察模式）：\n"
            "• `卖 NVDA 146.5 50`\n"
            "• `清 NVDA`（或 `清 NVDA 146.5`）\n\n"
            "3️⃣ *查看持仓与今日盯盘线*：\n"
            "• `持仓`（或 `/pos`）：查看成本、股数与盘中止损/止盈线\n"
            "• `盯盘`（或 `/watch`）：查看今日所有自选股盘中触发价\n\n"
            "4️⃣ *管理自选股与即时诊股*（无需手动改服务器 `.env`）：\n"
            "• `自选` / `加自选 AMD` / `删自选 INTC`\n"
            "• `分析 NVDA`：立即跑一次深度盘前/盘中分析\n\n"
            "5️⃣ *止损定仓风控 & 每周复盘*：\n"
            "• `风控 200` / `资金 20000`：按止损幅度自动计算每笔最多买多少股\n"
            "• `周报`（或 `/weekly`）：查看持仓敞口、近7日操作与 AI 回测胜率"
        )

    @staticmethod
    def _parse_positive_float(raw: str) -> Optional[float]:
        try:
            val = float(raw)
            return val if val > 0 else None
        except (TypeError, ValueError):
            return None

    def _answer_callback(self, callback_id: str) -> None:
        if not callback_id:
            return
        cfg = get_config()
        token = str(getattr(cfg, "telegram_bot_token", "") or "").strip()
        if not token:
            return
        try:
            requests.post(
                f"https://api.telegram.org/bot{token}/answerCallbackQuery",
                json={"callback_query_id": callback_id},
                timeout=5,
            )
        except Exception:
            pass

    def _reply(
        self,
        chat_id: str,
        text: str,
        keyboard: Optional[List[List[Dict[str, str]]]] = None,
    ) -> None:
        sender = TelegramSender(get_config())
        sender.send_telegram_with_keyboard(text, inline_keyboard=keyboard, target_chat_id=chat_id)


_POLLER_SINGLETON: Optional[TelegramBotPoller] = None


def start_telegram_poller_if_enabled(config: Optional[Config] = None) -> Optional[TelegramBotPoller]:
    """Start background Telegram poller according to config & role rules."""
    global _POLLER_SINGLETON
    cfg = config or get_config()
    mode = str(getattr(cfg, "telegram_bot_polling", "auto") or "auto").strip().lower()
    if mode in ("false", "0", "no", "off", "disabled"):
        logger.info("[TelegramPoller] TELEGRAM_BOT_POLLING=%s，跳过当前容器轮询", mode)
        return None
    if not getattr(cfg, "bot_enabled", True):
        return None
    if not (getattr(cfg, "telegram_bot_token", None) and getattr(cfg, "telegram_chat_id", None)):
        return None

    if _POLLER_SINGLETON is None:
        _POLLER_SINGLETON = TelegramBotPoller(config=cfg)
    _POLLER_SINGLETON.start_background()
    return _POLLER_SINGLETON
