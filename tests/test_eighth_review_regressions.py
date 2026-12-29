# -*- coding: utf-8 -*-
"""Asserting regressions for the 2026-12-29 eighth independent review (Z1–Z4).

Real temporary SQLite, the project's position service and replay, the sentinel, the
callback data the alerts carry and the Telegram handlers; quotes and notifications are
stubs. Every failing case is paired with the case that must keep working: same-close
re-sync, a normal clear, the current holding's buttons, a holding never seen flat,
same-holding risk dedupe and a partial sell that keeps the protection line.
The reviewer's original output is in ``.claude/reviews/2026-12-29-eighth-check-output.txt``.
"""

import os
import sys
import unittest
from datetime import timedelta
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from tests.litellm_stub import ensure_litellm_stub

ensure_litellm_stub()

from bot.platforms.telegram_poller import TelegramBotPoller  # noqa: E402
from src.services import intraday_sentinel_service as S  # noqa: E402
from src.services import position_tracker_service as pt  # noqa: E402
from tests import test_third_review_regressions as _third  # noqa: E402
from tests.test_accuracy_stage1_regressions import _T  # noqa: E402


def _clock(minute):
    return patch.object(S.time, "time", return_value=(_T + timedelta(minutes=minute)).timestamp())


def _button(event, action):
    return next(b["callback_data"] for row in event["inline_keyboard"] for b in row
                if b["callback_data"].startswith(f"pos:{action}:"))


class _Ledger(_third._Helpers):
    """One SQLite account, the real tracker, a sentinel wired to it and the Telegram handler."""

    _db = _third.PositionLifecycleTest._db
    _reanalyse = _third.EntryAlertTest._reanalyse

    def tearDown(self) -> None:
        from src.storage import DatabaseManager

        for p in getattr(self, "_patches", []):
            p.stop()
        DatabaseManager.reset_instance()
        super().tearDown()

    def setUp(self) -> None:
        super().setUp()
        from src.storage import DatabaseManager

        db, self.ps, self.tr = self._db("ledger.db")
        self._patches = [
            patch.object(DatabaseManager, "get_instance", return_value=db),
            patch.object(S, "get_market_today", return_value=_T.date()),
            patch.object(pt, "get_market_today", return_value=_T.date()),
            patch.object(S, "get_config", return_value=self.cfg),
        ]
        for p in self._patches:
            p.start()
        self.acc = self.ps.create_account(name="test", broker=None, market="us", base_currency="USD")
        self.trade("buy", 100, 2)
        self.a = self.lab(held=True, breakout_buy=100, breakout_stop=98, breakout_target=112)
        self.a.tracker.get_position.side_effect = self.tr.get_position
        self.a.tracker.list_positions.side_effect = self.tr.list_positions
        self.bot = TelegramBotPoller(config=self.cfg, position_tracker=self.tr, sentinel=self.a.sentinel)
        self.first_epoch = self.tr.get_position("NVDA")["position_epoch"]
        self.assertIn("hard_stop", self.sweep(94, 0))
        self.first_alert = self.a.event("hard_stop")

    def trade(self, side, price, qty, account=None):
        self.ps.record_trade(account_id=(account or self.acc)["id"], symbol="NVDA", side=side, price=price,
                             quantity=qty, trade_date=_T.date())

    def sweep(self, price, minute):
        return self.a.run(price, minute, completed_regular_bars=18 + minute // 5, last_completed_bar_close=price,
                          tail_bar_is_partial=False)

    def press(self, data, minute):
        with _clock(minute):
            return self.bot.handle_callback("local", data)[0]

    def qty(self):
        return self.tr.get_position("NVDA")["quantity"]

    def ref(self):
        return self.a.watch().get("stopout_ref") or {}

    def press_with_failed_reread(self, data, minute):
        original = self.tr.get_position

        def reread(*args, **kwargs):
            if "current_price" in kwargs:
                raise OSError("read after commit")
            return original(*args, **kwargs)

        with patch.object(self.tr, "get_position", side_effect=reread):
            msg = self.press(data, minute)
        self.assertIn("待刷新", msg)
        return msg


class NewHoldingStopTest(_Ledger):
    def _reopen(self, *, flat_seen):
        self.trade("sell", 94, 2)
        if flat_seen:
            self.sweep(97, 5)
        self.trade("buy", 100, 2)
        self.sweep(100, 10)
        self.assertNotEqual(self.tr.get_position("NVDA")["position_epoch"], self.first_epoch)

    def test_z4_new_holding_stop_fires_when_the_flat_was_polled(self) -> None:
        self._reopen(flat_seen=True)
        self.assertEqual(self.a.watch()["hard_stop"], 96.25)
        self.assertIn("hard_stop", self.sweep(93, 15))

    def test_z4_new_holding_stop_fires_when_the_flat_was_not_polled(self) -> None:
        self._reopen(flat_seen=False)
        self.assertEqual(self.a.watch()["hard_stop"], 96.25)
        self.assertIn("hard_stop", self.sweep(93, 15))

    def test_z4_same_holding_stop_is_sent_once(self) -> None:
        self._reopen(flat_seen=True)
        self.assertIn("hard_stop", self.sweep(93, 15))
        self.assertNotIn("hard_stop", self.sweep(92.5, 20))

    def test_z4_partial_sell_keeps_the_period_and_the_dedupe(self) -> None:
        self.trade("sell", 94, 1)
        self.sweep(95, 5)
        self.assertEqual(self.tr.get_position("NVDA")["position_epoch"], self.first_epoch)
        self.assertNotIn("hard_stop", self.sweep(93, 10), "same holding: no second stop alert")
        self.assertEqual(self.a.watch()["hard_stop"], 95.0, "protection line is not reset by a partial sell")


class OldButtonTest(_Ledger):
    def _new_holding(self):
        self.trade("sell", 94, 2)
        self.sweep(97, 5)
        self.trade("buy", 105.5, 2)
        self.sweep(105.5, 10)

    def test_z3_old_clear_button_does_not_sell_the_new_holding(self) -> None:
        self._new_holding()
        reply = self.press(_button(self.first_alert, "clear"), 11)
        self.assertEqual(self.qty(), 2.0)
        self.assertIn("上一笔", reply)
        self.assertIn("卖 NVDA 价格 股数", reply)

    def test_z3_old_half_button_does_not_sell_the_new_holding(self) -> None:
        self._new_holding()
        self.press(_button(self.first_alert, "half"), 11)
        self.assertEqual(self.qty(), 2.0)

    def test_z3_current_holding_buttons_still_work(self) -> None:
        self.assertIn("已记入", self.press(_button(self.first_alert, "half"), 1))
        self.assertEqual(self.qty(), 1.0)
        self.assertIn("已全部清仓", self.press(_button(self.first_alert, "clear"), 2))
        self.assertEqual(self.qty(), 0.0)

    def test_z3_new_holding_alert_buttons_work(self) -> None:
        self._new_holding()
        self.assertIn("hard_stop", self.sweep(96, 15))
        self.press(_button(self.a.event("hard_stop"), "clear"), 16)
        self.assertEqual(self.qty(), 0.0)

    def test_z3_cross_account_split_of_the_same_holding_still_works(self) -> None:
        # 另一个账户加仓：批次与提醒时的持仓重叠，仍是同一持仓周期，按钮照常按两个账户拆分
        second = self.ps.create_account(name="second", broker=None, market="us", base_currency="USD")
        self.trade("buy", 100, 8, account=second)
        self.sweep(93, 5)
        self.assertNotEqual(self.tr.get_position("NVDA")["position_epoch"], self.first_epoch)
        self.assertIn("已记入减仓", self.press(_button(self.first_alert, "half"), 6))
        self.assertEqual(self.qty(), 5.0)


class LateResyncTest(_Ledger):
    def test_z1_late_resync_of_an_old_clear_keeps_the_newer_stop(self) -> None:
        self.press_with_failed_reread(_button(self.first_alert, "clear"), 1)
        self.sweep(97, 5)
        with _clock(7):
            self.bot._execute_buy("NVDA", 105.5, quantity=2)
        self.sweep(105.5, 10)
        self.assertIn("hard_stop", self.sweep(96, 15))
        self.press(_button(self.a.event("hard_stop"), "clear"), 16)
        newer = dict(self.ref())
        self.assertEqual((newer["cost"], newer["exit_price"]), (105.5, 96.0))
        self.press(_button(self.first_alert, "clear"), 17)
        after = self.ref()
        self.assertEqual((after["cost"], after["exit_price"], after["at"]), (105.5, 96.0, newer["at"]))
        with _clock(18):
            self.assertFalse(self._reanalyse(self.a, 104)["reentry_exception"])
        self.sweep(104.5, 20)
        self.assertEqual(_third._buys(self.a.events), [])
        self.assertEqual(self.qty(), 0.0)

    def test_z1_same_close_resync_still_fills_the_exit_price(self) -> None:
        self.press_with_failed_reread(_button(self.first_alert, "clear"), 1)
        self.sweep(97, 5)
        self.assertIsNone(self.ref()["exit_price"])
        self.press(_button(self.first_alert, "clear"), 6)
        self.assertEqual((self.ref()["cost"], self.ref()["exit_price"]), (100.0, 94.0))

    def test_z2_half_sell_price_is_not_taken_as_the_exit(self) -> None:
        self.press_with_failed_reread(_button(self.first_alert, "half"), 1)
        self.assertEqual(self.qty(), 1.0)
        self.sweep(99, 5)
        self.trade("sell", 99, 1)
        self.sweep(99, 10)
        self.press(_button(self.first_alert, "half"), 11)
        ref = self.ref()
        self.assertEqual(ref["cost"], 100.0)
        self.assertIsNone(ref["exit_price"], "the last fill (99) is unknown here; 94 was only the half sell")
        self.assertEqual(self.qty(), 0.0)


if __name__ == "__main__":
    unittest.main()
