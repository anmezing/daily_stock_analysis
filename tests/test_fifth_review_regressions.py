# -*- coding: utf-8 -*-
"""Asserting regressions for the 2026-12-29 fifth independent review (W1–W3, D1, entry-open observation).

Each failing case is paired with the neighbouring case that must keep working
(normal close confirmation, explicit bar revisions, a single-row archive, the
re-entry alert when no breakout was sent before). Synthetic inputs only. The
reviewer's original output is in ``.claude/reviews/2026-12-29-fifth-check-output.txt``.
"""

import csv
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from tests.litellm_stub import ensure_litellm_stub

ensure_litellm_stub()

from src.core.us_intraday_metrics import analyze_us_intraday_bars  # noqa: E402
from src.services import intraday_signal_backtest as bt  # noqa: E402
from src.services import intraday_sentinel_service as S  # noqa: E402
from tests import test_fourth_review_regressions as _fourth  # noqa: E402
from tests import test_third_review_regressions as _third  # noqa: E402
from tests.test_accuracy_stage1_regressions import _DAY, _T  # noqa: E402
from tests.test_second_review_regressions import _outcome, _write_bars  # noqa: E402

_BASIC = [(98.8, 99.1, 98.7, 99, 100)] * 17
_TIMES = list(pd.date_range(_T.replace(hour=9, minute=30), periods=18, freq="5min"))  # 09:30 … 10:55


class BackfillConfirmationTest(_fourth._Case):
    def _touched(self):
        """11:01 touch of the 11:00 bar while 10:55 is still missing from the feed (17 completed bars)."""
        a = self._guarded_watch()
        first = _third._snap_from_bars(_BASIC + [(99, 100.5, 99, 100.5, 250)], _TIMES[:-1] + [_T],
                                       _T + timedelta(minutes=1))
        a.run(first.pop("regular_price"), 1, **first)
        self.assertEqual(a.watch()["breakout_touch_pending"]["touch_bar"], "11:00")
        return a

    def _later(self, a, minute, touch_bar_row):
        snap = _third._snap_from_bars(_BASIC + [(99, 101, 99, 101, 200), touch_bar_row], _TIMES + [_T],
                                      _T + timedelta(minutes=minute))
        a.run(snap.pop("regular_price"), minute, **snap)
        return snap

    def test_w1_backfilled_older_bar_does_not_confirm_the_touch(self) -> None:
        a = self._touched()
        snap = self._later(a, 3, (99, 101.2, 99, 100.8, 300))
        self.assertEqual(snap["completed_regular_bar_extremes"][-1][0], "10:55")
        self.assertEqual(_third._buys(a.events), [])
        self.assertIn("breakout_touch_pending", a.watch(), "touched bar not closed yet: keep waiting")
        # 11:05 触价那根实际收在 99.50：报突破失败
        self._later(a, 5, (99, 101.2, 98.9, 99.5, 400))
        ev = a.event("breakout_failed")
        self.assertEqual((ev["details"]["touch_bar_close"], ev["details"]["touch_bar_evidence"]), (99.5, "bar_rows"))
        self.assertEqual(_third._buys(a.events), [])

    def test_w1_touch_bar_closing_above_still_confirms(self) -> None:
        a = self._touched()
        self._later(a, 5, (99, 101.2, 99, 100.8, 300))
        ev = a.event("breakout_confirm")
        self.assertEqual(ev["buttons_mode"], "entry_buy")
        self.assertEqual((ev["details"]["touch_bar_close"], ev["details"]["touch_bar_verified"]), (100.8, True))

    def test_w1_rows_past_the_touch_without_it_stay_unverified(self) -> None:
        a = self._touched()
        rows = _BASIC + [(99, 101, 99, 101, 200), (99, 102, 99, 101, 200)]
        snap = _third._snap_from_bars(rows, _TIMES + [_T + timedelta(minutes=5)], _T + timedelta(minutes=10))
        a.run(snap.pop("regular_price"), 10, **snap)
        ev = a.event("breakout_failed")
        self.assertFalse(ev["details"]["touch_bar_verified"])
        self.assertEqual(_third._buys(a.events), [])

    def test_w1_attribution_rules(self) -> None:
        attr = S._attribute_touch_close
        base = dict(touch_bar="11:00", touch_bars=17, trigger=100.0, last_time_et="11:00", tail_partial=True,
                    completed_bars=18, last_comp_close=101.0, waited_s=120)
        self.assertEqual(attr(bar_rows=[["10:55", 99, 101, 101]], **base)["state"], "pending")
        self.assertEqual(attr(bar_rows=[["11:00", 99, 101, 100.8]], **base)["close"], 100.8)
        self.assertEqual(attr(bar_rows=[["11:05", 99, 102, 101]], **base)["state"], "later")
        # 无逐根数据：按最后一根已收线的开始时刻（第四轮）
        self.assertEqual(attr(bar_rows=None, **dict(base, last_time_et="11:05"))["state"], "match")
        self.assertEqual(attr(bar_rows=None, **base)["state"], "pending")


class ArchiveConsistencyTest(unittest.TestCase):
    _TS = ["11:05", "11:10", "11:15"]
    _PRICES = [(100, 101, 99, 101), (101, 104, 100, 103), (103, 103, 97, 98)]

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.addCleanup(self._tmp.cleanup)

    def _entry(self, bars):
        return bt.evaluate_entry(bars, alert_at=_T + timedelta(minutes=1), stop=98, target=104, trigger=100, cost=0)

    def test_w2_sparse_response_keeps_archived_bars(self) -> None:
        self.assertEqual(self._entry(_write_bars(self.root, self._TS[:2], self._PRICES[:2]))["net_return_pct"], 4.0)
        after = _write_bars(self.root, [self._TS[0], self._TS[2]], [self._PRICES[0], self._PRICES[2]])
        self.assertEqual([b.start.strftime("%H:%M") for b in after], self._TS)
        out = self._entry(after)
        self.assertEqual((out["status"], out["exit_reason"], out["net_return_pct"]), ("filled", "target", 4.0))

    def test_w2_explicit_revision_replaces_the_stored_bar(self) -> None:
        _write_bars(self.root, self._TS[:2], self._PRICES[:2])
        after = _write_bars(self.root, self._TS, [self._PRICES[0], (101, 102, 100, 101), self._PRICES[2]])
        out = self._entry(after)
        self.assertEqual((out["exit_reason"], out["net_return_pct"]), ("stop", -2.0))

    def test_w2_unfinished_bar_is_still_not_archived(self) -> None:
        from src.core.us_intraday_metrics import _archive_intraday_bars

        df = pd.DataFrame([dict(Open=100, High=101, Low=99, Close=100, Volume=1)] * 2,
                          index=pd.DatetimeIndex([_DAY + " 11:05", _DAY + " 11:10"], tz=_T.tzinfo))
        with patch.dict(os.environ, {"INTRADAY_BAR_ARCHIVE_DIR": self.root}):
            _archive_intraday_bars("NVDA", df, source="yfinance", now_et=_T.replace(minute=12))
        self.assertEqual([b.start.strftime("%H:%M") for b in bt.load_bars(self.root, _T.date(), "NVDA")], ["11:05"])

    def test_w3_duplicate_rows_in_one_response_keep_the_last_like_the_live_parser(self) -> None:
        candles = [(100, 105, 99, 103), (100, 101, 97, 98)]
        raw = pd.DataFrame([(*c, 100) for c in candles], columns=["Open", "High", "Low", "Close", "Volume"],
                           index=pd.DatetimeIndex([_DAY + " 11:05"] * 2, tz=_T.tzinfo))
        live = analyze_us_intraday_bars(raw, prev_regular_close=99, now_et=_T + timedelta(minutes=10))
        self.assertEqual(live["completed_regular_bar_extremes"], [["11:05", 97.0, 101.0, 98.0]])
        bars = _write_bars(self.root, ["11:05", "11:05"], candles)
        self.assertEqual([(b.high, b.low, b.close) for b in bars], [(101.0, 97.0, 98.0)])
        self.assertEqual(self._entry(bars)["net_return_pct"], -2.0)

    def _legacy_csv(self, source, rows):
        day_dir = Path(self.root) / _DAY
        day_dir.mkdir(parents=True, exist_ok=True)
        with open(day_dir / f"NVDA.{source}.csv", "w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(["ts_et", "open", "high", "low", "close", "volume"])
            for ts, (o, h, lo, c) in rows:
                writer.writerow([f"{_DAY} {ts}", o, h, lo, c, 100])

    def test_w3_old_archive_with_duplicates_is_read_with_the_same_rule(self) -> None:
        self._legacy_csv("yfinance", [("11:05", (100, 105, 99, 103)), ("11:05", (100, 101, 97, 98))])
        bars = bt.load_bars(self.root, date.fromisoformat(_DAY), "NVDA")
        self.assertEqual(len(bars), 1)
        self.assertEqual(self._entry(bars)["net_return_pct"], -2.0)

    def test_w3_source_is_chosen_by_distinct_times_and_never_mixed(self) -> None:
        # 一个源 3 行但只有 2 个时刻，另一个源 3 个不同时刻：选后者，且不与前者合并高低价
        self._legacy_csv("alpaca_iex", [("11:05", (100, 109, 90, 100)), ("11:05", (100, 101, 99, 100)),
                                        ("11:10", (100, 101, 99, 100))])
        self._legacy_csv("yfinance", [("11:05", (100, 101, 99, 100)), ("11:10", (100, 101, 99, 100)),
                                      ("11:15", (100, 101, 99, 100))])
        bars = bt.load_bars(self.root, date.fromisoformat(_DAY), "NVDA")
        self.assertEqual([b.start.strftime("%H:%M") for b in bars], self._TS)
        self.assertEqual(max(b.high for b in bars), 101.0)

    def test_entry_open_beyond_levels_is_counted_not_reclassified(self) -> None:
        results = []
        for opening in (100, 105, 97):
            out = bt.evaluate_entry([bt.Bar(_T + timedelta(minutes=5), opening, 106, 96, 100)],
                                    alert_at=_T + timedelta(minutes=1), stop=98, target=104, trigger=100, cost=0)
            self.assertEqual(out["exit_reason"], "ambiguous")
            results.append(dict(out, symbol="NVDA", kind="breakout_buy", role="executed", delivered=True, attempts=1,
                                confirmation="close"))
        self.assertEqual([bool(r.get("entry_open_beyond_levels")) for r in results], [False, True, True])
        stats = bt.summarize(results)["breakout_buy/close/executed"]
        self.assertEqual((stats["ambiguous"], stats["ambiguous_entry_open_beyond_levels"]), (3, 2))


class DedupeBlockedReentryTest(_fourth._Case):
    def _cycle(self, *, prior_breakout: bool, new_level=105):
        """Buy at 100 (after a breakout alert or not), stop out at 94, re-analyse to ``new_level``, quote 105.5."""
        a = self.lab(breakout_buy=100, breakout_stop=98, breakout_target=110)
        price = 100 if prior_breakout else 99
        a.run(price, 0, tail_bar_is_partial=False, last_completed_bar_close=price)
        self.assertEqual(_third._buys(a.events), ["breakout_buy"] if prior_breakout else [])
        pos = dict(status="long", has_position=True, action="buy", avg_cost=100, quantity=1, filled_quantity=1,
                   filled_price=100)
        a.tracker.list_positions.return_value = {"NVDA": pos}
        a.tracker.get_position.return_value = pos
        with patch.object(S, "get_config", return_value=self.cfg):
            a.sentinel.on_position_changed("NVDA", pos, trading_day=_DAY)
        a.run(94, 5, completed_regular_bars=19, last_completed_bar_close=94)
        flat = dict(status="flat", has_position=False, prev_avg_cost=100, filled_price=94, realized_pnl_pct=-6)
        a.tracker.list_positions.return_value = {}
        a.tracker.get_position.return_value = flat
        with patch.object(S, "get_config", return_value=self.cfg):
            a.sentinel.on_position_changed("NVDA", flat, trading_day=_DAY)
        self.assertTrue(self._reanalyse(a, new_level)["reentry_exception"])
        self.record.reset_mock()
        a.run(new_level + 0.5, 10, completed_regular_bars=20, last_completed_bar_close=new_level + 0.5,
              tail_bar_is_partial=False)
        ledger_rows = [e for call in self.record.call_args_list for e in call.args[0]]
        return a, ledger_rows

    def test_d1_blocked_reentry_is_recorded_once_and_not_pushed(self) -> None:
        a, rows = self._cycle(prior_breakout=True)
        self.assertEqual(_third._buys(a.events), [], "push frequency unchanged")
        cand = [e for e in rows if e.get("sub_kind") == "dedupe_blocked_reentry"]
        self.assertEqual(len(cand), 1)
        details = cand[0]["details"]
        self.assertTrue(cand[0]["record_only"])
        self.assertEqual((details["blocked_by"], details["breakout_trigger"]), ("daily_breakout_dedupe", 105.0))
        self.assertEqual((details["stopout_cost"], details["stopout_exit_price"]), (100.0, 94.0))
        self.assertTrue(details["original_breakout_event_id"])
        self.assertEqual(a.notifier.send.call_count, 2, "only the original breakout and the stop were sent")
        self.record.reset_mock()
        a.run(105.8, 15, completed_regular_bars=21, last_completed_bar_close=105.8, tail_bar_is_partial=False)
        again = [e for call in self.record.call_args_list for e in call.args[0]]
        self.assertFalse([e for e in again if e.get("sub_kind") == "dedupe_blocked_reentry"], "one sample per plan")
        group = [k for k in bt.summarize([_outcome(cand[0], self.root)]) if not k.startswith("_")]
        self.assertEqual(group, ["breakout_buy/close/reentry/dedupe_blocked/candidate"])

    def test_d1_without_a_prior_breakout_the_reentry_alert_is_sent(self) -> None:
        a, rows = self._cycle(prior_breakout=False)
        self.assertEqual(_third._buys(a.events), ["breakout_buy"])
        self.assertFalse([e for e in rows if e.get("sub_kind") == "dedupe_blocked_reentry"])

    def test_d1_no_candidate_without_a_stop_out(self) -> None:
        a = self.lab(breakout_buy=100, breakout_stop=98, breakout_target=110)
        a.run(100, 0, tail_bar_is_partial=False, last_completed_bar_close=100)
        self.record.reset_mock()
        a.run(100.5, 5, completed_regular_bars=19, last_completed_bar_close=100.5, tail_bar_is_partial=False)
        rows = [e for call in self.record.call_args_list for e in call.args[0]]
        self.assertFalse([e for e in rows if e.get("sub_kind") == "dedupe_blocked_reentry"])


if __name__ == "__main__":
    unittest.main()
