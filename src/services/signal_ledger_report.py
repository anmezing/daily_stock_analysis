# -*- coding: utf-8 -*-
"""Read-only fact report for the signal ledger (docs/signal-ledger.md).

Lists what the system said (sentinel alerts from ``sentinel_alert_log`` and analyses from
``analysis_history``) next to the daily bars that followed (``stock_daily``), plus the
existing backtest verdicts verbatim. It states facts only; it never computes win rates.

Run:  python -m src.services.signal_ledger_report --since 2026-12-26 [--until ...]
      [--symbol SPCX] [--days 5] [--format md|csv] [--sample 3] [--output FILE]
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import random
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import quote
from zoneinfo import ZoneInfo

_NY = ZoneInfo("America/New_York")
_INTRADAY_KINDS = {
    "breakout_buy", "pullback_buy", "knife_intercept", "intraday_emergency",
    "hard_stop", "trailing_profit_exit", "take_profit_1", "trailing_stop_up", "breakeven_guard",
    "breakout_confirm", "breakout_failed", "stop_touch", "stop_unverified", "risk_recap",
}

DATA_CAVEATS = (
    "日线说明：stock_daily 每次刷新会覆盖近 220 天，历史 K 线可能被后来的数据源改写（见 updated_at）；"
    "Alpaca SIP 与 IEX 兜底都记为 AlpacaFetcher，无法区分；Alpaca 为拆股复权、yfinance 为分红复权，"
    "提醒价为未复权价；只有日线，无法判断同一天内先后顺序；回测补数或 Agent 路径可能在盘中写入未收盘的当日 K 线，"
    "这类 K 线会标注「可能为未收盘 K 线」。"
)


# ---------------------------------------------------------------------------
# Read-only database access (never instantiates DatabaseManager: its init runs DDL)
# ---------------------------------------------------------------------------

def open_readonly_engine(db_url: str):
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url
    from sqlalchemy.pool import NullPool

    url = make_url(db_url)
    backend = url.get_backend_name()
    if backend == "sqlite":
        raw_path = url.database or ""
        if not raw_path or raw_path == ":memory:":
            raise RuntimeError("SQLite 内存库无法只读打开")
        abs_path = Path(raw_path).resolve().as_posix()
        ro_url = f"sqlite:///file:{quote(abs_path, safe='/:')}?mode=ro&uri=true"
        return create_engine(ro_url, poolclass=NullPool)
    if backend == "postgresql":
        engine = create_engine(url, poolclass=NullPool).execution_options(postgresql_readonly=True)
        with engine.connect() as conn:
            flag = str(conn.execute(text("SHOW transaction_read_only")).scalar() or "").lower()
        if flag != "on":
            raise RuntimeError(f"未能以只读事务连接数据库（transaction_read_only={flag!r}），已中止")
        return engine
    raise RuntimeError(f"不支持的数据库类型：{backend}（只支持 SQLite / PostgreSQL 只读访问）")


def _code_variants(code: str) -> List[str]:
    from data_provider.base import canonical_stock_code

    raw = str(code or "").strip()
    canon = canonical_stock_code(raw) or raw
    variants = {raw, raw.upper(), canon, canon.replace(".", "-"), canon.replace("-", ".")}
    return sorted(v for v in variants if v)


@dataclass
class Bar:
    date: date
    open: Optional[float]
    high: Optional[float]
    low: Optional[float]
    close: Optional[float]
    data_source: Optional[str]
    updated_at: Optional[datetime]


def fetch_bars(conn, code: str, *, on_or_after: date, limit: int) -> List[Bar]:
    from sqlalchemy import select

    from src.storage import StockDaily

    rows = conn.execute(
        select(
            StockDaily.date, StockDaily.open, StockDaily.high, StockDaily.low, StockDaily.close,
            StockDaily.data_source, StockDaily.updated_at,
        )
        .where(StockDaily.code.in_(_code_variants(code)), StockDaily.date >= on_or_after)
        .order_by(StockDaily.date)
        .limit(max(1, limit) * 3)
    ).all()
    seen: Dict[date, Bar] = {}
    for r in rows:
        if r.date not in seen:
            seen[r.date] = Bar(r.date, r.open, r.high, r.low, r.close, r.data_source, r.updated_at)
    return sorted(seen.values(), key=lambda b: b.date)[:limit]


# ---------------------------------------------------------------------------
# Pure fact helpers (unit-tested)
# ---------------------------------------------------------------------------

def _f(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None  # drop NaN


def _fmt(value: Any) -> str:
    number = _f(value)
    return f"{number:.2f}" if number is not None else "N/A"


def _pct(a: Optional[float], b: Optional[float]) -> str:
    if a is None or b is None or b == 0:
        return "N/A"
    return f"{(a - b) / b * 100:+.2f}%"


def _loads(text: Any) -> Dict[str, Any]:
    if not text:
        return {}
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def possibly_partial(bar: Bar) -> bool:
    """True if the bar was last written before that session could have closed.

    ``updated_at`` is the writer container's local time (US Eastern or Beijing), so use a conservative
    cut-off of the next day 05:00 local; a few completed bars may be flagged, a partial one never escapes.
    """
    if not isinstance(bar.updated_at, datetime):
        return False
    return bar.updated_at < datetime.combine(bar.date + timedelta(days=1), datetime.min.time()) + timedelta(hours=5)


def day_line(label: str, bar: Bar) -> str:
    partial = "；可能为未收盘 K 线" if possibly_partial(bar) else ""
    return (
        f"{label} {bar.date.isoformat()} 开 {_fmt(bar.open)} 高 {_fmt(bar.high)} 低 {_fmt(bar.low)} "
        f"收 {_fmt(bar.close)}（{bar.data_source or '来源未知'}，更新于 {bar.updated_at or 'N/A'}{partial}）"
    )


def level_facts(bar: Bar, *, stop: Optional[float], target: Optional[float]) -> List[str]:
    """Facts for a bar that lies entirely after the signal."""
    facts: List[str] = []
    hi, lo = _f(bar.high), _f(bar.low)
    hit_target = target is not None and hi is not None and hi >= target
    hit_stop = stop is not None and lo is not None and lo <= stop
    if hit_target:
        facts.append(f"最高 {_fmt(hi)} ≥ 展示目标 {_fmt(target)}")
    if hit_stop:
        facts.append(f"最低 {_fmt(lo)} ≤ 展示止损 {_fmt(stop)}")
    if hit_target and hit_stop:
        facts.append("同日先后不可判定（仅有日线）")
    return facts


def intraday_d0_facts(bar: Bar, *, price: Optional[float], reg_high: Optional[float], reg_low: Optional[float],
                      stop: Optional[float] = None, target: Optional[float] = None) -> List[str]:
    """D0 facts for an intraday alert.

    The D0 daily high/low may have happened before the alert, and the alert-time range comes from a
    rounded, possibly single-venue (IEX) snapshot, so the daily bar cannot prove what happened after
    the alert. D0 is therefore never compared with the shown stop/target; only the close is compared
    with the alert price. ``stop`` / ``target`` are accepted for call-site symmetry and deliberately unused.
    """
    hi, lo, close = _f(bar.high), _f(bar.low), _f(bar.close)
    facts: List[str] = [
        f"提醒时当日已有区间 {_fmt(reg_low)}–{_fmt(reg_high)}（提醒时快照，可能为单一交易所口径），提醒价 {_fmt(price)}",
        "D0 全天高低可能发生在提醒之前，不与展示止损/目标比较",
    ]
    tol = max(abs(price) * 0.003, 0.02) if price else 0.02
    if (reg_high is not None and hi is not None and hi < reg_high - tol) or (
        reg_low is not None and lo is not None and lo > reg_low + tol
    ):
        facts.append("日线口径不一致（日线区间明显窄于提醒时已有区间）")
    facts.append(f"D0 收盘 {_fmt(close)}，相对提醒价 {_pct(close, price)}")
    return facts


def classify_analysis(context_snapshot: Optional[str], raw_result: Dict[str, Any],
                      created_at: Optional[datetime]) -> Tuple[Optional[date], str, str, List[str]]:
    """Return (analysis_date, session_label, anchor_rule, notes); anchor_rule in D0 / D0_partial / D1."""
    from src.repositories.backtest_repo import BacktestRepository

    notes: List[str] = []
    analysis_day = BacktestRepository.parse_analysis_date_from_snapshot(context_snapshot)
    if analysis_day is None and raw_result.get("analysis_date"):
        try:
            analysis_day = date.fromisoformat(str(raw_result["analysis_date"])[:10])
        except ValueError:
            analysis_day = None
    if analysis_day is None and created_at is not None:
        analysis_day = created_at.date()
        notes.append("分析日按写入容器本地时间推断（server 容器为北京时间）")

    payload = _loads(context_snapshot)
    enhanced = payload.get("enhanced_context") if isinstance(payload.get("enhanced_context"), dict) else {}
    session = str(enhanced.get("market_session") or payload.get("market_session") or "").strip().lower()
    if not payload:
        notes.append("无上下文快照，时段未知（按 D1 处理）")
        return analysis_day, "未知", "D1", notes
    if not (enhanced.get("analysis_date") or payload.get("analysis_date")):
        # Older snapshots only carry enhanced_context.date = the last daily bar's date, i.e. usually the
        # session *before* the analysis (intraday runs never store today's bar). Use the latest of every
        # available date so the first "after" bar cannot contain pre-analysis prices; created_at may be in
        # Beijing time (server container), which is never earlier than the US date, so max() stays conservative.
        candidates = [d for d in (analysis_day, created_at.date() if created_at else None) if d]
        if raw_result.get("analysis_date"):
            try:
                candidates.append(date.fromisoformat(str(raw_result["analysis_date"])[:10]))
            except ValueError:
                pass
        reference_day = max(candidates) if candidates else analysis_day
        notes.append(
            f"快照缺少 analysis_date（旧记录），按可得日期中最晚的 {reference_day} 作为参照日，改按 D1 处理"
        )
        return reference_day, "未知", "D1", notes
    if BacktestRepository.is_premarket_analysis(context_snapshot):
        return analysis_day, "盘前", "D0", notes
    if session == "trading":
        notes.append("D0 含分析前走势，只比较收盘")
        return analysis_day, "盘中", "D0_partial", notes
    label = {"post_market": "盘后", "closed": "休市"}.get(session, "未知")
    return analysis_day, label, "D1", notes


# ---------------------------------------------------------------------------
# Report assembly
# ---------------------------------------------------------------------------

def _first_line(message: str) -> str:
    line = (message or "").strip().splitlines()[0] if (message or "").strip() else ""
    return line.replace("*", "")[:120]


def _et(dt: Optional[datetime]) -> str:
    if not isinstance(dt, datetime):
        return "N/A"
    aware = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
    return aware.astimezone(_NY).strftime("%Y-%m-%d %H:%M ET")


def build_alert_records(conn, *, since: date, until: date, symbol: Optional[str], days: int) -> List[Dict[str, Any]]:
    from sqlalchemy import and_, select

    from src.storage import AnalysisHistory, SentinelAlertLog

    query = select(SentinelAlertLog).where(
        and_(SentinelAlertLog.trading_day >= since.isoformat(), SentinelAlertLog.trading_day <= until.isoformat())
    )
    if symbol:
        query = query.where(SentinelAlertLog.symbol.in_(_code_variants(symbol)))
    rows = conn.execute(query.order_by(SentinelAlertLog.id)).scalars().all()
    records: List[Dict[str, Any]] = []
    # 同一事件的多次发送尝试（失败后重试）合并为一条，避免把一次信号算成多次
    by_event: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        event_id = getattr(row, "event_id", None)
        if event_id and event_id in by_event:
            merged = by_event[event_id]
            merged["attempts"] += 1
            merged["last_time"] = _et(row.triggered_at_utc)
            label = _sent_label(row.sent_with_keyboard, row.sent_broadcast)
            if row.sent_with_keyboard or row.sent_broadcast:
                merged["sent"] = f"{label}（第 {merged['attempts']} 次尝试，末次 {merged['last_time']}）"
            continue
        details = _loads(row.details_json)
        stop, target = _f(details.get("shown_stop")), _f(details.get("shown_target"))
        try:
            day0 = date.fromisoformat(str(row.trading_day)[:10])
        except ValueError:
            stamp = row.triggered_at_utc or datetime.now(timezone.utc).replace(tzinfo=None)
            day0 = stamp.replace(tzinfo=timezone.utc).astimezone(_NY).date()
        lines: List[str] = []
        if row.kind == "afterhours_flash":
            bars = fetch_bars(conn, row.symbol, on_or_after=day0 + timedelta(days=1), limit=days)
            lines.append("盘后提醒：D0 常规时段在提醒之前，不参与比较")
            for i, bar in enumerate(bars, start=1):
                lines.append(day_line(f"D{i}", bar))
        else:
            bars = fetch_bars(conn, row.symbol, on_or_after=day0, limit=days + 1)
            d0 = bars[0] if bars and bars[0].date == day0 else None
            following = bars[1:] if d0 else bars
            if d0:
                lines.append(day_line("D0", d0))
                lines.extend(intraday_d0_facts(
                    d0, price=_f(row.price), reg_high=_f(details.get("reg_high")),
                    reg_low=_f(details.get("reg_low")), stop=stop, target=target,
                ))
            else:
                lines.append(f"D0 {day0.isoformat()} 缺数据（当日未收盘、股票不在 STOCK_LIST 或数据源失败）")
            for i, bar in enumerate(following[:days], start=1):
                lines.append(day_line(f"D{i}", bar))
                lines.extend(f"  · {fact}" for fact in level_facts(bar, stop=stop, target=target))
        if _suspicious(bars, _f(row.price)):
            lines.append("⚠️ 窗口内疑似拆股/合股跳变，价格不可直接比较")
        link = ""
        if row.source_query_id:
            hit = conn.execute(
                select(AnalysisHistory.id).where(
                    AnalysisHistory.query_id == row.source_query_id,
                    AnalysisHistory.code.in_(_code_variants(row.symbol)),
                ).limit(1)
            ).first()
            if row.kind in ("breakout_buy", "pullback_buy", "knife_intercept"):
                link = f"入场价位所在计划挂载自分析 #{hit.id}" if hit else "分析未入库"
            else:
                # Holding/warning alerts: stop/target come from position rules, not from the linked analysis
                link = (f"计划最初挂载自分析 #{hit.id}（止损/目标为持仓或规则计算，以展示止损/目标为准）"
                        if hit else "分析未入库")
        records.append({
            "type": "alert",
            "id": row.id,
            "time": _et(row.triggered_at_utc),
            "symbol": row.symbol,
            "kind": row.kind + (f"/{row.sub_kind}" if row.sub_kind else ""),
            "price": _f(row.price),
            "shown_stop": stop,
            "shown_target": target,
            "level_origin": row.trigger_level_origin,
            "link": link,
            "sent": (
                "仅记录，未推送（候选）"
                if getattr(row, "record_only", None)
                else _sent_label(row.sent_with_keyboard, row.sent_broadcast)
            ),
            "headline": _first_line(row.message) or (
                f"（未推送候选：{details.get('rejected_reason') or details.get('reward_risk') or row.sub_kind or ''}）"
                if getattr(row, "record_only", None) else ""
            ),
            "facts": lines,
            "event_id": event_id,
            "attempts": 1,
            "record_only": bool(getattr(row, "record_only", None)),
        })
        if event_id:
            by_event[event_id] = records[-1]
    return records


def _sent_label(with_keyboard: Optional[bool], broadcast: Optional[bool]) -> str:
    if with_keyboard:
        return "已发送（带按钮）"
    if broadcast:
        return "已发送（群发，无按钮）"
    if with_keyboard is None and broadcast is None:
        return "发送结果未知"
    return "未发送成功"


def _suspicious(bars: Sequence[Bar], reference_close: Optional[float]) -> bool:
    try:
        from src.services.backtest_service import BacktestService

        return bool(BacktestService._has_suspicious_jump(list(bars), reference_close=reference_close))
    except Exception:
        return False


def build_analysis_records(conn, *, since: date, until: date, symbol: Optional[str], days: int) -> List[Dict[str, Any]]:
    from sqlalchemy import select

    from src.core.trading_calendar import get_market_for_stock
    from src.storage import AnalysisHistory, BacktestResult

    # Phase 1: light columns only, filter to US in Python; phase 2: load the needed large columns per row.
    # news_content is never loaded.
    light = select(AnalysisHistory.id, AnalysisHistory.code).where(
        AnalysisHistory.created_at >= datetime.combine(since - timedelta(days=2), datetime.min.time()),
        AnalysisHistory.created_at < datetime.combine(until + timedelta(days=2), datetime.min.time()),
    )
    if symbol:
        light = light.where(AnalysisHistory.code.in_(_code_variants(symbol)))
    us_ids = [r.id for r in conn.execute(light.order_by(AnalysisHistory.id)).all()
              if (get_market_for_stock(r.code) or "") == "us"]
    columns = (
        AnalysisHistory.id, AnalysisHistory.query_id, AnalysisHistory.code, AnalysisHistory.report_type,
        AnalysisHistory.sentiment_score,
        AnalysisHistory.operation_advice, AnalysisHistory.trend_prediction, AnalysisHistory.ideal_buy,
        AnalysisHistory.secondary_buy, AnalysisHistory.stop_loss, AnalysisHistory.take_profit,
        AnalysisHistory.created_at, AnalysisHistory.raw_result, AnalysisHistory.context_snapshot,
    )
    records: List[Dict[str, Any]] = []
    for history_id in us_ids:
        row = conn.execute(select(*columns).where(AnalysisHistory.id == history_id)).first()
        if row is None:
            continue
        raw = _loads(row.raw_result)
        analysis_day, session, rule, notes = classify_analysis(row.context_snapshot, raw, row.created_at)
        if analysis_day is None or not (since <= analysis_day <= until):
            continue
        stop, target = _f(row.stop_loss), _f(row.take_profit)
        battle = ((raw.get("dashboard") or {}).get("battle_plan") or {}) if isinstance(raw.get("dashboard"), dict) else {}
        watch = battle.get("intraday_watch") if isinstance(battle.get("intraday_watch"), dict) else {}
        plan = (
            f"理想买入 {_fmt(row.ideal_buy)} / 次优 {_fmt(row.secondary_buy)} / 止损 {_fmt(stop)} / 目标 {_fmt(target)}；"
            f"盯盘计划：突破 {_fmt(watch.get('breakout_buy'))}，回踩 {_fmt(watch.get('pullback_buy_low'))}–"
            f"{_fmt(watch.get('pullback_buy_high'))}，模式 {watch.get('playbook_mode') or 'N/A'}"
        )
        ref_price = _f(raw.get("current_price"))
        lines: List[str] = list(notes)
        if rule == "D1":
            bars = fetch_bars(conn, row.code, on_or_after=analysis_day + timedelta(days=1), limit=days)
            for i, bar in enumerate(bars, start=1):
                lines.append(day_line(f"D{i}", bar))
                lines.extend(f"  · {fact}" for fact in level_facts(bar, stop=stop, target=target))
        else:
            bars = fetch_bars(conn, row.code, on_or_after=analysis_day, limit=days + 1)
            d0 = bars[0] if bars and bars[0].date == analysis_day else None
            if d0:
                lines.append(day_line("D0", d0))
                if rule == "D0":
                    lines.extend(f"  · {fact}" for fact in level_facts(d0, stop=stop, target=target))
                lines.append(f"  · D0 收盘相对分析时价格 {_fmt(ref_price)}：{_pct(_f(d0.close), ref_price)}")
            else:
                lines.append(f"D0 {analysis_day.isoformat()} 缺数据（当日未收盘、股票不在 STOCK_LIST 或数据源失败）")
            for i, bar in enumerate((bars[1:] if d0 else bars)[:days], start=1):
                lines.append(day_line(f"D{i}", bar))
                lines.extend(f"  · {fact}" for fact in level_facts(bar, stop=stop, target=target))
        if not bars:
            lines.append("之后暂无日线")
        if _suspicious(bars, ref_price):
            lines.append("⚠️ 窗口内疑似拆股/合股跳变，价格不可直接比较")
        backtests = conn.execute(
            select(
                BacktestResult.engine_version, BacktestResult.eval_window_days, BacktestResult.eval_status,
                BacktestResult.direction_correct, BacktestResult.stock_return_pct, BacktestResult.start_price,
            ).where(BacktestResult.analysis_history_id == row.id).order_by(
                BacktestResult.engine_version, BacktestResult.eval_window_days
            )
        ).all()
        for bt in backtests:
            lines.append(
                f"系统现有回测（{bt.engine_version}，{bt.eval_window_days} 日，起点价 {_fmt(bt.start_price)}，"
                f"口径见 BacktestService）：状态 {bt.eval_status}，方向判断 {bt.direction_correct}，"
                f"区间涨跌 {_fmt(bt.stock_return_pct)}%"
            )
        records.append({
            "type": "analysis",
            "id": row.id,
            "time": f"{analysis_day.isoformat()} {session}（report_type {row.report_type}，created_at {row.created_at}）",
            "symbol": row.code,
            "kind": f"{row.operation_advice or 'N/A'} / {row.trend_prediction or 'N/A'} / 评分 {row.sentiment_score}",
            "price": ref_price,
            "shown_stop": stop,
            "shown_target": target,
            "level_origin": None,
            "link": f"query_id {row.query_id}" if row.query_id else "",
            "sent": "不保证已推送",
            "headline": plan,
            "facts": lines,
        })
    return records


def _one_line(text: Any) -> str:
    """Collapse multi-line text (e.g. SQLAlchemy errors with [SQL: ...]) so header lines stay comments."""
    return " ".join(str(text or "").split())


def render_markdown(alerts: List[Dict[str, Any]], analyses: List[Dict[str, Any]], *, header: List[str]) -> str:
    out = io.StringIO()
    out.write("# 信号事实账本\n\n")
    for line in header:
        out.write(f"> {_one_line(line)}\n")
    out.write("\n## 一、哨兵提醒（含发送结果）\n\n")
    if not alerts:
        out.write("（区间内无记录）\n")
    for rec in alerts:
        out.write(
            f"### #{rec['id']} {rec['time']} {rec['symbol']} {rec['kind']} @ {_fmt(rec['price'])}\n"
            f"- 提醒：{rec['headline']}\n"
            f"- 展示止损 {_fmt(rec['shown_stop'])}，展示目标 {_fmt(rec['shown_target'])}；"
            f"入场价位来源 {rec['level_origin'] or '—'}；{rec['link'] or '无关联分析'}；{rec['sent']}\n"
        )
        for fact in rec["facts"]:
            out.write(f"- {fact}\n")
        out.write("\n")
    out.write("## 二、系统生成的分析（不保证已推送，也不等于你收到的原文）\n\n")
    if not analyses:
        out.write("（区间内无记录）\n")
    for rec in analyses:
        out.write(f"### #{rec['id']} {rec['time']} {rec['symbol']}：{rec['kind']}\n- 计划：{rec['headline']}\n")
        if rec["link"]:
            out.write(f"- {rec['link']}\n")
        for fact in rec["facts"]:
            out.write(f"- {fact}\n")
        out.write("\n")
    return out.getvalue()


def render_csv(records: Iterable[Dict[str, Any]], *, header: Sequence[str] = ()) -> str:
    out = io.StringIO()
    for line in header:  # caveats / read failures / sampling notes as comment lines, never silently dropped
        out.write(f"# {_one_line(line)}\n")
    # "\n" terminator: the text is later written in text mode, which already maps newlines per platform
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["type", "id", "time", "symbol", "kind", "price", "shown_stop", "shown_target",
                     "level_origin", "link", "sent", "summary", "facts"])
    for rec in records:
        writer.writerow([
            rec["type"], rec["id"], rec["time"], rec["symbol"], rec["kind"], _fmt(rec["price"]),
            _fmt(rec["shown_stop"]), _fmt(rec["shown_target"]), rec["level_origin"] or "", rec["link"],
            rec["sent"], rec["headline"], " | ".join(rec["facts"]),
        ])
    return out.getvalue()


def run(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="信号事实账本报表（只读）")
    parser.add_argument("--since", required=True, help="起始美东交易日 YYYY-MM-DD")
    parser.add_argument("--until", help="结束美东交易日 YYYY-MM-DD（默认今天）")
    parser.add_argument("--symbol")
    parser.add_argument("--days", type=int, default=5, help="之后列出的交易日数（默认 5）")
    parser.add_argument("--format", choices=("md", "csv"), default="md")
    parser.add_argument("--sample", type=int, default=0, help="随机抽 N 条供人工核对")
    parser.add_argument("--output", help="写入文件而不是打印")
    args = parser.parse_args(argv)

    from src.config import get_config, setup_env

    setup_env()
    config = get_config()
    since = date.fromisoformat(args.since)
    until = date.fromisoformat(args.until) if args.until else datetime.now(_NY).date()
    days = max(1, min(int(args.days), 30))

    engine = open_readonly_engine(config.get_db_url())
    header = [
        f"区间 {since} ~ {until}；只读生成于 {datetime.now(_NY).strftime('%Y-%m-%d %H:%M ET')}；本表只陈述事实，不计算胜率。",
        f"SIGNAL_LEDGER_ENABLED={getattr(config, 'signal_ledger_enabled', True)}；"
        f"SAVE_CONTEXT_SNAPSHOT={getattr(config, 'save_context_snapshot', True)}"
        "（关闭时分析时段未知，一律按 D1 处理）",
        DATA_CAVEATS,
    ]
    alerts: List[Dict[str, Any]] = []
    analyses: List[Dict[str, Any]] = []
    from sqlalchemy.orm import Session

    with Session(engine) as session:
        try:
            alerts = build_alert_records(session, since=since, until=until, symbol=args.symbol, days=days)
        except Exception as exc:  # table not created yet, wrong DB path, etc.
            session.rollback()
            header.append(
                f"哨兵提醒表读取失败（表可能尚未创建：新版本部署后首次运行分析或哨兵时自动建表；也可能是数据库路径不对）："
                f"{exc.__class__.__name__}: {_one_line(exc)[:300]}"
            )
        try:
            analyses = build_analysis_records(session, since=since, until=until, symbol=args.symbol, days=days)
        except Exception as exc:
            session.rollback()
            header.append(f"分析记录读取失败：{exc.__class__.__name__}: {_one_line(exc)[:300]}")
    if args.sample and args.sample > 0:
        pool = alerts + analyses
        picked = {id(r) for r in random.sample(pool, min(args.sample, len(pool)))}
        alerts = [r for r in alerts if id(r) in picked]
        analyses = [r for r in analyses if id(r) in picked]
        header.append(f"随机抽样 {len(picked)} 条，请对照行情软件核对。")

    text_out = (
        render_csv(alerts + analyses, header=header)
        if args.format == "csv"
        else render_markdown(alerts, analyses, header=header)
    )
    if args.output:
        Path(args.output).write_text(text_out, encoding="utf-8")
    else:
        # Alert texts contain emoji; a redirected stdout on Chinese Windows defaults to GBK and would crash
        if hasattr(sys.stdout, "reconfigure"):
            try:
                sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
        sys.stdout.write(text_out)
    return 0


if __name__ == "__main__":
    sys.exit(run())
