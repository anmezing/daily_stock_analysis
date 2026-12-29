# -*- coding: utf-8 -*-
"""
===================================
股票自选股智能分析系统 - 主调度程序
===================================

职责：
1. 协调各模块完成股票分析流程
2. 实现低并发的线程池调度
3. 全局异常处理，确保单股失败不影响整体
4. 提供命令行入口

使用方式：
    python main.py              # 正常运行
    python main.py --debug      # 调试模式
    python main.py --dry-run    # 仅获取数据不分析

交易理念（已融入分析）：
- 严进策略：不追高，乖离率 > 5% 不买入
- 趋势交易：只做 MA5>MA10>MA20 多头排列
- 效率优先：关注筹码集中度好的股票
- 买点偏好：缩量回踩 MA5/MA10 支撑
"""
import os
from pathlib import Path
from typing import Any, Dict, Optional

from dotenv import dotenv_values
from src.config import setup_env

_INITIAL_PROCESS_ENV = dict(os.environ)
setup_env()

# 代理配置 - 通过 USE_PROXY 环境变量控制，默认关闭
# GitHub Actions 环境自动跳过代理配置
if os.getenv("GITHUB_ACTIONS") != "true" and os.getenv("USE_PROXY", "false").lower() == "true":
    # 本地开发环境，启用代理（可在 .env 中配置 PROXY_HOST 和 PROXY_PORT）
    proxy_host = os.getenv("PROXY_HOST", "127.0.0.1")
    proxy_port = os.getenv("PROXY_PORT", "10809")
    proxy_url = f"http://{proxy_host}:{proxy_port}"
    os.environ["http_proxy"] = proxy_url
    os.environ["https_proxy"] = proxy_url

import argparse
import json
import logging
import sys
import time
import uuid
from datetime import datetime, timezone, timedelta
from typing import List, Tuple

from data_provider.base import canonical_stock_code
from src.webui_frontend import prepare_webui_frontend_assets
from src.config import get_config, Config
from src.logging_config import setup_logging, RelativePathFormatter


logger = logging.getLogger(__name__)
_RUNTIME_ENV_FILE_KEYS = set()


def _get_active_env_path() -> Path:
    env_file = os.getenv("ENV_FILE")
    if env_file:
        return Path(env_file)
    return Path(__file__).resolve().parent / ".env"


def _read_active_env_values() -> Optional[Dict[str, str]]:
    env_path = _get_active_env_path()
    if not env_path.exists():
        return {}

    try:
        values = dotenv_values(env_path)
    except Exception as exc:  # pragma: no cover - defensive branch
        logger.warning("读取配置文件 %s 失败，继续沿用当前环境变量: %s", env_path, exc)
        return None

    return {
        str(key): "" if value is None else str(value)
        for key, value in values.items()
        if key is not None
    }


_ACTIVE_ENV_FILE_VALUES = _read_active_env_values() or {}
_RUNTIME_ENV_FILE_KEYS = {
    key for key in _ACTIVE_ENV_FILE_VALUES
    if key not in _INITIAL_PROCESS_ENV
}

# setup_env() already ran at import time above.
_env_bootstrapped = True


def _bootstrap_environment() -> None:
    """Load .env and apply optional local proxy settings.

    Guarded to be idempotent so it can safely be called from lazy-import
    paths used by API / bot consumers.
    """
    global _env_bootstrapped
    if _env_bootstrapped:
        return

    from src.config import setup_env

    setup_env()

    if os.getenv("GITHUB_ACTIONS") != "true" and os.getenv("USE_PROXY", "false").lower() == "true":
        proxy_host = os.getenv("PROXY_HOST", "127.0.0.1")
        proxy_port = os.getenv("PROXY_PORT", "10809")
        proxy_url = f"http://{proxy_host}:{proxy_port}"
        os.environ["http_proxy"] = proxy_url
        os.environ["https_proxy"] = proxy_url

    _env_bootstrapped = True


def _setup_bootstrap_logging(debug: bool = False) -> None:
    """Initialize stderr-only logging before config is loaded.

    File handlers are deferred until ``config.log_dir`` is known (via the
    subsequent ``setup_logging()`` call) so that healthy runs never create
    log files in a hard-coded directory.
    """
    level = logging.DEBUG if debug else logging.INFO
    root = logging.getLogger()
    root.setLevel(level)
    if not any(
        isinstance(h, logging.StreamHandler) and getattr(h, "stream", None) is sys.stderr
        for h in root.handlers
    ):
        handler = logging.StreamHandler(sys.stderr)
        handler.setLevel(level)
        handler.setFormatter(
            RelativePathFormatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
        root.addHandler(handler)


def _get_stock_analysis_pipeline():
    """Lazily import StockAnalysisPipeline for external consumers.

    Also ensures env/proxy bootstrap has run so that API / bot consumers
    that never call ``main()`` still get ``USE_PROXY`` applied.
    """
    _bootstrap_environment()
    from src.core.pipeline import StockAnalysisPipeline as _Pipeline

    return _Pipeline


class _LazyPipelineDescriptor:
    """Descriptor that resolves StockAnalysisPipeline on first attribute access."""

    _resolved = None

    def __set_name__(self, owner, name):
        self._name = name

    def __get__(self, obj, objtype=None):
        if self._resolved is None:
            self._resolved = _get_stock_analysis_pipeline()
        return self._resolved


class _ModuleExports:
    StockAnalysisPipeline = _LazyPipelineDescriptor()


_exports = _ModuleExports()


def __getattr__(name: str):
    if name == "StockAnalysisPipeline":
        return _exports.StockAnalysisPipeline
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _reload_env_file_values_preserving_overrides() -> None:
    """Refresh `.env`-managed env vars without clobbering process env overrides."""
    global _RUNTIME_ENV_FILE_KEYS

    latest_values = _read_active_env_values()
    if latest_values is None:
        return

    managed_keys = {
        key for key in latest_values
        if key not in _INITIAL_PROCESS_ENV
    }

    for key in _RUNTIME_ENV_FILE_KEYS - managed_keys:
        os.environ.pop(key, None)

    for key in managed_keys:
        os.environ[key] = latest_values[key]

    _RUNTIME_ENV_FILE_KEYS = managed_keys


def parse_arguments() -> argparse.Namespace:
    """解析命令行参数"""
    parser = argparse.ArgumentParser(
        description='A股自选股智能分析系统',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='''
示例:
  python main.py                    # 正常运行
  python main.py --debug            # 调试模式
  python main.py --dry-run          # 仅获取数据，不进行 AI 分析
  python main.py --stocks 600519,000001  # 指定分析特定股票
  python main.py --no-notify        # 不发送推送通知
  python main.py --single-notify    # 启用单股推送模式（每分析完一只立即推送）
  python main.py --schedule         # 启用定时任务模式
  python main.py --market-review    # 仅运行大盘复盘
        '''
    )

    parser.add_argument(
        '--debug',
        action='store_true',
        help='启用调试模式，输出详细日志'
    )

    parser.add_argument(
        '--dry-run',
        action='store_true',
        help='仅获取数据，不进行 AI 分析'
    )

    parser.add_argument(
        '--stocks',
        type=str,
        help='指定要分析的股票代码，逗号分隔（覆盖配置文件）'
    )

    parser.add_argument(
        '--no-notify',
        action='store_true',
        help='不发送推送通知'
    )

    parser.add_argument(
        '--single-notify',
        action='store_true',
        help='启用单股推送模式：每分析完一只股票立即推送，而不是汇总推送'
    )

    parser.add_argument(
        '--workers',
        type=int,
        default=None,
        help='并发线程数（默认使用配置值）'
    )

    parser.add_argument(
        '--schedule',
        action='store_true',
        help='启用定时任务模式，每日定时执行'
    )

    parser.add_argument(
        '--no-run-immediately',
        action='store_true',
        help='定时任务启动时不立即执行一次'
    )

    parser.add_argument(
        '--market-review',
        action='store_true',
        help='仅运行大盘复盘分析'
    )

    parser.add_argument(
        '--no-market-review',
        action='store_true',
        help='跳过大盘复盘分析'
    )

    parser.add_argument(
        '--force-run',
        action='store_true',
        help='跳过交易日检查，强制执行全量分析（Issue #373）'
    )

    parser.add_argument(
        '--screen',
        action='store_true',
        help='运行热门板块选股（领涨板块 → 板块内潜力股）'
    )

    parser.add_argument(
        '--screen-top',
        type=int,
        default=10,
        help='选股输出数量（默认 10）'
    )

    parser.add_argument(
        '--screen-analyze',
        action='store_true',
        help='选股后直接把 Top N 交给完整分析链路（会调用 LLM）'
    )

    parser.add_argument(
        '--screen-min-score',
        type=float,
        default=65.0,
        help='选股最低评分（默认 65，低于该分数不输出）'
    )

    parser.add_argument(
        '--screen-backtest',
        action='store_true',
        help='附带一段粗略的 walk-forward 验证（10 日超额胜率）'
    )

    parser.add_argument(
        '--screen-schedule',
        action='store_true',
        help='选股独立定时任务（默认 08:30 容器时区，独立 state 文件）'
    )

    parser.add_argument(
        '--analyze-pool',
        action='store_true',
        help='选股后对当前股池中仍在跟踪的标的跑完整分析（会调用 LLM）'
    )

    parser.add_argument(
        '--webui',
        action='store_true',
        help='启动 Web 管理界面'
    )

    parser.add_argument(
        '--webui-only',
        action='store_true',
        help='仅启动 Web 服务，不执行自动分析'
    )

    parser.add_argument(
        '--serve',
        action='store_true',
        help='启动 FastAPI 后端服务（同时执行分析任务）'
    )

    parser.add_argument(
        '--serve-only',
        action='store_true',
        help='仅启动 FastAPI 后端服务，不自动执行分析'
    )

    parser.add_argument(
        '--port',
        type=int,
        default=8000,
        help='FastAPI 服务端口（默认 8000）'
    )

    parser.add_argument(
        '--host',
        type=str,
        default='0.0.0.0',
        help='FastAPI 服务监听地址（默认 0.0.0.0）'
    )

    parser.add_argument(
        '--no-context-snapshot',
        action='store_true',
        help='不保存分析上下文快照'
    )

    # === Backtest ===
    parser.add_argument(
        '--backtest',
        action='store_true',
        help='运行回测（对历史分析结果进行评估）'
    )

    parser.add_argument(
        '--backtest-code',
        type=str,
        default=None,
        help='仅回测指定股票代码'
    )

    parser.add_argument(
        '--backtest-days',
        type=int,
        default=None,
        help='回测评估窗口（交易日数，默认使用配置）'
    )

    parser.add_argument(
        '--backtest-force',
        action='store_true',
        help='强制回测（即使已有回测结果也重新计算）'
    )

    return parser.parse_args()


def _compute_trading_day_filter(
    config: Config,
    args: argparse.Namespace,
    stock_codes: List[str],
) -> Tuple[List[str], Optional[str], bool]:
    """
    Compute filtered stock list and effective market review region (Issue #373).

    Returns:
        (filtered_codes, effective_region, should_skip_all)
        - effective_region None = use config default (check disabled)
        - effective_region '' = all relevant markets closed, skip market review
        - should_skip_all: skip entire run when no stocks and no market review to run
    """
    force_run = getattr(args, 'force_run', False)
    if force_run or not getattr(config, 'trading_day_check_enabled', True):
        return (stock_codes, None, False)

    from src.core.trading_calendar import (
        get_market_for_stock,
        get_open_markets_today,
        compute_effective_region,
    )

    open_markets = get_open_markets_today()
    filtered_codes = []
    for code in stock_codes:
        mkt = get_market_for_stock(code)
        if mkt is None:
            logger.warning("无法识别股票代码，已跳过: %s", code)
            continue
        if mkt in open_markets:
            filtered_codes.append(code)

    if config.market_review_enabled and not getattr(args, 'no_market_review', False):
        effective_region = compute_effective_region(
            getattr(config, 'market_review_region', 'cn') or 'cn', open_markets
        )
    else:
        effective_region = None

    should_skip_all = (not filtered_codes) and (effective_region or '') == ''
    return (filtered_codes, effective_region, should_skip_all)


def _iter_effective_config_warnings(config: Config, stock_codes: Optional[List[str]]) -> List[str]:
    """Filter config warnings that are superseded by explicit CLI inputs."""
    warnings = list(config.validate())
    if stock_codes:
        warnings = [warning for warning in warnings if warning != "未配置自选股列表 (STOCK_LIST)"]
    return warnings


def _filter_recognized_stock_codes(stock_codes: List[str]) -> List[str]:
    """Always drop syntactically unrecognized stock codes before entering the pipeline."""
    from src.core.trading_calendar import get_market_for_stock

    filtered_codes = []
    for code in stock_codes:
        market = get_market_for_stock(code)
        if market is None:
            logger.warning("无法识别股票代码，已跳过: %s", code)
            continue
        filtered_codes.append(code)
    return filtered_codes


def run_full_analysis(
    config: Config,
    args: argparse.Namespace,
    stock_codes: Optional[List[str]] = None
):
    """
    执行完整的分析流程（个股 + 大盘复盘）

    这是定时任务调用的主函数
    """
    # Import pipeline modules outside the broad try/except so that import-time
    # failures propagate to the caller instead of being silently swallowed.
    from src.core.market_review import run_market_review
    from src.core.pipeline import StockAnalysisPipeline

    try:
        # Issue #529: Hot-reload STOCK_LIST from .env on each scheduled run
        if stock_codes is None:
            config.refresh_stock_list()

        # Issue #373: Trading day filter (per-stock, per-market)
        effective_codes = stock_codes if stock_codes is not None else config.stock_list
        if not effective_codes:
            logger.error("未配置自选股列表，请在 .env 文件中设置 STOCK_LIST")
            return
        effective_codes = _filter_recognized_stock_codes(effective_codes)
        if not effective_codes:
            logger.error("未识别到有效股票代码，请检查 STOCK_LIST 或命令行 --stocks 参数")
            return
        filtered_codes, effective_region, should_skip = _compute_trading_day_filter(
            config, args, effective_codes
        )
        if should_skip:
            logger.info(
                "今日所有相关市场均为非交易日，跳过执行。可使用 --force-run 强制执行。"
            )
            return
        if set(filtered_codes) != set(effective_codes):
            skipped = set(effective_codes) - set(filtered_codes)
            logger.info("今日休市股票已跳过: %s", skipped)
        stock_codes = filtered_codes

        # 命令行参数 --single-notify 覆盖配置（#55）
        if getattr(args, 'single_notify', False):
            config.single_stock_notify = True

        # Issue #190: 个股与大盘复盘合并推送
        merge_notification = (
            getattr(config, 'merge_email_notification', False)
            and config.market_review_enabled
            and not getattr(args, 'no_market_review', False)
            and not config.single_stock_notify
        )

        # 创建调度器
        save_context_snapshot = None
        if getattr(args, 'no_context_snapshot', False):
            save_context_snapshot = False
        query_id = uuid.uuid4().hex
        pipeline = StockAnalysisPipeline(
            config=config,
            max_workers=args.workers,
            query_id=query_id,
            query_source="cli",
            save_context_snapshot=save_context_snapshot
        )

        # 1. 运行个股分析
        results = pipeline.run(
            stock_codes=stock_codes,
            dry_run=args.dry_run,
            send_notification=not args.no_notify,
            merge_notification=merge_notification
        )

        # Issue #128: 分析间隔 - 在个股分析和大盘分析之间添加延迟
        analysis_delay = getattr(config, 'analysis_delay', 0)
        if (
            analysis_delay > 0
            and config.market_review_enabled
            and not args.no_market_review
            and effective_region != ''
        ):
            logger.info(f"等待 {analysis_delay} 秒后执行大盘复盘（避免API限流）...")
            time.sleep(analysis_delay)

        # 2. 运行大盘复盘（如果启用且不是仅个股模式）
        market_report = ""
        if (
            config.market_review_enabled
            and not args.no_market_review
            and effective_region != ''
        ):
            review_result = run_market_review(
                notifier=pipeline.notifier,
                analyzer=pipeline.analyzer,
                search_service=pipeline.search_service,
                send_notification=not args.no_notify,
                merge_notification=merge_notification,
                override_region=effective_region,
            )
            # 如果有结果，赋值给 market_report 用于后续飞书文档生成
            if review_result:
                market_report = review_result

        # Issue #190: 合并推送（个股+大盘复盘）
        if merge_notification and (results or market_report) and not args.no_notify:
            # Issue #1055: log warning when stock results are empty
            if not results:
                logger.warning(
                "合并推送模式：个股分析无结果，仅推送大盘复盘 (Issue #1055: 检查上游个股分析是否全部失败)"
                )
            parts = []
            if market_report:
                parts.append(f"# 📈 大盘复盘\n\n{market_report}")
            if results:
                dashboard_content = pipeline.notifier.generate_aggregate_report(
                    results,
                    getattr(config, 'report_type', 'simple'),
                )
                parts.append(f"# 🚀 个股决策仪表盘\n\n{dashboard_content}")
            if parts:
                combined_content = "\n\n---\n\n".join(parts)
                if pipeline.notifier.is_available():
                    if pipeline.notifier.send(combined_content, email_send_to_all=True):
                        logger.info("已合并推送（个股+大盘复盘）")
                    else:
                        logger.warning("合并推送失败")

        # === Auto backtest（前置至快捷面板前：利用刚刷新的昨日收盘日线即时结算最新信号，供面板展示近期战绩） ===
        try:
            if getattr(config, 'backtest_enabled', False) and not getattr(args, 'dry_run', False):
                from src.services.backtest_service import BacktestService

                logger.info("开始自动回测...")
                service = BacktestService()
                stats = service.run_backtest(
                    force=False,
                    eval_window_days=getattr(config, 'backtest_eval_window_days', 10),
                    min_age_days=getattr(config, 'backtest_min_age_days', None),
                    limit=200,
                )
                logger.info(
                    f"自动回测完成: processed={stats.get('processed')} saved={stats.get('saved')} "
                    f"completed={stats.get('completed')} insufficient={stats.get('insufficient')} errors={stats.get('errors')}"
                )
        except Exception as e:
            logger.warning(f"自动回测失败（已忽略）: {e}")

        # 输出摘要
        if results:
            logger.info("\n===== 分析结果摘要 =====")
            for r in sorted(results, key=lambda x: x.sentiment_score, reverse=True):
                emoji = r.get_emoji()
                logger.info(
                    f"{emoji} {r.name}({r.code}): {r.operation_advice} | "
                    f"评分 {r.sentiment_score} | {r.trend_prediction}"
                )
            if not args.no_notify and os.getenv("GITHUB_ACTIONS") != "true":
                _maybe_send_telegram_quick_panel(
                    config,
                    pipeline.notifier,
                    results,
                    requested_codes=stock_codes,
                    include_unlisted_holdings=not bool(getattr(args, "stocks", None)),
                )

        logger.info("\n任务执行完成")

        # === 新增：生成飞书云文档 ===
        try:
            from src.feishu_doc import FeishuDocManager

            feishu_doc = FeishuDocManager()
            if feishu_doc.is_configured() and (results or market_report):
                logger.info("正在创建飞书云文档...")

                # 1. 准备标题 "01-01 13:01大盘复盘"
                tz_cn = timezone(timedelta(hours=8))
                now = datetime.now(tz_cn)
                doc_title = f"{now.strftime('%Y-%m-%d %H:%M')} 大盘复盘"

                # 2. 准备内容 (拼接个股分析和大盘复盘)
                full_content = ""

                # 添加大盘复盘内容（如果有）
                if market_report:
                    full_content += f"# 📈 大盘复盘\n\n{market_report}\n\n---\n\n"

                # 添加个股决策仪表盘（使用 NotificationService 生成，按 report_type 分支）
                if results:
                    dashboard_content = pipeline.notifier.generate_aggregate_report(
                        results,
                        getattr(config, 'report_type', 'simple'),
                    )
                    full_content += f"# 🚀 个股决策仪表盘\n\n{dashboard_content}"

                # 3. 创建文档
                doc_url = feishu_doc.create_daily_doc(doc_title, full_content)
                if doc_url:
                    logger.info(f"飞书云文档创建成功: {doc_url}")
                    # 可选：将文档链接也推送到群里
                    if not args.no_notify:
                        pipeline.notifier.send(f"[{now.strftime('%Y-%m-%d %H:%M')}] 复盘文档创建成功: {doc_url}")

        except Exception as e:
            logger.error(f"飞书文档生成失败: {e}")

    except Exception as e:
        logger.exception(f"分析流程执行失败: {e}")


def start_api_server(host: str, port: int, config: Config) -> None:
    """
    在后台线程启动 FastAPI 服务

    Args:
        host: 监听地址
        port: 监听端口
        config: 配置对象
    """
    import threading
    import uvicorn

    def run_server():
        level_name = (config.log_level or "INFO").lower()
        uvicorn.run(
            "api.app:app",
            host=host,
            port=port,
            log_level=level_name,
            log_config=None,
        )

    thread = threading.Thread(target=run_server, daemon=True)
    thread.start()
    logger.info(f"FastAPI 服务已启动: http://{host}:{port}")


def _is_truthy_env(var_name: str, default: str = "true") -> bool:
    """Parse common truthy / falsy environment values."""
    value = os.getenv(var_name, default).strip().lower()
    return value not in {"0", "false", "no", "off"}


def start_bot_stream_clients(config: Config) -> None:
    """Start bot stream clients when enabled in config."""
    # 启动钉钉 Stream 客户端
    if config.dingtalk_stream_enabled:
        try:
            from bot.platforms import start_dingtalk_stream_background, DINGTALK_STREAM_AVAILABLE
            if DINGTALK_STREAM_AVAILABLE:
                if start_dingtalk_stream_background():
                    logger.info("[Main] Dingtalk Stream client started in background.")
                else:
                    logger.warning("[Main] Dingtalk Stream client failed to start.")
            else:
                logger.warning("[Main] Dingtalk Stream enabled but SDK is missing.")
                logger.warning("[Main] Run: pip install dingtalk-stream")
        except Exception as exc:
            logger.error(f"[Main] Failed to start Dingtalk Stream client: {exc}")

    # 启动飞书 Stream 客户端
    if getattr(config, 'feishu_stream_enabled', False):
        try:
            from bot.platforms import start_feishu_stream_background, FEISHU_SDK_AVAILABLE
            if FEISHU_SDK_AVAILABLE:
                if start_feishu_stream_background():
                    logger.info("[Main] Feishu Stream client started in background.")
                else:
                    logger.warning("[Main] Feishu Stream client failed to start.")
            else:
                logger.warning("[Main] Feishu Stream enabled but SDK is missing.")
                logger.warning("[Main] Run: pip install lark-oapi")
        except Exception as exc:
            logger.error(f"[Main] Failed to start Feishu Stream client: {exc}")

    # 启动 Telegram 双向交互轮询（带单实例租约锁；分容器部署下 server 可设 TELEGRAM_BOT_POLLING=false）
    try:
        from bot.platforms.telegram_poller import start_telegram_poller_if_enabled

        start_telegram_poller_if_enabled(config)
    except Exception as exc:
        logger.warning(f"[Main] Telegram interactive poller skipped: {exc}")


def _build_recent_backtest_panel_lines(escape_fn: Any) -> List[str]:
    """Build a compact 1-2 line recent backtest verification scorecard for the morning Telegram panel."""
    try:
        from sqlalchemy import and_, desc, select
        from src.core.backtest_engine import BacktestEngine
        from src.services.backtest_service import BacktestService
        from src.storage import BacktestResult, get_db

        cfg_now = get_config()
        entry_mode = BacktestEngine._normalize_entry_mode(
            getattr(cfg_now, "backtest_entry_mode", "next_open")
        )
        effective_engine_version = BacktestService._effective_engine_version(
            str(getattr(cfg_now, "backtest_engine_version", "v1")),
            entry_mode,
        )

        cutoff_day = (datetime.now() - timedelta(days=21)).date()
        # 只用一个期限，与 Web 汇总、周报同口径：优先主回测窗口，没有已结算样本时退到最短的已结算窗口
        primary_win = int(getattr(cfg_now, "backtest_eval_window_days", 10) or 10)

        def _query(window: Optional[int]) -> List[Any]:
            conditions = [
                BacktestResult.eval_status == "completed",
                BacktestResult.engine_version == effective_engine_version,
                BacktestResult.analysis_date >= cutoff_day,
            ]
            if window is not None:
                conditions.append(BacktestResult.eval_window_days == window)
            with get_db().get_session() as session:
                return list(
                    session.execute(
                        select(BacktestResult)
                        .where(and_(*conditions))
                        .order_by(
                            BacktestResult.eval_window_days.asc(),
                            desc(BacktestResult.analysis_date),
                            desc(BacktestResult.evaluated_at),
                        )
                        .limit(120)
                    ).scalars().all()
                )

        # 与 Web 汇总、周报同一缺省期限规则：只用主窗口，没有样本时如实说明，不换别的窗口
        rows = _query(primary_win)
        target_win = primary_win
        window_label = "1日次日验证" if target_win == 1 else f"{target_win}日窗口"
        if not rows:
            return [f"\n📈 *AI信号{window_label}*：近3周暂无已结算样本"]
        pool = rows

        deduped: List[Any] = []
        seen_ids: set = set()
        for r in pool:
            hid = getattr(r, "analysis_history_id", None)
            key = hid if hid is not None else id(r)
            if key in seen_ids:
                continue
            seen_ids.add(key)
            deduped.append(r)

        if not deduped:
            return []

        # 正收益率、区间胜率、方向命中率分别给出分母，口径见 BacktestEngine.signal_scoreboard
        board = BacktestEngine.signal_scoreboard(deduped)
        headline = BacktestEngine.format_scoreboard(board)
        bits = [f"近3周已验 {len(deduped)} 笔"] + ([headline] if headline else [])

        out = [f"\n📈 *AI信号{window_label}*：{'｜'.join(bits)}"]
        latest_day = deduped[0].analysis_date
        latest_samples = [r for r in deduped if r.analysis_date == latest_day][:3]
        sample_txts: List[str] = []
        for r in latest_samples:
            sym = escape_fn(str(r.code or ""))
            adv = escape_fn(str(r.operation_advice or "")[:6])
            ret = r.stock_return_pct
            ret_txt = f"{float(ret):+.2f}%" if ret is not None else "0.00%"
            mark = "✅" if r.direction_correct is True else ("❌" if r.direction_correct is False else "➖")
            sample_txts.append(f"{sym} {adv}({ret_txt}{mark})")
        if sample_txts:
            out.append(f"• 最新结算({latest_day})：{'、'.join(sample_txts)}")
        return out
    except Exception as exc:
        logger.debug("[Main] 构建回测战绩简报跳过: %s", exc)
        return []


# Telegram InlineKeyboardMarkup supports up to 100 buttons total per message;
# 45 stock rows * 2 buttons + 1 top utility row (3 buttons) = 93 buttons (safely < 100).
_MAX_QUICK_PANEL_BUTTON_ROWS = 45


def _maybe_send_telegram_quick_panel(
    config: Config,
    notifier: Any,
    results: List[Any],
    *,
    requested_codes: Optional[List[str]] = None,
    include_unlisted_holdings: bool = True,
) -> None:
    """在服务器推送完盘前/日常报告后，附送一张 Telegram 快捷记账与盯盘状态面板。"""
    try:
        polling_mode = str(getattr(config, "telegram_bot_polling", "auto") or "auto").strip().lower()
        if polling_mode in ("false", "0", "no", "off", "disabled"):
            return
        if not hasattr(notifier, "send_telegram_with_keyboard") or not notifier._is_telegram_configured():
            return
        from src.core.trading_calendar import get_market_for_stock
        from src.notification_sender.telegram_sender import escape_telegram_markdown_v1
        from src.services.position_tracker_service import get_position_tracker

        # Collect all US analysis results keyed by canonical symbol (preserving first/successful entry)
        result_by_sym: Dict[str, Any] = {}
        result_order: List[str] = []
        for r in (results or []):
            raw_code = getattr(r, "code", "")
            if get_market_for_stock(raw_code) != "us":
                continue
            sym = canonical_stock_code(raw_code)
            if not sym:
                continue
            if sym not in result_by_sym:
                result_by_sym[sym] = r
                result_order.append(sym)
            elif getattr(r, "success", False) and not getattr(result_by_sym[sym], "success", False):
                result_by_sym[sym] = r

        requested_us = [
            canonical_stock_code(c)
            for c in (requested_codes or [])
            if c and get_market_for_stock(c) == "us" and canonical_stock_code(c)
        ]

        # Skip US panel on pure CN/HK runs where no US stocks were requested or analyzed
        if not result_by_sym and not requested_us:
            return

        positions = get_position_tracker().list_positions()
        held_us_syms = [
            sym
            for sym, p in sorted(positions.items())
            if p and p.get("avg_cost") and get_market_for_stock(sym) == "us"
        ]

        # Build deterministic order: configured STOCK_LIST order (not random thread completion order!),
        # plus any analyzed US symbols and (on full runs) active US holdings monitored by IntradaySentinel.
        ordered_candidates = list(
            dict.fromkeys(
                requested_us
                + result_order
                + (held_us_syms if include_unlisted_holdings else [])
            )
        )
        if not ordered_candidates:
            return

        # Prioritize active holdings at the top, followed by flat watchlist stocks in STOCK_LIST order
        held_set = {
            sym for sym in ordered_candidates
            if positions.get(sym) and positions[sym].get("avg_cost")
        }
        ordered_syms = (
            [s for s in ordered_candidates if s in held_set]
            + [s for s in ordered_candidates if s not in held_set]
        )

        ok_count = sum(
            1 for s in ordered_syms
            if s in result_by_sym and getattr(result_by_sym[s], "success", False)
        )
        requested_us_set = set(requested_us)
        degraded_count = sum(
            1 for s in ordered_syms
            if (s in result_by_sym and not getattr(result_by_sym[s], "success", False))
            or (s not in result_by_sym and (s not in held_set or s in requested_us_set))
        )
        count_badge = (
            f"共 {len(ordered_syms)} 只｜AI完成 {ok_count} 只"
            if degraded_count > 0
            else f"共 {len(ordered_syms)} 只"
        )
        # 哨兵实际轮询的是"美股自选 + 美股持仓"（见 IntradaySentinelService.check_once）。
        # 只做了分析、既不在自选也没持仓的标的不会被盯盘，面板必须写明，不能笼统说"已就绪"。
        from src.core.signal_semantics import analysis_quality_issues

        polled_syms = {
            canonical_stock_code(c)
            for c in (getattr(config, "stock_list", None) or [])
            if c and get_market_for_stock(c) == "us"
        } | set(held_us_syms)
        polled_count = sum(1 for s in ordered_syms if s in polled_syms)
        if polled_count != len(ordered_syms):
            count_badge = f"{count_badge}｜盘中轮询 {polled_count} 只"
        sentinel_enabled = bool(getattr(config, "intraday_sentinel_enabled", False))

        keyboard: List[List[Dict[str, str]]] = [
            [
                {"text": "📊 当前持仓", "callback_data": "pos:list"},
                {"text": "🎯 盯盘点位", "callback_data": "pos:watch"},
                {"text": "📈 本周周报", "callback_data": "pos:weekly"},
            ]
        ]
        lines = [f"🎯 *今日美股盘中自动盯盘单已就绪（{count_badge}）*（点击按钮可随时同步你的成交记录）："]
        if not sentinel_enabled:
            lines.append("⚠️ 盘中哨兵未开启（INTRADAY_SENTINEL_ENABLED），以下点位不会被自动盯盘")
        stock_rows_added = 0

        for sym in ordered_syms:
            r = result_by_sym.get(sym)
            safe_sym = escape_telegram_markdown_v1(sym)
            price_val = float(getattr(r, "current_price", 0) or 0) if r is not None else 0.0
            pos = positions.get(sym)
            is_ok = bool(r is not None and getattr(r, "success", False))
            safe_advice = (
                escape_telegram_markdown_v1(getattr(r, "operation_advice", "") or "观望")
                if is_ok
                else ""
            )

            if pos and pos.get("avg_cost"):
                cost_val = float(pos["avg_cost"])
                if is_ok:
                    status_txt = safe_advice
                elif r is None and sym not in requested_us:
                    status_txt = "盘中持仓护航中"
                else:
                    status_txt = "⚠️ 本轮AI未完成（盘中按成本护航，可点重分析）"
                lines.append(f"• {safe_sym}（已持仓｜成本 *${cost_val:.2f}*）：{status_txt}")
                if stock_rows_added < _MAX_QUICK_PANEL_BUTTON_ROWS and ":" not in sym:
                    if price_val > 0:
                        half_cb = f"pos:half:{sym}:{price_val:.2f}"
                        clear_cb = f"pos:clear:{sym}"
                        if len(half_cb.encode("utf-8")) <= 64 and len(clear_cb.encode("utf-8")) <= 64:
                            keyboard.append([
                                {"text": f"🟠 {sym} 减半仓(${price_val:.2f})", "callback_data": half_cb},
                                {"text": f"🔴 {sym} 已清仓", "callback_data": clear_cb},
                            ])
                            stock_rows_added += 1
                    else:
                        ana_cb = f"pos:analyze:{sym}"
                        clear_cb = f"pos:clear:{sym}"
                        if len(ana_cb.encode("utf-8")) <= 64 and len(clear_cb.encode("utf-8")) <= 64:
                            keyboard.append([
                                {"text": f"🔍 重分析 {sym}", "callback_data": ana_cb},
                                {"text": f"🔴 {sym} 已清仓", "callback_data": clear_cb},
                            ])
                            stock_rows_added += 1
            else:
                status_txt = safe_advice if is_ok else "⚠️ 本轮AI未完成（盘中按规则盯盘，可点重分析）"
                if is_ok and analysis_quality_issues(r):
                    status_txt += "｜⚠️ 分析降级，未挂入场点位"
                if sym not in polled_syms:
                    status_txt += "｜⚠️ 不在自选，盘中不轮询"
                lines.append(f"• {safe_sym}（空仓观察）：{status_txt}")
                if stock_rows_added < _MAX_QUICK_PANEL_BUTTON_ROWS and ":" not in sym:
                    buy_cb = f"pos:askbuy:{sym}"
                    ana_cb = f"pos:analyze:{sym}"
                    if len(buy_cb.encode("utf-8")) <= 64 and len(ana_cb.encode("utf-8")) <= 64:
                        keyboard.append([
                            {"text": f"✏️ 记买入 {sym}", "callback_data": buy_cb},
                            {"text": f"🔍 重分析 {sym}", "callback_data": ana_cb},
                        ])
                        stock_rows_added += 1

        if len(ordered_syms) > _MAX_QUICK_PANEL_BUTTON_ROWS:
            lines.append(
                f"💡 快捷按钮仅展示前 {_MAX_QUICK_PANEL_BUTTON_ROWS} 只，其余标的可直接发 `买 代码 价格` 或 `分析 代码`"
            )
        if getattr(config, "backtest_enabled", False):
            lines.extend(_build_recent_backtest_panel_lines(escape_telegram_markdown_v1))
        notifier.send_telegram_with_keyboard("\n".join(lines), keyboard)
    except Exception as exc:
        logger.debug("[Main] 发送 Telegram 快捷交互面板跳过: %s", exc)


def _resolve_scheduled_stock_codes(stock_codes: Optional[List[str]]) -> Optional[List[str]]:
    """Scheduled runs should always read the latest persisted watchlist."""
    if stock_codes is not None:
        logger.warning(
            "定时模式下检测到 --stocks 参数；计划执行将忽略启动时股票快照，并在每次运行前重新读取最新的 STOCK_LIST。"
        )
    return None


def _reload_runtime_config() -> Config:
    """Reload config from the latest persisted `.env` values for scheduled runs."""
    _reload_env_file_values_preserving_overrides()
    Config.reset_instance()
    return get_config()


def _build_schedule_time_provider(default_schedule_time: str):
    """Read the latest schedule time directly from the active config file.

    Fallback order:
    1. Process-level env override (set before launch) → honour it.
    2. Persisted config file value (written by WebUI) → use it.
    3. Documented system default ``"18:00"`` → always fall back here so
       that clearing SCHEDULE_TIME in WebUI correctly resets the schedule.
    """
    from src.core.config_manager import ConfigManager

    _SYSTEM_DEFAULT_SCHEDULE_TIME = "18:00"
    manager = ConfigManager()

    def _provider() -> str:
        if "SCHEDULE_TIME" in _INITIAL_PROCESS_ENV:
            return os.getenv("SCHEDULE_TIME", default_schedule_time)

        config_map = manager.read_config_map()
        schedule_time = (config_map.get("SCHEDULE_TIME", "") or "").strip()
        if schedule_time:
            return schedule_time
        return _SYSTEM_DEFAULT_SCHEDULE_TIME

    return _provider


def _notify_schedule_failure(config: Config, exc: BaseException) -> None:
    """定时任务整体失败时推送一条告警；告警失败不影响主流程。"""
    try:
        from src.notification import NotificationService

        notifier = NotificationService()
        if not notifier.is_available():
            logger.warning("定时任务失败，但没有可用的通知渠道，跳过告警推送")
            return
        message = (
            "⚠️ 定时分析执行失败\n"
            f"时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"原因: {str(exc)[:500]}\n"
            "排查: docker compose logs --tail=100 analyzer"
        )
        if not notifier.send(message):
            logger.warning("定时任务失败告警发送失败")
    except Exception as notify_exc:
        logger.warning("发送定时任务失败告警时出错: %s", notify_exc)


def _resolve_web_server_mode(config: Config, args: argparse.Namespace) -> Tuple[bool, str]:
    """决定是否启动 Web 服务。

    返回 ``(是否启动, 原因)``，原因取值：
    - ``explicit``：命令行显式 ``--serve`` / ``--serve-only``
    - ``disabled``：``WEBUI_ENABLED`` 未开启
    - ``schedule``：定时任务模式（``--schedule`` 或 ``SCHEDULE_ENABLED=true``）
    - ``one_shot``：带 ``--stocks`` / ``--dry-run`` / ``--market-review`` / ``--backtest``
    - ``webui_enabled``：由 ``WEBUI_ENABLED=true`` 隐式开启

    后三种"忽略 WEBUI_ENABLED"的判断是为了避免在服务器分容器部署时，
    ``analyzer`` 容器或一次性命令被劫持成"只起 Web 服务、不跑分析"。
    """
    if getattr(args, "serve", False) or getattr(args, "serve_only", False):
        return True, "explicit"
    if not getattr(config, "webui_enabled", False):
        return False, "disabled"
    if getattr(args, "schedule", False) or getattr(config, "schedule_enabled", False):
        return False, "schedule"
    if (
        getattr(args, "stocks", None)
        or getattr(args, "dry_run", False)
        or getattr(args, "market_review", False)
        or getattr(args, "backtest", False)
    ):
        return False, "one_shot"
    return True, "webui_enabled"


def run_screener(config: Config, args: argparse.Namespace) -> Dict:
    """Run the hot-sector screener, persist the report and notify."""
    from src.services.stock_screener_service import get_stock_screener_service

    service = get_stock_screener_service()
    screen_result = service.screen(
        market="us",
        top_n=getattr(args, 'screen_top', 10),
        min_score=getattr(args, 'screen_min_score', 65.0),
        backtest=getattr(args, 'screen_backtest', False),
    )
    pool: Dict[str, Any] = {}
    pool_service = None
    try:
        from src.services.screener_pool_service import get_screener_pool_service

        pool_service = get_screener_pool_service()
        pool = pool_service.update(screen_result)
    except Exception as exc:
        logger.warning("候选池更新失败: %s", exc)

    # Post-selection watch: stop/target/earnings/new filings for open picks.
    monitor_alerts: List[Dict] = []
    try:
        from data_provider.fundamental_adapter import UsSecFundamentalAdapter
        from src.services.screener_learning_service import get_screener_learning_service
        from src.services.screener_monitor_service import ScreenerMonitorService

        monitor_result = ScreenerMonitorService(
            learning_service=get_screener_learning_service(),
            filing_provider=UsSecFundamentalAdapter(),
            notify=not getattr(args, 'no_notify', False),
        ).check()
        monitor_alerts = monitor_result.get("alerts") or []
    except Exception as exc:
        logger.warning("选股后监控失败: %s", exc)

    if pool_service is not None and monitor_alerts:
        try:
            pool = pool_service.apply_alerts(monitor_alerts)
        except Exception as exc:
            logger.debug("候选池应用告警失败: %s", exc)

    report = service.render_markdown(
        screen_result,
        top_n=getattr(args, 'screen_top', 10),
    )
    if pool_service is not None:
        try:
            pool_markdown = pool_service.render_markdown(pool)
            if pool_markdown:
                report = f"{report}\n\n{pool_markdown}\n"
        except Exception as exc:
            logger.debug("候选池渲染失败: %s", exc)

    print(report)
    logger.info("选股结果:\n%s", report)

    try:
        from src.notification import NotificationService

        saved_path = NotificationService().save_report_to_file(
            report,
            filename=f"screener_{datetime.now().strftime('%Y%m%d')}.md",
        )
        logger.info("选股报告已保存: %s", saved_path)
    except Exception as exc:
        logger.warning("选股报告保存失败: %s", exc)

    try:
        latest_path = Path("data") / "screener_latest.json"
        latest_path.parent.mkdir(parents=True, exist_ok=True)
        latest_path.write_text(
            json.dumps(
                {
                    "screen_date": datetime.now().date().isoformat(),
                    "generated_at": datetime.now().isoformat(timespec="seconds"),
                    "result": screen_result,
                    "markdown": report,
                    "pool": pool,
                },
                ensure_ascii=False,
                default=str,
            ),
            encoding="utf-8",
        )
    except Exception as exc:
        logger.debug("选股结果 JSON 保存失败: %s", exc)

    if not getattr(args, 'no_notify', False) and screen_result.get("status") == "ok":
        pool_notice = ""
        if pool_service is not None:
            try:
                pool_notice = pool_service.build_notification(pool)
            except Exception as exc:
                logger.debug("股池通知生成失败: %s", exc)
        if pool_notice:
            try:
                from src.notification import NotificationService

                NotificationService().send(pool_notice)
            except Exception as exc:
                logger.warning("股池通知推送失败: %s", exc)
        else:
            logger.info("没有新晋级的持续候选，跳过选股推送")

    return screen_result


# Upper bound on promoted names analysed per screener run: keeps LLM quota
# use predictable even if many names promote on the same day.
MAX_PROMOTED_ANALYSIS = 5


def select_promoted_for_analysis(pool: Dict[str, Any], limit: int = MAX_PROMOTED_ANALYSIS) -> List[str]:
    """Symbols that promoted to ready/trigger today, trigger first."""
    promoted = [
        item
        for item in (pool.get("items") or {}).values()
        if item.get("promoted_today") and item.get("stage") in ("ready", "trigger")
    ]
    promoted.sort(
        key=lambda item: (1 if item.get("stage") == "trigger" else 0, float(item.get("last_score") or 0)),
        reverse=True,
    )
    return [str(item.get("symbol")) for item in promoted[: max(0, int(limit))] if item.get("symbol")]


def analyze_promoted_pool(config: Config, args: argparse.Namespace) -> List[str]:
    """Run the full LLM analysis on today's newly promoted pool names."""
    try:
        from src.services.screener_pool_service import get_screener_pool_service

        codes = select_promoted_for_analysis(get_screener_pool_service().load())
    except Exception as exc:
        logger.warning("[选股] 读取股池失败，跳过晋级标的分析: %s", exc)
        return []
    if not codes:
        logger.info("[选股] 今日没有新晋级标的，跳过深度分析")
        return []
    logger.info("[选股] 对今日新晋级标的做深度分析: %s", codes)
    # Stock analysis only: the market review belongs to the analyzer run.
    analysis_args = argparse.Namespace(**vars(args))
    analysis_args.no_market_review = True
    run_full_analysis(config, analysis_args, codes)
    return codes


def run_screener_schedule(config: Config, args: argparse.Namespace) -> int:
    """Independent daily screener loop (own container / state file)."""
    from src.scheduler import run_with_schedule

    def task() -> None:
        runtime_config = _reload_runtime_config()
        if not getattr(args, 'force_run', False):
            try:
                from src.core.trading_calendar import get_market_today, is_market_open

                us_today = get_market_today("us")
                if not is_market_open("us", us_today):
                    logger.info("[选股] 美股 %s 休市（周末/节假日），跳过本次选股", us_today)
                    return
            except Exception as exc:
                logger.debug("[选股] 交易日检查失败，按原计划执行: %s", exc)
        run_screener(runtime_config, args)
        if getattr(runtime_config, 'screener_analyze_promoted', False):
            analyze_promoted_pool(runtime_config, args)

    logger.info(
        "模式: 选股定时任务，每天 %s（容器时区）执行",
        getattr(config, 'screener_schedule_time', '08:30'),
    )
    run_with_schedule(
        task,
        schedule_time=getattr(config, 'screener_schedule_time', '08:30'),
        run_immediately=getattr(config, 'screener_run_immediately', False),
    )
    return 0


def main() -> int:
    """
    主入口函数

    Returns:
        退出码（0 表示成功）
    """
    # 解析命令行参数
    args = parse_arguments()

    # 在配置加载前先初始化 bootstrap 日志，确保早期失败也能落盘
    try:
        _setup_bootstrap_logging(debug=args.debug)
    except Exception as exc:
        logging.basicConfig(
            level=logging.DEBUG if getattr(args, "debug", False) else logging.INFO,
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            stream=sys.stderr,
        )
        # 兜底路径也不能漏密钥：统一换成带脱敏的 Formatter
        for handler in logging.getLogger().handlers:
            handler.setFormatter(RelativePathFormatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        logger.warning("Bootstrap 日志初始化失败，已回退到 stderr: %s", exc)

    # 加载配置（在 bootstrap logging 之后执行，确保异常有日志）
    try:
        config = get_config()
    except Exception as exc:
        logger.exception("加载配置失败: %s", exc)
        return 1

    # 配置日志（输出到控制台和文件）
    try:
        log_prefix = "screener" if (getattr(args, 'screen', False) or getattr(args, 'screen_schedule', False)) else "stock_analysis"
        setup_logging(log_prefix=log_prefix, debug=args.debug, log_dir=config.log_dir)
    except Exception as exc:
        logger.exception("切换到配置日志目录失败: %s", exc)
        return 1

    logger.info("=" * 60)
    logger.info("股票自选股智能分析系统 启动")
    logger.info(f"运行时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    logger.info("=" * 60)

    # 解析股票列表（统一为大写 Issue #355）
    stock_codes = None
    if args.stocks:
        import re as _re
        stock_codes = [canonical_stock_code(c) for c in _re.split(r'[,，]', args.stocks) if (c or "").strip()]
        logger.info(f"使用命令行指定的股票列表: {stock_codes}")

    # 验证配置
    warnings = _iter_effective_config_warnings(config, stock_codes)
    for warning in warnings:
        logger.warning(warning)

    # === 处理 --webui / --webui-only 参数，映射到 --serve / --serve-only ===
    if args.webui:
        args.serve = True
    if args.webui_only:
        args.serve_only = True

    # 显式给了一次性执行参数（--stocks / --dry-run / --market-review / --backtest）
    one_shot_requested = bool(
        getattr(args, "stocks", None)
        or getattr(args, "dry_run", False)
        or getattr(args, "market_review", False)
        or getattr(args, "backtest", False)
        or getattr(args, "screen", False)
        or getattr(args, "screen_schedule", False)
    )

    # 兼容旧版 WEBUI_ENABLED 环境变量：
    # - 定时任务容器（--schedule）不需要再起一份 Web 服务
    # - 带一次性参数的命令也不该被劫持成"只起服务不分析"
    serve_enabled, serve_reason = _resolve_web_server_mode(config, args)
    if serve_reason == "schedule":
        logger.info("定时任务模式：忽略 WEBUI_ENABLED=true，不启动 Web 服务（Web 由 server 容器负责）")
    elif serve_reason == "one_shot":
        logger.info("一次性执行参数：忽略 WEBUI_ENABLED=true，不启动 Web 服务（需要时显式加 --serve）")
    elif serve_reason == "webui_enabled":
        args.serve = True

    # === 启动 Web 服务 (如果启用) ===
    start_serve = (args.serve or args.serve_only) and os.getenv("GITHUB_ACTIONS") != "true"

    # 兼容旧版 WEBUI_HOST/WEBUI_PORT：如果用户未通过 --host/--port 指定，则使用旧变量
    if start_serve:
        if args.host == '0.0.0.0' and os.getenv('WEBUI_HOST'):
            args.host = os.getenv('WEBUI_HOST')
        if args.port == 8000 and os.getenv('WEBUI_PORT'):
            args.port = int(os.getenv('WEBUI_PORT'))

    bot_clients_started = False
    if start_serve:
        if not prepare_webui_frontend_assets():
            logger.warning("前端静态资源未就绪，继续启动 FastAPI 服务（Web 页面可能不可用）")
        try:
            start_api_server(host=args.host, port=args.port, config=config)
            bot_clients_started = True
        except Exception as e:
            logger.error(f"启动 FastAPI 服务失败: {e}")

    if bot_clients_started:
        start_bot_stream_clients(config)

    # === 仅 Web 服务模式：不自动执行分析 ===
    if args.serve_only:
        logger.info("模式: 仅 Web 服务")
        logger.info(f"Web 服务运行中: http://{args.host}:{args.port}")
        logger.info("通过 /api/v1/analysis/analyze 接口触发分析")
        logger.info(f"API 文档: http://{args.host}:{args.port}/docs")
        logger.info("按 Ctrl+C 退出...")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            logger.info("\n用户中断，程序退出")
        return 0

    try:
        # 模式 -1: 热门板块选股
        if getattr(args, 'screen', False):
            logger.info("模式: 热门板块选股")
            screen_result = run_screener(config, args)

            if getattr(args, 'analyze_pool', False):
                from src.services.screener_pool_service import get_screener_pool_service

                pool = get_screener_pool_service().load()
                pool_codes = [
                    item.get("symbol")
                    for item in (pool.get("items") or {}).values()
                    if item.get("stage") in ("watching", "ready", "trigger")
                ]
                if not pool_codes:
                    logger.warning("股池没有可分析标的，跳过分析")
                    return 0
                logger.info("股池分析: %s", pool_codes)
                run_full_analysis(config, args, pool_codes)
                return 0

            if not getattr(args, 'screen_analyze', False):
                return 0

            picks = [
                str(item.get("symbol"))
                for item in (screen_result.get("picks") or [])
                if item.get("symbol")
            ]
            if not picks:
                logger.warning("选股没有可用标的，跳过分析")
                return 0
            logger.info("选股完成，继续分析: %s", picks)
            run_full_analysis(config, args, picks)
            return 0

        # 模式 -1b: 选股独立定时任务
        if getattr(args, 'screen_schedule', False):
            return run_screener_schedule(config, args)

        # 模式0: 回测
        if getattr(args, 'backtest', False):
            logger.info("模式: 回测")
            from src.services.backtest_service import BacktestService

            service = BacktestService()
            stats = service.run_backtest(
                code=getattr(args, 'backtest_code', None),
                force=getattr(args, 'backtest_force', False),
                eval_window_days=getattr(args, 'backtest_days', None),
            )
            logger.info(
                f"回测完成: processed={stats.get('processed')} saved={stats.get('saved')} "
                f"completed={stats.get('completed')} insufficient={stats.get('insufficient')} errors={stats.get('errors')}"
            )
            return 0

        # 模式1: 仅大盘复盘
        if args.market_review:
            from src.analyzer import GeminiAnalyzer
            from src.core.market_review import run_market_review
            from src.notification import NotificationService
            from src.search_service import SearchService

            # Issue #373: Trading day check for market-review-only mode.
            # Do NOT use _compute_trading_day_filter here: that helper checks
            # config.market_review_enabled, which would wrongly block an
            # explicit --market-review invocation when the flag is disabled.
            effective_region = None
            if not getattr(args, 'force_run', False) and getattr(config, 'trading_day_check_enabled', True):
                from src.core.trading_calendar import get_open_markets_today, compute_effective_region as _compute_region
                open_markets = get_open_markets_today()
                effective_region = _compute_region(
                    getattr(config, 'market_review_region', 'cn') or 'cn', open_markets
                )
                if effective_region == '':
                    logger.info("今日大盘复盘相关市场均为非交易日，跳过执行。可使用 --force-run 强制执行。")
                    return 0

            logger.info("模式: 仅大盘复盘")
            notifier = NotificationService()

            # 初始化搜索服务和分析器（如果有配置）
            search_service = None
            analyzer = None

            if config.has_search_capability_enabled():
                search_service = SearchService(
                    bocha_keys=config.bocha_api_keys,
                    tavily_keys=config.tavily_api_keys,
                    anspire_keys=config.anspire_api_keys,
                    brave_keys=config.brave_api_keys,
                    serpapi_keys=config.serpapi_keys,
                    minimax_keys=config.minimax_api_keys,
                    xai_keys=config.xai_api_keys,
                    xai_search_model=config.xai_search_model,
                    searxng_base_urls=config.searxng_base_urls,
                    searxng_public_instances_enabled=config.searxng_public_instances_enabled,
                    finnhub_keys=getattr(config, "finnhub_api_keys", None) or None,
                    news_max_age_days=config.news_max_age_days,
                    news_strategy_profile=getattr(config, "news_strategy_profile", "short"),
                )

            if config.gemini_api_key or config.openai_api_key:
                analyzer = GeminiAnalyzer(api_key=config.gemini_api_key)
                if not analyzer.is_available():
                    logger.warning("AI 分析器初始化后不可用，请检查 API Key 配置")
                    analyzer = None
            else:
                logger.warning("未检测到 API Key (Gemini/OpenAI)，将仅使用模板生成报告")

            run_market_review(
                notifier=notifier,
                analyzer=analyzer,
                search_service=search_service,
                send_notification=not args.no_notify,
                override_region=effective_region,
            )
            return 0

        # 模式2: 定时任务模式
        if args.schedule or config.schedule_enabled:
            logger.info("模式: 定时任务")
            logger.info(f"每日执行时间: {config.schedule_time}")

            # Determine whether to run immediately:
            # Command line arg --no-run-immediately overrides config if present.
            # Otherwise use config (defaults to True).
            should_run_immediately = config.schedule_run_immediately
            if getattr(args, 'no_run_immediately', False):
                should_run_immediately = False

            logger.info(f"启动时立即执行: {should_run_immediately}")

            from src.scheduler import run_with_schedule
            scheduled_stock_codes = _resolve_scheduled_stock_codes(stock_codes)
            schedule_time_provider = _build_schedule_time_provider(config.schedule_time)

            def scheduled_task():
                runtime_config = _reload_runtime_config()
                try:
                    run_full_analysis(runtime_config, args, scheduled_stock_codes)
                except Exception as exc:
                    logger.exception("定时分析执行失败: %s", exc)
                    _notify_schedule_failure(runtime_config, exc)
                    raise

            background_tasks = []
            # 定时任务容器（stock-analyzer）默认也启动 Telegram 双向监听，接收买卖记账与即时诊股指令
            try:
                from bot.platforms.telegram_poller import start_telegram_poller_if_enabled

                start_telegram_poller_if_enabled(config)
            except Exception as exc:
                logger.debug("[Main] Schedule mode Telegram poller skipped: %s", exc)

            if getattr(config, 'intraday_sentinel_enabled', False) or getattr(config, 'weekly_review_enabled', False):
                from src.services.intraday_sentinel_service import get_intraday_sentinel

                sentinel = get_intraday_sentinel()
                sentinel_interval = max(1, int(getattr(config, 'intraday_sentinel_interval_minutes', 5) or 5))

                def intraday_sentinel_task():
                    live_cfg = get_config()
                    if hasattr(live_cfg, "refresh_runtime_settings") and type(live_cfg).__name__ == "Config":
                        live_cfg.refresh_runtime_settings()
                    if getattr(live_cfg, 'intraday_sentinel_enabled', False):
                        events = sentinel.check_once()
                        if events:
                            logger.info("[IntradaySentinel] 本轮触发 %d 条盘中买卖/异动提醒", len(events))
                    if getattr(live_cfg, 'weekly_review_enabled', True):
                        try:
                            from src.services.weekly_review_service import get_weekly_review_service

                            get_weekly_review_service().run_scheduled_check()
                        except Exception as exc:
                            logger.debug("[WeeklyReview] 定时检查跳过: %s", exc)

                background_tasks.append({
                    "task": intraday_sentinel_task,
                    "interval_seconds": sentinel_interval * 60,
                    "run_immediately": False,
                    "name": "us_intraday_sentinel",
                })

            if getattr(config, 'agent_event_monitor_enabled', False):
                from src.agent.events import build_event_monitor_from_config, run_event_monitor_once

                monitor = build_event_monitor_from_config(config)
                if monitor is not None:
                    interval_minutes = max(1, getattr(config, 'agent_event_monitor_interval_minutes', 5))

                    def event_monitor_task():
                        triggered = run_event_monitor_once(monitor)
                        if triggered:
                            logger.info("[EventMonitor] 本轮触发 %d 条提醒", len(triggered))

                    background_tasks.append({
                        "task": event_monitor_task,
                        "interval_seconds": interval_minutes * 60,
                        "run_immediately": True,
                        "name": "agent_event_monitor",
                    })
                else:
                    logger.info("EventMonitor 已启用，但未加载到有效规则，跳过后台提醒任务")

            run_with_schedule(
                task=scheduled_task,
                schedule_time=config.schedule_time,
                run_immediately=should_run_immediately,
                background_tasks=background_tasks,
                schedule_time_provider=schedule_time_provider,
            )
            return 0

        # 模式3: 正常单次运行
        # 判断口径：
        # - 显式给了一次性参数（--stocks 等）时必须执行，不受 RUN_IMMEDIATELY 影响；
        # - 没起 Web 服务时，这个进程除了分析没有别的职责，RUN_IMMEDIATELY=false
        #   不应该让它空转退出（服务器 analyzer 容器里裸跑 `main.py` 就是这种情况）；
        # - 只有"起 Web 且常驻"时，RUN_IMMEDIATELY=false 才用来跳过启动即分析。
        if config.run_immediately or one_shot_requested or not start_serve:
            run_full_analysis(config, args, stock_codes)
        else:
            logger.info("配置为不立即运行分析 (RUN_IMMEDIATELY=false)")

        logger.info("\n程序执行完成")

        # 如果启用了服务且是非定时任务模式，保持程序运行
        keep_running = start_serve and not (args.schedule or config.schedule_enabled)
        if keep_running:
            logger.info("API 服务运行中 (按 Ctrl+C 退出)...")
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                pass

        return 0

    except KeyboardInterrupt:
        logger.info("\n用户中断，程序退出")
        return 130

    except Exception as e:
        logger.exception(f"程序执行失败: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())