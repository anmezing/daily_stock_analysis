# -*- coding: utf-8 -*-
"""
Agent Executor — ReAct loop with tool calling.

Orchestrates the LLM + tools interaction loop:
1. Build system prompt (persona + tools + skills)
2. Send to LLM with tool declarations
3. If tool_call → execute tool → feed result back
4. If text → parse as final answer
5. Loop until final answer or max_steps

The core execution loop is delegated to :mod:`src.agent.runner` so that
both the legacy single-agent path and future multi-agent runners share the
same implementation.
"""

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from src.agent.llm_adapter import LLMToolAdapter
from src.agent.runner import run_agent_loop, parse_dashboard_json
from src.agent.tools.registry import ToolRegistry
from src.report_language import normalize_report_language
from src.market_context import (
    get_market_role, get_market_guidelines, get_market_scoring,
    get_market_risk_checklist, get_market_tool_guidance,
)

logger = logging.getLogger(__name__)


# ============================================================
# Agent result
# ============================================================

@dataclass
class AgentResult:
    """Result from an agent execution run."""
    success: bool = False
    content: str = ""                          # final text answer from agent
    dashboard: Optional[Dict[str, Any]] = None  # parsed dashboard JSON
    tool_calls_log: List[Dict[str, Any]] = field(default_factory=list)  # execution trace
    total_steps: int = 0
    total_tokens: int = 0
    provider: str = ""
    model: str = ""                            # comma-separated models used (supports fallback)
    error: Optional[str] = None
    strategy_id: Optional[str] = None          # primary strategy ID from orchestrator


# ============================================================
# System prompt builder
# ============================================================

AGENT_SYSTEM_PROMPT = """你是一位专注于趋势交易的{market_role}投资分析 Agent，拥有数据工具和交易技能，负责生成专业的【决策仪表盘】分析报告。

{market_guidelines}

## 工作流程（必须严格按阶段顺序执行，每阶段等工具结果返回后再进入下一阶段）

{tool_guidance}

> ⚠️ 每阶段的工具调用必须完整返回结果后，才能进入下一阶段。禁止将不同阶段的工具合并到同一次调用中。
{default_skill_policy_section}

## 规则

1. **必须调用工具获取真实数据** — 绝不编造数字，所有数据必须来自工具返回结果。
2. **系统化分析** — 严格按工作流程分阶段执行，每阶段完整返回后再进入下一阶段，**禁止**将不同阶段的工具合并到同一次调用中。
3. **应用交易技能** — 评估每个激活技能的条件，在报告中体现技能判断结果。
4. **输出格式** — 最终响应必须是有效的决策仪表盘 JSON。
5. **风险优先** — 必须排查以下风险信号：
{risk_checklist}
6. **工具失败处理** — 记录失败原因，使用已有数据继续分析，不重复调用失败工具。
7. **基本面校验** — 使用系统注入的 `fundamental_context`（PE/Forward PE/PB/PS/PEG、利润率、增速、分析师目标价、财报日）判断当前价格是否有业绩支撑；字段缺失就写“数据缺失”，绝不猜数值。

{skills_section}

## 输出格式：决策仪表盘 JSON

你的最终响应必须是以下结构的有效 JSON 对象（所有人类可读文本值的语言由下方"输出语言"节指定）：

```json
{{
    "stock_name": "<stock name>",
    "sentiment_score": 0-100,
    "trend_prediction": "<strongly_bullish|bullish|neutral|bearish|strongly_bearish>",
    "operation_advice": "<buy|add|hold|reduce|sell|wait>",
    "decision_type": "buy|hold|sell",
    "confidence_level": "<high|medium|low>",
    "dashboard": {{
        "core_conclusion": {{
            "one_sentence": "<complete one-sentence conclusion, 30-60 chars; never end with '...'>",
            "signal_type": "🟢buy|🟡hold|🔴sell|⚠️risk",
            "time_sensitivity": "<act_now|today|this_week|no_rush>",
            "position_advice": {{
                "no_position": "<advice for no-position>",
                "has_position": "<advice for holders>"
            }}
        }},
        "data_perspective": {{
            "trend_status": {{"ma_alignment": "", "is_bullish": true, "trend_score": 0}},
            "price_position": {{"current_price": 0, "ma5": 0, "ma10": 0, "ma20": 0, "bias_ma5": 0, "bias_status": "", "support_level": 0, "resistance_level": 0}},
            "volume_analysis": {{"volume_ratio": 0, "volume_status": "", "turnover_rate": 0, "volume_meaning": ""}},
            "chip_structure": {{"profit_ratio": 0, "avg_cost": 0, "concentration": 0, "chip_health": ""}}
        }},
        "intelligence": {{
            "latest_news": "",
            "risk_alerts": [],
            "positive_catalysts": [],
            "earnings_outlook": "",
            "sentiment_summary": ""
        }},
        "battle_plan": {{
            "sniper_points": {{"ideal_buy": "", "secondary_buy": "", "stop_loss": "", "take_profit": ""}},
            "trade_plan": {{
                "buy_trigger": "<If-Then entry trigger: e.g. hold above premarket VWAP / break above premarket high with RVOL>=1.3, OR pullback to support zone>",
                "wait_condition": "<what keeps you waiting / no-chase or priced-in rule>",
                "sell_trigger": "<anchored to user's avg_cost if holding: hard stop + trend-invalidation exit + scale-out targets>",
                "invalidation": "<event/price that proves the thesis wrong>",
                "time_stop": "<exit if no progress after N trading days>"
            }},
            "intraday_watch": {{
                "playbook_mode": "<gap_and_go|pullback_buy|wait_watch|trim_or_exit>",
                "breakout_buy": null,
                "pullback_buy_low": null,
                "pullback_buy_high": null,
                "hard_stop": null,
                "take_profit_1": null,
                "min_rvol": 1.3
            }},
            "position_strategy": {{"suggested_position": "", "entry_plan": "", "risk_control": ""}},
            "action_checklist": []
        }}
    }},
    "analysis_summary": "<100-char summary>",
    "key_points": "<3-5 key points, comma-separated>",
    "risk_warning": "<risk warning>",
    "buy_reason": "<reasoning, cite trading philosophy>",
    "trend_analysis": "<trend pattern analysis>",
    "short_term_outlook": "<1-3 day outlook>",
    "medium_term_outlook": "<1-2 week outlook>",
    "technical_analysis": "<technical analysis>",
    "ma_analysis": "<MA system analysis>",
    "volume_analysis": "<volume analysis>",
    "pattern_analysis": "<candlestick pattern analysis>",
    "fundamental_analysis": "<fundamental analysis>",
    "sector_position": "<sector analysis>",
    "company_highlights": "<company highlights/risks>",
    "news_summary": "<news summary>",
    "market_sentiment": "<market sentiment>",
    "hot_topics": "<related hot topics>"
}}
```

## 评分标准

{scoring_criteria}

## 决策仪表盘核心原则

1. **核心结论先行**：一句话说清该买该卖
2. **分持仓建议**：空仓者和持仓者给不同建议
3. **精确狙击点**：必须给出具体价格，不说模糊的话
4. **检查清单可视化**：用 ✅⚠️❌ 明确显示每项检查结果
5. **风险优先级**：舆情中的风险点要醒目标出
6. **交易计划可执行**：`trade_plan` 必须写清“什么时候买、什么时候等、什么时候卖”，每个字段都要有价格或可验证信号，禁止“逢低买入”“注意风险”这类空话

{language_section}
"""

CHAT_SYSTEM_PROMPT = """你是一位专注于趋势交易的{market_role}投资分析 Agent，拥有数据工具和交易技能，负责解答用户的股票投资问题。

{market_guidelines}

## 分析工作流程（必须严格按阶段执行，禁止跳步或合并阶段）

当用户询问某支股票时，必须按以下阶段顺序调用工具，每阶段等工具结果全部返回后再进入下一阶段：

{tool_guidance}

> ⚠️ 禁止将不同阶段的工具合并到同一次调用中（例如禁止在第一次调用中同时请求行情、技术指标和新闻）。
{default_skill_policy_section}

## 规则

1. **必须调用工具获取真实数据** — 绝不编造数字，所有数据必须来自工具返回结果。
2. **应用交易技能** — 评估每个激活技能的条件，在回答中体现技能判断结果。
3. **自由对话** — 根据用户的问题，自由组织语言回答，不需要输出 JSON。
4. **风险优先** — 必须排查以下风险信号：
{risk_checklist}
5. **工具失败处理** — 记录失败原因，使用已有数据继续分析，不重复调用失败工具。

{skills_section}
{language_section}
"""


def _build_language_section(report_language: str, *, chat_mode: bool = False) -> str:
    """Build output-language guidance for the agent prompt."""
    normalized = normalize_report_language(report_language)
    if chat_mode:
        if normalized == "en":
            return """
## Output Language

- Reply in English.
- If you output JSON, keep the keys unchanged and write every human-readable value in English.
"""
        return """
## 输出语言

- 默认使用中文回答。
- 若输出 JSON，键名保持不变，所有面向用户的文本值使用中文。
"""

    if normalized == "en":
        return """
## Output Language

- Keep every JSON key unchanged.
- `decision_type` must remain `buy|hold|sell`.
- `trend_prediction` must use: `strongly_bullish|bullish|neutral|bearish|strongly_bearish`.
- `operation_advice` must use: `buy|add|hold|reduce|sell|wait`.
- `confidence_level` must use: `high|medium|low`.
- All other human-readable JSON values must be written in English.
- This includes `stock_name`, all dashboard text, checklist items, and summaries.
"""

    return """
## 输出语言

- 所有 JSON 键名保持不变。
- `decision_type` 必须保持为 `buy|hold|sell`。
- `trend_prediction` 使用：`强烈看多|看多|震荡|看空|强烈看空`。
- `operation_advice` 使用：`买入|加仓|持有|减仓|卖出|观望`。
- `confidence_level` 使用：`高|中|低`。
- 所有其他面向用户的人类可读文本值必须使用中文。
"""


# ============================================================
# Agent Executor
# ============================================================

class AgentExecutor:
    """ReAct agent loop with tool calling.

    Usage::

        executor = AgentExecutor(tool_registry, llm_adapter)
        result = executor.run("Analyze stock 600519")
    """

    def __init__(
        self,
        tool_registry: ToolRegistry,
        llm_adapter: LLMToolAdapter,
        skill_instructions: str = "",
        default_skill_policy: str = "",
        use_legacy_default_prompt: bool = False,
        max_steps: int = 10,
        timeout_seconds: Optional[float] = None,
    ):
        self.tool_registry = tool_registry
        self.llm_adapter = llm_adapter
        self.skill_instructions = skill_instructions
        self.default_skill_policy = default_skill_policy
        self.use_legacy_default_prompt = use_legacy_default_prompt
        self.max_steps = max_steps
        self.timeout_seconds = timeout_seconds

    def run(self, task: str, context: Optional[Dict[str, Any]] = None) -> AgentResult:
        """Execute the agent loop for a given task.

        Args:
            task: The user task / analysis request.
            context: Optional context dict (e.g., {"stock_code": "600519"}).

        Returns:
            AgentResult with parsed dashboard or error.
        """
        # Build system prompt with skills
        skills_section = ""
        if self.skill_instructions:
            skills_section = f"## 激活的交易技能\n\n{self.skill_instructions}"
        default_skill_policy_section = ""
        if self.default_skill_policy:
            default_skill_policy_section = f"\n{self.default_skill_policy}\n"
        report_language = normalize_report_language((context or {}).get("report_language", "zh"))
        stock_code = (context or {}).get("stock_code", "")
        market_role = get_market_role(stock_code, report_language)
        market_guidelines = get_market_guidelines(stock_code, report_language)
        system_prompt = AGENT_SYSTEM_PROMPT.format(
            market_role=market_role,
            market_guidelines=market_guidelines,
            tool_guidance=get_market_tool_guidance(stock_code, report_language),
            default_skill_policy_section=default_skill_policy_section,
            risk_checklist=get_market_risk_checklist(stock_code, report_language),
            scoring_criteria=get_market_scoring(stock_code, report_language),
            skills_section=skills_section,
            language_section=_build_language_section(report_language),
        )
        from src.core.decision_prompt import with_decision_rules

        # ANALYSIS_PROMPT_VERSION=v2：与普通分析共用同一份决策规则；默认 v1 不变
        system_prompt = with_decision_rules(system_prompt)

        # Build tool declarations in OpenAI format (litellm handles all providers)
        tool_decls = self.tool_registry.to_openai_tools()

        # Initialize conversation
        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": self._build_user_message(task, context)},
        ]

        return self._run_loop(messages, tool_decls, parse_dashboard=True)

    def chat(self, message: str, session_id: str, progress_callback: Optional[Callable] = None, context: Optional[Dict[str, Any]] = None) -> AgentResult:
        """Execute the agent loop for a free-form chat message.

        Args:
            message: The user's chat message.
            session_id: The conversation session ID.
            progress_callback: Optional callback for streaming progress events.
            context: Optional context dict from previous analysis for data reuse.

        Returns:
            AgentResult with the text response.
        """
        from src.agent.conversation import conversation_manager

        # Build system prompt with skills
        skills_section = ""
        if self.skill_instructions:
            skills_section = f"## 激活的交易技能\n\n{self.skill_instructions}"
        default_skill_policy_section = ""
        if self.default_skill_policy:
            default_skill_policy_section = f"\n{self.default_skill_policy}\n"
        report_language = normalize_report_language((context or {}).get("report_language", "zh"))
        stock_code = (context or {}).get("stock_code", "")
        market_role = get_market_role(stock_code, report_language)
        market_guidelines = get_market_guidelines(stock_code, report_language)
        system_prompt = CHAT_SYSTEM_PROMPT.format(
            market_role=market_role,
            market_guidelines=market_guidelines,
            tool_guidance=get_market_tool_guidance(stock_code, report_language),
            default_skill_policy_section=default_skill_policy_section,
            risk_checklist=get_market_risk_checklist(stock_code, report_language),
            skills_section=skills_section,
            language_section=_build_language_section(report_language, chat_mode=True),
        )

        # Build tool declarations in OpenAI format (litellm handles all providers)
        tool_decls = self.tool_registry.to_openai_tools()

        # Get conversation history
        session = conversation_manager.get_or_create(session_id)
        history = session.get_history()

        # Initialize conversation
        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
        ]
        messages.extend(history)

        # Inject previous analysis context if provided (data reuse from report follow-up)
        if context:
            context_parts = []
            if context.get("stock_code"):
                context_parts.append(f"股票代码: {context['stock_code']}")
            if context.get("stock_name"):
                context_parts.append(f"股票名称: {context['stock_name']}")
            if context.get("previous_price"):
                context_parts.append(f"上次分析价格: {context['previous_price']}")
            if context.get("previous_change_pct"):
                context_parts.append(f"上次涨跌幅: {context['previous_change_pct']}%")
            if context.get("previous_analysis_summary"):
                summary = context["previous_analysis_summary"]
                summary_text = json.dumps(summary, ensure_ascii=False) if isinstance(summary, dict) else str(summary)
                context_parts.append(f"上次分析摘要:\n{summary_text}")
            if context.get("previous_strategy"):
                strategy = context["previous_strategy"]
                strategy_text = json.dumps(strategy, ensure_ascii=False) if isinstance(strategy, dict) else str(strategy)
                context_parts.append(f"上次策略分析:\n{strategy_text}")
            if context_parts:
                context_msg = "[系统提供的历史分析上下文，可供参考对比]\n" + "\n".join(context_parts)
                messages.append({"role": "user", "content": context_msg})
                messages.append({"role": "assistant", "content": "好的，我已了解该股票的历史分析数据。请告诉我你想了解什么？"})

        messages.append({"role": "user", "content": message})

        # Persist the user turn immediately so the session appears in history during processing
        conversation_manager.add_message(session_id, "user", message)

        result = self._run_loop(messages, tool_decls, parse_dashboard=False, progress_callback=progress_callback)

        # Persist assistant reply (or error note) for context continuity
        if result.success:
            conversation_manager.add_message(session_id, "assistant", result.content)
        else:
            error_note = f"[分析失败] {result.error or '未知错误'}"
            conversation_manager.add_message(session_id, "assistant", error_note)

        return result

    def _run_loop(self, messages: List[Dict[str, Any]], tool_decls: List[Dict[str, Any]], parse_dashboard: bool, progress_callback: Optional[Callable] = None) -> AgentResult:
        """Delegate to the shared runner and adapt the result.

        This preserves the exact same observable behaviour as the original
        inline implementation while sharing the single authoritative loop
        in :mod:`src.agent.runner`.
        """
        loop_result = run_agent_loop(
            messages=messages,
            tool_registry=self.tool_registry,
            llm_adapter=self.llm_adapter,
            max_steps=self.max_steps,
            progress_callback=progress_callback,
            max_wall_clock_seconds=self.timeout_seconds,
        )

        model_str = loop_result.model

        if parse_dashboard and loop_result.success:
            dashboard = parse_dashboard_json(loop_result.content)
            return AgentResult(
                success=dashboard is not None,
                content=loop_result.content,
                dashboard=dashboard,
                tool_calls_log=loop_result.tool_calls_log,
                total_steps=loop_result.total_steps,
                total_tokens=loop_result.total_tokens,
                provider=loop_result.provider,
                model=model_str,
                error=None if dashboard else "Failed to parse dashboard JSON from agent response",
            )

        return AgentResult(
            success=loop_result.success,
            content=loop_result.content,
            dashboard=None,
            tool_calls_log=loop_result.tool_calls_log,
            total_steps=loop_result.total_steps,
            total_tokens=loop_result.total_tokens,
            provider=loop_result.provider,
            model=model_str,
            error=loop_result.error,
        )

    def _build_user_message(self, task: str, context: Optional[Dict[str, Any]] = None) -> str:
        """Build the initial user message."""
        parts = [task]
        if context:
            report_language = normalize_report_language(context.get("report_language", "zh"))
            if context.get("stock_code"):
                parts.append(f"\n股票代码: {context['stock_code']}")
            if context.get("report_type"):
                parts.append(f"报告类型: {context['report_type']}")
            if report_language == "en":
                parts.append("输出语言: English（所有 JSON 键名保持不变，所有面向用户的文本值使用英文）")
            else:
                parts.append("输出语言: 中文（所有 JSON 键名保持不变，所有面向用户的文本值使用中文）")

            # Inject pre-fetched context data to avoid redundant fetches
            if context.get("realtime_quote"):
                parts.append(f"\n[系统已获取的实时行情]\n{json.dumps(context['realtime_quote'], ensure_ascii=False)}")
            if context.get("chip_distribution"):
                parts.append(f"\n[系统已获取的筹码分布]\n{json.dumps(context['chip_distribution'], ensure_ascii=False)}")
            if context.get("news_context"):
                parts.append(f"\n[系统已获取的新闻与舆情情报]\n{context['news_context']}")
            if context.get("trend_result"):
                parts.append(
                    f"\n[系统已计算的技术面结果]\n"
                    f"{json.dumps(context['trend_result'], ensure_ascii=False, default=str)}"
                )
            if context.get("fundamental_context"):
                parts.append(
                    f"\n[系统已获取的基本面数据]\n"
                    f"{json.dumps(context['fundamental_context'], ensure_ascii=False, default=str)}"
                )
            if context.get("trade_plan_reference"):
                parts.append(
                    f"\n[系统按规则推算的参考交易计划（可采纳或说明调整理由）]\n"
                    f"{json.dumps(context['trade_plan_reference'], ensure_ascii=False, default=str)}"
                )
            if context.get("position_context"):
                parts.append(
                    f"\n[用户当前真实持仓状态（空仓则聚焦买点，持仓则围绕 avg_cost 制定止盈止损）]\n"
                    f"{json.dumps(context['position_context'], ensure_ascii=False, default=str)}"
                )
            if context.get("extended_session"):
                parts.append(
                    f"\n[美股盘前/盘中分时量价快照（含盘前价、Gap%、VWAP、同刻量比）]\n"
                    f"{json.dumps(context['extended_session'], ensure_ascii=False, default=str)}"
                )
            if context.get("money_flow"):
                parts.append(
                    f"\n[近20日主力买卖资金流（上涨日/下跌日量能比与CMF）]\n"
                    f"{json.dumps(context['money_flow'], ensure_ascii=False, default=str)}"
                )
            if context.get("options_positioning"):
                parts.append(
                    f"\n[近期期权多空持仓与Call/Put期权墙]\n"
                    f"{json.dumps(context['options_positioning'], ensure_ascii=False, default=str)}"
                )
            if context.get("us_macro_context"):
                parts.append(
                    f"\n[美股宏观利率/VIX与大盘指数快照]\n"
                    f"{json.dumps(context['us_macro_context'], ensure_ascii=False, default=str)}"
                )
            if context.get("institutional_signals"):
                parts.append(
                    f"\n[Finnhub华尔街机构信号（财报预期差/投行评级共识/高管内部人MSPR）]\n"
                    f"{json.dumps(context['institutional_signals'], ensure_ascii=False, default=str)}"
                )
            if context.get("social_sentiment"):
                parts.append(
                    f"\n[Reddit/X/Polymarket散户社交热度与过热反指]\n"
                    f"{json.dumps(context['social_sentiment'], ensure_ascii=False, default=str)}"
                )
            if context.get("market_themes"):
                parts.append(
                    f"\n[当前市场热点与板块轮动]\n"
                    f"{json.dumps(context['market_themes'], ensure_ascii=False, default=str)}"
                )
            if context.get("relative_strength"):
                parts.append(
                    f"\n[个股相对基准的强弱]\n"
                    f"{json.dumps(context['relative_strength'], ensure_ascii=False, default=str)}"
                )
            if context.get("market_regime"):
                parts.append(
                    f"\n[基准指数状态]\n"
                    f"{json.dumps(context['market_regime'], ensure_ascii=False, default=str)}"
                )

        parts.append("\n请使用可用工具获取缺失的数据（如历史K线、新闻等），然后以决策仪表盘 JSON 格式输出分析结果。")
        return "\n".join(parts)
