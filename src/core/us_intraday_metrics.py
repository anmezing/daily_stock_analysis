# -*- coding: utf-8 -*-
"""US pre-market / intraday extended metrics, daily money flow, and options walls.

Provides three deterministic, fail-open data blocks for US equities:
1. Extended-hours 5-minute session metrics (pre-market price, gap %, pre-market
   VWAP, same-time pre-market RVOL; regular-session VWAP, ORB high/low, 15m
   momentum, same-time intraday RVOL, last 5m candle anatomy).
2. Daily money-flow proxy from existing OHLCV bars (20-day Up/Down volume ratio
   and 20-day Chaikin Money Flow) to quantify institutional accumulation vs.
   distribution without paid Level-2 feeds.
3. Near-term options positioning (Put/Call volume & OI ratios, Call Wall
   resistance strike, Put Wall support strike) plus cached US macro + SPY/QQQ
   session snapshot.
"""

from __future__ import annotations

import logging
import math
import time
from datetime import date, datetime
from threading import RLock
from typing import Any, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import pandas as pd

logger = logging.getLogger(__name__)

_NY_TZ = ZoneInfo("America/New_York")

# Minute-of-day boundaries in America/New_York
_PRE_START_MIN = 4 * 60          # 04:00 ET
_REG_OPEN_MIN = 9 * 60 + 30      # 09:30 ET
_ORB_END_MIN = 9 * 60 + 45       # 09:45 ET (15-min opening range)
_REG_CLOSE_MIN = 16 * 60         # 16:00 ET
_POST_END_MIN = 20 * 60          # 20:00 ET

_EXTENDED_CACHE_LOCK = RLock()
_EXTENDED_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}

_OPTIONS_CACHE_LOCK = RLock()
_OPTIONS_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}

_MACRO_CACHE_LOCK = RLock()
_MACRO_CACHE: Tuple[float, Dict[str, Any]] = (0.0, {})

# Short circuit-breaker when Yahoo Finance signals HTTP 429 / Too Many Requests
_YF_COOLDOWN_UNTIL: float = 0.0


def _is_yf_rate_limited_error(exc: BaseException) -> bool:
    msg = str(exc or "").lower()
    return "429" in msg or "too many requests" in msg or "rate limit" in msg


def _safe_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(num) or math.isinf(num):
        return None
    return num


def _round_opt(value: Optional[float], digits: int = 2) -> Optional[float]:
    if value is None:
        return None
    return round(float(value), digits)


def _to_yf_us_symbol(stock_code: str) -> str:
    code = (stock_code or "").strip().upper()
    if not code:
        return ""
    try:
        from data_provider.us_index_mapping import get_us_index_yf_symbol

        yf_sym, _ = get_us_index_yf_symbol(code)
        if yf_sym:
            return yf_sym
    except Exception:
        pass
    return code.replace(".", "-")


def clear_us_intraday_caches() -> None:
    """Clear in-memory caches (used by tests)."""
    global _MACRO_CACHE, _YF_COOLDOWN_UNTIL
    with _EXTENDED_CACHE_LOCK:
        _EXTENDED_CACHE.clear()
    with _OPTIONS_CACHE_LOCK:
        _OPTIONS_CACHE.clear()
    with _MACRO_CACHE_LOCK:
        _MACRO_CACHE = (0.0, {})
    _YF_COOLDOWN_UNTIL = 0.0


# ---------------------------------------------------------------------------
# 1. Daily Money Flow (Accumulation vs Distribution)
# ---------------------------------------------------------------------------

def compute_daily_money_flow(
    history: Sequence[Dict[str, Any]],
    window: int = 20,
) -> Dict[str, Any]:
    """Compute Up/Down daily volume ratio and Chaikin Money Flow (CMF).

    Pure function operating on daily OHLCV dicts sorted chronologically.
    """
    valid_bars: List[Tuple[float, float, float, float]] = []
    for item in history or []:
        if not isinstance(item, dict):
            continue
        high = _safe_float(item.get("high"))
        low = _safe_float(item.get("low"))
        close = _safe_float(item.get("close"))
        volume = _safe_float(item.get("volume"))
        if close is None or close <= 0 or volume is None or volume < 0:
            continue
        if high is None or high <= 0:
            high = close
        if low is None or low <= 0:
            low = close
        if high < low:
            high, low = low, high
        valid_bars.append((high, low, close, volume))

    if len(valid_bars) < 5:
        return {"status": "insufficient_data"}

    lookback = max(5, int(window))
    # Need one extra preceding bar to classify the first window bar as up/down
    slice_bars = valid_bars[-(lookback + 1):]
    window_bars = slice_bars[-lookback:]

    up_vols: List[float] = []
    down_vols: List[float] = []
    for prev_bar, curr_bar in zip(slice_bars, slice_bars[1:]):
        prev_close = prev_bar[2]
        curr_close = curr_bar[2]
        vol = curr_bar[3]
        if curr_close > prev_close:
            up_vols.append(vol)
        elif curr_close < prev_close:
            down_vols.append(vol)

    up_avg = (sum(up_vols) / len(up_vols)) if up_vols else 0.0
    down_avg = (sum(down_vols) / len(down_vols)) if down_vols else 0.0

    up_down_ratio: Optional[float] = None
    if up_avg > 0 and down_avg > 0:
        up_down_ratio = round(min(up_avg / down_avg, 9.99), 2)

    mfv_sum = 0.0
    vol_sum = 0.0
    for high, low, close, vol in window_bars:
        vol_sum += vol
        if high > low and vol > 0:
            multiplier = ((close - low) - (high - close)) / (high - low)
            mfv_sum += multiplier * vol

    cmf: Optional[float] = round(mfv_sum / vol_sum, 3) if vol_sum > 0 else None

    # Interpret buying vs selling dominance
    if cmf is not None and cmf >= 0.10 and (up_down_ratio is None or up_down_ratio >= 1.15):
        label = "买盘主导（机构持续吸筹，上涨放量/回调缩量）"
        bias = "buying"
    elif cmf is not None and cmf <= -0.10 and (up_down_ratio is not None and up_down_ratio <= 0.85):
        label = "卖盘主导（资金逢高派发，下跌放量/反弹无量）"
        bias = "selling"
    elif (cmf is not None and cmf >= 0.05) or (up_down_ratio is not None and up_down_ratio >= 1.20):
        label = "偏买盘承接（多头资金占优）"
        bias = "buying"
    elif (cmf is not None and cmf <= -0.05) or (up_down_ratio is not None and up_down_ratio <= 0.80):
        label = "偏卖盘压制（抛压重于承接）"
        bias = "selling"
    else:
        label = "多空量能均衡"
        bias = "neutral"

    return {
        "status": "ok",
        "window_days": len(window_bars),
        "up_days": len(up_vols),
        "down_days": len(down_vols),
        "up_down_volume_ratio": up_down_ratio,
        "cmf_20d": cmf,
        "flow_bias": bias,
        "flow_label": label,
    }


# ---------------------------------------------------------------------------
# 2. Extended-Hours & Intraday 5-Minute Session Analysis
# ---------------------------------------------------------------------------

def _compute_vwap(bars: pd.DataFrame) -> Optional[float]:
    if bars is None or bars.empty:
        return None
    vol = pd.to_numeric(bars["Volume"], errors="coerce").fillna(0.0)
    high = pd.to_numeric(bars["High"], errors="coerce")
    low = pd.to_numeric(bars["Low"], errors="coerce")
    close = pd.to_numeric(bars["Close"], errors="coerce")
    typical = (high + low + close) / 3.0
    valid = typical.notna() & (vol > 0)
    total_vol = float(vol[valid].sum())
    if total_vol <= 0:
        last_close = _safe_float(close.dropna().iloc[-1]) if not close.dropna().empty else None
        return _round_opt(last_close, 2)
    vwap = float((typical[valid] * vol[valid]).sum() / total_vol)
    return _round_opt(vwap, 2)


def _same_time_rvol(
    prior_days_map: Dict[date, pd.DataFrame],
    today_cum_vol: float,
    start_min: int,
    cutoff_min: int,
    min_prior_days: int = 2,
    value_col: str = "Volume",
) -> Optional[float]:
    if today_cum_vol <= 0 or cutoff_min < start_min:
        return None
    prior_samples: List[float] = []
    for _, day_df in sorted(prior_days_map.items()):
        if day_df.empty or value_col not in day_df.columns:
            continue
        mask = (day_df["_mod"] >= start_min) & (day_df["_mod"] <= cutoff_min)
        sub = day_df.loc[mask]
        if sub.empty:
            continue
        vol = float(pd.to_numeric(sub[value_col], errors="coerce").fillna(0.0).sum())
        if vol > 0:
            prior_samples.append(vol)
    if len(prior_samples) < min_prior_days:
        return None
    avg_prior = sum(prior_samples) / len(prior_samples)
    if avg_prior <= 0:
        return None
    ratio = today_cum_vol / avg_prior
    ratio = max(0.05, min(25.0, ratio))
    return round(ratio, 2)


def analyze_us_intraday_bars(
    df_5m: Optional[pd.DataFrame],
    prev_regular_close: Optional[float] = None,
    now_et: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Derive pre-market and regular-session metrics from 5m prepost bars."""
    if df_5m is None or getattr(df_5m, "empty", True):
        return {"status": "empty"}

    work = df_5m.copy()
    if isinstance(work.columns, pd.MultiIndex):
        work.columns = work.columns.get_level_values(0)

    required_cols = {"Open", "High", "Low", "Close", "Volume"}
    if not required_cols.issubset(set(work.columns)):
        return {"status": "invalid_columns"}

    idx = pd.to_datetime(work.index)
    if getattr(idx, "tz", None) is None:
        idx = idx.tz_localize("UTC").tz_convert(_NY_TZ)
    else:
        idx = idx.tz_convert(_NY_TZ)
    work.index = idx
    work = work.sort_index()
    work = work[pd.to_numeric(work["Close"], errors="coerce").notna()].copy()
    if work.empty:
        return {"status": "empty"}

    work["_date"] = [ts.date() for ts in work.index]
    work["_mod"] = [ts.hour * 60 + ts.minute for ts in work.index]

    distinct_dates = sorted(set(work["_date"]))
    if not distinct_dates:
        return {"status": "empty"}

    if now_et is not None:
        if now_et.tzinfo is None:
            now_et = now_et.replace(tzinfo=_NY_TZ)
        else:
            now_et = now_et.astimezone(_NY_TZ)
        target_date = now_et.date()
        if target_date not in distinct_dates:
            now_mod = now_et.hour * 60 + now_et.minute
            is_active_us_day = False
            if target_date.weekday() < 5 and now_mod >= _PRE_START_MIN:
                try:
                    from src.core.trading_calendar import is_market_open

                    is_active_us_day = bool(is_market_open("us", target_date))
                except Exception:
                    is_active_us_day = True
            if not is_active_us_day:
                target_date = distinct_dates[-1]
    else:
        target_date = distinct_dates[-1]

    today_df = work[work["_date"] == target_date]
    prior_days_map: Dict[date, pd.DataFrame] = {
        d: work[work["_date"] == d]
        for d in distinct_dates
        if d < target_date
    }

    # Resolve previous regular close from actual prior regular-session 5m bars first,
    # falling back to caller-supplied prev_regular_close only when 5m history lacks prior sessions.
    resolved_prev_close: Optional[float] = None
    for d in reversed(sorted(prior_days_map.keys())):
        reg_prev = prior_days_map[d][
            (prior_days_map[d]["_mod"] >= _REG_OPEN_MIN)
            & (prior_days_map[d]["_mod"] < _REG_CLOSE_MIN)
        ]
        if not reg_prev.empty:
            cand_close = _safe_float(reg_prev["Close"].iloc[-1])
            if cand_close and cand_close > 0:
                resolved_prev_close = cand_close
                break
    if resolved_prev_close is None or resolved_prev_close <= 0:
        resolved_prev_close = _safe_float(prev_regular_close)

    pre_df = today_df[(today_df["_mod"] >= _PRE_START_MIN) & (today_df["_mod"] < _REG_OPEN_MIN)]
    reg_df = today_df[(today_df["_mod"] >= _REG_OPEN_MIN) & (today_df["_mod"] < _REG_CLOSE_MIN)]
    post_df = today_df[(today_df["_mod"] >= _REG_CLOSE_MIN) & (today_df["_mod"] < _POST_END_MIN)]

    has_any_today = not (pre_df.empty and reg_df.empty and post_df.empty)
    payload: Dict[str, Any] = {
        "status": "ok" if has_any_today else "prev_close_only",
        "session_date": target_date.isoformat(),
        "prev_regular_close": _round_opt(resolved_prev_close, 2),
        "has_premarket": not pre_df.empty,
        "has_regular": not reg_df.empty,
        "has_postmarket": not post_df.empty,
    }

    has_feed_tags = "_is_sip" in work.columns
    prior_sip_map: Optional[Dict[date, pd.DataFrame]] = (
        {d: df[df["_is_sip"].astype(bool)] for d, df in prior_days_map.items()}
        if has_feed_tags
        else None
    )

    def _compute_session_rvol(session_df: pd.DataFrame, total_vol: float, start_min: int) -> Optional[float]:
        if session_df.empty:
            return None
        cutoff_min = int(session_df["_mod"].iloc[-1])
        if not has_feed_tags:
            return _same_time_rvol(
                prior_days_map=prior_days_map,
                today_cum_vol=total_vol,
                start_min=start_min,
                cutoff_min=cutoff_min,
            )
        # Keep RVOL strictly apples-to-apples (SIP-vs-SIP or IEX-vs-IEX) so stitching a 2.5%-share
        # live IEX tail onto 100%-share consolidated SIP history never understates early-open RVOL.
        sip_sub = session_df[session_df["_is_sip"].astype(bool)]
        use_sip = (not sip_sub.empty) and (
            start_min != _REG_OPEN_MIN or len(sip_sub) >= 3 or "_iex_vol" not in session_df.columns
        )
        if use_sip and prior_sip_map is not None:
            sip_vol = float(pd.to_numeric(sip_sub["Volume"], errors="coerce").fillna(0.0).sum())
            sip_cutoff = int(sip_sub["_mod"].iloc[-1])
            sip_rvol = _same_time_rvol(
                prior_days_map=prior_sip_map,
                today_cum_vol=sip_vol,
                start_min=start_min,
                cutoff_min=sip_cutoff,
                value_col="Volume",
            )
            if sip_rvol is not None:
                return sip_rvol
        if "_iex_vol" in session_df.columns:
            iex_vol = float(pd.to_numeric(session_df["_iex_vol"], errors="coerce").fillna(0.0).sum())
            iex_rvol = _same_time_rvol(
                prior_days_map=prior_days_map,
                today_cum_vol=iex_vol,
                start_min=start_min,
                cutoff_min=cutoff_min,
                value_col="_iex_vol",
            )
            if iex_rvol is not None:
                return iex_rvol
        if not sip_sub.empty and prior_sip_map is not None:
            sip_vol = float(pd.to_numeric(sip_sub["Volume"], errors="coerce").fillna(0.0).sum())
            sip_cutoff = int(sip_sub["_mod"].iloc[-1])
            return _same_time_rvol(
                prior_days_map=prior_sip_map,
                today_cum_vol=sip_vol,
                start_min=start_min,
                cutoff_min=sip_cutoff,
                value_col="Volume",
            )
        return None

    # --- Pre-market block ---
    if not pre_df.empty:
        pm_open = _safe_float(pre_df["Open"].iloc[0])
        pm_price = _safe_float(pre_df["Close"].iloc[-1])
        pm_high = _safe_float(pd.to_numeric(pre_df["High"], errors="coerce").max())
        pm_low = _safe_float(pd.to_numeric(pre_df["Low"], errors="coerce").min())
        pm_vol = float(pd.to_numeric(pre_df["Volume"], errors="coerce").fillna(0.0).sum())
        pm_vwap = _compute_vwap(pre_df)
        pm_rvol = _compute_session_rvol(pre_df, pm_vol, _PRE_START_MIN)
        pm_gap_pct = None
        if pm_price and resolved_prev_close and resolved_prev_close > 0:
            pm_gap_pct = round((pm_price - resolved_prev_close) / resolved_prev_close * 100.0, 2)
        payload.update(
            {
                "premarket_open": _round_opt(pm_open, 2),
                "premarket_price": _round_opt(pm_price, 2),
                "premarket_high": _round_opt(pm_high, 2),
                "premarket_low": _round_opt(pm_low, 2),
                "premarket_volume": int(round(pm_vol)),
                "premarket_vwap": pm_vwap,
                "above_premarket_vwap": (
                    bool(pm_price >= pm_vwap)
                    if (pm_price is not None and pm_vwap is not None)
                    else None
                ),
                "premarket_gap_pct": pm_gap_pct,
                "premarket_rvol": pm_rvol,
                "premarket_last_time_et": pre_df.index[-1].strftime("%H:%M"),
            }
        )

    # --- Regular session block ---
    if not reg_df.empty:
        reg_price = _safe_float(reg_df["Close"].iloc[-1])
        reg_open = _safe_float(reg_df["Open"].iloc[0])
        reg_high = _safe_float(pd.to_numeric(reg_df["High"], errors="coerce").max())
        reg_low = _safe_float(pd.to_numeric(reg_df["Low"], errors="coerce").min())
        reg_vol = float(pd.to_numeric(reg_df["Volume"], errors="coerce").fillna(0.0).sum())
        reg_vwap = _compute_vwap(reg_df)
        reg_cutoff = int(reg_df["_mod"].iloc[-1])
        reg_rvol = _compute_session_rvol(reg_df, reg_vol, _REG_OPEN_MIN)
        reg_change_pct = None
        if reg_price and resolved_prev_close and resolved_prev_close > 0:
            reg_change_pct = round((reg_price - resolved_prev_close) / resolved_prev_close * 100.0, 2)

        orb_df = reg_df[reg_df["_mod"] < _ORB_END_MIN]
        orb_high = _safe_float(pd.to_numeric(orb_df["High"], errors="coerce").max()) if not orb_df.empty else None
        orb_low = _safe_float(pd.to_numeric(orb_df["Low"], errors="coerce").min()) if not orb_df.empty else None

        # 15-minute move (last 3 x 5m bars)
        return_15m_pct = None
        if len(reg_df) >= 3 and reg_price:
            anchor_15m = _safe_float(reg_df["Open"].iloc[-3])
            if len(reg_df) >= 4:
                anchor_15m = _safe_float(reg_df["Close"].iloc[-4]) or anchor_15m
            if anchor_15m and anchor_15m > 0:
                return_15m_pct = round((reg_price - anchor_15m) / anchor_15m * 100.0, 2)

        last_row = reg_df.iloc[-1]
        l_open = _safe_float(last_row["Open"]) or reg_price or 0.0
        l_high = _safe_float(last_row["High"]) or reg_price or 0.0
        l_low = _safe_float(last_row["Low"]) or reg_price or 0.0
        l_close = _safe_float(last_row["Close"]) or reg_price or 0.0
        bar_span = max(0.0, l_high - l_low)
        lower_wick_ratio = (
            round((min(l_open, l_close) - l_low) / bar_span, 2)
            if bar_span > 1e-6
            else 0.0
        )

        payload.update(
            {
                "regular_price": _round_opt(reg_price, 2),
                "regular_open": _round_opt(reg_open, 2),
                "regular_high": _round_opt(reg_high, 2),
                "regular_low": _round_opt(reg_low, 2),
                "regular_volume": int(round(reg_vol)),
                "regular_change_pct": reg_change_pct,
                "intraday_vwap": reg_vwap,
                "above_intraday_vwap": (
                    bool(reg_price >= reg_vwap)
                    if (reg_price is not None and reg_vwap is not None)
                    else None
                ),
                "intraday_rvol": reg_rvol,
                "orb_high": _round_opt(orb_high, 2),
                "orb_low": _round_opt(orb_low, 2),
                "return_15m_pct": return_15m_pct,
                "minutes_since_open": max(5, reg_cutoff - _REG_OPEN_MIN + 5),
                "last_bar_is_green": bool(l_close >= l_open),
                "last_bar_lower_wick_ratio": lower_wick_ratio,
                "regular_last_time_et": reg_df.index[-1].strftime("%H:%M"),
            }
        )

    # Effective latest price across sessions (post > regular > pre > prev_close)
    if not post_df.empty:
        post_price = _safe_float(post_df["Close"].iloc[-1])
        payload["postmarket_price"] = _round_opt(post_price, 2)
        payload["postmarket_last_time_et"] = post_df.index[-1].strftime("%H:%M")
        if post_price and resolved_prev_close and resolved_prev_close > 0:
            payload["postmarket_change_pct"] = round(
                (post_price - resolved_prev_close) / resolved_prev_close * 100.0, 2
            )

    if payload.get("has_postmarket") and payload.get("postmarket_price"):
        active_price = payload.get("postmarket_price")
    elif payload.get("has_regular") and payload.get("regular_price"):
        active_price = payload.get("regular_price")
    elif payload.get("has_premarket") and payload.get("premarket_price"):
        active_price = payload.get("premarket_price")
    else:
        active_price = payload.get("prev_regular_close")
    payload["effective_price"] = _round_opt(_safe_float(active_price), 2)
    return payload


def _parse_hhmm_to_minutes(hhmm: Any) -> Optional[int]:
    if not hhmm or not isinstance(hhmm, str) or ":" not in hhmm:
        return None
    try:
        parts = hhmm.strip().split(":", 1)
        return int(parts[0]) * 60 + int(parts[1])
    except (TypeError, ValueError):
        return None


def _is_alpaca_snapshot_complete_for_session(parsed: Dict[str, Any], now_et: datetime) -> bool:
    """Return True if Alpaca IEX 5m snapshot already covers the current US session freshly."""
    if not isinstance(parsed, dict) or parsed.get("status") != "ok":
        return False

    now_mod = now_et.hour * 60 + now_et.minute
    is_active_us_day = False
    if now_et.weekday() < 5 and now_mod >= _PRE_START_MIN:
        try:
            from src.core.trading_calendar import is_market_open

            is_active_us_day = bool(is_market_open("us", now_et.date()))
        except Exception:
            is_active_us_day = True

    if not is_active_us_day:
        return True

    if str(parsed.get("session_date") or "") != now_et.date().isoformat():
        return False

    if _PRE_START_MIN <= now_mod < _REG_OPEN_MIN:
        if not parsed.get("has_premarket"):
            return False
        pm_mod = _parse_hhmm_to_minutes(parsed.get("premarket_last_time_et"))
        return bool(pm_mod is not None and (now_mod - pm_mod) <= 45)

    if _REG_OPEN_MIN <= now_mod < _REG_CLOSE_MIN:
        if not parsed.get("has_regular"):
            return False
        reg_mod = _parse_hhmm_to_minutes(parsed.get("regular_last_time_et"))
        return bool(reg_mod is not None and (now_mod - reg_mod) <= 20)

    if _REG_CLOSE_MIN <= now_mod < _POST_END_MIN:
        if not (parsed.get("has_regular") and parsed.get("has_postmarket")):
            return False
        post_mod = _parse_hhmm_to_minutes(parsed.get("postmarket_last_time_et"))
        return bool(post_mod is not None and (now_mod - post_mod) <= 45)

    return bool(parsed.get("has_regular"))


def _snapshot_freshness_rank(snap: Dict[str, Any]) -> Tuple[int, str, str, str, str]:
    if not isinstance(snap, dict) or snap.get("status") != "ok":
        return (0, "", "", "", "")
    return (
        1,
        str(snap.get("session_date") or ""),
        str(snap.get("postmarket_last_time_et") or ""),
        str(snap.get("regular_last_time_et") or ""),
        str(snap.get("premarket_last_time_et") or ""),
    )


def fetch_us_extended_snapshot(
    stock_code: str,
    prev_close: Optional[float] = None,
    ttl_seconds: int = 90,
) -> Dict[str, Any]:
    """Fetch 5-minute extended-hours snapshot (Alpaca primary when configured -> yfinance gap-filler)."""
    yf_symbol = _to_yf_us_symbol(stock_code)
    if not yf_symbol:
        return {"status": "invalid_symbol"}

    global _YF_COOLDOWN_UNTIL
    now_ts = time.time()
    with _EXTENDED_CACHE_LOCK:
        cached = _EXTENDED_CACHE.get(yf_symbol)
        if cached and (now_ts - cached[0]) < max(5, ttl_seconds):
            return dict(cached[1])

    now_et = datetime.now(_NY_TZ)
    result: Dict[str, Any] = {"status": "unavailable", "symbol": yf_symbol}
    alpaca_candidate: Optional[Dict[str, Any]] = None
    alpaca_complete = False
    ticker_obj: Any = None

    # 1. Primary (when ALPACA_API_KEY + ALPACA_API_SECRET configured): official Alpaca 200 req/min API
    if not yf_symbol.startswith("^"):
        try:
            from src.core.us_market_intelligence import fetch_alpaca_5m_bars, has_alpaca_credentials

            if has_alpaca_credentials():
                alpaca_df = fetch_alpaca_5m_bars(stock_code)
                if alpaca_df is not None and not alpaca_df.empty:
                    alpaca_parsed = analyze_us_intraday_bars(alpaca_df, prev_regular_close=prev_close, now_et=now_et)
                    if alpaca_parsed.get("status") == "ok":
                        alpaca_parsed["symbol"] = yf_symbol
                        alpaca_parsed["source"] = "alpaca_iex"
                        alpaca_candidate = alpaca_parsed
                        result = alpaca_parsed
                        alpaca_complete = _is_alpaca_snapshot_complete_for_session(alpaca_parsed, now_et)
        except Exception as exc:
            logger.debug("[USIntraday] Alpaca primary 5m fetch skipped for %s: %s", yf_symbol, exc)

    # 2. Secondary / Gap-Filler: yfinance (only hit when Alpaca is unconfigured, failed, or sparse on thin tickers)
    if not alpaca_complete and now_ts >= _YF_COOLDOWN_UNTIL:
        try:
            import yfinance as yf

            ticker_obj = yf.Ticker(yf_symbol)
            df_5m = ticker_obj.history(
                period="10d",
                interval="5m",
                prepost=True,
                auto_adjust=False,
            )
            parsed = analyze_us_intraday_bars(df_5m, prev_regular_close=prev_close, now_et=now_et)
            if parsed.get("status") == "ok":
                parsed["symbol"] = yf_symbol
                parsed["source"] = "yfinance"
                if alpaca_candidate is None:
                    result = parsed
                elif _snapshot_freshness_rank(parsed) > _snapshot_freshness_rank(alpaca_candidate):
                    # Preserve Alpaca SIP consolidated pre-market volume / VWAP / RVOL when Yahoo's
                    # fresher 5m bar has 0 pre-market volume (e.g. last 16m before 08:00 ET IEX open).
                    if (
                        parsed.get("has_premarket")
                        and not parsed.get("premarket_volume")
                        and alpaca_candidate.get("has_premarket")
                        and alpaca_candidate.get("premarket_volume")
                    ):
                        merged_pm = dict(parsed)
                        merged_pm["premarket_volume"] = alpaca_candidate["premarket_volume"]
                        if alpaca_candidate.get("premarket_rvol") is not None:
                            merged_pm["premarket_rvol"] = alpaca_candidate["premarket_rvol"]
                        alp_vwap = alpaca_candidate.get("premarket_vwap")
                        yf_pm_p = merged_pm.get("premarket_price")
                        if alp_vwap is not None:
                            merged_pm["premarket_vwap"] = alp_vwap
                            if yf_pm_p is not None:
                                merged_pm["above_premarket_vwap"] = bool(yf_pm_p >= alp_vwap)
                        alp_hi = alpaca_candidate.get("premarket_high")
                        alp_lo = alpaca_candidate.get("premarket_low")
                        if alp_hi is not None and merged_pm.get("premarket_high") is not None:
                            merged_pm["premarket_high"] = max(alp_hi, merged_pm["premarket_high"])
                        if alp_lo is not None and merged_pm.get("premarket_low") is not None:
                            merged_pm["premarket_low"] = min(alp_lo, merged_pm["premarket_low"])
                        if alpaca_candidate.get("premarket_open") is not None:
                            merged_pm["premarket_open"] = alpaca_candidate["premarket_open"]
                        merged_pm["source"] = "alpaca_sip+yfinance"
                        result = merged_pm
                    else:
                        result = parsed
        except Exception as exc:
            if _is_yf_rate_limited_error(exc):
                _YF_COOLDOWN_UNTIL = time.time() + 180.0
                logger.warning("[USIntraday] Yahoo Finance 触发限流 (429)，自动冷却 180s")
            else:
                logger.debug("[USIntraday] 5m extended fetch failed for %s: %s", yf_symbol, exc)

    if result.get("status") != "ok" and ticker_obj is not None and now_ts >= _YF_COOLDOWN_UNTIL:
        # Only hit ticker.info (/quoteSummary) outside regular hours to avoid extra 429 risk
        now_mod = now_et.hour * 60 + now_et.minute
        if not (now_et.weekday() < 5 and _REG_OPEN_MIN <= now_mod < _REG_CLOSE_MIN):
            result = _fallback_extended_from_info(ticker_obj, yf_symbol, prev_close)

    if result.get("status") != "ok" and now_ts < _YF_COOLDOWN_UNTIL and cached:
        return dict(cached[1])

    with _EXTENDED_CACHE_LOCK:
        _EXTENDED_CACHE[yf_symbol] = (now_ts, dict(result))
    return result


def _fallback_extended_from_info(
    ticker: Any,
    yf_symbol: str,
    prev_close: Optional[float],
) -> Dict[str, Any]:
    """Fallback to ticker.info preMarketPrice / postMarketPrice when 5m bars fail."""
    try:
        info = ticker.info or {}
    except Exception:
        info = {}
    if not isinstance(info, dict) or not info:
        return {"status": "unavailable", "symbol": yf_symbol}

    resolved_prev = _safe_float(prev_close) or _safe_float(info.get("regularMarketPreviousClose"))
    pm_price = _safe_float(info.get("preMarketPrice"))
    reg_price = _safe_float(info.get("regularMarketPrice")) or _safe_float(info.get("currentPrice"))
    post_price = _safe_float(info.get("postMarketPrice"))

    pm_gap = _safe_float(info.get("preMarketChangePercent"))
    if pm_gap is not None and abs(pm_gap) < 1.0 and pm_price and resolved_prev and resolved_prev > 0:
        # Recompute explicitly to avoid decimal vs percentage ambiguity across yfinance versions
        pm_gap = (pm_price - resolved_prev) / resolved_prev * 100.0
    elif pm_price and resolved_prev and resolved_prev > 0:
        pm_gap = (pm_price - resolved_prev) / resolved_prev * 100.0

    payload: Dict[str, Any] = {
        "status": "ok" if (pm_price or reg_price) else "prev_close_only",
        "symbol": yf_symbol,
        "prev_regular_close": _round_opt(resolved_prev, 2),
        "has_premarket": pm_price is not None,
        "has_regular": False,
        "has_postmarket": post_price is not None,
        "effective_price": _round_opt(pm_price or reg_price or resolved_prev, 2),
    }
    if pm_price is not None:
        payload["premarket_price"] = _round_opt(pm_price, 2)
        payload["premarket_gap_pct"] = _round_opt(pm_gap, 2)
    if post_price is not None:
        payload["postmarket_price"] = _round_opt(post_price, 2)
    return payload


# ---------------------------------------------------------------------------
# 3. Options Put/Call Ratio & Call/Put Walls
# ---------------------------------------------------------------------------

def summarize_options_chain_frames(
    calls_list: Sequence[pd.DataFrame],
    puts_list: Sequence[pd.DataFrame],
    spot_price: Optional[float] = None,
    expirations: Optional[Sequence[str]] = None,
    min_wall_oi: int = 100,
) -> Dict[str, Any]:
    """Pure summarizer for near-term options chains (unit-testable without network)."""
    valid_calls = [df for df in (calls_list or []) if isinstance(df, pd.DataFrame) and not df.empty]
    valid_puts = [df for df in (puts_list or []) if isinstance(df, pd.DataFrame) and not df.empty]
    if not valid_calls and not valid_puts:
        return {"status": "not_available"}

    calls = pd.concat(valid_calls, ignore_index=True) if valid_calls else pd.DataFrame()
    puts = pd.concat(valid_puts, ignore_index=True) if valid_puts else pd.DataFrame()

    def _sum_col(df: pd.DataFrame, col: str) -> float:
        if df.empty or col not in df.columns:
            return 0.0
        return float(pd.to_numeric(df[col], errors="coerce").fillna(0.0).sum())

    call_vol = _sum_col(calls, "volume")
    put_vol = _sum_col(puts, "volume")
    call_oi = _sum_col(calls, "openInterest")
    put_oi = _sum_col(puts, "openInterest")

    pc_vol_ratio = round(put_vol / call_vol, 2) if call_vol > 0 else None
    pc_oi_ratio = round(put_oi / call_oi, 2) if call_oi > 0 else None

    spot = _safe_float(spot_price)

    def _find_wall(df: pd.DataFrame, *, is_call: bool) -> Tuple[Optional[float], Optional[int]]:
        if df.empty or "strike" not in df.columns or "openInterest" not in df.columns:
            return None, None
        sub = df.copy()
        sub["_strike"] = pd.to_numeric(sub["strike"], errors="coerce")
        sub["_oi"] = pd.to_numeric(sub["openInterest"], errors="coerce").fillna(0.0)
        sub = sub[sub["_strike"].notna() & (sub["_oi"] > 0)]
        if sub.empty:
            return None, None
        if not spot or spot <= 0:
            # 缺少现价锚点时无法区分实值/虚值方向，避免输出可能上下倒挂的阻力/支撑墙
            return None, None
        if is_call:
            # 上方 Call Wall 阻力位必须严格 >= 当前价，防止把刚突破的平值/实值整数关口（如现价 706 时的 700）误标为上方阻力
            directional = sub[sub["_strike"] >= spot]
            if directional.empty:
                return None, None
            filtered = directional[directional["_strike"] <= spot * 1.35]
            sub = filtered if not filtered.empty else directional
        else:
            # 下方 Put Wall 支撑位必须严格 <= 当前价
            directional = sub[sub["_strike"] <= spot]
            if directional.empty:
                return None, None
            filtered = directional[directional["_strike"] >= spot * 0.65]
            sub = filtered if not filtered.empty else directional
        grouped = sub.groupby("_strike")["_oi"].sum()
        if grouped.empty:
            return None, None
        top_strike = float(grouped.idxmax())
        top_oi = int(round(float(grouped.max())))
        if top_oi < max(1, int(min_wall_oi)):
            return None, None
        return round(top_strike, 2), top_oi

    call_wall, call_wall_oi = _find_wall(calls, is_call=True)
    put_wall, put_wall_oi = _find_wall(puts, is_call=False)

    ratio_anchor = pc_vol_ratio if pc_vol_ratio is not None else pc_oi_ratio
    if ratio_anchor is None:
        sentiment = "期权数据有限"
    elif ratio_anchor <= 0.70:
        sentiment = "期权偏多（看涨Call交易活跃）"
    elif ratio_anchor >= 1.15:
        sentiment = "期权偏空/机构对冲升温（看跌Put占比高）"
    else:
        sentiment = "期权多空均衡"

    return {
        "status": "ok",
        "expirations": list(expirations or []),
        "put_call_volume_ratio": pc_vol_ratio,
        "put_call_oi_ratio": pc_oi_ratio,
        "call_wall": call_wall,
        "call_wall_oi": call_wall_oi,
        "put_wall": put_wall,
        "put_wall_oi": put_wall_oi,
        "sentiment_label": sentiment,
    }


def fetch_us_options_positioning(
    stock_code: str,
    spot_price: Optional[float] = None,
    ttl_seconds: int = 1800,
) -> Dict[str, Any]:
    """Fetch near-term options Put/Call ratios and Call/Put OI walls via yfinance."""
    yf_symbol = _to_yf_us_symbol(stock_code)
    if not yf_symbol:
        return {"status": "not_available"}

    now_ts = time.time()
    req_spot = _safe_float(spot_price)
    with _OPTIONS_CACHE_LOCK:
        cached = _OPTIONS_CACHE.get(yf_symbol)
        if cached and (now_ts - cached[0]) < max(60, ttl_seconds):
            cached_payload = dict(cached[1])
            cached_spot = _safe_float(cached_payload.get("_spot_ref"))
            spot_compatible = False
            if req_spot is None or req_spot <= 0:
                spot_compatible = cached_spot is None
            elif cached_spot and cached_spot > 0:
                cw_cached = _safe_float(cached_payload.get("call_wall"))
                pw_cached = _safe_float(cached_payload.get("put_wall"))
                walls_directional = (cw_cached is None or cw_cached >= req_spot) and (
                    pw_cached is None or pw_cached <= req_spot
                )
                spot_compatible = walls_directional and (abs(req_spot - cached_spot) / cached_spot <= 0.005)
            if spot_compatible:
                cached_payload.pop("_spot_ref", None)
                return cached_payload

    result: Dict[str, Any] = {"status": "not_available", "symbol": yf_symbol}
    try:
        import yfinance as yf

        ticker = yf.Ticker(yf_symbol)
        expirations = list(getattr(ticker, "options", ()) or ())
        if expirations:
            today_et = datetime.now(_NY_TZ).date()
            selected: List[str] = []
            for exp_str in expirations:
                try:
                    exp_date = date.fromisoformat(str(exp_str)[:10])
                except ValueError:
                    continue
                delta = (exp_date - today_et).days
                if 0 <= delta <= 35:
                    selected.append(exp_str)
                if len(selected) >= 2:
                    break
            if not selected:
                selected = expirations[:1]

            calls_frames: List[pd.DataFrame] = []
            puts_frames: List[pd.DataFrame] = []
            for exp_str in selected:
                chain = ticker.option_chain(exp_str)
                if getattr(chain, "calls", None) is not None:
                    calls_frames.append(chain.calls)
                if getattr(chain, "puts", None) is not None:
                    puts_frames.append(chain.puts)

            result = summarize_options_chain_frames(
                calls_frames,
                puts_frames,
                spot_price=spot_price,
                expirations=selected,
            )
            result["symbol"] = yf_symbol
    except Exception as exc:
        logger.debug("[USIntraday] Options chain unavailable for %s: %s", yf_symbol, exc)

    to_cache = dict(result)
    if req_spot and req_spot > 0:
        to_cache["_spot_ref"] = req_spot
    with _OPTIONS_CACHE_LOCK:
        _OPTIONS_CACHE[yf_symbol] = (now_ts, to_cache)
    return result


# ---------------------------------------------------------------------------
# 4. Cached US Macro + SPY / QQQ Session Context
# ---------------------------------------------------------------------------

def fetch_us_macro_and_index_context(
    fetcher_manager: Any = None,
    ttl_seconds: int = 300,
) -> Dict[str, Any]:
    """Return cached 10Y Treasury, DXY, VIX, and SPY/QQQ session moves."""
    global _MACRO_CACHE
    now_ts = time.time()
    with _MACRO_CACHE_LOCK:
        if _MACRO_CACHE[1] and (now_ts - _MACRO_CACHE[0]) < max(30, ttl_seconds):
            return dict(_MACRO_CACHE[1])

    macro_raw: Dict[str, Any] = {}
    if fetcher_manager is not None and hasattr(fetcher_manager, "get_macro_snapshot"):
        try:
            macro_raw = fetcher_manager.get_macro_snapshot(region="us") or {}
        except Exception as exc:
            logger.debug("[USIntraday] Macro snapshot fetch failed: %s", exc)

    indices_ext: Dict[str, Dict[str, Any]] = {}
    for idx_symbol in ("SPY", "QQQ", "SMH"):
        snap = fetch_us_extended_snapshot(idx_symbol, ttl_seconds=90)
        if snap.get("status") == "ok":
            change_pct = (
                snap.get("regular_change_pct")
                if snap.get("has_regular")
                else snap.get("premarket_gap_pct")
            )
            indices_ext[idx_symbol] = {
                "price": snap.get("effective_price"),
                "change_pct": change_pct,
                "is_premarket": bool(snap.get("has_premarket") and not snap.get("has_regular")),
                "above_vwap": (
                    snap.get("above_intraday_vwap")
                    if snap.get("has_regular")
                    else snap.get("above_premarket_vwap")
                ),
            }

    vix_item = macro_raw.get("vix") if isinstance(macro_raw, dict) else {}
    vix_val = _safe_float((vix_item or {}).get("value"))
    qqq_chg = _safe_float((indices_ext.get("QQQ") or {}).get("change_pct"))
    spy_chg = _safe_float((indices_ext.get("SPY") or {}).get("change_pct"))

    fear_greed: Dict[str, Any] = {}
    macro_calendar: Dict[str, Any] = {}
    try:
        from src.core.us_market_intelligence import (
            fetch_us_fear_greed_index,
            fetch_us_macro_calendar_alert,
        )

        fear_greed = fetch_us_fear_greed_index(vix_value=vix_val, qqq_change_pct=qqq_chg)
        macro_calendar = fetch_us_macro_calendar_alert()
    except Exception as exc:
        logger.debug("[USIntraday] Fear/Greed or Macro Calendar skipped: %s", exc)

    # Market-wide intraday crash guard flag for sentinel anti-knife protection
    broad_selloff = bool(
        (qqq_chg is not None and qqq_chg <= -1.8)
        or (spy_chg is not None and spy_chg <= -1.5)
        or (vix_val is not None and vix_val >= 28.0 and (qqq_chg or 0.0) < -0.8)
    )

    payload = {
        "status": "ok" if (macro_raw or indices_ext or fear_greed or macro_calendar) else "unavailable",
        "macro": macro_raw if isinstance(macro_raw, dict) else {},
        "indices": indices_ext,
        "fear_greed": fear_greed,
        "macro_calendar": macro_calendar,
        "broad_market_selloff": broad_selloff,
    }
    with _MACRO_CACHE_LOCK:
        _MACRO_CACHE = (now_ts, dict(payload))
    return payload
