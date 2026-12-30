# -*- coding: utf-8 -*-
"""US Market Intelligence, Institutional Signals, Sector Risk & Position Sizing.

Consolidates five zero-cost / fail-open enhancements for US equities:
1. Finnhub Free Institutional Trio (reusing existing multi-key ``FINNHUB_API_KEYS``):
   - ``/calendar/earnings``: exact BMO/AMC release timing + EPS/Revenue Beat/Miss %
   - ``/stock/recommendation``: Wall Street Buy/Hold/Sell consensus & month-over-month shift
   - ``/stock/insider-sentiment``: executive MSPR net insider buying vs cashing out
2. Alpaca Markets Free Real-Time Extended 5m Bars (optional ``ALPACA_API_KEY`` +
   ``ALPACA_API_SECRET``, IEX feed 200 req/min) as dual-source hot-standby for ``yfinance``.
3. US Macro High-Risk Bomb Calendar (FOMC rate decisions, BLS CPI / NFP release days,
   plus optional ``FRED_API_KEY`` official release calendar & 10Y-2Y yield curve spread).
4. CNN Fear & Greed Index (with automatic VIX + QQQ deterministic proxy fallback when
   cloud datacenter IPs are blocked).
5. US Sector Concentration Guard & Stop-Distance Risk-Based Share Calculator.
"""

from __future__ import annotations

import calendar
import logging
import time
from datetime import date, datetime, timedelta, timezone
from threading import RLock
from typing import Any, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from data_provider.base import canonical_stock_code
from data_provider.us_index_mapping import is_us_stock_code

logger = logging.getLogger(__name__)

_NY_TZ = ZoneInfo("America/New_York")
_FINNHUB_BASE_URL = "https://finnhub.io/api/v1"
_ALPACA_DATA_URL = "https://data.alpaca.markets/v2"
_FRED_BASE_URL = "https://api.stlouisfed.org/fred"
_CNN_FG_URL = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"

_CACHE_LOCK = RLock()
_INST_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_MACRO_CAL_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_FG_CACHE: Tuple[float, Dict[str, Any]] = (0.0, {})
_FH_KEY_IDX: int = 0
_FH_KEY_COOLDOWN: Dict[str, float] = {}
_ALPACA_5M_COOLDOWN_UNTIL: float = 0.0

# Published Federal Reserve FOMC Rate Decision announcement days (14:00 ET)
_FOMC_DECISION_DATES = {
    # 2025
    "2025-01-29", "2025-03-19", "2025-05-07", "2025-06-18",
    "2025-07-30", "2025-09-17", "2025-10-29", "2025-12-10",
    # 2026
    "2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17",
    "2026-07-29", "2026-09-16", "2026-10-28", "2026-12-09",
    # 2027
    "2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09",
    "2027-07-28", "2027-09-15", "2027-10-27", "2027-12-08",
}

# FRED official release_id -> event label
# NOTE: Do NOT include release_id=101 ("FOMC Press Release"): FRED updates daily
# target-rate series (DFEDTARU/DFEDTARL) under rid=101 on every business day.
# Actual 8x/year FOMC rate decision days are covered by _FOMC_DECISION_DATES above.
_FRED_HIGH_IMPACT_RELEASES: Dict[int, Tuple[str, str]] = {
    10: ("美国 CPI 通胀数据", "08:30 ET"),
    50: ("美国非农就业报告 (NFP)", "08:30 ET"),
    54: ("美国 PCE 核心通胀数据", "08:30 ET"),
    53: ("美国 GDP 初值/修正值", "08:30 ET"),
}

# Built-in US sector buckets for instant correlation / concentration risk control
_US_SECTOR_MAP: Dict[str, Tuple[str, str]] = {
    # AI & Semiconductor Hardware Chain (high beta, ~0.8+ correlation)
    **{
        sym: ("semiconductor_ai_hw", "AI与半导体硬件")
        for sym in (
            "NVDA", "AMD", "AVGO", "TSM", "ASML", "MU", "SNDK", "LITE", "DELL",
            "INTC", "QCOM", "ARM", "MRVL", "SMCI", "AMAT", "LRCX", "KLAC", "ON",
            "TXN", "ADI", "NXPI", "WDC", "STX", "HPE", "ANET", "VRT", "COHR",
            "CIEN", "MPWR", "TER", "ENTG", "SOXX", "SMH",
        )
    },
    # Mega-Cap Tech / Cloud / Internet / SaaS
    **{
        sym: ("big_tech_cloud", "科技互联网与软件")
        for sym in (
            "AAPL", "MSFT", "GOOGL", "GOOG", "META", "AMZN", "NFLX", "ORCL",
            "CRM", "ADBE", "NOW", "PLTR", "SNOW", "PANW", "CRWD", "DDOG", "ZS",
            "NET", "UBER", "SHOP", "APP", "SPOT", "RDDT", "IBM", "CSCO",
        )
    },
    # EV / Autonomous / Clean Energy
    **{
        sym: ("ev_clean_energy", "智能电车与新能源")
        for sym in ("TSLA", "RIVN", "LCID", "NIO", "XPEV", "LI", "ENPH", "FSLR", "CEG", "VST")
    },
    # Financials / Fintech / Crypto-linked
    **{
        sym: ("financials_fintech", "金融与金融科技")
        for sym in ("JPM", "BAC", "GS", "MS", "WFC", "C", "BLK", "V", "MA", "PYPL", "SQ", "COIN", "HOOD", "SOFI")
    },
    # Healthcare / Pharma
    **{
        sym: ("healthcare_biotech", "医药与生物科技")
        for sym in ("LLY", "NVO", "UNH", "JNJ", "ABBV", "MRK", "PFE", "AMGN", "ISRG", "TMO", "VRTX")
    },
    # Energy / Commodities
    **{
        sym: ("energy_commodities", "能源与大宗资源")
        for sym in ("XOM", "CVX", "COP", "SLB", "OXY", "FCX", "NEM")
    },
}


def clear_us_intelligence_caches() -> None:
    """Clear module-level caches (used by unit tests)."""
    global _FG_CACHE, _ALPACA_5M_COOLDOWN_UNTIL
    with _CACHE_LOCK:
        _INST_CACHE.clear()
        _MACRO_CAL_CACHE.clear()
        _FH_KEY_COOLDOWN.clear()
        _FG_CACHE = (0.0, {})
        _ALPACA_5M_COOLDOWN_UNTIL = 0.0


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


# ---------------------------------------------------------------------------
# 1. Finnhub Free Institutional Signals (Earnings Beat/Miss, Ratings, Insiders)
# ---------------------------------------------------------------------------

def _resolve_finnhub_keys(explicit_keys: Optional[Sequence[str]] = None) -> List[str]:
    if explicit_keys is not None:
        return [k.strip() for k in explicit_keys if k and k.strip()]
    try:
        from src.config import get_config

        cfg = get_config()
        keys = list(getattr(cfg, "finnhub_api_keys", None) or [])
        if not keys:
            single = getattr(cfg, "finnhub_api_key", None)
            if single:
                keys = [single]
        return list(dict.fromkeys(k.strip() for k in keys if k and k.strip()))
    except Exception:
        return []


def _finnhub_get_json(
    path: str,
    params: Dict[str, Any],
    keys: List[str],
    timeout: float = 7.0,
) -> Optional[Any]:
    global _FH_KEY_IDX
    if not keys:
        return None
    now = time.time()
    total = len(keys)
    for _ in range(total):
        with _CACHE_LOCK:
            key = None
            for offset in range(total):
                idx = (_FH_KEY_IDX + offset) % total
                cand = keys[idx]
                if _FH_KEY_COOLDOWN.get(cand, 0.0) <= now:
                    _FH_KEY_IDX = (idx + 1) % total
                    key = cand
                    break
        if not key:
            return None
        try:
            resp = requests.get(
                f"{_FINNHUB_BASE_URL}/{path}",
                params={**params, "token": key},
                timeout=timeout,
            )
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code == 429:
                with _CACHE_LOCK:
                    _FH_KEY_COOLDOWN[key] = time.time() + 60.0
                continue
            if resp.status_code in (401, 403):
                return None
        except Exception as exc:
            logger.debug("[USIntel] Finnhub %s 请求异常: %s", path, exc)
            return None
    return None


def summarize_finnhub_institutional_payloads(
    symbol: str,
    *,
    today_et: date,
    earnings_raw: Any,
    recommendations_raw: Any,
    insider_raw: Any,
) -> Dict[str, Any]:
    """Pure parser for Finnhub institutional responses (100% deterministic & unit-testable)."""
    sym = canonical_stock_code(symbol)
    out: Dict[str, Any] = {
        "status": "empty",
        "symbol": sym,
        "earnings": None,
        "analyst_consensus": None,
        "insider_sentiment": None,
        "is_earnings_today": False,
        "is_afterhours_earnings_today": False,
        "insider_cashing_out": False,
    }

    # --- A. Earnings Calendar & Beat/Miss ---
    cal_items = (
        earnings_raw.get("earningsCalendar")
        if isinstance(earnings_raw, dict)
        else (earnings_raw if isinstance(earnings_raw, list) else [])
    ) or []
    valid_earnings: List[Tuple[date, Dict[str, Any]]] = []
    for item in cal_items:
        if not isinstance(item, dict):
            continue
        item_sym = str(item.get("symbol") or sym).strip().upper()
        if item_sym and item_sym != sym:
            continue
        try:
            d_obj = date.fromisoformat(str(item.get("date") or "")[:10])
            valid_earnings.append((d_obj, item))
        except ValueError:
            continue

    if valid_earnings:
        valid_earnings.sort(key=lambda pair: abs((pair[0] - today_et).days))
        e_date, e_item = valid_earnings[0]
        days_diff = (e_date - today_et).days
        hour_code = str(e_item.get("hour") or "").strip().lower()
        hour_label = {
            "bmo": "盘前发布 (BMO)",
            "amc": "盘后发布 (AMC)",
            "dmh": "盘中发布",
        }.get(hour_code, "时段待定")

        eps_est = _safe_float(e_item.get("epsEstimate"))
        eps_act = _safe_float(e_item.get("epsActual"))
        rev_est = _safe_float(e_item.get("revenueEstimate"))
        rev_act = _safe_float(e_item.get("revenueActual"))

        eps_surprise_pct: Optional[float] = None
        if eps_act is not None and eps_est is not None and abs(eps_est) > 1e-6:
            eps_surprise_pct = round((eps_act - eps_est) / abs(eps_est) * 100.0, 2)

        rev_surprise_pct: Optional[float] = None
        if rev_act is not None and rev_est is not None and rev_est > 0:
            rev_surprise_pct = round((rev_act - rev_est) / rev_est * 100.0, 2)

        verdict = None
        if eps_surprise_pct is not None:
            if eps_surprise_pct >= 3.0 and (rev_surprise_pct is None or rev_surprise_pct >= 0):
                verdict = "业绩双超预期 (Beat)" if rev_surprise_pct is not None else "EPS超预期 (Beat)"
            elif eps_surprise_pct < -2.0 or (rev_surprise_pct is not None and rev_surprise_pct < -2.0):
                verdict = "业绩不及预期 (Miss)"
            else:
                verdict = "业绩基本符合预期"
        elif eps_act is not None and eps_est is not None:
            diff_eps = eps_act - eps_est
            if diff_eps >= 0.02 and (rev_surprise_pct is None or rev_surprise_pct >= 0):
                verdict = "EPS超预期 (Beat)"
            elif diff_eps <= -0.02 or (rev_surprise_pct is not None and rev_surprise_pct < -2.0):
                verdict = "业绩不及预期 (Miss)"
            else:
                verdict = "业绩基本符合预期"

        out["is_earnings_today"] = days_diff in (0, -1) and (days_diff == 0 or eps_act is not None)
        out["is_afterhours_earnings_today"] = bool(days_diff == 0 and hour_code != "bmo")
        out["earnings"] = {
            "date": e_date.isoformat(),
            "days_from_today": days_diff,
            "hour": hour_code,
            "hour_label": hour_label,
            "eps_estimate": eps_est,
            "eps_actual": eps_act,
            "eps_surprise_pct": eps_surprise_pct,
            "revenue_estimate": rev_est,
            "revenue_actual": rev_act,
            "revenue_surprise_pct": rev_surprise_pct,
            "verdict": verdict,
        }

    # --- B. Wall Street Analyst Recommendations ---
    rec_list = [r for r in (recommendations_raw or []) if isinstance(r, dict)] if isinstance(recommendations_raw, list) else []
    if rec_list:
        rec_list.sort(key=lambda r: str(r.get("period") or ""), reverse=True)
        latest = rec_list[0]
        sb = int(latest.get("strongBuy") or 0)
        b = int(latest.get("buy") or 0)
        h = int(latest.get("hold") or 0)
        s = int(latest.get("sell") or 0)
        ss = int(latest.get("strongSell") or 0)
        total_analysts = sb + b + h + s + ss
        if total_analysts > 0:
            bull_ratio = round((sb + b) / total_analysts * 100.0, 1)
            shift_note = "维持稳定"
            if len(rec_list) >= 2:
                prev = rec_list[1]
                prev_bulls = int(prev.get("strongBuy") or 0) + int(prev.get("buy") or 0)
                prev_bears = int(prev.get("sell") or 0) + int(prev.get("strongSell") or 0)
                bull_delta = (sb + b) - prev_bulls
                bear_delta = (s + ss) - prev_bears
                if bull_delta >= 2 and bear_delta <= 0:
                    shift_note = f"机构上调看多 (+{bull_delta} 家)"
                elif bear_delta >= 2 or bull_delta <= -2:
                    shift_note = f"机构边际转谨慎 (看多 {bull_delta:+d} 家 / 看空 {bear_delta:+d} 家)"
            out["analyst_consensus"] = {
                "period": str(latest.get("period") or ""),
                "strong_buy": sb,
                "buy": b,
                "hold": h,
                "sell": s,
                "strong_sell": ss,
                "total": total_analysts,
                "bullish_pct": bull_ratio,
                "shift_note": shift_note,
            }

    # --- C. Insider Sentiment (MSPR) ---
    ins_rows = (
        insider_raw.get("data")
        if isinstance(insider_raw, dict) and isinstance(insider_raw.get("data"), list)
        else []
    )
    valid_ins = [r for r in ins_rows if isinstance(r, dict) and _safe_float(r.get("mspr")) is not None]
    if valid_ins:
        valid_ins.sort(key=lambda r: (int(r.get("year") or 0), int(r.get("month") or 0)))
        recent_ins = valid_ins[-3:]
        avg_mspr = round(sum(float(r["mspr"]) for r in recent_ins) / len(recent_ins), 2)
        net_shares = sum(int(float(r.get("change") or 0)) for r in recent_ins)
        cashing_out = bool(avg_mspr <= -35.0 and net_shares < 0)
        if avg_mspr >= 20.0 and net_shares > 0:
            ins_label = "高管真金白银净增持（内部人看多信号）"
        elif cashing_out:
            ins_label = "高管近期密集净减持套现（警惕高位派发，勿盲目追高）"
        else:
            ins_label = "高管买卖常规中性"
        out["insider_cashing_out"] = cashing_out
        out["insider_sentiment"] = {
            "months_sampled": len(recent_ins),
            "avg_mspr": avg_mspr,
            "net_share_change": net_shares,
            "label": ins_label,
        }

    if out["earnings"] or out["analyst_consensus"] or out["insider_sentiment"]:
        out["status"] = "ok"
    return out


def fetch_finnhub_institutional_signals(
    stock_code: str,
    *,
    explicit_keys: Optional[Sequence[str]] = None,
    ttl_seconds: int = 7200,
) -> Dict[str, Any]:
    """Fetch & cache Finnhub free institutional trio for a US stock."""
    sym = canonical_stock_code(stock_code)
    if not sym or not is_us_stock_code(sym):
        return {"status": "not_applicable", "symbol": sym}

    keys = _resolve_finnhub_keys(explicit_keys)
    if not keys:
        return {"status": "no_keys", "symbol": sym}

    now_ts = time.time()
    with _CACHE_LOCK:
        cached = _INST_CACHE.get(sym)
        if cached and (now_ts - cached[0]) < max(60, ttl_seconds):
            return dict(cached[1])

    today_et = datetime.now(_NY_TZ).date()
    earn_raw = _finnhub_get_json(
        "calendar/earnings",
        {
            "symbol": sym,
            "from": (today_et - timedelta(days=3)).isoformat(),
            "to": (today_et + timedelta(days=21)).isoformat(),
        },
        keys,
    )
    rec_raw = _finnhub_get_json("stock/recommendation", {"symbol": sym}, keys)
    ins_raw = _finnhub_get_json(
        "stock/insider-sentiment",
        {
            "symbol": sym,
            "from": (today_et - timedelta(days=120)).isoformat(),
            "to": today_et.isoformat(),
        },
        keys,
    )

    summary = summarize_finnhub_institutional_payloads(
        sym,
        today_et=today_et,
        earnings_raw=earn_raw,
        recommendations_raw=rec_raw,
        insider_raw=ins_raw,
    )
    if earn_raw is not None or rec_raw is not None or ins_raw is not None:
        with _CACHE_LOCK:
            _INST_CACHE[sym] = (now_ts, dict(summary))
    return summary


# ---------------------------------------------------------------------------
# 2. Alpaca Markets Free Real-Time Extended 5m Bars (Primary When Configured)
# ---------------------------------------------------------------------------

def has_alpaca_credentials() -> bool:
    """Return True when valid string ALPACA_API_KEY + ALPACA_API_SECRET are configured and not cooling down."""
    if time.time() < _ALPACA_5M_COOLDOWN_UNTIL:
        return False
    try:
        from data_provider.alpaca_fetcher import _resolve_alpaca_credentials

        key, secret = _resolve_alpaca_credentials()
        return bool(key and secret)
    except Exception:
        return False


def fetch_alpaca_5m_bars(
    stock_code: str,
    *,
    api_key: Optional[str] = None,
    api_secret: Optional[str] = None,
    lookback_days: int = 14,
) -> Optional[pd.DataFrame]:
    """Fetch extended-hours 5-minute OHLCV bars from Alpaca Data API v2 (SIP consolidated + live IEX tail)."""
    sym = canonical_stock_code(stock_code)
    if not sym or not is_us_stock_code(sym):
        return None

    explicit_creds = bool(isinstance(api_key, str) and api_key.strip() and isinstance(api_secret, str) and api_secret.strip())
    if not explicit_creds and time.time() < _ALPACA_5M_COOLDOWN_UNTIL:
        return None

    key = api_key.strip() if isinstance(api_key, str) else ""
    secret = api_secret.strip() if isinstance(api_secret, str) else ""
    if not (key and secret):
        try:
            from data_provider.alpaca_fetcher import _resolve_alpaca_credentials

            key, secret = _resolve_alpaca_credentials()
        except Exception:
            return None
    if not (key and secret):
        return None

    now_utc = datetime.now(timezone.utc)
    start_utc = now_utc - timedelta(days=max(3, lookback_days))
    headers = {
        "APCA-API-KEY-ID": key,
        "APCA-API-SECRET-KEY": secret,
        "Accept": "application/json",
    }

    def _query_bars(
        feed_name: str,
        window_start: datetime,
        window_end: datetime,
        *,
        allow_403_422: bool = False,
    ) -> Optional[List[Dict[str, Any]]]:
        global _ALPACA_5M_COOLDOWN_UNTIL
        if window_end <= window_start:
            return []
        collected: List[Dict[str, Any]] = []
        page_token: Optional[str] = None
        for _ in range(2):
            params: Dict[str, Any] = {
                "timeframe": "5Min",
                "start": window_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "end": window_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "limit": 10000,
                "adjustment": "raw",
                "feed": feed_name,
            }
            if page_token:
                params["page_token"] = page_token
            resp = requests.get(
                f"{_ALPACA_DATA_URL}/stocks/{sym}/bars",
                headers=headers,
                params=params,
                timeout=8,
            )
            if resp.status_code == 429:
                if not explicit_creds:
                    _ALPACA_5M_COOLDOWN_UNTIL = time.time() + 60.0
                logger.warning("[Alpaca] %s 5m bars 触发限流 (429)，冷却 60s 并切换备用源", sym)
                return None
            if resp.status_code == 401:
                if not explicit_creds:
                    _ALPACA_5M_COOLDOWN_UNTIL = time.time() + 1800.0
                logger.warning("[Alpaca] API 凭证认证失败 (401)，冷却 30m 并切换备用源")
                return None
            if allow_403_422 and resp.status_code in (403, 422):
                logger.debug("[Alpaca] %s 5m SIP 受限 (%s)，回退 IEX", sym, resp.status_code)
                return []
            if resp.status_code != 200:
                logger.debug("[Alpaca] %s 5m bars (%s) HTTP %s", sym, feed_name, resp.status_code)
                return [] if allow_403_422 else None
            payload = resp.json() or {}
            chunk = payload.get("bars") or []
            if isinstance(chunk, list):
                collected.extend(b for b in chunk if isinstance(b, dict))
            page_token = payload.get("next_page_token")
            if not page_token:
                break
        return collected

    try:
        def _extract_valid_bars(raw_list: Optional[List[Dict[str, Any]]]) -> Tuple[pd.DatetimeIndex, List[Dict[str, Any]]]:
            valid_items = [b for b in (raw_list or []) if isinstance(b, dict) and b.get("t")]
            if not valid_items:
                return pd.DatetimeIndex([], tz=_NY_TZ), []
            raw_ts = [b["t"] for b in valid_items]
            try:
                parsed_utc = pd.to_datetime(raw_ts, utc=True, format="ISO8601")
            except TypeError:
                parsed_utc = pd.to_datetime(raw_ts, utc=True)
            ts_idx = parsed_utc.floor("us").tz_convert(_NY_TZ)
            return ts_idx, valid_items

        # 1) SIP consolidated feed up to now-16m (free tier allowed): captures full Nasdaq/NYSE/Arca
        #    04:00–08:00 ET pre-market volume & historical 10d RVOL baseline that IEX misses.
        sip_cutoff_utc = now_utc - timedelta(minutes=16)
        sip_bars = _query_bars("sip", start_utc, sip_cutoff_utc, allow_403_422=True)
        if sip_bars is None:
            return None
        sip_idx, valid_sip = _extract_valid_bars(sip_bars)

        # 2) Live IEX tail: match downstream _compute_session_rvol predicate symmetrically —
        #    fetch 14d IEX (single HTTP call < limit=10000) whenever today's active session has
        #    0 pre-market SIP bars (08:00–09:30 ET) or <3 regular-session SIP bars (09:30–16:00 ET,
        #    including early open, delayed opening auctions, or LULD halts), or SIP returned empty.
        now_et = now_utc.astimezone(_NY_TZ)
        today_ny = now_et.date()
        now_mod_et = now_et.hour * 60 + now_et.minute
        today_sip_mods = [ts.hour * 60 + ts.minute for ts in sip_idx if ts.date() == today_ny]
        today_pre_sip = sum(1 for m in today_sip_mods if 240 <= m < 570)
        today_reg_sip = sum(1 for m in today_sip_mods if 570 <= m < 960)
        need_full_iex_history = (
            (not valid_sip)
            or (480 <= now_mod_et < 570 and today_pre_sip == 0)
            or (570 <= now_mod_et < 960 and today_reg_sip < 3)
        )
        iex_start_utc = start_utc if need_full_iex_history else max(start_utc, now_utc - timedelta(minutes=25))
        iex_bars = _query_bars("iex", iex_start_utc, now_utc, allow_403_422=False)
        if iex_bars is None and not valid_sip:
            return None
        iex_idx, valid_iex = _extract_valid_bars(iex_bars)

        by_ts: Dict[pd.Timestamp, Dict[str, Any]] = {}
        for ts, bar in zip(sip_idx, valid_sip):
            by_ts[ts] = {
                "Open": bar.get("o"),
                "High": bar.get("h"),
                "Low": bar.get("l"),
                "Close": bar.get("c"),
                "Volume": bar.get("v", 0),
                # Keep the legacy zero for metrics/archive, but distinguish an absent print in evidence.
                "_volume_missing": bar.get("v") is None,
                "_is_sip": True,
                "_iex_vol": 0.0,
                "_iex_vol_missing": True,
            }
        for ts, bar in zip(iex_idx, valid_iex):
            iex_v = float(bar.get("v", 0) or 0.0)
            if ts in by_ts:
                # Keep SIP consolidated OHLCV, attach IEX venue volume for early-open apples-to-apples RVOL
                by_ts[ts]["_iex_vol"] = iex_v
                by_ts[ts]["_iex_vol_missing"] = bar.get("v") is None
            else:
                by_ts[ts] = {
                    "Open": bar.get("o"),
                    "High": bar.get("h"),
                    "Low": bar.get("l"),
                    "Close": bar.get("c"),
                    "Volume": bar.get("v", 0),
                    "_volume_missing": bar.get("v") is None,
                    "_is_sip": False,
                    "_iex_vol": iex_v,
                    "_iex_vol_missing": bar.get("v") is None,
                }

        if not by_ts:
            return None
        sorted_ts = sorted(by_ts.keys())
        frame = pd.DataFrame([by_ts[ts] for ts in sorted_ts], index=pd.DatetimeIndex(sorted_ts))
        return frame
    except Exception as exc:
        logger.debug("[Alpaca] %s 5m bars fetch failed: %s", sym, exc)
        return None


# ---------------------------------------------------------------------------
# 3. US Macro High-Risk Bomb Calendar + Optional FRED Release & Yield Curve
# ---------------------------------------------------------------------------

def _is_first_friday_nfp(target_day: date) -> bool:
    """US BLS Nonfarm Payrolls typically drops on the first Friday of the month (08:30 ET)."""
    if target_day.weekday() != 4:  # Friday
        return False
    cal = calendar.monthcalendar(target_day.year, target_day.month)
    first_friday = next((week[4] for week in cal if week[4] != 0), 0)
    return target_day.day == first_friday


def fetch_us_macro_calendar_alert(
    target_day: Optional[date] = None,
    *,
    fred_api_key: Optional[str] = None,
    ttl_seconds: int = 3600,
) -> Dict[str, Any]:
    """Detect FOMC / CPI / NFP / PCE high-risk macro release days (zero-key + FRED upgrade)."""
    day = target_day or datetime.now(_NY_TZ).date()
    day_iso = day.isoformat()

    now_ts = time.time()
    with _CACHE_LOCK:
        cached = _MACRO_CAL_CACHE.get(day_iso)
        if cached and (now_ts - cached[0]) < max(60, ttl_seconds):
            return dict(cached[1])

    f_key = (fred_api_key or "").strip()
    if not f_key:
        try:
            from src.config import get_config

            f_key = (getattr(get_config(), "fred_api_key", None) or "").strip()
        except Exception:
            f_key = ""

    events: List[str] = []
    has_1400_fomc = False
    if day_iso in _FOMC_DECISION_DATES:
        events.append("美联储 FOMC 利率决议 & 鲍威尔发布会 (14:00–14:30 ET)")
        has_1400_fomc = True

    fred_ok = False
    if f_key:
        try:
            resp = requests.get(
                f"{_FRED_BASE_URL}/releases/dates",
                params={
                    "api_key": f_key,
                    "file_type": "json",
                    "realtime_start": day_iso,
                    "realtime_end": day_iso,
                    "include_release_dates_with_no_data": "true",
                },
                timeout=6,
            )
            if resp.status_code == 200:
                fred_ok = True
                rel_rows = (resp.json() or {}).get("release_dates") or []
                for row in rel_rows:
                    rid = int(row.get("release_id") or 0)
                    if rid in _FRED_HIGH_IMPACT_RELEASES:
                        label, t_str = _FRED_HIGH_IMPACT_RELEASES[rid]
                        desc = f"{label} ({t_str})"
                        if desc not in events:
                            events.append(desc)
        except Exception as exc:
            logger.debug("[USIntel] FRED releases/dates skipped: %s", exc)

    if not fred_ok and _is_first_friday_nfp(day):
        events.append("美国非农就业数据窗口 (08:30 ET)")

    # Optional FRED 10Y-2Y yield curve spread when FRED_API_KEY is configured
    yield_spread_10y2y: Optional[float] = None
    if f_key:
        try:
            obs_resp = requests.get(
                f"{_FRED_BASE_URL}/series/observations",
                params={
                    "api_key": f_key,
                    "series_id": "T10Y2Y",
                    "file_type": "json",
                    "sort_order": "desc",
                    "limit": 5,
                },
                timeout=5,
            )
            if obs_resp.status_code == 200:
                for item in (obs_resp.json() or {}).get("observations") or []:
                    val = _safe_float(item.get("value"))
                    if val is not None:
                        yield_spread_10y2y = round(val, 2)
                        break
        except Exception:
            pass

    is_high_risk = bool(events)
    payload: Dict[str, Any] = {
        "date": day_iso,
        "is_high_risk_day": is_high_risk,
        "has_afternoon_fomc": has_1400_fomc,
        "events": events,
        "yield_spread_10y2y": yield_spread_10y2y,
        "warning_banner": (
            f"今日为宏观高危事件日【{'；'.join(events)}】：严控追高仓位，谨防数据/讲话引发日内双向扫损"
            if is_high_risk
            else ""
        ),
    }
    with _CACHE_LOCK:
        _MACRO_CAL_CACHE[day_iso] = (now_ts, dict(payload))
    return payload


# ---------------------------------------------------------------------------
# 4. CNN Fear & Greed Index (with Deterministic VIX + QQQ Cloud Fallback)
# ---------------------------------------------------------------------------

def _classify_fear_greed(score: float) -> Tuple[str, str]:
    if score <= 24:
        return "extreme_fear", "极度恐慌（市场情绪冰点，优质股不破支撑可寻左侧低吸）"
    if score <= 44:
        return "fear", "恐慌（市场风险偏好收敛，入场需看量价企稳）"
    if score <= 55:
        return "neutral", "中性均衡"
    if score <= 74:
        return "greed", "贪婪（多头情绪占优，顺势但避免大幅乖离追高）"
    return "extreme_greed", "极度贪婪（全市场情绪过热，严禁追高尖点并收紧移动止盈）"


def fetch_us_fear_greed_index(
    *,
    vix_value: Optional[float] = None,
    qqq_change_pct: Optional[float] = None,
    ttl_seconds: int = 1800,
) -> Dict[str, Any]:
    """Fetch CNN Fear & Greed Index (0-100), falling back to a VIX+QQQ proxy if blocked."""
    global _FG_CACHE
    now_ts = time.time()
    with _CACHE_LOCK:
        if _FG_CACHE[1] and (now_ts - _FG_CACHE[0]) < max(60, ttl_seconds):
            return dict(_FG_CACHE[1])

    result: Optional[Dict[str, Any]] = None
    try:
        resp = requests.get(
            _CNN_FG_URL,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
                ),
                "Accept": "application/json",
            },
            timeout=5,
        )
        if resp.status_code == 200:
            fg = (resp.json() or {}).get("fear_and_greed") or {}
            score = _safe_float(fg.get("score"))
            if score is not None and 0.0 <= score <= 100.0:
                rating, advice = _classify_fear_greed(score)
                result = {
                    "status": "ok",
                    "source": "cnn",
                    "score": round(score, 1),
                    "rating": rating,
                    "label": advice,
                }
    except Exception as exc:
        logger.debug("[USIntel] CNN Fear & Greed fetch fallback: %s", exc)

    if result is None and vix_value is not None and vix_value > 0:
        # VIX ~12 -> ~80 (extreme greed), VIX ~20 -> ~50 (neutral), VIX >=32 -> <=18 (extreme fear)
        proxy_score = max(5.0, min(95.0, 95.0 - (vix_value - 11.0) * 3.6 + (qqq_change_pct or 0.0) * 2.5))
        rating, advice = _classify_fear_greed(proxy_score)
        result = {
            "status": "ok",
            "source": "vix_proxy",
            "score": round(proxy_score, 1),
            "rating": rating,
            "label": advice,
        }

    if result is None:
        return {"status": "unavailable"}

    with _CACHE_LOCK:
        _FG_CACHE = (now_ts, dict(result))
    return result


# ---------------------------------------------------------------------------
# 5. Sector Concentration Guard & Risk-Based Position Sizing Calculator
# ---------------------------------------------------------------------------

def classify_us_sector(symbol: str, sector_hint: Optional[str] = None) -> Tuple[str, str]:
    """Return ``(bucket_id, chinese_label)`` for correlation concentration checks."""
    sym = canonical_stock_code(symbol)
    if sym in _US_SECTOR_MAP:
        return _US_SECTOR_MAP[sym]

    hint = str(sector_hint or "").strip().lower()
    if any(k in hint for k in ("semiconductor", "chip", "hardware", "半导体", "芯片")):
        return "semiconductor_ai_hw", "AI与半导体硬件"
    if any(k in hint for k in ("software", "internet", "technology", "cloud", "communication", "科技")):
        return "big_tech_cloud", "科技互联网与软件"
    if any(k in hint for k in ("financial", "bank", "金融")):
        return "financials_fintech", "金融与金融科技"
    if any(k in hint for k in ("health", "biotech", "drug", "医疗", "医药")):
        return "healthcare_biotech", "医药与生物科技"
    if any(k in hint for k in ("energy", "oil", "能源")):
        return "energy_commodities", "能源与大宗资源"
    return "general_us_equity", "其他美股板块"


def summarize_sector_concentration(
    target_symbol: str,
    held_positions: Dict[str, Dict[str, Any]],
    *,
    sector_hint: Optional[str] = None,
    max_sector_positions: int = 2,
) -> Dict[str, Any]:
    """Check whether holding/buying *target_symbol* creates correlated sector crowding."""
    sym = canonical_stock_code(target_symbol)
    bucket_id, bucket_label = classify_us_sector(sym, sector_hint=sector_hint)

    peers_held: List[str] = []
    for held_sym, pos in (held_positions or {}).items():
        h_sym = canonical_stock_code(held_sym)
        if not h_sym or h_sym == sym:
            continue
        if float(pos.get("quantity") or 0.0) <= 0:
            continue
        h_bucket, _ = classify_us_sector(h_sym)
        if h_bucket == bucket_id and bucket_id != "general_us_equity":
            peers_held.append(h_sym)

    peers_held.sort()
    limit = max(1, int(max_sector_positions or 2))
    crowded = len(peers_held) >= limit
    return {
        "symbol": sym,
        "sector_id": bucket_id,
        "sector_label": bucket_label,
        "same_sector_peers": peers_held,
        "same_sector_count": len(peers_held),
        "max_sector_positions": limit,
        "is_crowded": crowded,
        "warning": (
            f"同板块集中度预警：当前已持有 {len(peers_held)} 只【{bucket_label}】相关标的（{', '.join(peers_held)}），"
            "同向波动极高，新开仓务必减半轻仓或择强汰弱，切忌同板块满仓梭哈"
            if crowded
            else ""
        ),
    }


def calculate_position_sizing(
    entry_price: Optional[float],
    stop_price: Optional[float],
    *,
    max_risk_usd: float = 0.0,
    account_capital_usd: float = 0.0,
    sector_crowded: bool = False,
) -> Dict[str, Any]:
    """Compute disciplined max share count from entry-to-stop distance."""
    entry = _safe_float(entry_price)
    stop = _safe_float(stop_price)
    if entry is None or entry <= 0:
        return {"ready": False}

    raw_gap = (entry - stop) if (stop is not None and 0 < stop < entry) else (entry * 0.035)
    # Enforce a 1.5% minimum per-share risk floor so ultra-tight stops never explode leverage
    per_share_risk = max(raw_gap, entry * 0.015)
    stop_pct = round(per_share_risk / entry * 100.0, 2)

    risk_budget = float(max_risk_usd or 0.0)
    capital = float(account_capital_usd or 0.0)
    if risk_budget <= 0 and capital > 0:
        risk_budget = round(capital * 0.015, 2)  # Default 1.5% account risk rule

    crowd_factor = 0.5 if sector_crowded else 1.0

    if risk_budget > 0:
        effective_budget = round(risk_budget * crowd_factor, 2)
        max_shares = max(1, int(effective_budget // per_share_risk))
        if capital > 0:
            # Cap single-position notional at 25% of total account capital
            cap_shares = max(1, int((capital * 0.25 * crowd_factor) // entry))
            max_shares = min(max_shares, cap_shares)
        notional = round(max_shares * entry, 2)
        crowd_tag = "（同板块已重仓，已自动折半控险）" if sector_crowded else ""
        summary_text = (
            f"建议上限 *{max_shares} 股*（约 ${notional:,.0f}｜单笔止损风险控制在 ${effective_budget:g} 以内{crowd_tag}）"
        )
        return {
            "ready": True,
            "configured": True,
            "max_shares": max_shares,
            "notional_usd": notional,
            "risk_budget_usd": effective_budget,
            "per_share_risk_usd": round(per_share_risk, 2),
            "stop_distance_pct": stop_pct,
            "summary_text": summary_text,
        }

    # Unconfigured zero-threshold unit hint: shares per $100 risk budget
    shares_per_100 = max(1, int((100.0 * crowd_factor) // per_share_risk))
    crowd_tag = "（含同板块折半控险）" if sector_crowded else ""
    summary_text = (
        f"每承受 $100 止损风险最多买 *{shares_per_100} 股*{crowd_tag}（在 Telegram 发 `风控 200` 可设你的单笔亏损上限自动算股数）"
    )
    return {
        "ready": True,
        "configured": False,
        "shares_per_100_risk": shares_per_100,
        "per_share_risk_usd": round(per_share_risk, 2),
        "stop_distance_pct": stop_pct,
        "summary_text": summary_text,
    }
