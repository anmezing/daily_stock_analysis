# -*- coding: utf-8 -*-
"""
AlpacaFetcher — 美股官方高速行情数据源（API 优先链 P1，免费档 200 calls/min）

数据源：Alpaca Market Data REST API v2 (https://data.alpaca.markets/v2)
限流：Basic 免费档（含 Paper 模拟盘 Key）200 calls/min，无月度总上限
市场：仅美股个股/ETF（不支持港股、A 股及 ^GSPC 等无成交指数）

核心策略：
1. 历史日线（1Day）：优先请求截至当前时刻 16 分钟前的官方全美合并 SIP 复权日线（免费档合法支持），
   获取 100% 全市场真实成交量；若套餐或时间窗口返回 403/422 或当日无数据，无缝降级为 IEX 实时流。
2. 实时快照（Snapshot）：单次请求 `/v2/stocks/{symbol}/snapshot?feed=iex` 获取最新成交价、当日开高低收与昨收；
   兼容盘前/盘后时段（自动校验 dailyBar 所属美东交易日，避免把昨日收盘高低点误算进今日振幅）。
"""

from __future__ import annotations

import logging
import os
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from .base import (
    BaseFetcher,
    DataFetchError,
    DataSourceUnavailableError,
    STANDARD_COLUMNS,
    canonical_stock_code,
)
from .realtime_types import RealtimeSource, UnifiedRealtimeQuote, safe_float, safe_int
from .us_index_mapping import is_us_index_code, is_us_stock_code

logger = logging.getLogger(__name__)

_ALPACA_DATA_URL = "https://data.alpaca.markets/v2"
_NY_TZ = ZoneInfo("America/New_York")


def _extract_clean_str(value: Any) -> str:
    """Only accept genuine non-empty strings (ignores unittest MagicMock attributes)."""
    if isinstance(value, str):
        return value.strip()
    return ""


def _resolve_alpaca_credentials(config: Any = None) -> Tuple[str, str]:
    """Safely extract (api_key, api_secret) from Config without leaking host env into mocked tests."""
    cfg = config
    if cfg is None:
        from src.config import get_config

        cfg = get_config()

    is_mock_cfg = type(cfg).__module__.startswith("unittest.mock")
    key = _extract_clean_str(getattr(cfg, "alpaca_api_key", None))
    secret = _extract_clean_str(getattr(cfg, "alpaca_api_secret", None))

    if not is_mock_cfg:
        if not key and getattr(cfg, "alpaca_api_key", None) is None:
            key = _extract_clean_str(os.getenv("ALPACA_API_KEY"))
        if not secret and getattr(cfg, "alpaca_api_secret", None) is None:
            secret = _extract_clean_str(os.getenv("ALPACA_API_SECRET"))

    return key, secret


class AlpacaFetcher(BaseFetcher):
    """Alpaca Markets 美股日线与实时行情高优适配器（默认 Priority 1）。"""

    name = "AlpacaFetcher"
    priority = int(os.getenv("ALPACA_PRIORITY", "1"))
    RATE_LIMIT_COOLDOWN_SECONDS = 60
    # Snapshot 不含 PE/PB/总市值/换手率等补充估值字段，避免主源成功后多打一次无效补充请求
    provides_quote_supplements = False

    def __init__(self) -> None:
        key, secret = _resolve_alpaca_credentials()
        self._api_key: str = key
        self._api_secret: str = secret
        self._cooldown_until: float = 0.0
        self._auth_failed: bool = False
        if not (self._api_key and self._api_secret):
            logger.debug("[AlpacaFetcher] 未配置 ALPACA_API_KEY / ALPACA_API_SECRET，数据源不参与链路")

    def is_api_ready(self) -> bool:
        """是否已具备可用凭证（供 DataFetcherManager 组装美股链路时判断）。"""
        return bool(self._api_key and self._api_secret and not self._auth_failed)

    def is_temporarily_unavailable(self) -> bool:
        """认证失败或处于 429 限流冷却期内时暂时退出链路。"""
        return self._auth_failed or (time.time() < self._cooldown_until)

    def supports_code(self, stock_code: str) -> bool:
        """仅支持美股个股与美股 ETF（排除港股、A 股与美股指数）。"""
        sym = canonical_stock_code(stock_code)
        if not sym or is_us_index_code(sym):
            return False
        return is_us_stock_code(sym)

    def _headers(self) -> Dict[str, str]:
        return {
            "APCA-API-KEY-ID": self._api_key,
            "APCA-API-SECRET-KEY": self._api_secret,
            "Accept": "application/json",
        }

    def _request_json(
        self,
        path: str,
        params: Dict[str, Any],
        *,
        timeout: int = 10,
        allow_403_422: bool = False,
    ) -> Optional[Dict[str, Any]]:
        if not (self._api_key and self._api_secret):
            raise DataSourceUnavailableError("[Alpaca] 未配置 ALPACA_API_KEY / ALPACA_API_SECRET")
        if self.is_temporarily_unavailable():
            raise DataSourceUnavailableError("[Alpaca] 数据源处于冷却或凭证禁用状态")

        url = f"{_ALPACA_DATA_URL}/{path.lstrip('/')}"
        try:
            resp = requests.get(url, headers=self._headers(), params=params, timeout=timeout)
        except requests.RequestException as exc:
            raise DataFetchError(f"[Alpaca] 网络请求异常 ({path}): {exc}") from exc

        if resp.status_code == 429:
            self._cooldown_until = time.time() + self.RATE_LIMIT_COOLDOWN_SECONDS
            raise DataSourceUnavailableError("[Alpaca] 触发限流 (HTTP 429)，自动冷却 60s")

        if resp.status_code == 401:
            self._auth_failed = True
            raise DataSourceUnavailableError("[Alpaca] API Key 或 Secret 认证失败 (HTTP 401)，本次运行已自动禁用")

        if resp.status_code in (403, 422) and allow_403_422:
            return None

        if resp.status_code == 403:
            raise DataSourceUnavailableError(f"[Alpaca] 接口权限受限 (HTTP 403): {path}")

        if resp.status_code != 200:
            snippet = (resp.text or "")[:160]
            raise DataFetchError(f"[Alpaca] HTTP {resp.status_code} ({path}): {snippet}")

        try:
            data = resp.json()
        except ValueError as exc:
            raise DataFetchError(f"[Alpaca] JSON 解析失败 ({path}): {exc}") from exc
        return data if isinstance(data, dict) else {}

    def _fetch_daily_bars_with_feed(
        self,
        symbol: str,
        start_iso: str,
        end_iso: str,
        *,
        feed: str,
        allow_403_422: bool,
    ) -> List[Dict[str, Any]]:
        bars: List[Dict[str, Any]] = []
        page_token: Optional[str] = None
        for _ in range(3):
            params: Dict[str, Any] = {
                "timeframe": "1Day",
                "start": start_iso,
                "end": end_iso,
                "limit": 10000,
                "adjustment": "split",
                "feed": feed,
            }
            if page_token:
                params["page_token"] = page_token
            payload = self._request_json(
                f"stocks/{symbol}/bars",
                params,
                timeout=10,
                allow_403_422=allow_403_422,
            )
            if not payload:
                break
            chunk = payload.get("bars") or []
            if isinstance(chunk, list):
                bars.extend(b for b in chunk if isinstance(b, dict))
            page_token = payload.get("next_page_token")
            if not page_token:
                break
        return bars

    def _has_bars_in_window(
        self,
        bars: List[Dict[str, Any]],
        start_dt: date,
        end_dt: date,
    ) -> bool:
        for bar in bars:
            if not isinstance(bar, dict):
                continue
            bar_d = self._parse_ny_date(bar.get("t"))
            if bar_d is not None and start_dt <= bar_d <= end_dt:
                return True
        return False

    def _fetch_raw_data(self, stock_code: str, start_date: str, end_date: str) -> pd.DataFrame:
        sym = canonical_stock_code(stock_code)
        if not self.supports_code(sym):
            raise DataFetchError(f"[Alpaca] 不支持的市场代码: {stock_code}")

        try:
            start_dt = datetime.strptime(start_date, "%Y-%m-%d").date()
            end_dt = datetime.strptime(end_date, "%Y-%m-%d").date()
        except ValueError as exc:
            raise DataFetchError(f"[Alpaca] 日期格式无效 ({start_date} ~ {end_date}): {exc}") from exc

        # 多向前取 5 个自然日以便首行 pct_chg 能衔接上一交易日收盘价
        query_start_dt = datetime(start_dt.year, start_dt.month, start_dt.day, tzinfo=timezone.utc) - timedelta(days=5)
        query_start = query_start_dt.strftime("%Y-%m-%dT00:00:00Z")
        now_utc = datetime.now(timezone.utc)
        requested_end_utc = datetime(end_dt.year, end_dt.month, end_dt.day, 23, 59, 59, tzinfo=timezone.utc)

        # 优先取 SIP 全市场合并日线（免费档要求 end 至少早于当前时刻 15 分钟）
        sip_cutoff_utc = now_utc - timedelta(minutes=16)
        sip_end_utc = min(requested_end_utc, sip_cutoff_utc)
        bars: List[Dict[str, Any]] = []
        if sip_end_utc > query_start_dt:
            bars = self._fetch_daily_bars_with_feed(
                sym,
                query_start,
                sip_end_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                feed="sip",
                allow_403_422=True,
            )

        # 若 SIP 受限或请求区间内无任何有效日线（例如开盘前 16 分钟单日请求），回退 IEX
        if not self._has_bars_in_window(bars, start_dt, end_dt):
            iex_end_utc = min(requested_end_utc, now_utc)
            if iex_end_utc <= query_start_dt:
                iex_end_utc = requested_end_utc
            iex_bars = self._fetch_daily_bars_with_feed(
                sym,
                query_start,
                iex_end_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                feed="iex",
                allow_403_422=False,
            )
            if iex_bars:
                bars = iex_bars

        if not self._has_bars_in_window(bars, start_dt, end_dt):
            raise DataFetchError(f"[Alpaca] 指定区间未返回日线数据 symbol={sym} ({start_date} ~ {end_date})")

        df = pd.DataFrame(bars)
        df["_requested_start"] = start_date
        df["_requested_end"] = end_date
        return df

    def _normalize_data(self, df: pd.DataFrame, stock_code: str) -> pd.DataFrame:
        if df is None or df.empty:
            return pd.DataFrame(columns=["code"] + STANDARD_COLUMNS)

        sym = canonical_stock_code(stock_code)
        work = df.copy()
        req_start = str(work["_requested_start"].iloc[0]) if "_requested_start" in work.columns else None
        req_end = str(work["_requested_end"].iloc[0]) if "_requested_end" in work.columns else None

        try:
            ts_ny = pd.to_datetime(work["t"], utc=True, errors="coerce", format="ISO8601").dt.tz_convert(_NY_TZ)
        except TypeError:
            ts_ny = pd.to_datetime(work["t"], utc=True, errors="coerce").dt.tz_convert(_NY_TZ)
        work["date"] = ts_ny.dt.date
        work = work[work["date"].notna()].copy()
        if work.empty:
            return pd.DataFrame(columns=["code"] + STANDARD_COLUMNS)

        work = work.rename(
            columns={
                "o": "open",
                "h": "high",
                "l": "low",
                "c": "close",
                "v": "volume",
            }
        )
        for col in ("open", "high", "low", "close", "volume"):
            work[col] = pd.to_numeric(work[col], errors="coerce")

        work = work.sort_values("date").drop_duplicates(subset=["date"], keep="last").reset_index(drop=True)
        work["pct_chg"] = (work["close"].pct_change() * 100.0).fillna(0.0).round(2)

        vwap_col = pd.to_numeric(work["vw"], errors="coerce") if "vw" in work.columns else pd.Series(dtype=float)
        if not vwap_col.empty and len(vwap_col) == len(work):
            eff_price = vwap_col.where(vwap_col > 0, work["close"])
        else:
            eff_price = work["close"]
        work["amount"] = (work["volume"].fillna(0.0) * eff_price.fillna(0.0)).round(2)
        work["code"] = sym

        if req_start:
            start_d = datetime.strptime(req_start, "%Y-%m-%d").date()
            work = work[work["date"] >= start_d]
        if req_end:
            end_d = datetime.strptime(req_end, "%Y-%m-%d").date()
            work = work[work["date"] <= end_d]
        work = work.reset_index(drop=True)

        # Sanitize off-hours bad prints on the latest recent daily bar (e.g. MU 2026-12-21 low=700.00 when
        # regular session 09:30–16:00 ET traded 781.66–795.00): only inspect recent bars (within 5 days of ET today)
        # outside active regular hours so historical backfills and live intraday breakouts are never affected.
        if not work.empty:
            last_idx = work.index[-1]
            bar_date = work.at[last_idx, "date"]
            now_ny_chk = datetime.now(_NY_TZ)
            now_mod_chk = now_ny_chk.hour * 60 + now_ny_chk.minute
            is_live_regular_bar = bool(
                bar_date == now_ny_chk.date()
                and now_ny_chk.weekday() < 5
                and (9 * 60 + 30) <= now_mod_chk < (16 * 60)
            )
            is_recent_bar = isinstance(bar_date, date) and abs((now_ny_chk.date() - bar_date).days) <= 5
            if is_recent_bar and not is_live_regular_bar:
                l_open = safe_float(work.at[last_idx, "open"])
                l_high = safe_float(work.at[last_idx, "high"])
                l_low = safe_float(work.at[last_idx, "low"])
                l_close = safe_float(work.at[last_idx, "close"])
                l_vwap = safe_float(work.at[last_idx, "vw"]) if "vw" in work.columns else None
                body_anchors = [v for v in (l_open, l_close, l_vwap) if v is not None and v > 0]
                if body_anchors and l_high is not None and l_low is not None:
                    body_min = min(body_anchors)
                    body_max = max(body_anchors)
                    suspect_wick = (
                        (body_min > 0 and (body_min - l_low) / body_min >= 0.06)
                        or (body_max > 0 and (l_high - body_max) / body_max >= 0.06)
                    )
                    if suspect_wick:
                        try:
                            from src.core.us_intraday_metrics import fetch_us_extended_snapshot

                            ext_snap = fetch_us_extended_snapshot(sym)
                            bar_iso = str(bar_date)
                            if (
                                isinstance(ext_snap, dict)
                                and ext_snap.get("status") == "ok"
                                and ext_snap.get("has_regular")
                                and str(ext_snap.get("session_date") or "")[:10] == bar_iso
                            ):
                                reg_o = safe_float(ext_snap.get("regular_open"))
                                reg_h = safe_float(ext_snap.get("regular_high"))
                                reg_l = safe_float(ext_snap.get("regular_low"))
                                reg_c = safe_float(ext_snap.get("regular_price"))
                                reg_anchors = [v for v in (reg_o, reg_c, l_open, l_close) if v is not None and v > 0]
                                if reg_l and reg_l > 0 and l_low < reg_l * 0.985:
                                    clamped_low = min([reg_l] + reg_anchors) if reg_anchors else reg_l
                                    logger.warning(
                                        "[AlpacaFetcher] 修正 %s (%s) 日线异常下影坏点: raw_low=%.2f -> regular_low=%.2f",
                                        sym,
                                        bar_iso,
                                        l_low,
                                        clamped_low,
                                    )
                                    work.at[last_idx, "low"] = round(clamped_low, 4)
                                if reg_h and reg_h > 0 and l_high > reg_h * 1.015:
                                    clamped_high = max([reg_h] + reg_anchors) if reg_anchors else reg_h
                                    logger.warning(
                                        "[AlpacaFetcher] 修正 %s (%s) 日线异常上影坏点: raw_high=%.2f -> regular_high=%.2f",
                                        sym,
                                        bar_iso,
                                        l_high,
                                        clamped_high,
                                    )
                                    work.at[last_idx, "high"] = round(clamped_high, 4)
                        except Exception as exc:
                            logger.debug("[AlpacaFetcher] %s 正规盘高低点校验跳过: %s", sym, exc)

        keep = ["code"] + STANDARD_COLUMNS
        return work[[col for col in keep if col in work.columns]].reset_index(drop=True)

    @staticmethod
    def _parse_ny_datetime(ts_raw: Any) -> Optional[datetime]:
        if not ts_raw or not isinstance(ts_raw, str):
            return None
        try:
            dt = pd.to_datetime(ts_raw, utc=True)
            if pd.isna(dt):
                return None
            return dt.floor("us").tz_convert(_NY_TZ).to_pydatetime()
        except Exception:
            return None

    @classmethod
    def _parse_ny_date(cls, ts_raw: Any) -> Optional[date]:
        dt = cls._parse_ny_datetime(ts_raw)
        return dt.date() if dt is not None else None

    def get_realtime_quote(self, stock_code: str) -> Optional[UnifiedRealtimeQuote]:
        if not self.is_api_ready() or not self.supports_code(stock_code):
            return None

        sym = canonical_stock_code(stock_code)
        try:
            data = self._request_json(
                f"stocks/{sym}/snapshot",
                {"feed": "iex"},
                timeout=8,
            )
        except Exception as exc:
            logger.debug("[AlpacaFetcher] 实时快照获取失败 symbol=%s: %s", sym, exc)
            return None

        if not data:
            return None

        latest_trade = data.get("latestTrade") if isinstance(data.get("latestTrade"), dict) else {}
        daily_bar = data.get("dailyBar") if isinstance(data.get("dailyBar"), dict) else {}
        prev_daily = data.get("prevDailyBar") if isinstance(data.get("prevDailyBar"), dict) else {}

        now_ny = datetime.now(_NY_TZ)
        today_ny = now_ny.date()
        now_mod = now_ny.hour * 60 + now_ny.minute
        daily_date = self._parse_ny_date(daily_bar.get("t"))
        trade_dt_ny = self._parse_ny_datetime(latest_trade.get("t"))
        trade_date = trade_dt_ny.date() if trade_dt_ny is not None else None
        trade_mod = (trade_dt_ny.hour * 60 + trade_dt_ny.minute) if trade_dt_ny is not None else None

        trade_price = safe_float(latest_trade.get("p"))
        daily_close = safe_float(daily_bar.get("c"))

        if daily_date == today_ny:
            # 今日正规盘已生成 dailyBar：仅在正规盘时段内采用盘中最新逐笔成交价；
            # 16:00 ET 收盘后保持正规盘收盘 OHLC 自洽（盘后跳空由 extended_session 独立承载）
            is_regular_trade = bool(
                trade_date == today_ny
                and trade_mod is not None
                and (9 * 60 + 30) <= trade_mod < (16 * 60)
            )
            if now_mod < (16 * 60) and is_regular_trade and trade_price and trade_price > 0:
                price = trade_price
            else:
                price = daily_close if (daily_close and daily_close > 0) else trade_price
            open_price = safe_float(daily_bar.get("o"))
            high = safe_float(daily_bar.get("h"))
            low = safe_float(daily_bar.get("l"))
            if price and price > 0:
                if high is not None:
                    high = max(high, price)
                if low is not None:
                    low = min(low, price)
            volume = safe_int(daily_bar.get("v"))
            vwap = safe_float(daily_bar.get("vw"))
            pre_close = safe_float(prev_daily.get("c"))
        else:
            # 盘前或周末/节假日：dailyBar 属于上一交易日，其收盘价即为今日昨收基准
            if trade_date == today_ny and trade_price and trade_price > 0:
                price = trade_price
                pre_close = daily_close or safe_float(prev_daily.get("c"))
                open_price = None
                high = None
                low = None
                volume = None
                vwap = None
            else:
                price = daily_close or trade_price
                open_price = safe_float(daily_bar.get("o"))
                high = safe_float(daily_bar.get("h"))
                low = safe_float(daily_bar.get("l"))
                if price and price > 0:
                    if high is not None:
                        high = max(high, price)
                    if low is not None:
                        low = min(low, price)
                volume = safe_int(daily_bar.get("v"))
                vwap = safe_float(daily_bar.get("vw"))
                pre_close = safe_float(prev_daily.get("c"))

        if not price or price <= 0:
            return None

        change_amount = None
        change_pct = None
        if pre_close and pre_close > 0:
            change_amount = round(price - pre_close, 4)
            change_pct = round((price - pre_close) / pre_close * 100.0, 2)

        amplitude = None
        if high and low and pre_close and pre_close > 0 and high >= low:
            amplitude = round((high - low) / pre_close * 100.0, 2)

        amount = None
        if volume and volume > 0:
            eff_vw = vwap if (vwap and vwap > 0) else price
            amount = round(float(volume) * float(eff_vw), 2)

        return UnifiedRealtimeQuote(
            code=sym,
            source=RealtimeSource.ALPACA,
            price=round(price, 4),
            change_pct=change_pct,
            change_amount=change_amount,
            volume=volume,
            amount=amount,
            amplitude=amplitude,
            open_price=open_price,
            high=high,
            low=low,
            pre_close=pre_close,
        )
