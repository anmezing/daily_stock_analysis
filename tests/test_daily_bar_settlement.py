# -*- coding: utf-8 -*-
"""Unsettled intraday daily bars must not block the post-close refresh."""

import os
import sys
import tempfile
import unittest
from datetime import date, datetime
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pandas as pd

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.config import Config
from src.storage import DatabaseManager, StockDaily

_DAY = date(2025, 3, 4)


def _frame(*days):
    return pd.DataFrame(
        [dict(date=day, open=100, high=105, low=98, close=103, volume=1000) for day in days]
    )


class DailyBarSettlementTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_env = {key: os.environ.get(key) for key in ("ENV_FILE", "DATABASE_URL", "DATABASE_PATH")}
        os.environ["ENV_FILE"] = os.path.join(self._tmp.name, "empty.env")
        os.environ.pop("DATABASE_URL", None)
        os.environ["DATABASE_PATH"] = os.path.join(self._tmp.name, "bars.db")
        Config._instance = None
        DatabaseManager.reset_instance()
        self.db = DatabaseManager.get_instance()

    def tearDown(self) -> None:
        DatabaseManager.reset_instance()
        Config._instance = None
        for key, value in self._old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._tmp.cleanup()

    def _days(self):
        with self.db.get_session() as session:
            return sorted(row.date for row in session.query(StockDaily).filter_by(code="AAPL"))

    def test_settled_only_drops_todays_bar_during_regular_session(self) -> None:
        with patch("src.core.trading_calendar.get_market_session", return_value="trading"), \
             patch("src.core.trading_calendar.get_market_today", return_value=_DAY):
            saved = self.db.save_daily_data(_frame(date(2025, 3, 3), _DAY), "AAPL", "fixture", settled_only=True)
        self.assertEqual(saved, 1)
        self.assertEqual(self._days(), [date(2025, 3, 3)])

    def test_settled_only_keeps_todays_bar_after_close(self) -> None:
        with patch("src.core.trading_calendar.get_market_session", return_value="post_market"), \
             patch("src.core.trading_calendar.get_market_today", return_value=_DAY):
            self.db.save_daily_data(_frame(_DAY), "AAPL", "fixture", settled_only=True)
        self.assertEqual(self._days(), [_DAY])

    def test_backtest_fill_does_not_store_partial_bar(self) -> None:
        from src.services.backtest_service import BacktestService

        service = BacktestService(self.db)
        with patch("data_provider.base.DataFetcherManager") as manager, \
             patch("src.core.trading_calendar.get_market_session", return_value="trading"), \
             patch("src.core.trading_calendar.get_market_today", return_value=_DAY):
            manager.return_value.get_daily_data.return_value = (_frame(_DAY), "fixture:partial")
            service._try_fill_daily_data(code="AAPL", analysis_date=_DAY, eval_window_days=1)
        self.assertEqual(self._days(), [])

    def _pipeline(self):
        from src.core.pipeline import StockAnalysisPipeline

        pipe = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
        pipe.db = self.db
        pipe.fetcher_manager = MagicMock()
        pipe.fetcher_manager.get_stock_name.return_value = "Apple"
        pipe.fetcher_manager.get_daily_data.return_value = (_frame(_DAY), "fixture:settled")
        return pipe

    def test_post_close_refreshes_bar_written_before_close(self) -> None:
        # 一根旧版本/旁路写入的半截日线：写入时间早于当日 16:00 ET 收盘
        self.db.save_daily_data(_frame(_DAY), "AAPL", "fixture:partial")
        before_close = datetime(2025, 3, 4, 11, 0, tzinfo=ZoneInfo("America/New_York")).astimezone().replace(tzinfo=None)
        with self.db.get_session() as session:
            row = session.query(StockDaily).filter_by(code="AAPL", date=_DAY).one()
            row.updated_at = before_close
            session.commit()

        pipe = self._pipeline()
        with patch("src.core.pipeline.get_market_today", return_value=_DAY), \
             patch("src.core.pipeline.get_market_session", return_value="post_market"), \
             patch("src.core.trading_calendar.get_market_session", return_value="post_market"), \
             patch("src.core.trading_calendar.get_market_today", return_value=_DAY):
            ok, _ = pipe.fetch_and_save_stock_data("AAPL")
        self.assertTrue(ok)
        self.assertEqual(pipe.fetcher_manager.get_daily_data.call_count, 1)

    def test_post_close_skips_bar_written_after_close(self) -> None:
        self.db.save_daily_data(_frame(_DAY), "AAPL", "fixture:settled")
        after_close = datetime(2025, 3, 4, 16, 30, tzinfo=ZoneInfo("America/New_York")).astimezone().replace(tzinfo=None)
        with self.db.get_session() as session:
            row = session.query(StockDaily).filter_by(code="AAPL", date=_DAY).one()
            row.updated_at = after_close
            session.commit()

        pipe = self._pipeline()
        with patch("src.core.pipeline.get_market_today", return_value=_DAY), \
             patch("src.core.pipeline.get_market_session", return_value="post_market"):
            ok, _ = pipe.fetch_and_save_stock_data("AAPL")
        self.assertTrue(ok)
        self.assertEqual(pipe.fetcher_manager.get_daily_data.call_count, 0)


if __name__ == "__main__":
    unittest.main()
