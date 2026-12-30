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
_REG_CLOSE_MIN = 16 * 60         # 16:00 ET (normal days; early-close days via _reg_close_min)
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


_BAR_ARCHIVE_LOCK = RLock()


def intraday_bar_archive_dir() -> Optional[str]:
    """Archive directory from ``INTRADAY_BAR_ARCHIVE_DIR`` (default ``data/intraday_bars``; None when disabled).

    Writer and minute backtest share this rule; callers that read ``.env`` must call it
    after the environment is loaded.
    """
    import os

    raw_dir = os.getenv("INTRADAY_BAR_ARCHIVE_DIR")
    base_dir = "data/intraday_bars" if raw_dir is None else raw_dir.strip()
    if not base_dir or base_dir.lower() in ("off", "false", "0", "none"):
        return None
    return base_dir


def _archive_intraday_bars(symbol: str, bars: Optional[pd.DataFrame], *, source: str, now_et: datetime) -> None:
    """Best-effort: keep today's 5m bars on disk for later minute-level backtests of sentinel alerts.

    Directory: ``INTRADAY_BAR_ARCHIVE_DIR`` (default ``data/intraday_bars``; empty / ``off`` disables).
    One CSV per day, symbol and source. Each fetch is merged into it by bar start time:
    a bar present in the new response replaces the stored one (an explicit revision),
    a bar the response leaves out is kept (a sparse response never erases history).
    Duplicate start times inside one response keep the last row, the same rule the live
    parser (``analyze_us_intraday_bars``) uses. Sources are never merged with each other.
    Only completed bars dated *today* (ET) are written; anything else (backfills, test
    fixtures, the still-forming bar) is skipped. The file is replaced atomically.
    """
    import os

    base_dir = intraday_bar_archive_dir()
    if not base_dir:
        return
    if bars is None or getattr(bars, "empty", True) or not symbol:
        return
    try:
        idx = pd.DatetimeIndex(bars.index)
        if idx.tz is None:
            idx = idx.tz_localize("UTC")
        idx = idx.tz_convert(_NY_TZ)
        # 只存已收线的K线（开始时刻 + 5 分钟 <= 当前）：未收线的那根高低收会继续变化，回测不能用
        now_aware = now_et if now_et.tzinfo else now_et.replace(tzinfo=_NY_TZ)
        completed = (idx + pd.Timedelta(minutes=5)) <= pd.Timestamp(now_aware)
        today_mask = (idx.date == now_et.date()) & completed
        if not today_mask.any():
            return
        frame = pd.DataFrame(
            {
                "ts_et": [ts.strftime("%Y-%m-%d %H:%M") for ts in idx[today_mask]],
                "open": pd.to_numeric(bars["Open"], errors="coerce").to_numpy()[today_mask],
                "high": pd.to_numeric(bars["High"], errors="coerce").to_numpy()[today_mask],
                "low": pd.to_numeric(bars["Low"], errors="coerce").to_numpy()[today_mask],
                "close": pd.to_numeric(bars["Close"], errors="coerce").to_numpy()[today_mask],
                "volume": pd.to_numeric(bars["Volume"], errors="coerce").to_numpy()[today_mask],
            }
        )
        # 同一次响应里同一时刻有多行：与实时解析一致，保留最后一行
        frame = frame.drop_duplicates(subset="ts_et", keep="last")
        safe_symbol = "".join(ch for ch in symbol.upper() if ch.isalnum() or ch in ("-", "."))
        day_dir = os.path.join(base_dir, now_et.date().isoformat())
        path = os.path.join(day_dir, f"{safe_symbol}.{source}.csv")
        with _BAR_ARCHIVE_LOCK:
            os.makedirs(day_dir, exist_ok=True)
            if os.path.exists(path):
                try:
                    stored = pd.read_csv(path, dtype={"ts_et": str})
                except pd.errors.EmptyDataError:
                    stored = None  # 空文件：没有可保留的历史
                except Exception as exc:
                    # 已有文件读不出来：不能用本次响应整份替换（会丢掉之前归档的K线），保持原文件，等下次成功读取再合并
                    logger.warning("[USIntraday] 5m bar archive %s unreadable, kept as is: %s", path, exc)
                    return
                if stored is not None and "ts_et" not in stored.columns:
                    logger.warning("[USIntraday] 5m bar archive %s has no ts_et column, kept as is", path)
                    return
                if stored is not None and not stored.empty:
                    # 旧文件里的重复时刻同样按最后一行；本次响应里有的时刻覆盖旧值，没有的保留
                    stored = stored.drop_duplicates(subset="ts_et", keep="last")
                    stored = stored[~stored["ts_et"].isin(frame["ts_et"])]
                    frame = pd.concat([stored[frame.columns.intersection(stored.columns)], frame], ignore_index=True)
            frame = frame.sort_values("ts_et", kind="mergesort").reset_index(drop=True)
            tmp_path = f"{path}.tmp"
            frame.to_csv(tmp_path, index=False)
            os.replace(tmp_path, path)
    except Exception as exc:  # pragma: no cover - archiving must never affect quotes
        logger.debug("[USIntraday] 5m bar archive skipped for %s: %s", symbol, exc)


def _reg_close_min(day: date) -> int:
    """Regular close of ``day`` in minutes after midnight ET (13:00 on early-close days)."""
    try:
        from src.core.trading_calendar import get_us_regular_close_minute

        return int(get_us_regular_close_minute(day))
    except Exception:
        return _REG_CLOSE_MIN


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
    *,
    basis: Optional[Dict[str, Any]] = None,
    feed: Optional[str] = None,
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
    if basis is not None:
        # Only a successful calculation wins. SIP and IEX may have different cutoffs.
        basis.update(
            feed=feed, cutoff_et=f"{cutoff_min // 60:02d}:{cutoff_min % 60:02d}",
            current=_safe_float(today_cum_vol), peers=[_safe_float(v) for v in prior_samples],
        )
    return round(ratio, 2)


def _pullback_bar(row: Optional[pd.Series], source: Optional[str]) -> Dict[str, Any]:
    """Raw OHLCV from the selected row, before any candle-specific price fallbacks."""
    feed = None
    start = end = None
    if row is not None:
        start = row.name.strftime("%H:%M")
        # Match the parser's five-minute bucket, including off-grid live ticks.
        end = (row.name.floor("5min") + pd.Timedelta(minutes=5)).strftime("%H:%M")
        tag = row.get("_is_sip")
        if pd.notna(tag):
            feed = "sip" if bool(tag) else "iex"
        elif source == "yfinance":
            feed = "yfinance"
    bar = {
        key.lower(): _safe_float(row.get(key)) if row is not None else None
        for key in ("Open", "High", "Low", "Close", "Volume")
    }
    if row is not None and row.get("_volume_missing", False):
        bar["volume"] = None
    return dict(bar, start_et=start, end_et=end, feed=feed)


def _pullback_evidence(
    snap: Dict[str, Any], *, now_et: Optional[datetime], source: Optional[str],
    candle: Optional[pd.Series], previous: Optional[pd.Series], previous2: Optional[pd.Series],
    tail: pd.Series, volume_col: Optional[str], peers: List[Tuple[pd.Timestamp, float]],
    rvol_basis: Dict[str, Any], ema20_raw: Optional[float], macd_raw: Optional[Dict[str, float]],
) -> Dict[str, Any]:
    """Freeze inputs used by this snapshot, without reselecting rows or recomputing signals."""
    bar = _pullback_bar(candle, source)
    body_ratio = None
    o, h, low, c = (bar[k] for k in ("open", "high", "low", "close"))
    if None not in (o, h, low, c) and h > low and low <= min(o, c) and max(o, c) <= h:
        body_ratio = _safe_float(abs(c - o) / (h - low))
    bar.update(
        pattern=snap.get("last_bar_pattern_5m") if candle is not None else None,
        clv=_safe_float(snap.get("last_bar_clv")) if candle is not None else None,
        body_ratio=body_ratio,
        bullish_reversal=snap.get("last_bar_bullish_reversal") if candle is not None else None,
    )
    current = bar["volume"] if volume_col == "Volume" else None
    if volume_col == "_iex_vol" and candle is not None and not candle.get("_iex_vol_missing", False):
        current = _safe_float(candle.get("_iex_vol"))
    return {
        "version": 1,
        "source": source,
        "session_date": snap.get("session_date"),
        "asof_et": now_et.isoformat() if now_et is not None else None,
        "bar": bar,
        "prev_bar": _pullback_bar(previous, source) if previous is not None else None,
        "prev2_bar": _pullback_bar(previous2, source) if previous2 is not None else None,
        "tail": dict(_pullback_bar(tail, source), partial=snap.get("tail_bar_is_partial")),
        "volume": {
            "column": volume_col,
            "feed": ("iex" if volume_col == "_iex_vol" else bar["feed"]) if volume_col else None,
            "current": current,
            "peers": [_safe_float(v) for _, v in peers],
            "peer_starts_et": [ts.strftime("%H:%M") for ts, _ in peers],
            "ratio": snap.get("last_bar_vol_ratio_5m"),
        },
        "indicators": {
            "price": snap.get("regular_price"),
            "vwap": _safe_float(snap.get("intraday_vwap")),
            "above_vwap": snap.get("above_intraday_vwap"),
            "rvol": snap.get("intraday_rvol"),
            "rvol_basis": rvol_basis or None,
            "ema20": _safe_float(snap.get("ema20_5m")),
            "ema20_raw": _safe_float(ema20_raw),
            "above_ema20": snap.get("above_ema20_5m"),
            "macd_state": snap.get("macd_5m_state"),
            "macd_dif": _safe_float(snap.get("macd_5m_dif")),
            "macd_dea": _safe_float(snap.get("macd_5m_dea")),
            "macd_hist": _safe_float(snap.get("macd_5m_hist")),
            "macd_prev_hist": _safe_float(snap.get("macd_5m_prev_hist")),
            "macd_raw": {k: _safe_float(v) for k, v in macd_raw.items()} if macd_raw else None,
        },
    }


def analyze_us_intraday_bars(
    df_5m: Optional[pd.DataFrame],
    prev_regular_close: Optional[float] = None,
    now_et: Optional[datetime] = None,
    *,
    source: Optional[str] = None,
) -> Dict[str, Any]:
    """Derive pre-market and regular-session metrics from 5m prepost bars.

    Regular snapshots include best-effort pullback evidence. Its asof_et is the
    cutoff used to classify bars, not the last trade or decision time. The optional
    source labels the snapshot, while Alpaca feed identity comes from each row.
    """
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
    # 稳定排序：同一时刻的多行保持送达顺序，去重保留最后送达的一行（归档与回测读取用同一规则）
    work = work.sort_index(kind="mergesort")
    work = work[~work.index.duplicated(keep="last")]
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
    resolved_prev_date: Optional[date] = None
    for d in reversed(sorted(prior_days_map.keys())):
        reg_prev = prior_days_map[d][
            (prior_days_map[d]["_mod"] >= _REG_OPEN_MIN)
            & (prior_days_map[d]["_mod"] < _reg_close_min(d))
        ]
        if not reg_prev.empty:
            cand_close = _safe_float(reg_prev["Close"].iloc[-1])
            if cand_close and cand_close > 0:
                resolved_prev_close = cand_close
                resolved_prev_date = d
                break
    if resolved_prev_close is None or resolved_prev_close <= 0:
        resolved_prev_close = _safe_float(prev_regular_close)

    pre_df = today_df[(today_df["_mod"] >= _PRE_START_MIN) & (today_df["_mod"] < _REG_OPEN_MIN)]
    # 提前收盘日（如感恩节次日 13:00）之后的K线属于盘后，不能计入常规时段
    reg_close_today = _reg_close_min(target_date)
    reg_df = today_df[(today_df["_mod"] >= _REG_OPEN_MIN) & (today_df["_mod"] < reg_close_today)]
    post_df = today_df[(today_df["_mod"] >= reg_close_today) & (today_df["_mod"] < _POST_END_MIN)]

    has_any_today = not (pre_df.empty and reg_df.empty and post_df.empty)
    payload: Dict[str, Any] = {
        "status": "ok" if has_any_today else "prev_close_only",
        "session_date": target_date.isoformat(),
        "prev_regular_close": _round_opt(resolved_prev_close, 2),
        # 仅元数据：前收取自哪个交易日的 5 分钟线（回退到调用方传入的前收时为 None），供展示层校验日线日期
        "prev_regular_session_date": resolved_prev_date.isoformat() if resolved_prev_date else None,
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

    def _compute_session_rvol(
        session_df: pd.DataFrame, total_vol: float, start_min: int, basis: Optional[Dict[str, Any]] = None,
    ) -> Optional[float]:
        if session_df.empty:
            return None
        cutoff_min = int(session_df["_mod"].iloc[-1])
        if not has_feed_tags:
            return _same_time_rvol(
                prior_days_map=prior_days_map,
                today_cum_vol=total_vol,
                start_min=start_min,
                cutoff_min=cutoff_min,
                basis=basis, feed="yfinance" if source == "yfinance" else None,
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
                basis=basis, feed="sip",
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
                basis=basis, feed="iex",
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
                basis=basis, feed="sip",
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
        rvol_basis: Dict[str, Any] = {}
        reg_rvol = _compute_session_rvol(reg_df, reg_vol, _REG_OPEN_MIN, basis=rvol_basis)
        reg_change_pct = None
        if reg_price and resolved_prev_close and resolved_prev_close > 0:
            reg_change_pct = round((reg_price - resolved_prev_close) / resolved_prev_close * 100.0, 2)

        orb_df = reg_df[reg_df["_mod"] < _ORB_END_MIN]
        orb_high = _safe_float(pd.to_numeric(orb_df["High"], errors="coerce").max()) if not orb_df.empty else None
        orb_low = _safe_float(pd.to_numeric(orb_df["Low"], errors="coerce").min()) if not orb_df.empty else None

        last_row = reg_df.iloc[-1]
        # Prefer the most recent COMPLETED 5m bar when the tail 5m bucket has <5m elapsed,
        # so opening 09:35:xx partial ticks (or duplicate live rows) cannot fake a confirmed 5m candle,
        # repaint MACD, or shift the 15-minute crash lookback window forward into a ~10-minute window.
        now_mod_for_reg: Optional[int] = None
        if now_et is not None and now_et.date() == target_date:
            now_mod_for_reg = now_et.hour * 60 + now_et.minute
        reg_buckets = (reg_df["_mod"] // 5) * 5
        if now_mod_for_reg is not None and _REG_OPEN_MIN <= now_mod_for_reg < reg_close_today:
            # 5 分钟K线按开始时刻标注：09:40 那根覆盖 09:40–09:45，09:45 之前都未收线
            completed_mask = (now_mod_for_reg - reg_buckets) >= 5
            tail_is_partial = not bool(completed_mask.iloc[-1])
            completed_today_reg_df = reg_df[completed_mask]
        else:
            tail_is_partial = False
            completed_today_reg_df = reg_df
        completed_regular_bars = len(completed_today_reg_df)

        # 15 分钟涨跌按真实时间找锚点：参考K线（未收线时取最后一根已收线K线）开始时刻为 B，
        # 锚点取 B-15 那根的收盘（=B-10 时刻价格），没有就取 B-10 那根的开盘；两者都缺（行情有缺口）输出未知。
        # 开盘不足 15 分钟时，已收线两根且开盘已满 12 分钟，按 09:30 开盘价近似。
        return_15m_pct = None
        anchor_15m_df = completed_today_reg_df if tail_is_partial else reg_df
        if reg_price and not anchor_15m_df.empty:
            anchor_15m: Optional[float] = None
            anchor_buckets = (anchor_15m_df["_mod"] // 5) * 5
            ref_bucket = int(anchor_buckets.iloc[-1])
            close_rows = anchor_15m_df[anchor_buckets == ref_bucket - 15]
            open_rows = anchor_15m_df[anchor_buckets == ref_bucket - 10]
            if not close_rows.empty:
                anchor_15m = _safe_float(close_rows["Close"].iloc[-1])
            if not anchor_15m and not open_rows.empty:
                anchor_15m = _safe_float(open_rows["Open"].iloc[0])
            if (
                not anchor_15m
                and tail_is_partial
                and ref_bucket - 5 == _REG_OPEN_MIN
                and now_mod_for_reg is not None
                and (now_mod_for_reg - _REG_OPEN_MIN) >= 12
            ):
                first_rows = anchor_15m_df[anchor_buckets == _REG_OPEN_MIN]
                if not first_rows.empty:
                    anchor_15m = _safe_float(first_rows["Open"].iloc[0])
            if anchor_15m and anchor_15m > 0:
                return_15m_pct = round((reg_price - anchor_15m) / anchor_15m * 100.0, 2)

        candle_row = completed_today_reg_df.iloc[-1] if not completed_today_reg_df.empty else last_row
        prev_candle_row = completed_today_reg_df.iloc[-2] if len(completed_today_reg_df) >= 2 else None
        prev2_candle_row = completed_today_reg_df.iloc[-3] if len(completed_today_reg_df) >= 3 else None
        comp_reg_low = (
            _safe_float(pd.to_numeric(completed_today_reg_df["Low"], errors="coerce").min())
            if not completed_today_reg_df.empty
            else None
        )

        c_close_fb = _safe_float(candle_row["Close"]) or reg_price or 0.0
        l_open = _safe_float(candle_row["Open"]) or c_close_fb
        l_high = _safe_float(candle_row["High"]) or c_close_fb
        l_low = _safe_float(candle_row["Low"]) or c_close_fb
        l_close = c_close_fb
        l_high = max(l_high, l_open, l_close)
        if l_low > 0:
            l_low = min(l_low, l_open, l_close)

        # Live tail-bar anatomy (guards against partial-bar flash dumps & intra-bar upper-wick bull traps)
        live_close_fb = reg_price or l_close
        live_open = _safe_float(last_row["Open"]) or live_close_fb
        live_high = max(_safe_float(last_row["High"]) or live_close_fb, live_open, live_close_fb)
        live_low_raw = _safe_float(last_row["Low"]) or live_close_fb
        live_low = min(live_low_raw, live_open, live_close_fb) if live_low_raw > 0 else live_low_raw
        live_span = max(0.0, live_high - live_low)
        live_upper_wick_ratio = (
            round((live_high - max(live_open, live_close_fb)) / live_span, 2)
            if live_span > 1e-6
            else 0.0
        )
        live_bar_clv = (
            round(max(0.0, min(1.0, (live_close_fb - live_low) / live_span)), 2)
            if live_span > 1e-6
            else 0.5
        )
        live_bar_is_red = bool(live_close_fb < live_open)

        bar_span = max(0.0, l_high - l_low)
        lower_wick_ratio = (
            round((min(l_open, l_close) - l_low) / bar_span, 2)
            if bar_span > 1e-6
            else 0.0
        )
        upper_wick_ratio = (
            round((l_high - max(l_open, l_close)) / bar_span, 2)
            if bar_span > 1e-6
            else 0.0
        )
        bar_clv = (
            round(max(0.0, min(1.0, (l_close - l_low) / bar_span)), 2)
            if bar_span > 1e-6
            else (1.0 if l_close > l_open else 0.5)
        )

        # 5m Candlestick Micro-Structure (filters upper-wick shooting stars & detects genuine 2-bar turns vs inside dead-cat reflexes)
        p_open = _safe_float(prev_candle_row["Open"]) if prev_candle_row is not None else None
        p_high = _safe_float(prev_candle_row["High"]) if prev_candle_row is not None else None
        p_low = _safe_float(prev_candle_row["Low"]) if prev_candle_row is not None else None
        p_close = _safe_float(prev_candle_row["Close"]) if prev_candle_row is not None else None
        prev2_low = _safe_float(prev2_candle_row["Low"]) if prev2_candle_row is not None else None
        p_span = max(0.0, p_high - p_low) if (p_high is not None and p_low is not None) else 0.0
        p_lower_wick = (
            (min(p_open, p_close) - p_low) / p_span
            if (p_open is not None and p_close is not None and p_span > 1e-6)
            else 0.0
        )
        prev_bar_stabilized = bool(
            p_open is not None
            and p_close is not None
            and (
                p_close >= p_open
                or p_lower_wick >= 0.38
                or (prev2_low is not None and p_low >= prev2_low)
            )
        )
        engulfs_prior_red = bool(
            p_open is not None and p_close is not None and p_close < p_open and l_close >= p_open
        )
        higher_low_5m = bool(
            p_low is not None
            and p_close is not None
            and l_close > l_open
            and bar_clv >= 0.50
            and upper_wick_ratio <= 0.45
            and l_low >= p_low
            and l_close > p_close
            and (prev_bar_stabilized or engulfs_prior_red)
        )
        is_two_bar_reversal = False
        if prev_candle_row is not None and l_close > l_open and bar_clv >= 0.55 and upper_wick_ratio <= 0.42:
            if p_open and p_high and p_low and p_close:
                is_bull_engulf = (
                    p_close <= p_open
                    and l_close >= p_open
                    and l_low >= p_low * 0.9985
                )
                is_hl_break = l_low > p_low and l_close > p_high
                is_two_bar_reversal = bool(is_bull_engulf or is_hl_break)

        is_shooting_star = bool(bar_span > 1e-6 and upper_wick_ratio >= 0.50 and bar_clv <= 0.45)
        is_hammer = bool(bar_span > 1e-6 and lower_wick_ratio >= 0.38 and bar_clv >= 0.50 and upper_wick_ratio <= 0.35)
        is_solid_bull = bool(l_close > l_open and bar_clv >= 0.55 and upper_wick_ratio <= 0.40)
        bullish_reversal_bar = bool((is_two_bar_reversal or is_hammer or is_solid_bull) and not is_shooting_star)
        if is_shooting_star:
            pattern_5m = "shooting_star"
        elif is_two_bar_reversal:
            pattern_5m = "bullish_engulfing"
        elif is_hammer:
            pattern_5m = "hammer"
        elif is_solid_bull:
            pattern_5m = "solid_bull"
        elif l_close < l_open and bar_clv <= 0.35:
            pattern_5m = "bearish"
        else:
            pattern_5m = "neutral"

        # Local 5m bar volume ratio vs preceding completed bars (strictly feed-consistent: SIP-vs-SIP or IEX-vs-IEX)
        bar_vol_ratio_5m: Optional[float] = None
        volume_col_used = None
        peer_samples: List[Tuple[pd.Timestamp, float]] = []
        if len(completed_today_reg_df) >= 4:
            vol_col = "Volume"
            peer_df = completed_today_reg_df.iloc[:-1]
            if has_feed_tags:
                if bool(candle_row.get("_is_sip")):
                    peer_df = peer_df[peer_df["_is_sip"].astype(bool)]
                elif "_iex_vol" in completed_today_reg_df.columns:
                    vol_col = "_iex_vol"
                else:
                    peer_df = peer_df.iloc[0:0]
            if not peer_df.empty and vol_col in peer_df.columns:
                volume_col_used = vol_col
                cur_bar_vol = _safe_float(candle_row.get(vol_col)) or 0.0
                values = pd.to_numeric(peer_df[vol_col], errors="coerce").fillna(0.0).tolist()
                peer_samples = [(ts, float(v)) for ts, v in zip(peer_df.index, values) if v > 0][-5:]
                peer_vols = [v for _, v in peer_samples]
                if cur_bar_vol > 0 and len(peer_vols) >= 3:
                    avg_peer_vol = sum(peer_vols) / len(peer_vols)
                    if avg_peer_vol > 0:
                        bar_vol_ratio_5m = round(max(0.05, min(25.0, cur_bar_vol / avg_peer_vol)), 2)

        # Continuous Regular-Session 5m EMA20 & MACD(12, 26, 9) across prior regular days + today's completed bars
        ema20_raw: Optional[float] = None
        macd_raw: Optional[Dict[str, float]] = None
        ema20_5m: Optional[float] = None
        above_ema20_5m: Optional[bool] = None
        macd_5m_dif: Optional[float] = None
        macd_5m_dea: Optional[float] = None
        macd_5m_hist: Optional[float] = None
        macd_5m_prev_hist: Optional[float] = None
        macd_5m_state: Optional[str] = None
        if not completed_today_reg_df.empty:
            prior_close_mins = work["_date"].map(lambda d: _reg_close_min(d))
            prior_reg_df = work[
                (work["_date"] < target_date)
                & (work["_mod"] >= _REG_OPEN_MIN)
                & (work["_mod"] < prior_close_mins)
            ]
            today_closes_s = pd.to_numeric(completed_today_reg_df["Close"], errors="coerce")
            if not prior_reg_df.empty:
                prior_closes_s = pd.to_numeric(prior_reg_df["Close"], errors="coerce")
                prev_reg_last = _safe_float(prior_closes_s.dropna().iloc[-1]) if not prior_closes_s.dropna().empty else None
                # Gap-adjust prior regular-session closes to today's opening level when an overnight gap >= 0.8%
                # occurs, preventing an overnight jump from injecting a fake positive step-impulse into 5m MACD/EMA20
                # during a continuous Gap-and-Fade selloff.
                if (
                    reg_open
                    and reg_open > 0
                    and prev_reg_last
                    and prev_reg_last > 0
                    and abs(reg_open - prev_reg_last) / prev_reg_last >= 0.008
                ):
                    prior_closes_s = prior_closes_s * (reg_open / prev_reg_last)
                completed_reg_series = pd.concat([prior_closes_s, today_closes_s], axis=0)
            else:
                completed_reg_series = today_closes_s
            reg_closes_5m = completed_reg_series.dropna()
            if len(reg_closes_5m) >= 15 and reg_price is not None:
                ema20_raw = float(reg_closes_5m.ewm(span=20, adjust=False).mean().iloc[-1])
                ema20_5m = round(ema20_raw, 2)
                above_ema20_5m = bool(reg_price >= ema20_raw)
            if len(reg_closes_5m) >= 35:
                ema12_s = reg_closes_5m.ewm(span=12, adjust=False).mean()
                ema26_s = reg_closes_5m.ewm(span=26, adjust=False).mean()
                dif_s = ema12_s - ema26_s
                dea_s = dif_s.ewm(span=9, adjust=False).mean()
                hist_s = (dif_s - dea_s) * 2.0

                dif_now = float(dif_s.iloc[-1])
                dea_now = float(dea_s.iloc[-1])
                hist_now = float(hist_s.iloc[-1])
                dif_prev = float(dif_s.iloc[-2])
                dea_prev = float(dea_s.iloc[-2])
                hist_prev = float(hist_s.iloc[-2])
                dif_2ago = float(dif_s.iloc[-3])
                hist_2ago = float(hist_s.iloc[-3])
                macd_raw = {
                    "dif": dif_now, "dea": dea_now, "hist": hist_now,
                    "prev_dif": dif_prev, "prev_dea": dea_prev, "prev_hist": hist_prev,
                    "dif_2ago": dif_2ago, "hist_2ago": hist_2ago,
                }

                macd_5m_dif = round(dif_now, 4)
                macd_5m_dea = round(dea_now, 4)
                macd_5m_hist = round(hist_now, 4)
                macd_5m_prev_hist = round(hist_prev, 4)

                ref_px = l_close or reg_price or 100.0
                eps_hist = max(1e-4, ref_px * 0.00008)
                price_not_falling = p_close is None or l_close >= p_close * 0.9995
                dif_slope_improving = (dif_now - dif_prev) >= (dif_prev - dif_2ago) - eps_hist * 0.15
                if dif_now >= dea_now and dif_prev < dea_prev:
                    macd_5m_state = "golden_cross"
                elif dif_now >= dea_now:
                    sharp_one_bar_fade = (
                        hist_prev > 0
                        and (hist_prev - hist_now) >= max(eps_hist * 3.0, abs(hist_prev) * 0.30)
                    )
                    two_bar_rollover = (
                        (hist_prev - hist_now) > eps_hist * 0.25
                        and (hist_2ago - hist_prev) > eps_hist * 0.25
                        and dif_now < dif_prev
                    )
                    if sharp_one_bar_fade or two_bar_rollover:
                        macd_5m_state = "bullish_fading"
                    else:
                        macd_5m_state = "bullish"
                elif (
                    hist_now > hist_prev + eps_hist * 0.20
                    and price_not_falling
                    and dif_slope_improving
                ):
                    macd_5m_state = "converging_up"
                elif hist_now >= hist_prev - eps_hist * 0.20:
                    macd_5m_state = "stabilizing"
                else:
                    macd_5m_state = "bearish_accelerating"

        if now_mod_for_reg is not None and now_mod_for_reg >= _REG_OPEN_MIN:
            if now_mod_for_reg >= reg_close_today:
                elapsed_mins_open = reg_close_today - _REG_OPEN_MIN
            else:
                elapsed_mins_open = max(1, now_mod_for_reg - _REG_OPEN_MIN)
        else:
            elapsed_mins_open = max(5, reg_cutoff - _REG_OPEN_MIN + 5)

        # Intraday Close Quality (CLV) & Gap-Retention / Gap-and-Fade diagnostics
        reg_span = (reg_high - reg_low) if (reg_high is not None and reg_low is not None) else 0.0
        regular_clv = (
            round(max(0.0, min(1.0, (reg_price - reg_low) / reg_span)), 3)
            if (reg_price is not None and reg_low is not None and reg_span > 1e-6)
            else None
        )
        opening_gap_pct = (
            round((reg_open - resolved_prev_close) / resolved_prev_close * 100.0, 2)
            if (reg_open and resolved_prev_close and resolved_prev_close > 0)
            else None
        )
        open_to_close_pct = (
            round((reg_price - reg_open) / reg_open * 100.0, 2)
            if (reg_price and reg_open and reg_open > 0)
            else None
        )
        above_reg_vwap = (
            bool(reg_price >= reg_vwap)
            if (reg_price is not None and reg_vwap is not None)
            else None
        )
        is_gap_and_fade = bool(
            opening_gap_pct is not None
            and opening_gap_pct >= 1.2
            and open_to_close_pct is not None
            and open_to_close_pct <= -0.8
            and (above_reg_vwap is False or (regular_clv is not None and regular_clv <= 0.30))
        )

        payload.update(
            {
                "regular_price": _round_opt(reg_price, 2),
                "regular_open": _round_opt(reg_open, 2),
                "regular_high": _round_opt(reg_high, 2),
                "regular_low": _round_opt(reg_low, 2),
                "regular_volume": int(round(reg_vol)),
                "regular_change_pct": reg_change_pct,
                "opening_gap_pct": opening_gap_pct,
                "open_to_close_pct": open_to_close_pct,
                "regular_clv": regular_clv,
                "is_gap_and_fade": is_gap_and_fade,
                "intraday_vwap": reg_vwap,
                "above_intraday_vwap": above_reg_vwap,
                "intraday_rvol": reg_rvol,
                "orb_high": _round_opt(orb_high, 2),
                "orb_low": _round_opt(orb_low, 2),
                "return_15m_pct": return_15m_pct,
                "minutes_since_open": elapsed_mins_open,
                "completed_regular_bars": completed_regular_bars,
                "tail_bar_is_partial": tail_is_partial,
                "completed_regular_low": _round_opt(comp_reg_low, 2),
                "last_completed_bar_close": _round_opt(l_close, 2),
                "last_completed_bar_low": _round_opt(l_low, 2),
                "last_completed_bar_high": _round_opt(_safe_float(candle_row["High"]), 2),
                # 当日已收线常规盘K线的 [开始时刻, 最低, 最高]：哨兵据此只看"上次检查之后"新收线的K线，
                # 判断两次轮询之间是否跌穿保护线 / 创新高（不能用全天高低代替）
                # 每项为 [开始时刻, 最低, 最高, 收盘]
                "completed_regular_bar_extremes": [
                    [
                        f"{int(m) // 60:02d}:{int(m) % 60:02d}",
                        _round_opt(_safe_float(lo), 2),
                        _round_opt(_safe_float(hi), 2),
                        _round_opt(_safe_float(cl), 2),
                    ]
                    for m, lo, hi, cl in zip(
                        completed_today_reg_df["_mod"],
                        completed_today_reg_df["Low"],
                        completed_today_reg_df["High"],
                        completed_today_reg_df["Close"],
                    )
                ],
                "live_bar_is_red": live_bar_is_red,
                "live_bar_upper_wick_ratio": live_upper_wick_ratio,
                "live_bar_clv": live_bar_clv,
                "last_bar_is_green": bool(l_close >= l_open),
                "last_bar_lower_wick_ratio": lower_wick_ratio,
                "last_bar_upper_wick_ratio": upper_wick_ratio,
                "last_bar_clv": bar_clv,
                "last_bar_higher_low": higher_low_5m,
                "last_bar_bullish_reversal": bullish_reversal_bar,
                "last_bar_pattern_5m": pattern_5m,
                "last_bar_vol_ratio_5m": bar_vol_ratio_5m,
                "ema20_5m": ema20_5m,
                "above_ema20_5m": above_ema20_5m,
                "macd_5m_dif": macd_5m_dif,
                "macd_5m_dea": macd_5m_dea,
                "macd_5m_hist": macd_5m_hist,
                "macd_5m_prev_hist": macd_5m_prev_hist,
                "macd_5m_state": macd_5m_state,
                "regular_last_time_et": reg_df.index[-1].strftime("%H:%M"),
            }
        )
        try:
            # The legacy first-bucket fallback uses the live row. Never call it a completed candle.
            payload["pullback_evidence"] = _pullback_evidence(
                payload, now_et=now_et, source=source,
                candle=candle_row if completed_regular_bars else None,
                previous=prev_candle_row, previous2=prev2_candle_row, tail=last_row,
                volume_col=volume_col_used, peers=peer_samples, rvol_basis=rvol_basis,
                ema20_raw=ema20_raw, macd_raw=macd_raw,
            )
        except Exception as exc:
            logger.debug("[USIntraday] Pullback evidence unavailable: %s", exc)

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

    close_min = _reg_close_min(now_et.date())
    if _REG_OPEN_MIN <= now_mod < close_min:
        if not parsed.get("has_regular"):
            return False
        reg_mod = _parse_hhmm_to_minutes(parsed.get("regular_last_time_et"))
        return bool(reg_mod is not None and (now_mod - reg_mod) <= 20)

    if close_min <= now_mod < _POST_END_MIN:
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
                    alpaca_parsed = analyze_us_intraday_bars(
                        alpaca_df, prev_regular_close=prev_close, now_et=now_et, source="alpaca_iex",
                    )
                    if alpaca_parsed.get("status") == "ok":
                        alpaca_parsed["symbol"] = yf_symbol
                        alpaca_parsed["source"] = "alpaca_iex"
                        _archive_intraday_bars(yf_symbol, alpaca_df, source="alpaca_iex", now_et=now_et)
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
            parsed = analyze_us_intraday_bars(
                df_5m, prev_regular_close=prev_close, now_et=now_et, source="yfinance",
            )
            if parsed.get("status") == "ok":
                parsed["symbol"] = yf_symbol
                parsed["source"] = "yfinance"
                _archive_intraday_bars(yf_symbol, df_5m, source="yfinance", now_et=now_et)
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
        if not (now_et.weekday() < 5 and _REG_OPEN_MIN <= now_mod < _reg_close_min(now_et.date())):
            result = _fallback_extended_from_info(ticker_obj, yf_symbol, prev_close)

    if result.get("status") != "ok" and now_ts < _YF_COOLDOWN_UNTIL and cached:
        return dict(cached[1])

    # A premarket merge can change the snapshot label. Per-row regular feeds stay untouched.
    evidence = result.get("pullback_evidence")
    if isinstance(evidence, dict):
        evidence["source"] = result.get("source")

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
