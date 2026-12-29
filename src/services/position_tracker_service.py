# -*- coding: utf-8 -*-
"""PositionTrackerService — bridges live holdings between PortfolioService, AI prompts,
IntradaySentinel, and Telegram interactive commands.

Key design guarantees:
1. Single source of truth: reuses ``PortfolioService`` / ``PortfolioRepository`` tables
   (``portfolio_accounts``, ``portfolio_trades``, ``portfolio_positions``) so Web UI and
   Telegram Bot always see identical holdings and average cost basis.
2. Read path is 100% read-only (no snapshot DB writes or FX network calls during parallel
   stock analysis or 5-minute sentinel checks).
3. Write path guards strictly against overselling (which would otherwise corrupt
   ``PortfolioService`` replay) and uses market-local trading dates to prevent
   cross-timezone container skew (e.g. ``Asia/Shanghai`` vs ``America/New_York``).
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from threading import RLock
from typing import Any, Dict, List, Optional

from data_provider.base import canonical_stock_code
from src.core.trading_calendar import get_market_for_stock, get_market_today
from src.services.portfolio_service import EPS, PortfolioConflictError, PortfolioService

logger = logging.getLogger(__name__)

_POSITION_LOCK = RLock()


def _resolve_market(symbol: str) -> str:
    mkt = get_market_for_stock(symbol) or "us"
    return mkt if mkt in ("cn", "hk", "us") else "us"


def _currency_for_market(market: str) -> str:
    return {"us": "USD", "hk": "HKD", "cn": "CNY"}.get(market, "USD")


def _max_as_of_cutoff() -> date:
    """Unified upper-bound date across container timezones (`Asia/Shanghai` vs `America/New_York`)."""
    return max(
        date.today(),
        get_market_today("us"),
        get_market_today("hk"),
        get_market_today("cn"),
    ) + timedelta(days=1)


class PositionTrackerService:
    """Thread-safe position reader & trade recorder backed by PortfolioService."""

    def __init__(self, portfolio_service: Optional[PortfolioService] = None) -> None:
        self.portfolio = portfolio_service or PortfolioService()

    # ------------------------------------------------------------------
    # Read-only position queries (safe for concurrent pipeline workers)
    # ------------------------------------------------------------------

    def list_positions(
        self,
        market_filter: Optional[str] = None,
    ) -> Dict[str, Dict[str, Any]]:
        """Return active positions keyed by canonical symbol across active accounts."""
        with _POSITION_LOCK:
            accounts = self.portfolio.repo.list_accounts(include_inactive=False)
            if not accounts:
                return {}

            # Include tomorrow across all markets so trades booked in any container TZ are included
            as_of_cutoff = _max_as_of_cutoff()
            aggregated: Dict[str, Dict[str, Any]] = {}

            for account in accounts:
                positions = self._replay_account_avg_positions(account.id, as_of_cutoff)
                for sym, pos in positions.items():
                    if market_filter and pos["market"] != market_filter:
                        continue
                    existing = aggregated.get(sym)
                    if existing is None:
                        aggregated[sym] = dict(pos)
                    else:
                        new_qty = existing["quantity"] + pos["quantity"]
                        new_cost = existing["total_cost"] + pos["total_cost"]
                        existing["quantity"] = new_qty
                        existing["total_cost"] = new_cost
                        existing["avg_cost"] = (new_cost / new_qty) if new_qty > EPS else 0.0
                        epochs = sorted(
                            {
                                e
                                for raw_ep in (existing.get("position_epoch"), pos.get("position_epoch"))
                                for e in str(raw_ep or "").split("|")
                                if e
                            }
                        )
                        existing["position_epoch"] = "|".join(epochs) if epochs else None

            for sym, pos in list(aggregated.items()):
                pos["quantity"] = round(float(pos["quantity"]), 4)
                pos["avg_cost"] = round(float(pos["avg_cost"]), 4)
                pos["total_cost"] = round(float(pos["total_cost"]), 4)
            return aggregated

    def get_position(
        self,
        symbol: str,
        current_price: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Return structured holding context for one symbol (`flat` or `long`)."""
        sym = canonical_stock_code(symbol)
        market = _resolve_market(sym)
        currency = _currency_for_market(market)
        if not sym:
            return {
                "symbol": "",
                "has_position": False,
                "status": "flat",
                "quantity": 0.0,
                "avg_cost": None,
                "currency": currency,
            }

        positions = self.list_positions()
        pos = positions.get(sym)
        if not pos or float(pos.get("quantity") or 0.0) <= EPS:
            return {
                "symbol": sym,
                "market": market,
                "currency": currency,
                "has_position": False,
                "status": "flat",
                "quantity": 0.0,
                "avg_cost": None,
                "unrealized_pnl_pct": None,
                "unrealized_pnl_amount": None,
            }

        qty = float(pos["quantity"])
        avg_cost = float(pos["avg_cost"])
        pnl_pct: Optional[float] = None
        pnl_amt: Optional[float] = None
        if current_price is not None and current_price > 0 and avg_cost > 0:
            pnl_pct = round((float(current_price) - avg_cost) / avg_cost * 100.0, 2)
            pnl_amt = round((float(current_price) - avg_cost) * qty, 2)

        return {
            "symbol": sym,
            "market": pos.get("market", market),
            "currency": pos.get("currency", currency),
            "has_position": True,
            "status": "long",
            "quantity": round(qty, 4),
            "avg_cost": round(avg_cost, 4),
            "total_cost": round(float(pos.get("total_cost") or (qty * avg_cost)), 2),
            "account_id": pos.get("account_id"),
            "position_epoch": pos.get("position_epoch"),
            "unrealized_pnl_pct": pnl_pct,
            "unrealized_pnl_amount": pnl_amt,
        }

    # ------------------------------------------------------------------
    # Write operations (Telegram Bot / UI sync)
    # ------------------------------------------------------------------

    def record_buy(
        self,
        symbol: str,
        price: float,
        quantity: float = 1.0,
        note: str = "telegram_bot",
        trade_uid: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Record a buy / add trade and return updated holding state.

        ``trade_uid`` (e.g. ``tg:<alert event id>:buy``) makes the write idempotent:
        the portfolio table rejects a second trade with the same uid in the same
        account (``PortfolioConflictError``), in the same transaction as the write.
        """
        sym = canonical_stock_code(symbol)
        if not sym:
            raise ValueError("股票代码不能为空")
        if price is None or float(price) <= 0:
            raise ValueError("买入价格必须大于 0")
        qty = float(quantity if (quantity is not None and float(quantity) > 0) else 1.0)
        market = _resolve_market(sym)
        currency = _currency_for_market(market)
        trade_day = get_market_today(market)

        with _POSITION_LOCK:
            account = self._get_or_create_account_for_market(market, currency)
            as_of_cutoff = _max_as_of_cutoff()
            existing_pos = self._replay_account_avg_positions(account.id, as_of_cutoff).get(sym)
            latest_open_dt = existing_pos.get("latest_trade_date") if existing_pos else None
            effective_trade_day = max(trade_day, latest_open_dt) if isinstance(latest_open_dt, date) else trade_day
            self.portfolio.record_trade(
                account_id=account.id,
                symbol=sym,
                trade_date=effective_trade_day,
                side="buy",
                quantity=qty,
                price=float(price),
                market=market,
                currency=currency,
                note=note,
                trade_uid=trade_uid,
            )
            self._safe_refresh_snapshot(account.id, effective_trade_day)
            updated = self.get_position(sym, current_price=float(price))
            updated["ok"] = True
            updated["action"] = "buy"
            updated["filled_price"] = round(float(price), 4)
            updated["filled_quantity"] = round(qty, 4)
            return updated

    def record_sell(
        self,
        symbol: str,
        price: float,
        quantity: Optional[float] = None,
        sell_ratio: Optional[float] = None,
        note: str = "telegram_bot",
        trade_uid: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Record a partial or full sell, clamping quantity to avoid oversell errors.

        ``trade_uid`` makes a button-driven sell idempotent for the whole action: if any
        account already holds a trade with this uid the sell is not split again
        (``PortfolioConflictError``). All allocations are written in one transaction;
        once committed, a failure to re-read the position does not turn into an error
        (the result carries ``position_refresh_failed=True``), so a retry never sells
        the remainder a second time.
        """
        sym = canonical_stock_code(symbol)
        if not sym:
            raise ValueError("股票代码不能为空")
        if price is None or float(price) <= 0:
            raise ValueError("卖出价格必须大于 0")

        market = _resolve_market(sym)
        currency = _currency_for_market(market)
        trade_day = get_market_today(market)
        as_of_cutoff = _max_as_of_cutoff()

        with _POSITION_LOCK:
            uid_check = getattr(self.portfolio.repo, "has_trade_uid_any_account", None)
            if trade_uid and callable(uid_check) and uid_check(trade_uid) is True:
                # 同一提醒的同一动作已在某个账户入账（例如提交后读取失败、按钮状态丢失）：不再按剩余仓位重新拆分
                raise PortfolioConflictError(f"trade_uid already recorded: {trade_uid}")
            accounts = self.portfolio.repo.list_accounts(include_inactive=False)
            holding_accounts: List[tuple] = []
            total_held = 0.0
            total_cost = 0.0
            for acc in accounts:
                acc_pos = self._replay_account_avg_positions(acc.id, as_of_cutoff).get(sym)
                if acc_pos and acc_pos["quantity"] > EPS:
                    holding_accounts.append((acc, acc_pos))
                    total_held += float(acc_pos["quantity"])
                    total_cost += float(acc_pos["total_cost"])

            if total_held <= EPS:
                return {
                    "ok": False,
                    "reason": "no_position",
                    "symbol": sym,
                    "has_position": False,
                    "status": "flat",
                    "quantity": 0.0,
                    "message": f"当前未持有 {sym}，无需记录卖出。",
                }

            prev_avg_cost = total_cost / total_held
            # 卖出前持仓所属的周期（各账户开仓批次）：补同步据此判断这笔卖出属于哪一笔持仓
            sold_epoch = "|".join(sorted({
                e for _acc, acc_pos in holding_accounts
                for e in str(acc_pos.get("position_epoch") or "").split("|") if e
            })) or None
            if sell_ratio is not None and 0 < float(sell_ratio) <= 1.0:
                target_sell = total_held * float(sell_ratio)
                # Round cleanly if shares are whole numbers > 1
                if total_held >= 2 and abs(total_held - round(total_held)) < 1e-4 and float(sell_ratio) < 1.0:
                    target_sell = max(1.0, float(round(target_sell)))
            elif quantity is None or float(quantity) <= 0:
                target_sell = total_held
            else:
                target_sell = min(float(quantity), total_held)

            # 先算好各账户分配，再在同一事务里一次写入：第二个账户失败时第一个账户也回滚，
            # 重试按同一持仓重新计算同样的分配，不会把剩余部分再卖一半
            remaining_to_sell = target_sell
            allocations: List[Dict[str, Any]] = []
            for acc, acc_pos in holding_accounts:
                if remaining_to_sell <= EPS:
                    break
                take = min(remaining_to_sell, float(acc_pos["quantity"]))
                if take <= EPS:
                    continue
                open_dt = acc_pos.get("latest_trade_date")
                effective_trade_day = max(trade_day, open_dt) if isinstance(open_dt, date) else trade_day
                allocations.append({
                    "account_id": acc.id,
                    "symbol": sym,
                    "trade_date": effective_trade_day,
                    "side": "sell",
                    "quantity": take,
                    "price": float(price),
                    "market": acc_pos.get("market", market),
                    "currency": acc_pos.get("currency", currency),
                    "note": note,
                    "trade_uid": trade_uid,
                })
                remaining_to_sell -= take
            if allocations:
                self.portfolio.record_trades_atomic(allocations)
            sold_total = sum(float(a["quantity"]) for a in allocations)
            realized_pct = round((float(price) - prev_avg_cost) / prev_avg_cost * 100.0, 2) if prev_avg_cost > 0 else None
            realized_amt = round((float(price) - prev_avg_cost) * sold_total, 2) if prev_avg_cost > 0 else None
            fill_info = {
                "ok": True,
                "filled_price": round(float(price), 4),
                "filled_quantity": round(sold_total, 4),
                "prev_avg_cost": round(prev_avg_cost, 4),
                "realized_pnl_pct": realized_pct,
                "realized_pnl_amount": realized_amt,
                "sold_position_epoch": sold_epoch,
            }
            # 以下都在提交之后：任何失败都不能让调用方以为没有入账
            try:
                for alloc in allocations:
                    self._safe_refresh_snapshot(alloc["account_id"], alloc["trade_date"])
                updated = self.get_position(sym, current_price=float(price))
            except Exception as exc:
                logger.warning("[PositionTracker] %s 卖出已入账，但读取最新仓位失败: %s", sym, exc)
                remaining = max(0.0, total_held - sold_total)
                return {
                    **fill_info,
                    "symbol": sym,
                    "action": "sell" if remaining > EPS else "clear",
                    "position_refresh_failed": True,
                    # 仅供提示用的估算值（入账前持仓减去本次卖出），不用于同步盯盘
                    "estimated_quantity": round(remaining, 4),
                    "message": str(exc),
                }
            updated.update(fill_info)
            updated["action"] = "clear" if not updated["has_position"] else "sell"
            return updated

    def clear_position(
        self,
        symbol: str,
        price: Optional[float] = None,
        note: str = "telegram_clear",
        trade_uid: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Close the entire position for *symbol* (uses current/cost price if price omitted)."""
        sym = canonical_stock_code(symbol)
        pos = self.get_position(sym)
        if not pos.get("has_position"):
            return {
                "ok": False,
                "reason": "no_position",
                "symbol": sym,
                "has_position": False,
                "status": "flat",
                "quantity": 0.0,
                "message": f"当前未持有 {sym}，已经是空仓状态。",
            }
        effective_price = float(price) if (price is not None and float(price) > 0) else 0.0
        if effective_price <= 0:
            try:
                from data_provider import DataFetcherManager

                quote = DataFetcherManager().get_realtime_quote(sym)
                effective_price = float(getattr(quote, "price", 0.0) or 0.0)
            except Exception:
                effective_price = 0.0
        if effective_price <= 0:
            effective_price = float(pos.get("avg_cost") or 1.0)
        return self.record_sell(sym, price=effective_price, sell_ratio=1.0, note=note, trade_uid=trade_uid)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _get_or_create_account_for_market(self, market: str, currency: str) -> Any:
        accounts = self.portfolio.repo.list_accounts(include_inactive=False)
        for acc in accounts:
            if (acc.market or "").lower() == market:
                return acc
        if accounts:
            return accounts[0]
        label = {"us": "美股持仓账户", "hk": "港股持仓账户", "cn": "A股持仓账户"}.get(market, "默认持仓账户")
        return self.portfolio.repo.create_account(
            name=label,
            broker="telegram_sync",
            market=market,
            base_currency=currency,
        )

    def _safe_refresh_snapshot(self, account_id: int, as_of_date: date) -> None:
        try:
            self.portfolio.get_portfolio_snapshot(
                account_id=account_id,
                as_of=max(date.today(), as_of_date, _max_as_of_cutoff() - timedelta(days=1)),
                cost_method="avg",
            )
        except Exception as exc:
            logger.debug("[PositionTracker] Snapshot cache refresh skipped: %s", exc)

    def _replay_account_avg_positions(
        self,
        account_id: int,
        as_of_date: date,
    ) -> Dict[str, Dict[str, Any]]:
        """Lightweight read-only average-cost replay (including stock splits)."""
        trades = self.portfolio.repo.list_trades(account_id, as_of=as_of_date)
        if not trades:
            return {}
        corp_actions = self.portfolio.repo.list_corporate_actions(account_id, as_of=as_of_date)

        events = []
        for row in corp_actions:
            events.append(("corp", row.effective_date, row.id, row))
        for row in trades:
            events.append(("trade", row.trade_date, row.id, row))
        priority = {"corp": 0, "trade": 1}
        events.sort(key=lambda item: (item[1], priority[item[0]], item[2]))

        states: Dict[str, Dict[str, Any]] = {}
        for kind, _, _, ev in events:
            sym = canonical_stock_code(ev.symbol)
            if not sym:
                continue
            if kind == "corp":
                if (ev.action_type or "").strip().lower() == "split_adjustment":
                    ratio = float(ev.split_ratio or 0.0)
                    st = states.get(sym)
                    if st and ratio > 0 and st["quantity"] > EPS:
                        st["quantity"] *= ratio
                continue

            qty = float(ev.quantity or 0.0)
            price = float(ev.price or 0.0)
            fee = float(ev.fee or 0.0) + float(ev.tax or 0.0)
            if qty <= 0 or price <= 0:
                continue
            st = states.setdefault(
                sym,
                {
                    "symbol": sym,
                    "market": (ev.market or _resolve_market(sym)).lower(),
                    "currency": (ev.currency or _currency_for_market(_resolve_market(sym))).upper(),
                    "quantity": 0.0,
                    "total_cost": 0.0,
                    "account_id": account_id,
                    "latest_trade_date": None,
                    "open_trade_id": None,
                },
            )
            side = (ev.side or "").strip().lower()
            if side == "buy":
                if st["quantity"] <= EPS:
                    st["open_trade_id"] = ev.id
                st["quantity"] += qty
                st["total_cost"] += qty * price + fee
                prev_dt = st.get("latest_trade_date")
                st["latest_trade_date"] = max(prev_dt, ev.trade_date) if isinstance(prev_dt, date) else ev.trade_date
            elif side == "sell":
                if st["quantity"] <= EPS:
                    continue
                take = min(qty, st["quantity"])
                avg_c = st["total_cost"] / st["quantity"]
                st["quantity"] -= take
                st["total_cost"] = max(0.0, st["total_cost"] - avg_c * take)
                prev_dt = st.get("latest_trade_date")
                st["latest_trade_date"] = max(prev_dt, ev.trade_date) if isinstance(prev_dt, date) else ev.trade_date
                if st["quantity"] <= EPS:
                    st["quantity"] = 0.0
                    st["total_cost"] = 0.0
                    st["latest_trade_date"] = None
                    st["open_trade_id"] = None

        result: Dict[str, Dict[str, Any]] = {}
        for sym, st in states.items():
            if st["quantity"] > EPS:
                st["avg_cost"] = st["total_cost"] / st["quantity"]
                if st.get("open_trade_id") is not None:
                    st["position_epoch"] = f"{account_id}:{st['open_trade_id']}"
                result[sym] = st
        return result


_TRACKER_SINGLETON: Optional[PositionTrackerService] = None


def get_position_tracker() -> PositionTrackerService:
    global _TRACKER_SINGLETON
    if _TRACKER_SINGLETON is None:
        _TRACKER_SINGLETON = PositionTrackerService()
    return _TRACKER_SINGLETON
