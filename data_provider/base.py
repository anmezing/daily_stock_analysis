# -*- coding: utf-8 -*-
"""
===================================
数据源基类与管理器
===================================

设计模式：策略模式 (Strategy Pattern)
- BaseFetcher: 抽象基类，定义统一接口
- DataFetcherManager: 策略管理器，实现自动切换

防封禁策略：
1. 每个 Fetcher 内置流控逻辑
2. 失败自动切换到下一个数据源
3. 指数退避重试机制
"""

import logging
import random
import re
import time
from threading import BoundedSemaphore, RLock, Thread
from abc import ABC, abstractmethod
from datetime import datetime
from typing import Callable, Optional, List, Tuple, Dict, Any

import pandas as pd
import numpy as np
from src.data.stock_mapping import STOCK_NAME_MAP, is_meaningful_stock_name
from src.utils.log_redact import redact_secrets
from .fundamental_adapter import (
    AkshareFundamentalAdapter,
    HkYfinanceFundamentalAdapter,
    UsSecFundamentalAdapter,
    UsYfinanceFundamentalAdapter,
    merge_fundamental_bundles,
)

# 配置日志
logger = logging.getLogger(__name__)


# === 标准化列名定义 ===
STANDARD_COLUMNS = ['date', 'open', 'high', 'low', 'close', 'volume', 'amount', 'pct_chg']


def _redact_url_secrets(text: str) -> str:
    """把 URL / 消息里的密钥替换成 ***（统一实现见 src.utils.log_redact）。"""
    return redact_secrets(text)


def unwrap_exception(exc: Exception) -> Exception:
    """
    Follow chained exceptions and return the deepest non-cyclic cause.
    """
    current = exc
    visited = set()

    while current is not None and id(current) not in visited:
        visited.add(id(current))
        next_exc = current.__cause__ or current.__context__
        if next_exc is None:
            break
        current = next_exc

    return current


def summarize_exception(exc: Exception) -> Tuple[str, str]:
    """
    Build a stable summary for logs while preserving the application-layer message.

    第三方库的 HTTP 异常会把完整请求 URL（含 apikey/token 查询参数）带进消息，
    直接写日志等于把密钥落盘。这里统一打码并截断，日志里只留可操作的信息。
    """
    root = unwrap_exception(exc)
    error_type = type(root).__name__
    message = str(exc).strip() or str(root).strip() or error_type
    message = _redact_url_secrets(" ".join(message.split()))
    if len(message) > 240:
        message = message[:240] + "..."
    return error_type, message


def normalize_stock_code(stock_code: str) -> str:
    """
    Normalize stock code by stripping exchange prefixes/suffixes.

    Accepted formats and their normalized results:
    - '600519'      -> '600519'   (already clean)
    - 'SH600519'    -> '600519'   (strip SH prefix)
    - 'SZ000001'    -> '000001'   (strip SZ prefix)
    - 'BJ920748'    -> '920748'   (strip BJ prefix, BSE)
    - 'sh600519'    -> '600519'   (case-insensitive)
    - '600519.SH'   -> '600519'   (strip .SH suffix)
    - '000001.SZ'   -> '000001'   (strip .SZ suffix)
    - '920748.BJ'   -> '920748'   (strip .BJ suffix, BSE)
    - 'HK00700'     -> 'HK00700'  (keep HK prefix for HK stocks)
    - '1810.HK'     -> 'HK01810'  (normalize HK suffix to canonical prefix form)
    - 'AAPL'        -> 'AAPL'     (keep US stock ticker as-is)

    This function is applied at the DataProviderManager layer so that
    all individual fetchers receive a clean 6-digit code (for A-shares/ETFs).
    """
    code = stock_code.strip()
    upper = code.upper()

    # Normalize HK prefix to a canonical 5-digit form (e.g. hk1810 -> HK01810)
    if upper.startswith('HK') and not upper.startswith('HK.'):
        candidate = upper[2:]
        if candidate.isdigit() and 1 <= len(candidate) <= 5:
            return f"HK{candidate.zfill(5)}"

    # Strip SH/SZ prefix (e.g. SH600519 -> 600519)
    if upper.startswith(('SH', 'SZ')) and not upper.startswith('SH.') and not upper.startswith('SZ.'):
        candidate = code[2:]
        # Only strip if the remainder looks like a valid numeric code
        if candidate.isdigit() and len(candidate) in (5, 6):
            return candidate

    # Strip BJ prefix (e.g. BJ920748 -> 920748)
    if upper.startswith('BJ') and not upper.startswith('BJ.'):
        candidate = code[2:]
        if candidate.isdigit() and len(candidate) == 6:
            return candidate

    # Strip .SH/.SZ/.BJ suffix (e.g. 600519.SH -> 600519, 920748.BJ -> 920748)
    if '.' in code:
        base, suffix = code.rsplit('.', 1)
        if suffix.upper() == 'HK' and base.isdigit() and 1 <= len(base) <= 5:
            return f"HK{base.zfill(5)}"
        if suffix.upper() in ('SH', 'SZ', 'SS', 'BJ') and base.isdigit():
            return base

    return code


ETF_PREFIXES = ("51", "52", "56", "58", "15", "16", "18")


def _is_us_market(code: str) -> bool:
    """判断是否为美股/美股指数代码（不含中文前后缀）。"""
    from .us_index_mapping import is_us_stock_code, is_us_index_code

    normalized = (code or "").strip().upper()
    return is_us_index_code(normalized) or is_us_stock_code(normalized)


def _is_hk_market(code: str) -> bool:
    """
    判定是否为港股代码。

    支持 `HK00700` 及纯 5 位数字形式（A 股 ETF/股票常见为 6 位）。
    """
    normalized = (code or "").strip().upper()
    if normalized.endswith(".HK"):
        base = normalized[:-3]
        return base.isdigit() and 1 <= len(base) <= 5
    if normalized.startswith("HK"):
        digits = normalized[2:]
        return digits.isdigit() and 1 <= len(digits) <= 5
    if normalized.isdigit() and 1 <= len(normalized) <= 5:
        return True
    return False


def _is_etf_code(code: str) -> bool:
    """判定 A 股 ETF 基金代码（保守规则）。"""
    normalized = normalize_stock_code(code)
    return (
        normalized.isdigit()
        and len(normalized) == 6
        and normalized.startswith(ETF_PREFIXES)
    )


def _market_tag(code: str) -> str:
    """返回市场标签: cn/us/hk."""
    if _is_us_market(code):
        return "us"
    if _is_hk_market(code):
        return "hk"
    return "cn"


# 日线最新一根距请求截止日超过该天数，视为陈旧（覆盖长周末与常见休市）
_DAILY_STALE_CALENDAR_DAYS = 7


def _daily_frame_issue(df: pd.DataFrame, end_date: Optional[str] = None) -> Optional[str]:
    """Return why a non-empty daily frame should not be trusted as-is, else None.

    Checks whole rows by date: required OHLC columns, a usable latest close,
    and whether the newest bar is stale relative to the requested end date.
    """
    required = ("date", "open", "high", "low", "close")
    missing = [column for column in required if column not in df.columns]
    if missing:
        return f"缺少列 {','.join(missing)}"
    try:
        dates = pd.to_datetime(df["date"], errors="coerce")
    except Exception:
        return "日期列无法解析"
    if dates.isna().all():
        return "日期列无法解析"
    # 列名存在但值全空（如 open 全为 NaN）同样不可用：回测入场、跳空判断都依赖开盘价
    empty = [
        column for column in ("open", "high", "low", "close")
        if pd.to_numeric(df[column], errors="coerce").dropna().le(0).all()
    ]
    if empty:
        return f"{','.join(empty)} 无有效值"
    latest_pos = dates.idxmax()
    for column in ("open", "high", "low", "close"):
        value = pd.to_numeric(pd.Series([df.loc[latest_pos, column]]), errors="coerce").iloc[0]
        if pd.isna(value) or float(value) <= 0:
            return f"最新一根缺 {column}"
    latest_day = dates.max().date()
    reference = datetime.now().date()
    if end_date:
        try:
            reference = min(reference, pd.to_datetime(end_date).date())
        except Exception:
            pass
    lag = (reference - latest_day).days
    if lag > _DAILY_STALE_CALENDAR_DAYS:
        return f"最新一根为 {latest_day.isoformat()}，落后 {lag} 天"
    return None


def _pick_least_degraded(candidates: List[Tuple[pd.DataFrame, str, str]]) -> Tuple[pd.DataFrame, str, str]:
    """Among degraded frames prefer the most recent latest bar, then the fewest missing OHLC values."""
    def _rank(item: Tuple[pd.DataFrame, str, str]) -> Tuple[Any, int]:
        df = item[0]
        try:
            latest = pd.to_datetime(df["date"], errors="coerce").max()
        except Exception:
            latest = pd.NaT
        latest_key = latest if not pd.isna(latest) else pd.Timestamp.min
        columns = [column for column in ("open", "high", "low", "close") if column in df.columns]
        missing_values = int(df[columns].isna().sum().sum()) + 10_000 * (4 - len(columns))
        return latest_key, -missing_values

    return max(candidates, key=_rank)


def is_bse_code(code: str) -> bool:
    """
    Check if the code is a Beijing Stock Exchange (BSE) A-share code.

    BSE rules:
    - Old format (pre-2024): 8xxxxx (e.g. 838163), 4xxxxx (e.g. 430047)
    - New format (2024+, post full migration Oct 2025): 920xxx+
    Note: 900xxx are Shanghai B-shares, NOT BSE — must return False.
    """
    c = (code or "").strip().split(".")[0]
    if len(c) != 6 or not c.isdigit():
        return False
    return c.startswith(("8", "4")) or c.startswith("92")

def is_st_stock(name: str) -> bool:
    """
    Check if the stock is an ST or *ST stock based on its name.

    ST stocks have special trading rules and typically a ±5% limit.
    """
    n = (name or "").upper()
    return 'ST' in n

def is_kc_cy_stock(code: str) -> bool:
    """
    Check if the stock is a STAR Market (科创板) or ChiNext (创业板) stock based on its code.

    - STAR Market: Codes starting with 688
    - ChiNext: Codes starting with 300
    Both have a ±20% limit.
    """
    c = (code or "").strip().split(".")[0]
    return c.startswith("688") or c.startswith("30")


_EXCHANGE_PREFIX_RE = re.compile(r'^(?:NASDAQ|NYSE|AMEX|ARCA|BATS|OTC):', re.IGNORECASE)
_US_CLASS_HYPHEN_RE = re.compile(r'^([A-Z]{1,5})-([A-Z])$')


def canonical_stock_code(code: str) -> str:
    """
    Return the canonical (uppercase) form of a stock code.

    This is a display/storage layer concern, distinct from normalize_stock_code
    which strips exchange prefixes. Apply at system input boundaries to ensure
    consistent case across BOT, WEB UI, API, and CLI paths (Issue #355).

    Examples:
        'aapl'        -> 'AAPL'
        'AAPL'        -> 'AAPL'
        'NASDAQ:NVDA' -> 'NVDA'
        'brk-b'       -> 'BRK.B'
        '600519'      -> '600519'  (digits are unchanged)
        'hk00700'     -> 'HK00700'
    """
    cleaned = (code or "").strip().upper()
    if not cleaned:
        return ""
    cleaned = _EXCHANGE_PREFIX_RE.sub("", cleaned).strip()
    m_class = _US_CLASS_HYPHEN_RE.match(cleaned)
    if m_class:
        return f"{m_class.group(1)}.{m_class.group(2)}"
    return cleaned


class DataFetchError(Exception):
    """数据获取异常基类"""
    pass


class RateLimitError(DataFetchError):
    """API 速率限制异常"""
    pass


class DataSourceUnavailableError(DataFetchError):
    """数据源不可用异常（未配置 Key、限流冷却、套餐不含该接口等）。

    这类失败是可预期的：链路本该直接换下一个源，用 ERROR 级日志会让人误以为
    程序出了故障，所以统一标记为 ``expected_skip``，由调用方降级记录。
    """

    expected_skip = True


class BaseFetcher(ABC):
    """
    数据源抽象基类
    
    职责：
    1. 定义统一的数据获取接口
    2. 提供数据标准化方法
    3. 实现通用的技术指标计算
    
    子类实现：
    - _fetch_raw_data(): 从具体数据源获取原始数据
    - _normalize_data(): 将原始数据转换为标准格式
    """
    
    name: str = "BaseFetcher"
    priority: int = 99  # 优先级数字越小越优先

    def is_temporarily_unavailable(self) -> bool:
        """数据源当前整体不可用（如限流冷却）。

        返回 True 时链路组装阶段就会跳过它，避免每只股票都产生一条"跳过"日志。
        """
        return False

    def is_daily_unavailable(self) -> bool:
        """仅日线接口不可用（如 403 付费专属），实时行情仍可参与。"""
        return self.is_temporarily_unavailable()
    
    @abstractmethod
    def _fetch_raw_data(self, stock_code: str, start_date: str, end_date: str) -> pd.DataFrame:
        """
        从数据源获取原始数据（子类必须实现）
        
        Args:
            stock_code: 股票代码，如 '600519', '000001'
            start_date: 开始日期，格式 'YYYY-MM-DD'
            end_date: 结束日期，格式 'YYYY-MM-DD'
            
        Returns:
            原始数据 DataFrame（列名因数据源而异）
        """
        pass
    
    @abstractmethod
    def _normalize_data(self, df: pd.DataFrame, stock_code: str) -> pd.DataFrame:
        """
        标准化数据列名（子类必须实现）

        将不同数据源的列名统一为：
        ['date', 'open', 'high', 'low', 'close', 'volume', 'amount', 'pct_chg']
        """
        pass

    def get_main_indices(self, region: str = "cn") -> Optional[List[Dict[str, Any]]]:
        """
        获取主要指数实时行情

        Args:
            region: 市场区域，cn=A股 us=美股

        Returns:
            List[Dict]: 指数列表，每个元素为字典，包含:
                - code: 指数代码
                - name: 指数名称
                - current: 当前点位
                - change: 涨跌点数
                - change_pct: 涨跌幅(%)
                - volume: 成交量
                - amount: 成交额
        """
        return None

    def get_market_stats(self) -> Optional[Dict[str, Any]]:
        """
        获取市场涨跌统计

        Returns:
            Dict: 包含:
                - up_count: 上涨家数
                - down_count: 下跌家数
                - flat_count: 平盘家数
                - limit_up_count: 涨停家数
                - limit_down_count: 跌停家数
                - total_amount: 两市成交额
        """
        return None

    def get_macro_snapshot(self, region: str = "us") -> Optional[Dict[str, Dict[str, Any]]]:
        """获取宏观/资金快照。"""
        return None

    def get_sector_rankings(self, n: int = 5) -> Optional[Tuple[List[Dict], List[Dict]]]:
        """
        获取板块涨跌榜

        Args:
            n: 返回前n个

        Returns:
            Tuple: (领涨板块列表, 领跌板块列表)
        """
        return None

    def get_daily_data(
        self,
        stock_code: str, 
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        days: int = 30
    ) -> pd.DataFrame:
        """
        获取日线数据（统一入口）
        
        流程：
        1. 计算日期范围
        2. 调用子类获取原始数据
        3. 标准化列名
        4. 计算技术指标
        
        Args:
            stock_code: 股票代码
            start_date: 开始日期（可选）
            end_date: 结束日期（可选，默认今天）
            days: 获取天数（当 start_date 未指定时使用）
            
        Returns:
            标准化的 DataFrame，包含技术指标
        """
        # 计算日期范围
        if end_date is None:
            end_date = datetime.now().strftime('%Y-%m-%d')
        
        if start_date is None:
            # 默认获取最近 30 个交易日（按日历日估算，多取一些）
            from datetime import timedelta
            start_dt = datetime.strptime(end_date, '%Y-%m-%d') - timedelta(days=days * 2)
            start_date = start_dt.strftime('%Y-%m-%d')

        request_start = time.time()
        logger.info(f"[{self.name}] 开始获取 {stock_code} 日线数据: 范围={start_date} ~ {end_date}")
        
        try:
            # Step 1: 获取原始数据
            raw_df = self._fetch_raw_data(stock_code, start_date, end_date)
            
            if raw_df is None or raw_df.empty:
                raise DataFetchError(f"[{self.name}] 未获取到 {stock_code} 的数据")
            
            # Step 2: 标准化列名
            df = self._normalize_data(raw_df, stock_code)
            
            # Step 3: 数据清洗
            df = self._clean_data(df)
            
            # Step 4: 计算技术指标
            df = self._calculate_indicators(df)

            elapsed = time.time() - request_start
            logger.info(
                f"[{self.name}] {stock_code} 获取成功: 范围={start_date} ~ {end_date}, "
                f"rows={len(df)}, elapsed={elapsed:.2f}s"
            )
            return df
            
        except Exception as e:
            elapsed = time.time() - request_start
            error_type, error_reason = summarize_exception(e)
            expected_skip = bool(getattr(e, "expected_skip", False))
            log = logger.info if expected_skip else logger.error
            log(
                f"[{self.name}] {stock_code} 获取失败: 范围={start_date} ~ {end_date}, "
                f"error_type={error_type}, elapsed={elapsed:.2f}s, reason={error_reason}"
            )
            wrapped = DataFetchError(f"[{self.name}] {stock_code}: {error_reason}")
            # 保留"可预期跳过"标记，链路层据此降级日志，不把它当故障
            wrapped.expected_skip = expected_skip
            raise wrapped from e
    
    def _clean_data(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        数据清洗
        
        处理：
        1. 确保日期列格式正确
        2. 数值类型转换
        3. 去除空值行
        4. 按日期排序
        """
        df = df.copy()
        
        # 确保日期列为 datetime 类型
        if 'date' in df.columns:
            df['date'] = pd.to_datetime(df['date'])
        
        # 数值列类型转换
        numeric_cols = ['open', 'high', 'low', 'close', 'volume', 'amount', 'pct_chg']
        for col in numeric_cols:
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors='coerce')
        
        # 去除关键列为空的行
        df = df.dropna(subset=['close', 'volume'])
        
        # 按日期升序排序
        df = df.sort_values('date', ascending=True).reset_index(drop=True)
        
        return df
    
    def _calculate_indicators(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        计算技术指标
        
        计算指标：
        - MA5, MA10, MA20: 移动平均线
        - Volume_Ratio: 量比（今日成交量 / 5日平均成交量）
        """
        df = df.copy()
        
        # 移动平均线
        df['ma5'] = df['close'].rolling(window=5, min_periods=1).mean()
        df['ma10'] = df['close'].rolling(window=10, min_periods=1).mean()
        df['ma20'] = df['close'].rolling(window=20, min_periods=1).mean()
        
        # 量比：当日成交量 / 5日平均成交量
        # 注意：此处的 volume_ratio 是“日线成交量 / 前5日均量(shift 1)”的相对倍数，
        # 与部分交易软件口径的“分时量比（同一时刻对比）”不同，含义更接近“放量倍数”。
        # 该行为目前保留（按需求不改逻辑）。
        avg_volume_5 = df['volume'].rolling(window=5, min_periods=1).mean()
        df['volume_ratio'] = df['volume'] / avg_volume_5.shift(1)
        df['volume_ratio'] = df['volume_ratio'].fillna(1.0)
        
        # 保留2位小数
        for col in ['ma5', 'ma10', 'ma20', 'volume_ratio']:
            if col in df.columns:
                df[col] = df[col].round(2)
        
        return df
    
    @staticmethod
    def random_sleep(min_seconds: float = 1.0, max_seconds: float = 3.0) -> None:
        """
        智能随机休眠（Jitter）
        
        防封禁策略：模拟人类行为的随机延迟
        在请求之间加入不规则的等待时间
        """
        sleep_time = random.uniform(min_seconds, max_seconds)
        logger.debug(f"随机休眠 {sleep_time:.2f} 秒...")
        time.sleep(sleep_time)


class DataFetcherManager:
    """
    数据源策略管理器
    
    职责：
    1. 管理多个数据源（按优先级排序）
    2. 自动故障切换（Failover）
    3. 提供统一的数据获取接口
    
    切换策略：
    - 优先使用高优先级数据源
    - 失败后自动切换到下一个
    - 所有数据源都失败时抛出异常
    """
    
    def __init__(self, fetchers: Optional[List[BaseFetcher]] = None):
        """
        初始化管理器
        
        Args:
            fetchers: 数据源列表（可选，默认按优先级自动创建）
        """
        self._fetchers: List[BaseFetcher] = []
        self._tickflow_fetcher: Optional['BaseFetcher'] = None  # set by _init_default_fetchers when TICKFLOW_API_KEY configured

        if fetchers:
            # 按优先级排序
            self._fetchers = sorted(fetchers, key=lambda f: f.priority)
        else:
            # 默认数据源将在首次使用时延迟加载
            self._init_default_fetchers()
        self._fundamental_adapter = AkshareFundamentalAdapter()
        self._hk_fundamental_adapter = HkYfinanceFundamentalAdapter()
        self._us_fundamental_adapter = UsSecFundamentalAdapter()
        self._us_yfinance_adapter = UsYfinanceFundamentalAdapter()
        self._fundamental_cache: Dict[str, Dict[str, Any]] = {}
        self._fundamental_cache_lock = RLock()
        self._fundamental_timeout_worker_limit = 8
        self._fundamental_timeout_slots = BoundedSemaphore(self._fundamental_timeout_worker_limit)

    def _get_fundamental_cache_key(self, stock_code: str, budget_seconds: Optional[float] = None) -> str:
        """生成基本面缓存 key（包含预算分桶以避免低预算结果污染高预算请求）。"""
        normalized_code = normalize_stock_code(stock_code)
        if budget_seconds is None:
            return f"{normalized_code}|budget=default"
        try:
            budget = max(0.0, float(budget_seconds))
        except (TypeError, ValueError):
            budget = 0.0
        # 100ms bucket to balance cache reuse and scenario isolation.
        budget_bucket = int(round(budget * 10))
        return f"{normalized_code}|budget={budget_bucket}"

    def _prune_fundamental_cache(self, ttl_seconds: int, max_entries: int) -> None:
        """Prune expired and overflow fundamental cache items."""
        with self._fundamental_cache_lock:
            if not self._fundamental_cache:
                return

            now_ts = time.time()
            if ttl_seconds > 0:
                cache_items = list(self._fundamental_cache.items())
                expired_keys = [
                    key
                    for key, value in cache_items
                    if now_ts - float(value.get("ts", 0)) > ttl_seconds
                ]
                for key in expired_keys:
                    self._fundamental_cache.pop(key, None)

            if max_entries > 0 and len(self._fundamental_cache) > max_entries:
                overflow = len(self._fundamental_cache) - max_entries
                sorted_items = sorted(
                    list(self._fundamental_cache.items()),
                    key=lambda item: float(item[1].get("ts", 0)),
                )
                for key, _ in sorted_items[:overflow]:
                    self._fundamental_cache.pop(key, None)

    @staticmethod
    def _try_scalar_isna(value: Any, context: str) -> Optional[bool]:
        """Return scalar ``pd.isna`` result, or ``None`` when callers should use fallback logic."""
        if isinstance(value, (dict, list, tuple, set, pd.DataFrame, pd.Series, pd.Index)):
            return None

        if isinstance(value, np.ndarray):
            if value.ndim != 0:
                return None
            value = value.item()

        try:
            isna_result = pd.isna(value)
        except (TypeError, ValueError) as exc:
            if hasattr(value, "__array__"):
                logger.debug(
                    "[%s] pd.isna failed for array-like object; re-raise: value_type=%s error_type=%s",
                    context,
                    type(value).__name__,
                    type(exc).__name__,
                )
                raise
            logger.debug(
                "[%s] pd.isna fallback: value_type=%s error_type=%s",
                context,
                type(value).__name__,
                type(exc).__name__,
            )
            return None

        if isinstance(isna_result, (bool, np.bool_)):
            return bool(isna_result)

        if isinstance(isna_result, np.ndarray):
            if isna_result.ndim == 0:
                return bool(isna_result.item())
            logger.debug(
                "[%s] pd.isna returned non-scalar result: value_type=%s result_type=%s",
                context,
                type(value).__name__,
                type(isna_result).__name__,
            )
            return None

        logger.debug(
            "[%s] pd.isna returned unexpected result type: value_type=%s result_type=%s",
            context,
            type(value).__name__,
            type(isna_result).__name__,
        )
        return None

    @staticmethod
    def _is_missing_board_value(value: Any) -> bool:
        """Return True when a board field value should be treated as missing."""
        if value is None:
            return True
        is_missing = DataFetcherManager._try_scalar_isna(value, "board_value")
        if is_missing is True:
            return True
        text = str(value).strip()
        return text == "" or text.lower() in {"nan", "none", "null", "na", "n/a"}

    @staticmethod
    def _normalize_belong_boards(raw_data: Any) -> List[Dict[str, Any]]:
        """Normalize belong-board results from heterogeneous providers."""
        if DataFetcherManager._is_missing_board_value(raw_data):
            return []

        normalized: List[Dict[str, Any]] = []
        dedupe = set()

        if isinstance(raw_data, pd.DataFrame):
            if raw_data.empty:
                return []
            name_col = next(
                (
                    col
                    for col in raw_data.columns
                    if str(col) in {"板块名称", "板块", "所属板块", "板块名", "name", "industry"}
                ),
                None,
            )
            code_col = next(
                (
                    col
                    for col in raw_data.columns
                    if str(col) in {"板块代码", "代码", "code"}
                ),
                None,
            )
            type_col = next(
                (
                    col
                    for col in raw_data.columns
                    if str(col) in {"板块类型", "类别", "type"}
                ),
                None,
            )
            if name_col is None:
                return []
            for _, row in raw_data.iterrows():
                board_name_raw = row.get(name_col, "")
                if DataFetcherManager._is_missing_board_value(board_name_raw):
                    continue
                board_name = str(board_name_raw).strip()
                if board_name in dedupe:
                    continue
                dedupe.add(board_name)
                item = {"name": board_name}
                if code_col is not None:
                    board_code_raw = row.get(code_col, "")
                    if not DataFetcherManager._is_missing_board_value(board_code_raw):
                        item["code"] = str(board_code_raw).strip()
                if type_col is not None:
                    board_type_raw = row.get(type_col, "")
                    if not DataFetcherManager._is_missing_board_value(board_type_raw):
                        item["type"] = str(board_type_raw).strip()
                normalized.append(item)
            return normalized

        if isinstance(raw_data, dict):
            raw_data = [raw_data]

        if isinstance(raw_data, (list, tuple, set)):
            for item in raw_data:
                if isinstance(item, dict):
                    board_name_raw = (
                        item.get("name")
                        or item.get("board_name")
                        or item.get("板块名称")
                        or item.get("板块")
                        or item.get("所属板块")
                        or item.get("板块名")
                        or item.get("industry")
                        or item.get("行业")
                    )
                    if DataFetcherManager._is_missing_board_value(board_name_raw):
                        continue
                    board_name = str(board_name_raw).strip()
                    if board_name in dedupe:
                        continue
                    dedupe.add(board_name)
                    normalized_item: Dict[str, Any] = {"name": board_name}
                    code_raw = (
                        item.get("code")
                        or item.get("板块代码")
                        or item.get("代码")
                    )
                    if not DataFetcherManager._is_missing_board_value(code_raw):
                        normalized_item["code"] = str(code_raw).strip()
                    type_raw = (
                        item.get("type")
                        or item.get("板块类型")
                        or item.get("类别")
                    )
                    if not DataFetcherManager._is_missing_board_value(type_raw):
                        normalized_item["type"] = str(type_raw).strip()
                    normalized.append(normalized_item)
                    continue
                if DataFetcherManager._is_missing_board_value(item):
                    continue
                board_name = str(item).strip()
                if board_name in dedupe:
                    continue
                dedupe.add(board_name)
                normalized.append({"name": board_name})
            return normalized

        if not DataFetcherManager._is_missing_board_value(raw_data):
            board_name = str(raw_data).strip()
            return [{"name": board_name}]
        return []
    
    def _init_default_fetchers(self) -> None:
        """
        初始化默认数据源列表

        优先级动态调整逻辑：
        - 如果配置了 TUSHARE_TOKEN：Tushare 优先级提升为 0（最高）
        - 否则按默认优先级：
          0. EfinanceFetcher (Priority 0) - 最高优先级
          1. AkshareFetcher (Priority 1)
          2. PytdxFetcher (Priority 2) - 通达信
          2. TushareFetcher (Priority 2)
          2. IBKRFetcher (Priority 2) - Interactive Brokers
          3. BaostockFetcher (Priority 3)
          4. YfinanceFetcher (Priority 4)
        """
        from .efinance_fetcher import EfinanceFetcher
        from .akshare_fetcher import AkshareFetcher
        from .tushare_fetcher import TushareFetcher
        from .pytdx_fetcher import PytdxFetcher
        from .baostock_fetcher import BaostockFetcher
        from .yfinance_fetcher import YfinanceFetcher
        from .twelvedata_fetcher import TwelveDataFetcher
        from .alpaca_fetcher import AlpacaFetcher
        from .longbridge_fetcher import LongbridgeFetcher
        from .ibkr_fetcher import IBKRFetcher
        from .finnhub_fetcher import FinnhubFetcher
        from .alphavantage_fetcher import AlphaVantageFetcher
        
        # 创建所有数据源实例（优先级在各 Fetcher 的 __init__ 中确定）
        efinance = EfinanceFetcher()
        akshare = AkshareFetcher()
        tushare = TushareFetcher()  # 会根据 Token 配置自动调整优先级
        pytdx = PytdxFetcher()      # 通达信数据源（可配 PYTDX_HOST/PYTDX_PORT）
        baostock = BaostockFetcher()
        yfinance = YfinanceFetcher()
        twelvedata = TwelveDataFetcher()
        alpaca = AlpacaFetcher()    # 美股官方高速源 (P1, 200 calls/min)，未配 Key 时不参与链路
        longbridge = LongbridgeFetcher()
        ibkr = IBKRFetcher()        # Interactive Brokers
        finnhub = FinnhubFetcher()  # 美股专用，未配置 Key 时不参与链路
        alphavantage = AlphaVantageFetcher()  # 美股专用，未配置 Key 时不参与链路

        # 初始化数据源列表
        self._fetchers = [
            efinance,
            akshare,
            tushare,
            pytdx,
            baostock,
            twelvedata,
            yfinance,
            longbridge,
            ibkr,
        ]

        if alpaca.is_api_ready():
            self._fetchers.append(alpaca)
            logger.info("[AlpacaFetcher] ✅ ALPACA_API_KEY 已配置，美股日线/实时高速优先链 (P%d) 已激活", alpaca.priority)
        else:
            logger.debug("[AlpacaFetcher] ALPACA_API_KEY / ALPACA_API_SECRET 未配置，跳过")

        if finnhub.is_api_ready():
            self._fetchers.append(finnhub)
            logger.info("[FinnhubFetcher] ✅ FINNHUB_API_KEY 已配置，美股 API 链路已加入 Finnhub")
        else:
            logger.debug("[FinnhubFetcher] FINNHUB_API_KEY 未配置，跳过")

        if alphavantage.is_api_ready():
            self._fetchers.append(alphavantage)
            logger.info("[AlphaVantageFetcher] ✅ ALPHAVANTAGE_API_KEY 已配置，美股 API 链路已加入 AlphaVantage")
        else:
            logger.debug("[AlphaVantageFetcher] ALPHAVANTAGE_API_KEY 未配置，跳过")

        # 按优先级排序（Tushare 如果配置了 Token 且初始化成功，优先级为 0）
        self._fetchers.sort(key=lambda f: f.priority)

        # TickFlowFetcher: 大盘复盘专用，不参与 daily/realtime 管道，单独存储
        # 只在 TICKFLOW_API_KEY 配置时启用
        self._tickflow_fetcher = None
        try:
            from src.config import get_config
            _cfg = get_config()
            _tf_key = getattr(_cfg, "tickflow_api_key", None)
            if _tf_key:
                from .tickflow_fetcher import TickFlowFetcher
                self._tickflow_fetcher = TickFlowFetcher(api_key=_tf_key)
                logger.info("[DataFetcherManager] TickFlowFetcher 已启用（大盘复盘增强）")
        except Exception as _tf_exc:
            logger.debug("[DataFetcherManager] TickFlowFetcher 初始化跳过: %s", _tf_exc)

        # 构建优先级说明：完整列表只放 DEBUG，INFO 只报数量。
        # 纯美股/港股部署时，info 里列出 Efinance/Tushare/Pytdx 这些 A 股源会误导排查。
        priority_info = ", ".join([f"{f.name}(P{f.priority})" for f in self._fetchers])
        logger.info("已初始化 %d 个数据源（各市场实际链路见 [数据源链路] 日志）", len(self._fetchers))
        logger.debug("数据源优先级（全部）: %s", priority_info)

        # 明确打印 TwelveData 可用状态，便于排查配置问题
        twelvedata_fetcher = next((f for f in self._fetchers if f.name == "TwelveDataFetcher"), None)
        if twelvedata_fetcher is not None:
            td_ready = getattr(twelvedata_fetcher, "is_api_ready", lambda: False)()
            if td_ready:
                logger.info("[TwelveDataFetcher] ✅ TWELVEDATA_API_KEY 已配置，美股/港股 API 优先链已激活")
            else:
                logger.debug("[TwelveDataFetcher] TWELVEDATA_API_KEY 未配置或已禁用，美股/港股将回退到 Yfinance")
    

    def add_fetcher(self, fetcher: BaseFetcher) -> None:
        """添加数据源并重新排序"""
        self._fetchers.append(fetcher)
        self._fetchers.sort(key=lambda f: f.priority)

    @staticmethod
    def _sort_fetchers_by_priority(fetchers: List[BaseFetcher]) -> List[BaseFetcher]:
        return sorted(fetchers, key=lambda fetcher: getattr(fetcher, "priority", 99))

    @staticmethod
    def _dedupe_fetchers(fetchers: List[BaseFetcher]) -> List[BaseFetcher]:
        deduped: List[BaseFetcher] = []
        seen_ids = set()
        for fetcher in fetchers:
            if id(fetcher) in seen_ids:
                continue
            seen_ids.add(id(fetcher))
            deduped.append(fetcher)
        return deduped

    def _named_fetchers(self, *names: str) -> List[BaseFetcher]:
        order = {name: index for index, name in enumerate(names)}
        selected = [fetcher for fetcher in self._fetchers if fetcher.name in order]
        selected.sort(key=lambda fetcher: (order.get(fetcher.name, 99), getattr(fetcher, "priority", 99)))
        return selected

    def _is_us_hk_api_fetcher_ready(self, fetcher: BaseFetcher) -> bool:
        if fetcher.name not in {
            "AlpacaFetcher",
            "TwelveDataFetcher",
            "LongbridgeFetcher",
            "FinnhubFetcher",
            "AlphaVantageFetcher",
        }:
            return False
        readiness = getattr(fetcher, "is_api_ready", None)
        if callable(readiness):
            try:
                return bool(readiness())
            except Exception as exc:
                logger.debug("[数据源链路] %s 可用性检测失败: %s", fetcher.name, exc)
                return False
        return False

    def _get_us_hk_api_fetchers(self) -> List[BaseFetcher]:
        return self._sort_fetchers_by_priority(
            [
                fetcher for fetcher in self._fetchers
                if self._is_us_hk_api_fetcher_ready(fetcher)
            ]
        )

    @staticmethod
    def _describe_fetcher_chain(fetchers: List[BaseFetcher]) -> str:
        return " -> ".join(
            f"{fetcher.name}(P{getattr(fetcher, 'priority', 99)})"
            for fetcher in fetchers
        )

    def _get_realtime_quote_from_fetcher_chain(
        self,
        stock_code: str,
        fetchers: List[BaseFetcher],
        *,
        market_label: str,
        log_final_failure: bool = True,
    ):
        """
        Run a realtime quote fetcher chain with supplement-field merging.

        For US/HK API chains we still want the first successful fetcher to own
        the core price fields, but later sources should be allowed to fill
        missing supplementary fields such as volume_ratio / turnover_rate.
        """
        if fetchers:
            logger.info(
                "[实时行情链路] %s %s 使用链路: %s",
                market_label,
                stock_code,
                self._describe_fetcher_chain(fetchers),
            )

        errors = []
        primary_quote = None
        supplement_attempts = 0
        total_fetchers = len(fetchers)

        for attempt, fetcher in enumerate(fetchers, start=1):
            if not hasattr(fetcher, 'get_realtime_quote'):
                continue
            if primary_quote is not None and getattr(fetcher, "provides_quote_supplements", True) is False:
                continue

            # 预算在调用前判断：超限时不再发起请求，避免多打一次网络再丢弃结果。
            if (
                primary_quote is not None
                and supplement_attempts >= self._MAX_QUOTE_SUPPLEMENT_ATTEMPTS
            ):
                logger.debug(
                    "[实时行情] %s %s 补充尝试已达上限，停止继续",
                    market_label,
                    stock_code,
                )
                break

            try:
                quote = fetcher.get_realtime_quote(stock_code)
                if quote is not None and quote.has_basic_data():
                    if primary_quote is None:
                        primary_quote = quote
                        logger.info(
                            "[实时行情] %s %s 成功获取 (来源: %s)",
                            market_label,
                            stock_code,
                            fetcher.name,
                        )
                        if not self._quote_needs_supplement(primary_quote):
                            return primary_quote
                        logger.debug(
                            "[实时行情] %s %s 部分字段缺失，尝试从后续数据源补充",
                            market_label,
                            stock_code,
                        )
                    else:
                        supplement_attempts += 1
                        merged = self._merge_quote_fields(primary_quote, quote)
                        if merged:
                            logger.info(
                                "[实时行情] %s %s 从 %s 补充了缺失字段: %s",
                                market_label,
                                stock_code,
                                fetcher.name,
                                merged,
                            )
                        if not self._quote_needs_supplement(primary_quote):
                            break
                    continue

                error_reason = "返回为空或缺少基本价格字段"
                logger.warning(
                    "[实时行情] %s %s 获取失败 (%s): %s",
                    market_label,
                    stock_code,
                    fetcher.name,
                    error_reason,
                )
                errors.append(f"[{fetcher.name}] {error_reason}")
            except Exception as e:
                error_type, error_reason = summarize_exception(e)
                expected_skip = bool(getattr(e, "expected_skip", False))
                logger.log(
                    logging.DEBUG if expected_skip else logging.WARNING,
                    "[实时行情] %s %s 获取失败 (%s): %s: %s",
                    market_label,
                    stock_code,
                    fetcher.name,
                    error_type,
                    error_reason,
                )
                errors.append(f"[{fetcher.name}] {error_type}: {error_reason}")

            if primary_quote is None and attempt < total_fetchers:
                next_fetcher = fetchers[attempt]
                logger.info(
                    "[实时行情切换] %s %s: [%s] -> [%s]",
                    market_label,
                    stock_code,
                    fetcher.name,
                    next_fetcher.name,
                )

        if primary_quote is not None:
            return primary_quote

        if errors and log_final_failure:
            logger.warning(
                "[实时行情] %s %s 所有数据源均失败，降级处理: %s",
                market_label,
                stock_code,
                "; ".join(errors),
            )
        elif log_final_failure:
            logger.warning("[实时行情] %s %s 无可用数据源", market_label, stock_code)
        return None

    def _get_us_index_fetcher_chain(self) -> List[BaseFetcher]:
        chain: List[BaseFetcher] = []
        for fetcher in self._named_fetchers("YfinanceFetcher", "LongbridgeFetcher"):
            if fetcher.name == "LongbridgeFetcher" and not self._is_us_hk_api_fetcher_ready(fetcher):
                continue
            chain.append(fetcher)
        return chain

    def _get_us_hk_priority_chain(self, stock_code: str, *, daily: bool = True) -> List[BaseFetcher]:
        """US/HK 优先链；``daily=True`` 时排除日线不可用的源。

        限流冷却中（TwelveData）或被判定为付费专属（Finnhub candle）的源在这里
        直接不进入链路，日志里也就不会出现"尝试 → 失败 → 切换"三连。
        """
        normalized = normalize_stock_code(stock_code)
        if _market_tag(normalized) not in {"us", "hk"}:
            return []
        api_fetchers = [
            fetcher
            for fetcher in self._get_us_hk_api_fetchers()
            if self._fetcher_supports_code(fetcher, normalized)
            and not self._fetcher_unavailable(fetcher, daily=daily)
        ]
        yfinance_fetchers = self._named_fetchers("YfinanceFetcher")
        return self._dedupe_fetchers(api_fetchers + yfinance_fetchers)

    @staticmethod
    def _fetcher_unavailable(fetcher: BaseFetcher, *, daily: bool) -> bool:
        method_name = "is_daily_unavailable" if daily else "is_temporarily_unavailable"
        probe = getattr(fetcher, method_name, None)
        if not callable(probe):
            return False
        try:
            # 只认明确的 True：Mock/代理对象返回的假值不应把数据源踢出链路
            return probe() is True
        except Exception as exc:  # pragma: no cover - 防御性：健康探针不应影响主流程
            logger.debug("[数据源链路] %s 可用性判断失败: %s", fetcher.name, exc)
            return False

    @staticmethod
    def _prefer_realtime_source(fetchers: List[BaseFetcher], preferred_name: str) -> List[BaseFetcher]:
        """在已排序链路中把指定源提到同级/低优先级 API 源之前，但不越过原本已在前方的更高优先级源，也不拉起末尾兜底源。"""
        pref_indices = [idx for idx, f in enumerate(fetchers) if f.name == preferred_name]
        if not pref_indices:
            return fetchers
        first_pref_idx = pref_indices[0]
        preferred = [f for f in fetchers if f.name == preferred_name]
        pref_prio = min(getattr(f, "priority", 99) for f in preferred)
        ahead_higher = [
            f
            for idx, f in enumerate(fetchers)
            if idx < first_pref_idx and f.name != preferred_name and getattr(f, "priority", 99) < pref_prio
        ]
        ahead_ids = {id(f) for f in ahead_higher}
        remaining = [f for f in fetchers if f.name != preferred_name and id(f) not in ahead_ids]
        return ahead_higher + preferred + remaining

    @staticmethod
    def _fetcher_supports_code(fetcher: BaseFetcher, stock_code: str) -> bool:
        """数据源声明了 supports_code 时按其能力过滤，否则视为通用。"""
        supports = getattr(fetcher, "supports_code", None)
        if not callable(supports):
            return True
        try:
            return bool(supports(stock_code))
        except Exception as exc:
            logger.debug("[数据源链路] %s 市场能力判断失败: %s", fetcher.name, exc)
            return False
    
    def get_daily_data(
        self, 
        stock_code: str,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        days: int = 30
    ) -> Tuple[pd.DataFrame, str]:
        """
        获取日线数据（自动切换数据源）
        
        故障切换策略：
        1. 美股指数保持 Yfinance 优先，Longbridge 作为可选后备
        2. 美股/港股个股优先走已配置的 API 型数据源（TwelveData/Longbridge），Yfinance 永远最后兜底
        3. 其他代码从最高优先级数据源开始尝试
        4. 捕获异常后自动切换到下一个
        5. 记录每个数据源的失败原因
        6. 所有数据源失败后抛出详细异常
        
        Args:
            stock_code: 股票代码
            start_date: 开始日期
            end_date: 结束日期
            days: 获取天数
            
        Returns:
            Tuple[DataFrame, str]: (数据, 成功的数据源名称)
            
        Raises:
            DataFetchError: 所有数据源都失败时抛出
        """
        from .us_index_mapping import is_us_index_code, is_us_stock_code

        # Normalize code (strip SH/SZ prefix etc.)
        stock_code = normalize_stock_code(stock_code)

        errors = []
        total_fetchers = len(self._fetchers)
        request_start = time.time()

        market_fetchers: List[BaseFetcher] = []
        fast_path_label = ""
        if is_us_index_code(stock_code):
            market_fetchers = self._get_us_index_fetcher_chain()
            fast_path_label = "美股指数"
        elif is_us_stock_code(stock_code):
            market_fetchers = self._get_us_hk_priority_chain(stock_code)
            fast_path_label = "美股"
        elif _is_hk_market(stock_code):
            market_fetchers = self._get_us_hk_priority_chain(stock_code)
            fast_path_label = "港股"

        if fast_path_label and not market_fetchers:
            error_summary = f"{fast_path_label} {stock_code} 无可用专用数据源"
            elapsed = time.time() - request_start
            logger.error(f"[数据源终止] {stock_code} 获取失败: elapsed={elapsed:.2f}s\n{error_summary}")
            raise DataFetchError(error_summary)

        if market_fetchers:
            logger.info(
                "[数据源链路] %s %s 使用链路: %s",
                fast_path_label,
                stock_code,
                self._describe_fetcher_chain(market_fetchers),
            )
            total_market_fetchers = len(market_fetchers)
            # 非空但陈旧/缺值的表不再直接返回：每个源（含最后一个）都校验，全部不理想时选最好的兜底
            degraded_results: List[Tuple[pd.DataFrame, str, str]] = []
            for attempt, fetcher in enumerate(market_fetchers, start=1):
                try:
                    logger.info(
                        f"[数据源尝试 {attempt}/{total_market_fetchers}] [{fetcher.name}] "
                        f"{fast_path_label} {stock_code} 直接路由..."
                    )
                    df = fetcher.get_daily_data(
                        stock_code=stock_code,
                        start_date=start_date,
                        end_date=end_date,
                        days=days,
                    )
                    if df is not None and not df.empty:
                        issue = _daily_frame_issue(df, end_date)
                        if issue:
                            logger.warning(
                                "[数据源降级] [%s] %s %s 日线%s，%s",
                                fetcher.name,
                                fast_path_label,
                                stock_code,
                                issue,
                                "尝试下一数据源" if attempt < total_market_fetchers else "无更多数据源",
                            )
                            degraded_results.append((df, fetcher.name, issue))
                            errors.append(f"[{fetcher.name}] (degraded) {issue}")
                            continue
                        elapsed = time.time() - request_start
                        logger.info(
                            f"[数据源完成] {stock_code} 使用 [{fetcher.name}] 获取成功: "
                            f"rows={len(df)}, elapsed={elapsed:.2f}s"
                        )
                        return df, fetcher.name
                except Exception as e:
                    error_type, error_reason = summarize_exception(e)
                    expected_skip = bool(getattr(e, "expected_skip", False))
                    error_msg = f"[{fetcher.name}] ({error_type}) {error_reason}"
                    if expected_skip:
                        logger.debug(
                            "[数据源跳过 %s/%s] [%s] %s: %s",
                            attempt,
                            total_market_fetchers,
                            fetcher.name,
                            stock_code,
                            error_reason,
                        )
                    else:
                        logger.warning(
                            f"[数据源失败 {attempt}/{total_market_fetchers}] [{fetcher.name}] {stock_code}: "
                            f"error_type={error_type}, reason={error_reason}"
                        )
                    errors.append(error_msg)
                    if attempt < total_market_fetchers:
                        next_fetcher = market_fetchers[attempt]
                        logger.log(
                            logging.DEBUG if expected_skip else logging.INFO,
                            "[数据源切换] %s %s: [%s] -> [%s], reason=%s",
                            fast_path_label,
                            stock_code,
                            fetcher.name,
                            next_fetcher.name,
                            error_reason,
                        )
            if degraded_results:
                df, source_name, issue = _pick_least_degraded(degraded_results)
                # 显式标注质量：缺失字段（如 open）在下游按缺失处理（回测记 missing_open 等待补数）
                df.attrs["data_quality_issue"] = issue
                logger.warning(
                    "[数据源兜底] %s %s 无完整日线，沿用 [%s] 的日线（%s）",
                    fast_path_label,
                    stock_code,
                    source_name,
                    issue,
                )
                return df, source_name
            error_summary = f"{fast_path_label} {stock_code} 获取失败:\n" + "\n".join(errors)
            elapsed = time.time() - request_start
            logger.error(f"[数据源终止] {stock_code} 获取失败: elapsed={elapsed:.2f}s\n{error_summary}")
            raise DataFetchError(error_summary)

        general_fetchers = list(self._fetchers)
        if _market_tag(stock_code) == "cn":
            general_fetchers = [
                fetcher for fetcher in general_fetchers
                if fetcher.name not in {"LongbridgeFetcher", "TwelveDataFetcher"}
            ]
        general_total_fetchers = len(general_fetchers)

        for attempt, fetcher in enumerate(general_fetchers, start=1):
            try:
                logger.info(f"[数据源尝试 {attempt}/{general_total_fetchers}] [{fetcher.name}] 获取 {stock_code}...")
                df = fetcher.get_daily_data(
                    stock_code=stock_code,
                    start_date=start_date,
                    end_date=end_date,
                    days=days
                )
                
                if df is not None and not df.empty:
                    elapsed = time.time() - request_start
                    logger.info(
                        f"[数据源完成] {stock_code} 使用 [{fetcher.name}] 获取成功: "
                        f"rows={len(df)}, elapsed={elapsed:.2f}s"
                    )
                    return df, fetcher.name
                    
            except Exception as e:
                error_type, error_reason = summarize_exception(e)
                error_msg = f"[{fetcher.name}] ({error_type}) {error_reason}"
                logger.warning(
                    f"[数据源失败 {attempt}/{general_total_fetchers}] [{fetcher.name}] {stock_code}: "
                    f"error_type={error_type}, reason={error_reason}"
                )
                errors.append(error_msg)
                if attempt < general_total_fetchers:
                    next_fetcher = general_fetchers[attempt]
                    logger.info(f"[数据源切换] {stock_code}: [{fetcher.name}] -> [{next_fetcher.name}]")
                # 继续尝试下一个数据源
                continue
        
        # 所有数据源都失败
        error_summary = f"所有数据源获取 {stock_code} 失败:\n" + "\n".join(errors)
        elapsed = time.time() - request_start
        logger.error(f"[数据源终止] {stock_code} 获取失败: elapsed={elapsed:.2f}s\n{error_summary}")
        raise DataFetchError(error_summary)
    
    @property
    def available_fetchers(self) -> List[str]:
        """返回可用数据源名称列表"""
        return [f.name for f in self._fetchers]
    
    def prefetch_realtime_quotes(self, stock_codes: List[str]) -> int:
        """
        批量预取实时行情数据（在分析开始前调用）
        
        策略：
        1. 检查优先级中是否包含全量拉取数据源（efinance/akshare_em）
        2. 如果不包含，跳过预取（新浪/腾讯是单股票查询，无需预取）
        3. 如果自选股数量 >= 5 且使用全量数据源，则预取填充缓存
        
        这样做的好处：
        - 使用新浪/腾讯时：每只股票独立查询，无全量拉取问题
        - 使用 efinance/东财时：预取一次，后续缓存命中
        
        Args:
            stock_codes: 待分析的股票代码列表
            
        Returns:
            预取的股票数量（0 表示跳过预取）
        """
        # Normalize all codes
        stock_codes = [normalize_stock_code(c) for c in stock_codes]

        from src.config import get_config

        config = get_config()

        # Issue #455: PREFETCH_REALTIME_QUOTES=false 可禁用预取，避免全市场拉取
        if not getattr(config, "prefetch_realtime_quotes", True):
            logger.debug("[预取] PREFETCH_REALTIME_QUOTES=false，跳过批量预取")
            return 0

        # 如果实时行情被禁用，跳过预取
        if not config.enable_realtime_quote:
            logger.debug("[预取] 实时行情功能已禁用，跳过预取")
            return 0
        
        # 检查优先级中是否包含全量拉取数据源
        # 注意：新增全量接口（如 tushare_realtime）时需同步更新此列表
        # 全量接口特征：一次 API 调用拉取全市场 5000+ 股票数据
        priority = config.realtime_source_priority.lower()
        bulk_sources = ['efinance', 'akshare_em', 'tushare']  # 全量接口列表
        
        # 如果优先级中前两个都不是全量数据源，跳过预取
        # 因为新浪/腾讯是单股票查询，不需要预取
        priority_list = [s.strip() for s in priority.split(',')]
        first_bulk_source_index = None
        for i, source in enumerate(priority_list):
            if source in bulk_sources:
                first_bulk_source_index = i
                break
        
        # 如果没有全量数据源，或者全量数据源排在第 3 位之后，跳过预取
        if first_bulk_source_index is None or first_bulk_source_index >= 2:
            logger.info(f"[预取] 当前优先级使用轻量级数据源(sina/tencent)，无需预取")
            return 0
        
        # 如果股票数量少于 5 个，不进行批量预取（逐个查询更高效）
        if len(stock_codes) < 5:
            logger.info(f"[预取] 股票数量 {len(stock_codes)} < 5，跳过批量预取")
            return 0
        
        logger.info(f"[预取] 开始批量预取实时行情，共 {len(stock_codes)} 只股票...")
        
        # 尝试通过 efinance 或 akshare 预取
        # 只需要调用一次 get_realtime_quote，缓存机制会自动拉取全市场数据
        try:
            # 用第一只股票触发全量拉取
            first_code = stock_codes[0]
            quote = self.get_realtime_quote(first_code)
            
            if quote:
                logger.info(f"[预取] 批量预取完成，缓存已填充")
                return len(stock_codes)
            else:
                logger.warning(f"[预取] 批量预取失败，将使用逐个查询模式")
                return 0
                
        except Exception as e:
            logger.error(f"[预取] 批量预取异常: {e}")
            return 0
    
    def get_realtime_quote(self, stock_code: str, log_final_failure: bool = True):
        """
        获取实时行情数据（自动故障切换）
        
        故障切换策略（按配置的优先级）：
        1. 美股：使用 YfinanceFetcher.get_realtime_quote()
        2. EfinanceFetcher.get_realtime_quote()
        3. AkshareFetcher.get_realtime_quote(source="em")  - 东财
        4. AkshareFetcher.get_realtime_quote(source="sina") - 新浪
        5. AkshareFetcher.get_realtime_quote(source="tencent") - 腾讯
        6. 返回 None（降级兜底）
        
        Args:
            stock_code: 股票代码
            
        Returns:
            UnifiedRealtimeQuote 对象，所有数据源都失败则返回 None
        """
        # Normalize code (strip SH/SZ prefix etc.)
        stock_code = normalize_stock_code(stock_code)

        from .akshare_fetcher import _is_us_code
        from .us_index_mapping import is_us_index_code
        from src.config import get_config

        config = get_config()

        # 如果实时行情功能被禁用，直接返回 None
        if not config.enable_realtime_quote:
            logger.debug(f"[实时行情] 功能已禁用，跳过 {stock_code}")
            return None

        # 美股指数由 YfinanceFetcher 处理（在美股股票检查之前）
        if is_us_index_code(stock_code):
            index_fetchers = self._get_us_index_fetcher_chain()
            return self._get_realtime_quote_from_fetcher_chain(
                stock_code,
                index_fetchers,
                market_label="美股指数",
                log_final_failure=log_final_failure,
            )

        # 美股个股使用 API 优先链，Yfinance 永远最后兜底。
        # 实时报价优先 Finnhub：其免费档提供美股实时行情，其余源在免费档多为延迟数据。
        if _is_us_code(stock_code):
            us_fetchers = self._prefer_realtime_source(
                self._get_us_hk_priority_chain(stock_code, daily=False), "FinnhubFetcher"
            )
            return self._get_realtime_quote_from_fetcher_chain(
                stock_code,
                us_fetchers,
                market_label="美股",
                log_final_failure=log_final_failure,
            )

        # 港股个股使用 API 优先链，Yfinance 永远最后兜底。
        if _is_hk_market(stock_code):
            hk_fetchers = self._get_us_hk_priority_chain(stock_code, daily=False)
            return self._get_realtime_quote_from_fetcher_chain(
                stock_code,
                hk_fetchers,
                market_label="港股",
                log_final_failure=log_final_failure,
            )
        
        # 获取配置的数据源优先级
        source_priority = config.realtime_source_priority.split(',')
        
        # 验证数据源配置有效性
        VALID_SOURCES = {'efinance', 'akshare_em', 'akshare_sina', 'tencent', 'akshare_qq', 'tushare'}
        invalid_sources = [s.strip().lower() for s in source_priority if s.strip().lower() and s.strip().lower() not in VALID_SOURCES]
        if invalid_sources:
            logger.warning(
                "[实时行情配置] 检测到无效的数据源: %s，有效值: %s",
                ', '.join(invalid_sources),
                ', '.join(sorted(VALID_SOURCES))
            )
        
        errors = []
        # primary_quote holds the first successful result; we may supplement
        # missing fields (volume_ratio, turnover_rate, etc.) from later sources.
        primary_quote = None
        supplement_attempts = 0
        
        for source in source_priority:
            source = source.strip().lower()
            
            # 跳过空值和无效数据源
            if not source or source not in VALID_SOURCES:
                continue
            
            try:
                quote = None
                
                if source == "efinance":
                    # 尝试 EfinanceFetcher
                    for fetcher in self._fetchers:
                        if fetcher.name == "EfinanceFetcher":
                            if hasattr(fetcher, 'get_realtime_quote'):
                                quote = fetcher.get_realtime_quote(stock_code)
                            break
                
                elif source == "akshare_em":
                    # 尝试 AkshareFetcher 东财数据源
                    for fetcher in self._fetchers:
                        if fetcher.name == "AkshareFetcher":
                            if hasattr(fetcher, 'get_realtime_quote'):
                                quote = fetcher.get_realtime_quote(stock_code, source="em")
                            break
                
                elif source == "akshare_sina":
                    # 尝试 AkshareFetcher 新浪数据源
                    for fetcher in self._fetchers:
                        if fetcher.name == "AkshareFetcher":
                            if hasattr(fetcher, 'get_realtime_quote'):
                                quote = fetcher.get_realtime_quote(stock_code, source="sina")
                            break
                
                elif source in ("tencent", "akshare_qq"):
                    # 尝试 AkshareFetcher 腾讯数据源
                    for fetcher in self._fetchers:
                        if fetcher.name == "AkshareFetcher":
                            if hasattr(fetcher, 'get_realtime_quote'):
                                quote = fetcher.get_realtime_quote(stock_code, source="tencent")
                            break
                
                elif source == "tushare":
                    # 尝试 TushareFetcher（需要 Tushare Pro 积分）
                    for fetcher in self._fetchers:
                        if fetcher.name == "TushareFetcher":
                            if hasattr(fetcher, 'get_realtime_quote'):
                                quote = fetcher.get_realtime_quote(stock_code)
                            break
                
                if quote is not None and quote.has_basic_data():
                    if primary_quote is None:
                        # First successful source becomes primary
                        primary_quote = quote
                        logger.info(f"[实时行情] {stock_code} 成功获取 (来源: {source})")
                        # If all key supplementary fields are present, return early
                        if not self._quote_needs_supplement(primary_quote):
                            return primary_quote
                        # Otherwise, continue to try later sources for missing fields
                        logger.debug(f"[实时行情] {stock_code} 部分字段缺失，尝试从后续数据源补充")
                    else:
                        # Supplement missing fields from this source (limit attempts)
                        supplement_attempts += 1
                        if supplement_attempts > 1:
                            logger.debug(f"[实时行情] {stock_code} 补充尝试已达上限，停止继续")
                            break
                        merged = self._merge_quote_fields(primary_quote, quote)
                        if merged:
                            logger.info(f"[实时行情] {stock_code} 从 {source} 补充了缺失字段: {merged}")
                        # Stop supplementing once all key fields are filled
                        if not self._quote_needs_supplement(primary_quote):
                            break
                    
            except Exception as e:
                error_msg = f"[{source}] 失败: {str(e)}"
                logger.warning(error_msg)
                errors.append(error_msg)
                continue
        
        # Return primary even if some fields are still missing
        if primary_quote is not None:
            return primary_quote

        # 所有数据源都失败，返回 None（降级兜底）
        if errors and log_final_failure:
            logger.warning(f"[实时行情] {stock_code} 所有数据源均失败，降级处理: {'; '.join(errors)}")
        elif log_final_failure:
            logger.warning(f"[实时行情] {stock_code} 无可用数据源")
        
        return None

    # Fields worth supplementing from secondary sources when the primary
    # source returns None for them. Ordered by importance.
    _SUPPLEMENT_FIELDS = [
        'volume_ratio', 'turnover_rate',
        'pe_ratio', 'pb_ratio', 'total_mv', 'circ_mv',
        'amplitude',
    ]

    # 主源之后最多再向几个数据源补字段。设为 1 时，只要第二个源也没这个字段，
    # 后面本来能提供的源（例如只有 Yfinance 有 volume_ratio）就永远问不到。
    _MAX_QUOTE_SUPPLEMENT_ATTEMPTS = 2

    @classmethod
    def _quote_needs_supplement(cls, quote) -> bool:
        """Check if any key supplementary field is still None."""
        for f in cls._SUPPLEMENT_FIELDS:
            if getattr(quote, f, None) is None:
                return True
        return False

    @classmethod
    def _merge_quote_fields(cls, primary, secondary) -> list:
        """
        Copy non-None fields from *secondary* into *primary* where
        *primary* has None. Returns list of field names that were filled.
        """
        filled = []
        for f in cls._SUPPLEMENT_FIELDS:
            if getattr(primary, f, None) is None:
                val = getattr(secondary, f, None)
                if val is not None:
                    setattr(primary, f, val)
                    filled.append(f)
        return filled

    def get_chip_distribution(self, stock_code: str):
        """
        获取筹码分布数据（带熔断和多数据源降级）

        策略：
        1. 检查配置开关
        2. 检查熔断器状态
        3. 依次尝试多个数据源：AkshareFetcher -> TushareFetcher -> EfinanceFetcher
        4. 所有数据源失败则返回 None（降级兜底）

        Args:
            stock_code: 股票代码

        Returns:
            ChipDistribution 对象，失败则返回 None
        """
        # Normalize code (strip SH/SZ prefix etc.)
        stock_code = normalize_stock_code(stock_code)

        from .realtime_types import get_chip_circuit_breaker
        from src.config import get_config

        config = get_config()

        # 如果筹码分布功能被禁用，直接返回 None
        if not config.enable_chip_distribution:
            logger.debug(f"[筹码分布] 功能已禁用，跳过 {stock_code}")
            return None

        circuit_breaker = get_chip_circuit_breaker()

        # 定义筹码数据源优先级列表
        chip_sources = [
            ("AkshareFetcher", "akshare_chip"),
            ("TushareFetcher", "tushare_chip"),
            ("EfinanceFetcher", "efinance_chip"),
        ]

        for fetcher_name, source_key in chip_sources:
            # 检查熔断器状态
            if not circuit_breaker.is_available(source_key):
                logger.debug(f"[熔断] {fetcher_name} 筹码接口处于熔断状态，尝试下一个")
                continue

            try:
                for fetcher in self._fetchers:
                    if fetcher.name == fetcher_name:
                        if hasattr(fetcher, 'get_chip_distribution'):
                            chip = fetcher.get_chip_distribution(stock_code)
                            if chip is not None:
                                circuit_breaker.record_success(source_key)
                                logger.info(f"[筹码分布] {stock_code} 成功获取 (来源: {fetcher_name})")
                                return chip
                        break
            except Exception as e:
                logger.warning(f"[筹码分布] {fetcher_name} 获取 {stock_code} 失败: {e}")
                circuit_breaker.record_failure(source_key, str(e))
                continue

        logger.warning(f"[筹码分布] {stock_code} 所有数据源均失败")
        return None

    def get_stock_name(self, stock_code: str, allow_realtime: bool = True) -> Optional[str]:
        """
        获取股票中文名称（自动切换数据源）
        
        尝试从多个数据源获取股票名称：
        1. 先从实时行情缓存中获取（如果有）
        2. 依次尝试各个数据源的 get_stock_name 方法
        3. 最后尝试让大模型通过搜索获取（需要外部调用）
        
        Args:
            stock_code: 股票代码
            allow_realtime: Whether to query realtime quote first. Set False when
                caller only wants lightweight prefetch without triggering heavy
                realtime source calls.
            
        Returns:
            股票中文名称，所有数据源都失败则返回 None
        """
        # Normalize code (strip SH/SZ prefix etc.)
        stock_code = normalize_stock_code(stock_code)
        static_name = STOCK_NAME_MAP.get(stock_code)

        # 1. 先检查缓存
        if hasattr(self, '_stock_name_cache') and stock_code in self._stock_name_cache:
            return self._stock_name_cache[stock_code]
        
        # 初始化缓存
        if not hasattr(self, '_stock_name_cache'):
            self._stock_name_cache = {}
        
        # 2. 尝试从实时行情中获取（最快，可按需禁用）
        if allow_realtime:
            quote = self.get_realtime_quote(stock_code, log_final_failure=False)
            if quote and hasattr(quote, 'name') and is_meaningful_stock_name(getattr(quote, 'name', ''), stock_code):
                name = quote.name
                self._stock_name_cache[stock_code] = name
                logger.info(f"[股票名称] 从实时行情获取: {stock_code} -> {name}")
                return name

        if is_meaningful_stock_name(static_name, stock_code):
            self._stock_name_cache[stock_code] = static_name
            return static_name

        # 3. 依次尝试各个数据源
        # 美股/港股跟随实时行情链路（Finnhub 优先），而不是另维护一份"TwelveData
        # 开头"的表：TwelveData 免费档只有 8 credits/分钟，为 14 只股票各取一次名称
        # 就会把额度耗掉，导致后面连行情都拿不到。
        fetchers = list(self._fetchers)
        market = _market_tag(stock_code)
        if market in {"us", "hk"}:
            fetchers = self._prefer_realtime_source(
                self._get_us_hk_priority_chain(stock_code, daily=False),
                "FinnhubFetcher",
            )
            if market == "hk":
                fetchers = self._dedupe_fetchers(
                    fetchers + self._named_fetchers("AkshareFetcher")
                )

        for fetcher in fetchers:
            if hasattr(fetcher, 'get_stock_name'):
                try:
                    name = fetcher.get_stock_name(stock_code)
                    if is_meaningful_stock_name(name, stock_code):
                        self._stock_name_cache[stock_code] = name
                        logger.info(f"[股票名称] 从 {fetcher.name} 获取: {stock_code} -> {name}")
                        return name
                except Exception as e:
                    logger.debug(f"[股票名称] {fetcher.name} 获取失败: {e}")
                    continue

        # 4. 所有数据源都失败
        logger.warning(f"[股票名称] 所有数据源都无法获取 {stock_code} 的名称")
        return ""

    def get_belong_boards(self, stock_code: str) -> List[Dict[str, Any]]:
        """
        Get stock membership boards through capability probing.

        Keep this at manager layer to avoid changing BaseFetcher abstraction.
        """
        stock_code = normalize_stock_code(stock_code)
        if _market_tag(stock_code) != "cn":
            return []
        for fetcher in self._fetchers:
            if not hasattr(fetcher, "get_belong_board"):
                continue
            try:
                raw_data = fetcher.get_belong_board(stock_code)
                boards = self._normalize_belong_boards(raw_data)
                if boards:
                    logger.info(f"[{fetcher.name}] 获取所属板块成功: {stock_code}, count={len(boards)}")
                    return boards
            except Exception as e:
                logger.debug(f"[{fetcher.name}] 获取所属板块失败: {e}")
                continue
        return []

    def prefetch_stock_names(self, stock_codes: List[str], use_bulk: bool = False) -> None:
        """
        Pre-fetch stock names into cache before parallel analysis (Issue #455).

        When use_bulk=False, only calls get_stock_name per code (no get_stock_list),
        avoiding full-market fetch. Sequential execution to avoid rate limits.

        Args:
            stock_codes: Stock codes to prefetch.
            use_bulk: If True, may use get_stock_list (full fetch). Default False.
        """
        if not stock_codes:
            return
        stock_codes = [normalize_stock_code(c) for c in stock_codes]
        if use_bulk:
            self.batch_get_stock_names(stock_codes)
            return
        for code in stock_codes:
            # Skip realtime lookup to avoid triggering expensive full-market quote
            # requests during the prefetch phase.
            self.get_stock_name(code, allow_realtime=False)

    def batch_get_stock_names(self, stock_codes: List[str]) -> Dict[str, str]:
        """
        批量获取股票中文名称
        
        先尝试从支持批量查询的数据源获取股票列表，
        然后再逐个查询缺失的股票名称。
        
        Args:
            stock_codes: 股票代码列表
            
        Returns:
            {股票代码: 股票名称} 字典
        """
        result = {}
        missing_codes = set(stock_codes)
        
        # 1. 先检查缓存
        if not hasattr(self, '_stock_name_cache'):
            self._stock_name_cache = {}
        
        for code in stock_codes:
            if code in self._stock_name_cache:
                result[code] = self._stock_name_cache[code]
                missing_codes.discard(code)
        
        if not missing_codes:
            return result
        
        # 2. 尝试批量获取股票列表
        for fetcher in self._fetchers:
            if hasattr(fetcher, 'get_stock_list') and missing_codes:
                try:
                    stock_list = fetcher.get_stock_list()
                    if stock_list is not None and not stock_list.empty:
                        for _, row in stock_list.iterrows():
                            code = row.get('code')
                            name = row.get('name')
                            if code and name:
                                self._stock_name_cache[code] = name
                                if code in missing_codes:
                                    result[code] = name
                                    missing_codes.discard(code)
                        
                        if not missing_codes:
                            break
                        
                        logger.info(f"[股票名称] 从 {fetcher.name} 批量获取完成，剩余 {len(missing_codes)} 个待查")
                except Exception as e:
                    logger.debug(f"[股票名称] {fetcher.name} 批量获取失败: {e}")
                    continue
        
        # 3. 逐个获取剩余的
        for code in list(missing_codes):
            name = self.get_stock_name(code)
            if name:
                result[code] = name
                missing_codes.discard(code)
        
        logger.info(f"[股票名称] 批量获取完成，成功 {len(result)}/{len(stock_codes)}")
        return result

    def get_main_indices(self, region: str = "cn") -> List[Dict[str, Any]]:
        """获取主要指数实时行情（TickFlow 优先，自动切换数据源）"""
        # TickFlow 优先尝试（仅 A 股 / cn 区域）
        if region == "cn" and getattr(self, "_tickflow_fetcher", None) is not None:
            try:
                data = self._tickflow_fetcher.get_main_indices(region=region)
                if data:
                    logger.info("[TickFlowFetcher] 获取指数行情成功")
                    return data
            except Exception as e:
                logger.warning("[TickFlowFetcher] 获取指数行情失败，降级到其他数据源: %s", e)
        # 原有数据源链路
        for fetcher in self._fetchers:
            try:
                data = fetcher.get_main_indices(region=region)
                if data:
                    logger.info(f"[{fetcher.name}] 获取指数行情成功")
                    return data
            except Exception as e:
                logger.warning(f"[{fetcher.name}] 获取指数行情失败: {e}")
                continue
        return []

    def get_market_stats(self) -> Dict[str, Any]:
        """获取市场涨跌统计（TickFlow 优先，自动切换数据源）"""
        # TickFlow 优先尝试
        if getattr(self, "_tickflow_fetcher", None) is not None:
            try:
                data = self._tickflow_fetcher.get_market_stats()
                if data:
                    logger.info("[TickFlowFetcher] 获取市场统计成功")
                    return data
            except Exception as e:
                logger.warning("[TickFlowFetcher] 获取市场统计失败，降级到其他数据源: %s", e)
        # 原有数据源链路
        for fetcher in self._fetchers:
            try:
                data = fetcher.get_market_stats()
                if data:
                    logger.info(f"[{fetcher.name}] 获取市场统计成功")
                    return data
            except Exception as e:
                logger.warning(f"[{fetcher.name}] 获取市场统计失败: {e}")
                continue
        return {}

    def get_macro_snapshot(self, region: str = "us") -> Dict[str, Dict[str, Any]]:
        """获取宏观/资金快照（自动切换数据源）。"""
        for fetcher in self._fetchers:
            try:
                data = fetcher.get_macro_snapshot(region=region)
                if data:
                    logger.info(f"[{fetcher.name}] 获取宏观快照成功")
                    return data
            except Exception as e:
                logger.warning(f"[{fetcher.name}] 获取宏观快照失败: {e}")
                continue
        return {}

    def get_us_extended_session(
        self,
        stock_code: str,
        prev_close: Optional[float] = None,
    ) -> Dict[str, Any]:
        """获取美股盘前/盘中 5 分钟扩展行情快照（含盘前价、VWAP、同刻量比）。"""
        try:
            from src.core.us_intraday_metrics import fetch_us_extended_snapshot

            return fetch_us_extended_snapshot(stock_code, prev_close=prev_close)
        except Exception as exc:
            logger.debug("[DataFetcherManager] get_us_extended_session failed for %s: %s", stock_code, exc)
            return {}

    def get_us_options_positioning(
        self,
        stock_code: str,
        spot_price: Optional[float] = None,
    ) -> Dict[str, Any]:
        """获取美股近期期权多空比与 Call/Put 行权价墙（fail-open）。"""
        try:
            from src.core.us_intraday_metrics import fetch_us_options_positioning

            return fetch_us_options_positioning(stock_code, spot_price=spot_price)
        except Exception as exc:
            logger.debug("[DataFetcherManager] get_us_options_positioning failed for %s: %s", stock_code, exc)
            return {}

    def get_us_macro_and_index_context(self) -> Dict[str, Any]:
        """获取缓存的美股宏观快照（10Y美债/DXY/VIX）+ SPY/QQQ/SMH + 恐慌贪婪指数 + 宏观日历。"""
        try:
            from src.core.us_intraday_metrics import fetch_us_macro_and_index_context

            return fetch_us_macro_and_index_context(fetcher_manager=self)
        except Exception as exc:
            logger.debug("[DataFetcherManager] get_us_macro_and_index_context failed: %s", exc)
            return {}

    def get_us_institutional_signals(
        self,
        stock_code: str,
        ttl_seconds: int = 7200,
    ) -> Dict[str, Any]:
        """获取 Finnhub 免费机构级信号（财报预期差/华尔街评级变化/高管增减持 MSPR）。"""
        try:
            from src.core.us_market_intelligence import fetch_finnhub_institutional_signals

            return fetch_finnhub_institutional_signals(stock_code, ttl_seconds=ttl_seconds)
        except Exception as exc:
            logger.debug("[DataFetcherManager] get_us_institutional_signals failed for %s: %s", stock_code, exc)
            return {}

    def get_us_social_sentiment(self, stock_code: str) -> Dict[str, Any]:
        """获取 Adanos 美股社交舆情与散户过热反指信号（Reddit/X/Polymarket）。"""
        try:
            from src.config import get_config
            from src.services.social_sentiment_service import SocialSentimentService

            cfg = get_config()
            svc = SocialSentimentService(
                api_key=getattr(cfg, "social_sentiment_api_key", None),
                api_url=getattr(cfg, "social_sentiment_api_url", "https://api.adanos.org"),
            )
            if not svc.is_available:
                return {}
            return svc.get_ticker_sentiment(stock_code)
        except Exception as exc:
            logger.debug("[DataFetcherManager] get_us_social_sentiment failed for %s: %s", stock_code, exc)
            return {}

    def get_northbound_flow(self) -> Dict[str, Any]:
        """获取北向资金净流入（亿元）。"""
        from src.config import get_config

        config = get_config()
        timeout = max(0.0, float(getattr(config, "fundamental_fetch_timeout_seconds", 0.8)))
        if timeout <= 0:
            return {
                "status": "failed",
                "net_inflow": None,
                "source_chain": [],
                "errors": ["northbound_flow timeout"],
            }

        payload, err, _ = self._run_with_retry(
            lambda: self._fundamental_adapter.get_northbound_flow(),
            timeout,
            "northbound_flow",
        )
        if not isinstance(payload, dict):
            return {
                "status": "failed",
                "net_inflow": None,
                "source_chain": [],
                "errors": [err or "northbound_flow failed"],
            }
        result = {
            "status": payload.get("status", "partial"),
            "net_inflow": payload.get("net_inflow"),
            "source_chain": list(payload.get("source_chain", [])),
            "errors": list(payload.get("errors", [])),
        }
        if err:
            result["errors"].append(err)
        return result

    def _run_with_timeout(
        self,
        task: Callable[[], Any],
        timeout_seconds: float,
        task_name: str,
    ) -> Tuple[Optional[Any], Optional[str], int]:
        """
        Execute a task in a short-lived thread and enforce a timeout.

        Returns:
            (result, error, duration_ms)
        """
        start = time.time()
        timeout_value = max(0.0, timeout_seconds)
        if timeout_value <= 0:
            return None, f"{task_name} timeout", 0
        result_holder: Dict[str, Any] = {}
        error_holder: Dict[str, Exception] = {}

        if not self._fundamental_timeout_slots.acquire(blocking=False):
            return None, f"{task_name} timeout worker pool exhausted", int(timeout_value * 1000)

        def runner() -> None:
            try:
                result_holder["value"] = task()
            except Exception as exc:
                error_holder["value"] = exc
            finally:
                try:
                    self._fundamental_timeout_slots.release()
                except ValueError:
                    pass

        worker = Thread(target=runner, daemon=True, name=f"fundamental-{task_name}")
        try:
            worker.start()
        except Exception as exc:
            try:
                self._fundamental_timeout_slots.release()
            except ValueError:
                pass
            return None, str(exc), int((time.time() - start) * 1000)
        worker.join(timeout=timeout_value)
        if worker.is_alive():
            return None, f"{task_name} timeout", int(timeout_value * 1000)
        if "value" in error_holder:
            return None, str(error_holder["value"]), int((time.time() - start) * 1000)
        return result_holder.get("value"), None, int((time.time() - start) * 1000)

    def _run_with_retry(
        self,
        task: Callable[[], Any],
        timeout_seconds: float,
        task_name: str,
    ) -> Tuple[Optional[Any], Optional[str], int]:
        """
        Execute a task with bounded budget and best-effort retries.

        Returns:
            (result, error, total_duration_ms)
        """
        config = self._get_fundamental_config()
        attempts = max(1, int(config.fundamental_retry_max))
        remaining_seconds = max(0.0, float(timeout_seconds))
        total_cost_ms = 0
        last_error: Optional[str] = None

        for _ in range(attempts):
            if remaining_seconds <= 0:
                break
            result, err, cost_ms = self._run_with_timeout(task, remaining_seconds, task_name)
            total_cost_ms += cost_ms
            remaining_seconds = max(0.0, remaining_seconds - cost_ms / 1000)
            if err is None:
                return result, None, total_cost_ms
            last_error = err
            if remaining_seconds <= 0:
                break

        return None, last_error, total_cost_ms

    def _get_fundamental_config(self):
        from src.config import get_config
        return get_config()

    @staticmethod
    def _normalize_source_chain(
        entries: Any,
        provider: str,
        result: str,
        duration_ms: int,
    ) -> List[Dict[str, Any]]:
        """Normalize free-form source chain entries to structured dict list."""
        if entries is None:
            return [{"provider": provider, "result": result, "duration_ms": duration_ms}]

        normalized: List[Dict[str, Any]] = []
        if not isinstance(entries, (list, tuple)):
            entries = [entries]

        for item in entries:
            if isinstance(item, dict):
                normalized.append({
                    "provider": str(item.get("provider") or provider),
                    "result": str(item.get("result") or result),
                    "duration_ms": int(item.get("duration_ms", duration_ms)),
                })
                continue

            if item is None:
                continue

            provider_name = str(item)
            normalized.append({
                "provider": provider_name,
                "result": result,
                "duration_ms": duration_ms,
            })

        if not normalized:
            return [{"provider": provider, "result": result, "duration_ms": duration_ms}]

        return normalized

    @staticmethod
    def _block_status(payload: Dict[str, Any], available: bool = True) -> str:
        if not available:
            return "not_supported"
        if not payload:
            return "partial"
        return "ok"

    @staticmethod
    def _build_fundamental_block(
        status: str,
        payload: Optional[Dict[str, Any]] = None,
        source_chain: Optional[List[Dict[str, Any]]] = None,
        errors: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        return {
            "status": status,
            "coverage": {"status": status},
            "source_chain": source_chain or [],
            "errors": errors or [],
            "data": payload or {},
        }

    @staticmethod
    def _has_meaningful_payload(payload: Any) -> bool:
        if payload is None:
            return False
        if isinstance(payload, str):
            normalized = payload.strip().lower()
            return normalized not in ("", "-", "nan", "none", "null", "n/a", "na")
        if isinstance(payload, dict):
            return any(DataFetcherManager._has_meaningful_payload(v) for v in payload.values())
        if isinstance(payload, pd.DataFrame):
            if payload.empty:
                return False
            return any(
                DataFetcherManager._has_meaningful_payload(v)
                for v in payload.to_numpy().flat
            )
        if isinstance(payload, (pd.Series, pd.Index)):
            return any(DataFetcherManager._has_meaningful_payload(v) for v in payload.tolist())
        if isinstance(payload, np.ndarray):
            if payload.ndim == 0:
                payload = payload.item()
            else:
                return any(
                    DataFetcherManager._has_meaningful_payload(v)
                    for v in payload.flat
                )
        if isinstance(payload, (list, tuple, set)):
            return any(DataFetcherManager._has_meaningful_payload(v) for v in payload)
        if DataFetcherManager._try_scalar_isna(payload, "fundamental_payload") is True:
            return False
        return True

    @staticmethod
    def _infer_block_status(payload: Any, fallback_status: str) -> str:
        if DataFetcherManager._has_meaningful_payload(payload):
            return "ok"
        if fallback_status in ("failed", "partial", "not_supported"):
            return fallback_status
        return "partial"

    @staticmethod
    def _should_cache_fundamental_context(context: Any) -> bool:
        if not isinstance(context, dict):
            return False
        status = str(context.get("status", "")).strip().lower()
        if status == "ok":
            return True
        if status == "failed":
            return False
        for block in (
            "valuation",
            "growth",
            "earnings",
            "institution",
            "capital_flow",
            "dragon_tiger",
            "boards",
        ):
            payload = context.get(block, {})
            if isinstance(payload, dict) and DataFetcherManager._has_meaningful_payload(payload.get("data")):
                return True
        return False

    def _build_market_not_supported(self, market: str, reason: str) -> Dict[str, Any]:
        blocks = {
            "valuation": self._build_fundamental_block(
                "partial" if market == "etf" else "not_supported",
                {},
                [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
                [reason],
            ),
            "growth": self._build_fundamental_block(
                "not_supported",
                {},
                [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
                [reason],
            ),
            "earnings": self._build_fundamental_block(
                "not_supported",
                {},
                [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
                [reason],
            ),
            "institution": self._build_fundamental_block(
                "not_supported",
                {},
                [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
                [reason],
            ),
            "capital_flow": self._build_fundamental_block(
                "not_supported",
                {},
                [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
                [reason],
            ),
            "dragon_tiger": self._build_fundamental_block(
                "not_supported",
                {},
                [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
                [reason],
            ),
            "boards": self._build_fundamental_block(
                "not_supported",
                {},
                [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
                [reason],
            ),
        }
        return {
            "market": market,
            "status": "partial" if market == "etf" else "not_supported",
            "coverage": {
                block: blocks[block]["status"] for block in blocks
            },
            "source_chain": [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
            "errors": [reason],
            **blocks,
        }

    def build_failed_fundamental_context(self, stock_code: str, reason: str) -> Dict[str, Any]:
        """Build a consistent failed-context payload for caller-side fallback."""
        market = _market_tag(stock_code)
        block_names = (
            "valuation",
            "growth",
            "earnings",
            "institution",
            "capital_flow",
            "dragon_tiger",
            "boards",
        )
        blocks = {
            block: self._build_fundamental_block(
                "failed",
                {},
                [{"provider": "fundamental_pipeline", "result": "failed", "duration_ms": 0}],
                [reason],
            )
            for block in block_names
        }
        return {
            "market": market,
            "status": "failed",
            "coverage": {block: "failed" for block in block_names},
            "source_chain": [{"provider": "fundamental_pipeline", "result": "failed", "duration_ms": 0}],
            "errors": [reason],
            **blocks,
        }

    def get_fundamental_context(
        self,
        stock_code: str,
        budget_seconds: Optional[float] = None,
        realtime_quote: Any = None,
    ) -> Dict[str, Any]:
        """
        Aggregate fundamental blocks with fail-open semantics.
        """
        from src.config import get_config

        config = get_config()
        if not config.enable_fundamental_pipeline:
            return self._build_market_not_supported(
                market=_market_tag(stock_code),
                reason="fundamental pipeline disabled",
            )

        stock_code = normalize_stock_code(stock_code)
        market = _market_tag(stock_code)
        is_etf = _is_etf_code(stock_code)

        stage_timeout = float(
            budget_seconds if budget_seconds is not None else config.fundamental_stage_timeout_seconds
        )
        stage_timeout = max(0.0, stage_timeout)
        fetch_timeout = float(config.fundamental_fetch_timeout_seconds)
        fetch_timeout = max(0.0, fetch_timeout)

        cache_ttl = int(config.fundamental_cache_ttl_seconds)
        cache_max_entries = max(0, int(getattr(config, "fundamental_cache_max_entries", 256)))
        cache_key = self._get_fundamental_cache_key(stock_code, stage_timeout)
        if cache_ttl > 0:
            self._prune_fundamental_cache(cache_ttl, cache_max_entries)
            with self._fundamental_cache_lock:
                cache_item = self._fundamental_cache.get(cache_key)
                if cache_item:
                    age = time.time() - float(cache_item.get("ts", 0))
                    if age <= cache_ttl:
                        return cache_item.get("context", {})

        remaining_seconds = stage_timeout
        result_ctx: Dict[str, Any] = {
            "market": market,
            "valuation": {},
            "growth": {},
            "earnings": {},
            "institution": {},
            "capital_flow": {},
            "dragon_tiger": {},
            "boards": {},
            "coverage": {},
            "source_chain": [],
            "errors": [],
        }

        start_ts = time.time()

        def _consume_budget(consumed_ms: int) -> None:
            nonlocal remaining_seconds
            remaining_seconds = max(0.0, remaining_seconds - consumed_ms / 1000.0)

        if realtime_quote is not None:
            quote_payload, valuation_err, valuation_ms = realtime_quote, None, 0
        else:
            valuation_timeout = min(fetch_timeout, remaining_seconds)
            if valuation_timeout > 0:
                quote_payload, valuation_err, valuation_ms = self._run_with_retry(
                    lambda: self.get_realtime_quote(stock_code),
                    valuation_timeout,
                    "fundamental_valuation",
                )
                _consume_budget(valuation_ms)
            else:
                quote_payload, valuation_err, valuation_ms = None, "fundamental stage timeout", 0

        valuation_payload = {
            "pe_ratio": getattr(quote_payload, "pe_ratio", None) if quote_payload else None,
            "pb_ratio": getattr(quote_payload, "pb_ratio", None) if quote_payload else None,
            "total_mv": getattr(quote_payload, "total_mv", None) if quote_payload else None,
            "circ_mv": getattr(quote_payload, "circ_mv", None) if quote_payload else None,
        }
        valuation_status = self._infer_block_status(
            valuation_payload,
            "partial" if quote_payload is not None else "not_supported",
        )
        if valuation_status == "partial" and valuation_err and not self._has_meaningful_payload(valuation_payload):
            valuation_status = "failed"
        result_ctx["valuation"] = self._build_fundamental_block(
            valuation_status,
            valuation_payload,
            self._normalize_source_chain(
                [{"provider": "realtime_quote", "result": valuation_status, "duration_ms": valuation_ms}],
                "realtime_quote",
                valuation_status,
                valuation_ms,
            ),
            [valuation_err] if valuation_err else [],
        )

        # growth / earnings / institution (market-specific structured source)
        if remaining_seconds <= 0:
            bundle_status = "failed"
            bundle_payload: Dict[str, Any] = {}
            bundle_errors = ["fundamental stage timeout"]
            bundle_ms = 0
            bundle_provider_name = "fundamental_bundle"
        else:
            bundle_timeout = min(fetch_timeout, remaining_seconds)
            if market == "cn":
                bundle_provider_name = "fundamental_bundle"
                bundle_payload, bundle_err_msg, bundle_ms = self._run_with_retry(
                    lambda: self._fundamental_adapter.get_fundamental_bundle(stock_code),
                    bundle_timeout,
                    "fundamental_bundle",
                )
                _consume_budget(bundle_ms)
                if not isinstance(bundle_payload, dict):
                    bundle_status = "failed"
                    bundle_payload = {}
                    bundle_errors = ["fundamental_bundle failed"]
                    if bundle_err_msg:
                        bundle_errors.append(bundle_err_msg)
                else:
                    bundle_status = str(bundle_payload.get("status", "not_supported"))
                    bundle_errors = [bundle_err_msg] if bundle_err_msg else []
            elif market == "us":
                bundle_provider_name = "us_fundamental_bundle"
                bundle_payload, bundle_err_msg, bundle_ms = self._run_with_retry(
                    lambda: self._us_fundamental_adapter.get_fundamental_bundle(stock_code),
                    bundle_timeout,
                    "us_fundamental_bundle",
                )
                _consume_budget(bundle_ms)
                if not isinstance(bundle_payload, dict):
                    bundle_status = "failed"
                    bundle_payload = {}
                    bundle_errors = ["us_fundamental_bundle failed"]
                    if bundle_err_msg:
                        bundle_errors.append(bundle_err_msg)
                else:
                    bundle_status = str(bundle_payload.get("status", "not_supported"))
                    bundle_errors = [bundle_err_msg] if bundle_err_msg else []

                # SEC gives filings + reported growth, but no valuation multiples.
                # yfinance fills PE/PS/PEG/margins/analyst targets.  Only spend the
                # extra call when there is real budget left, or when SEC failed.
                should_enrich = (
                    bundle_status not in ("ok", "partial")
                    or remaining_seconds >= 2.0
                )
                if should_enrich and remaining_seconds > 0.5:
                    yf_payload, yf_err, yf_ms = self._run_with_retry(
                        lambda: self._us_yfinance_adapter.get_fundamental_bundle(stock_code),
                        min(fetch_timeout, remaining_seconds),
                        "us_yfinance_fundamental_bundle",
                    )
                    _consume_budget(yf_ms)
                    bundle_ms += yf_ms
                    if isinstance(yf_payload, dict):
                        bundle_payload = merge_fundamental_bundles(bundle_payload, yf_payload)
                        bundle_status = str(bundle_payload.get("status") or bundle_status)
                    if yf_err:
                        bundle_errors.append(yf_err)
            else:
                bundle_provider_name = "hk_fundamental_bundle"
                bundle_payload, bundle_err_msg, bundle_ms = self._run_with_retry(
                    lambda: self._hk_fundamental_adapter.get_fundamental_bundle(stock_code),
                    bundle_timeout,
                    "hk_fundamental_bundle",
                )
                _consume_budget(bundle_ms)
                if not isinstance(bundle_payload, dict):
                    bundle_status = "failed"
                    bundle_payload = {}
                    bundle_errors = ["hk_fundamental_bundle failed"]
                    if bundle_err_msg:
                        bundle_errors.append(bundle_err_msg)
                else:
                    bundle_status = str(bundle_payload.get("status", "not_supported"))
                    bundle_errors = [bundle_err_msg] if bundle_err_msg else []

        bundle_chain = self._normalize_source_chain(
            bundle_payload.get("source_chain", []),
            bundle_provider_name,
            bundle_status,
            bundle_ms,
        ) if isinstance(bundle_payload, dict) else self._normalize_source_chain(
            None,
            bundle_provider_name,
            bundle_status,
            bundle_ms,
        )
        growth_payload = bundle_payload.get("growth", {}) if isinstance(bundle_payload, dict) else {}
        earnings_payload = bundle_payload.get("earnings", {}) if isinstance(bundle_payload, dict) else {}
        institution_payload = bundle_payload.get("institution", {}) if isinstance(bundle_payload, dict) else {}
        adapter_errors = list(bundle_payload.get("errors", [])) if isinstance(bundle_payload, dict) else []
        adapter_errors.extend(bundle_errors)

        # 把 yfinance 的估值倍数补进 valuation 块：美股实时行情通常没有 PE/PB，
        # 只靠 realtime_quote 会让提示词里的"估值"一栏长期为空。
        bundle_valuation = bundle_payload.get("valuation", {}) if isinstance(bundle_payload, dict) else {}
        if isinstance(bundle_valuation, dict) and bundle_valuation:
            valuation_block = result_ctx.get("valuation") or {}
            valuation_data = dict(valuation_block.get("data") or {})
            for key, value in bundle_valuation.items():
                if valuation_data.get(key) is None and value is not None:
                    valuation_data[key] = value
            valuation_block["data"] = valuation_data
            if self._has_meaningful_payload(valuation_data):
                valuation_block["status"] = "ok"
                valuation_block["coverage"] = {"status": "ok"}
            result_ctx["valuation"] = valuation_block

        growth_status = self._infer_block_status(growth_payload, bundle_status)
        earnings_status = self._infer_block_status(earnings_payload, bundle_status)
        institution_status = self._infer_block_status(institution_payload, bundle_status)

        result_ctx["growth"] = self._build_fundamental_block(
            growth_status,
            growth_payload,
            bundle_chain,
            adapter_errors,
        )
        result_ctx["earnings"] = self._build_fundamental_block(
            earnings_status,
            earnings_payload,
            bundle_chain,
            adapter_errors,
        )
        result_ctx["institution"] = self._build_fundamental_block(
            institution_status,
            institution_payload,
            bundle_chain,
            adapter_errors,
        )

        # capital flow
        if is_etf:
            result_ctx["capital_flow"] = self._build_fundamental_block(
                "not_supported",
                {},
                [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
                ["etf not fully supported"],
            )
            result_ctx["dragon_tiger"] = self._build_fundamental_block(
                "not_supported",
                {},
                [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
                ["etf not fully supported"],
            )
            result_ctx["boards"] = self._build_fundamental_block(
                "not_supported",
                {},
                [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
                ["etf not fully supported"],
            )
            result_ctx["status"] = "partial"
        else:
            capital_flow_budget = min(fetch_timeout, remaining_seconds)
            capital_flow_start = time.time()
            result_ctx["capital_flow"] = self.get_capital_flow_context(
                stock_code,
                budget_seconds=capital_flow_budget,
            )
            _consume_budget(int((time.time() - capital_flow_start) * 1000))

            dragon_tiger_budget = min(fetch_timeout, remaining_seconds)
            dragon_tiger_start = time.time()
            result_ctx["dragon_tiger"] = self.get_dragon_tiger_context(
                stock_code,
                budget_seconds=dragon_tiger_budget,
            )
            _consume_budget(int((time.time() - dragon_tiger_start) * 1000))

            result_ctx["boards"] = self.get_board_context(
                stock_code,
                budget_seconds=min(fetch_timeout, remaining_seconds),
            )

        block_statuses = {
            "valuation": result_ctx["valuation"].get("status", "not_supported"),
            "growth": result_ctx["growth"].get("status", "not_supported"),
            "earnings": result_ctx["earnings"].get("status", "not_supported"),
            "institution": result_ctx["institution"].get("status", "not_supported"),
            "capital_flow": result_ctx["capital_flow"].get("status", "not_supported"),
            "dragon_tiger": result_ctx["dragon_tiger"].get("status", "not_supported"),
            "boards": result_ctx["boards"].get("status", "not_supported"),
        }
        result_ctx["coverage"] = block_statuses
        logger.info(
            "[基本面] %s(%s) coverage=%s",
            stock_code,
            market,
            block_statuses,
        )
        if market == "us" and not any(
            block_statuses.get(block) in ("ok", "partial")
            for block in ("valuation", "growth", "earnings", "institution")
        ):
            logger.warning(
                "[基本面] %s 美股基本面全部为空（SEC/yfinance 均失败或超时）；"
                "请检查 FUNDAMENTAL_STAGE_TIMEOUT_SECONDS / FUNDAMENTAL_FETCH_TIMEOUT_SECONDS 与网络",
                stock_code,
            )
        for block in (
            "valuation",
            "growth",
            "earnings",
            "institution",
            "capital_flow",
            "dragon_tiger",
            "boards",
        ):
            result_ctx["errors"].extend(result_ctx[block].get("errors", []))
            result_ctx["source_chain"].extend(result_ctx[block].get("source_chain", []))

        if is_etf:
            # Keep ETF downgrade semantics for overall status even when valuation is available.
            result_ctx["status"] = (
                "not_supported" if all(value == "not_supported" for value in block_statuses.values()) else "partial"
            )
        elif all(value == "not_supported" for value in block_statuses.values()):
            result_ctx["status"] = "not_supported"
        elif (
            "failed" in block_statuses.values()
            or "partial" in block_statuses.values()
            or "not_supported" in block_statuses.values()
        ):
            result_ctx["status"] = "partial"
        else:
            result_ctx["status"] = "ok"

        result_ctx["elapsed_ms"] = int((time.time() - start_ts) * 1000)
        if cache_ttl > 0 and self._should_cache_fundamental_context(result_ctx):
            with self._fundamental_cache_lock:
                self._fundamental_cache[cache_key] = {
                    "ts": time.time(),
                    "context": result_ctx,
                }
            self._prune_fundamental_cache(cache_ttl, cache_max_entries)
        return result_ctx

    def get_capital_flow_context(self, stock_code: str, budget_seconds: Optional[float] = None) -> Dict[str, Any]:
        """资金流向块（fail-open）。"""
        from src.config import get_config

        config = get_config()
        stock_code = normalize_stock_code(stock_code)
        timeout = float(budget_seconds if budget_seconds is not None else config.fundamental_fetch_timeout_seconds)
        if _market_tag(stock_code) != "cn" or _is_etf_code(stock_code):
            return self._build_fundamental_block(
                "not_supported",
                {},
                [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
                ["not supported"],
            )

        if timeout <= 0:
            return self._build_fundamental_block(
                "failed",
                {},
                [{"provider": "fundamental_pipeline", "result": "failed", "duration_ms": 0}],
                ["fundamental stage timeout"],
            )
        payload, err, cost_ms = self._run_with_retry(
            lambda: self._fundamental_adapter.get_capital_flow(stock_code),
            timeout,
            "capital_flow",
        )
        if not isinstance(payload, dict):
            return self._build_fundamental_block(
                "failed",
                {},
                [{"provider": "fundamental_pipeline", "result": "failed", "duration_ms": cost_ms}],
                [err or "capital_flow failed"],
            )

        stock_flow = payload.get("stock_flow") or {}
        sector_rankings = payload.get("sector_rankings") or {}
        has_stock_flow = False
        if isinstance(stock_flow, dict):
            has_stock_flow = any(v is not None for v in stock_flow.values())
        has_sector_rankings = bool(sector_rankings.get("top")) or bool(sector_rankings.get("bottom"))
        adapter_status = str(payload.get("status", "not_supported"))
        if has_stock_flow or has_sector_rankings:
            capital_flow_status = "ok"
        elif adapter_status == "not_supported":
            capital_flow_status = "not_supported"
        else:
            capital_flow_status = "partial"

        return self._build_fundamental_block(
            capital_flow_status,
            {
                "stock_flow": payload.get("stock_flow", {}),
                "sector_rankings": payload.get("sector_rankings", {}),
            },
            self._normalize_source_chain(
                payload.get("source_chain", []),
                "capital_flow",
                capital_flow_status,
                cost_ms,
            ),
            list(payload.get("errors", [])) + ([err] if err else []),
        )

    def get_dragon_tiger_context(self, stock_code: str, budget_seconds: Optional[float] = None) -> Dict[str, Any]:
        """龙虎榜块（fail-open）。"""
        from src.config import get_config

        config = get_config()
        stock_code = normalize_stock_code(stock_code)
        timeout = float(budget_seconds if budget_seconds is not None else config.fundamental_fetch_timeout_seconds)
        if _market_tag(stock_code) != "cn" or _is_etf_code(stock_code):
            return self._build_fundamental_block(
                "not_supported",
                {},
                [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
                ["not supported"],
            )

        if timeout <= 0:
            return self._build_fundamental_block(
                "failed",
                {},
                [{"provider": "fundamental_pipeline", "result": "failed", "duration_ms": 0}],
                ["fundamental stage timeout"],
            )
        payload, err, cost_ms = self._run_with_retry(
            lambda: self._fundamental_adapter.get_dragon_tiger_flag(stock_code),
            timeout,
            "dragon_tiger",
        )
        if not isinstance(payload, dict):
            return self._build_fundamental_block(
                "failed",
                {},
                [{"provider": "fundamental_pipeline", "result": "failed", "duration_ms": cost_ms}],
                [err or "dragon_tiger failed"],
            )
        return self._build_fundamental_block(
            (payload.get("status") if isinstance(payload.get("status"), str) else "partial"),
            {
                "is_on_list": bool(payload.get("is_on_list", False)),
                "recent_count": int(payload.get("recent_count", 0)),
                "latest_date": payload.get("latest_date"),
            },
            self._normalize_source_chain(
                payload.get("source_chain", []),
                "dragon_tiger",
                str(payload.get("status", "ok")),
                cost_ms,
            ),
            list(payload.get("errors", [])) + ([err] if err else []),
        )

    def get_board_context(self, stock_code: str, budget_seconds: Optional[float] = None) -> Dict[str, Any]:
        """板块榜单块（fail-open）。"""
        from src.config import get_config

        config = get_config()
        stock_code = normalize_stock_code(stock_code)
        timeout = float(budget_seconds if budget_seconds is not None else config.fundamental_fetch_timeout_seconds)
        if _market_tag(stock_code) != "cn" or _is_etf_code(stock_code):
            return self._build_fundamental_block(
                "not_supported",
                {},
                [{"provider": "fundamental_pipeline", "result": "not_supported", "duration_ms": 0}],
                ["not supported"],
            )

        if timeout <= 0:
            return self._build_fundamental_block(
                "failed",
                {},
                [{"provider": "fundamental_pipeline", "result": "failed", "duration_ms": 0}],
                ["fundamental stage timeout"],
            )

        def task() -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], str]:
            return self._get_sector_rankings_with_meta(5)

        rankings, err, cost_ms = self._run_with_retry(task, timeout, "boards")
        if isinstance(rankings, tuple) and len(rankings) == 4:
            top, bottom, chain, chain_error = rankings
            if chain_error and not err:
                err = chain_error
            if not top and not bottom:
                return self._build_fundamental_block(
                    "failed",
                    {},
                    chain if chain else [{"provider": "sector_rankings", "result": "failed", "duration_ms": cost_ms}],
                    [err or "boards empty from all sources"],
                )
            board_status = "ok" if top and bottom else "partial"
            return self._build_fundamental_block(
                board_status,
                {"top": top or [], "bottom": bottom or []},
                chain if chain else self._normalize_source_chain(
                    ["sector_rankings"],
                    "boards",
                    board_status,
                    cost_ms,
                ),
                [err] if err else [],
            )

        return self._build_fundamental_block(
            "failed",
            {},
            [{"provider": "sector_rankings", "result": "failed", "duration_ms": cost_ms}],
            [err or "boards failed"],
        )

    def _get_sector_rankings_with_meta(
        self,
        n: int = 5,
    ) -> Tuple[List[Dict], List[Dict], List[Dict[str, Any]], str]:
        """Get sector rankings with ordered fallback chain metadata."""
        # Keep this list intentionally constrained to stable sector-capable providers.
        # AkshareFetcher internally handles EM -> Sina fallback.
        fetcher_order = ["AkshareFetcher", "TushareFetcher", "EfinanceFetcher"]
        source_chain: List[Dict[str, Any]] = []
        last_error = ""

        for fetcher_name in fetcher_order:
            fetcher = next((f for f in self._fetchers if f.name == fetcher_name), None)
            if fetcher is None:
                source_chain.append(
                    {
                        "provider": fetcher_name,
                        "result": "not_available",
                        "duration_ms": 0,
                        "error": "fetcher not registered",
                    }
                )
                last_error = f"{fetcher_name} not registered"
                continue

            start = time.time()
            try:
                data = fetcher.get_sector_rankings(n)
                duration_ms = int((time.time() - start) * 1000)
                if data and data[0] is not None and data[1] is not None:
                    source_chain.append(
                        {
                            "provider": fetcher.name,
                            "result": "ok",
                            "duration_ms": duration_ms,
                        }
                    )
                    logger.info(f"[{fetcher.name}] 获取板块排行成功")
                    return data[0], data[1], source_chain, ""

                last_error = f"{fetcher.name}返回空结果"
                source_chain.append(
                    {
                        "provider": fetcher.name,
                        "result": "empty",
                        "duration_ms": duration_ms,
                        "error": last_error,
                    }
                )
            except Exception as e:
                error_type, error_reason = summarize_exception(e)
                last_error = f"{fetcher.name} ({error_type}) {error_reason}"
                duration_ms = int((time.time() - start) * 1000)
                source_chain.append(
                    {
                        "provider": fetcher.name,
                        "result": "failed",
                        "duration_ms": duration_ms,
                        "error": error_reason,
                    }
                )
                logger.warning(f"[{fetcher.name}] 获取板块排行失败: {error_reason}")

        return [], [], source_chain, last_error

    def get_sector_rankings(self, n: int = 5) -> Tuple[List[Dict], List[Dict]]:
        """获取板块涨跌榜（自动切换数据源）"""
        # 按需求固定回退顺序：Akshare(EM) -> Akshare(Sina) -> Tushare -> Efinance
        top, bottom, _, last_error = self._get_sector_rankings_with_meta(n)
        if top or bottom:
            return top, bottom
        logger.warning(f"[板块排行] 所有数据源均失败，最终错误: {last_error}")
        return [], []
