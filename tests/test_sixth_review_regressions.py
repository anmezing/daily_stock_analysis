# -*- coding: utf-8 -*-
"""Asserting regressions for the 2026-12-29 sixth independent review (X1–X4).

Sample definition under test: a ``dedupe_blocked_reentry`` candidate is recorded only
when, with the dedupe of a breakout alert *delivered before the stop-out* removed, this
round would be the first actionable new buy point. Neighbouring cases that must keep
working: the first candidate after a real earlier alert, the normal re-entry alert,
sparse archive merges. Synthetic inputs only. The reviewer's original output is in
``.claude/reviews/2026-12-29-sixth-check-output.txt``.
"""

import os
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from tests.litellm_stub import ensure_litellm_stub

ensure_litellm_stub()

from src.services import intraday_signal_backtest as bt  # noqa: E402
from src.services import intraday_sentinel_service as S  # noqa: E402
from tests import test_fourth_review_regressions as _fourth  # noqa: E402
from tests import test_third_review_regressions as _third  # noqa: E402
from tests.test_accuracy_stage1_regressions import _DAY, _T  # noqa: E402
from tests.test_second_review_regressions import _outcome, _result, _write_bars  # noqa: E402

_POS = dict(status="long", has_position=True, action="buy", avg_cost=100, quantity=1, filled_quantity=1, filled_price=100)
_FLAT = dict(status="flat", has_position=False, prev_avg_cost=100, filled_price=94, realized_pnl_pct=-6)


def _candidates(rows, blocked_by=None):
    out = [e for e in rows if e.get("sub_kind") == "dedupe_blocked_reentry"]
    return [e for e in out if e["details"].get("blocked_by") == blocked_by] if blocked_by else out


class ReentrySampleTest(_fourth._Case):
    def _ledger(self):
        return [e for call in self.record.call_args_list for e in call.args[0]]

    def _cycle(self, *, prior_breakout: bool, send_ok: bool = True, guard: bool = False):
        """Optional breakout alert at 11:00, buy at 100, stop at 94, flat, re-analysis to 105 (re-entry allowed)."""
        a = self.lab(breakout_buy=100, breakout_stop=98, breakout_target=110)
        if not send_ok:
            a.notifier.is_available.return_value = False
            a.notifier.send.return_value = False
        price = 100 if prior_breakout else 99
        a.run(price, 0, tail_bar_is_partial=False, last_completed_bar_close=price)
        original = next((e for e in a.events if e["kind"] == "breakout_buy"), None)
        a.notifier.is_available.return_value = True
        a.notifier.send.return_value = True
        a.tracker.list_positions.return_value = {"NVDA": _POS}
        a.tracker.get_position.return_value = _POS
        with patch.object(S, "get_config", return_value=self.cfg):
            a.sentinel.on_position_changed("NVDA", _POS, trading_day=_DAY)
        a.run(94, 5, completed_regular_bars=19, last_completed_bar_close=94)
        a.tracker.list_positions.return_value = {}
        a.tracker.get_position.return_value = _FLAT
        r = _result()
        r.code = "NVDA"
        r.dashboard["battle_plan"]["intraday_watch"] = dict(
            breakout_buy=105, breakout_stop=103, breakout_target=117, hard_stop=95, take_profit_1=117)
        if guard:
            r.dashboard["entry_guard"] = dict(kind="gap_and_fade", reason="wait", lift_condition="收线站上 VWAP")
        with patch.object(S, "get_config", return_value=self.cfg):
            a.sentinel.on_position_changed("NVDA", _FLAT, trading_day=_DAY)
            self.assertTrue(a.sentinel.register_analysis_watch("NVDA", "Nvidia", r, trading_day=_DAY)["reentry_exception"])
        return a, original

    def _poll(self, a, minute, price, **snap):
        self.record.reset_mock()
        base = dict(completed_regular_bars=20, last_completed_bar_close=price, tail_bar_is_partial=False,
                    regular_last_time_et="11:05")
        base.update(snap)
        a.run(price, minute, **base)
        return self._ledger()

    def test_x1_new_plans_own_alert_is_never_a_missed_opportunity(self) -> None:
        a, _ = self._cycle(prior_breakout=False)
        first = self._poll(a, 10, 105.5)
        self.assertEqual(_third._buys(a.events), ["breakout_buy"])
        second = self._poll(a, 15, 105.8, completed_regular_bars=21, regular_last_time_et="11:10")
        self.assertEqual(_candidates(first + second), [], "an opportunity that was sent must not be counted again")

    def test_x1_earlier_delivered_alert_still_yields_one_candidate(self) -> None:
        a, original = self._cycle(prior_breakout=True)
        first = self._poll(a, 10, 105.5)
        self.assertEqual(_third._buys(a.events), [])
        cand = _candidates(first, "daily_breakout_dedupe")
        self.assertEqual(len(cand), 1)
        self.assertEqual(cand[0]["details"]["original_breakout_event_id"], original["event_id"])
        self.assertIsNotNone(cand[0]["details"]["original_breakout_sent_ts"])
        second = self._poll(a, 15, 105.8, completed_regular_bars=21, regular_last_time_et="11:10")
        self.assertEqual(_candidates(second), [])

    def test_x2_guard_observation_does_not_use_up_the_sample(self) -> None:
        for snap in (dict(tail_bar_is_partial=True, last_completed_bar_close=104, regular_last_time_et="11:10"),
                     dict(above_intraday_vwap=None, intraday_vwap=None)):
            with self.subTest(snap=snap):
                a, original = self._cycle(prior_breakout=True, guard=True)
                self.assertEqual(_candidates(self._poll(a, 11, 105.5, **snap)), [])
                later = self._poll(a, 15, 105.6, completed_regular_bars=21, regular_last_time_et="11:10",
                                   above_intraday_vwap=True, intraday_vwap=104)
                cand = _candidates(later, "daily_breakout_dedupe")
                self.assertEqual(len(cand), 1, "first qualifying round keeps the sample")
                self.assertEqual(cand[0]["details"]["original_breakout_event_id"], original["event_id"])

    def test_x2_guard_with_close_above_vwap_is_recorded_at_once(self) -> None:
        a, _ = self._cycle(prior_breakout=True, guard=True)
        self.assertEqual(len(_candidates(self._poll(a, 10, 105.5), "daily_breakout_dedupe")), 1)

    def test_x3_undelivered_earlier_alert_is_kept_apart(self) -> None:
        a, original = self._cycle(prior_breakout=True, send_ok=False)
        self.assertIs(original["sent_broadcast"], False)
        rows = self._poll(a, 10, 105.5)
        self.assertEqual(_third._buys(a.events), [], "push behaviour unchanged")
        self.assertEqual(_candidates(rows, "daily_breakout_dedupe"), [])
        apart = _candidates(rows, "daily_breakout_dedupe_undelivered")
        self.assertEqual(len(apart), 1)
        self.assertIsNone(apart[0]["details"]["original_breakout_event_id"])
        group = [k for k in bt.summarize([_outcome(apart[0], self.root)]) if not k.startswith("_")]
        self.assertEqual(group, ["breakout_buy/close/reentry/dedupe_blocked_undelivered/candidate"])

    def test_x3_delivery_receipt_is_stored_per_symbol(self) -> None:
        a, original = self._cycle(prior_breakout=True)
        ref = a.watch()["stopout_ref"]
        self.assertEqual(ref["prior_breakout"]["event_id"], original["event_id"])
        self.assertIsNotNone(ref["breakout_mark_at_stop"])


class ArchiveReadFailureTest(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.addCleanup(self._tmp.cleanup)

    def _times(self, bars):
        return [b.start.strftime("%H:%M") for b in bars]

    def test_x4_unreadable_archive_is_not_replaced(self) -> None:
        _write_bars(self.root, ["11:05", "11:10"], [(100, 101, 99, 101), (101, 104, 100, 103)])
        path = Path(self.root) / _DAY / "NVDA.yfinance.csv"
        before = path.read_bytes()
        with patch.object(pd, "read_csv", side_effect=OSError("transient read failure")):
            bars = _write_bars(self.root, ["11:15"], [(103, 103, 97, 98)])
        self.assertEqual(self._times(bars), ["11:05", "11:10"])
        self.assertEqual(path.read_bytes(), before)
        # 下一次读取恢复正常时照常合并
        self.assertEqual(self._times(_write_bars(self.root, ["11:15"], [(103, 103, 97, 98)])),
                         ["11:05", "11:10", "11:15"])

    def test_x4_empty_or_new_file_is_written(self) -> None:
        day_dir = Path(self.root) / _DAY
        day_dir.mkdir(parents=True)
        (day_dir / "NVDA.yfinance.csv").write_text("", encoding="utf-8")
        self.assertEqual(self._times(_write_bars(self.root, ["11:05"], [(100, 101, 99, 101)])), ["11:05"])

    def test_x4_sparse_merge_still_works(self) -> None:
        _write_bars(self.root, ["11:05", "11:10"], [(100, 101, 99, 101), (101, 104, 100, 103)])
        bars = _write_bars(self.root, ["11:15"], [(103, 103, 97, 98)])
        self.assertEqual(self._times(bars), ["11:05", "11:10", "11:15"])
        out = bt.evaluate_entry(bars, alert_at=_T + timedelta(minutes=1), stop=98, target=104, trigger=100, cost=0)
        self.assertEqual(out["net_return_pct"], 4.0)


if __name__ == "__main__":
    unittest.main()
