# -*- coding: utf-8 -*-
"""
===================================
A股自选股智能分析系统 - 核心分析流水线
===================================

职责：
1. 管理整个分析流程
2. 协调数据获取、存储、搜索、分析、通知等模块
3. 实现并发控制和异常处理
4. 提供股票分析的核心功能
"""

import logging
import time
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace as dataclass_replace
from datetime import date, datetime, timedelta
from threading import Lock
from typing import List, Dict, Any, Optional, Tuple

import pandas as pd

from src.config import get_config, Config
from src.storage import DatabaseManager, get_db
from data_provider import DataFetcherManager
from data_provider.realtime_types import ChipDistribution, RealtimeSource, UnifiedRealtimeQuote
from src.analyzer import (
    GeminiAnalyzer,
    AnalysisResult,
    fill_chip_structure_if_needed,
    fill_price_position_if_needed,
    normalize_analysis_result_signals,
)
from src.data.stock_mapping import STOCK_NAME_MAP
from src.notification import NotificationService, NotificationChannel
from src.search_service import SearchService
from src.services.analysis_calibration_service import AnalysisCalibrationService
from src.services.benchmark_service import BenchmarkService
from src.enums import ReportType
from src.stock_analyzer import StockTrendAnalyzer, TrendAnalysisResult
from src.core.relative_strength import compute_relative_strength
from src.core.intraday_metrics import normalize_intraday_volume_ratio
from src.core.us_intraday_metrics import compute_daily_money_flow
from src.core.trade_plan import apply_trade_plan_fallback, build_trade_plan
from src.core.trading_calendar import get_market_for_stock, get_market_now, get_market_today, is_market_open, get_market_session, get_session_label, get_elapsed_session_minutes
from src.services.market_themes_service import get_market_themes_service
from bot.models import BotMessage


logger = logging.getLogger(__name__)


class StockAnalysisPipeline:
    """
    股票分析主流程调度器
    
    职责：
    1. 管理整个分析流程
    2. 协调数据获取、存储、搜索、分析、通知等模块
    3. 实现并发控制和异常处理
    """
    
    def __init__(
        self,
        config: Optional[Config] = None,
        max_workers: Optional[int] = None,
        source_message: Optional[BotMessage] = None,
        query_id: Optional[str] = None,
        query_source: Optional[str] = None,
        save_context_snapshot: Optional[bool] = None
    ):
        """
        初始化调度器
        
        Args:
            config: 配置对象（可选，默认使用全局配置）
            max_workers: 最大并发线程数（可选，默认从配置读取）
        """
        self.config = config or get_config()
        self.max_workers = max_workers or self.config.max_workers
        self.source_message = source_message
        self.query_id = query_id
        self.query_source = self._resolve_query_source(query_source)
        self.save_context_snapshot = (
            self.config.save_context_snapshot if save_context_snapshot is None else save_context_snapshot
        )
        
        # 初始化各模块
        self.db = get_db()
        self.fetcher_manager = DataFetcherManager()
        # 不再单独创建 akshare_fetcher，统一使用 fetcher_manager 获取增强数据
        self.trend_analyzer = StockTrendAnalyzer()  # 趋势分析器
        self.analyzer = GeminiAnalyzer()
        self.notifier = NotificationService(source_message=source_message)
        self.calibration_service = AnalysisCalibrationService(db_manager=self.db, config=self.config)
        self.benchmark_service = BenchmarkService(self.db, config=self.config)
        self._learning_refresh_lock = Lock()
        self._single_stock_notify_lock = Lock()
        
        # 初始化搜索服务
        self.search_service = None
        try:
            self.search_service = SearchService(
                bocha_keys=self.config.bocha_api_keys,
                tavily_keys=self.config.tavily_api_keys,
                anspire_keys=self.config.anspire_api_keys,
                brave_keys=self.config.brave_api_keys,
                serpapi_keys=self.config.serpapi_keys,
                minimax_keys=self.config.minimax_api_keys,
                xai_keys=self.config.xai_api_keys,
                xai_search_model=self.config.xai_search_model,
                searxng_base_urls=self.config.searxng_base_urls,
                searxng_public_instances_enabled=self.config.searxng_public_instances_enabled,
                finnhub_keys=getattr(self.config, "finnhub_api_keys", None) or None,
                news_max_age_days=self.config.news_max_age_days,
                news_strategy_profile=self.config.news_strategy_profile,
            )
        except Exception as e:
            logger.warning("搜索服务初始化失败，后续将按 fail-open 跳过情报搜索: %s", e)
        
        logger.info(f"调度器初始化完成，最大并发数: {self.max_workers}")
        logger.info("已启用趋势分析器 (MA5>MA10>MA20 多头判断)")
        # 打印实时行情/筹码配置状态
        if self.config.enable_realtime_quote:
            logger.info(f"实时行情已启用 (优先级: {self.config.realtime_source_priority})")
        else:
            logger.info("实时行情已禁用，将使用历史收盘价")
        if self.config.enable_chip_distribution:
            logger.info("筹码分布分析已启用")
        else:
            logger.info("筹码分布分析已禁用")
        if self.search_service and self.search_service.is_available:
            provider_names = [p.name for p in self.search_service._providers]
            if self.search_service._x_signal_provider:
                provider_names.append("xAI")
            logger.info(f"搜索服务已启用 ({', '.join(provider_names) or 'N/A'})")
        else:
            logger.warning("搜索服务未启用（未配置 API Key）")

    def _maybe_refresh_learning_loop(self) -> None:
        """Periodically refresh incremental backtests for the evolution loop."""
        if not getattr(self.calibration_service, "enabled", False):
            return

        interval_seconds = getattr(self.calibration_service, "refresh_interval_seconds", 0)
        now = time.time()
        last_refresh = getattr(self.calibration_service, "_last_refresh_ts", 0.0)
        if last_refresh and interval_seconds > 0 and now - last_refresh < interval_seconds:
            return

        with self._learning_refresh_lock:
            last_refresh = getattr(self.calibration_service, "_last_refresh_ts", 0.0)
            now = time.time()
            if last_refresh and interval_seconds > 0 and now - last_refresh < interval_seconds:
                if hasattr(self.calibration_service, "maybe_refresh_model"):
                    self.calibration_service.maybe_refresh_model()
                return
            self.calibration_service.maybe_refresh_backtests()
            if hasattr(self.calibration_service, "maybe_refresh_model"):
                self.calibration_service.maybe_refresh_model()

    def _send_single_stock_notification(
        self,
        result: AnalysisResult,
        report_type: ReportType,
    ) -> None:
        """Send one stock notification in a serialized path to avoid shared-notifier races."""
        if not result or not self.notifier.is_available():
            return

        lock = getattr(self, '_single_stock_notify_lock', None)
        if lock is None:
            lock = Lock()
            self._single_stock_notify_lock = lock

        with lock:
            if report_type == ReportType.FULL:
                report_content = self.notifier.generate_dashboard_report([result])
                logger.info("[%s] 使用完整报告格式", result.code)
            elif report_type == ReportType.BRIEF:
                report_content = self.notifier.generate_brief_report([result])
                logger.info("[%s] 使用简洁报告格式", result.code)
            else:
                report_content = self.notifier.generate_single_stock_report(result)
                logger.info("[%s] 使用精简报告格式", result.code)

            if self.notifier.send(report_content, email_stock_codes=[result.code]):
                logger.info("[%s] 单股推送成功", result.code)
            else:
                logger.warning("[%s] 单股推送失败", result.code)

    def _apply_result_calibration(
        self,
        result: Optional[AnalysisResult],
        *,
        stock_name: str,
        code: str,
        context_snapshot: Optional[Dict[str, Any]] = None,
    ) -> Optional[AnalysisResult]:
        """Apply history-driven calibration without breaking the main pipeline."""
        if result is None:
            return None
        # 没拿到模型结论时不要做校准：这时的信号是占位值（观望/50），
        # 校准它只会产出一条假的"校准建议"，也会污染影子对照样本。
        if not getattr(result, "success", True):
            return result

        try:
            calibrated = self.calibration_service.calibrate_result(result, context_snapshot=context_snapshot)
            info = getattr(calibrated, "calibration_info", None) or {}
            if info.get("applied"):
                logger.info(
                    "%s(%s) 回测校准已应用: %s -> %s, scope=%s, samples=%s",
                    stock_name,
                    code,
                    info.get("current_signal"),
                    info.get("suggested_signal"),
                    info.get("source_scope"),
                    info.get("samples"),
                )
        except Exception as e:
            logger.warning(f"{stock_name}({code}) 应用回测校准失败: {e}")
            calibrated = result
        return self._apply_decision_layer(
            calibrated, stock_name=stock_name, code=code, context_snapshot=context_snapshot
        )

    def _apply_decision_layer(
        self,
        result: Optional[AnalysisResult],
        *,
        stock_name: str,
        code: str,
        context_snapshot: Optional[Dict[str, Any]] = None,
    ) -> Optional[AnalysisResult]:
        """Final check after calibration (normal and Agent paths share it).

        ``DECISION_ENGINE=legacy`` (default): the v2 decision is only recorded in
        ``dashboard.decision_v2`` as a shadow for offline A/B comparison.
        ``v2``: the v2 action replaces the legacy one and the report / plan follow.
        """
        if result is None or not getattr(result, "success", True):
            return result
        try:
            from src.analyzer import _extract_known_has_position
            from src.core.decision_engine import ENGINE_V2, apply_decision, decision_engine_mode, evaluate_decision

            has_pos = _extract_known_has_position(context_snapshot)
            record = evaluate_decision(result, context_snapshot, has_position=has_pos, config=self.config)
            mode = decision_engine_mode(self.config)
            if mode == ENGINE_V2:
                before = getattr(result, "decision_type", None)
                result = apply_decision(result, record, has_position=has_pos)
                if before != getattr(result, "decision_type", None):
                    logger.info("%s(%s) 决策层 v2: %s -> %s（%s）", stock_name, code, before,
                                result.decision_type, "；".join(record.get("reasons") or []))
            else:
                if not isinstance(result.dashboard, dict):
                    result.dashboard = {}
                result.dashboard["decision_v2"] = dict(record, applied=False)
            if isinstance(result.dashboard, dict):
                from src.core.decision_prompt import prompt_version

                result.dashboard["decision_meta"] = {
                    "prompt_version": prompt_version(self.config),
                    "decision_engine": mode,
                    # 普通链快照包在 enhanced_context 里；Agent 链保存的是扁平的 initial_context
                    "chain": "normal" if isinstance((context_snapshot or {}).get("enhanced_context"), dict) else "agent",
                    "calibration_apply_enabled": getattr(self.config, "analysis_calibration_apply_enabled", False) is True,
                }
        except Exception as e:
            logger.warning(f"{stock_name}({code}) 决策层检查失败（保持原结论）: {e}")
        return result

    # 收盘后多久的日线才算"已结算"（美股 SIP 日线约在收盘后 15 分钟内定稿）
    _DAILY_SETTLE_MINUTES = 15

    def _today_bar_written_before_close(self, code: str, market: Optional[str], today: date) -> bool:
        """True when today's stored bar was written before today's close (+settle buffer).

        Such a row is a partial intraday bar (from a backtest fill, agent prefetch or an
        older version); after the close it must not satisfy the resume check.
        """
        try:
            from zoneinfo import ZoneInfo
            from src.core.trading_calendar import MARKET_TIMEZONE, _MARKET_HOURS

            if not market or get_market_session(market) not in ("post_market", "closed"):
                return False
            if get_market_today(market) != today:
                return False
            getter = getattr(self.db, "get_daily_updated_at", None)
            if getter is None:
                return False
            written_at = getter(code, today)
            if not isinstance(written_at, datetime):
                return False
            close_hours = float(_MARKET_HOURS[market]["close_end"])
            tz = ZoneInfo(MARKET_TIMEZONE[market])
            close_local = datetime.combine(today, datetime.min.time(), tzinfo=tz) + timedelta(
                hours=close_hours, minutes=self._DAILY_SETTLE_MINUTES
            )
            # updated_at 是服务器本地无时区时间
            close_server = close_local.astimezone().replace(tzinfo=None)
            written_naive = written_at.replace(tzinfo=None) if written_at.tzinfo else written_at
            return written_naive < close_server
        except Exception as exc:
            logger.debug("[%s] 今日日线写入时间校验跳过: %s", code, exc)
            return False

    def fetch_and_save_stock_data(
        self, 
        code: str,
        force_refresh: bool = False
    ) -> Tuple[bool, Optional[str]]:
        """
        获取并保存单只股票数据
        
        断点续传逻辑：
        1. 检查数据库是否已有今日数据
        2. 如果有且不强制刷新，则跳过网络请求
        3. 否则从数据源获取并保存
        
        Args:
            code: 股票代码
            force_refresh: 是否强制刷新（忽略本地缓存）
            
        Returns:
            Tuple[是否成功, 错误信息]
        """
        stock_name = code
        try:
            # 首先获取股票名称
            stock_name = self.fetcher_manager.get_stock_name(code, allow_realtime=False)

            market = get_market_for_stock(code)
            today = get_market_today(market)
            # 注意：这里用自然日 date.today() 做“断点续传”判断。
            # 若在周末/节假日/非交易日运行，或机器时区不在中国，可能出现：
            # - 数据库已有最新交易日数据但仍会重复拉取（has_today_data 返回 False）
            # - 或在跨日/时区偏移时误判“今日已有数据”
            # 这里改为“按股票所属市场本地日期”判断，降低美股/港股跨时区误判。
            
            # 断点续传检查：如果今日数据已存在，跳过
            # 例外：这根日线写入于今天收盘前（旁路补数/旧版本写入的半截 K 线），收盘后必须重新获取
            if not force_refresh and self.db.has_today_data(code, today):
                if self._today_bar_written_before_close(code, market, today):
                    logger.info(f"{stock_name}({code}) 今日日线写入于收盘前，收盘后重新获取完整日线")
                else:
                    logger.info(f"{stock_name}({code}) 今日数据已存在，跳过获取（断点续传）")
                    return True, None

            # 从数据源获取数据（拉取足够天数以支持 MA200 + 历史分析窗口）
            logger.info(f"{stock_name}({code}) 开始从数据源获取数据...")
            df, source_name = self.fetcher_manager.get_daily_data(code, days=220)

            if df is None or df.empty:
                return False, "获取数据为空"

            # 盘前/盘中拉取的日线可能带有一根当日尚未收盘的半截 K 线（仅几分钟/几小时成交量）。
            # 绝不将未收盘半截日线提前写入 stock_daily，否则收盘后 16:20 ET 的 has_today_data
            # 会误以为今日完整日线已落库而跳过刷新（盘中实时 K 线已在内存由 _augment_historical_with_realtime 动态合成）。
            # 过滤统一放在 save_daily_data(settled_only=True)，回测补数 / Agent 预取 / 基准下载共用同一规则。
            saved_count = self.db.save_daily_data(df, code, source_name, settled_only=True)
            logger.info(f"{stock_name}({code}) 数据保存成功（来源: {source_name}，新增 {saved_count} 条）")

            return True, None

        except Exception as e:
            error_msg = f"获取/保存数据失败: {str(e)}"
            logger.error(f"{stock_name}({code}) {error_msg}")
            return False, error_msg
    
    def analyze_stock(self, code: str, report_type: ReportType, query_id: str) -> Optional[AnalysisResult]:
        """
        分析单只股票（增强版：含量比、换手率、筹码分析、多维度情报）
        
        流程：
        1. 获取实时行情（量比、换手率）- 通过 DataFetcherManager 自动故障切换
        2. 获取筹码分布 - 通过 DataFetcherManager 带熔断保护
        3. 进行趋势分析（基于交易理念）
        4. 多维度情报搜索（最新消息+风险排查+业绩预期）
        5. 从数据库获取分析上下文
        6. 调用 AI 进行综合分析
        
        Args:
            query_id: 查询链路关联 id
            code: 股票代码
            report_type: 报告类型
            
        Returns:
            AnalysisResult 或 None（如果分析失败）
        """
        stock_name = code
        try:
            self._maybe_refresh_learning_loop()

            # 获取股票名称（优先从实时行情获取真实名称）
            stock_name = self.fetcher_manager.get_stock_name(code, allow_realtime=False)

            # Step 1: 获取实时行情（量比、换手率等）- 使用统一入口，自动故障切换
            realtime_quote = None
            market = get_market_for_stock(code) or "cn"
            market_session = get_market_session(market)
            try:
                realtime_quote = self.fetcher_manager.get_realtime_quote(code)
                if realtime_quote:
                    # 使用实时行情返回的真实股票名称
                    if realtime_quote.name:
                        stock_name = realtime_quote.name
                    # 兼容不同数据源的字段（有些数据源可能没有 volume_ratio）
                    volume_ratio = getattr(realtime_quote, 'volume_ratio', None)
                    turnover_rate = getattr(realtime_quote, 'turnover_rate', None)
                    session = market_session
                    session_tag = {"pre_market": "[盘前]", "trading": "[盘中]", "post_market": "[盘后]", "closed": "[休市]"}.get(session, "")
                    _price_display = round(realtime_quote.price, 4) if realtime_quote.price is not None else None
                    logger.info(f"{stock_name}({code}) 实时行情{session_tag}: 价格={_price_display}, "
                              f"量比={volume_ratio}, 换手率={turnover_rate}% "
                              f"(来源: {realtime_quote.source.value if hasattr(realtime_quote, 'source') else 'unknown'})")
                else:
                    logger.info(f"{stock_name}({code}) 实时行情获取失败或已禁用，将使用历史数据进行分析")
            except Exception as e:
                logger.warning(f"{stock_name}({code}) 获取实时行情失败: {e}")

            # 如果还是没有名称，使用代码作为名称
            if not stock_name:
                stock_name = f'股票{code}'

            # Step 1.5: 美股盘前/盘中扩展分时快照（盘前真实价格、Gap%、VWAP、同刻量比）
            extended_session: Dict[str, Any] = {}
            if market == "us" and getattr(self.config, "enable_realtime_quote", True):
                try:
                    if realtime_quote:
                        if market_session in ("trading", "post_market"):
                            prev_ref = getattr(realtime_quote, "pre_close", None)
                        elif (
                            market_session == "pre_market"
                            and getattr(realtime_quote, "open_price", None) is None
                            and getattr(realtime_quote, "pre_close", None)
                        ):
                            # Alpaca pre-market snapshot already sets price=premarket_trade & pre_close=yesterday_close
                            prev_ref = getattr(realtime_quote, "pre_close", None)
                        else:
                            prev_ref = (
                                getattr(realtime_quote, "price", None)
                                or getattr(realtime_quote, "pre_close", None)
                            )
                    else:
                        prev_ref = None
                    raw_ext = self.fetcher_manager.get_us_extended_session(code, prev_close=prev_ref)
                    if isinstance(raw_ext, dict) and raw_ext:
                        extended_session = raw_ext
                        realtime_quote = self._apply_us_extended_to_quote(
                            code=code,
                            stock_name=stock_name,
                            market_session=market_session,
                            realtime_quote=realtime_quote,
                            extended_session=extended_session,
                        )
                        if market_session == "pre_market" and extended_session.get("has_premarket"):
                            logger.info(
                                "%s(%s) 美股盘前扩展快照: 盘前价=%s, 昨收=%s, Gap=%s%%, 盘前VWAP=%s, 同刻量比=%s (来源: %s)",
                                stock_name,
                                code,
                                extended_session.get("premarket_price"),
                                extended_session.get("prev_regular_close"),
                                extended_session.get("premarket_gap_pct"),
                                extended_session.get("premarket_vwap"),
                                extended_session.get("premarket_rvol"),
                                extended_session.get("source") or extended_session.get("data_source") or "5m",
                            )
                        elif market_session == "trading" and extended_session.get("has_regular"):
                            logger.info(
                                "%s(%s) 美股盘中扩展快照: 现价=%s, 日内VWAP=%s, 同刻量比=%s (来源: %s)",
                                stock_name,
                                code,
                                extended_session.get("regular_price"),
                                extended_session.get("intraday_vwap"),
                                extended_session.get("intraday_rvol"),
                                extended_session.get("source") or extended_session.get("data_source") or "5m",
                            )
                        elif market_session == "post_market" and (
                            extended_session.get("has_regular") or extended_session.get("has_postmarket")
                        ):
                            logger.info(
                                "%s(%s) 美股盘后扩展快照: 收盘=%s, 盘后价=%s, 日内VWAP=%s, 全天量比=%s (来源: %s)",
                                stock_name,
                                code,
                                extended_session.get("regular_price"),
                                extended_session.get("postmarket_price"),
                                extended_session.get("intraday_vwap"),
                                extended_session.get("intraday_rvol"),
                                extended_session.get("source") or extended_session.get("data_source") or "5m",
                            )
                except Exception as exc:
                    logger.debug("[%s] 获取美股盘前/盘中扩展快照失败: %s", code, exc)

            # Step 2: 获取筹码分布 - 使用统一入口，带熔断保护
            chip_data = None
            try:
                chip_data = self.fetcher_manager.get_chip_distribution(code)
                if chip_data:
                    logger.info(f"{stock_name}({code}) 筹码分布: 获利比例={chip_data.profit_ratio:.1%}, "
                              f"90%集中度={chip_data.concentration_90:.2%}")
                else:
                    logger.debug(f"{stock_name}({code}) 筹码分布获取失败或已禁用")
            except Exception as e:
                logger.warning(f"{stock_name}({code}) 获取筹码分布失败: {e}")

            # If agent mode is explicitly enabled, or specific agent skills are configured, use the Agent analysis pipeline.
            # NOTE: use config.agent_mode (explicit opt-in) instead of
            # config.is_agent_available() so that users who only configured an
            # API Key for the traditional analysis path are not silently
            # switched to Agent mode (which is slower and more expensive).
            use_agent = getattr(self.config, 'agent_mode', False)
            if not use_agent:
                # Auto-enable agent mode when specific skills are configured (e.g., scheduled task with strategy)
                configured_skills = getattr(self.config, 'agent_skills', [])
                if configured_skills and configured_skills != ['all']:
                    use_agent = True
                    logger.info(f"{stock_name}({code}) Auto-enabled agent mode due to configured skills: {configured_skills}")

            # Step 2.5: 基本面能力聚合（统一入口，异常降级）
            # - 失败时返回 partial/failed，不影响既有技术面/新闻链路
            # - 关闭开关时仍返回 not_supported 结构
            fundamental_context = None
            try:
                budget_sec = getattr(self.config, 'fundamental_stage_timeout_seconds', 1.5)
                try:
                    fundamental_context = self.fetcher_manager.get_fundamental_context(
                        code,
                        budget_seconds=budget_sec,
                        realtime_quote=realtime_quote,
                    )
                except TypeError:
                    fundamental_context = self.fetcher_manager.get_fundamental_context(
                        code,
                        budget_seconds=budget_sec,
                    )
            except Exception as e:
                logger.warning(f"{stock_name}({code}) 基本面聚合失败: {e}")
                fundamental_context = self.fetcher_manager.build_failed_fundamental_context(code, str(e))

            # P0: write-only snapshot, fail-open, no read dependency on this table.
            try:
                self.db.save_fundamental_snapshot(
                    query_id=query_id,
                    code=code,
                    payload=fundamental_context,
                    source_chain=fundamental_context.get("source_chain", []),
                    coverage=fundamental_context.get("coverage", {}),
                )
            except Exception as e:
                logger.debug(f"{stock_name}({code}) 基本面快照写入失败: {e}")

            # Step 2.6: 市场热点 / 板块轮动（按市场缓存，失败不影响主流程）
            try:
                market_themes = get_market_themes_service().get_snapshot(market)
            except Exception as e:
                logger.debug(f"{stock_name}({code}) 市场热点获取失败: {e}")
                market_themes = {"status": "not_supported", "market": market, "reason": str(e)}

            # Step 2.7: 用户真实持仓状态 + 美股期权墙/宏观/Finnhub机构信号/社交反指（fail-open）
            spot_ref = getattr(realtime_quote, "price", None) if realtime_quote else None
            sector_hint_val = self._extract_sector_hint(fundamental_context)
            position_context = self._resolve_position_context(
                code,
                current_price=spot_ref,
                sector_hint=sector_hint_val,
            )
            options_positioning: Dict[str, Any] = {}
            us_macro_context: Dict[str, Any] = {}
            institutional_signals: Dict[str, Any] = {}
            social_sentiment: Dict[str, Any] = {}
            if market == "us":
                try:
                    if not SearchService.is_index_or_etf(code, stock_name):
                        raw_opt = self.fetcher_manager.get_us_options_positioning(code, spot_price=spot_ref)
                        if isinstance(raw_opt, dict):
                            options_positioning = raw_opt
                except Exception as exc:
                    logger.debug("[%s] 期权多空墙获取失败: %s", code, exc)
                try:
                    raw_macro = self.fetcher_manager.get_us_macro_and_index_context()
                    if isinstance(raw_macro, dict):
                        us_macro_context = raw_macro
                except Exception as exc:
                    logger.debug("[%s] 美股宏观快照获取失败: %s", code, exc)
                try:
                    if not SearchService.is_index_or_etf(code, stock_name):
                        raw_inst = self.fetcher_manager.get_us_institutional_signals(code)
                        if isinstance(raw_inst, dict):
                            institutional_signals = raw_inst
                except Exception as exc:
                    logger.debug("[%s] Finnhub 机构信号获取失败: %s", code, exc)
                try:
                    if not SearchService.is_index_or_etf(code, stock_name):
                        raw_soc = self.fetcher_manager.get_us_social_sentiment(code)
                        if isinstance(raw_soc, dict):
                            social_sentiment = raw_soc
                except Exception as exc:
                    logger.debug("[%s] 社交舆情反指获取失败: %s", code, exc)

            # 基准状态在 Agent / 标准链之前算一次，供两条路径与相对强弱共用
            analysis_date = get_market_today(market)
            before_regular_open = self._is_before_regular_open(market, analysis_date, market_session)
            market_regime: Dict[str, Any] = {}
            try:
                if market in ("us", "hk"):
                    # Fetch ~380 calendar days (~260 trading bars) so SPY/2800.HK MA200 is available immediately
                    self.benchmark_service.ensure(
                        market,
                        analysis_date - timedelta(days=380),
                        analysis_date,
                    )
            except Exception as exc:
                logger.debug("[%s] 基准数据补齐失败: %s", code, exc)
            try:
                live_bench_price = None
                if market == "us" and isinstance(us_macro_context, dict):
                    bench_sym = (self.benchmark_service.code_for("us") or "SPY").upper()
                    idx_map = us_macro_context.get("indices") if isinstance(us_macro_context.get("indices"), dict) else {}
                    bench_info = idx_map.get(bench_sym) if isinstance(idx_map.get(bench_sym), dict) else {}
                    live_bench_price = bench_info.get("price")
                market_regime = self.benchmark_service.snapshot(
                    market,
                    analysis_date,
                    live_price=live_bench_price,
                )
                # Reconcile MarketThemesService SPY risk_on when its cached daily bar lagged behind live SPY
                # (strictly require ma200 is not None so <200-bar partial caches never clobber 1y themes)
                if (
                    market == "us"
                    and isinstance(market_themes, dict)
                    and market_themes.get("status") in ("ok", "partial")
                    and market_regime.get("ma200") is not None
                ):
                    live_spy_ok = bool(market_regime.get("above_ma200")) and (
                        market_regime.get("above_ma50") is not False
                    )
                    if live_spy_ok != bool(market_themes.get("risk_on")):
                        market_themes = dict(market_themes)
                        market_themes["risk_on"] = live_spy_ok
                        old_summary = str(market_themes.get("summary") or "")
                        if old_summary:
                            if live_spy_ok:
                                market_themes["summary"] = old_summary.replace(
                                    "risk-off / 震荡（指数未同时站上 MA50 与 MA200）",
                                    "risk-on（指数在 MA50/MA200 上方）",
                                )
                            else:
                                market_themes["summary"] = old_summary.replace(
                                    "risk-on（指数在 MA50/MA200 上方）",
                                    "risk-off / 震荡（指数未同时站上 MA50 与 MA200）",
                                )
                        new_benches = []
                        for brow in market_themes.get("benchmarks") or []:
                            if isinstance(brow, dict) and str(brow.get("symbol") or "").upper() == "SPY":
                                brow = dict(brow)
                                brow["above_ma200"] = bool(market_regime.get("above_ma200"))
                                if market_regime.get("above_ma50") is not None:
                                    brow["above_ma50"] = bool(market_regime.get("above_ma50"))
                            new_benches.append(brow)
                        market_themes["benchmarks"] = new_benches
            except Exception as exc:
                logger.debug("[%s] 基准状态获取失败: %s", code, exc)

            # Step 3: 趋势分析（基于交易理念）— 在 Agent 分支之前执行，供两条路径共用
            trend_result: Optional[TrendAnalysisResult] = None
            try:
                end_date = get_market_today(get_market_for_stock(code))
                # 480 个自然日 ≈ 320 个交易日，保证 MA200 可计算
                start_date = end_date - timedelta(days=480)
                historical_bars = self.db.get_data_range(code, start_date, end_date)
                if historical_bars:
                    df = pd.DataFrame([bar.to_dict() for bar in historical_bars])
                    # Issue #234: Augment with realtime for intraday MA calculation.
                    # Unified freshness guard prevents duplicating T-1 bar on overnight/pre-open/weekend runs.
                    last_bar_dict = historical_bars[-1].to_dict() if historical_bars else None
                    prev_bar_dict = historical_bars[-2].to_dict() if len(historical_bars) >= 2 else None
                    last_bar_iso = str((last_bar_dict or {}).get("date") or "")[:10]
                    allow_augment = bool(self.config.enable_realtime_quote and realtime_quote)
                    is_new_day_for_trend = bool(last_bar_iso and last_bar_iso < end_date.isoformat())
                    if allow_augment:
                        allow_augment = self._can_inject_realtime_as_today(
                            market=market,
                            market_today_date=end_date,
                            market_session=market_session,
                            before_regular_open=before_regular_open,
                            is_new_trading_day=is_new_day_for_trend,
                            realtime_quote=realtime_quote,
                            extended_session=extended_session,
                            orig_today=last_bar_dict,
                            orig_yesterday=prev_bar_dict,
                        )
                    if allow_augment:
                        df = self._augment_historical_with_realtime(df, realtime_quote, code)
                    # When DB still ends at T-1 and realtime_quote comes from Alpaca single-venue IEX (~2.5% share),
                    # never compare unsettled single-venue volume against 5-day consolidated SIP history.
                    has_unsettled_iex_vol = bool(
                        allow_augment
                        and is_new_day_for_trend
                        and getattr(realtime_quote, "source", None) == RealtimeSource.ALPACA
                    )
                    intraday_bar = self._is_intraday_bar(df, code, market_session) or has_unsettled_iex_vol
                    trend_result = self.trend_analyzer.analyze(
                        df, code, stock_name, intraday=intraday_bar
                    )
                    logger.info(f"{stock_name}({code}) 趋势分析: {trend_result.trend_status.value}, "
                              f"买入信号={trend_result.buy_signal.value}, 评分={trend_result.signal_score}")
            except Exception as e:
                logger.warning(f"{stock_name}({code}) 趋势分析失败: {e}", exc_info=True)

            market_intel_summary: Dict[str, Any] = {}
            try:
                if self.search_service:
                    market_intel_summary = self.search_service.build_market_intel_summary(
                        code,
                        stock_name,
                        {},
                    )
            except Exception as e:
                logger.debug(f"{stock_name}({code}) 构建市场摘要失败，使用兜底标签: {e}")
            if not isinstance(market_intel_summary, dict):
                market_tag = get_market_for_stock(code) or "cn"
                market_intel_summary = {
                    "market": market_tag,
                    "market_label": {
                        "cn": "A股",
                        "hk": "港股",
                        "us": "美股",
                    }.get(market_tag, market_tag),
                }

            # Step 4: 多维度情报搜索（最新消息+风险排查+业绩预期）
            news_context = None
            intel_results: Dict[str, Any] = {}
            if self.search_service and self.search_service.can_run_comprehensive_intel(code):
                logger.info(f"{stock_name}({code}) 开始多维度情报搜索...")
                try:
                    sector_hint = self._extract_sector_hint(fundamental_context)
                    if sector_hint:
                        try:
                            intel_results = self.search_service.search_comprehensive_intel(
                                stock_code=code,
                                stock_name=stock_name,
                                max_searches=9,
                                sector_hint=sector_hint,
                            )
                        except TypeError:
                            intel_results = self.search_service.search_comprehensive_intel(
                                stock_code=code,
                                stock_name=stock_name,
                                max_searches=9,
                            )
                    else:
                        intel_results = self.search_service.search_comprehensive_intel(
                            stock_code=code,
                            stock_name=stock_name,
                            max_searches=9,
                        )

                    if isinstance(intel_results, dict) and intel_results:
                        market_intel_summary = self.search_service.build_market_intel_summary(
                            code,
                            stock_name,
                            intel_results,
                        )
                        news_context = self.search_service.format_intel_report(
                            intel_results,
                            stock_name,
                        )
                        total_results = sum(
                            len(r.results) for r in intel_results.values() if r.success
                        )
                        logger.info(f"{stock_name}({code}) 情报搜索完成: 共 {total_results} 条结果")
                        logger.debug(f"{stock_name}({code}) 情报搜索结果:\n{news_context}")

                        try:
                            query_context = self._build_query_context(query_id=query_id)
                            for dim_name, response in intel_results.items():
                                if response and response.success and response.results:
                                    self.db.save_news_intel(
                                        code=code,
                                        name=stock_name,
                                        dimension=dim_name,
                                        query=response.query,
                                        response=response,
                                        query_context=query_context
                                    )
                        except Exception as e:
                            logger.warning(f"{stock_name}({code}) 保存新闻情报失败: {e}")
                    else:
                        intel_results = {}
                except Exception as e:
                    logger.warning(f"{stock_name}({code}) 多维度情报搜索失败: {e}")
            else:
                logger.info(f"{stock_name}({code}) 无可用情报源，跳过情报搜索")

            if use_agent:
                logger.info(f"{stock_name}({code}) 启用 Agent 模式进行分析")
                return self._analyze_with_agent(
                    code,
                    report_type,
                    query_id,
                    stock_name,
                    realtime_quote,
                    chip_data,
                    fundamental_context,
                    trend_result,
                    market_context=market_intel_summary,
                    news_context=news_context,
                    intel_results=intel_results,
                    market_regime=market_regime,
                    market_themes=market_themes,
                    extended_session=extended_session,
                    options_positioning=options_positioning,
                    us_macro_context=us_macro_context,
                    position_context=position_context,
                    institutional_signals=institutional_signals,
                    social_sentiment=social_sentiment,
                    market_session=market_session,
                    before_regular_open=before_regular_open,
                )

            # Step 5: 获取分析上下文（技术面数据 + 历史K线）
            history_days = getattr(self.config, 'analysis_history_days', 60)
            context = self.db.get_analysis_context(code, target_date=analysis_date, history_days=history_days)
            # 分析日期是“这次判断发生在哪一天”；context['date'] 是最后一根 K 线的日期。
            # 两者必须分开，否则数据一过期，报告就会把旧 K 线日期写成分析日期。
            if context is not None:
                context['analysis_date'] = analysis_date.isoformat()

            if context is None:
                logger.warning(f"{stock_name}({code}) 无法获取历史行情数据，将仅基于新闻和实时行情分析")
                market_today = get_market_today(get_market_for_stock(code))
                context = {
                    'code': code,
                    'stock_name': stock_name,
                    'date': market_today.isoformat(),
                    'analysis_date': market_today.isoformat(),
                    'data_missing': True,
                    'today': {},
                    'yesterday': {}
                }
            
            # Step 6: 增强上下文数据（添加实时行情、筹码、趋势分析结果、股票名称）
            enhanced_context = self._enhance_context(
                context, 
                realtime_quote, 
                chip_data,
                trend_result,
                stock_name,  # 传入股票名称
                fundamental_context,
                market_context=market_intel_summary,
                market_regime=market_regime,
                market_themes=market_themes,
                extended_session=extended_session,
                options_positioning=options_positioning,
                us_macro_context=us_macro_context,
                position_context=position_context,
                institutional_signals=institutional_signals,
                social_sentiment=social_sentiment,
                market_session=market_session,
                before_regular_open=before_regular_open,
            )
            
            # Step 7: 调用 AI 分析（传入增强的上下文和新闻）
            result = self.analyzer.analyze(enhanced_context, news_context=news_context)
            if result:
                result.market_themes = market_themes

            # Step 7.5: 填充分析时的价格信息到 result
            if result:
                result.query_id = query_id
                result.analysis_date = analysis_date.isoformat()
                result.data_date = enhanced_context.get('date') or context.get('date')
                realtime_data = enhanced_context.get('realtime', {})
                result.current_price = realtime_data.get('price')
                result.change_pct = realtime_data.get('change_pct')

            # Step 7.6: chip_structure fallback (Issue #589)
            if result and chip_data:
                fill_chip_structure_if_needed(result, chip_data)

            # Step 7.7: price_position fallback
            if result:
                fill_price_position_if_needed(result, trend_result, realtime_quote)

            context_snapshot = self._build_context_snapshot(
                enhanced_context=enhanced_context,
                news_content=news_context,
                realtime_quote=realtime_quote,
                chip_data=chip_data,
            )

            # Step 7.8: 历史回测校准（普通分析链）
            result = self._apply_result_calibration(
                result,
                stock_name=stock_name,
                code=code,
                context_snapshot=context_snapshot,
            )

            # Step 8: 保存分析历史记录
            # 与 Agent 链保持一致：LLM 失败时 result 只是占位默认值
            # （50 / 持有 / 成功后无 model_used），不该进 Web 历史与回测样本。
            if result and not result.success:
                logger.error(
                    "%s(%s) 分析未成功（%s），本轮不写入分析历史",
                    stock_name,
                    code,
                    result.error_message or "未知原因",
                )
            if result and result.success:
                try:
                    saved = self.db.save_analysis_history(
                        result=result,
                        query_id=query_id,
                        report_type=report_type.value,
                        news_content=news_context,
                        context_snapshot=context_snapshot,
                        save_snapshot=self.save_context_snapshot,
                        strategy_id=None,
                    )
                    if not saved:
                        logger.error(
                            "%s(%s) 分析结果未写入数据库：本次结果不会进入回测/学习",
                            stock_name,
                            code,
                        )
                        note = "本次分析结果未写入数据库，无法参与回测校准。"
                        result.risk_warning = f"{result.risk_warning} {note}".strip()
                except Exception as e:
                    logger.warning(f"{stock_name}({code}) 保存分析历史失败: {e}")
                self._maybe_register_intraday_watch(
                    code,
                    stock_name,
                    result,
                    market,
                    intel_results=intel_results,
                )

            return result

        except Exception as e:
            logger.error(f"{stock_name}({code}) 分析失败: {e}")
            logger.exception(f"{stock_name}({code}) 详细错误信息:")
            return None
    
    def _enhance_context(
        self,
        context: Dict[str, Any],
        realtime_quote,
        chip_data: Optional[ChipDistribution],
        trend_result: Optional[TrendAnalysisResult],
        stock_name: str = "",
        fundamental_context: Optional[Dict[str, Any]] = None,
        market_context: Optional[Dict[str, Any]] = None,
        market_regime: Optional[Dict[str, Any]] = None,
        market_themes: Optional[Dict[str, Any]] = None,
        extended_session: Optional[Dict[str, Any]] = None,
        options_positioning: Optional[Dict[str, Any]] = None,
        us_macro_context: Optional[Dict[str, Any]] = None,
        position_context: Optional[Dict[str, Any]] = None,
        institutional_signals: Optional[Dict[str, Any]] = None,
        social_sentiment: Optional[Dict[str, Any]] = None,
        market_session: Optional[str] = None,
        before_regular_open: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """
        增强分析上下文
        
        将实时行情、筹码分布、趋势分析结果、股票名称添加到上下文中
        
        Args:
            context: 原始上下文
            realtime_quote: 实时行情数据（UnifiedRealtimeQuote 或 None）
            chip_data: 筹码分布数据
            trend_result: 趋势分析结果
            stock_name: 股票名称
            
        Returns:
            增强后的上下文
        """
        enhanced = context.copy()
        
        # 添加股票名称
        if stock_name:
            enhanced['stock_name'] = stock_name
        elif realtime_quote and getattr(realtime_quote, 'name', None):
            enhanced['stock_name'] = realtime_quote.name
        
        market_for_code = get_market_for_stock(context.get('code', '')) or "cn"
        eff_session_for_today = market_session or get_market_session(market_for_code)
        market_today_date = get_market_now(market_for_code).date()
        market_today_iso = market_today_date.isoformat()
        orig_date_iso = str(context.get('date') or '')[:10]
        is_new_trading_day = bool(orig_date_iso and orig_date_iso < market_today_iso)
        orig_today_for_guard = enhanced.get('today') if isinstance(enhanced.get('today'), dict) else None
        orig_yest_for_guard = enhanced.get('yesterday') if isinstance(enhanced.get('yesterday'), dict) else None
        quote_is_fresh_for_today = (
            self._can_inject_realtime_as_today(
                market=market_for_code,
                market_today_date=market_today_date,
                market_session=eff_session_for_today,
                before_regular_open=before_regular_open,
                is_new_trading_day=is_new_trading_day,
                realtime_quote=realtime_quote,
                extended_session=extended_session,
                orig_today=orig_today_for_guard,
                orig_yesterday=orig_yest_for_guard,
            )
            if realtime_quote is not None
            else False
        )
        effective_realtime_quote = realtime_quote if (not is_new_trading_day or quote_is_fresh_for_today) else None

        # 添加实时行情（仅在非过期重放时注入，避免跨夜/开盘前把昨日收盘伪装成今日实时）
        if effective_realtime_quote:
            volume_ratio = getattr(effective_realtime_quote, 'volume_ratio', None)
            enhanced['realtime'] = {
                'name': getattr(effective_realtime_quote, 'name', ''),
                'price': getattr(effective_realtime_quote, 'price', None),
                'change_pct': getattr(effective_realtime_quote, 'change_pct', None),
                'volume_ratio': volume_ratio,
                'volume_ratio_desc': self._describe_volume_ratio(volume_ratio) if volume_ratio else '无数据',
                'turnover_rate': getattr(effective_realtime_quote, 'turnover_rate', None),
                'pe_ratio': getattr(effective_realtime_quote, 'pe_ratio', None),
                'pb_ratio': getattr(effective_realtime_quote, 'pb_ratio', None),
                'total_mv': getattr(effective_realtime_quote, 'total_mv', None),
                'circ_mv': getattr(effective_realtime_quote, 'circ_mv', None),
                'change_60d': getattr(effective_realtime_quote, 'change_60d', None),
                'source': getattr(effective_realtime_quote, 'source', None),
            }
            enhanced['realtime'] = {k: v for k, v in enhanced['realtime'].items() if v is not None}
        
        # 添加筹码分布
        if chip_data:
            current_price = getattr(realtime_quote, 'price', 0) if realtime_quote else 0
            enhanced['chip'] = {
                'profit_ratio': chip_data.profit_ratio,
                'avg_cost': chip_data.avg_cost,
                'concentration_90': chip_data.concentration_90,
                'concentration_70': chip_data.concentration_70,
                'chip_status': chip_data.get_chip_status(current_price or 0),
            }
        
        # 添加趋势分析结果
        if trend_result:
            enhanced['trend_analysis'] = {
                'trend_status': trend_result.trend_status.value,
                'ma_alignment': trend_result.ma_alignment,
                'trend_strength': trend_result.trend_strength,
                'bias_ma5': trend_result.bias_ma5,
                'bias_ma10': trend_result.bias_ma10,
                'volume_status': trend_result.volume_status.value,
                'volume_ratio_5d': trend_result.volume_ratio_5d,
                'volume_trend': trend_result.volume_trend,
                'buy_signal': trend_result.buy_signal.value,
                'signal_score': trend_result.signal_score,
                'signal_reasons': trend_result.signal_reasons,
                'risk_factors': trend_result.risk_factors,
            }

        # Issue #234: Override today with realtime OHLC + trend MA for intraday analysis
        # Guard: trend_result.ma5 > 0 ensures MA calculation succeeded (data sufficient)
        if effective_realtime_quote and trend_result and trend_result.ma5 > 0:
            price = getattr(effective_realtime_quote, 'price', None)
            if price is not None and price > 0:
                orig_today = enhanced.get('today') if isinstance(enhanced.get('today'), dict) else {}
                prev_yesterday = enhanced.get('yesterday') if isinstance(enhanced.get('yesterday'), dict) else {}
                if is_new_trading_day:
                    # Drop T-1/T-2 ratios pre-computed by storage.get_analysis_context so stale ratios
                    # never leak when today's quote has partial/missing volume.
                    enhanced.pop('volume_change_ratio', None)
                    enhanced.pop('price_change_ratio', None)
                    self._promote_prior_bar_to_yesterday_and_history(
                        enhanced,
                        orig_today=orig_today,
                        prev_yesterday=prev_yesterday,
                        orig_date_iso=orig_date_iso,
                    )

                quote_pre_close = getattr(effective_realtime_quote, 'pre_close', None)
                yesterday_close = None
                if quote_pre_close is not None and quote_pre_close > 0:
                    yesterday_close = quote_pre_close
                elif enhanced.get('yesterday') and isinstance(enhanced['yesterday'], dict):
                    yesterday_close = enhanced['yesterday'].get('close')
                if is_new_trading_day and yesterday_close is not None:
                    if not isinstance(enhanced.get('yesterday'), dict):
                        enhanced['yesterday'] = {'close': yesterday_close}
                    elif enhanced['yesterday'].get('close') is None:
                        enhanced['yesterday'] = {**enhanced['yesterday'], 'close': yesterday_close}

                raw_open = getattr(effective_realtime_quote, 'open_price', None)
                if eff_session_for_today == "pre_market":
                    open_p = raw_open if (raw_open is not None and raw_open > 0) else None
                else:
                    open_p = (
                        raw_open
                        or yesterday_close
                        or (orig_today.get('open') if not is_new_trading_day else None)
                        or price
                    )
                raw_high = getattr(effective_realtime_quote, 'high', None)
                raw_low = getattr(effective_realtime_quote, 'low', None)
                anchors = [float(price)] + ([float(open_p)] if (open_p is not None and open_p > 0) else [])
                high_p = max([float(raw_high)] + anchors) if (raw_high is not None and raw_high > 0) else max(anchors)
                low_p = min([float(raw_low)] + anchors) if (raw_low is not None and raw_low > 0) else min(anchors)
                is_alpaca_iex_quote = (
                    getattr(effective_realtime_quote, 'source', None) == RealtimeSource.ALPACA
                )
                vol = getattr(effective_realtime_quote, 'volume', None)
                amt = getattr(effective_realtime_quote, 'amount', None)
                if is_alpaca_iex_quote:
                    if not is_new_trading_day:
                        # Settled daily bar in DB comes from consolidated SIP / full-market feed;
                        # never overwrite it with Alpaca snapshot's single-venue IEX (~2.5% share) volume.
                        if orig_today.get('volume') is not None and float(orig_today.get('volume') or 0) > 0:
                            vol = orig_today.get('volume')
                        if orig_today.get('amount') is not None and float(orig_today.get('amount') or 0) > 0:
                            amt = orig_today.get('amount')
                    elif eff_session_for_today != "pre_market":
                        # DB has not settled today's SIP daily bar yet; omit 2.5%-share IEX volume
                        # rather than misrepresenting it as full-market daily volume.
                        vol = None
                        amt = None
                pct = getattr(effective_realtime_quote, 'change_pct', None)
                if pct is None and yesterday_close is not None:
                    try:
                        yc_f = float(yesterday_close)
                        if yc_f > 0:
                            pct = round((float(price) - yc_f) / yc_f * 100.0, 2)
                    except (TypeError, ValueError):
                        pass
                realtime_today = {
                    'close': price,
                    'open': open_p,
                    'high': high_p,
                    'low': low_p,
                    'ma5': trend_result.ma5,
                    'ma10': trend_result.ma10,
                    'ma20': trend_result.ma20,
                    'ma50': trend_result.ma50,
                    'ma60': trend_result.ma60,
                    'ma200': trend_result.ma200,
                }
                if vol is not None:
                    realtime_today['volume'] = vol
                if amt is not None:
                    realtime_today['amount'] = amt
                if pct is not None:
                    realtime_today['pct_chg'] = pct
                if not is_new_trading_day:
                    for k, v in orig_today.items():
                        if k not in realtime_today and v is not None:
                            realtime_today[k] = v
                enhanced['today'] = realtime_today
                enhanced['quote_injected'] = True
                # 仅标记：开/高/低是否由数据源真实给出（缺失时上面用最新价/昨收合成占位），供展示层标 N/A，不改任何数值
                open_is_real = bool(raw_open is not None and raw_open > 0)
                # 高/低只有在最终取值来自真实数据（数据源高低点、最新价或真实开盘价）时才算可用；
                # 若被用昨收合成的开盘价顶替，则同样视为数据源未提供
                real_anchors = [float(price)] + ([float(raw_open)] if open_is_real else [])
                high_is_real = bool(raw_high is not None and raw_high > 0) and any(
                    abs(high_p - a) < 1e-9 for a in real_anchors + [float(raw_high)]
                )
                low_is_real = bool(raw_low is not None and raw_low > 0) and any(
                    abs(low_p - a) < 1e-9 for a in real_anchors + [float(raw_low)]
                )
                enhanced['quote_ohlc_available'] = {'open': open_is_real, 'high': high_is_real, 'low': low_is_real}
                enhanced['ma_status'] = self._compute_ma_status(
                    price, trend_result.ma5, trend_result.ma10, trend_result.ma20
                )
                enhanced['date'] = market_today_iso
                if yesterday_close is not None:
                    try:
                        yc = float(yesterday_close)
                        if yc > 0:
                            enhanced['price_change_ratio'] = round(
                                (price - yc) / yc * 100, 2
                            )
                    except (TypeError, ValueError):
                        pass
                # Full-day volume_change_ratio is only meaningful after regular close when both
                # today and yesterday volumes share the same consolidated market venue (skip when
                # an unsettled Alpaca IEX quote would divide ~2.5% IEX volume by 100% SIP volume).
                if (
                    vol is not None
                    and not (is_new_trading_day and is_alpaca_iex_quote)
                    and eff_session_for_today not in ("pre_market", "trading")
                    and enhanced.get('yesterday')
                ):
                    yest_vol = enhanced['yesterday'].get('volume') if isinstance(
                        enhanced['yesterday'], dict
                    ) else None
                    if yest_vol is not None:
                        try:
                            yv = float(yest_vol)
                            if yv > 0:
                                enhanced['volume_change_ratio'] = round(
                                    float(vol) / yv, 2
                                )
                        except (TypeError, ValueError):
                            pass

        # 趋势结果里的均线是本地重算的，比数据库里可能为空的 ma5/ma10/ma20 更可靠
        if trend_result and trend_result.ma5 > 0:
            today_block = enhanced.get('today')
            if isinstance(today_block, dict):
                for key, value in (
                    ('ma5', trend_result.ma5),
                    ('ma10', trend_result.ma10),
                    ('ma20', trend_result.ma20),
                    ('ma50', trend_result.ma50),
                    ('ma60', trend_result.ma60),
                    ('ma200', trend_result.ma200),
                ):
                    if today_block.get(key) is None and value:
                        today_block[key] = value

        # ETF/index flag for analyzer prompt (Fixes #274)
        enhanced['is_index_etf'] = SearchService.is_index_or_etf(
            context.get('code', ''), enhanced.get('stock_name', stock_name)
        )

        # Expose news search window so downstream consumers can align date ranges
        if self.search_service is not None:
            enhanced['news_window_days'] = getattr(self.search_service, 'news_window_days', 3)

        market_tag = get_market_for_stock(context.get('code', '')) or "cn"
        fallback_market_context = {
            "market": market_tag,
            "market_label": {
                "cn": "A股",
                "hk": "港股",
                "us": "美股",
            }.get(market_tag, market_tag),
        }
        enhanced["market_context"] = (
            market_context
            if isinstance(market_context, dict) and market_context.get("market")
            else fallback_market_context
        )
        enhanced["market"] = enhanced["market_context"].get("market", market_tag)

        # 基准指数状态（SPY/2800.HK）：风险偏好与中期趋势
        enhanced["market_regime"] = market_regime if isinstance(market_regime, dict) else {}

        # Improvement 3+4: inject market session label so LLM & BacktestService know exact data timeliness
        effective_session = market_session or get_market_session(market_tag)
        enhanced["session_label"] = get_session_label(market_tag)
        enhanced["market_session"] = effective_session
        enhanced["is_intraday"] = effective_session == "trading"
        if before_regular_open is not None:
            enhanced["before_regular_open"] = bool(before_regular_open)
        else:
            enhanced["before_regular_open"] = effective_session == "pre_market"

        # P0: append unified fundamental block; keep as additional context only
        enhanced["fundamental_context"] = (
            fundamental_context
            if isinstance(fundamental_context, dict)
            else self.fetcher_manager.build_failed_fundamental_context(
                context.get("code", ""),
                "invalid fundamental context",
            )
        )

        # 市场热点与相对强弱：把"个股 vs 市场"的信息一并喂给模型
        enhanced["market_themes"] = market_themes if isinstance(market_themes, dict) else {}
        enhanced["relative_strength"] = self._compute_relative_strength(
            enhanced, effective_realtime_quote, market_regime
        )
        enhanced["money_flow"] = compute_daily_money_flow(enhanced.get("history") or [])
        enhanced["extended_session"] = extended_session if isinstance(extended_session, dict) else {}
        enhanced["options_positioning"] = options_positioning if isinstance(options_positioning, dict) else {}
        enhanced["us_macro_context"] = us_macro_context if isinstance(us_macro_context, dict) else {}
        enhanced["position_context"] = position_context if isinstance(position_context, dict) else {}
        enhanced["institutional_signals"] = institutional_signals if isinstance(institutional_signals, dict) else {}
        enhanced["social_sentiment"] = social_sentiment if isinstance(social_sentiment, dict) else {}

        # 美股盘前/盘中同刻量比（5分钟历史同刻口径，始终优于昨日静态全天量比）
        ext = enhanced["extended_session"]
        ext_rvol = ext.get("intraday_rvol") if ext.get("has_regular") else ext.get("premarket_rvol")
        if ext_rvol is not None:
            enhanced["intraday_volume_ratio"] = ext_rvol
            rt_block = enhanced.get("realtime")
            if isinstance(rt_block, dict):
                rt_block["volume_ratio"] = ext_rvol
                rt_block["volume_ratio_desc"] = self._describe_volume_ratio(ext_rvol)
            tr_block = enhanced.get("trend_analysis")
            if isinstance(tr_block, dict):
                tr_block["volume_ratio_5d"] = ext_rvol

        # 盘中量比兜底：实时行情可能没有 volume_ratio，但通常有累计成交量。
        # 用前 5 日均量 + 已开市分钟数折算，避免整段盘中都显示"量能未知"。
        self._apply_intraday_volume_ratio(enhanced, effective_realtime_quote, market_tag)

        return enhanced

    def _apply_intraday_volume_ratio(
        self,
        enhanced: Dict[str, Any],
        realtime_quote: Any,
        market: str,
    ) -> None:
        if not enhanced.get("is_intraday"):
            return
        if enhanced.get("intraday_volume_ratio") is not None:
            return
        today = enhanced.get("today") if isinstance(enhanced.get("today"), dict) else {}
        volume = getattr(realtime_quote, "volume", None) if realtime_quote else None
        if not volume:
            volume = today.get("volume")
        history = enhanced.get("history") if isinstance(enhanced.get("history"), list) else []
        volumes = [
            float(bar.get("volume"))
            for bar in history[-5:]
            if isinstance(bar, dict) and bar.get("volume")
        ]
        if not volume or len(volumes) < 3:
            return
        average = sum(volumes) / len(volumes)
        elapsed = get_elapsed_session_minutes(market)
        ratio = normalize_intraday_volume_ratio(volume, average, elapsed)
        if ratio is None:
            return

        enhanced["intraday_volume_ratio"] = ratio
        realtime = enhanced.get("realtime")
        if isinstance(realtime, dict) and realtime.get("volume_ratio") is None:
            realtime["volume_ratio"] = ratio
            realtime["volume_ratio_desc"] = self._describe_volume_ratio(ratio)
        trend = enhanced.get("trend_analysis")
        if isinstance(trend, dict):
            trend["volume_ratio_5d"] = ratio

    @staticmethod
    def _promote_prior_bar_to_yesterday_and_history(
        target_ctx: Dict[str, Any],
        *,
        orig_today: Dict[str, Any],
        prev_yesterday: Dict[str, Any],
        orig_date_iso: str,
    ) -> None:
        if not isinstance(orig_today, dict) or orig_today.get("close") is None:
            return
        promoted_yesterday = dict(orig_today)
        # Preserve synthetic unit-test yesterday.volume only when orig_today is a minimal partial dict
        # without OHLCV keys (real StockDaily.to_dict() always carries 'open' and 'volume' keys).
        if (
            "open" not in orig_today
            and "volume" not in orig_today
            and isinstance(prev_yesterday, dict)
            and prev_yesterday.get("volume") is not None
        ):
            promoted_yesterday["volume"] = prev_yesterday["volume"]
        target_ctx["yesterday"] = promoted_yesterday

        has_full_ohlc = all(orig_today.get(k) is not None for k in ("open", "high", "low", "close"))
        if orig_date_iso and has_full_ohlc:
            hist_list = list(target_ctx.get("history") or [])
            last_hist_date = (
                str(hist_list[-1].get("date") or "")[:10]
                if hist_list and isinstance(hist_list[-1], dict)
                else ""
            )
            if last_hist_date != orig_date_iso:
                hist_list.append(
                    {
                        "date": orig_date_iso,
                        "open": orig_today.get("open"),
                        "high": orig_today.get("high"),
                        "low": orig_today.get("low"),
                        "close": orig_today.get("close"),
                        "volume": orig_today.get("volume"),
                        "pct_chg": orig_today.get("pct_chg"),
                    }
                )
                target_ctx["history"] = hist_list

    @staticmethod
    def _is_quote_stale_replay_of_prior_bar(
        realtime_quote: Any,
        orig_today: Optional[Dict[str, Any]],
        orig_yesterday: Optional[Dict[str, Any]],
    ) -> bool:
        if realtime_quote is None or not isinstance(orig_today, dict):
            return False
        q_price = getattr(realtime_quote, "price", None)
        orig_close = orig_today.get("close")
        if q_price is None or orig_close is None:
            return False
        try:
            qp = float(q_price)
            oc = float(orig_close)
        except (TypeError, ValueError):
            return False
        if abs(qp - oc) > 1e-4:
            return False
        q_pre = getattr(realtime_quote, "pre_close", None)
        orig_yc = orig_yesterday.get("close") if isinstance(orig_yesterday, dict) else None
        if q_pre is not None and orig_yc is not None:
            try:
                if abs(float(q_pre) - float(orig_yc)) <= 1e-4 and abs(oc - float(orig_yc)) > 1e-4:
                    return True
            except (TypeError, ValueError):
                pass
        q_open = getattr(realtime_quote, "open_price", None)
        q_vol = getattr(realtime_quote, "volume", None)
        orig_open = orig_today.get("open")
        orig_vol = orig_today.get("volume")
        if q_open is not None and orig_open is not None and q_vol is not None and orig_vol is not None:
            try:
                if (
                    abs(float(q_open) - float(orig_open)) <= 1e-4
                    and int(float(q_vol)) == int(float(orig_vol))
                    and int(float(orig_vol)) > 0
                ):
                    return True
            except (TypeError, ValueError):
                pass
        return False

    def _can_inject_realtime_as_today(
        self,
        *,
        market: str,
        market_today_date: date,
        market_session: str,
        before_regular_open: Optional[bool],
        is_new_trading_day: bool,
        realtime_quote: Any,
        extended_session: Optional[Dict[str, Any]],
        orig_today: Optional[Dict[str, Any]] = None,
        orig_yesterday: Optional[Dict[str, Any]] = None,
    ) -> bool:
        if realtime_quote is None:
            return False
        price = getattr(realtime_quote, "price", None)
        if price is None or not (isinstance(price, (int, float)) and price > 0):
            return False
        if not is_new_trading_day:
            return True
        if self._is_quote_stale_replay_of_prior_bar(realtime_quote, orig_today, orig_yesterday):
            return False
        is_before_open = (
            bool(before_regular_open)
            if before_regular_open is not None
            else self._is_before_regular_open(market, market_today_date, market_session)
        )
        if market == "us":
            has_pm_live = bool(isinstance(extended_session, dict) and extended_session.get("has_premarket"))
            has_reg_live = bool(isinstance(extended_session, dict) and extended_session.get("has_regular"))
            is_alpaca_pm_trade = bool(
                market_session == "pre_market"
                and getattr(realtime_quote, "open_price", None) is None
                and getattr(realtime_quote, "pre_close", None)
            )
            if has_pm_live or has_reg_live or is_alpaca_pm_trade:
                return True
            if is_before_open or market_session == "pre_market":
                return False
            if not is_market_open(market, market_today_date):
                return False
            return True
        if is_before_open:
            q_pre = getattr(realtime_quote, "pre_close", None)
            orig_c = orig_today.get("close") if isinstance(orig_today, dict) else None
            if q_pre is not None and orig_c is not None:
                try:
                    return abs(float(q_pre) - float(orig_c)) <= 1e-3
                except (TypeError, ValueError):
                    return False
            return False
        return True

    @staticmethod
    def _is_before_regular_open(market: str, analysis_date: date, market_session: str) -> bool:
        """Return True when an analysis runs on an active trading day before regular market open."""
        if market_session == "pre_market":
            return True
        if market_session in ("trading", "post_market"):
            return False
        try:
            from src.core.trading_calendar import _MARKET_HOURS

            if not is_market_open(market, analysis_date):
                return False
            hours = _MARKET_HOURS.get(market)
            if not hours:
                return False
            now_mkt = get_market_now(market)
            frac_hour = now_mkt.hour + now_mkt.minute / 60.0
            return bool(now_mkt.date() == analysis_date and frac_hour < float(hours["open_start"]))
        except Exception:
            return False

    def _ensure_agent_history(self, code: str, min_days: int = 320) -> None:
        """Ensure at least *min_days* of K-line history is in DB for agent tools."""
        from src.services.history_loader import get_frozen_target_date

        target = get_frozen_target_date()
        if target is None:
            target = get_market_today(get_market_for_stock(code))
        start = target - timedelta(days=int(min_days * 1.8))
        bars = self.db.get_data_range(code, start, target)
        if bars and len(bars) >= min(min_days, 260):
            logger.debug("[%s] Agent history: %d bars in DB, sufficient", code, len(bars))
            return
        try:
            df, source = self.fetcher_manager.get_daily_data(code, days=min_days)
            if df is not None and not df.empty:
                self.db.save_daily_data(df, code, source, settled_only=True)
                logger.info("[%s] Prefetched %d rows of history for agent (source: %s)", code, len(df), source)
        except Exception as e:
            logger.warning("[%s] Agent history prefetch failed: %s", code, e)

    def _load_agent_analysis_context(self, code: str) -> Dict[str, Any]:
        """Load the 60-day K-line context for the Agent path (fail-open)."""
        try:
            from src.services.history_loader import get_frozen_target_date

            target_date = get_frozen_target_date()
            if target_date is None:
                target_date = get_market_today(get_market_for_stock(code))
            raw_context = self.db.get_analysis_context(
                code,
                target_date=target_date,
                history_days=60,
            )
            if isinstance(raw_context, dict):
                return raw_context
        except Exception as exc:
            logger.debug("[%s] Agent 分析上下文获取失败: %s", code, exc)
        return {"code": code}

    def _compute_relative_strength(
        self,
        context: Optional[Dict[str, Any]],
        realtime_quote: Any,
        market_regime: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Compute 20d/60d excess return versus the market benchmark."""
        context = context if isinstance(context, dict) else {}
        regime = market_regime if isinstance(market_regime, dict) else {}
        today = context.get("today") if isinstance(context.get("today"), dict) else {}
        # 序列 = 历史（不含最新一根）+ 最新已入库日线；按日期去重，不再用"价格是否相同"判断重复
        series = list(context.get("history") or [])
        if today.get("close") is not None and (not series or str(series[-1].get("date")) != str(today.get("date"))):
            series.append(today)
        close = getattr(realtime_quote, "price", None) if realtime_quote else None
        live_date = str(series[-1].get("date")) if series and series[-1].get("date") else None
        if close is None:
            close = today.get("close")
        else:
            # 实时价属于哪个交易日：盘中/盘后为当日；盘前、休市时它就是最近一个交易日的价格（更新而非追加）
            try:
                from src.core.trading_calendar import get_market_session, get_market_today

                market = get_market_for_stock(context.get("code", "")) or ""
                if market and get_market_session(market) in ("trading", "post_market"):
                    live_date = get_market_today(market).isoformat()
            except Exception:
                pass
        return compute_relative_strength(
            series,
            close,
            benchmark=str(regime.get("code") or ("SPY" if (get_market_for_stock(context.get("code", "")) == "us") else "benchmark")),
            benchmark_return_20d=regime.get("return_20d"),
            benchmark_return_60d=regime.get("return_60d"),
            current_date=live_date,
        )

    def _build_trade_plan_reference(
        self,
        code: str,
        trend_result: Optional[TrendAnalysisResult] = None,
        realtime_quote: Any = None,
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Build the rule-derived trade plan used by the Agent path.

        The Agent chain skips ``get_analysis_context`` in the main flow, so we
        fetch the same 60-day K-line window here to keep entry/stop levels
        grounded in real data instead of letting the model invent them.
        """
        context = dict(context) if isinstance(context, dict) else self._load_agent_analysis_context(code)
        context.setdefault("code", code)
        if trend_result is not None:
            context["trend_analysis"] = {
                "trend_status": trend_result.trend_status.value,
                "ma5": trend_result.ma5,
                "ma10": trend_result.ma10,
                "ma20": trend_result.ma20,
                "ma50": trend_result.ma50,
            }
        price = getattr(realtime_quote, "price", None) if realtime_quote else None
        if price:
            context.setdefault("realtime", {})
            if isinstance(context["realtime"], dict):
                context["realtime"]["price"] = price
        return build_trade_plan(context)

    def _analyze_with_agent(
        self, 
        code: str, 
        report_type: ReportType, 
        query_id: str,
        stock_name: str,
        realtime_quote: Any,
        chip_data: Optional[ChipDistribution],
        fundamental_context: Optional[Dict[str, Any]] = None,
        trend_result: Optional[TrendAnalysisResult] = None,
        market_context: Optional[Dict[str, Any]] = None,
        news_context: Optional[str] = None,
        intel_results: Optional[Dict[str, Any]] = None,
        market_regime: Optional[Dict[str, Any]] = None,
        market_themes: Optional[Dict[str, Any]] = None,
        extended_session: Optional[Dict[str, Any]] = None,
        options_positioning: Optional[Dict[str, Any]] = None,
        us_macro_context: Optional[Dict[str, Any]] = None,
        position_context: Optional[Dict[str, Any]] = None,
        institutional_signals: Optional[Dict[str, Any]] = None,
        social_sentiment: Optional[Dict[str, Any]] = None,
        market_session: Optional[str] = None,
        before_regular_open: Optional[bool] = None,
    ) -> Optional[AnalysisResult]:
        """
        使用 Agent 模式分析单只股票。
        """
        try:
            from src.agent.factory import build_agent_executor

            # Build executor from shared factory (ToolRegistry and SkillManager prototype are cached)
            executor = build_agent_executor(self.config, getattr(self.config, 'agent_skills', None) or None)

            market_for_code = get_market_for_stock(code)
            effective_session = market_session or get_market_session(market_for_code)
            # Build initial context to avoid redundant tool calls
            initial_context = {
                "stock_code": code,
                "stock_name": stock_name,
                "report_type": report_type.value,
                "report_language": getattr(self.config, "report_language", "zh"),
                # 回测要按"做出判断的那一天"取前向行情；缺了它只能退回 created_at，
                # 而 created_at 是服务器本地时间，美股夜盘/跨时区会错一天。
                "analysis_date": get_market_today(market_for_code).isoformat(),
                "market_session": effective_session,
                "before_regular_open": (
                    bool(before_regular_open)
                    if before_regular_open is not None
                    else (effective_session == "pre_market")
                ),
                "fundamental_context": fundamental_context,
            }
            agent_analysis_context = self._load_agent_analysis_context(code)
            agent_today_date = get_market_today(market_for_code)
            agent_orig_date = str(agent_analysis_context.get("date") or "")[:10]
            agent_is_new_day = bool(agent_orig_date and agent_orig_date < agent_today_date.isoformat())
            agent_quote_fresh = self._can_inject_realtime_as_today(
                market=market_for_code or "cn",
                market_today_date=agent_today_date,
                market_session=effective_session,
                before_regular_open=initial_context["before_regular_open"],
                is_new_trading_day=agent_is_new_day,
                realtime_quote=realtime_quote,
                extended_session=extended_session,
                orig_today=agent_analysis_context.get("today") if isinstance(agent_analysis_context.get("today"), dict) else None,
                orig_yesterday=agent_analysis_context.get("yesterday") if isinstance(agent_analysis_context.get("yesterday"), dict) else None,
            )
            agent_eff_quote = realtime_quote if (not agent_is_new_day or agent_quote_fresh) else None
            if agent_is_new_day and agent_quote_fresh:
                self._promote_prior_bar_to_yesterday_and_history(
                    agent_analysis_context,
                    orig_today=agent_analysis_context.get("today") if isinstance(agent_analysis_context.get("today"), dict) else {},
                    prev_yesterday=agent_analysis_context.get("yesterday") if isinstance(agent_analysis_context.get("yesterday"), dict) else {},
                    orig_date_iso=agent_orig_date,
                )
            agent_analysis_context["market"] = market_for_code or "cn"
            agent_analysis_context["market_session"] = effective_session
            agent_analysis_context["before_regular_open"] = initial_context["before_regular_open"]
            agent_analysis_context["is_intraday"] = effective_session == "trading"
            if isinstance(extended_session, dict) and extended_session:
                agent_analysis_context["extended_session"] = extended_session
                initial_context["extended_session"] = extended_session
            if isinstance(options_positioning, dict) and options_positioning:
                agent_analysis_context["options_positioning"] = options_positioning
                initial_context["options_positioning"] = options_positioning
            if isinstance(us_macro_context, dict) and us_macro_context:
                agent_analysis_context["us_macro_context"] = us_macro_context
                initial_context["us_macro_context"] = us_macro_context
            if isinstance(position_context, dict) and position_context:
                agent_analysis_context["position_context"] = position_context
                initial_context["position_context"] = position_context
            if isinstance(institutional_signals, dict) and institutional_signals:
                initial_context["institutional_signals"] = institutional_signals
            if isinstance(social_sentiment, dict) and social_sentiment:
                initial_context["social_sentiment"] = social_sentiment
            computed_flow = compute_daily_money_flow(
                agent_analysis_context.get("history") or []
            )
            agent_analysis_context["money_flow"] = computed_flow
            initial_context["money_flow"] = computed_flow
            trade_plan_reference = self._build_trade_plan_reference(
                code, trend_result, agent_eff_quote, context=agent_analysis_context
            )
            initial_context["trade_plan_reference"] = trade_plan_reference
            computed_rs = self._compute_relative_strength(
                agent_analysis_context, agent_eff_quote, market_regime
            )
            agent_analysis_context["relative_strength"] = computed_rs
            initial_context["relative_strength"] = computed_rs
            if isinstance(market_themes, dict) and market_themes:
                initial_context["market_themes"] = market_themes
            if isinstance(market_regime, dict) and market_regime:
                agent_analysis_context["market_regime"] = market_regime
                initial_context["market_regime"] = market_regime
            if isinstance(market_context, dict) and market_context:
                initial_context["market_context"] = market_context
            if news_context:
                initial_context["news_context"] = news_context
                initial_context["intel_report"] = news_context
            if isinstance(intel_results, dict) and intel_results:
                initial_context["intel_dimensions"] = {
                    dim_name: {
                        "query": getattr(response, "query", ""),
                        "provider": getattr(response, "provider", ""),
                        "success": getattr(response, "success", False),
                        "error_message": getattr(response, "error_message", None),
                        "results": [
                            {
                                "title": getattr(item, "title", ""),
                                "snippet": getattr(item, "snippet", ""),
                                "url": getattr(item, "url", ""),
                                "source": getattr(item, "source", ""),
                                "published_date": getattr(item, "published_date", None),
                            }
                            for item in getattr(response, "results", [])[:4]
                        ],
                        "metadata": getattr(response, "metadata", {}),
                    }
                    for dim_name, response in intel_results.items()
                }
            
            if agent_eff_quote:
                initial_context["realtime_quote"] = self._safe_to_dict(agent_eff_quote)
            if chip_data:
                initial_context["chip_distribution"] = self._safe_to_dict(chip_data)
            if trend_result:
                tr_dict = self._safe_to_dict(trend_result)
                if isinstance(tr_dict, dict) and isinstance(extended_session, dict):
                    agent_ext_rvol = (
                        extended_session.get("intraday_rvol")
                        if extended_session.get("has_regular")
                        else extended_session.get("premarket_rvol")
                    )
                    if agent_ext_rvol is not None:
                        tr_dict["volume_ratio_5d"] = agent_ext_rvol
                initial_context["trend_result"] = tr_dict

            # Issue #1066: ensure deep history is in DB before agent tools run
            self._ensure_agent_history(code)

            # 运行 Agent
            message = f"请分析股票 {code} ({stock_name})，并生成决策仪表盘报告。"
            agent_result = executor.run(message, context=initial_context)

            # 转换为 AnalysisResult
            known_has_pos = (
                bool(position_context.get("has_position"))
                if isinstance(position_context, dict) and position_context.get("status") in ("flat", "long") and "has_position" in position_context
                else None
            )
            result = self._agent_result_to_analysis_result(
                agent_result,
                code,
                stock_name,
                report_type,
                query_id,
                has_position=known_has_pos,
            )
            if result:
                result.query_id = query_id
                result.market_themes = market_themes if isinstance(market_themes, dict) else None
                # 模型漏掉的入场/止损/卖出条件用规则计划补齐，保证报告和回测都有可执行点位
                if result.success:
                    if market_for_code == "us" and getattr(result, "parse_mode", "structured") == "structured":
                        from src.analyzer import GeminiAnalyzer

                        agent_quant = GeminiAnalyzer._compute_us_quant_anchor(agent_analysis_context)
                        if agent_quant:
                            GeminiAnalyzer._apply_us_quant_anchor_guardrail(
                                result,
                                agent_quant,
                                has_position=known_has_pos,
                            )
                    apply_trade_plan_fallback(result, trade_plan_reference)
                    # 与普通分析链同口径核对价格/均线是否照抄输入（不一致会被回测与盯盘挂载排除）
                    from src.analyzer import validate_result_numbers

                    numeric_issues = validate_result_numbers(
                        result,
                        {
                            "today": agent_analysis_context.get("today") or {},
                            "trend_analysis": initial_context.get("trend_result") or {},
                            "realtime": initial_context.get("realtime_quote") or {},
                            "extended_session": extended_session or {},
                        },
                    )
                    result.numeric_issues = numeric_issues
                    result.numeric_consistency = not any(
                        issue.startswith("price_mismatch") for issue in numeric_issues
                    )
                    if numeric_issues:
                        logger.warning("[数值校验] Agent %s(%s) 发现异常: %s", stock_name, code, numeric_issues)
            # Agent weak integrity: placeholder fill only, no LLM retry
            # 只有拿到模型结论时才做完整性补全：失败结果本来就不入库，
            # 再补一遍占位只会让日志出现"必填字段缺失"的假象。
            if result and result.success and getattr(self.config, "report_integrity_enabled", False):
                from src.analyzer import check_content_integrity, apply_placeholder_fill

                pass_integrity, missing = check_content_integrity(result)
                if not pass_integrity:
                    apply_placeholder_fill(result, missing)
                    logger.info(
                        "[LLM完整性] integrity_mode=agent_weak 必填字段缺失 %s，已占位补全",
                        missing,
                    )
            # chip_structure fallback (Issue #589), before save_analysis_history
            if result and chip_data:
                fill_chip_structure_if_needed(result, chip_data)

            # price_position fallback (same as non-agent path Step 7.7)
            if result:
                fill_price_position_if_needed(result, trend_result, realtime_quote)

            resolved_stock_name = result.name if result and result.name else stock_name

            # 历史回测校准（Agent 链复用同一套公共逻辑）
            result = self._apply_result_calibration(
                result,
                stock_name=resolved_stock_name,
                code=code,
                context_snapshot=initial_context,
            )
            resolved_stock_name = result.name if result and result.name else resolved_stock_name

            # 兼容旧路径：若本轮未预取情报，则至少持久化一轮新闻搜索结果。
            agent_news_response = None
            if not intel_results and self.search_service and self.search_service.is_available:
                try:
                    agent_news_response = self.search_service.search_stock_news(
                        stock_code=code,
                        stock_name=resolved_stock_name,
                        max_results=5
                    )
                    if agent_news_response.success and agent_news_response.results:
                        query_context = self._build_query_context(query_id=query_id)
                        self.db.save_news_intel(
                            code=code,
                            name=resolved_stock_name,
                            dimension="latest_news",
                            query=agent_news_response.query,
                            response=agent_news_response,
                            query_context=query_context
                        )
                        logger.info(f"[{code}] Agent 模式: 新闻情报已保存 {len(agent_news_response.results)} 条")
                except Exception as e:
                    logger.warning(f"[{code}] Agent 模式保存新闻情报失败: {e}")

            # 保存分析历史记录
            # 只有真正拿到模型结论才入库：LLM 全部失败时 result 仍是占位默认值
            # （评分 50 / 观望 / 未知），入库后会污染 Web 历史与回测样本。
            if result and not result.success:
                logger.error(
                    "[%s] Agent 未产出有效结论（%s），本轮不写入分析历史",
                    code,
                    result.error_message or "未知原因",
                )
            if result and result.success:
                try:
                    initial_context["stock_name"] = resolved_stock_name
                    self.db.save_analysis_history(
                        result=result,
                        query_id=query_id,
                        report_type=report_type.value,
                        news_content=None,
                        context_snapshot=initial_context,
                        save_snapshot=self.save_context_snapshot,
                        strategy_id=result.strategy_id,
                    )
                except Exception as e:
                    logger.warning(f"[{code}] 保存 Agent 分析历史失败: {e}")
                self._maybe_register_intraday_watch(
                    code,
                    resolved_stock_name,
                    result,
                    get_market_for_stock(code) or "cn",
                    intel_results=intel_results,
                    news_response=agent_news_response,
                )

            return result

        except Exception as e:
            logger.error(f"[{code}] Agent 分析失败: {e}")
            logger.exception(f"[{code}] Agent 详细错误信息:")
            return None

    def _agent_result_to_analysis_result(
        self,
        agent_result,
        code: str,
        stock_name: str,
        report_type: ReportType,
        query_id: str,
        *,
        has_position: Optional[bool] = None,
    ) -> AnalysisResult:
        """
        将 AgentResult 转换为 AnalysisResult。
        """
        result = AnalysisResult(
            code=code,
            name=stock_name,
            sentiment_score=50,
            trend_prediction="未知",
            operation_advice="观望",
            success=agent_result.success,
            error_message=agent_result.error or None,
            data_sources=f"agent:{agent_result.provider}",
            model_used=agent_result.model or None,
            strategy_id=getattr(agent_result, 'strategy_id', None),
        )

        if agent_result.success and agent_result.dashboard:
            dash = agent_result.dashboard
            ai_stock_name = str(dash.get("stock_name", "")).strip()
            if ai_stock_name and self._is_placeholder_stock_name(stock_name, code):
                result.name = ai_stock_name
            result.sentiment_score = self._safe_int(dash.get("sentiment_score"), 50)
            result.trend_prediction = dash.get("trend_prediction", "未知")
            raw_advice = dash.get("operation_advice", "观望")
            if isinstance(raw_advice, dict):
                # LLM may return {"no_position": "...", "has_position": "..."}
                # Derive a short string from decision_type for the scalar field
                _signal_to_advice = {
                    "buy": "买入", "sell": "卖出", "hold": "持有",
                    "strong_buy": "强烈买入", "strong_sell": "强烈卖出",
                }
                # Normalize decision_type (strip/lower) before lookup so
                # variants like "BUY" or " Buy " map correctly.
                raw_dt = str(dash.get("decision_type") or "hold").strip().lower()
                result.operation_advice = _signal_to_advice.get(raw_dt, "观望")
            else:
                result.operation_advice = str(raw_advice) if raw_advice else "观望"
            from src.agent.protocols import normalize_decision_signal

            result.decision_type = normalize_decision_signal(
                dash.get("decision_type", "hold")
            )
            result.analysis_summary = dash.get("analysis_summary", "")
            # The AI returns a top-level dict that contains a nested 'dashboard' sub-key
            # with core_conclusion / battle_plan / intelligence.  AnalysisResult's helper
            # methods (get_sniper_points, get_core_conclusion, etc.) expect that inner
            # structure, so we unwrap it here.
            result.dashboard = dash.get("dashboard") or dash
            result = normalize_analysis_result_signals(result, has_position=has_position)
        else:
            result.sentiment_score = 50
            result.operation_advice = "观望"
            if not result.error_message:
                result.error_message = "Agent 未能生成有效的决策仪表盘"

        return result

    @staticmethod
    def _is_placeholder_stock_name(name: str, code: str) -> bool:
        """Return True when the stock name is missing or placeholder-like."""
        if not name:
            return True
        normalized = str(name).strip()
        if not normalized:
            return True
        if normalized == code:
            return True
        if normalized.startswith("股票"):
            return True
        if "Unknown" in normalized:
            return True
        return False

    @staticmethod
    def _safe_int(value: Any, default: int = 50) -> int:
        """安全地将值转换为整数。"""
        if value is None:
            return default
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            return int(value)
        if isinstance(value, str):
            import re
            match = re.search(r'-?\d+', value)
            if match:
                return int(match.group())
        return default
    
    def _describe_volume_ratio(self, volume_ratio: float) -> str:
        """
        量比描述
        
        量比 = 当前成交量 / 过去5日平均成交量
        """
        if volume_ratio < 0.5:
            return "极度萎缩"
        elif volume_ratio < 0.8:
            return "明显萎缩"
        elif volume_ratio < 1.2:
            return "正常"
        elif volume_ratio < 2.0:
            return "温和放量"
        elif volume_ratio < 3.0:
            return "明显放量"
        else:
            return "巨量"

    @staticmethod
    def _compute_ma_status(close: float, ma5: float, ma10: float, ma20: float) -> str:
        """
        Compute MA alignment status from price and MA values.
        Logic mirrors storage._analyze_ma_status (Issue #234).
        """
        close = close or 0
        ma5 = ma5 or 0
        ma10 = ma10 or 0
        ma20 = ma20 or 0
        if close > ma5 > ma10 > ma20 > 0:
            return "多头排列 📈"
        elif close < ma5 < ma10 < ma20 and ma20 > 0:
            return "空头排列 📉"
        elif close > ma5 and ma5 > ma10:
            return "短期向好 🔼"
        elif close < ma5 and ma5 < ma10:
            return "短期走弱 🔽"
        else:
            return "震荡整理 ↔️"

    @staticmethod
    def _extract_sector_hint(fundamental_context: Optional[Dict[str, Any]]) -> str:
        if not isinstance(fundamental_context, dict):
            return ""
        inst = fundamental_context.get("institution")
        data = inst.get("data") if isinstance(inst, dict) else None
        if not isinstance(data, dict):
            return ""
        parts = [str(data.get("industry") or "").strip(), str(data.get("sector") or "").strip()]
        return " ".join(p for p in parts if p)[:80]

    def _resolve_position_context(
        self,
        code: str,
        current_price: Optional[float] = None,
        sector_hint: Optional[str] = None,
    ) -> Dict[str, Any]:
        base_untracked: Dict[str, Any] = {
            "symbol": code,
            "has_position": False,
            "status": "untracked",
            "quantity": 0.0,
            "avg_cost": None,
        }
        if not isinstance(self.db, DatabaseManager):
            return base_untracked
        try:
            from src.core.us_market_intelligence import summarize_sector_concentration
            from src.repositories.portfolio_repo import PortfolioRepository
            from src.services.portfolio_service import PortfolioService
            from src.services.position_tracker_service import PositionTrackerService

            if hasattr(self.config, "refresh_runtime_settings") and type(self.config).__name__ == "Config":
                self.config.refresh_runtime_settings()
            market_tag = get_market_for_stock(code) or "cn"
            tracker = PositionTrackerService(PortfolioService(PortfolioRepository(self.db)))
            pos = tracker.get_position(code, current_price=current_price)
            if market_tag != "us":
                # 非美股市场仅在用户确实录入过该市场持仓时才启用实盘仓位约束，避免未建账的 A股/港股默认全被当成空仓覆盖“持有”
                if not pos.get("has_position") and not tracker.list_positions(market_filter=market_tag):
                    return base_untracked
            else:
                us_held = tracker.list_positions(market_filter="us")
                pos["sector_concentration"] = summarize_sector_concentration(
                    code,
                    us_held,
                    sector_hint=sector_hint,
                    max_sector_positions=int(getattr(self.config, "max_sector_positions", 2) or 2),
                )
                if pos.get("has_position"):
                    try:
                        from src.services.intraday_sentinel_service import get_intraday_sentinel

                        w_info = get_intraday_sentinel().get_watch_for_symbol(code)
                        if w_info.get("hard_stop"):
                            pos["trailing_stop"] = w_info["hard_stop"]
                    except Exception:
                        pass
            pos["max_risk_per_trade_usd"] = float(getattr(self.config, "max_risk_per_trade_usd", 0.0) or 0.0)
            pos["account_capital_usd"] = float(getattr(self.config, "account_capital_usd", 0.0) or 0.0)
            return pos
        except Exception as exc:
            logger.debug("[%s] 读取持仓状态失败，跳过仓位强约束: %s", code, exc)
            return base_untracked

    @staticmethod
    def _apply_us_extended_to_quote(
        *,
        code: str,
        stock_name: str,
        market_session: str,
        realtime_quote: Any,
        extended_session: Dict[str, Any],
    ) -> Any:
        if not isinstance(extended_session, dict) or extended_session.get("status") != "ok":
            return realtime_quote
        if market_session == "pre_market" and extended_session.get("has_premarket"):
            pm_price = extended_session.get("premarket_price")
            if pm_price and pm_price > 0:
                prev_c = extended_session.get("prev_regular_close") or getattr(realtime_quote, "pre_close", None)
                chg_amt = round(float(pm_price) - float(prev_c), 4) if (prev_c and float(prev_c) > 0) else None
                chg_pct = extended_session.get("premarket_gap_pct")
                if chg_pct is None and prev_c and float(prev_c) > 0:
                    chg_pct = round((float(pm_price) - float(prev_c)) / float(prev_c) * 100.0, 2)
                base_quote = (
                    realtime_quote
                    if isinstance(realtime_quote, UnifiedRealtimeQuote)
                    else UnifiedRealtimeQuote(code=code, name=stock_name, source=RealtimeSource.FALLBACK)
                )
                pm_open = extended_session.get("premarket_open")
                pm_anchors = [float(pm_price)] + ([float(pm_open)] if (pm_open and float(pm_open) > 0) else [])
                raw_pm_high = extended_session.get("premarket_high")
                raw_pm_low = extended_session.get("premarket_low")
                pm_high = max([float(raw_pm_high)] + pm_anchors) if (raw_pm_high and float(raw_pm_high) > 0) else max(pm_anchors)
                pm_low = min([float(raw_pm_low)] + pm_anchors) if (raw_pm_low and float(raw_pm_low) > 0) else min(pm_anchors)
                pm_vol = extended_session.get("premarket_volume")
                pm_vwap = extended_session.get("premarket_vwap")
                pm_amt = (
                    round(float(pm_vol) * float(pm_vwap or pm_price), 2)
                    if (pm_vol is not None and float(pm_vol) > 0)
                    else None
                )
                pm_turnover = None
                if (
                    pm_amt is not None
                    and float(pm_amt) > 0
                    and base_quote.total_mv
                    and float(base_quote.total_mv) > 0
                ):
                    # Derive pre-market turnover directly from pre-market dollar volume / market cap (raw USD),
                    # avoiding 40x IEX-vs-SIP venue volume mismatch when Alpaca's pre-08:00 ET quote holds yesterday's IEX volume.
                    pm_turnover = round(float(pm_amt) / float(base_quote.total_mv) * 100.0, 4)
                elif (
                    base_quote.source != RealtimeSource.ALPACA
                    and pm_vol is not None
                    and float(pm_vol) > 0
                    and base_quote.volume
                    and float(base_quote.volume) > 0
                    and base_quote.turnover_rate
                    and float(base_quote.turnover_rate) > 0
                ):
                    pm_turnover = round(
                        float(pm_vol) / float(base_quote.volume) * float(base_quote.turnover_rate),
                        4,
                    )
                pm_amp = (
                    round((pm_high - pm_low) / float(prev_c) * 100.0, 2)
                    if (prev_c and float(prev_c) > 0)
                    else None
                )
                ext_src_tag = str(
                    extended_session.get("source") or extended_session.get("data_source") or ""
                ).lower()
                resolved_source = base_quote.source
                if "alpaca" in ext_src_tag:
                    resolved_source = RealtimeSource.ALPACA
                elif resolved_source == RealtimeSource.FALLBACK and "yfinance" in ext_src_tag:
                    resolved_source = RealtimeSource.YFINANCE
                return dataclass_replace(
                    base_quote,
                    source=resolved_source,
                    price=float(pm_price),
                    change_pct=chg_pct,
                    change_amount=chg_amt,
                    open_price=float(pm_open) if (pm_open and float(pm_open) > 0) else None,
                    high=pm_high,
                    low=pm_low,
                    volume=int(pm_vol) if pm_vol is not None else None,
                    amount=pm_amt,
                    amplitude=pm_amp,
                    volume_ratio=extended_session.get("premarket_rvol"),
                    turnover_rate=pm_turnover,
                    pre_close=float(prev_c) if (prev_c and float(prev_c) > 0) else base_quote.pre_close,
                )
        elif market_session in ("trading", "post_market") and extended_session.get("has_regular"):
            reg_rvol = extended_session.get("intraday_rvol")
            if isinstance(realtime_quote, UnifiedRealtimeQuote) and reg_rvol is not None:
                return dataclass_replace(realtime_quote, volume_ratio=reg_rvol)
        return realtime_quote

    def _maybe_register_intraday_watch(
        self,
        code: str,
        stock_name: str,
        result: Optional[AnalysisResult],
        market: str,
        *,
        intel_results: Optional[Dict[str, Any]] = None,
        news_response: Any = None,
    ) -> None:
        if market != "us" or result is None or not getattr(result, "success", False):
            return
        # 回测会排除的降级结果（截断 / 文本兜底 / 价格与输入不一致）不能挂出新的入场点位：
        # 否则发出去的买点无法事后评估。跳过挂载后，持仓仍由哨兵按规则自动生成的保护单盯着。
        from src.core.signal_semantics import analysis_quality_issues

        quality_issues = analysis_quality_issues(result)
        if quality_issues:
            logger.warning(
                "[%s] 分析结果未通过质量校验（%s），不挂载盘中盯盘入场点位",
                code,
                ",".join(quality_issues),
            )
            return
        try:
            from src.services.intraday_sentinel_service import get_intraday_sentinel

            known_headlines: List[str] = []
            if isinstance(intel_results, dict):
                for resp in intel_results.values():
                    for item in (getattr(resp, "results", None) or []):
                        title = str(getattr(item, "title", "") or "").strip()
                        if title:
                            known_headlines.append(title)
            if news_response is not None:
                for item in (getattr(news_response, "results", None) or []):
                    title = str(getattr(item, "title", "") or "").strip()
                    if title:
                        known_headlines.append(title)

            get_intraday_sentinel().register_analysis_watch(
                code=code,
                stock_name=stock_name,
                result=result,
                known_headlines=known_headlines or None,
            )
        except Exception as exc:
            logger.debug("[%s] 注册盘中盯盘规则跳过: %s", code, exc)

    def _is_intraday_bar(self, df: pd.DataFrame, code: str, market_session: str) -> bool:
        """最后一根 K 线是否仍是"当日未收盘"的那根。

        在盘前与盘中时段均成立：此时成交量只是盘前/盘中累计值，不能按全天量能解读。
        收盘后（post_market/closed）拿到的是完整 K 线，可以正常判断。
        """
        if market_session not in ("trading", "pre_market"):
            return False
        if df is None or df.empty or "date" not in df.columns:
            return False
        try:
            last_value = df["date"].iloc[-1]
            last_date = (
                last_value.date() if hasattr(last_value, "date") else pd.Timestamp(last_value).date()
            )
        except (TypeError, ValueError):
            return False
        return last_date == get_market_today(get_market_for_stock(code))

    def _augment_historical_with_realtime(
        self, df: pd.DataFrame, realtime_quote: Any, code: str
    ) -> pd.DataFrame:
        """
        Augment historical OHLCV with today's realtime quote for intraday MA calculation.
        Issue #234: Use realtime price instead of yesterday's close for technical indicators.
        """
        if df is None or df.empty or 'close' not in df.columns:
            return df
        if realtime_quote is None:
            return df
        price = getattr(realtime_quote, 'price', None)
        if price is None or not (isinstance(price, (int, float)) and price > 0):
            return df

        # Optional: skip augmentation on non-trading days (fail-open)
        enable_realtime_tech = getattr(
            self.config, 'enable_realtime_technical_indicators', True
        )
        if not enable_realtime_tech:
            return df
        market = get_market_for_stock(code)
        market_today = get_market_now(market).date()
        if market and not is_market_open(market, market_today):
            return df

        last_val = df['date'].max()
        last_date = (
            last_val.date() if hasattr(last_val, 'date') else
            (last_val if isinstance(last_val, date) else pd.Timestamp(last_val).date())
        )
        yesterday_close = float(df.iloc[-1]['close']) if len(df) > 0 else price
        open_p = getattr(realtime_quote, 'open_price', None) or getattr(
            realtime_quote, 'pre_close', None
        ) or yesterday_close
        high_p = getattr(realtime_quote, 'high', None) or price
        low_p = getattr(realtime_quote, 'low', None) or price
        vol = getattr(realtime_quote, 'volume', None) or 0
        amt = getattr(realtime_quote, 'amount', None)
        pct = getattr(realtime_quote, 'change_pct', None)

        is_alpaca_iex_quote = getattr(realtime_quote, 'source', None) == RealtimeSource.ALPACA
        if last_date >= market_today:
            # Update last row with realtime close (copy to avoid mutating caller's df)
            df = df.copy()
            idx = df.index[-1]
            df.loc[idx, 'close'] = price
            if open_p is not None:
                df.loc[idx, 'open'] = open_p
            if high_p is not None:
                df.loc[idx, 'high'] = high_p
            if low_p is not None:
                df.loc[idx, 'low'] = low_p
            existing_vol = df.loc[idx, 'volume'] if 'volume' in df.columns else None
            has_settled_vol = bool(
                existing_vol is not None and pd.notna(existing_vol) and float(existing_vol) > 0
            )
            if vol and not (is_alpaca_iex_quote and has_settled_vol):
                df.loc[idx, 'volume'] = vol
            if amt is not None and not (is_alpaca_iex_quote and has_settled_vol):
                df.loc[idx, 'amount'] = amt
            if pct is not None:
                df.loc[idx, 'pct_chg'] = pct
        else:
            # Append virtual today row (avoid mixing ~2.5% Alpaca IEX volume into consolidated SIP history)
            virtual_vol = 0 if is_alpaca_iex_quote else vol
            virtual_amt = 0 if (is_alpaca_iex_quote or amt is None) else amt
            new_row = {
                'code': code,
                'date': market_today,
                'open': open_p,
                'high': high_p,
                'low': low_p,
                'close': price,
                'volume': virtual_vol,
                'amount': virtual_amt,
                'pct_chg': pct if pct is not None else 0,
            }
            new_df = pd.DataFrame([new_row])
            df = pd.concat([df, new_df], ignore_index=True)

        # Deduplicate by date (keep last) to avoid double-counting if
        # historical data already includes today's row
        if 'date' in df.columns:
            df['_dedup_date'] = pd.to_datetime(df['date']).dt.date
            df = df.drop_duplicates(subset=['_dedup_date'], keep='last').drop(columns=['_dedup_date'])
            df = df.reset_index(drop=True)

        return df

    def _build_context_snapshot(
        self,
        enhanced_context: Dict[str, Any],
        news_content: Optional[str],
        realtime_quote: Any,
        chip_data: Optional[ChipDistribution]
    ) -> Dict[str, Any]:
        """
        构建分析上下文快照
        """
        return {
            "enhanced_context": enhanced_context,
            "news_content": news_content,
            "realtime_quote_raw": self._safe_to_dict(realtime_quote),
            "chip_distribution_raw": self._safe_to_dict(chip_data),
        }

    @staticmethod
    def _safe_to_dict(value: Any) -> Optional[Dict[str, Any]]:
        """
        安全转换为字典
        """
        if value is None:
            return None
        if hasattr(value, "to_dict"):
            try:
                return value.to_dict()
            except Exception:
                return None
        if hasattr(value, "__dict__"):
            try:
                return dict(value.__dict__)
            except Exception:
                return None
        return None

    def _resolve_query_source(self, query_source: Optional[str]) -> str:
        """
        解析请求来源。

        优先级（从高到低）：
        1. 显式传入的 query_source：调用方明确指定时优先使用，便于覆盖推断结果或兼容未来 source_message 来自非 bot 的场景
        2. 存在 source_message 时推断为 "bot"：当前约定为机器人会话上下文
        3. 存在 query_id 时推断为 "web"：Web 触发的请求会带上 query_id
        4. 默认 "system"：定时任务或 CLI 等无上述上下文时

        Args:
            query_source: 调用方显式指定的来源，如 "bot" / "web" / "cli" / "system"

        Returns:
            归一化后的来源标识字符串，如 "bot" / "web" / "cli" / "system"
        """
        if query_source:
            return query_source
        if self.source_message:
            return "bot"
        if self.query_id:
            return "web"
        return "system"

    def _build_query_context(self, query_id: Optional[str] = None) -> Dict[str, str]:
        """
        生成用户查询关联信息
        """
        effective_query_id = query_id or self.query_id or ""

        context: Dict[str, str] = {
            "query_id": effective_query_id,
            "query_source": self.query_source or "",
        }

        if self.source_message:
            context.update({
                "requester_platform": self.source_message.platform or "",
                "requester_user_id": self.source_message.user_id or "",
                "requester_user_name": self.source_message.user_name or "",
                "requester_chat_id": self.source_message.chat_id or "",
                "requester_message_id": self.source_message.message_id or "",
                "requester_query": self.source_message.content or "",
            })

        return context

    @staticmethod
    def _filter_supported_stock_codes(stock_codes: List[str]) -> List[str]:
        """Drop syntactically unsupported stock codes before entering the pipeline."""
        filtered_codes: List[str] = []
        for code in stock_codes:
            market = get_market_for_stock(code)
            if market is None:
                logger.warning("无法识别股票代码，已跳过: %s", code)
                continue
            filtered_codes.append(code)
        return filtered_codes
    
    def _latest_bar_date(self, code: str):
        db = getattr(self, "db", None)
        if db is None or not hasattr(db, "get_latest_data"):
            return None
        rows = db.get_latest_data(code, 1)
        return rows[0].date if rows else None

    def _ensure_data_fresh(self, code: str) -> Tuple[bool, Any, Any]:
        """Refresh once when the latest daily bar is too old.

        Returns (fresh, latest_date, target_date). Stale data must never be used
        to produce a trading call: a manual run in pre-market would otherwise
        mix months-old technicals with today's realtime price.
        """
        market = get_market_for_stock(code)
        target = get_market_today(market)
        config = getattr(self, "config", None)
        if config is None or getattr(self, "db", None) is None:
            # Test doubles / partial pipelines: fail open, the LLM call still has
            # its own data-missing warnings.
            return True, None, target
        max_gap = int(getattr(config, "analysis_max_staleness_days", 7))
        latest = self._latest_bar_date(code)
        if latest is not None and (target - latest).days <= max_gap:
            return True, latest, target

        logger.warning(
            "[%s] 行情数据过期（最新 %s，目标 %s），尝试强制刷新",
            code,
            latest,
            target,
        )
        self.fetch_and_save_stock_data(code, force_refresh=True)
        latest = self._latest_bar_date(code)
        fresh = latest is not None and (target - latest).days <= max_gap
        if not fresh:
            logger.error(
                "[%s] 强制刷新后仍然过期（最新 %s，目标 %s，阈值 %s 天）",
                code,
                latest,
                target,
                max_gap,
            )
        return fresh, latest, target

    def process_single_stock(
        self,
        code: str,
        skip_analysis: bool = False,
        single_stock_notify: bool = False,
        report_type: ReportType = ReportType.SIMPLE,
        analysis_query_id: Optional[str] = None,
    ) -> Optional[AnalysisResult]:
        """
        处理单只股票的完整流程

        包括：
        1. 获取数据
        2. 保存数据
        3. AI 分析
        4. 单股推送（可选，#55）

        此方法会被线程池调用，需要处理好异常

        Args:
            analysis_query_id: 查询链路关联 id
            code: 股票代码
            skip_analysis: 是否跳过 AI 分析
            single_stock_notify: 是否启用单股推送模式（每分析完一只立即推送）
            report_type: 报告类型枚举（从配置读取，Issue #119）

        Returns:
            AnalysisResult 或 None
        """
        logger.info(f"========== 开始处理 {code} ==========")

        if not self._filter_supported_stock_codes([code]):
            return None

        from src.services.history_loader import set_frozen_target_date, reset_frozen_target_date
        frozen_td = get_market_today(get_market_for_stock(code))
        token = set_frozen_target_date(frozen_td)

        try:
            # Step 1: 获取并保存数据
            success, error = self.fetch_and_save_stock_data(code)
            
            if not success:
                logger.warning(f"[{code}] 数据获取失败: {error}")
                # 即使获取失败，也尝试用已有数据分析

            # 过期保护：数据落后超过阈值时不生成交易建议，避免用旧 K 线判断
            fresh, latest_bar, target_date = self._ensure_data_fresh(code)
            if not fresh:
                max_gap = int(getattr(self.config, "analysis_max_staleness_days", 7))
                message = (
                    f"行情数据过期：最新 {latest_bar or '无'}，目标 {target_date}"
                    f"（阈值 {max_gap} 天），已停止分析"
                )
                logger.error("[%s] %s", code, message)
                display_name = STOCK_NAME_MAP.get(code) or code
                return AnalysisResult(
                    code=code,
                    name=display_name,
                    sentiment_score=50,
                    trend_prediction="未知",
                    operation_advice="观望",
                    confidence_level="低",
                    analysis_summary=message,
                    risk_warning="行情数据过期，已停止分析；请检查数据源或网络后重试。",
                    success=False,
                    error_message=message,
                    data_sources="stale-data-guard",
                )
            
            # Step 2: AI 分析
            if skip_analysis:
                logger.info(f"[{code}] 跳过 AI 分析（dry-run 模式）")
                if not success:
                    return None

                display_name = STOCK_NAME_MAP.get(code)
                if not display_name:
                    try:
                        display_name = self.fetcher_manager.get_stock_name(code, allow_realtime=False)
                    except Exception:
                        display_name = ""

                return AnalysisResult(
                    code=code,
                    name=display_name or code,
                    sentiment_score=0,
                    trend_prediction="未分析",
                    operation_advice="仅拉取数据",
                    analysis_summary="dry-run 模式，仅验证数据链路。",
                    data_sources="dry-run",
                    success=True,
                )
            
            effective_query_id = analysis_query_id or self.query_id or uuid.uuid4().hex
            result = self.analyze_stock(code, report_type, query_id=effective_query_id)
            
            if result:
                if not result.success:
                    logger.warning(
                        f"[{code}] 分析未成功: {result.error_message or '未知错误'}"
                    )
                else:
                    logger.info(
                        f"[{code}] 分析完成: {result.operation_advice}, "
                        f"评分 {result.sentiment_score}"
                    )

                # Issue #55: single-stock notify when called directly (not via run())
                if single_stock_notify and result.success:
                    try:
                        self._send_single_stock_notification(result, report_type)
                    except Exception as notify_err:
                        logger.error("[%s] 单股推送异常: %s", code, notify_err)
                
            return result

        except Exception as e:
            # 捕获所有异常，确保单股失败不影响整体
            logger.exception(f"[{code}] 处理过程发生未知异常: {e}")
            return None
        finally:
            reset_frozen_target_date(token)

    def run(
        self,
        stock_codes: Optional[List[str]] = None,
        dry_run: bool = False,
        send_notification: bool = True,
        merge_notification: bool = False
    ) -> List[AnalysisResult]:
        """
        运行完整的分析流程

        流程：
        1. 获取待分析的股票列表
        2. 使用线程池并发处理
        3. 收集分析结果
        4. 发送通知

        Args:
            stock_codes: 股票代码列表（可选，默认使用配置中的自选股）
            dry_run: 是否仅获取数据不分析
            send_notification: 是否发送推送通知
            merge_notification: 是否合并推送（跳过本次推送，由 main 层合并个股+大盘后统一发送，Issue #190）

        Returns:
            分析结果列表
        """
        start_time = time.time()
        
        # 使用配置中的股票列表
        if stock_codes is None:
            self.config.refresh_stock_list()
            stock_codes = self.config.stock_list
        
        if not stock_codes:
            logger.error("未配置自选股列表，请在 .env 文件中设置 STOCK_LIST")
            return []

        stock_codes = self._filter_supported_stock_codes(list(stock_codes))
        if not stock_codes:
            logger.error("未识别到有效股票代码，请检查 STOCK_LIST 或命令行传入的股票列表")
            return []
        
        logger.info(f"===== 开始分析 {len(stock_codes)} 只股票 =====")
        logger.info(f"股票列表: {', '.join(stock_codes)}")
        logger.info(f"并发数: {self.max_workers}, 模式: {'仅获取数据' if dry_run else '完整分析'}")
        
        # === 批量预取实时行情（优化：按市场分组，避免跨市场缓存污染）===
        # 只有股票数量 >= 5 时才进行预取，少量股票直接逐个查询更高效
        if len(stock_codes) >= 5:
            # Group by market so that A-share prefetch only triggers CN sources
            from collections import defaultdict
            market_groups: dict = defaultdict(list)
            for sc in stock_codes:
                mkt = get_market_for_stock(sc) or "cn"
                market_groups[mkt].append(sc)
            total_prefetch = 0
            for mkt, codes_in_market in market_groups.items():
                if len(codes_in_market) >= 2:
                    count = self.fetcher_manager.prefetch_realtime_quotes(codes_in_market)
                    total_prefetch += count
                    if count > 0:
                        logger.info(f"[{mkt}] 批量预取 {len(codes_in_market)} 只股票行情 → 缓存 {count} 条")
            if total_prefetch > 0:
                logger.info(f"已启用按市场分组预取架构：{len(stock_codes)} 只股票，{len(market_groups)} 个市场")

        # Issue #455: 预取股票名称，避免并发分析时显示「股票xxxxx」
        # dry_run 仅做数据拉取，不需要名称预取，避免额外网络开销
        if not dry_run:
            self.fetcher_manager.prefetch_stock_names(stock_codes, use_bulk=False)

        # 单股推送模式（#55）：从配置读取
        single_stock_notify = getattr(self.config, 'single_stock_notify', False)
        # Issue #119: 从配置读取报告类型
        report_type_str = getattr(self.config, 'report_type', 'simple').lower()
        if report_type_str == 'brief':
            report_type = ReportType.BRIEF
        elif report_type_str == 'full':
            report_type = ReportType.FULL
        else:
            report_type = ReportType.SIMPLE
        # Issue #128: 从配置读取分析间隔
        analysis_delay = getattr(self.config, 'analysis_delay', 0)
        llm_min_interval = max(0.0, float(getattr(self.config, 'llm_min_interval', 0.0) or 0.0))
        effective_submit_delay = max(0.0, float(analysis_delay or 0.0) - llm_min_interval)

        if single_stock_notify:
            logger.info(f"已启用单股推送模式：每分析完一只股票立即推送（报告类型: {report_type_str}）")
        
        results: List[AnalysisResult] = []
        
        # 使用线程池并发处理
        # 注意：max_workers 设置较低（默认3）以避免触发反爬
        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            # 提交任务
            future_to_code = {}
            for idx, code in enumerate(stock_codes):
                future = executor.submit(
                    self.process_single_stock,
                    code,
                    skip_analysis=dry_run,
                    single_stock_notify=False,
                    report_type=report_type,  # Issue #119: 传递报告类型
                    analysis_query_id=uuid.uuid4().hex,
                )
                future_to_code[future] = code
                if idx < len(stock_codes) - 1 and effective_submit_delay > 0:
                    logger.debug(
                        f"等待 {effective_submit_delay} 秒后提交下一只股票 "
                        f"(analysis_delay={analysis_delay}, llm_min_interval={llm_min_interval})..."
                    )
                    time.sleep(effective_submit_delay)
            
            # 收集结果
            for future in as_completed(future_to_code):
                code = future_to_code[future]
                try:
                    result = future.result()
                    if result:
                        results.append(result)
                        if single_stock_notify and send_notification and not dry_run:
                            try:
                                self._send_single_stock_notification(result, report_type)
                            except Exception as e:
                                logger.error("[%s] 单股推送异常: %s", code, e)

                except Exception as e:
                    logger.error(f"[{code}] 任务执行失败: {e}")
        
        # 统计
        elapsed_time = time.time() - start_time
        
        # dry-run 模式下，数据获取成功即视为成功
        if dry_run:
            success_count = sum(1 for result in results if getattr(result, "success", False))
            fail_count = len(stock_codes) - success_count
        else:
            success_count = sum(1 for result in results if getattr(result, "success", True))
            fail_count = len(stock_codes) - success_count
        
        logger.info("===== 分析完成 =====")
        logger.info(f"成功: {success_count}, 失败: {fail_count}, 耗时: {elapsed_time:.2f} 秒")
        
        # 保存报告到本地文件（无论是否推送通知都保存）
        if results and not dry_run:
            self._save_local_report(results, report_type)

        # 发送通知（单股推送模式下跳过汇总推送，避免重复）
        if results and send_notification and not dry_run:
            if single_stock_notify:
                # 单股推送模式：只保存汇总报告，不再重复推送
                logger.info("单股推送模式：跳过汇总推送，仅保存报告到本地")
                self._send_notifications(results, report_type, skip_push=True)
            elif merge_notification:
                # 合并模式（Issue #190）：仅保存，不推送，由 main 层合并个股+大盘后统一发送
                logger.info("合并推送模式：跳过本次推送，将在个股+大盘复盘后统一发送")
                self._send_notifications(results, report_type, skip_push=True)
            else:
                self._send_notifications(results, report_type)
        
        return results
    
    def _save_local_report(
        self,
        results: List[AnalysisResult],
        report_type: ReportType = ReportType.SIMPLE,
    ) -> None:
        """保存分析报告到本地文件（与通知推送解耦；美股按盘前/盘后拆分归档避免覆盖）"""
        try:
            report = self._generate_aggregate_report(results, report_type)
            codes = [getattr(r, "code", "") for r in (results or []) if getattr(r, "code", "")]
            is_us_only = bool(codes) and all((get_market_for_stock(c) or "") == "us" for c in codes)
            if is_us_only:
                us_session = get_market_session("us")
                us_today = get_market_today("us")
                us_date_str = us_today.strftime("%Y%m%d")
                if self._is_before_regular_open("us", us_today, us_session):
                    suffix = "_pre"
                elif us_session == "trading":
                    suffix = "_intraday"
                else:
                    suffix = "_post"
                filepath = self.notifier.save_report_to_file(report, f"report_{us_date_str}{suffix}.md")
            else:
                filepath = self.notifier.save_report_to_file(report)
            logger.info(f"决策仪表盘日报已保存: {filepath}")
        except Exception as e:
            logger.error(f"保存本地报告失败: {e}")

    def _send_notifications(
        self,
        results: List[AnalysisResult],
        report_type: ReportType = ReportType.SIMPLE,
        skip_push: bool = False,
    ) -> None:
        """
        发送分析结果通知
        
        生成决策仪表盘格式的报告
        
        Args:
            results: 分析结果列表
            skip_push: 是否跳过推送（仅保存到本地，用于单股推送模式）
        """
        try:
            logger.info("生成决策仪表盘日报...")
            report = self._generate_aggregate_report(results, report_type)
            
            # 跳过推送（单股推送模式 / 合并模式：报告已由 _save_local_report 保存）
            if skip_push:
                return
            
            # 推送通知
            if self.notifier.is_available():
                channels = self.notifier.get_available_channels()
                context_success = self.notifier.send_to_context(report)

                # Issue #455: Markdown 转图片（与 notification.send 逻辑一致）
                from src.md2img import markdown_to_image

                channels_needing_image = {
                    ch for ch in channels
                    if ch.value in self.notifier._markdown_to_image_channels
                }
                non_wechat_channels_needing_image = {
                    ch for ch in channels_needing_image if ch != NotificationChannel.WECHAT
                }

                def _get_md2img_hint() -> str:
                    try:
                        engine = getattr(get_config(), "md2img_engine", "wkhtmltoimage")
                    except Exception:
                        engine = "wkhtmltoimage"
                    return (
                        "npm i -g markdown-to-file" if engine == "markdown-to-file"
                        else "wkhtmltopdf (apt install wkhtmltopdf / brew install wkhtmltopdf)"
                    )

                image_bytes = None
                if non_wechat_channels_needing_image:
                    image_bytes = markdown_to_image(
                        report, max_chars=self.notifier._markdown_to_image_max_chars
                    )
                    if image_bytes:
                        logger.info(
                            "Markdown 已转换为图片，将向 %s 发送图片",
                            [ch.value for ch in non_wechat_channels_needing_image],
                        )
                    else:
                        logger.warning(
                            "Markdown 转图片失败，将回退为文本发送。请检查 MARKDOWN_TO_IMAGE_CHANNELS 配置并安装 %s",
                            _get_md2img_hint(),
                        )

                # 企业微信：只发精简版（平台限制）
                wechat_success = False
                if NotificationChannel.WECHAT in channels:
                    if report_type == ReportType.BRIEF:
                        dashboard_content = self.notifier.generate_brief_report(results)
                    else:
                        dashboard_content = self.notifier.generate_wechat_dashboard(results)
                    logger.info(f"企业微信仪表盘长度: {len(dashboard_content)} 字符")
                    logger.debug(f"企业微信推送内容:\n{dashboard_content}")
                    wechat_image_bytes = None
                    if NotificationChannel.WECHAT in channels_needing_image:
                        wechat_image_bytes = markdown_to_image(
                            dashboard_content,
                            max_chars=self.notifier._markdown_to_image_max_chars,
                        )
                        if wechat_image_bytes is None:
                            logger.warning(
                                "企业微信 Markdown 转图片失败，将回退为文本发送。请检查 MARKDOWN_TO_IMAGE_CHANNELS 配置并安装 %s",
                                _get_md2img_hint(),
                            )
                    use_image = self.notifier._should_use_image_for_channel(
                        NotificationChannel.WECHAT, wechat_image_bytes
                    )
                    if use_image:
                        wechat_success = self.notifier._send_wechat_image(wechat_image_bytes)
                    else:
                        wechat_success = self.notifier.send_to_wechat(dashboard_content)

                # 其他渠道：发完整报告（避免自定义 Webhook 被 wechat 截断逻辑污染）
                non_wechat_success = False
                stock_email_groups = getattr(self.config, 'stock_email_groups', []) or []
                for channel in channels:
                    if channel == NotificationChannel.WECHAT:
                        continue
                    if channel == NotificationChannel.FEISHU:
                        non_wechat_success = self.notifier.send_to_feishu(report) or non_wechat_success
                    elif channel == NotificationChannel.TELEGRAM:
                        use_image = self.notifier._should_use_image_for_channel(
                            channel, image_bytes
                        )
                        if use_image:
                            result = self.notifier._send_telegram_photo(image_bytes)
                        else:
                            result = self.notifier.send_to_telegram(report)
                        non_wechat_success = result or non_wechat_success
                    elif channel == NotificationChannel.EMAIL:
                        if stock_email_groups:
                            code_to_emails: Dict[str, Optional[List[str]]] = {}
                            for r in results:
                                if r.code not in code_to_emails:
                                    emails = []
                                    for stocks, emails_list in stock_email_groups:
                                        if r.code in stocks:
                                            emails.extend(emails_list)
                                    code_to_emails[r.code] = list(dict.fromkeys(emails)) if emails else None
                            emails_to_results: Dict[Optional[Tuple], List] = defaultdict(list)
                            for r in results:
                                recs = code_to_emails.get(r.code)
                                key = tuple(recs) if recs else None
                                emails_to_results[key].append(r)
                            for key, group_results in emails_to_results.items():
                                grp_report = self._generate_aggregate_report(group_results, report_type)
                                grp_image_bytes = None
                                if channel.value in self.notifier._markdown_to_image_channels:
                                    grp_image_bytes = markdown_to_image(
                                        grp_report,
                                        max_chars=self.notifier._markdown_to_image_max_chars,
                                    )
                                use_image = self.notifier._should_use_image_for_channel(
                                    channel, grp_image_bytes
                                )
                                receivers = list(key) if key is not None else None
                                if use_image:
                                    result = self.notifier._send_email_with_inline_image(
                                        grp_image_bytes, receivers=receivers
                                    )
                                else:
                                    result = self.notifier.send_to_email(
                                        grp_report, receivers=receivers
                                    )
                                non_wechat_success = result or non_wechat_success
                        else:
                            use_image = self.notifier._should_use_image_for_channel(
                                channel, image_bytes
                            )
                            if use_image:
                                result = self.notifier._send_email_with_inline_image(image_bytes)
                            else:
                                result = self.notifier.send_to_email(report)
                            non_wechat_success = result or non_wechat_success
                    elif channel == NotificationChannel.CUSTOM:
                        use_image = self.notifier._should_use_image_for_channel(
                            channel, image_bytes
                        )
                        if use_image:
                            result = self.notifier._send_custom_webhook_image(
                                image_bytes, fallback_content=report
                            )
                        else:
                            result = self.notifier.send_to_custom(report)
                        non_wechat_success = result or non_wechat_success
                    elif channel == NotificationChannel.PUSHPLUS:
                        non_wechat_success = self.notifier.send_to_pushplus(report) or non_wechat_success
                    elif channel == NotificationChannel.SERVERCHAN3:
                        non_wechat_success = self.notifier.send_to_serverchan3(report) or non_wechat_success
                    elif channel == NotificationChannel.DISCORD:
                        non_wechat_success = self.notifier.send_to_discord(report) or non_wechat_success
                    elif channel == NotificationChannel.PUSHOVER:
                        non_wechat_success = self.notifier.send_to_pushover(report) or non_wechat_success
                    elif channel == NotificationChannel.ASTRBOT:
                        non_wechat_success = self.notifier.send_to_astrbot(report) or non_wechat_success
                    else:
                        logger.warning(f"未知通知渠道: {channel}")

                success = wechat_success or non_wechat_success or context_success
                if success:
                    logger.info("决策仪表盘推送成功")
                else:
                    logger.warning("决策仪表盘推送失败")
            else:
                logger.info("通知渠道未配置，跳过推送")
                
        except Exception as e:
            import traceback
            logger.error(f"发送通知失败: {e}\n{traceback.format_exc()}")

    def _generate_aggregate_report(
        self,
        results: List[AnalysisResult],
        report_type: ReportType,
    ) -> str:
        """Generate aggregate report with backward-compatible notifier fallback."""
        generator = getattr(self.notifier, "generate_aggregate_report", None)
        if callable(generator):
            return generator(results, report_type)
        if report_type == ReportType.BRIEF and hasattr(self.notifier, "generate_brief_report"):
            return self.notifier.generate_brief_report(results)
        return self.notifier.generate_dashboard_report(results)
