# -*- coding: utf-8 -*-
"""Decision layer v2, prompt version switch, minute-level alert backtest and A/B/C/D runner."""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pandas as pd

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from tests.litellm_stub import ensure_litellm_stub

ensure_litellm_stub()

from src.analyzer import AnalysisResult, GeminiAnalyzer  # noqa: E402
from src.core import decision_engine as de  # noqa: E402
from src.core.decision_prompt import DECISION_RULES_V2, prompt_version, with_decision_rules  # noqa: E402
from src.services import decision_experiment_service as ex  # noqa: E402
from src.services import intraday_signal_backtest as ib  # noqa: E402

_NY = ZoneInfo("America/New_York")


def _result(signal="buy", advice="买入", score=72, trend="看多", plan=None, **dashboard):
    battle = {"trade_plan": plan if plan is not None else {"entry_low": 99, "entry_high": 100, "stop_loss": 95, "target_1": 112}}
    return AnalysisResult("AAA", "AAA", score, trend, advice, signal, model_used="m", success=True,
                          current_price=100.0, dashboard={"battle_plan": battle, **dashboard})


_CFG = SimpleNamespace(intraday_min_reward_risk=1.0, backtest_commission_bps=0, backtest_slippage_bps=5)


class DecisionEngineTest(unittest.TestCase):
    def test_strong_stock_with_poor_reward_risk_waits(self) -> None:
        r = _result(plan={"entry_low": 99, "entry_high": 100, "stop_loss": 95, "target_1": 103})
        rec = de.evaluate_decision(r, {"position_context": {"status": "flat"}}, config=_CFG)
        self.assertEqual((rec["action"], rec["signal"]), ("wait", "hold"))
        self.assertTrue(any("盈亏比" in b for b in rec["entry_blockers"]))

    def test_buy_when_all_entry_conditions_hold(self) -> None:
        rec = de.evaluate_decision(_result(), {"position_context": {"status": "flat"}}, config=_CFG)
        self.assertEqual(rec["action"], "buy")
        self.assertGreaterEqual(rec["reward_risk_exec"], 1.0)

    def test_guard_overextension_selloff_and_invalid_plan_block_entry(self) -> None:
        cases = [
            (_result(entry_guard={"kind": "gap_and_fade", "reason": "假突破"}), {}),
            (_result(), {"trend_analysis": {"bias_ma5": 9.5}}),
            (_result(), {"us_macro_context": {"broad_market_selloff": True}}),
            (_result(plan={"entry_low": 100, "entry_high": 100, "stop_loss": 110, "target_1": 90, "plan_invalid": "level_order"}), {}),
        ]
        for result, ctx in cases:
            ctx = dict(ctx, position_context={"status": "flat"})
            self.assertEqual(de.evaluate_decision(result, ctx, config=_CFG)["action"], "wait", ctx)

    def test_holder_stop_beats_trend(self) -> None:
        r = _result(signal="buy", advice="持有")
        r.current_price = 94.0
        rec = de.evaluate_decision(r, {"position_context": {"status": "long"}}, config=_CFG)
        self.assertEqual((rec["action"], rec["signal"]), ("exit", "sell"))
        self.assertTrue(rec["stop_active"])

    def test_flat_bearish_is_avoid_and_bad_data_is_abstain(self) -> None:
        bear = _result(signal="sell", advice="卖出", score=25, trend="看空")
        self.assertEqual(de.evaluate_decision(bear, {"position_context": {"status": "flat"}}, config=_CFG)["action"], "avoid")
        degraded = _result()
        degraded.parse_mode = "text_fallback"
        rec = de.evaluate_decision(degraded, {}, config=_CFG)
        self.assertEqual(rec["action"], "abstain")
        self.assertTrue(rec["data_insufficient"])

    def test_apply_changes_report_and_plan_consistently(self) -> None:
        r = _result(plan={"entry_low": 99, "entry_high": 100, "stop_loss": 95, "target_1": 103})
        rec = de.evaluate_decision(r, {}, has_position=False, config=_CFG)
        applied = de.apply_decision(r, rec, has_position=False)
        self.assertEqual((applied.decision_type, applied.operation_advice), ("hold", "观望"))
        self.assertIn("决策层", applied.dashboard["battle_plan"]["trade_plan"]["decision_note"])
        self.assertTrue(applied.dashboard["decision_v2"]["changed"])
        self.assertEqual(applied.dashboard["decision_v2"]["original"]["decision_type"], "buy")

    def test_payload_dict_replay_matches_object(self) -> None:
        r = _result(plan={"entry_low": 99, "entry_high": 100, "stop_loss": 95, "target_1": 103})
        payload = json.loads(json.dumps(r.to_dict(), default=str))
        self.assertEqual(de.evaluate_decision(payload, {}, has_position=False, config=_CFG)["action"],
                         de.evaluate_decision(r, {}, has_position=False, config=_CFG)["action"])


class PipelineDecisionHookTest(unittest.TestCase):
    def _pipeline(self, engine):
        from src.core.pipeline import StockAnalysisPipeline

        pipe = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
        pipe.config = SimpleNamespace(decision_engine=engine, intraday_min_reward_risk=1.0,
                                      analysis_prompt_version="v1")
        return pipe

    def test_legacy_records_shadow_only(self) -> None:
        r = _result(plan={"entry_low": 99, "entry_high": 100, "stop_loss": 95, "target_1": 103})
        out = self._pipeline("legacy")._apply_decision_layer(r, stock_name="AAA", code="AAA",
                                                             context_snapshot={"position_context": {"status": "flat"}})
        self.assertEqual(out.decision_type, "buy")
        self.assertEqual(out.dashboard["decision_v2"]["action"], "wait")
        self.assertFalse(out.dashboard["decision_v2"]["applied"])
        self.assertEqual(out.dashboard["decision_meta"]["decision_engine"], "legacy")

    def test_v2_applies(self) -> None:
        r = _result(plan={"entry_low": 99, "entry_high": 100, "stop_loss": 95, "target_1": 103})
        out = self._pipeline("v2")._apply_decision_layer(r, stock_name="AAA", code="AAA",
                                                         context_snapshot={"position_context": {"status": "flat"}})
        self.assertEqual(out.decision_type, "hold")


class PromptVersionTest(unittest.TestCase):
    def test_v1_is_unchanged_and_v2_appends_shared_rules(self) -> None:
        base = "SYSTEM"
        self.assertEqual(with_decision_rules(base, SimpleNamespace(analysis_prompt_version="v1")), base)
        self.assertEqual(prompt_version(SimpleNamespace(analysis_prompt_version=object())), "v1")
        v2 = with_decision_rules(base, SimpleNamespace(analysis_prompt_version="v2"))
        self.assertTrue(v2.startswith(base) and v2.endswith(DECISION_RULES_V2))
        self.assertEqual(with_decision_rules(v2, SimpleNamespace(analysis_prompt_version="v2")), v2)

    def test_analyzer_and_agents_share_rules(self) -> None:
        with patch("src.core.decision_prompt.prompt_version", return_value="v1"):
            v1 = GeminiAnalyzer.build_system_prompt("us")
        with patch("src.core.decision_prompt.prompt_version", return_value="v2"):
            v2 = GeminiAnalyzer.build_system_prompt("us")
            from src.agent.agents.decision_agent import DecisionAgent

            agent = DecisionAgent.__new__(DecisionAgent)
            agent.skill_instructions = ""
            agent_prompt = agent.system_prompt(SimpleNamespace(meta={}))
        self.assertNotIn("决策规则（v2", v1)
        self.assertIn("决策规则（v2", v2)
        self.assertIn("决策规则（v2", agent_prompt)


class MinuteBacktestTest(unittest.TestCase):
    def _bars(self, rows, start="2026-12-21 10:00"):
        t0 = datetime.strptime(start, "%Y-%m-%d %H:%M").replace(tzinfo=_NY)
        return [ib.Bar(t0 + timedelta(minutes=5 * i), *vals) for i, vals in enumerate(rows)]

    def test_entry_uses_next_bar_open_and_flags_ambiguity(self) -> None:
        bars = self._bars([(100, 101, 99, 100.5), (101, 103, 100, 102), (102, 110, 94, 100)])
        alert = datetime(2026, 12, 21, 10, 2, tzinfo=_NY)
        out = ib.evaluate_entry(bars, alert_at=alert, stop=95, target=108, trigger=100.5, cost=0.0)
        self.assertEqual(out["entry_time"], "10:05")
        self.assertEqual(out["fill"], 101)
        self.assertTrue(out["ambiguous"])
        self.assertNotIn("net_return_pct", out)

    def test_stop_gap_target_and_false_breakout(self) -> None:
        bars = self._bars([(100, 100, 100, 100), (101, 101, 99, 99.5), (93, 94, 92, 93)])
        out = ib.evaluate_entry(bars, alert_at=bars[0].start, stop=95, target=110, trigger=100.5, cost=0.0)
        self.assertEqual(out["exit_reason"], "stop")
        self.assertAlmostEqual(out["net_return_pct"], -7.0, places=2)  # 跳空低开按开盘价 93 成交
        self.assertTrue(out["false_breakout"])
        late = ib.evaluate_entry(bars, alert_at=bars[-1].start + timedelta(minutes=10), stop=95, target=110,
                                 trigger=None, cost=0.0)
        self.assertEqual(late["status"], "unfilled")

    def test_retries_count_once_and_missing_bars_are_not_correct(self) -> None:
        def row(i, ok, event="e1"):
            return SimpleNamespace(id=i, event_id=event, kind="breakout_buy", symbol="NVDA", sub_kind=None,
                                   trading_day="2026-12-21", record_only=False, buttons_mode="entry_buy",
                                   triggered_at_utc=datetime(2026, 12, 21, 15, 0) + timedelta(minutes=5 * i),
                                   sent_with_keyboard=ok, sent_broadcast=False,
                                   details_json=json.dumps({"shown_stop": 95, "shown_target": 110}))
        events = ib.collect_events([row(0, False), row(1, True)])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["attempts"], 2)
        with tempfile.TemporaryDirectory() as tmp:
            results = ib.backtest_events(events, archive_dir=tmp, cost=0.0)
        self.assertEqual(results[0]["status"], "data_insufficient")
        summary = ib.summarize(results)
        group = summary["breakout_buy/close/executed"]
        self.assertIsNone(group["win_rate_pct"])
        self.assertEqual(group["data_insufficient_rate_pct"], 100.0)
        self.assertEqual(summary["_delivery"]["push_success_rate_pct"], 100.0)
        self.assertEqual(summary["_delivery"]["retried_events"], 1)

    def test_bar_archive_writes_today_only(self) -> None:
        from src.core import us_intraday_metrics as m

        now = datetime.now(_NY).replace(hour=11, minute=0, second=0, microsecond=0)
        idx = pd.DatetimeIndex([now - timedelta(days=1), now - timedelta(minutes=10), now - timedelta(minutes=5)])
        df = pd.DataFrame(dict(Open=[1, 2, 3], High=[1, 2, 3], Low=[1, 2, 3], Close=[1, 2, 3], Volume=[1, 1, 1]), index=idx)
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"INTRADAY_BAR_ARCHIVE_DIR": tmp}):
                m._archive_intraday_bars("NVDA", df, source="yfinance", now_et=now)
            bars = ib.load_bars(tmp, now.date(), "NVDA")
            self.assertEqual([b.close for b in bars], [2.0, 3.0])
            with patch.dict(os.environ, {"INTRADAY_BAR_ARCHIVE_DIR": ""}):
                m._archive_intraday_bars("AMD", df, source="yfinance", now_et=now)
            self.assertFalse(os.path.exists(os.path.join(tmp, now.date().isoformat(), "AMD.yfinance.csv")))


class ExperimentRunnerTest(unittest.TestCase):
    def _row(self, i, ret, plan_target=112.0, cal_signal=None, day="2026-11-03"):
        r = _result(plan={"entry_low": 99, "entry_high": 100, "stop_loss": 95, "target_1": plan_target})
        payload = json.loads(json.dumps(r.to_dict(), default=str))
        if cal_signal:
            payload["calibration_info"] = {"record_only": True, "candidate": {"signal": cal_signal, "advice": "观望"},
                                           "pre_calibration": {"signal": "buy", "advice": "买入", "score": 72, "trend": "看多"}}
        return {"id": i, "analysis_date": day, "payload": payload,
                "snapshot": {"enhanced_context": {"position_context": {"status": "flat"}}}, "stock_return_pct": ret}

    def test_arms_metrics_and_flips(self) -> None:
        rows = [
            self._row(1, 6.0),                      # A buy right, C buy right
            self._row(2, -5.0, plan_target=103.0),  # A buy wrong, C waits (poor reward/risk) -> right
            self._row(3, 4.0, cal_signal="hold", day="2026-12-02"),
            self._row(4, None),                     # 未结算：不算对
        ]
        report = ex.run_experiment(rows, config=SimpleNamespace(backtest_neutral_band_pct=2.0, intraday_min_reward_risk=1.0))
        a, c = report["arms"]["A"], report["arms"]["C"]
        self.assertEqual(a["buy_count"], 3)
        self.assertEqual(c["buy_count"], 2)
        self.assertEqual(a["evaluable"], 3)
        self.assertEqual(a["coverage_pct"], 75.0)
        self.assertAlmostEqual(a["wrong_buy_rate_pct"], 33.3)
        self.assertEqual(c["flat_wait_count"], 1)
        self.assertEqual(report["flips_vs_A"]["C"], {"right_to_wrong": 0, "wrong_to_right": 1, "same": 2})
        self.assertEqual(report["arms"]["A+cal"]["decisions"], 1)
        self.assertEqual(report["arms"]["B"]["decisions"], 0)  # 未重跑 v2 提示词
        self.assertEqual(set(report["folds_strategy_return_diff_vs_A"]), {"2026-11", "2026-12"})

    def test_regenerated_prompt_v2_feeds_b_and_d(self) -> None:
        row = self._row(7, 5.0)
        regen = json.loads(json.dumps(_result(signal="hold", advice="观望", score=55, trend="震荡").to_dict(), default=str))
        with tempfile.TemporaryDirectory() as tmp:
            calls = []
            cached = ex.regenerate_with_prompt_v2([row], cache_dir=tmp, limit=5,
                                                  analyze=lambda ctx, news: calls.append(ctx) or SimpleNamespace(to_dict=lambda: regen))
            again = ex.regenerate_with_prompt_v2([row], cache_dir=tmp, limit=5, analyze=lambda c, n: 1 / 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(again[7]["decision_type"], "hold")
        report = ex.run_experiment([row], config=SimpleNamespace(), regenerated=cached)
        self.assertEqual(report["arms"]["B"]["flat_wait_count"], 1)
        self.assertEqual(report["arms"]["D"]["decisions"], 1)


if __name__ == "__main__":
    unittest.main()
