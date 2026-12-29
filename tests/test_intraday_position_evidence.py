# -*- coding: utf-8 -*-
"""Holding-period evidence across re-analysis, delayed fills and alert buttons."""

from unittest.mock import patch

from tests import test_eighth_review_regressions as prior
from tests.test_accuracy_stage1_regressions import _DAY
from tests.test_third_review_regressions import _buys


class StopEvidenceTest(prior._Ledger):
    def _legacy_stop(self):
        self.trade("sell", 94, 2)
        self.sweep(97, 5)
        state = self.a.sentinel._load_state(_DAY)
        state["watches"]["NVDA"].update(
            stopout_ref={"cost": 100, "exit_price": 94, "at": prior._T.timestamp()},
            reentry_exception=True, breakout_buy=104,
        )
        self.a.sentinel._save_state(state)

    def test_legacy_flag_cannot_grant_an_exception_on_reload_or_reanalysis(self):
        self._legacy_stop()
        self.assertFalse(self.a.watch()["reentry_exception"])
        self.assertFalse(self._reanalyse(self.a, 104)["reentry_exception"])
        self.sweep(104.5, 10)
        self.assertFalse(_buys(self.a.events))

    def test_real_close_with_period_replaces_unattributed_legacy_stop(self):
        self._legacy_stop()
        self.trade("buy", 105.5, 2)
        # Both trades occur between polls. The actual sell supplies the new period.
        epoch = self.tr.get_position("NVDA")["position_epoch"]
        with prior._clock(7):
            self.bot._execute_clear("NVDA", price=96)
        self.assertEqual((self.ref().get("period"), self.ref()["cost"], self.ref()["exit_price"]),
                         (epoch, 105.5, 96))
        self.assertFalse(self._reanalyse(self.a, 104)["reentry_exception"])
        self.assertTrue(self._reanalyse(self.a, 110)["reentry_exception"])

    def test_unattributed_close_cannot_borrow_previous_stop(self):
        self.press(prior._button(self.first_alert, "clear"), 1)
        self.assertTrue(self._reanalyse(self.a, 104)["reentry_exception"])
        self.a.sentinel.on_position_changed(
            "NVDA", dict(status="flat", has_position=False, prev_avg_cost=105.5, filled_price=96, realized_pnl_pct=-9),
            trading_day=_DAY,
        )
        self.assertFalse(self._reanalyse(self.a, 104)["reentry_exception"])
        self.sweep(104.5, 10)
        self.assertFalse(_buys(self.a.events))

    def test_old_pending_fill_cannot_supply_cost_or_price_for_newer_trail(self):
        old = prior._button(self.first_alert, "clear")
        self.press_with_failed_reread(old, 1)
        self.sweep(97, 5)
        with prior._clock(7):
            self.bot._execute_buy("NVDA", 105.5, quantity=2)
        self.sweep(105.5, 10)
        epoch = self.tr.get_position("NVDA")["position_epoch"]
        self.assertIn("hard_stop", self.sweep(96, 15))
        self.trade("sell", 96, 2)
        # First button retry arrives before the flat poll of the second holding.
        self.press(old, 17)
        self.sweep(97, 20)
        self.assertEqual((self.ref()["period"], self.ref()["cost"]), (epoch, 105.5))
        self.assertNotEqual(self.ref()["exit_price"], 94)
        self.assertFalse(self._reanalyse(self.a, 104)["reentry_exception"])

    def test_reanalysis_while_flat_preserves_stop_and_next_holding_alert(self):
        self.trade("sell", 94, 2)
        self._reanalyse(self.a, 100)
        self.assertEqual(self.ref().get("period"), self.first_epoch)
        self.assertFalse(self.a.watch()["reentry_exception"])
        self.trade("buy", 100, 2)
        self.sweep(100, 10)
        self.assertIn("hard_stop", self.sweep(93, 15))

    def test_reanalysis_first_observes_replacement_holding(self):
        self.trade("sell", 94, 2)
        self.trade("buy", 100, 2)
        self._reanalyse(self.a, 100)
        self.assertIn("hard_stop", self.sweep(93, 10))
        self.assertNotIn("hard_stop", self.sweep(92, 15))
        self.assertEqual(self.a.watch()["hard_stop"], 95)

    def test_trail_alone_identifies_the_holding_without_a_provider_epoch(self):
        state = self.a.sentinel._load_state(_DAY)
        state["position_trails"]["NVDA"].pop("position_epoch")
        self.a.sentinel._save_state(state)
        self.trade("sell", 94, 2)
        self.sweep(97, 5)
        self.assertTrue(self.ref()["trail_observed"])
        self.assertTrue(self._reanalyse(self.a, 104)["reentry_exception"])

    def test_no_previous_stop_and_no_period_evidence_cannot_grant_exception(self):
        state = self.a.sentinel._load_state(_DAY)
        state["position_trails"].pop("NVDA")
        self.a.sentinel._save_state(state)
        self.trade("sell", 94, 2)
        self.a.sentinel.on_position_changed(
            "NVDA", dict(status="flat", has_position=False, prev_avg_cost=100, filled_price=94, realized_pnl_pct=-6),
            trading_day=_DAY,
        )
        self.assertFalse(self._reanalyse(self.a, 104)["reentry_exception"])


class AlertPeriodTest(prior._Ledger):
    def _replace(self):
        self.trade("sell", 94, 2)
        self.trade("buy", 105.5, 2)

    def test_afterhours_clear_is_bound_to_original_holding(self):
        self.a.run(100, 362, has_postmarket=True, postmarket_price=105, postmarket_last_time_et="17:00")
        data = prior._button(self.a.event("afterhours_flash"), "clear")
        self._replace()
        self.press(data, 363)
        self.assertEqual(self.qty(), 2)

    def test_emergency_half_is_bound_to_original_holding(self):
        self.a.run(93, 5, return_15m_pct=-5, above_intraday_vwap=False)
        data = prior._button(self.a.event("intraday_emergency"), "half")
        self._replace()
        self.press(data, 6)
        self.assertEqual(self.qty(), 2)

    def test_transient_epoch_read_failure_cannot_clear_a_new_position(self):
        self._replace()
        get_position = self.tr.get_position
        calls = 0

        def fail_once(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError("position unavailable")
            return get_position(*args, **kwargs)

        with patch.object(self.tr, "get_position", side_effect=fail_once):
            self.press(prior._button(self.first_alert, "clear"), 6)
        self.assertEqual(self.qty(), 2)

    def test_same_holding_can_retry_after_failed_period_check(self):
        data = prior._button(self.first_alert, "half")
        with patch.object(self.tr, "get_position", side_effect=OSError("unavailable")):
            self.assertIn("重试", self.press(data, 1))
        self.assertEqual(self.qty(), 2)
        self.press(data, 2)
        self.assertEqual(self.qty(), 1)
        self.press(data, 3)
        self.assertEqual(self.qty(), 1)
