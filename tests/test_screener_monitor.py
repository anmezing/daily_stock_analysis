# -*- coding: utf-8 -*-
"""Tests for post-selection screener monitoring."""

import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.services.screener_learning_service import ScreenerLearningService, _HistoryRow
from src.services.screener_monitor_service import ScreenerMonitorService


class _Filings:
    def __init__(self, items):
        self.items = items

    def get_recent_filings(self, symbol, limit=10):
        return {"status": "ok", "items": self.items}


_REPO_ALERTS = Path(__file__).resolve().parents[1] / "data" / "screener_alerts.json"


def _file_state(path: Path):
    return (path.stat().st_mtime_ns, path.read_bytes()) if path.exists() else None


class ScreenerMonitorTest(unittest.TestCase):
    def setUp(self) -> None:
        # check() 会把告警写到仓库 data/screener_alerts.json：这里改为记录调用，不碰真实文件
        self.written = []
        patcher = patch.object(ScreenerMonitorService, "_write_alerts", side_effect=self.written.append)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _service(self, temp_dir, filings=None, consecutive_days=2):
        learning = ScreenerLearningService(
            ledger_path=str(Path(temp_dir) / "picks.jsonl"),
            state_path=str(Path(temp_dir) / "learning.json"),
            history_provider=lambda symbols: {},
        )
        pick_day = date.today() - timedelta(days=10)
        learning._write_ledger([
            {
                "screen_date": pick_day.isoformat(),
                "symbol": "AAA",
                "name": "Alpha",
                "sector_etf": "XLK",
                "state": "pullback",
                "consecutive_days": consecutive_days,
                "stage": "watching" if consecutive_days >= 2 else "new",
                "plan": {"stop_loss": 90, "target_1": 120},
                "earnings_date": (date.today() + timedelta(days=2)).isoformat(),
            }
        ])
        history = {
            "AAA": [
                _HistoryRow(day=date.today() - timedelta(days=1), close=85),
            ]
        }
        learning._default_history = lambda symbols: history
        monitor = ScreenerMonitorService(
            learning_service=learning,
            filing_provider=_Filings(filings or []),
            notify=False,
        )
        return learning, monitor

    def test_stop_and_earnings_alerts(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            learning, monitor = self._service(temp_dir)
            result = monitor.check()
            kinds = {alert["kind"] for alert in result["alerts"]}
            self.assertIn("stop_breach", kinds)
            self.assertIn("earnings_soon", kinds)
            record = learning._read_ledger()[0]
            self.assertTrue(record.get("closed"))
            self.assertEqual({a["kind"] for a in self.written[-1]}, kinds)

    def test_new_offering_filing_alerts(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            filings = [
                {
                    "form": "424B5",
                    "filed": (date.today() - timedelta(days=1)).isoformat(),
                }
            ]
            _, monitor = self._service(temp_dir, filings=filings)
            result = monitor.check()
            kinds = {alert["kind"] for alert in result["alerts"]}
            self.assertIn("dilution", kinds)

    def test_day_one_pick_is_not_alerted(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            _, monitor = self._service(temp_dir, consecutive_days=1)
            result = monitor.check()
            self.assertEqual(result["alerts"], [])

    def test_old_filing_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            filings = [
                {
                    "form": "424B5",
                    "filed": (date.today() - timedelta(days=40)).isoformat(),
                }
            ]
            _, monitor = self._service(temp_dir, filings=filings)
            result = monitor.check()
            kinds = {alert["kind"] for alert in result["alerts"]}
            self.assertNotIn("dilution", kinds)


class ScreenerAlertFileTest(unittest.TestCase):
    def test_alert_file_is_written_under_the_module_root_only(self) -> None:
        """The real writer runs against a temporary root; the repository file stays untouched."""
        import json

        import src.services.screener_monitor_service as module

        before = _file_state(_REPO_ALERTS)
        with tempfile.TemporaryDirectory() as temp_dir:
            fake_module_file = Path(temp_dir) / "src" / "services" / "screener_monitor_service.py"
            with patch.object(module, "__file__", str(fake_module_file)):
                ScreenerMonitorService._write_alerts([{"id": "AAA:stop_breach", "kind": "stop_breach"}])
            written = json.loads((Path(temp_dir) / "data" / "screener_alerts.json").read_text(encoding="utf-8"))
        self.assertEqual([a["kind"] for a in written["alerts"]], ["stop_breach"])
        self.assertEqual(_file_state(_REPO_ALERTS), before)


def _screen(symbol: str) -> dict:
    # 与生产一致：screen() 写流水时选股结果里没有 consecutive_days（它只在股池里计算）
    return {
        "status": "ok",
        "picks": [
            {
                "symbol": symbol,
                "sector_etf": "XLK",
                "score": 88,
                "state": "pullback",
                "plan": {"stop_loss": 90, "target_1": 120},
            }
        ],
    }


class ScreenerMonitorProductionLedgerTest(unittest.TestCase):
    """Ledger rows written by record_picks(), not hand-filled fixtures."""

    def _learning(self, temp_dir, history):
        learning = ScreenerLearningService(
            ledger_path=str(Path(temp_dir) / "picks.jsonl"),
            state_path=str(Path(temp_dir) / "learning.json"),
            history_provider=lambda symbols: {},
        )
        learning._default_history = lambda symbols: history
        return learning

    def test_repeated_picks_alert_once_per_symbol(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            learning = self._learning(
                temp_dir,
                {"AAA": [_HistoryRow(day=date.today(), close=85)]},
            )
            for age in (6, 5, 4):
                learning.record_picks(_screen("AAA"), (date.today() - timedelta(days=age)).isoformat())
            self.assertTrue(all("consecutive_days" not in row for row in learning._read_ledger()))

            monitor = ScreenerMonitorService(learning_service=learning, notify=False)
            with patch.object(ScreenerMonitorService, "_write_alerts"):
                result = monitor.check()

            self.assertEqual([(a["symbol"], a["kind"]) for a in result["alerts"]], [("AAA", "stop_breach")])
            reasons = sorted(row.get("closed_reason") for row in learning._read_ledger())
            self.assertEqual(reasons, ["stop_loss", "superseded", "superseded"])

            # 同日重跑选股会重写当天流水，不能把已关闭/已告警状态冲掉
            learning.record_picks(_screen("AAA"), (date.today() - timedelta(days=4)).isoformat())
            with patch.object(ScreenerMonitorService, "_write_alerts"):
                again = monitor.check()
            self.assertEqual(again["alerts"], [])

    def test_stop_breach_after_name_drops_out_of_picks(self) -> None:
        """两天入选；第一轮价格 100 正常，第二轮未再入选且跌到 85（止损 90），必须告警。"""
        with tempfile.TemporaryDirectory() as temp_dir:
            learning = self._learning(temp_dir, {"AAA": [_HistoryRow(day=date.today(), close=100)]})
            for age in (3, 2):
                learning.record_picks(_screen("AAA"), (date.today() - timedelta(days=age)).isoformat())
            monitor = ScreenerMonitorService(learning_service=learning, notify=False)
            with patch.object(ScreenerMonitorService, "_write_alerts"):
                self.assertEqual(monitor.check()["alerts"], [])
                learning._default_history = lambda symbols: {"AAA": [_HistoryRow(day=date.today(), close=85)]}
                second = monitor.check()
            self.assertEqual([a["kind"] for a in second["alerts"]], ["stop_breach"])
            effective = next(r for r in learning._read_ledger() if r.get("closed_reason") == "stop_loss")
            self.assertEqual(effective["plan_runs"], 2)

    def test_failed_delivery_is_retried_until_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            learning = self._learning(temp_dir, {"AAA": [_HistoryRow(day=date.today(), close=85)]})
            for age in (6, 5):
                learning.record_picks(_screen("AAA"), (date.today() - timedelta(days=age)).isoformat())
            monitor = ScreenerMonitorService(learning_service=learning, notify=True)
            with patch.object(ScreenerMonitorService, "_write_alerts"), \
                 patch("src.notification.NotificationService") as notifier_cls:
                notifier_cls.return_value.send.return_value = False
                first = monitor.check()
                second = monitor.check()
                notifier_cls.return_value.send.return_value = True
                third = monitor.check()
                fourth = monitor.check()
            self.assertEqual((len(first["alerts"]), first["undelivered"]), (1, 1))
            self.assertEqual((len(second["alerts"]), second["undelivered"]), (0, 1))  # 计划已关闭，但告警仍在重试
            self.assertEqual((third["delivered"], third["undelivered"]), (1, 0))
            self.assertEqual(fourth["delivered"], 0)
            self.assertEqual(notifier_cls.return_value.send.call_count, 3)
            sent_text = notifier_cls.return_value.send.call_args.args[0]
            self.assertIn("跌破止损", sent_text)

    def test_more_than_twenty_alerts_are_all_sent(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            symbols = [f"S{index:02d}" for index in range(25)]
            learning = self._learning(temp_dir, {s: [_HistoryRow(day=date.today(), close=85)] for s in symbols})
            for symbol in symbols:
                for age in (6, 5):
                    learning.record_picks(_screen(symbol), (date.today() - timedelta(days=age)).isoformat())
            monitor = ScreenerMonitorService(learning_service=learning, notify=True)
            with patch.object(ScreenerMonitorService, "_write_alerts"), \
                 patch("src.notification.NotificationService") as notifier_cls:
                notifier_cls.return_value.send.return_value = True
                result = monitor.check()
            self.assertEqual((result["delivered"], result["undelivered"]), (25, 0))
            sent = "\n".join(call.args[0] for call in notifier_cls.return_value.send.call_args_list)
            self.assertIn("S24", sent)
            self.assertEqual(notifier_cls.return_value.send.call_count, 2)

    def test_single_run_pick_is_still_not_alerted(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            learning = self._learning(
                temp_dir,
                {"AAA": [_HistoryRow(day=date.today(), close=85)]},
            )
            learning.record_picks(_screen("AAA"), (date.today() - timedelta(days=4)).isoformat())
            monitor = ScreenerMonitorService(learning_service=learning, notify=False)
            with patch.object(ScreenerMonitorService, "_write_alerts"):
                self.assertEqual(monitor.check()["alerts"], [])

    def test_filing_window_uses_each_symbols_own_pick_date(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            history = {
                "AAA": [_HistoryRow(day=date.today(), close=100)],
                "BBB": [_HistoryRow(day=date.today(), close=100)],
            }
            learning = self._learning(temp_dir, history)
            # AAA 先入选；BBB 最后写入流水且入选日期更晚
            for age in (10, 9):
                learning.record_picks(_screen("AAA"), (date.today() - timedelta(days=age)).isoformat())
            for age in (3, 2):
                learning.record_picks(_screen("BBB"), (date.today() - timedelta(days=age)).isoformat())
            filings = [{"form": "424B5", "filed": (date.today() - timedelta(days=5)).isoformat()}]
            monitor = ScreenerMonitorService(
                learning_service=learning,
                filing_provider=_Filings(filings),
                notify=False,
            )
            with patch.object(ScreenerMonitorService, "_write_alerts"):
                result = monitor.check()
            dilution = sorted(a["symbol"] for a in result["alerts"] if a["kind"] == "dilution")
            self.assertEqual(dilution, ["AAA"])


if __name__ == "__main__":
    unittest.main()
