# -*- coding: utf-8 -*-
"""Social Sentiment Intelligence Service (Reddit / X / Polymarket via Adanos API).

Quota-safe design for free tier (250 requests / month):
1. Caches global trending lists (`reddit`, `x`, `polymarket`) for 6 hours so an
   entire 14-stock pre-market batch consumes only 3 trending calls.
2. Resolves ticker metrics from cached trending lists first; only calls the
   per-ticker Reddit report endpoint when a symbol is absent from trending, and
   caches per-ticker results for 20 hours.
3. Trips a 6-hour circuit breaker on HTTP 401/402/403/429 so quota exhaustion
   never slows down the stock analysis pipeline.
4. Emits a structured ``retail_overheated`` contrarian signal when buzz &
   bullishness reach euphoria levels, helping prevent FOMO top-buying.
"""

from __future__ import annotations

import logging
import time
from threading import RLock
from typing import Any, Dict, List, Optional, Tuple

import requests

from data_provider.us_index_mapping import is_us_stock_code

logger = logging.getLogger(__name__)

_REQUEST_TIMEOUT = 6
_TRENDING_TTL_SECONDS = 6 * 3600     # 6 hours
_TICKER_TTL_SECONDS = 20 * 3600      # 20 hours (1 call/day max per non-trending stock)
_COOLDOWN_TTL_SECONDS = 6 * 3600

_SHARED_LOCK = RLock()
_SHARED_CACHE: Dict[str, Tuple[float, Any]] = {}
_QUOTA_COOLDOWN_UNTIL: float = 0.0


def clear_social_sentiment_cache() -> None:
    """Reset module-level caches (used by unit tests)."""
    global _QUOTA_COOLDOWN_UNTIL
    with _SHARED_LOCK:
        _SHARED_CACHE.clear()
        _QUOTA_COOLDOWN_UNTIL = 0.0


def _safe_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if num != num or num in (float("inf"), float("-inf")):
        return None
    return num


class SocialSentimentService:
    """Quota-guarded Reddit / X / Polymarket sentiment fetcher for US equities."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        api_url: str = "https://api.adanos.org",
    ) -> None:
        self._api_key = (api_key or "").strip() or None
        self._api_url = (api_url or "https://api.adanos.org").strip().rstrip("/")

    @property
    def is_available(self) -> bool:
        return bool(self._api_key)

    @property
    def _headers(self) -> Dict[str, str]:
        return {
            "X-API-Key": self._api_key or "",
            "Accept": "application/json",
        }

    def _fetch_json(self, url: str, params: Optional[Dict[str, Any]] = None) -> Optional[Any]:
        global _QUOTA_COOLDOWN_UNTIL
        if not self.is_available:
            return None
        now = time.time()
        with _SHARED_LOCK:
            if now < _QUOTA_COOLDOWN_UNTIL:
                return None

        try:
            resp = requests.get(url, headers=self._headers, params=params or {}, timeout=_REQUEST_TIMEOUT)
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code == 404:
                return {"_http_404": True}
            if resp.status_code in (401, 402, 403, 429):
                with _SHARED_LOCK:
                    _QUOTA_COOLDOWN_UNTIL = time.time() + _COOLDOWN_TTL_SECONDS
                logger.info(
                    "[SocialSentiment] API 返回 HTTP %s，暂停调用 6 小时以保护配额与分析速度",
                    resp.status_code,
                )
                return None
            logger.debug("[SocialSentiment] %s 返回 HTTP %s", url, resp.status_code)
        except Exception as exc:
            logger.debug("[SocialSentiment] 请求异常 (%s): %s", url, exc)
        return None

    def _fetch_cached(
        self,
        cache_key: str,
        url: str,
        ttl_seconds: int,
        params: Optional[Dict[str, Any]] = None,
    ) -> Optional[Any]:
        now = time.time()
        with _SHARED_LOCK:
            hit = _SHARED_CACHE.get(cache_key)
            if hit and (now - hit[0]) < ttl_seconds:
                return hit[1]

        data = self._fetch_json(url, params=params)
        if data is not None:
            with _SHARED_LOCK:
                _SHARED_CACHE[cache_key] = (now, data)
        return data

    def fetch_trending_list(self, platform: str) -> List[Dict[str, Any]]:
        url = f"{self._api_url}/{platform}/stocks/v1/trending"
        raw = self._fetch_cached(f"trending:{platform}", url, _TRENDING_TTL_SECONDS, params={"limit": 100})
        if isinstance(raw, dict):
            items = raw.get("trending") if isinstance(raw.get("trending"), list) else raw.get("data")
            return [x for x in (items or []) if isinstance(x, dict)]
        if isinstance(raw, list):
            return [x for x in raw if isinstance(x, dict)]
        return []

    def fetch_reddit_report(self, ticker: str) -> Optional[Dict[str, Any]]:
        sym = ticker.upper()
        url = f"{self._api_url}/reddit/stocks/v1/report/{sym}"
        data = self._fetch_cached(f"reddit_report:{sym}", url, _TICKER_TTL_SECONDS)
        if not isinstance(data, dict) or data.get("_http_404"):
            return None
        return data

    @staticmethod
    def _find_in_trending(items: List[Dict[str, Any]], ticker: str) -> Optional[Dict[str, Any]]:
        target = ticker.upper()
        for item in items:
            code = str(item.get("ticker") or item.get("symbol") or item.get("code") or "").strip().upper()
            if code == target:
                return item
        return None

    @staticmethod
    def _coalesce(*values: Any) -> Any:
        for val in values:
            if val is not None:
                return val
        return None

    def get_ticker_sentiment(self, stock_code: str) -> Dict[str, Any]:
        """Return structured social sentiment & contrarian overheat judgment."""
        sym = (stock_code or "").strip().upper()
        if not self.is_available or not sym or not is_us_stock_code(sym):
            return {"status": "not_applicable"}

        reddit_trending = self.fetch_trending_list("reddit")
        x_trending = self.fetch_trending_list("x")
        poly_trending = self.fetch_trending_list("polymarket")

        reddit_entry = self._find_in_trending(reddit_trending, sym)
        reddit_report: Optional[Dict[str, Any]] = None
        if reddit_entry is None:
            raw_report = self.fetch_reddit_report(sym)
            if isinstance(raw_report, dict):
                reddit_report = raw_report.get("report") if isinstance(raw_report.get("report"), dict) else raw_report
                reddit_entry = reddit_report

        x_entry = self._find_in_trending(x_trending, sym)
        poly_entry = self._find_in_trending(poly_trending, sym)

        if not reddit_entry and not x_entry and not poly_entry:
            return {"status": "empty", "symbol": sym}

        r_buzz = _safe_float(self._coalesce((reddit_entry or {}).get("buzz_score"), (reddit_entry or {}).get("buzz")))
        r_sent = _safe_float(self._coalesce((reddit_entry or {}).get("sentiment_score"), (reddit_entry or {}).get("sentiment")))
        r_mentions = self._coalesce((reddit_entry or {}).get("total_mentions"), (reddit_entry or {}).get("mentions"))
        r_trend = str((reddit_entry or {}).get("trend") or "")

        x_buzz = _safe_float(self._coalesce((x_entry or {}).get("buzz_score"), (x_entry or {}).get("buzz")))
        x_sent = _safe_float(self._coalesce((x_entry or {}).get("sentiment_score"), (x_entry or {}).get("sentiment")))

        p_buzz = _safe_float(self._coalesce((poly_entry or {}).get("buzz_score"), (poly_entry or {}).get("buzz")))
        p_sent = _safe_float(self._coalesce((poly_entry or {}).get("sentiment_score"), (poly_entry or {}).get("sentiment")))

        if all(v is None for v in (r_buzz, r_sent, x_buzz, x_sent, p_buzz, p_sent)):
            return {"status": "empty", "symbol": sym}

        max_buzz = max([b for b in (r_buzz, x_buzz, p_buzz) if b is not None], default=0.0)
        avg_sent_vals = [s for s in (r_sent, x_sent, p_sent) if s is not None]
        avg_sent = (sum(avg_sent_vals) / len(avg_sent_vals)) if avg_sent_vals else 0.0

        retail_overheated = bool(max_buzz >= 78.0 and avg_sent >= 0.30)
        retail_capitulation = bool(max_buzz >= 60.0 and avg_sent <= -0.30)

        if retail_overheated:
            contrarian_label = "散户极度狂热（Reddit/X热度爆表，警惕短线情绪见顶，严禁冲高追涨）"
        elif retail_capitulation:
            contrarian_label = "散户恐慌宣泄（负面情绪集中释放，若盘中不破支撑可关注左侧企稳）"
        elif max_buzz >= 55.0:
            contrarian_label = "社交讨论活跃，情绪温和偏多" if avg_sent >= 0 else "社交讨论活跃，多空分歧较大"
        else:
            contrarian_label = "散户讨论度常规，未见明显拥挤交易"

        return {
            "status": "ok",
            "symbol": sym,
            "reddit_buzz": r_buzz,
            "reddit_sentiment": r_sent,
            "reddit_mentions": r_mentions,
            "reddit_trend": r_trend,
            "x_buzz": x_buzz,
            "x_sentiment": x_sent,
            "polymarket_buzz": p_buzz,
            "polymarket_sentiment": p_sent,
            "max_buzz": round(max_buzz, 1),
            "avg_sentiment": round(avg_sent, 3),
            "retail_overheated": retail_overheated,
            "retail_capitulation": retail_capitulation,
            "contrarian_label": contrarian_label,
        }

    def format_for_prompt(self, stock_code: str) -> Optional[str]:
        data = self.get_ticker_sentiment(stock_code)
        if data.get("status") != "ok":
            return None
        parts = [f"- 综合判定：{data['contrarian_label']}"]
        if data.get("reddit_buzz") is not None:
            m_txt = f"，7日提及 {data['reddit_mentions']} 次" if data.get("reddit_mentions") is not None else ""
            t_txt = f"（趋势 {data['reddit_trend']}）" if data.get("reddit_trend") else ""
            parts.append(
                f"- Reddit 社区：热度 {data['reddit_buzz']}/100{t_txt}，情绪分 {data.get('reddit_sentiment', 'N/A')}{m_txt}"
            )
        if data.get("x_buzz") is not None:
            parts.append(f"- X (Twitter)：热度 {data['x_buzz']}/100，情绪分 {data.get('x_sentiment', 'N/A')}")
        if data.get("polymarket_buzz") is not None:
            parts.append(f"- Polymarket 预测市场：热度 {data['polymarket_buzz']}/100，情绪 {data.get('polymarket_sentiment', 'N/A')}")
        return "\n".join(parts)
