# -*- coding: utf-8 -*-
"""
===================================
交易日历模块 (Issue #373)
===================================

职责：
1. 按市场（A股/港股/美股）判断当日是否为交易日
2. 按市场时区取“今日”日期，避免服务器 UTC 导致日期错误
3. 支持 per-stock 过滤：只分析当日开市市场的股票

依赖：exchange-calendars（可选，不可用时 fail-open）
"""

import logging
from datetime import date, datetime, timedelta, timezone
from typing import Optional, Set

logger = logging.getLogger(__name__)

# Exchange-calendars availability
_XCALS_AVAILABLE = False
try:
    import exchange_calendars as xcals
    _XCALS_AVAILABLE = True
except ImportError:
    logger.warning(
        "exchange-calendars not installed; trading day check disabled. "
        "Run: pip install exchange-calendars"
    )

# Market -> exchange code (exchange-calendars)
MARKET_EXCHANGE = {"cn": "XSHG", "hk": "XHKG", "us": "XNYS"}

# Market -> IANA timezone for "today"
MARKET_TIMEZONE = {
    "cn": "Asia/Shanghai",
    "hk": "Asia/Hong_Kong",
    "us": "America/New_York",
}


def _normalize_market_code(code: str) -> str:
    """Normalize exchange-prefixed/suffixed stock codes for market detection."""
    normalized = (code or "").strip().upper()
    if not normalized:
        return ""

    for suffix in (".SH", ".SZ", ".SS", ".BJ"):
        if normalized.endswith(suffix):
            digits = normalized[: -len(suffix)]
            if digits.isdigit() and len(digits) in (5, 6):
                return digits

    for prefix in ("SH", "SZ", "SS", "BJ"):
        if normalized.startswith(prefix):
            digits = normalized[len(prefix):]
            if digits.isdigit() and len(digits) in (5, 6):
                return digits

    return normalized


def _is_hk_stock_code(code: str) -> bool:
    """Lightweight HK code detector without importing heavy fetcher modules."""
    normalized = (code or "").strip().upper()
    if normalized.endswith(".HK"):
        digits = normalized[:-3]
        return digits.isdigit() and 1 <= len(digits) <= 5
    if normalized.startswith("HK"):
        digits = normalized[2:]
        return digits.isdigit() and 1 <= len(digits) <= 5
    return normalized.isdigit() and 1 <= len(normalized) <= 5


def get_market_for_stock(code: str) -> Optional[str]:
    """
    Infer market region for a stock code.

    Returns:
        'cn' | 'hk' | 'us' | None (None = unrecognized, fail-open: treat as open)
    """
    if not code or not isinstance(code, str):
        return None
    raw_code = (code or "").strip().upper()
    code = _normalize_market_code(raw_code)

    from data_provider.us_index_mapping import is_us_stock_code, is_us_index_code

    if is_us_stock_code(raw_code) or is_us_index_code(raw_code) or is_us_stock_code(code) or is_us_index_code(code):
        return "us"
    if _is_hk_stock_code(raw_code) or _is_hk_stock_code(code):
        return "hk"
    # A-share: 6-digit numeric
    if code.isdigit() and len(code) == 6:
        return "cn"
    return None


def is_market_open(market: str, check_date: date) -> bool:
    """
    Check if the given market is open on the given date.

    Fail-open: returns True if exchange-calendars unavailable or date out of range.

    Args:
        market: 'cn' | 'hk' | 'us'
        check_date: Date to check

    Returns:
        True if trading day (or fail-open), False otherwise
    """
    if not _XCALS_AVAILABLE:
        return True
    ex = MARKET_EXCHANGE.get(market)
    if not ex:
        return True
    try:
        cal = xcals.get_calendar(ex)
        session = datetime(check_date.year, check_date.month, check_date.day)
        return cal.is_session(session)
    except Exception as e:
        logger.warning("trading_calendar.is_market_open fail-open: %s", e)
        return True


def has_exchange_calendar() -> bool:
    """True when exchange-calendars is installed, i.e. ``is_market_open`` reflects real holidays
    instead of failing open."""
    return _XCALS_AVAILABLE


_US_REGULAR_CLOSE_MINUTE = 16 * 60
_US_CLOSE_CACHE: dict = {}


def get_us_regular_close_minute(check_date: date) -> int:
    """Regular-session close of ``check_date`` as minutes after midnight ET.

    Early-close days (e.g. the day after Thanksgiving) return 13:00 = 780.
    Without exchange-calendars, or for non-sessions, returns 16:00 = 960.
    """
    if not _XCALS_AVAILABLE:
        return _US_REGULAR_CLOSE_MINUTE
    key = check_date.isoformat()
    cached = _US_CLOSE_CACHE.get(key)
    if cached is not None:
        return cached
    minute = _US_REGULAR_CLOSE_MINUTE
    try:
        import pandas as pd
        from zoneinfo import ZoneInfo

        cal = xcals.get_calendar("XNYS")
        session = pd.Timestamp(check_date)
        if cal.is_session(session):
            close_ts = cal.session_close(session)
            if close_ts.tzinfo is None:
                close_ts = close_ts.tz_localize("UTC")
            close_et = close_ts.tz_convert(ZoneInfo("America/New_York"))
            minute = int(close_et.hour) * 60 + int(close_et.minute)
    except Exception as exc:
        logger.debug("get_us_regular_close_minute fallback 16:00: %s", exc)
    if len(_US_CLOSE_CACHE) > 512:
        _US_CLOSE_CACHE.clear()
    _US_CLOSE_CACHE[key] = minute
    return minute


def count_trading_sessions(start: date, end: date, market: str = "us") -> int:
    """Count trading sessions in ``(start, end]`` for the given market.

    Calendar-day arithmetic mis-handles long weekends and exchange holidays
    (Friday -> Tuesday is 4 calendar days but 1 session).  This helper keeps
    screener evaluation windows and monitoring windows in trading time.
    """
    if end <= start:
        return 0
    if not _XCALS_AVAILABLE:
        # Fail-open: count weekdays so a missing dependency does not stall the
        # learning loop entirely.
        cursor = start + timedelta(days=1)
        count = 0
        while cursor <= end:
            if cursor.weekday() < 5:
                count += 1
            cursor += timedelta(days=1)
        return count

    try:
        count = 0
        cursor = start + timedelta(days=1)
        while cursor <= end:
            if is_market_open(market, cursor):
                count += 1
            cursor += timedelta(days=1)
        return count
    except Exception as exc:
        logger.warning("count_trading_sessions fail-open: %s", exc)
        return (end - start).days


def get_open_markets_today() -> Set[str]:
    """
    Get markets that are open today (by each market's local timezone).

    Returns:
        Set of market keys ('cn', 'hk', 'us') that are trading today
    """
    if not _XCALS_AVAILABLE:
        return {"cn", "hk", "us"}
    result: Set[str] = set()
    from zoneinfo import ZoneInfo
    for mkt, tz_name in MARKET_TIMEZONE.items():
        try:
            tz = ZoneInfo(tz_name)
            today = datetime.now(tz).date()
            if is_market_open(mkt, today):
                result.add(mkt)
        except Exception as e:
            logger.warning("get_open_markets_today fail-open for %s: %s", mkt, e)
            result.add(mkt)
    return result


def get_market_today(market: Optional[str]) -> date:
    """
    Return today's date in the market's local timezone.

    Args:
        market: 'cn' | 'hk' | 'us' | None

    Returns:
        Local calendar date for the given market; falls back to server-local date
        when market is unknown or timezone resolution fails.
    """
    if market not in MARKET_TIMEZONE:
        return date.today()

    try:
        from zoneinfo import ZoneInfo

        tz = ZoneInfo(MARKET_TIMEZONE[market])
        return datetime.now(tz).date()
    except Exception as e:
        logger.warning("get_market_today fail-open for %s: %s", market, e)
        return date.today()


def get_market_now(market: Optional[str] = None) -> datetime:
    """Return the current datetime in the market's local timezone.

    Unlike ``get_market_today`` (which returns only the date), this function
    returns a full timezone-aware ``datetime``.  Useful when callers need to
    compare intraday timestamps or pin a clock for deterministic tests.

    Falls back to ``datetime.now(timezone.utc)`` when the market is unknown or
    timezone resolution fails.
    """
    if market not in MARKET_TIMEZONE:
        return datetime.now(timezone.utc)

    try:
        from zoneinfo import ZoneInfo

        tz = ZoneInfo(MARKET_TIMEZONE[market])
        return datetime.now(tz)
    except Exception as e:
        logger.warning("get_market_now fail-open for %s: %s", market, e)
        return datetime.now(timezone.utc)


# Market trading-hour windows (local time, half-open: [start, end))
# Used for session labelling; not for gating logic (is_market_open handles that).
_MARKET_HOURS = {
    "cn": {"pre_start": 9, "open_start": 9.5, "close_end": 15, "post_end": 15.5},
    "hk": {"pre_start": 9, "open_start": 9.5, "close_end": 16, "post_end": 16.5},
    "us": {"pre_start": 4, "open_start": 9.5, "close_end": 16, "post_end": 20},
}


def get_market_session(market: Optional[str]) -> str:
    """
    Return a label describing the current trading session for the given market.

    Returns one of:
        'pre_market'  – before regular trading hours but within pre-market window
        'trading'     – regular trading hours (market open)
        'post_market' – after close but within extended hours
        'closed'      – outside all windows or non-trading day

    Fail-open: returns 'unknown' if market is unrecognised or timezone fails.
    """
    if not market or market not in MARKET_TIMEZONE:
        return "unknown"

    hours = _MARKET_HOURS.get(market)
    if not hours:
        return "unknown"

    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(MARKET_TIMEZONE[market])
        now = datetime.now(tz)
        today = now.date()

        # Non-trading day → closed regardless of clock
        if not is_market_open(market, today):
            return "closed"

        fractional_hour = now.hour + now.minute / 60.0
        if fractional_hour < hours["pre_start"]:
            return "closed"
        if fractional_hour < hours["open_start"]:
            return "pre_market"
        if fractional_hour < hours["close_end"]:
            return "trading"
        if fractional_hour < hours["post_end"]:
            return "post_market"
        return "closed"
    except Exception as e:
        logger.warning("get_market_session fail-open for %s: %s", market, e)
        return "unknown"


_SESSION_LABEL = {
    "pre_market": "⏳ 盘前数据（尚未开盘，以下为前一交易日收盘价或盘前价）",
    "trading": "📈 盘中实时数据",
    "post_market": "🔒 盘后数据（已收盘）",
    "closed": "🔒 休市数据（非交易日或交易时段外）",
    "unknown": "ℹ️ 数据时效未知",
}


def get_elapsed_session_minutes(market: Optional[str], now: Optional[datetime] = None) -> Optional[int]:
    """Return elapsed regular-session minutes, or None outside the session."""
    hours = _MARKET_HOURS.get(market or "")
    if not hours:
        return None
    if get_market_session(market) != "trading":
        return None
    try:
        from zoneinfo import ZoneInfo

        tz = ZoneInfo(MARKET_TIMEZONE[market])
        current = now or datetime.now(tz)
        if current.tzinfo is None:
            current = current.replace(tzinfo=tz)
        open_hour = float(hours["open_start"])
        close_hour = float(hours["close_end"])
        open_minutes = int(open_hour * 60)
        close_minutes = int(close_hour * 60)
        now_minutes = current.hour * 60 + current.minute
        elapsed = now_minutes - open_minutes
        total = close_minutes - open_minutes
        if elapsed <= 0 or elapsed >= total:
            return None
        return elapsed
    except Exception:
        return None


def get_session_label(market: Optional[str]) -> str:
    """Return a human-readable Chinese label for the current market session."""
    session = get_market_session(market)
    return _SESSION_LABEL.get(session, _SESSION_LABEL["unknown"])


def compute_effective_region(
    config_region: str, open_markets: Set[str]
) -> Optional[str]:
    """
    Compute effective market review region given config and open markets.

    Args:
        config_region: From MARKET_REVIEW_REGION ('cn' | 'hk' | 'us' | 'both' | 'all' | 'auto')
        open_markets: Markets open today

    Returns:
        None: caller uses config default (check disabled)
        '': all relevant markets closed, skip market review
        'cn' | 'hk' | 'us' | 'both' | 'all': effective subset for today
    """
    # 'auto' behaves like 'all' — review whichever markets are open today
    if config_region == "auto":
        config_region = "all"
    if config_region not in ("cn", "hk", "us", "both", "all"):
        config_region = "cn"
    if config_region == "cn":
        return "cn" if "cn" in open_markets else ""
    if config_region == "hk":
        return "hk" if "hk" in open_markets else ""
    if config_region == "us":
        return "us" if "us" in open_markets else ""
    if config_region == "both":
        parts = []
        if "cn" in open_markets:
            parts.append("cn")
        if "us" in open_markets:
            parts.append("us")
        if not parts:
            return ""
        return "both" if len(parts) == 2 else parts[0]

    # all
    parts = []
    if "cn" in open_markets:
        parts.append("cn")
    if "hk" in open_markets:
        parts.append("hk")
    if "us" in open_markets:
        parts.append("us")
    if not parts:
        return ""
    if len(parts) == 3:
        return "all"
    if len(parts) == 2:
        combo = "+".join(parts)
        return combo
    return parts[0]
