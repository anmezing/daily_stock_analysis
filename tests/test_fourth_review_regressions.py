# -*- coding: utf-8 -*-
"""Asserting regressions for the 2026-12-29 fourth independent review (V1–V4, O1, O2).

Each failing case is paired with the neighbouring case that must keep working
(no-delay timing, send-latency semantics, normal close confirmation, a breakout
that was really sent is not resent, an explicit ``--archive-dir``). Synthetic
inputs only. The reviewer's original output is in
``.claude/reviews/2026-12-29-fourth-check-output.txt``.
"""

import json
import os
import subprocess
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from tests.litellm_stub import ensure_litellm_stub

ensure_litellm_stub()

from src.services import intraday_signal_backtest as bt  # noqa: E402
from src.services import intraday_sentinel_service as S  # noqa: E402
from src.services import signal_ledger_service as ledger  # noqa: E402
from tests import test_third_review_regressions as _third  # noqa: E402
from tests.test_accuracy_stage1_regressions import _DAY, _T  # noqa: E402
from tests.test_second_review_regressions import _outcome, _write_bars  # noqa: E402

_ROOT = Path(__file__).resolve().parents[1]


def _quote(**overrides):
    snap = dict(status="ok", session_date=_DAY, has_regular=True, regular_price=102, regular_high=102,
                regular_last_time_et="11:00", minutes_since_open=95, completed_regular_bars=19, intraday_rvol=2,
                last_bar_is_green=True, above_intraday_vwap=True, intraday_vwap=101, tail_bar_is_partial=False,
                last_completed_bar_close=102)
    snap.update(overrides)
    return snap


class _Case(_third._Helpers):
    _reanalyse = _third.EntryAlertTest._reanalyse

    def _round(self, a, *, macro_delay=0.0, quote=None):
        """One sweep at 11:04:58 whose macro request takes ``macro_delay`` seconds; returns the record-only candidate."""
        now = _T.replace(minute=4, second=58)
        clock = [now.timestamp()]

        def macro():
            clock[0] += macro_delay
            return {}

        a.fetcher.get_us_macro_and_index_context.side_effect = macro
        a.fetcher.get_us_extended_session.return_value = quote or _quote()
        self.record.reset_mock()
        with patch.object(S, "get_config", return_value=self.cfg), \
             patch.object(S.time, "time", side_effect=lambda: clock[0]):
            a.sentinel.check_once(now_et=now)
        return next(e for call in self.record.call_args_list for e in call.args[0] if e.get("record_only"))


class TimingTest(_Case):
    _BARS = (["11:05", "11:10"], [(102, 104, 101, 103), (103, 103, 97, 98)])

    def test_v1_time_spent_before_the_groups_counts(self) -> None:
        a = self.lab(breakout_stop=98, breakout_target=104)
        ev = self._round(a, macro_delay=12)
        self.assertEqual(ev["ledger_triggered_at"].strftime("%H:%M:%S"), "11:05:10")
        self.assertEqual(ev["details"]["timing_clock"], "round_call")
        _write_bars(self.root, *self._BARS)
        out = _outcome(ev, self.root)
        self.assertEqual((out["entry_time"], out["exit_reason"], out["net_return_pct"]), ("11:10", "stop", -4.854))
        self.assertEqual((out["timing_basis"], out["timing_uncertain"]), ("decision", False))

    def test_v1_without_delay_the_stamp_is_the_round_time(self) -> None:
        a = self.lab(breakout_stop=98, breakout_target=104)
        ev = self._round(a, quote=_quote(tail_bar_is_partial=True, regular_last_time_et="11:05",
                                         last_completed_bar_close=99))
        self.assertEqual(ev["ledger_triggered_at"].strftime("%H:%M:%S"), "11:04:58")
        self.assertEqual(ev["details"]["round_started_et"], "2025-03-04T11:04:58-05:00")

    def test_v1_completed_quote_bar_bounds_rows_with_an_early_stamp(self) -> None:
        a = self.lab(breakout_stop=98, breakout_target=104)
        ev = self._round(a, macro_delay=12)
        # 第三轮写下的记录：有判断时刻标记，但计时起点不含轮次前段耗时
        ev["ledger_triggered_at"] = _T.replace(minute=4, second=58)
        ev["details"].pop("timing_clock")
        _write_bars(self.root, *self._BARS)
        out = _outcome(ev, self.root)
        # 11:00 那根已收线（tail_bar_is_partial=False）：收盘 11:05:00 才存在，判断最早 11:05:01
        self.assertEqual(out["entry_time"], "11:10")
        self.assertEqual((out["timing_basis"], out["timing_uncertain"]), ("decision_partial_clock+quote_bound", True))

    def test_v1_dispatch_latency_is_measured_from_the_full_clock(self) -> None:
        a = self.lab(breakout_stop=98, breakout_target=108)
        a.run(101, 1, regular_last_time_et="11:00")
        ev = dict(a.event("breakout_buy"), dispatched_at_ts=(_T + timedelta(minutes=1, seconds=30)).timestamp())
        row = SimpleNamespace(**ledger.build_row(ev))
        details = json.loads(row.details_json)
        alert, basis, uncertain = bt._alert_timing(row, details)
        self.assertEqual((alert.strftime("%H:%M:%S"), basis, uncertain), ("11:01:30", "dispatch", False))

    def test_o1_summary_keeps_all_rows_and_adds_the_timing_verified_sample(self) -> None:
        base = dict(symbol="NVDA", delivered=False, attempts=1, status="hypothetical", kind="breakout_buy",
                    confirmation="close", role="candidate")
        rows = [dict(base, net_return_pct=1.961, timing_uncertain=True),
                dict(base, net_return_pct=-4.854, timing_uncertain=False)]
        stats = bt.summarize(rows)["breakout_buy/close/candidate"]
        self.assertEqual((stats["events"], stats["win_rate_pct"], stats["timing_uncertain"]), (2, 50.0, 1))
        self.assertEqual(stats["timing_uncertain_excluded"], 1)
        self.assertEqual((stats["timing_verified"]["events"], stats["timing_verified"]["avg_net_return_pct"]), (1, -4.854))


class TouchAttributionTest(_Case):
    def _confirm_round(self, **snap):
        a = self._guarded_watch()
        _third._touch(a)
        a.run(101, snap.pop("minute"), completed_regular_bars=19, last_completed_bar_close=101, **snap)
        return a

    def test_v2_one_more_bar_with_the_wrong_start_time_is_unverified(self) -> None:
        a = self._confirm_round(minute=10, regular_last_time_et="11:05", tail_bar_is_partial=False)
        self.assertEqual(_third._buys(a.events), [])
        ev = a.event("breakout_failed")
        self.assertEqual((ev["details"]["touch_bar_verified"], ev["details"]["touch_bar_evidence"]), (False, "bar_time"))
        self.assertIsNone(ev["details"]["touch_bar_close"])

    def test_v2_completed_touch_bar_still_confirms(self) -> None:
        a = self._confirm_round(minute=5, regular_last_time_et="11:00", tail_bar_is_partial=False)
        ev = a.event("breakout_confirm")
        self.assertEqual(ev["buttons_mode"], "entry_buy")
        self.assertEqual((ev["details"]["touch_bar_close"], ev["details"]["touch_bar_evidence"]), (101.0, "bar_time"))

    def test_v2_partial_tail_means_the_previous_bar_completed(self) -> None:
        a = self._confirm_round(minute=6, regular_last_time_et="11:05", tail_bar_is_partial=True)
        self.assertEqual(a.event("breakout_confirm")["buttons_mode"], "entry_buy")

    def test_v2_touch_bar_still_forming_waits(self) -> None:
        a = self._guarded_watch()
        _third._touch(a)
        a.run(101, 3, completed_regular_bars=19, last_completed_bar_close=99, regular_last_time_et="11:00",
              tail_bar_is_partial=True)
        self.assertEqual([e["kind"] for e in a.events if e["kind"].startswith("breakout_")], [])
        self.assertIn("breakout_touch_pending", a.watch())

    def test_v2_without_time_evidence_one_more_bar_is_accepted_by_count(self) -> None:
        a = self.lab(breakout_stop=98, breakout_target=108)
        _third._touch(a)
        a.run(101, 5, completed_regular_bars=19, last_completed_bar_close=100.8)
        ev = a.event("breakout_confirm")
        self.assertEqual(ev["details"]["touch_bar_evidence"], "bar_count")

    def test_o2_missing_touch_close_and_failed_touch_are_separate_groups(self) -> None:
        base = dict(symbol="NVDA", delivered=True, attempts=1, status="hypothetical", net_return_pct=1.0,
                    kind="breakout_failed", role="observe", re_breakout=True)
        summary = bt.summarize([dict(base, touch_bar_verified=False), dict(base, touch_bar_verified=True)])
        self.assertEqual(summary["breakout_failed/re_breakout_unverified_touch/observe"]["events"], 1)
        self.assertEqual(summary["breakout_failed/re_breakout/observe"]["events"], 1)


class ReentryDedupeTest(_Case):
    def _stopped_out_at(self, level):
        a = self._stop_out_then_flat(breakout_buy=level, breakout_stop=level - 2, breakout_target=112, take_profit_1=112)
        with patch.object(S, "get_config", return_value=self.cfg):
            a.sentinel.on_position_changed(
                "NVDA", dict(status="flat", has_position=False, prev_avg_cost=100, filled_price=94, realized_pnl_pct=-6),
                trading_day=_DAY,
            )
        a.run(97, 5, completed_regular_bars=19, last_completed_bar_close=97)
        return a

    def test_v3_ban_is_not_written_into_the_sent_dedupe(self) -> None:
        a = self._stopped_out_at(100)
        self.assertFalse(a.watch()["reentry_exception"])
        self.assertNotIn("NVDA:breakout_buy", a.sentinel._load_state(_DAY)["alerts_sent"])
        a.run(100.5, 8, completed_regular_bars=20, last_completed_bar_close=100.5)
        self.assertEqual(_third._buys(a.events), [], "the ban itself still blocks the low level")

    def test_v3_raised_level_after_reanalysis_is_not_swallowed(self) -> None:
        a = self._stopped_out_at(100)
        self.assertTrue(self._reanalyse(a, 105)["reentry_exception"])
        a.run(105.5, 10, completed_regular_bars=20, last_completed_bar_close=105.5)
        self.assertEqual(_third._buys(a.events), ["breakout_buy"])

    def test_v3_lowered_level_after_reanalysis_is_blocked(self) -> None:
        a = self._stopped_out_at(104)
        self.assertFalse(self._reanalyse(a, 100)["reentry_exception"])
        a.run(100.5, 10, completed_regular_bars=20, last_completed_bar_close=100.5)
        self.assertEqual(_third._buys(a.events), [])

    def test_v3_a_breakout_really_sent_is_not_resent(self) -> None:
        a = self._stopped_out_at(100)
        self._reanalyse(a, 105)
        a.run(105.5, 10, completed_regular_bars=20, last_completed_bar_close=105.5)
        self.assertEqual(_third._buys(a.events), ["breakout_buy"])
        a.run(106, 15, completed_regular_bars=21, last_completed_bar_close=106)
        self.assertEqual(_third._buys(a.events), [])


class ArchiveCliTest(_Case):
    def _cli(self, ev, extra):
        from sqlalchemy import create_engine

        from src.storage import SentinelAlertLog

        work = Path(self.root)
        url = "sqlite:///" + (work / "cli.db").as_posix()
        engine = create_engine(url)
        SentinelAlertLog.__table__.create(engine, checkfirst=True)
        with engine.begin() as conn:
            conn.execute(SentinelAlertLog.__table__.insert().values(**ledger.build_row(ev)))
        engine.dispose()
        (work / "only.env").write_text("INTRADAY_BAR_ARCHIVE_DIR=bars\n", encoding="utf-8")
        (work / "sitecustomize.py").write_text(
            "import socket\ndef _off(*a, **k):\n    raise OSError('offline')\n"
            "socket.socket.connect = socket.getaddrinfo = _off\n", encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k != "INTRADAY_BAR_ARCHIVE_DIR"}
        env.update(DATABASE_URL=url, ENV_FILE=str(work / "only.env"),
                   PYTHONPATH=os.pathsep.join([str(work), str(_ROOT)]))
        res = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-m", "src.services.intraday_signal_backtest",
             "--since", _DAY, "--until", _DAY, "--format", "json", *extra],
            capture_output=True, env=env, cwd=work, encoding="utf-8", timeout=120,
        )
        self.assertEqual(res.returncode, 0, res.stderr[-2000:])
        return json.loads(res.stdout)["events"][0]["status"]

    def test_v4_archive_dir_from_env_file_and_explicit_option_agree(self) -> None:
        a = self.lab(breakout_stop=98, breakout_target=104)
        ev = self._round(a, macro_delay=12)
        _write_bars(str(Path(self.root) / "bars"), ["11:05", "11:10"], [(102, 104, 101, 103), (103, 103, 97, 98)])
        self.assertEqual(self._cli(ev, []), "hypothetical")
        self.assertEqual(self._cli(ev, ["--archive-dir", "bars"]), "hypothetical")
        self.assertEqual(self._cli(ev, ["--archive-dir", "missing"]), "data_insufficient", "explicit option wins")


if __name__ == "__main__":
    unittest.main()
