# -*- coding: utf-8 -*-
"""Asserting regressions for the 2026-12-29 seventh independent review (Y1–Y3).

Y1: re-syncing one clear (button retry after a failed position re-read) only adds
missing evidence; it never re-times the stop-out, drops the cost or picks up a later
alert. Y3: a second clear after a real re-open is its own record; an unknown fill
price stays unknown. Y2: candidates written under earlier rules stay out of the main
group and are counted. Neighbouring cases kept: no retry, a legitimate high re-entry,
the first candidate after a delivered alert. Synthetic inputs only; the reviewer's
original output is in ``.claude/reviews/2026-12-29-seventh-check-output.txt``.
"""

import json
import os
import sys
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from tests.litellm_stub import ensure_litellm_stub

ensure_litellm_stub()

from bot.platforms.telegram_poller import TelegramBotPoller  # noqa: E402
from src.services import intraday_signal_backtest as bt  # noqa: E402
from src.services import intraday_sentinel_service as S  # noqa: E402
from tests import test_fourth_review_regressions as _fourth  # noqa: E402
from tests import test_sixth_review_regressions as _sixth  # noqa: E402
from tests import test_third_review_regressions as _third  # noqa: E402
from tests.test_accuracy_stage1_regressions import _DAY, _T  # noqa: E402
from tests.test_second_review_regressions import _outcome, _write_bars  # noqa: E402

_FLAT_READ = dict(has_position=False, status="flat", symbol="NVDA", quantity=0, avg_cost=None)
_MAIN = "breakout_buy/close/reentry/dedupe_blocked/candidate"


def _clock(minute):
    return patch.object(S.time, "time", return_value=(_T + timedelta(minutes=minute)).timestamp())


class _Base(_fourth._Case):
    """Borrows the sixth-round cycle helpers only (no test methods are inherited, nothing is collected twice)."""

    _ledger = _sixth.ReentrySampleTest._ledger
    _cycle = _sixth.ReentrySampleTest._cycle
    _poll = _sixth.ReentrySampleTest._poll

    def _clear_with_failed_reread(self, level):
        """Held at 100, hard stop at 94; the clear is recorded but the position cannot be re-read."""
        a = self.lab(held=True, breakout_buy=level, breakout_stop=level - 2, breakout_target=level + 10)
        a.run(94, 0, tail_bar_is_partial=False, last_completed_bar_close=94)
        eid = a.event("hard_stop")["event_id"]
        bot = TelegramBotPoller(config=self.cfg, position_tracker=a.tracker, sentinel=a.sentinel)
        a.tracker.clear_position.return_value = dict(
            ok=True, action="clear", symbol="NVDA", prev_avg_cost=100, filled_price=94, filled_quantity=1,
            realized_pnl_pct=-6, position_refresh_failed=True, estimated_quantity=0)
        with patch.object(S, "get_config", return_value=self.cfg), \
             patch.object(S, "get_market_today", return_value=_T.date()), _clock(1):
            self.assertEqual(a.sentinel.claim_event_action(eid, "clear", "NVDA")[0], "ok")
            self.assertIn("待刷新", bot._execute_clear("NVDA", price=94, event_id=eid)[0])
        a.tracker.list_positions.return_value = {}
        a.tracker.get_position.return_value = _FLAT_READ
        return a, bot, eid

    def _repress(self, a, bot, eid, minute):
        with patch.object(S, "get_config", return_value=self.cfg), \
             patch.object(S, "get_market_today", return_value=_T.date()), _clock(minute):
            status, plan = a.sentinel.claim_event_action(eid, "clear", "NVDA")
            self.assertEqual(status, "duplicate")
            self.assertIn("已补做", bot._duplicate_reply(eid, "clear", "NVDA", plan))


class ClearResyncTest(_Base):
    def test_y1_sentinel_first_then_button_retry_keeps_the_stop_record(self) -> None:
        a, bot, eid = self._clear_with_failed_reread(100)
        a.run(97, 5, completed_regular_bars=19, last_completed_bar_close=97, tail_bar_is_partial=False)
        before = dict(a.watch()["stopout_ref"])
        self._repress(a, bot, eid, 6)
        after = a.watch()["stopout_ref"]
        self.assertEqual((after["cost"], after["at"], after["breakout_mark_at_stop"]),
                         (100.0, before["at"], before["breakout_mark_at_stop"]))
        self.assertEqual(after["exit_price"], 94.0, "the recorded fill price is added, nothing else changes")
        self.assertEqual(a.tracker.clear_position.call_count, 1)
        with _clock(7):
            self.assertFalse(self._reanalyse(a, 100)["reentry_exception"])
        self._poll(a, 10, 100.5)
        self.assertEqual(_third._buys(a.events), [], "the low re-entry stays blocked")

    def test_y1_button_retry_before_the_sentinel_poll(self) -> None:
        a, bot, eid = self._clear_with_failed_reread(100)
        self._repress(a, bot, eid, 2)
        ref = a.watch()["stopout_ref"]
        self.assertEqual((ref["cost"], ref["exit_price"]), (100.0, 94.0))
        a.run(97, 5, completed_regular_bars=19, last_completed_bar_close=97, tail_bar_is_partial=False)
        self.assertEqual(a.watch()["stopout_ref"]["at"], ref["at"], "the later poll does not re-time it")

    def test_y1_high_re_entry_is_still_allowed_after_a_retry(self) -> None:
        a, bot, eid = self._clear_with_failed_reread(105)
        a.run(97, 5, completed_regular_bars=19, last_completed_bar_close=97, tail_bar_is_partial=False)
        self._repress(a, bot, eid, 6)
        with _clock(7):
            self.assertTrue(self._reanalyse(a, 105)["reentry_exception"])
        self._poll(a, 10, 105.5)
        self.assertEqual(_third._buys(a.events), ["breakout_buy"])

    def test_y1_late_retry_does_not_turn_a_sent_alert_into_a_missed_one(self) -> None:
        a, bot, eid = self._clear_with_failed_reread(100)
        a.run(97, 5, completed_regular_bars=19, last_completed_bar_close=97, tail_bar_is_partial=False)
        with _clock(7):
            self._reanalyse(a, 105)
        self._poll(a, 10, 105.5)
        self.assertEqual(_third._buys(a.events), ["breakout_buy"])
        self._repress(a, bot, eid, 11)
        late = self._poll(a, 15, 105.8, completed_regular_bars=21, regular_last_time_et="11:10")
        self.assertEqual(_sixth._candidates(late), [])

    def test_y1_without_retry_the_record_is_unchanged(self) -> None:
        a, _, _ = self._clear_with_failed_reread(100)
        a.run(97, 5, completed_regular_bars=19, last_completed_bar_close=97, tail_bar_is_partial=False)
        ref = a.watch()["stopout_ref"]
        self.assertEqual((ref["cost"], ref["exit_price"]), (100.0, None))


class SecondStopOutTest(_Base):
    def _reopen_and_stop(self, *, callback: bool):
        with _clock(6):
            a, _ = self._cycle(prior_breakout=False)
        self._poll(a, 10, 105.5)
        orig = a.event("breakout_buy")["event_id"]
        status, plan = a.sentinel.claim_event_action(orig, "buy", "NVDA", trading_day=_DAY)
        self.assertEqual(status, "ok")
        pos = dict(_sixth._POS, avg_cost=105.5, filled_price=105.5)
        a.tracker.list_positions.return_value = {"NVDA": pos}
        a.tracker.get_position.return_value = pos
        with patch.object(S, "get_config", return_value=self.cfg), _clock(11):
            a.sentinel.on_position_changed("NVDA", pos, trading_day=_DAY, event_plan=dict(plan, event_id=orig))
        kinds = a.run(99, 15, completed_regular_bars=21, regular_last_time_et="11:10",
                      last_completed_bar_close=99, tail_bar_is_partial=False)
        self.assertIn("hard_stop", kinds)
        a.tracker.list_positions.return_value = {}
        a.tracker.get_position.return_value = _FLAT_READ
        if callback:
            with patch.object(S, "get_config", return_value=self.cfg), _clock(16):
                a.sentinel.on_position_changed(
                    "NVDA", dict(_sixth._FLAT, prev_avg_cost=105.5, filled_price=99, realized_pnl_pct=-6.16),
                    trading_day=_DAY)
        a.run(100, 20, completed_regular_bars=22, regular_last_time_et="11:15", last_completed_bar_close=100,
              tail_bar_is_partial=False)
        return a, orig

    def test_y3_second_clear_from_a_poll_is_its_own_record(self) -> None:
        a, orig = self._reopen_and_stop(callback=False)
        ref = a.watch()["stopout_ref"]
        self.assertEqual(ref["cost"], 105.5)
        self.assertIsNone(ref["exit_price"], "unknown fill stays unknown, never the first exit's 94")
        self.assertGreaterEqual(ref["at"], (_T + timedelta(minutes=15)).timestamp())
        self.assertEqual(ref["prior_breakout"]["event_id"], orig)

    def test_y3_second_clear_from_the_fill_callback(self) -> None:
        a, orig = self._reopen_and_stop(callback=True)
        ref = a.watch()["stopout_ref"]
        self.assertEqual((ref["cost"], ref["exit_price"]), (105.5, 99.0))
        self.assertEqual(ref["prior_breakout"]["event_id"], orig)

    def test_y3_reopen_at_the_same_cost_is_still_a_new_record(self) -> None:
        with _clock(6):
            a, _ = self._cycle(prior_breakout=False)
        first_at = a.watch()["stopout_ref"]["at"]
        pos = dict(_sixth._POS)
        a.tracker.list_positions.return_value = {"NVDA": pos}
        a.tracker.get_position.return_value = pos
        with patch.object(S, "get_config", return_value=self.cfg), _clock(11):
            a.sentinel.on_position_changed("NVDA", pos, trading_day=_DAY)
        kinds = a.run(94, 15, completed_regular_bars=21, regular_last_time_et="11:10",
                      last_completed_bar_close=94, tail_bar_is_partial=False)
        self.assertIn("hard_stop", kinds)
        a.tracker.list_positions.return_value = {}
        a.tracker.get_position.return_value = _FLAT_READ
        a.run(95, 20, completed_regular_bars=22, regular_last_time_et="11:15", last_completed_bar_close=95,
              tail_bar_is_partial=False)
        ref = a.watch()["stopout_ref"]
        self.assertGreater(ref["at"], first_at, "a holding period that ended later is recorded on its own")
        self.assertIsNone(ref["exit_price"])


class LegacyCandidateTest(_Base):
    def _legacy_row(self, **detail_overrides):
        details = {"regular_last_time_et": "11:10", "timing_basis": "decision", "timing_clock": "round_call",
                   "tail_bar_is_partial": False, "record_only": True, "reward_risk": 4.0, "shown_stop": 103.0,
                   "shown_target": 117.0, "actionable": False, "breakout_trigger": 105.0, "confirmation": "close",
                   "reentry_after_stopout": True, "blocked_by": "daily_breakout_dedupe",
                   "original_breakout_event_id": "3b0ed3a6", "original_breakout_sent_ts": 1741104600.0,
                   "stopout_cost": 100.0, "stopout_exit_price": 94.0}
        details.update(detail_overrides)
        return SimpleNamespace(
            triggered_at_utc=datetime(2025, 3, 4, 16, 15), trading_day=_DAY, symbol="NVDA", kind="breakout_buy",
            sub_kind="dedupe_blocked_reentry", price=105.8, message="", details_json=json.dumps(details),
            buttons_mode="none", sent_with_keyboard=None, sent_broadcast=None, event_id="d476b03a", attempt=1,
            record_only=True, id=1)

    def test_y2_rows_from_earlier_rules_are_excluded_and_counted(self) -> None:
        _write_bars(self.root, ["11:15", "11:20"], [(105.5, 106, 102, 103), (104, 118, 104, 117)])
        with _clock(6):
            a, _ = self._cycle(prior_breakout=True)
        fresh = _outcome(_sixth._candidates(self._poll(a, 10, 105.5))[0], self.root)
        legacy = bt.backtest_events(bt.collect_events([self._legacy_row()]), archive_dir=self.root, cost=0)
        summary = bt.summarize([fresh, *legacy])
        self.assertEqual(summary[_MAIN]["timing_verified"]["avg_net_return_pct"], -2.37)
        self.assertEqual(summary[_MAIN]["events"], 1)
        self.assertEqual(summary["breakout_buy/close/reentry/dedupe_blocked_legacy/candidate"]["events"], 1)
        self.assertEqual(summary["_reentry_candidates"], {"main": 1, "undelivered": 0, "legacy_excluded": 1})

    def test_y2_current_rule_without_a_receipt_is_not_main(self) -> None:
        row = self._legacy_row(candidate_rule=bt.REENTRY_CANDIDATE_RULE, stopout_at_ts=1.0,
                               original_breakout_mark_ts=1.0, original_breakout_event_id=None)
        self.assertEqual(bt._reentry_blocked_by(row.sub_kind, json.loads(row.details_json)),
                         "daily_breakout_dedupe_legacy")
        ok = dict(json.loads(row.details_json), original_breakout_event_id="e1")
        self.assertEqual(bt._reentry_blocked_by(row.sub_kind, ok), "daily_breakout_dedupe")

    def test_y2_sentinel_and_backtest_share_the_rule_version(self) -> None:
        self.assertEqual(S._REENTRY_CANDIDATE_RULE, bt.REENTRY_CANDIDATE_RULE)


if __name__ == "__main__":
    unittest.main()
