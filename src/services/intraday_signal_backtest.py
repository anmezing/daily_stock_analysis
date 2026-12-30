# -*- coding: utf-8 -*-
"""Minute-level backtest of US intraday-sentinel alerts (signal ledger + archived 5m bars).

Read-only: reads ``sentinel_alert_log`` and the 5m bar CSVs written by
``src/core/us_intraday_metrics._archive_intraday_bars`` (``INTRADAY_BAR_ARCHIVE_DIR``).

No look-ahead:
- an entry fills at the **open of the first bar that starts at or after** the alert
  time (plus the measured push latency when known); nothing earlier is used;
- costs: ``BACKTEST_COMMISSION_BPS + BACKTEST_SLIPPAGE_BPS`` per side, plus half of
  ``--spread-bps`` per side;
- a bar that touches both the shown stop and the shown target is ``ambiguous``
  (reported with both bounds, excluded from win/loss);
- no bar after the alert on that day → ``unfilled`` / ``data_insufficient``
  (never counted as a correct call); results never cross the overnight gap.

Retries of one event (same ``event_id``) count once. Record-only candidates
(``record_only=true``) are evaluated in their own group so a filter can be judged
against the trades it skipped.

Pullback diagnostics use the stage recorded at trigger time. Each archive is
replayed independently through the recorded completed candle only. Revisions
are possible and the archive filename cannot establish the original bar feed.

Run: ``python -m src.services.intraday_signal_backtest --since 2026-12-01 [--until ...] [--format md|json]``
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import statistics
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

_NY = ZoneInfo("America/New_York")
ENTRY_KINDS = ("breakout_buy", "pullback_buy", "breakout_confirm")
EXIT_KINDS = ("hard_stop", "trailing_profit_exit", "stop_touch", "stop_unverified")
TAKE_PROFIT_KINDS = ("take_profit_1",)
HORIZONS_MIN = (15, 30, 60)
FALSE_BREAKOUT_MINUTES = 30
BAR_MINUTES = timedelta(minutes=5)
# 重新入场去重候选的样本规则版本：哨兵写入时带上，回测只把当前版本、证据齐全的行放进对照组
REENTRY_CANDIDATE_RULE = 2


@dataclass
class Bar:
    start: datetime  # ET, bar start
    open: float
    high: float
    low: float
    close: float
    volume: Optional[float] = None


def _session_close(day: date) -> datetime:
    """Regular close of ``day`` in ET from the trading calendar (13:00 on early-close days)."""
    try:
        from src.core.trading_calendar import get_us_regular_close_minute

        minute = int(get_us_regular_close_minute(day))
    except Exception:
        minute = 16 * 60
    return datetime(day.year, day.month, day.day, minute // 60, minute % 60, tzinfo=_NY)


def load_bars(archive_dir: str, day: date, symbol: str) -> List[Bar]:
    """Load archived 5m bars for one day, regular session only (open to calendar close).

    A bar is kept only when it starts at/after 09:30 and ends at/before the session
    close, so post-market bars (16:00 on normal days, 13:00 on early-close days) never
    enter intraday results. Rows with the same start time inside one file keep the last
    one (the live parser's rule; older archives may still hold such duplicates). Among
    several sources the one with more distinct regular-session start times wins
    (post-market rows do not count); sources are never mixed.
    """
    _, bars = _execution_bars(_load_bar_sources(archive_dir, day, symbol))
    return bars


def _execution_bars(sources: Dict[str, List[Bar]]) -> Tuple[Optional[str], List[Bar]]:
    return max(sources.items(), key=lambda pair: len(pair[1]), default=(None, []))


def _load_bar_sources(archive_dir: str, day: date, symbol: str) -> Dict[str, List[Bar]]:
    """Keep the individual archives for replay without changing the execution source rule."""
    day_dir = os.path.join(archive_dir, day.isoformat())
    if not os.path.isdir(day_dir):
        return {}
    open_at = datetime(day.year, day.month, day.day, 9, 30, tzinfo=_NY)
    close_at = _session_close(day)
    sources: Dict[str, List[Bar]] = {}
    prefix = f"{symbol.upper()}."
    for name in sorted(os.listdir(day_dir)):
        if not (name.upper().startswith(prefix) and name.endswith(".csv")):
            continue
        by_start: Dict[datetime, Bar] = {}
        with open(os.path.join(day_dir, name), encoding="utf-8-sig") as handle:
            for rec in csv.DictReader(handle):
                try:
                    start = datetime.strptime(rec["ts_et"], "%Y-%m-%d %H:%M").replace(tzinfo=_NY)
                    vals = [float(rec[k]) for k in ("open", "high", "low", "close")]
                except (KeyError, TypeError, ValueError):
                    continue
                if any(math.isnan(v) or v <= 0 for v in vals):
                    continue
                if start < open_at or start + BAR_MINUTES > close_at:
                    continue
                by_start[start] = Bar(start, *vals, volume=_f(rec.get("volume")))  # 同时刻保留最后一行
        sources[name[len(prefix):-4]] = sorted(by_start.values(), key=lambda b: b.start)
    return sources


def _f(value: Any) -> Optional[float]:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(num) else num


def _pct(a: float, b: float) -> float:
    return (a / b - 1.0) * 100.0


def _contiguous(bars: Sequence[Bar]) -> bool:
    return all(b.start - a.start <= BAR_MINUTES for a, b in zip(bars, bars[1:]))


def _first_expected_start(alert_at: datetime) -> datetime:
    """Latest acceptable start of the first bar after the alert: the next 5m boundary strictly after it.

    11:01 -> 11:05; 11:00:00 -> 11:05 (the 11:00 bar may already be underway when the
    alert is read, so one bar of slack). A first available bar later than this means the
    bars right after the alert are missing.
    """
    base = alert_at.replace(second=0, microsecond=0)
    step = int(BAR_MINUTES.total_seconds() // 60)
    return base + timedelta(minutes=step - base.minute % step)


def _entry_gap(after: Sequence[Bar], alert_at: datetime) -> bool:
    """The first available bar is later than the first bar that should exist after the alert."""
    return bool(after) and after[0].start > _first_expected_start(alert_at)


def evaluate_entry(
    bars: Sequence[Bar],
    *,
    alert_at: datetime,
    stop: Optional[float],
    target: Optional[float],
    trigger: Optional[float],
    cost: float,
    session_close: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Simulate one long entry from the first bar starting at/after ``alert_at``.

    ``status``: ``filled`` (result known), ``unfilled`` (no bar after the alert),
    ``data_gap`` (missing bars before the exit: a stop/target inside the gap cannot be
    excluded), ``incomplete`` (data ends before the session close without an exit).
    Only ``filled`` rows carry ``net_return_pct``.
    """
    after = [b for b in bars if b.start >= alert_at]
    if not after:
        return {"status": "unfilled"}
    if _entry_gap(after, alert_at):
        # 提醒之后应有的第一根K线缺失（停牌或归档中断无法区分）：不用后面的K线冒充成交
        return {"status": "data_gap", "gap_after": "alert",
                "expected_entry": _first_expected_start(alert_at).strftime("%H:%M"),
                "first_bar": after[0].start.strftime("%H:%M")}
    entry_bar = after[0]
    fill = entry_bar.open * (1 + cost)
    close_at = session_close or _session_close(entry_bar.start.date())
    out: Dict[str, Any] = {"status": "filled", "entry_time": entry_bar.start.strftime("%H:%M"), "fill": round(fill, 4)}
    exit_price: Optional[float] = None
    exit_reason: Optional[str] = None
    mfe = mae = 0.0
    prev: Optional[Bar] = None
    for bar in after:
        if prev is not None and bar.start - prev.start > BAR_MINUTES:
            out.update(status="data_gap", gap_after=prev.start.strftime("%H:%M"))
            break
        prev = bar
        mfe = max(mfe, _pct(bar.high, fill))
        mae = min(mae, _pct(bar.low, fill))
        if bar is not entry_bar:
            # 隔根跳空：开盘已越过止损或目标时，先于本根之后的高低点发生，按开盘价成交，不算歧义
            if stop is not None and bar.open <= stop:
                exit_price, exit_reason = bar.open, "stop"
                out["gap_fill"] = True
                break
            if target is not None and bar.open >= target:
                exit_price, exit_reason = bar.open, "target"
                out["gap_fill"] = True
                break
        hit_stop = stop is not None and bar.low <= stop
        hit_target = target is not None and bar.high >= target
        if hit_stop and hit_target:
            if bar is entry_bar and ((stop is not None and bar.open <= stop) or (target is not None and bar.open >= target)):
                # 入场那根开盘已在止损下方或目标上方、之后高低又跨过两线：口径未定，只单独计数，不改判定
                out["entry_open_beyond_levels"] = True
            out["ambiguous_bounds_pct"] = [
                round(_pct(min(bar.open, stop) * (1 - cost), fill), 3),
                round(_pct(max(bar.open, target) * (1 - cost), fill), 3),
            ]
            exit_reason = "ambiguous"
            break
        if hit_stop:
            exit_price = min(bar.open, stop)  # 跳空低开直接按开盘价成交
            exit_reason = "stop"
            break
        if hit_target:
            exit_price = max(bar.open, target)
            exit_reason = "target"
            break
    if out["status"] == "filled" and exit_reason is None:
        last = prev or entry_bar
        if last.start + BAR_MINUTES >= close_at:
            exit_price, exit_reason = last.close, "close"
        else:
            # 数据在收盘前结束（未到期或归档中断）：只记部分收益，不进入胜负统计
            out.update(status="incomplete", data_end=last.start.strftime("%H:%M"),
                       partial_return_pct=round(_pct(last.close * (1 - cost), fill), 3))
    if out["status"] == "filled" and exit_price is not None:
        out["net_return_pct"] = round(_pct(exit_price * (1 - cost), fill), 3)
    out.update({"exit_reason": exit_reason or out["status"], "mfe_pct": round(mfe, 3), "mae_pct": round(mae, 3),
                "ambiguous": exit_reason == "ambiguous"})
    for minutes in HORIZONS_MIN:
        horizon_end = entry_bar.start + timedelta(minutes=minutes)
        horizon = [b for b in after if b.start < horizon_end]
        complete = bool(horizon) and _contiguous(horizon) and horizon[-1].start + BAR_MINUTES >= horizon_end
        out[f"ret_{minutes}m_pct"] = round(_pct(horizon[-1].close * (1 - cost), fill), 3) if complete else None
    if trigger:
        window_end = entry_bar.start + timedelta(minutes=FALSE_BREAKOUT_MINUTES)
        window = [b for b in after if b.start < window_end]
        if window and any(b.close < trigger for b in window):
            out["false_breakout"] = True
        elif window and _contiguous(window) and window[-1].start + BAR_MINUTES >= window_end:
            out["false_breakout"] = False
        else:
            out["false_breakout"] = None  # 不足完整 30 分钟且未见跌回：未知
    return out


def evaluate_exit(
    bars: Sequence[Bar],
    *,
    alert_at: datetime,
    level: Optional[float],
    cost: float,
    session_close: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Exit at the first bar open after the alert vs. holding to the close."""
    after = [b for b in bars if b.start >= alert_at]
    if not after:
        return {"status": "unfilled"}
    if _entry_gap(after, alert_at):
        return {"status": "data_gap", "gap_after": "alert",
                "expected_exit": _first_expected_start(alert_at).strftime("%H:%M"),
                "first_bar": after[0].start.strftime("%H:%M")}
    close_at = session_close or _session_close(after[0].start.date())
    if not _contiguous(after):
        return {"status": "data_gap", "exit_time": after[0].start.strftime("%H:%M")}
    if after[-1].start + BAR_MINUTES < close_at:
        return {"status": "incomplete", "exit_time": after[0].start.strftime("%H:%M"),
                "data_end": after[-1].start.strftime("%H:%M")}
    exit_price = after[0].open * (1 - cost)
    close = after[-1].close
    out: Dict[str, Any] = {
        "status": "filled",
        "exit_time": after[0].start.strftime("%H:%M"),
        # 正数：卖出后价格继续下跌，离场避免了这部分损失；负数：卖早了
        "loss_avoided_pct": round(_pct(exit_price, close), 3),
        "low_after_pct": round(_pct(min(b.low for b in after), exit_price), 3),
    }
    if level:
        out["recovered_above_level"] = close > level
    return out


def _reentry_blocked_by(sub_kind: Any, details: Dict[str, Any]) -> Optional[str]:
    """Group of a re-entry dedupe candidate; rows that do not meet the current sample rule are ``*_legacy``.

    Current rule (``candidate_rule``): written at the first actionable round, with the
    stop-out time and the dedupe mark taken at that stop-out; the main group also needs
    the delivery receipt of the earlier alert. Rows written by earlier versions may count
    an alert that was already sent, an observe-only round or a re-timed stop-out, and
    cannot be told apart, so they are kept out (and counted) instead of re-computed.
    """
    blocked_by = details.get("blocked_by")
    if sub_kind != "dedupe_blocked_reentry" and not str(blocked_by or "").startswith("daily_breakout_dedupe"):
        return blocked_by
    has_evidence = (
        details.get("candidate_rule") == REENTRY_CANDIDATE_RULE
        and details.get("stopout_at_ts") is not None
        and details.get("original_breakout_mark_ts") is not None
    )
    if not has_evidence:
        return "daily_breakout_dedupe_legacy"
    if blocked_by == "daily_breakout_dedupe" and not (
        details.get("original_breakout_event_id") and details.get("original_breakout_sent_ts") is not None
    ):
        return "daily_breakout_dedupe_legacy"
    return blocked_by


def _alert_timing(row: Any, details: Dict[str, Any]) -> Tuple[Optional[datetime], str, bool]:
    """Earliest moment the alert could have been acted on: (time, basis, uncertain).

    ``dispatch``: ledger time + send latency (delivered / attempted alerts). ``decision``:
    the ledger time is the moment the symbol was judged (rows written since the
    decision-time stamp; record-only candidates have no send). ``round_start``: older
    rows without either; the stamp may precede the quote actually used, so the result
    is flagged ``timing_uncertain``. In every case the time is never earlier than the
    start of the quote's own 5m bar (+1s): a decision cannot precede its data.
    """
    stamp = getattr(row, "triggered_at_utc", None)
    if not isinstance(stamp, datetime):
        return None, "missing", True
    aware = stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp
    latency = _f(details.get("dispatch_latency_s"))
    alert = aware.astimezone(_NY) + timedelta(seconds=latency or 0.0)
    clock_ok = details.get("timing_clock") == "round_call"
    if latency is not None:
        # 送达时刻 = 账本时刻 + 推送耗时；账本时刻若未计入轮次前段耗时（旧记录），送达时刻同样可能偏早
        basis, uncertain = "dispatch", not clock_ok
    elif details.get("timing_basis") == "decision" and clock_ok:
        basis, uncertain = "decision", False
    elif details.get("timing_basis") == "decision":
        # 早期的判断时刻只从取价开始计时，漏计宏观请求等轮次前段耗时
        basis, uncertain = "decision_partial_clock", True
    else:
        basis, uncertain = "round_start", True
    quote_hhmm = str(details.get("regular_last_time_et") or "")
    try:
        hour, minute = (int(part) for part in quote_hhmm.split(":")[:2])
        quote_bar = alert.replace(hour=hour, minute=minute, second=0, microsecond=0)
    except (TypeError, ValueError):
        quote_bar = None
    if quote_bar is not None:
        # 判断不可能早于所用行情：尾根已收线时，这根K线的收盘要到结束时刻才存在
        known_at = quote_bar + timedelta(seconds=1)
        if details.get("tail_bar_is_partial") is False:
            known_at += BAR_MINUTES
        if quote_bar <= alert + timedelta(hours=1) and alert < known_at:
            alert = known_at
            basis += "+quote_bound"
    return alert, basis, uncertain


def _alert_time(row: Any, details: Dict[str, Any]) -> Optional[datetime]:
    return _alert_timing(row, details)[0]


def collect_events(rows: Iterable[Any]) -> List[Dict[str, Any]]:
    """Group ledger rows by event id (retries are one event); keep send outcome of all attempts."""
    events: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    for row in rows:
        key = getattr(row, "event_id", None) or f"row-{getattr(row, 'id', id(row))}"
        details = {}
        try:
            details = json.loads(getattr(row, "details_json", None) or "{}") or {}
            if not isinstance(details, dict):
                details = {}
        except (TypeError, ValueError):
            details = {}
        delivered = bool(getattr(row, "sent_with_keyboard", None) or getattr(row, "sent_broadcast", None))
        if key not in events:
            order.append(key)
            events[key] = {"row": row, "details": details, "attempts": 0, "delivered": False,
                           "delivered_row": None, "delivered_details": None}
        ev = events[key]
        ev["attempts"] += 1
        if delivered and not ev["delivered"]:
            ev["delivered"] = True
            ev["delivered_row"] = row
            ev["delivered_details"] = details
    return [events[k] for k in order]


WARNING_KINDS = ("stop_touch", "stop_unverified")


def _role(kind: str, row: Any, details: Dict[str, Any], delivered: bool) -> str:
    """executed / observe / candidate / undelivered / warning — only ``executed`` counts as a
    simulated execution of a real alert; warnings (touch / unverified stop) are hypothetical exits."""
    if bool(getattr(row, "record_only", None) or details.get("record_only")):
        return "candidate"
    if kind in WARNING_KINDS:
        return "warning"
    if kind in ENTRY_KINDS:
        actionable = details.get("actionable")
        if actionable is None:
            actionable = str(getattr(row, "buttons_mode", "") or "") == "entry_buy"
        if not actionable:
            return "observe"
    return "executed" if delivered else "undelivered"


_OHLC = ("open", "high", "low", "close")


def _v1(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) and type(value.get("version")) is int and value["version"] == 1 else {}


def _valid_ohlc(prices: Dict[str, Any]) -> bool:
    return (
        all(type(prices.get(k)) in (float, int) and math.isfinite(prices[k]) and prices[k] > 0 for k in _OHLC)
        and prices["low"] <= min(prices["open"], prices["close"])
        and max(prices["open"], prices["close"]) <= prices["high"]
    )


def _replay_bar(bars: Sequence[Bar], start: datetime, original: Dict[str, Any]) -> Dict[str, Any]:
    """Compare the exact completed bar. Never substitute a nearby bar or pass later rows to the parser."""
    prefix = [b for b in bars if b.start <= start]
    if not prefix or prefix[-1].start != start:
        return {"status": "unverifiable", "reason": "missing_bar"}
    last = prefix[-1]
    prices = {key: getattr(last, key) for key in _OHLC}
    if not _valid_ohlc(prices):
        return {"status": "unverifiable", "reason": "invalid_ohlc", "ohlc": prices}
    check = {
        "status": "unverifiable", "ohlc": prices,
        "ohlc_match": all(math.isclose(prices[k], original[k], rel_tol=0, abs_tol=1e-8) for k in _OHLC),
    }
    # Two-bar reversals depend on the preceding candle. A gap must not silently
    # turn a more distant bar into that candle.
    if (start.hour, start.minute) != (9, 30) and (len(prefix) < 2 or prefix[-2].start != start - BAR_MINUTES):
        return dict(check, reason="missing_previous_bar")
    if len(prefix) >= 2 and not _valid_ohlc(vars(prefix[-2])):
        return dict(check, reason="invalid_previous_bar")
    try:
        import pandas as pd
        from src.core.us_intraday_metrics import analyze_us_intraday_bars

        frame = pd.DataFrame(
            [(b.open, b.high, b.low, b.close, b.volume) for b in prefix],
            columns=["Open", "High", "Low", "Close", "Volume"],
            index=pd.DatetimeIndex([b.start for b in prefix]),
        )
        parsed = analyze_us_intraday_bars(frame, now_et=start + BAR_MINUTES)
        pattern = parsed.get("last_bar_pattern_5m")
        if not pattern or parsed.get("regular_last_time_et") != original["start_et"]:
            return dict(check, reason="missing_pattern")
        check.update(pattern=pattern, pattern_match=pattern == original["pattern"],
                     bullish_reversal=parsed.get("last_bar_bullish_reversal"),
                     volume_ratio=parsed.get("last_bar_vol_ratio_5m"))
        check["status"] = "match" if check["pattern_match"] and check["ohlc_match"] else "mismatch"
        return check
    except Exception:
        # A diagnostic parser failure must never drop the original simulated trade.
        return dict(check, reason="replay_failed")


def _check_pullback(evidence: Dict[str, Any], day: Optional[date], triggered: Optional[datetime],
                    sources: Dict[str, List[Bar]]) -> Dict[str, Any]:
    unknown = {"status": "unverifiable", "by_source": {}}
    bar = evidence.get("bar")
    if not isinstance(bar, dict) or not isinstance(bar.get("pattern"), str) or not bar["pattern"]:
        return dict(unknown, reason="missing_evidence")
    if not day or not isinstance(triggered, datetime):
        return dict(unknown, reason="missing_time")
    tail = evidence.get("tail")
    if isinstance(tail, dict) and tail.get("partial") is True and tail.get("start_et") == bar.get("start_et"):
        return dict(unknown, reason="partial_bar")
    try:
        if not _valid_ohlc(bar):
            return dict(unknown, reason="missing_ohlc")
        start = datetime.strptime(f"{day} {bar.get('start_et')}", "%Y-%m-%d %H:%M").replace(tzinfo=_NY)
        stamp = evidence.get("asof_et")
        if not isinstance(stamp, str):
            return dict(unknown, reason="missing_asof")
        asof = datetime.fromisoformat(f"{day}T{stamp}" if stamp[2:3] == ":" else stamp)
        asof = asof.astimezone(_NY) if asof.tzinfo else asof.replace(tzinfo=_NY)
        decision = triggered if triggered.tzinfo else triggered.replace(tzinfo=timezone.utc)
        if asof.date() != day or evidence.get("session_date") not in (None, day.isoformat()):
            return dict(unknown, reason="session_mismatch")
        if start.minute % 5 or start + BAR_MINUTES > min(asof, decision):
            return dict(unknown, reason="not_completed")
        if asof > decision:
            return dict(unknown, reason="snapshot_after_decision")
    except (TypeError, ValueError, OverflowError):
        return dict(unknown, reason="invalid_evidence")
    if not sources:
        return dict(unknown, reason="missing_archive")
    checks = {name: _replay_bar(bars, start, bar) for name, bars in sources.items()}
    if all(item["status"] == "unverifiable" for item in checks.values()):
        return dict(unknown, reason="no_comparable_bar", by_source=checks)
    return {"status": "checked", "by_source": checks}


def backtest_events(events: Sequence[Dict[str, Any]], *, archive_dir: str, cost: float) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    bar_cache: Dict[Tuple[str, date], Dict[str, List[Bar]]] = {}
    for ev in events:
        row = ev["delivered_row"] or ev["row"]
        # Empty details on a delivered retry cannot inherit timing or levels from a failed attempt.
        details = ev["delivered_details"] if ev["delivered"] else ev["details"]
        kind = str(getattr(row, "kind", "") or "")
        symbol = str(getattr(row, "symbol", "") or "")
        # 对照组：原触价未确认、之后才收在触发位上方的“重新突破”系统不给买点，按假设入场单列，
        # 用来检验“不把重新突破当确认”这一选择本身
        re_breakout = kind == "breakout_failed" and bool(details.get("re_breakout_after_failed_touch"))
        entry_like = kind in ENTRY_KINDS or re_breakout
        role = "observe" if re_breakout else _role(kind, row, details, ev["delivered"])
        base = {
            "event_id": getattr(row, "event_id", None),
            "symbol": symbol,
            "kind": kind,
            "sub_kind": getattr(row, "sub_kind", None),
            "role": role,
            "record_only": role == "candidate",
            "delivered": ev["delivered"],
            "attempts": ev["attempts"],
            "confirmation": details.get("confirmation"),
            "vwap_known": details.get("vwap_known"),
            "entry_guard": details.get("entry_guard"),
            "reentry_after_stopout": bool(details.get("reentry_after_stopout")),
            "re_breakout": re_breakout,
            "touch_bar_verified": details.get("touch_bar_verified"),
            "blocked_by": _reentry_blocked_by(getattr(row, "sub_kind", None), details),
            "dispatch_latency_s": _f(details.get("dispatch_latency_s")),
            "day": str(getattr(row, "trading_day", "") or "")[:10],
        }
        alert_at, timing_basis, timing_uncertain = _alert_timing(row, details)
        base["timing_basis"] = timing_basis
        base["timing_uncertain"] = timing_uncertain
        try:
            day = date.fromisoformat(base["day"])
        except ValueError:
            day = alert_at.date() if alert_at else None
        missing_levels = entry_like and (_f(details.get("shown_stop")) is None or _f(details.get("shown_target")) is None)
        sources = {}
        if day and alert_at and (not missing_levels or kind == "pullback_buy"):
            cache_key = (symbol, day)
            if cache_key not in bar_cache:
                bar_cache[cache_key] = _load_bar_sources(archive_dir, day, symbol)
            sources = bar_cache[cache_key]
        source, bars = _execution_bars(sources)
        if kind == "pullback_buy":
            evidence = _v1(details.get("pullback_evidence"))
            shadow = _v1(details.get("pullback_shadow"))
            base.update(
                setup=details.get("setup"), pullback_path=details.get("pullback_path"),
                pullback_evidence=evidence or None, pullback_shadow=shadow or None,
                pullback_check=_check_pullback(evidence, day, getattr(row, "triggered_at_utc", None), sources),
                execution_archive_source=source if bars else None,
            )
        if alert_at is None or day is None:
            results.append({**base, "status": "data_insufficient"})
            continue
        if missing_levels:
            # 缺少当时展示的止损或目标：无法按同样的价位评估，单列，不按"只看目标"去算
            results.append({**base, "status": "missing_levels"})
            continue
        if not bars:
            results.append({**base, "status": "data_insufficient"})
            continue
        session_close = _session_close(day)
        if entry_like:
            out = evaluate_entry(
                bars, alert_at=alert_at, stop=_f(details.get("shown_stop")), target=_f(details.get("shown_target")),
                trigger=_f(details.get("breakout_trigger")), cost=cost, session_close=session_close,
            )
        elif kind in EXIT_KINDS or kind in TAKE_PROFIT_KINDS:
            level = _f(details.get("shown_stop")) if kind in EXIT_KINDS else _f(details.get("shown_target"))
            out = evaluate_exit(bars, alert_at=alert_at, level=level, cost=cost, session_close=session_close)
        else:
            out = {"status": "not_evaluated"}
        if role != "executed" and out.get("status") == "filled":
            # 观察、落选候选、未送达的提醒只做"假设交易"，不计入实际执行结果
            out = dict(out, status="hypothetical")
        results.append({**base, **out})
    return results


def _rate(values: List[bool]) -> Optional[float]:
    return round(sum(1 for v in values if v) / len(values) * 100.0, 1) if values else None


def _mean(values: List[float]) -> Optional[float]:
    return round(statistics.fmean(values), 3) if values else None


def summarize(results: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Required metrics per group (kind × confirmation × role).

    ``role``: ``executed`` (actionable and delivered; "simulated execution of the alert",
    not a user fill), ``observe`` (told not to buy), ``candidate`` (filtered, record-only),
    ``undelivered`` (send failed), ``warning`` (stop touch / unverified stop). Only
    ``executed`` groups describe acted-on alerts; the others are hypothetical trades kept
    apart so a filter can be judged against what it skipped.
    """
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for res in results:
        label = res["kind"]
        if res.get("re_breakout"):
            # 触价那根收盘缺失（待核验）与触价收线确认失败后再突破，分开比较
            label += "/re_breakout_unverified_touch" if res.get("touch_bar_verified") is False else "/re_breakout"
        elif res["kind"] in ENTRY_KINDS:
            label += f"/{res.get('confirmation') or 'close'}"
            if res.get("vwap_known") is False:
                label += "/no_vwap"
        # 策略选择单列：买入禁令下的入场、止损后的高位重新突破，与普通入场分开比较
        if res.get("entry_guard"):
            label += "/guard"
        if res.get("reentry_after_stopout"):
            label += "/reentry"
        if res.get("blocked_by") == "daily_breakout_dedupe":
            # 只因止损前已送达的突破买点去重被拦下的重新入场候选，不与盈亏比落选的候选混组
            label += "/dedupe_blocked"
        elif res.get("blocked_by") == "daily_breakout_dedupe_undelivered":
            # 拦下它的那次提醒没有送达回执：单列，不进入上面的主对照组
            label += "/dedupe_blocked_undelivered"
        elif res.get("blocked_by") == "daily_breakout_dedupe_legacy":
            # 按旧规则写入、或缺少止损时刻 / 去重标记 / 送达回执证据的候选：单列计数，不进入对照组
            label += "/dedupe_blocked_legacy"
        label += f"/{res.get('role') or 'executed'}"
        groups.setdefault(label, []).append(res)
    summary: Dict[str, Any] = {}
    for label, items in sorted(groups.items()):
        stats = _group_stats(items)
        # 主样本：时点可核验的记录（全量口径保留在外层，剔除数单列）
        verified = [r for r in items if not r.get("timing_uncertain")]
        main = _group_stats(verified)
        stats["timing_verified"] = {
            key: main[key]
            for key in ("events", "decided", "win_rate_pct", "wrong_rate_pct", "avg_net_return_pct",
                        "expectancy_pct", "loss_avoided_avg_pct", "early_exit_rate_pct")
        }
        stats["timing_uncertain_excluded"] = len(items) - len(verified)
        summary[label] = stats
    # 推送统计覆盖所有实际尝试发送的提醒（落选候选不发送，不计入）
    sent = [r for r in results if r.get("role") != "candidate"]
    latencies = sorted(r["dispatch_latency_s"] for r in sent if r.get("dispatch_latency_s") is not None)
    per_day_kind: Dict[Tuple[str, str, str], int] = {}
    for r in sent:
        key = (r["symbol"], r["kind"], r.get("day") or "")
        per_day_kind[key] = per_day_kind.get(key, 0) + 1
    reentry = [r for r in results if str(r.get("blocked_by") or "").startswith("daily_breakout_dedupe")]
    summary["_reentry_candidates"] = {
        "main": sum(1 for r in reentry if r["blocked_by"] == "daily_breakout_dedupe"),
        "undelivered": sum(1 for r in reentry if r["blocked_by"] == "daily_breakout_dedupe_undelivered"),
        "legacy_excluded": sum(1 for r in reentry if r["blocked_by"] == "daily_breakout_dedupe_legacy"),
    }
    summary["_delivery"] = {
        "events": len(sent),
        "push_success_rate_pct": _rate([r["delivered"] for r in sent]),
        "retried_events": sum(1 for r in sent if r["attempts"] > 1),
        "latency_median_s": round(statistics.median(latencies), 2) if latencies else None,
        "latency_p95_s": round(latencies[min(len(latencies) - 1, int(len(latencies) * 0.95))], 2) if latencies else None,
        "duplicate_alert_rate_pct": _rate([n > 1 for n in per_day_kind.values()]),
    }
    pullbacks = [r for r in results if r["kind"] == "pullback_buy"]
    if pullbacks:
        summary["_pullback_shadow"] = _summarize_pullbacks(pullbacks)
    return summary


def _shadow_stage(row: Dict[str, Any]) -> str:
    stage = _v1(row.get("pullback_shadow")).get("stage")
    return stage if stage in ("observe", "candidate", "confirmed", "unknown") else "missing"


def _shadow_net(row: Dict[str, Any]) -> Optional[float]:
    if row.get("timing_uncertain") is not False or row.get("ambiguous"):
        return None
    if row.get("status") not in ("filled", "hypothetical"):
        return None
    net = _f(row.get("net_return_pct"))
    return net if net is not None and math.isfinite(net) else None


def _summarize_pullbacks(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Use recorded stages, never the later archive check, to partition existing trigger returns."""
    groups: Dict[str, List[Dict[str, Any]]] = {}
    delivered = 0
    kept, skipped = [], []
    for row in rows:
        stage = _shadow_stage(row)
        role = row.get("role")
        groups.setdefault(f"{role}/{stage}", []).append(row)
        if role != "executed" or not row.get("delivered"):
            continue
        delivered += 1
        net = _shadow_net(row)
        if stage in ("unknown", "missing") or net is None or row["status"] != "filled":
            continue
        (kept if stage == "confirmed" else skipped).append(net)

    stats = {}
    missing_inputs = ("missing_evidence", "missing_ohlc", "missing_asof", "invalid_evidence")
    for label, items in sorted(groups.items()):
        nets = [net for r in items if (net := _shadow_net(r)) is not None]
        stats[label] = {
            "events": len(items),
            "evidence_missing": sum(
                not _v1(r.get("pullback_evidence")) or (r.get("pullback_check") or {}).get("reason") in missing_inputs
                for r in items
            ),
            "archive_checked": sum((r.get("pullback_check") or {}).get("status") == "checked" for r in items),
            "timing_uncertain": sum(r.get("timing_uncertain") is not False for r in items),
            "ambiguous": sum(bool(r.get("ambiguous")) for r in items),
            "usable_returns": len(nets), "excluded_returns": len(items) - len(nets),
            "avg_net_return_pct": _mean(nets), "win_rate_pct": _rate([n > 0 for n in nets]),
        }
    losses = [-n for n in skipped if n < 0]
    gains = [n for n in skipped if n > 0]
    compared = len(kept) + len(skipped)
    return {
        "scope": "仅回踩触发记录，按原入场时刻模拟，非延后成交策略回测。收益限时点可核验且无歧义的完整结果。"
                 "仅保留 confirmed 的对照限可执行且已送达、阶段已知的样本，少亏和错失按等名义本金累加百分点。"
                 "归档可修订，文件名不能证明逐根同源，归档量比仅按文件内成交量复算。归档核对不影响分组。",
        "events": len(rows),
        "stage_missing": sum(_shadow_stage(r) == "missing" for r in rows),
        "stage_unknown": sum(_shadow_stage(r) == "unknown" for r in rows),
        "by_role_stage": stats,
        "delivered_confirmed_only": {
            "delivered": delivered, "compared": compared, "excluded": delivered - compared,
            "kept": len(kept), "skipped": len(skipped),
            "baseline_avg_net_return_pct": _mean(kept + skipped), "kept_avg_net_return_pct": _mean(kept),
            "losses_avoided": len(losses), "loss_avoided_pts": round(sum(losses), 3) if compared else None,
            "wins_missed": len(gains), "gain_missed_pts": round(sum(gains), 3) if compared else None,
        },
    }


def _group_stats(items: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Metrics for one group of results (used for the full sample and the timing-verified sample)."""
    decided = [r for r in items if r.get("status") in ("filled", "hypothetical")]
    nets = [r["net_return_pct"] for r in decided if r.get("net_return_pct") is not None]
    wins = [n for n in nets if n > 0]
    losses = [n for n in nets if n <= 0]
    equity, peak, max_dd = 0.0, 0.0, 0.0
    for n in nets:
        equity += n
        peak = max(peak, equity)
        max_dd = min(max_dd, equity - peak)
    return {
        "events": len(items),
        "decided": len(decided),
        "data_insufficient_rate_pct": _rate([
            r.get("status") in ("data_insufficient", "unfilled", "data_gap", "incomplete", "missing_levels")
            for r in items
        ]),
        "ambiguous": sum(1 for r in decided if r.get("ambiguous")),
        "ambiguous_entry_open_beyond_levels": sum(1 for r in decided if r.get("entry_open_beyond_levels")),
        # 成交时点不可确定（旧记录缺判断时刻或计时起点不全），已用行情时间做下限
        "timing_uncertain": sum(1 for r in decided if r.get("timing_uncertain")),
        "win_rate_pct": _rate([n > 0 for n in nets]),
        "wrong_rate_pct": _rate([n <= 0 for n in nets]),
        "avg_net_return_pct": _mean(nets),
        "payoff_ratio": round(statistics.fmean(wins) / abs(statistics.fmean(losses)), 2) if wins and losses and statistics.fmean(losses) != 0 else None,
        "expectancy_pct": _mean(nets),
        # 每笔等名义本金、收益按百分点直接累加后的最大回撤，不是组合资金回撤
        "equal_notional_cum_drawdown_pts": round(max_dd, 3) if nets else None,
        "false_breakout_rate_pct": _rate([bool(r["false_breakout"]) for r in decided if r.get("false_breakout") is not None]),
        "ret_15m_avg_pct": _mean([r["ret_15m_pct"] for r in decided if r.get("ret_15m_pct") is not None]),
        "ret_30m_avg_pct": _mean([r["ret_30m_pct"] for r in decided if r.get("ret_30m_pct") is not None]),
        "ret_60m_avg_pct": _mean([r["ret_60m_pct"] for r in decided if r.get("ret_60m_pct") is not None]),
        "loss_avoided_avg_pct": _mean([r["loss_avoided_pct"] for r in decided if r.get("loss_avoided_pct") is not None]),
        "early_exit_rate_pct": _rate([r["loss_avoided_pct"] < 0 for r in decided if r.get("loss_avoided_pct") is not None]),
        "recovered_above_level_rate_pct": _rate([bool(r["recovered_above_level"]) for r in decided if r.get("recovered_above_level") is not None]),
    }


def _pullback_markdown(stats: Dict[str, Any], results: Sequence[Dict[str, Any]]) -> List[str]:
    def cell(value: Any) -> str:
        return str(value).replace("|", "\\|").replace("\n", " ") if value is not None else "—"

    lines = [
        "## 回踩影子对照", "", stats["scope"], "",
        f"共 {stats['events']} 条，未记录有效阶段 {stats['stage_missing']} 条，明确为 unknown {stats['stage_unknown']} 条。",
        "executed 为可执行且已送达，candidate 角色为仅记录的候选，其他角色均为假设交易。", "",
        "| 角色/阶段 | 触发 | 缺证据 | 可核对归档 | 时点不确定 | 歧义 | 有效收益 | 排除收益 | 平均净收益% | 胜率% |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    columns = ("events", "evidence_missing", "archive_checked", "timing_uncertain", "ambiguous",
               "usable_returns", "excluded_returns", "avg_net_return_pct", "win_rate_pct")
    for label, group in stats["by_role_stage"].items():
        lines.append(f"| {label} | " + " | ".join(cell(group[k]) for k in columns) + " |")
    c = stats["delivered_confirmed_only"]
    lines.extend([
        "", f"已送达 {c['delivered']} 条，可对照 {c['compared']} 条，排除 {c['excluded']} 条。"
        f"保留 {c['kept']} 条，跳过 {c['skipped']} 条，平均净收益从 {cell(c['baseline_avg_net_return_pct'])}% "
        f"变为 {cell(c['kept_avg_net_return_pct'])}%。少亏 {c['losses_avoided']} 笔（{cell(c['loss_avoided_pts'])} 点），"
        f"错失盈利 {c['wins_missed']} 笔（{cell(c['gain_missed_pts'])} 点）。", "",
        "### 逐笔回踩", "",
        "| 日期 | 标的 | 事件 | 角色/阶段 | 形态根 ET | 快照源/逐根源 | 原形态 | 单棒量比 | 归档核对 | 结果 | 净收益% |",
        "|---|---|---|---|---|---|---|---:|---|---|---:|",
    ])
    for r in results:
        if r["kind"] != "pullback_buy":
            continue
        evidence = r["pullback_evidence"] or {}
        bar, volume = evidence.get("bar"), evidence.get("volume")
        bar = bar if isinstance(bar, dict) else {}
        ratio = volume.get("ratio") if isinstance(volume, dict) else None
        check = r["pullback_check"]
        comparisons = []
        for source, item in check["by_source"].items():
            if item["status"] == "unverifiable":
                comparisons.append(f"{source} 不可核验 ({item['reason']})")
            else:
                comparisons.append(f"{source} {item['pattern']} 形态{'一致' if item['pattern_match'] else '不同'} "
                                   f"OHLC{'一致' if item['ohlc_match'] else '不同'}")
        values = [r["day"], r["symbol"], r["event_id"], f"{r['role']}/{_shadow_stage(r)}", bar.get("start_et"),
                  f"{evidence.get('source') or '—'}/{bar.get('feed') or '—'}", bar.get("pattern"), ratio,
                  " / ".join(comparisons) or f"不可核验 ({check.get('reason')})",
                  "ambiguous" if r.get("ambiguous") else r["status"], r.get("net_return_pct")]
        lines.append("| " + " | ".join(map(cell, values)) + " |")
    return lines


def run(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="盘中哨兵提醒的分钟级回测（只读）")
    parser.add_argument("--since", required=True)
    parser.add_argument("--until")
    parser.add_argument("--symbol")
    # 缺省目录在加载 .env（setup_env）之后再确定，与归档写入同一解析规则；命令行显式指定优先
    parser.add_argument("--archive-dir", default=None,
                        help="分钟K线归档目录（缺省：INTRADAY_BAR_ARCHIVE_DIR，未设置时 data/intraday_bars）")
    parser.add_argument("--spread-bps", type=float, default=0.0, help="买卖价差（bp），每边计一半")
    parser.add_argument("--format", choices=("md", "json"), default="md")
    args = parser.parse_args(argv)

    from sqlalchemy import and_, select
    from sqlalchemy.orm import Session

    from src.config import get_config, setup_env
    from src.core.decision_engine import cost_fraction
    from src.core.us_intraday_metrics import intraday_bar_archive_dir
    from src.services.signal_ledger_report import _code_variants, open_readonly_engine
    from src.storage import SentinelAlertLog

    setup_env()
    config = get_config()
    archive_dir = args.archive_dir or intraday_bar_archive_dir() or "data/intraday_bars"
    since = date.fromisoformat(args.since)
    until = date.fromisoformat(args.until) if args.until else datetime.now(_NY).date()
    cost = cost_fraction(config) + max(0.0, args.spread_bps) / 2 / 10_000.0
    engine = open_readonly_engine(config.get_db_url())
    with Session(engine) as session:
        query = select(SentinelAlertLog).where(and_(
            SentinelAlertLog.trading_day >= since.isoformat(), SentinelAlertLog.trading_day <= until.isoformat(),
        ))
        if args.symbol:
            query = query.where(SentinelAlertLog.symbol.in_(_code_variants(args.symbol)))
        rows = session.execute(query.order_by(SentinelAlertLog.id)).scalars().all()
        results = backtest_events(collect_events(rows), archive_dir=archive_dir, cost=cost)
    summary = summarize(results)
    if args.format == "json":
        text = json.dumps({"summary": summary, "events": results}, ensure_ascii=False, indent=2, default=str)
    else:
        lines = [f"# 盘中提醒分钟级回测 {since} ~ {until}", "",
                 f"> 单边成本 {cost * 10_000:.1f}bp；入场取提醒（含推送延迟）之后第一根K线开盘；同一根K线同时触及止损与目标记为歧义、不计胜负；缺K线不算对。", ""]
        for label, stats in summary.items():
            if label == "_pullback_shadow":
                lines.extend(_pullback_markdown(stats, results))
                continue
            lines.append(f"## {label}")
            lines.extend(f"- {k}: {v}" for k, v in stats.items())
            lines.append("")
        text = "\n".join(lines)
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    sys.stdout.write(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(run())
