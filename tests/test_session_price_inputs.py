# -*- coding: utf-8 -*-
"""Prices fed to the LLM must be labelled by trading session (US only).

Fixture values (consistent with tests/test_market_snapshot_session_labels.py):
- 12-24 pre-market session: O 156.25 H 157.24 L 155.84 last 156.39
- 12-23 daily bar:          O 153.99 H 159.90 L 152.01 C 154.94
"""
import sys
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

if "litellm" not in sys.modules:
    sys.modules["litellm"] = MagicMock()
if "json_repair" not in sys.modules:
    sys.modules["json_repair"] = MagicMock()

from data_provider.realtime_types import RealtimeSource, UnifiedRealtimeQuote  # noqa: E402
from src.analyzer import GeminiAnalyzer  # noqa: E402
from src.core.pipeline import StockAnalysisPipeline  # noqa: E402
from src.stock_analyzer import BuySignal, TrendAnalysisResult, TrendStatus, VolumeStatus  # noqa: E402

_NY = ZoneInfo("America/New_York")
EXT_PM = {"status": "ok", "has_premarket": True, "has_regular": False, "session_date": "2026-12-24",
          "premarket_open": 156.25, "premarket_high": 157.24, "premarket_low": 155.84, "premarket_price": 156.39,
          "premarket_volume": 1_250_000, "premarket_vwap": 156.55, "premarket_gap_pct": 0.94,
          "premarket_rvol": 0.82, "prev_regular_close": 154.94, "prev_regular_session_date": "2026-12-23"}
BAR_1223 = {"date": "2026-12-23", "open": 153.99, "high": 159.90, "low": 152.01, "close": 154.94,
            "volume": 15_000_000, "amount": 2.3e9, "pct_chg": 3.07}
BAR_1222 = {"date": "2026-12-22", "open": 151.10, "high": 152.60, "low": 146.95, "close": 150.32,
            "volume": 14_000_000, "amount": 2.1e9, "pct_chg": -0.94}


def _analyzer() -> GeminiAnalyzer:
    with patch.object(GeminiAnalyzer, "_init_litellm", return_value=None):
        analyzer = GeminiAnalyzer()
    analyzer._litellm_available = False
    return analyzer


def _prompt_context(session: str, code: str = "SPCX", **extra) -> dict:
    ctx = {
        "code": code,
        "stock_name": "SPACE EXPLORATION TECH CORP",
        "date": "2026-12-24",
        "market_session": session,
        "quote_injected": True,
        "is_intraday": session == "trading",
        "before_regular_open": session == "pre_market",
        "today": {
            "close": 156.39, "open": 156.25, "high": 157.24, "low": 155.84,
            "pct_chg": 0.94, "volume": 1_250_000, "ma5": 153.48, "ma10": 150.8, "ma20": 143.41,
        },
        "yesterday": {**BAR_1223, "date": date(2026, 12, 23)},
        "extended_session": dict(EXT_PM),
    }
    ctx.update(extra)
    return ctx


def _today_section(prompt: str) -> str:
    start = prompt.index("## 技术面数据")
    return prompt[start:prompt.index("### 均线系统", start)]


# ---------------------------------------------------------------- prompt labels

def test_pre_market_prompt_labels_premarket_ohlc_and_adds_prior_day_table():
    prompt = _analyzer()._format_prompt(_prompt_context("pre_market"), "SPCX")
    sec = _today_section(prompt)
    assert "### 今日盘前行情（常规盘尚未开盘；本表为当日盘前时段数据，非全天行情）" in sec
    assert "| 盘前最新价（分析时点快照，非收盘价） | 156.39 美元 |" in sec
    assert "| 盘前开盘价 | 156.25 美元 |" in sec
    assert "| 盘前最高价 | 157.24 美元 |" in sec
    assert "| 盘前最低价 | 155.84 美元 |" in sec
    assert "| 盘前成交量 | 1.25M shares |" in sec
    assert "### 上一交易日日线（2026-12-23，美元）\n| 开盘 | 最高 | 最低 | 收盘 |\n|------|------|------|------|\n| 153.99 | 159.90 | 152.01 | 154.94 |" in sec
    assert "| 最高价 | 157.24 美元 |" not in prompt
    assert "| 最低价 | 155.84 美元 |" not in prompt


def test_pre_market_prompt_marks_missing_range_instead_of_echoing_last_price():
    ctx = _prompt_context("pre_market", extended_session={})
    ctx["today"].update(open=None, high=156.39, low=156.39)
    sec = _today_section(_analyzer()._format_prompt(ctx, "SPCX"))
    assert "| 盘前最高价 | N/A（盘前区间缺失，仅有最新价） |" in sec
    assert "| 盘前最低价 | N/A（盘前区间缺失，仅有最新价） |" in sec
    assert "156.39 美元 |" in sec  # 最新价仍保留
    assert "| 盘前最高价 | 156.39" not in sec


def test_intraday_prompt_keeps_latest_price_label_and_adds_prior_day():
    prompt = _analyzer()._format_prompt(
        _prompt_context("trading", quote_ohlc_available={"open": True, "high": True, "low": True}), "SPCX"
    )
    sec = _today_section(prompt)
    assert "### 今日行情（实时快照，截至分析时点）" in sec
    assert "尚未收盘" not in sec
    assert "最新价（分析时点快照，非收盘价）" in sec
    assert "成交量（盘中累计，非全天）" in sec
    assert "| 最高价（截至分析时点） | 157.24 美元 |" in sec
    assert "### 上一交易日日线（2026-12-23，美元）" in sec


def test_intraday_synthetic_open_is_marked():
    prompt = _analyzer()._format_prompt(
        _prompt_context("trading", quote_ohlc_available={"open": False, "high": True, "low": True}), "SPCX"
    )
    assert "| 开盘价 | N/A（数据源未提供） |" in _today_section(prompt)


def test_post_close_prompt_section_is_byte_identical_to_legacy():
    prompt = _analyzer()._format_prompt(_prompt_context("post_market", is_intraday=False), "SPCX")
    expected = (
        "## 技术面数据\n\n"
        "### 今日行情\n"
        "| 指标 | 数值 |\n"
        "|------|------|\n"
        "| **数据日期** | **2026-12-24**（若落后于分析日期，说明数据源未更新，技术指标可能不代表当前市场） |\n"
        "| 收盘价 | 156.39 美元 |\n"
        "| 开盘价 | 156.25 美元 |\n"
        "| 最高价 | 157.24 美元 |\n"
        "| 最低价 | 155.84 美元 |\n"
        "| 涨跌幅 | 0.94% |\n"
        "| 成交量 | 1.25M shares |\n"
        "| 成交额 | N/A |\n\n"
    )
    assert _today_section(prompt) == expected


def test_a_share_pre_market_prompt_keeps_legacy_labels():
    prompt = _analyzer()._format_prompt(_prompt_context("pre_market", code="600519"), "贵州茅台")
    sec = _today_section(prompt)
    assert "### 今日行情\n" in sec
    assert "| 开盘价 | 156.25 元 |" in sec
    assert "盘前" not in sec
    assert "上一交易日日线" not in sec


# ---------------------------------------------------------------- end-to-end through the real pipeline

def _trend_stub() -> TrendAnalysisResult:
    return TrendAnalysisResult(
        code="SPCX", trend_status=TrendStatus.STRONG_BULL, ma_alignment="多头排列", trend_strength=75.0,
        ma5=153.48, ma10=150.8, ma20=143.41, ma60=130.0, bias_ma5=1.9, bias_ma10=3.7, bias_ma20=9.1,
        volume_status=VolumeStatus.NORMAL, volume_ratio_5d=1.0, volume_trend="稳定",
        buy_signal=BuySignal.BUY, signal_score=70, signal_reasons=[], risk_factors=[],
    )


def _pipeline_prompt(db_today: dict, db_yesterday: dict, quote: UnifiedRealtimeQuote, ext: dict) -> tuple:
    pipe = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    pipe.config = SimpleNamespace(enable_realtime_quote=True)
    pipe.search_service = None
    pipe.fetcher_manager = MagicMock()
    raw_db_ctx = {"code": "SPCX", "date": db_today["date"], "today": dict(db_today),
                  "yesterday": dict(db_yesterday), "history": []}
    quote = StockAnalysisPipeline._apply_us_extended_to_quote(
        code="SPCX", stock_name="SPCX", market_session="pre_market", realtime_quote=quote, extended_session=ext,
    )
    with patch("src.core.pipeline.get_market_now", return_value=datetime(2026, 12, 24, 8, 45, tzinfo=_NY)), \
         patch("src.core.pipeline.get_market_today", return_value=date(2026, 12, 24)), \
         patch("src.core.pipeline.is_market_open", return_value=True):
        enh = pipe._enhance_context(
            raw_db_ctx, realtime_quote=quote, chip_data=None, trend_result=_trend_stub(),
            stock_name="SPCX", extended_session=ext, market_session="pre_market", before_regular_open=True,
        )
    analyzer = _analyzer()
    # 结果不依赖本机是否装了 exchange-calendars：日期校验只用扩展快照的前收日期
    with patch("src.analyzer.has_exchange_calendar", return_value=False):
        return analyzer._format_prompt(enh, "SPCX"), analyzer._build_market_snapshot(enh)


def _alpaca_pm_quote() -> UnifiedRealtimeQuote:
    # data_provider/alpaca_fetcher.py 盘前分支：只有逐笔成交，open/high/low 为 None
    return UnifiedRealtimeQuote(code="SPCX", source=RealtimeSource.ALPACA, price=156.39, pre_close=154.94)


def test_pipeline_pre_market_full_chain():
    prompt, snap = _pipeline_prompt(BAR_1223, BAR_1222, _alpaca_pm_quote(), dict(EXT_PM))
    sec = _today_section(prompt)
    assert "| 盘前最低价 | 155.84 美元 |" in sec
    assert "| 153.99 | 159.90 | 152.01 | 154.94 |" in sec
    assert snap["prev_session"]["date"] == "2026-12-23"
    assert snap["low"] == "155.84"


def test_pipeline_pre_market_without_extended_range():
    prompt, snap = _pipeline_prompt(BAR_1223, BAR_1222, _alpaca_pm_quote(), {})
    sec = _today_section(prompt)
    assert "| 盘前最高价 | N/A（盘前区间缺失，仅有最新价） |" in sec
    assert (snap["high"], snap["low"]) == ("N/A", "N/A")


def test_pipeline_pre_market_with_db_one_day_behind():
    # 数据库最新只到 12-22：被提升为 yesterday 的是 T-2，不能标成"上一交易日"；
    # 收盘价故意与真实前收只差 0.2%，只有日期校验能识别
    stale = dict(BAR_1222, close=154.60)
    prompt, snap = _pipeline_prompt(stale, {"date": "2026-12-21", "close": 151.77}, _alpaca_pm_quote(), dict(EXT_PM))
    sec = _today_section(prompt)
    assert "上一交易日日线（" not in sec
    assert "> ⚠️ 数据库最近日线为 2026-12-22，上一交易日应为 2026-12-23" in sec
    assert "前一交易日行情见" not in prompt  # 说明行不能引用不存在的表
    assert "prev_session" not in snap
    assert "2026-12-22" in snap["prev_session_warning"]


def test_pipeline_intraday_synthetic_open_does_not_masquerade_as_high():
    # 盘中报价缺开盘价：pipeline 用昨收 151.00 合成开盘价，并把它算进最高价锚点（151.00 > 真实高 150.00）
    quote = UnifiedRealtimeQuote(code="SPCX", source=RealtimeSource.YFINANCE, price=149.00, pre_close=151.00,
                                 open_price=None, high=150.00, low=147.00)
    pipe = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    pipe.config = SimpleNamespace(enable_realtime_quote=True)
    pipe.search_service = None
    pipe.fetcher_manager = MagicMock()
    raw_db_ctx = {"code": "SPCX", "date": BAR_1223["date"], "today": dict(BAR_1223),
                  "yesterday": dict(BAR_1222), "history": []}
    with patch("src.core.pipeline.get_market_now", return_value=datetime(2026, 12, 24, 11, 0, tzinfo=_NY)), \
         patch("src.core.pipeline.get_market_today", return_value=date(2026, 12, 24)), \
         patch("src.core.pipeline.is_market_open", return_value=True):
        enh = pipe._enhance_context(
            raw_db_ctx, realtime_quote=quote, chip_data=None, trend_result=_trend_stub(),
            stock_name="SPCX", extended_session={}, market_session="trading", before_regular_open=False,
        )
    assert enh["quote_ohlc_available"] == {"open": False, "high": False, "low": True}
    with patch("src.analyzer.has_exchange_calendar", return_value=False):
        sec = _today_section(_analyzer()._format_prompt(enh, "SPCX"))
    assert "| 开盘价 | N/A（数据源未提供） |" in sec
    assert "| 最高价（截至分析时点） | N/A（数据源未提供） |" in sec
    assert "| 最低价（截至分析时点） | 147.00 美元 |" in sec
