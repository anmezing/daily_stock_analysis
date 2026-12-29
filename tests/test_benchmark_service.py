# -*- coding: utf-8 -*-
"""Benchmark series: window returns, regime snapshot and the off switch."""

from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

from src.services.benchmark_service import BenchmarkService


class FakeDB:
    def __init__(self) -> None:
        self.rows = []

    def get_data_range(self, code, start, end):
        return [row for row in self.rows if start <= row.date <= end]

    def save_daily_data(self, frame, code, data_source="unknown", *, settled_only=False):
        for _, row in frame.iterrows():
            value = row["date"]
            day = value.date() if hasattr(value, "date") else value
            self.rows.append(
                SimpleNamespace(date=day, open=float(row["open"]), close=float(row["close"]))
            )
        return len(frame)


def _config(**overrides):
    base = {
        "backtest_benchmark_enabled": True,
        "backtest_benchmark_us": "SPY",
        "backtest_benchmark_hk": "2800.HK",
        "backtest_benchmark_cn": "510300.SS",
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _frame(count: int = 5):
    days = pd.date_range("2024-01-01", periods=count, freq="B")
    closes = [100.0 + index for index in range(count)]
    return pd.DataFrame(
        {
            "date": days,
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": [1_000_000] * count,
        }
    )


def test_window_return_uses_cached_benchmark_bars():
    db = FakeDB()
    service = BenchmarkService(db, config=_config())

    with patch.object(service, "_download", return_value=_frame()):
        value = service.return_pct("us", date(2024, 1, 1), date(2024, 1, 5))

    assert value == 4.0
    assert service.code_for("us") == "SPY"
    assert db.rows  # cached into stock_daily


def test_snapshot_reports_risk_state_without_downloading():
    db = FakeDB()
    service = BenchmarkService(db, config=_config())
    with patch.object(service, "_download", return_value=_frame(30)):
        service.ensure("us", date(2024, 1, 1), date(2024, 2, 9))

    snapshot = service.snapshot("us", date(2024, 2, 9))

    assert snapshot["code"] == "SPY"
    assert snapshot["close"] == 129.0
    assert snapshot["above_ma200"] is False  # 不足 200 根，不能假装在上方
    assert snapshot["volatility_20d_pct"] is not None


def test_exact_endpoint_missing_triggers_one_refresh():
    """缓存只到 1/4、需要 1/5 时，精确计价会补数一次，而不是因"7 天内已覆盖"直接返回空。"""
    db = FakeDB()
    service = BenchmarkService(db, config=_config())
    with patch.object(service, "_download", return_value=_frame(4)):
        service.ensure("us", date(2024, 1, 1), date(2024, 1, 4))
    with patch.object(service, "_download", return_value=_frame(5)) as download:
        value = service.return_pct("us", date(2024, 1, 2), date(2024, 1, 5), entry_field="open", exact_dates=True)
        again = service.return_pct("us", date(2024, 1, 2), date(2024, 1, 5), entry_field="open", exact_dates=True)
    assert value == round((104.0 - 101.0) / 101.0 * 100, 2)
    assert again == value
    assert download.call_count == 1


def test_us_benchmark_download_uses_split_only_adjustment():
    service = BenchmarkService(FakeDB(), config=_config())
    fake_yf = SimpleNamespace(download=lambda *args, **kwargs: captured.update(kwargs) or None)
    captured = {}
    with patch.dict("sys.modules", {"yfinance": fake_yf}):
        service._download("SPY", date(2024, 1, 1), date(2024, 1, 5), market="us")
        assert captured["auto_adjust"] is False
        service._download("510300.SS", date(2024, 1, 1), date(2024, 1, 5), market="cn")
        assert captured["auto_adjust"] is True


def test_disabled_benchmark_returns_none():
    db = FakeDB()
    service = BenchmarkService(db, config=_config(backtest_benchmark_enabled=False))

    assert service.ensure("us", date(2024, 1, 1), date(2024, 1, 5)) is None
    assert service.return_pct("us", date(2024, 1, 1), date(2024, 1, 5)) is None


def test_snapshot_stitches_live_price_when_today_bar_lags():
    """Regression for 2026-12-21 SPY 727.39 -> 731.93 live reclaim of MA200."""
    db = FakeDB()
    service = BenchmarkService(db, config=_config())
    # 200 days at 731.50 except last cached Friday at 727.39 -> MA200 ~ 731.48
    days = [date(2026, 1, 1) + timedelta(days=i) for i in range(200)]
    closes = [731.55] * 199 + [727.39]
    frame = pd.DataFrame(
        {"date": days, "open": closes, "high": closes, "low": closes, "close": closes, "volume": [1_000_000] * 200}
    )
    with patch.object(service, "_download", return_value=frame):
        service.ensure("us", days[0], days[-1])

    monday = days[-1] + timedelta(days=3)
    stale_snap = service.snapshot("us", monday)
    assert stale_snap["above_ma200"] is False

    live_snap = service.snapshot("us", monday, live_price=731.93)
    assert live_snap["close"] == 731.93
    assert live_snap["above_ma200"] is True
    assert live_snap["risk_on"] is True
