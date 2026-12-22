# -*- coding: utf-8 -*-
"""Tests for market strategy blueprints."""

import unittest

from src.core.market_strategy import get_market_strategy_blueprint
from src.core.trading_calendar import compute_effective_region, get_market_for_stock
from src.market_analyzer import MarketAnalyzer, MarketOverview


class TestMarketStrategyBlueprint(unittest.TestCase):
    """Validate CN/US strategy blueprint basics."""

    def test_cn_blueprint_contains_action_framework(self):
        blueprint = get_market_strategy_blueprint("cn")
        block = blueprint.to_prompt_block()

        self.assertIn("A股市场三段式复盘策略", block)
        self.assertIn("Action Framework", block)
        self.assertIn("进攻", block)

    def test_us_blueprint_contains_regime_strategy(self):
        blueprint = get_market_strategy_blueprint("us")
        block = blueprint.to_prompt_block()

        self.assertIn("US Market Regime Strategy", block)
        self.assertIn("Risk-on", block)
        self.assertIn("Macro & Flows", block)

    def test_hk_blueprint_contains_cross_market_strategy(self):
        blueprint = get_market_strategy_blueprint("hk")
        block = blueprint.to_prompt_block()

        self.assertIn("港股跨市场联动复盘策略", block)
        self.assertIn("南向资金", block)
        self.assertIn("Action Framework", block)


class TestMarketAnalyzerStrategyPrompt(unittest.TestCase):
    """Validate strategy section is injected into prompt/report."""

    def test_cn_prompt_contains_strategy_plan_section(self):
        analyzer = MarketAnalyzer(region="cn")
        prompt = analyzer._build_review_prompt(MarketOverview(date="2026-02-24"), [])

        self.assertIn("策略计划", prompt)
        self.assertIn("A股市场三段式复盘策略", prompt)

    def test_us_prompt_contains_strategy_plan_section(self):
        analyzer = MarketAnalyzer(region="us")
        prompt = analyzer._build_review_prompt(MarketOverview(date="2026-02-24"), [])

        self.assertIn("Strategy Plan", prompt)
        self.assertIn("US Market Regime Strategy", prompt)

    def test_cn_prompt_includes_northbound_flow_when_available(self):
        analyzer = MarketAnalyzer(region="cn")
        prompt = analyzer._build_review_prompt(
            MarketOverview(date="2026-02-24", northbound_flow=35.6),
            [],
        )

        self.assertIn("北向资金净流入: 35.60 亿元", prompt)

    def test_us_prompt_includes_macro_flows_block(self):
        analyzer = MarketAnalyzer(region="us")
        prompt = analyzer._build_review_prompt(
            MarketOverview(
                date="2026-02-24",
                macro_snapshot={
                    "treasury_10y": {"value": 4.32, "unit": "%", "change_pct": 1.25},
                    "dxy": {"value": 103.1, "unit": "", "change_pct": -0.45},
                },
            ),
            [],
        )

        self.assertIn("Macro & Flows", prompt)
        self.assertIn("10Y Treasury Yield: 4.32%", prompt)
        self.assertIn("US Dollar Index: 103.1", prompt)

    def test_hk_prompt_contains_hk_strategy_section(self):
        analyzer = MarketAnalyzer(region="hk")
        prompt = analyzer._build_review_prompt(MarketOverview(date="2026-02-24"), [])

        self.assertIn("港股跨市场联动复盘策略", prompt)
        self.assertIn("港股暂无统一涨跌家数统计", prompt)

    def test_us_premarket_zh_prompt_and_index_table_injection(self):
        from types import SimpleNamespace
        from src.market_analyzer import MarketIndex

        analyzer = MarketAnalyzer(region="us")
        analyzer.config = SimpleNamespace(report_language="zh")
        overview = MarketOverview(
            date="2026-12-18",
            session="pre_market",
            indices=[MarketIndex(code="SPX", name="标普500", current=6050.0, change_pct=0.82)],
            us_extended_context={
                "indices": {"SPY": {"price": 606.5, "change_pct": 0.45, "is_premarket": True, "above_vwap": True}},
                "fear_greed": {"score": 68.0, "label_zh": "偏向贪婪"},
                "macro_calendar": {"warning_banner": "⚠️ 【今日重磅宏观日】14:00 ET 美联储 FOMC 利率决议"},
            },
        )
        prompt = analyzer._build_review_prompt(overview, [])
        self.assertIn("简体中文", prompt)
        self.assertIn("美股盘前大盘风向与宏观排雷晨报", prompt)
        self.assertIn("SPY $606.5 (+0.45%) [盘前] 站上VWAP", prompt)
        self.assertIn("68.0/100 (偏向贪婪)", prompt)
        self.assertIn("美联储 FOMC 利率决议", prompt)

        injected = analyzer._inject_data_into_review(
            "## 2026-12-18 美股盘前大盘风向与宏观排雷晨报\n\n### 一、市场总结\n盘前偏暖。\n\n### 二、指数点评\n纳指领跑。\n\n### 三、资金动向\n美债平稳。",
            overview,
        )
        self.assertIn("| 标普500 | 6050.00 | ↑ +0.82% |", injected)

        # English mode also injects index table under "### 2. Index Commentary"
        analyzer.config = SimpleNamespace(report_language="en")
        prompt_en = analyzer._build_review_prompt(overview, [])
        self.assertIn("US Pre-Market Briefing", prompt_en)
        injected_en = analyzer._inject_data_into_review(
            "## 2026-12-18 US Pre-Market Briefing\n\n### 1. Market Summary\nFirm.\n\n### 📈 2. Index Commentary\nSPX steady.\n\n### 3. Fund Flows\nCalm.",
            overview,
        )
        self.assertIn("| 标普500 | 6050.00 | ↑ +0.82% |", injected_en)

        # LLM-unavailable fallback template in pre_market must NOT claim today's market already closed
        tpl = analyzer._generate_template_review(overview, [])
        self.assertIn("美股盘前大盘风向晨报", tpl)
        self.assertIn("上一交易日美股收盘", tpl)
        self.assertIn("SPY $606.5 (+0.45%) [盘前]", tpl)


class TestMarketReviewRegionResolution(unittest.TestCase):
    def test_compute_effective_region_supports_hk(self):
        self.assertEqual(compute_effective_region("hk", {"hk"}), "hk")

    def test_compute_effective_region_supports_all(self):
        self.assertEqual(compute_effective_region("all", {"cn", "hk", "us"}), "all")

    def test_get_market_for_stock_recognizes_four_digit_hk_code(self):
        self.assertEqual(get_market_for_stock("0700"), "hk")

    def test_get_market_for_stock_recognizes_a_share_suffix_code(self):
        self.assertEqual(get_market_for_stock("600519.SH"), "cn")

    def test_get_market_for_stock_recognizes_a_share_prefixed_code(self):
        self.assertEqual(get_market_for_stock("SZ000001"), "cn")


if __name__ == "__main__":
    unittest.main()
