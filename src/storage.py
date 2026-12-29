# -*- coding: utf-8 -*-
"""
===================================
A股自选股智能分析系统 - 存储层
===================================

职责：
1. 管理 SQLite 数据库连接（单例模式）
2. 定义 ORM 数据模型
3. 提供数据存取接口
4. 实现智能更新逻辑（断点续传）
"""

import atexit
from contextlib import contextmanager
import hashlib
import json
import logging
import re
import time
from datetime import datetime, date, timedelta
from typing import Optional, List, Dict, Any, TYPE_CHECKING, Tuple, Callable, TypeVar

import pandas as pd
from sqlalchemy import (
    create_engine,
    Column,
    String,
    Float,
    Boolean,
    Date,
    DateTime,
    Integer,
    ForeignKey,
    Index,
    UniqueConstraint,
    Text,
    select,
    and_,
    or_,
    delete,
    desc,
    event,
    func,
    inspect,
    text,
)
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import (
    declarative_base,
    sessionmaker,
    Session,
)
from sqlalchemy.exc import IntegrityError, OperationalError

from src.config import get_config
from src.utils.log_redact import mask_database_url

logger = logging.getLogger(__name__)
T = TypeVar("T")

# PostgreSQL 会严格校验 VARCHAR 长度，SQLite 不会。凡是值来自行情源或模型输出、
# 长度不可控的文本列（股票全名、新闻标题、搜索词、模型判断），一律用 TEXT，
# 从根上避免 "value too long for type character varying(N)" 把整条记录顶掉。
#
# 仍然保留 VARCHAR 的列只存我们自己生成的短码（code/source/dimension/...），
# 写入前统一按【模型里声明的真实列宽】截断，避免常量与列宽漂移。


def _column_text_limit(model: Any, column_name: str) -> Optional[int]:
    """返回列宽；TEXT 列返回 None。"""
    column = model.__table__.c.get(column_name)
    if column is None:
        return None
    length = getattr(column.type, "length", None)
    return int(length) if length else None


def _clip_to_column(model: Any, column_name: str, value: Optional[Any]) -> Optional[str]:
    """按列宽截断文本；None 原样返回，TEXT 列不截断。"""
    if value is None:
        return None
    text = str(value)
    limit = _column_text_limit(model, column_name)
    return text if limit is None else text[:limit]


# SQLAlchemy ORM 基类
Base = declarative_base()

if TYPE_CHECKING:
    from src.search_service import SearchResponse


# === 数据模型定义 ===

class StockDaily(Base):
    """
    股票日线数据模型
    
    存储每日行情数据和计算的技术指标
    支持多股票、多日期的唯一约束
    """
    __tablename__ = 'stock_daily'
    
    # 主键
    id = Column(Integer, primary_key=True, autoincrement=True)
    
    # 股票代码（如 600519, 000001）
    code = Column(String(32), nullable=False, index=True)
    
    # 交易日期
    date = Column(Date, nullable=False, index=True)
    
    # OHLC 数据
    open = Column(Float)
    high = Column(Float)
    low = Column(Float)
    close = Column(Float)
    
    # 成交数据
    volume = Column(Float)  # 成交量（股）
    amount = Column(Float)  # 成交额（元）
    pct_chg = Column(Float)  # 涨跌幅（%）
    
    # 技术指标
    ma5 = Column(Float)
    ma10 = Column(Float)
    ma20 = Column(Float)
    volume_ratio = Column(Float)  # 量比
    
    # 数据来源
    data_source = Column(String(50))  # 记录数据来源（如 AkshareFetcher）
    
    # 更新时间
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)
    
    # 唯一约束：同一股票同一日期只能有一条数据
    __table_args__ = (
        UniqueConstraint('code', 'date', name='uix_code_date'),
        Index('ix_code_date', 'code', 'date'),
    )
    
    def __repr__(self):
        return f"<StockDaily(code={self.code}, date={self.date}, close={self.close})>"
    
    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return {
            'code': self.code,
            'date': self.date,
            'open': self.open,
            'high': self.high,
            'low': self.low,
            'close': self.close,
            'volume': self.volume,
            'amount': self.amount,
            'pct_chg': self.pct_chg,
            'ma5': self.ma5,
            'ma10': self.ma10,
            'ma20': self.ma20,
            'volume_ratio': self.volume_ratio,
            'data_source': self.data_source,
        }


class NewsIntel(Base):
    """
    新闻情报数据模型

    存储搜索到的新闻情报条目，用于后续分析与查询
    """
    __tablename__ = 'news_intel'

    id = Column(Integer, primary_key=True, autoincrement=True)

    # 关联用户查询操作
    query_id = Column(String(64), index=True)

    # 股票信息
    code = Column(String(32), nullable=False, index=True)
    name = Column(Text)

    # 搜索上下文
    dimension = Column(String(32), index=True)  # latest_news / risk_check / earnings / market_analysis / industry
    query = Column(Text)
    provider = Column(String(32), index=True)

    # 新闻内容
    title = Column(Text, nullable=False)
    snippet = Column(Text)
    url = Column(String(1000), nullable=False)
    source = Column(String(100))
    published_date = Column(DateTime, index=True)

    # 入库时间
    fetched_at = Column(DateTime, default=datetime.now, index=True)
    query_source = Column(String(32), index=True)  # bot/web/cli/system
    requester_platform = Column(String(20))
    requester_user_id = Column(String(64))
    requester_user_name = Column(String(64))
    requester_chat_id = Column(String(64))
    requester_message_id = Column(String(64))
    requester_query = Column(String(255))

    __table_args__ = (
        UniqueConstraint('url', name='uix_news_url'),
        Index('ix_news_code_pub', 'code', 'published_date'),
    )

    def __repr__(self) -> str:
        return f"<NewsIntel(code={self.code}, title={self.title[:20]}...)>"


class FundamentalSnapshot(Base):
    """
    基本面上下文快照（P0 write-only）。

    仅用于写入，主链路不依赖读取该表，便于后续回测/画像扩展。
    """
    __tablename__ = 'fundamental_snapshot'

    id = Column(Integer, primary_key=True, autoincrement=True)
    query_id = Column(String(64), nullable=False, index=True)
    code = Column(String(32), nullable=False, index=True)
    payload = Column(Text, nullable=False)
    source_chain = Column(Text)
    coverage = Column(Text)
    created_at = Column(DateTime, default=datetime.now, index=True)

    __table_args__ = (
        Index('ix_fundamental_snapshot_query_code', 'query_id', 'code'),
        Index('ix_fundamental_snapshot_created', 'created_at'),
    )

    def __repr__(self) -> str:
        return f"<FundamentalSnapshot(query_id={self.query_id}, code={self.code})>"


class AnalysisHistory(Base):
    """
    分析结果历史记录模型

    保存每次分析结果，支持按 query_id/股票代码检索
    """
    __tablename__ = 'analysis_history'

    id = Column(Integer, primary_key=True, autoincrement=True)

    # 关联查询链路
    query_id = Column(String(64), index=True)

    # 股票信息
    code = Column(String(32), nullable=False, index=True)
    name = Column(Text)
    report_type = Column(String(16), index=True)

    # 核心结论
    sentiment_score = Column(Integer)
    operation_advice = Column(Text)
    trend_prediction = Column(Text)
    analysis_summary = Column(Text)

    # 详细数据
    raw_result = Column(Text)
    news_content = Column(Text)
    context_snapshot = Column(Text)

    # 狙击点位（用于回测）
    ideal_buy = Column(Float)
    secondary_buy = Column(Float)
    stop_loss = Column(Float)
    take_profit = Column(Float)

    # 策略关联（用于策略级回测与校准）
    strategy_id = Column(String(64), index=True)

    created_at = Column(DateTime, default=datetime.now, index=True)

    __table_args__ = (
        Index('ix_analysis_code_time', 'code', 'created_at'),
    )

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return {
            'id': self.id,
            'query_id': self.query_id,
            'code': self.code,
            'name': self.name,
            'report_type': self.report_type,
            'sentiment_score': self.sentiment_score,
            'operation_advice': self.operation_advice,
            'trend_prediction': self.trend_prediction,
            'analysis_summary': self.analysis_summary,
            'raw_result': self.raw_result,
            'news_content': self.news_content,
            'context_snapshot': self.context_snapshot,
            'strategy_id': self.strategy_id,
            'ideal_buy': self.ideal_buy,
            'secondary_buy': self.secondary_buy,
            'stop_loss': self.stop_loss,
            'take_profit': self.take_profit,
            'created_at': self.created_at.isoformat() if self.created_at else None,
        }


class BacktestResult(Base):
    """单条分析记录的回测结果。"""

    __tablename__ = 'backtest_results'

    id = Column(Integer, primary_key=True, autoincrement=True)

    analysis_history_id = Column(
        Integer,
        ForeignKey('analysis_history.id'),
        nullable=False,
        index=True,
    )

    # 冗余字段，便于按股票筛选
    code = Column(String(32), nullable=False, index=True)
    analysis_date = Column(Date, index=True)

    # 回测参数
    eval_window_days = Column(Integer, nullable=False, default=10)
    engine_version = Column(String(16), nullable=False, default='v1')

    # 状态
    eval_status = Column(String(20), nullable=False, default='pending')
    evaluated_at = Column(DateTime, default=datetime.now, index=True)

    # 建议快照（避免未来分析字段变化导致回测不可解释）
    operation_advice = Column(Text)
    position_recommendation = Column(String(8))  # long/cash

    # 校准前的原始判断：用于对比"校准到底有没有提升准确率"
    raw_operation_advice = Column(Text)
    raw_direction_expected = Column(String(16))
    raw_direction_correct = Column(Boolean, nullable=True)

    # 校准器会给出的建议（暂停时也记录），作为影子对照
    calibration_arm_operation_advice = Column(Text)
    calibration_arm_direction_expected = Column(String(16))
    calibration_arm_direction_correct = Column(Boolean, nullable=True)

    # 策略关联（从 AnalysisHistory 冗余，便于 strategy 维度聚合）
    strategy_id = Column(String(64), index=True)

    # 价格与收益
    start_price = Column(Float)
    end_close = Column(Float)
    max_high = Column(Float)
    min_low = Column(Float)
    stock_return_pct = Column(Float)

    # 方向与结果
    direction_expected = Column(String(16))  # up/down/not_down/not_up/flat
    direction_correct = Column(Boolean, nullable=True)
    outcome = Column(String(16))  # win/loss/neutral

    # 目标价命中（仅 long 且配置了止盈/止损时有意义）
    stop_loss = Column(Float)
    take_profit = Column(Float)
    hit_stop_loss = Column(Boolean)
    hit_take_profit = Column(Boolean)
    first_hit = Column(String(16))  # take_profit/stop_loss/ambiguous/neither/not_applicable
    first_hit_date = Column(Date)
    first_hit_trading_days = Column(Integer)

    # 模拟执行（long-only）
    simulated_entry_price = Column(Float)
    simulated_exit_price = Column(Float)
    simulated_exit_reason = Column(String(24))  # stop_loss/take_profit/window_end/cash/ambiguous_stop_loss
    simulated_return_pct = Column(Float)  # 扣成本后的净收益
    simulated_return_pct_gross = Column(Float)

    # 路径指标：窗口内最大浮盈/浮亏（long）
    mfe_pct = Column(Float)
    mae_pct = Column(Float)
    days_to_mfe = Column(Integer)
    days_to_mae = Column(Integer)

    # 基准对比（同窗口、收盘到收盘）
    benchmark_return_pct = Column(Float)
    excess_return_pct = Column(Float)

    # 评估窗口实际最后一根 K 线的日期（标签在该日收盘后才可得；个股缺行时晚于按日历推算的日期）
    window_end_date = Column(Date, nullable=True)

    __table_args__ = (
        UniqueConstraint(
            'analysis_history_id',
            'eval_window_days',
            'engine_version',
            name='uix_backtest_analysis_window_version',
        ),
        Index('ix_backtest_code_date', 'code', 'analysis_date'),
    )

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典，保持 API 与服务层序列化字段一致。"""
        return {
            "id": self.id,
            "analysis_history_id": self.analysis_history_id,
            "code": self.code,
            "analysis_date": self.analysis_date.isoformat() if self.analysis_date else None,
            "eval_window_days": self.eval_window_days,
            "engine_version": self.engine_version,
            "eval_status": self.eval_status,
            "evaluated_at": self.evaluated_at.isoformat() if self.evaluated_at else None,
            "operation_advice": self.operation_advice,
            "position_recommendation": self.position_recommendation,
            "raw_operation_advice": self.raw_operation_advice,
            "raw_direction_expected": self.raw_direction_expected,
            "raw_direction_correct": self.raw_direction_correct,
            "calibration_arm_operation_advice": self.calibration_arm_operation_advice,
            "calibration_arm_direction_expected": self.calibration_arm_direction_expected,
            "calibration_arm_direction_correct": self.calibration_arm_direction_correct,
            "strategy_id": self.strategy_id,
            "start_price": self.start_price,
            "end_close": self.end_close,
            "max_high": self.max_high,
            "min_low": self.min_low,
            "stock_return_pct": self.stock_return_pct,
            "direction_expected": self.direction_expected,
            "direction_correct": self.direction_correct,
            "outcome": self.outcome,
            "stop_loss": self.stop_loss,
            "take_profit": self.take_profit,
            "hit_stop_loss": self.hit_stop_loss,
            "hit_take_profit": self.hit_take_profit,
            "first_hit": self.first_hit,
            "first_hit_date": self.first_hit_date.isoformat() if self.first_hit_date else None,
            "first_hit_trading_days": self.first_hit_trading_days,
            "simulated_entry_price": self.simulated_entry_price,
            "simulated_exit_price": self.simulated_exit_price,
            "simulated_exit_reason": self.simulated_exit_reason,
            "simulated_return_pct": self.simulated_return_pct,
            "simulated_return_pct_gross": self.simulated_return_pct_gross,
            "mfe_pct": self.mfe_pct,
            "mae_pct": self.mae_pct,
            "days_to_mfe": self.days_to_mfe,
            "days_to_mae": self.days_to_mae,
            "benchmark_return_pct": self.benchmark_return_pct,
            "excess_return_pct": self.excess_return_pct,
            "window_end_date": self.window_end_date.isoformat() if self.window_end_date else None,
        }


class BacktestSummary(Base):
    """回测汇总指标（按股票或全局）。"""

    __tablename__ = 'backtest_summaries'

    id = Column(Integer, primary_key=True, autoincrement=True)

    scope = Column(String(16), nullable=False, index=True)  # overall/stock/strategy
    code = Column(String(64), index=True)

    eval_window_days = Column(Integer, nullable=False, default=10)
    engine_version = Column(String(16), nullable=False, default='v1')
    computed_at = Column(DateTime, default=datetime.now, index=True)

    # 计数
    total_evaluations = Column(Integer, default=0)
    completed_count = Column(Integer, default=0)
    insufficient_count = Column(Integer, default=0)
    long_count = Column(Integer, default=0)
    cash_count = Column(Integer, default=0)

    win_count = Column(Integer, default=0)
    loss_count = Column(Integer, default=0)
    neutral_count = Column(Integer, default=0)

    # 准确率/胜率
    direction_accuracy_pct = Column(Float)
    # 校准前原始判断的方向准确率，以及校准带来的提升（百分点）
    raw_direction_accuracy_pct = Column(Float)
    calibration_lift_pct = Column(Float)
    calibration_sample_count = Column(Integer, default=0)
    win_rate_pct = Column(Float)
    neutral_rate_pct = Column(Float)

    # 收益
    avg_stock_return_pct = Column(Float)
    avg_simulated_return_pct = Column(Float)
    avg_simulated_return_pct_gross = Column(Float)
    avg_mfe_pct = Column(Float)
    avg_mae_pct = Column(Float)
    avg_benchmark_return_pct = Column(Float)
    avg_excess_return_pct = Column(Float)
    excess_win_rate_pct = Column(Float)

    # 目标价触发统计（仅 long 且配置止盈/止损时统计）
    stop_loss_trigger_rate = Column(Float)
    take_profit_trigger_rate = Column(Float)
    ambiguous_rate = Column(Float)
    avg_days_to_first_hit = Column(Float)

    # 诊断字段（JSON 字符串）
    advice_breakdown_json = Column(Text)
    diagnostics_json = Column(Text)

    __table_args__ = (
        UniqueConstraint(
            'scope',
            'code',
            'eval_window_days',
            'engine_version',
            name='uix_backtest_summary_scope_code_window_version',
        ),
    )


class PortfolioAccount(Base):
    """Portfolio account metadata."""

    __tablename__ = 'portfolio_accounts'

    id = Column(Integer, primary_key=True, autoincrement=True)
    owner_id = Column(String(64), index=True)
    name = Column(String(64), nullable=False)
    broker = Column(String(64))
    market = Column(String(8), nullable=False, default='cn', index=True)  # cn/hk/us
    base_currency = Column(String(8), nullable=False, default='CNY')
    is_active = Column(Boolean, nullable=False, default=True, index=True)
    created_at = Column(DateTime, default=datetime.now, index=True)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    __table_args__ = (
        Index('ix_portfolio_account_owner_active', 'owner_id', 'is_active'),
    )


class PortfolioTrade(Base):
    """Executed trade events used as the source of truth for replay."""

    __tablename__ = 'portfolio_trades'

    id = Column(Integer, primary_key=True, autoincrement=True)
    account_id = Column(Integer, ForeignKey('portfolio_accounts.id'), nullable=False, index=True)
    trade_uid = Column(String(128))
    symbol = Column(String(16), nullable=False, index=True)
    market = Column(String(8), nullable=False, default='cn')
    currency = Column(String(8), nullable=False, default='CNY')
    trade_date = Column(Date, nullable=False, index=True)
    side = Column(String(8), nullable=False)  # buy/sell
    quantity = Column(Float, nullable=False)
    price = Column(Float, nullable=False)
    fee = Column(Float, default=0.0)
    tax = Column(Float, default=0.0)
    note = Column(String(255))
    dedup_hash = Column(String(64), index=True)
    created_at = Column(DateTime, default=datetime.now, index=True)

    __table_args__ = (
        UniqueConstraint('account_id', 'trade_uid', name='uix_portfolio_trade_uid'),
        UniqueConstraint('account_id', 'dedup_hash', name='uix_portfolio_trade_dedup_hash'),
        Index('ix_portfolio_trade_account_date', 'account_id', 'trade_date'),
    )


class PortfolioCashLedger(Base):
    """Cash in/out events."""

    __tablename__ = 'portfolio_cash_ledger'

    id = Column(Integer, primary_key=True, autoincrement=True)
    account_id = Column(Integer, ForeignKey('portfolio_accounts.id'), nullable=False, index=True)
    event_date = Column(Date, nullable=False, index=True)
    direction = Column(String(8), nullable=False)  # in/out
    amount = Column(Float, nullable=False)
    currency = Column(String(8), nullable=False, default='CNY')
    note = Column(String(255))
    created_at = Column(DateTime, default=datetime.now, index=True)

    __table_args__ = (
        Index('ix_portfolio_cash_account_date', 'account_id', 'event_date'),
    )


class PortfolioCorporateAction(Base):
    """Corporate actions that impact cash or share quantity."""

    __tablename__ = 'portfolio_corporate_actions'

    id = Column(Integer, primary_key=True, autoincrement=True)
    account_id = Column(Integer, ForeignKey('portfolio_accounts.id'), nullable=False, index=True)
    symbol = Column(String(16), nullable=False, index=True)
    market = Column(String(8), nullable=False, default='cn')
    currency = Column(String(8), nullable=False, default='CNY')
    effective_date = Column(Date, nullable=False, index=True)
    action_type = Column(String(24), nullable=False)  # cash_dividend/split_adjustment
    cash_dividend_per_share = Column(Float)
    split_ratio = Column(Float)
    note = Column(String(255))
    created_at = Column(DateTime, default=datetime.now, index=True)

    __table_args__ = (
        Index('ix_portfolio_ca_account_date', 'account_id', 'effective_date'),
    )


class PortfolioPosition(Base):
    """Latest replayed position snapshot for each symbol in one account."""

    __tablename__ = 'portfolio_positions'

    id = Column(Integer, primary_key=True, autoincrement=True)
    account_id = Column(Integer, ForeignKey('portfolio_accounts.id'), nullable=False, index=True)
    cost_method = Column(String(8), nullable=False, default='fifo')
    symbol = Column(String(16), nullable=False, index=True)
    market = Column(String(8), nullable=False, default='cn')
    currency = Column(String(8), nullable=False, default='CNY')
    quantity = Column(Float, nullable=False, default=0.0)
    avg_cost = Column(Float, nullable=False, default=0.0)
    total_cost = Column(Float, nullable=False, default=0.0)
    last_price = Column(Float)
    market_value_base = Column(Float)
    unrealized_pnl_base = Column(Float)
    valuation_currency = Column(String(8), nullable=False, default='CNY')
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now, index=True)

    __table_args__ = (
        UniqueConstraint(
            'account_id',
            'symbol',
            'market',
            'currency',
            'cost_method',
            name='uix_portfolio_position_account_symbol_market_currency',
        ),
    )


class PortfolioPositionLot(Base):
    """Lot-level remaining quantities used by FIFO replay."""

    __tablename__ = 'portfolio_position_lots'

    id = Column(Integer, primary_key=True, autoincrement=True)
    account_id = Column(Integer, ForeignKey('portfolio_accounts.id'), nullable=False, index=True)
    cost_method = Column(String(8), nullable=False, default='fifo')
    symbol = Column(String(16), nullable=False, index=True)
    market = Column(String(8), nullable=False, default='cn')
    currency = Column(String(8), nullable=False, default='CNY')
    open_date = Column(Date, nullable=False, index=True)
    remaining_quantity = Column(Float, nullable=False, default=0.0)
    unit_cost = Column(Float, nullable=False, default=0.0)
    source_trade_id = Column(Integer, ForeignKey('portfolio_trades.id'))
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now, index=True)

    __table_args__ = (
        Index('ix_portfolio_lot_account_symbol', 'account_id', 'symbol'),
    )


class PortfolioDailySnapshot(Base):
    """Daily account snapshot generated by read-time replay."""

    __tablename__ = 'portfolio_daily_snapshots'

    id = Column(Integer, primary_key=True, autoincrement=True)
    account_id = Column(Integer, ForeignKey('portfolio_accounts.id'), nullable=False, index=True)
    snapshot_date = Column(Date, nullable=False, index=True)
    cost_method = Column(String(8), nullable=False, default='fifo')  # fifo/avg
    base_currency = Column(String(8), nullable=False, default='CNY')
    total_cash = Column(Float, nullable=False, default=0.0)
    total_market_value = Column(Float, nullable=False, default=0.0)
    total_equity = Column(Float, nullable=False, default=0.0)
    unrealized_pnl = Column(Float, nullable=False, default=0.0)
    realized_pnl = Column(Float, nullable=False, default=0.0)
    fee_total = Column(Float, nullable=False, default=0.0)
    tax_total = Column(Float, nullable=False, default=0.0)
    fx_stale = Column(Boolean, nullable=False, default=False)
    payload = Column(Text)
    created_at = Column(DateTime, default=datetime.now, index=True)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    __table_args__ = (
        UniqueConstraint(
            'account_id',
            'snapshot_date',
            'cost_method',
            name='uix_portfolio_snapshot_account_date_method',
        ),
    )


class PortfolioFxRate(Base):
    """Cached FX rates used for cross-currency portfolio conversion."""

    __tablename__ = 'portfolio_fx_rates'

    id = Column(Integer, primary_key=True, autoincrement=True)
    from_currency = Column(String(8), nullable=False, index=True)
    to_currency = Column(String(8), nullable=False, index=True)
    rate_date = Column(Date, nullable=False, index=True)
    rate = Column(Float, nullable=False)
    source = Column(String(32), nullable=False, default='manual')
    is_stale = Column(Boolean, nullable=False, default=False)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    __table_args__ = (
        UniqueConstraint(
            'from_currency',
            'to_currency',
            'rate_date',
            name='uix_portfolio_fx_pair_date',
        ),
    )


class ConversationMessage(Base):
    """
    Agent 对话历史记录表
    """
    __tablename__ = 'conversation_messages'

    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(String(100), index=True, nullable=False)
    role = Column(String(20), nullable=False)  # user, assistant, system
    content = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.now, index=True)


class LLMUsage(Base):
    """One row per litellm.completion() call — token-usage audit log."""

    __tablename__ = 'llm_usage'

    id = Column(Integer, primary_key=True, autoincrement=True)
    # 'analysis' | 'agent' | 'market_review'
    call_type = Column(String(32), nullable=False, index=True)
    model = Column(String(128), nullable=False)
    stock_code = Column(String(16), nullable=True)
    prompt_tokens = Column(Integer, nullable=False, default=0)
    completion_tokens = Column(Integer, nullable=False, default=0)
    total_tokens = Column(Integer, nullable=False, default=0)
    called_at = Column(DateTime, default=datetime.now, index=True)


class SentinelAlertLog(Base):
    """美股盘中哨兵每条提醒的事实记录（只记录、不参与任何判断），见 docs/signal-ledger.md。"""

    __tablename__ = 'sentinel_alert_log'

    id = Column(Integer, primary_key=True, autoincrement=True)
    triggered_at_utc = Column(DateTime, index=True)  # 本轮哨兵时刻（UTC，naive 存储）
    trading_day = Column(String(10), index=True)  # 美东交易日 YYYY-MM-DD
    symbol = Column(String(32), nullable=False, index=True)
    kind = Column(String(32), nullable=False, index=True)
    sub_kind = Column(String(32))
    price = Column(Float)
    message = Column(Text)  # 发送前的提醒原文
    details_json = Column(Text)
    watch_before_json = Column(Text)
    trail_before_json = Column(Text)
    trigger_level_origin = Column(String(16))  # analysis / bootstrap / unknown（仅入场提醒）
    source_query_id = Column(String(64), index=True)
    buttons_mode = Column(String(32))
    sent_with_keyboard = Column(Boolean, nullable=True)
    sent_broadcast = Column(Boolean, nullable=True)
    # 同一交易事件的多次发送尝试共用 event_id；record_only=True 表示只记录未推送的候选（如赔率不足被拒的买点）
    event_id = Column(String(16), nullable=True, index=True)
    attempt = Column(Integer, nullable=True)
    record_only = Column(Boolean, nullable=True)
    created_at = Column(DateTime, default=datetime.now)


def _install_postgres_read_write_handler(engine) -> None:
    """确保 PostgreSQL 连接可以写入。

    托管连接池（例如 Supabase 的 pooler）会在建立会话时下发
    ``default_transaction_read_only = on``，于是所有写入直接失败：
    ``cannot execute UPDATE/INSERT in a read-only transaction``。
    该值只是会话默认值，连接建立后可以显式关闭。

    这里只在检测到默认值为 on 时才发送 SET，正常数据库上等价于空操作。
    """
    if getattr(engine.dialect, "name", "") != "postgresql":
        return

    @event.listens_for(engine, "connect")
    def _enable_writes(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        previous_autocommit = getattr(dbapi_connection, "autocommit", False)
        try:
            dbapi_connection.autocommit = True
            cursor.execute("SHOW default_transaction_read_only")
            row = cursor.fetchone()
            if row and str(row[0]).strip().lower() == "on":
                cursor.execute("SET default_transaction_read_only = off")
                logger.warning(
                    "数据库会话默认只读（常见于托管连接池），已在连接建立时关闭以允许写入"
                )
        except Exception as exc:
            logger.debug("关闭 PostgreSQL 只读会话失败: %s", exc)
        finally:
            cursor.close()
            dbapi_connection.autocommit = previous_autocommit


class DatabaseManager:
    """
    数据库管理器 - 单例模式
    
    职责：
    1. 管理数据库连接池
    2. 提供 Session 上下文管理
    3. 封装数据存取操作
    """
    
    _instance: Optional['DatabaseManager'] = None
    _initialized: bool = False
    
    def __new__(cls, *args, **kwargs):
        """单例模式实现"""
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance
    
    def __init__(self, db_url: Optional[str] = None):
        """
        初始化数据库管理器
        
        Args:
            db_url: 数据库连接 URL（可选，默认从配置读取）
        """
        if getattr(self, '_initialized', False):
            return
        
        if db_url is None:
            config = get_config()
            db_url = config.get_db_url()
        else:
            config = get_config()

        self._sqlite_wal_enabled = bool(getattr(config, "sqlite_wal_enabled", True))
        self._sqlite_busy_timeout_ms = int(getattr(config, "sqlite_busy_timeout_ms", 5000) or 5000)
        self._sqlite_write_retry_max = max(1, int(getattr(config, "sqlite_write_retry_max", 3) or 3))
        self._sqlite_write_retry_base_delay = float(
            getattr(config, "sqlite_write_retry_base_delay", 0.2) or 0.2
        )

        engine_kwargs = {
            "echo": False,
            "pool_pre_ping": True,
        }
        if str(db_url).startswith("sqlite:"):
            engine_kwargs["connect_args"] = {
                "timeout": max(self._sqlite_busy_timeout_ms / 1000.0, 1.0),
            }
        
        # 创建数据库引擎
        self._engine = create_engine(db_url, **engine_kwargs)
        self._is_sqlite_engine = self._engine.url.get_backend_name() == "sqlite"
        self._sqlite_file_db = self._is_sqlite_engine and self._is_file_sqlite_database()
        if self._is_sqlite_engine:
            self._install_sqlite_pragma_handler(self._engine)
        else:
            _install_postgres_read_write_handler(self._engine)
        
        # 创建 Session 工厂
        self._SessionLocal = sessionmaker(
            bind=self._engine,
            autocommit=False,
            autoflush=False,
        )
        
        # 创建所有表
        Base.metadata.create_all(self._engine)
        self._run_schema_migrations()

        self._initialized = True
        logger.info("数据库初始化完成: %s", mask_database_url(db_url))

        # 注册退出钩子，确保程序退出时关闭数据库连接
        atexit.register(DatabaseManager._cleanup_engine, self._engine)
    
    @classmethod
    def get_instance(cls) -> 'DatabaseManager':
        """获取单例实例。

        首次初始化可能因为数据库尚未就绪（容器启动顺序、密码刚改完）而失败。
        此前的实现会留下一个 ``_initialized=False`` 的单例，之后所有请求都
        报“DatabaseManager 未正确初始化”，即使数据库已经恢复也只能重启进程。
        这里在未初始化时重试一次初始化，让数据库恢复后能自动可用。
        """
        if cls._instance is None:
            cls._instance = cls()
        elif not getattr(cls._instance, '_initialized', False):
            cls._instance.__init__()
        return cls._instance
    
    @classmethod
    def reset_instance(cls) -> None:
        """重置单例（用于测试）"""
        if cls._instance is not None:
            if hasattr(cls._instance, '_engine') and cls._instance._engine is not None:
                cls._instance._engine.dispose()
            cls._instance._initialized = False
            cls._instance = None

    @classmethod
    def _cleanup_engine(cls, engine) -> None:
        """
        清理数据库引擎（atexit 钩子）

        确保程序退出时关闭所有数据库连接，避免 ResourceWarning

        Args:
            engine: SQLAlchemy 引擎对象
        """
        try:
            if engine is not None:
                engine.dispose()
                logger.debug("数据库引擎已清理")
        except Exception as e:
            logger.warning(f"清理数据库引擎时出错: {e}")

    def _install_sqlite_pragma_handler(self, engine) -> None:
        """Install SQLite pragmas for better concurrency on every new connection."""
        if getattr(engine.dialect, "name", "") != "sqlite":
            return
        @event.listens_for(engine, "connect")
        def _set_sqlite_pragmas(dbapi_connection, _connection_record):
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute(f"PRAGMA busy_timeout={int(self._sqlite_busy_timeout_ms)}")
                cursor.execute("PRAGMA foreign_keys=ON")
                if self._sqlite_file_db and self._sqlite_wal_enabled:
                    cursor.execute("PRAGMA journal_mode=WAL")
                    cursor.execute("PRAGMA synchronous=NORMAL")
            except Exception as exc:
                logger.warning("初始化 SQLite PRAGMA 失败: %s", exc)
            finally:
                cursor.close()

    def _is_file_sqlite_database(self) -> bool:
        """Return True when the engine points to a file-backed SQLite database."""
        try:
            url_str = str(self._engine.url)
            if ":memory:" in url_str:
                return False
            # file-based SQLite URLs look like sqlite:///path or sqlite:////abs/path
            return url_str.startswith("sqlite:")
        except Exception:
            return False

    def _run_schema_migrations(self) -> None:
        """Apply small compatibility migrations missed by SQLAlchemy create_all."""
        additive_columns = {
            "analysis_history": [("strategy_id", "VARCHAR(64)")],
            "backtest_results": [
                ("strategy_id", "VARCHAR(64)"),
                ("raw_operation_advice", "VARCHAR(20)"),
                ("raw_direction_expected", "VARCHAR(16)"),
                ("raw_direction_correct", "BOOLEAN"),
                ("calibration_arm_operation_advice", "VARCHAR(20)"),
                ("calibration_arm_direction_expected", "VARCHAR(16)"),
                ("calibration_arm_direction_correct", "BOOLEAN"),
                ("simulated_return_pct_gross", "FLOAT"),
                ("mfe_pct", "FLOAT"),
                ("mae_pct", "FLOAT"),
                ("days_to_mfe", "INTEGER"),
                ("days_to_mae", "INTEGER"),
                ("benchmark_return_pct", "FLOAT"),
                ("excess_return_pct", "FLOAT"),
                ("window_end_date", "DATE"),
            ],
            "backtest_summaries": [
                ("raw_direction_accuracy_pct", "FLOAT"),
                ("calibration_lift_pct", "FLOAT"),
                ("calibration_sample_count", "INTEGER"),
                ("avg_simulated_return_pct_gross", "FLOAT"),
                ("avg_mfe_pct", "FLOAT"),
                ("avg_mae_pct", "FLOAT"),
                ("avg_benchmark_return_pct", "FLOAT"),
                ("avg_excess_return_pct", "FLOAT"),
                ("excess_win_rate_pct", "FLOAT"),
            ],
            "sentinel_alert_log": [
                ("event_id", "VARCHAR(16)"),
                ("attempt", "INTEGER"),
                ("record_only", "BOOLEAN"),
            ],
        }
        indexes = {
            "analysis_history": [("ix_analysis_history_strategy_id", "strategy_id")],
            "backtest_results": [("ix_backtest_results_strategy_id", "strategy_id")],
            "sentinel_alert_log": [("ix_sentinel_alert_log_event_id", "event_id")],
        }
        code_columns = (
            "stock_daily",
            "news_intel",
            "fundamental_snapshot",
            "analysis_history",
            "backtest_results",
        )
        # name 列最初是 VARCHAR(50)，美股长公司名（如
        # "Taiwan Semiconductor Manufacturing Company Ltd. ADR"，51 字符）会超长，
        # PostgreSQL 直接拒绝整条记录。这些列的值全部来自行情源或模型输出，
        # 长度没有上界，统一放宽为 TEXT。
        text_columns = {
            "news_intel": ("name", "title", "query"),
            "analysis_history": ("name", "operation_advice", "trend_prediction"),
            "backtest_results": (
                "operation_advice",
                "raw_operation_advice",
                "calibration_arm_operation_advice",
            ),
        }

        with self._engine.begin() as conn:
            inspector = inspect(conn)
            table_names = set(inspector.get_table_names())
            for table_name, columns in additive_columns.items():
                if table_name not in table_names:
                    continue
                existing = {column["name"] for column in inspector.get_columns(table_name)}
                for column_name, column_type in columns:
                    if column_name in existing:
                        continue
                    conn.exec_driver_sql(
                        f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}"
                    )
                    logger.info("数据库迁移完成: %s.%s", table_name, column_name)
                    existing.add(column_name)
                existing_indexes = {index["name"] for index in inspector.get_indexes(table_name)}
                for index_name, column_name in indexes.get(table_name, []):
                    if index_name in existing_indexes or column_name not in existing:
                        continue
                    conn.exec_driver_sql(f"CREATE INDEX {index_name} ON {table_name} ({column_name})")
                    logger.info("数据库索引迁移完成: %s", index_name)

            if not self._is_sqlite_engine:
                for table_name in code_columns:
                    if table_name not in table_names:
                        continue
                    self._widen_column_if_needed(conn, inspector, table_name, "code", 32)
                for table_name, columns in text_columns.items():
                    if table_name not in table_names:
                        continue
                    for column_name in columns:
                        self._relax_column_to_text_if_needed(
                            conn, inspector, table_name, column_name
                        )

    def _relax_column_to_text_if_needed(
        self,
        conn: Any,
        inspector: Any,
        table_name: str,
        column_name: str,
    ) -> None:
        """把历史遗留的 VARCHAR 文本列放宽为 TEXT（长度不可控的字段专用）。"""
        column = next(
            (item for item in inspector.get_columns(table_name) if item["name"] == column_name),
            None,
        )
        if not column:
            return

        column_type = column.get("type")
        if isinstance(column_type, Text):
            return
        # 某些方言反射出来的 TEXT 是带变体的子类，用类型名再兜一层
        if getattr(column_type, "length", None) is None and str(column_type).upper().startswith("TEXT"):
            return

        dialect = self._engine.dialect.name
        if dialect in {"postgresql", "postgres"}:
            ddl = f"ALTER TABLE {table_name} ALTER COLUMN {column_name} TYPE TEXT"
        elif dialect in {"mysql", "mariadb"}:
            ddl = f"ALTER TABLE {table_name} MODIFY COLUMN {column_name} TEXT"
        elif dialect in {"mssql"}:
            ddl = f"ALTER TABLE {table_name} ALTER COLUMN {column_name} VARCHAR(MAX)"
        else:
            logger.warning(
                "数据库方言 %s 暂不支持自动把 %s.%s 放宽为 TEXT，请手动迁移",
                dialect,
                table_name,
                column_name,
            )
            return

        conn.exec_driver_sql(ddl)
        logger.info(
            "数据库列类型迁移完成: %s.%s %s -> TEXT",
            table_name,
            column_name,
            column_type,
        )

    def _widen_code_column_if_needed(self, conn: Any, inspector: Any, table_name: str) -> None:
        """Widen legacy code columns for SQL databases that enforce varchar length."""
        self._widen_column_if_needed(conn, inspector, table_name, "code", 32)

    def _widen_column_if_needed(
        self,
        conn: Any,
        inspector: Any,
        table_name: str,
        column_name: str,
        min_length: int,
    ) -> None:
        """按次扩展列宽；只处理会强制校验 VARCHAR 长度的方言。"""
        column = next(
            (item for item in inspector.get_columns(table_name) if item["name"] == column_name),
            None,
        )
        if not column:
            return

        length = getattr(column.get("type"), "length", None)
        if length is None or int(length) >= min_length:
            return

        dialect = self._engine.dialect.name
        nullable_sql = "NULL" if column.get("nullable", True) else "NOT NULL"
        if dialect in {"postgresql", "postgres"}:
            ddl = f"ALTER TABLE {table_name} ALTER COLUMN {column_name} TYPE VARCHAR({min_length})"
        elif dialect in {"mysql", "mariadb"}:
            ddl = f"ALTER TABLE {table_name} MODIFY COLUMN {column_name} VARCHAR({min_length}) {nullable_sql}"
        elif dialect in {"mssql"}:
            ddl = f"ALTER TABLE {table_name} ALTER COLUMN {column_name} VARCHAR({min_length}) {nullable_sql}"
        else:
            logger.warning(
                "数据库方言 %s 暂不支持自动扩展 %s.%s 列长度，请手动迁移到 VARCHAR(%s)",
                dialect,
                table_name,
                column_name,
                min_length,
            )
            return

        conn.exec_driver_sql(ddl)
        logger.info(
            "数据库列长度迁移完成: %s.%s VARCHAR(%s) -> VARCHAR(%s)",
            table_name,
            column_name,
            length,
            min_length,
        )

    @staticmethod
    def _is_retryable_sqlite_error(exc: Exception) -> bool:
        """Return True when the exception looks like a transient SQLite lock issue."""
        err_text = str(getattr(exc, "orig", exc)).lower()
        return any(token in err_text for token in (
            "database is locked",
            "database table is locked",
            "database schema is locked",
        ))

    def _run_write_transaction(
        self,
        worker: Callable[[Session], T],
        *,
        operation_name: str,
        default: T,
        fail_open: bool = False,
    ) -> T:
        """Run a write transaction with bounded retry for transient SQLite lock errors.

        When running against SQLite, issues ``BEGIN IMMEDIATE`` before the
        user callback so that the writer lock is acquired upfront, preventing
        race conditions between concurrent read-then-write sequences.
        """
        attempts = self._sqlite_write_retry_max if self._is_sqlite_engine else 1
        last_error: Optional[Exception] = None

        for attempt in range(1, attempts + 1):
            session = self.get_session()
            try:
                # SQLite: acquire writer lock immediately to serialise writes
                if self._is_sqlite_engine:
                    session.connection().exec_driver_sql("BEGIN IMMEDIATE")
                result = worker(session)
                session.commit()
                return result
            except OperationalError as exc:
                session.rollback()
                last_error = exc
                if attempt < attempts and self._is_retryable_sqlite_error(exc):
                    delay = self._sqlite_write_retry_base_delay * (2 ** (attempt - 1))
                    logger.warning(
                        "%s 遇到 SQLite 锁竞争，第 %s/%s 次重试，等待 %.2fs: %s",
                        operation_name,
                        attempt,
                        attempts,
                        delay,
                        exc,
                    )
                    time.sleep(delay)
                    continue
                if fail_open:
                    logger.debug("%s 失败（fail-open）: %s", operation_name, exc)
                    return default
                raise
            except Exception as exc:
                session.rollback()
                last_error = exc
                if fail_open:
                    logger.debug("%s 失败（fail-open）: %s", operation_name, exc)
                    return default
                raise
            finally:
                session.close()

        if fail_open:
            logger.debug("%s 最终失败（fail-open）: %s", operation_name, last_error)
            return default
        raise last_error or RuntimeError(f"{operation_name} failed without a captured exception")
    
    def get_session(self) -> Session:
        """
        获取数据库 Session
        
        使用示例:
            with db.get_session() as session:
                # 执行查询
                session.commit()  # 如果需要
        """
        if not getattr(self, '_initialized', False) or not hasattr(self, '_SessionLocal'):
            raise RuntimeError(
                "DatabaseManager 未正确初始化。"
                "请确保通过 DatabaseManager.get_instance() 获取实例。"
            )
        session = self._SessionLocal()
        try:
            return session
        except Exception:
            session.close()
            raise

    @contextmanager
    def session_scope(self):
        """Provide a transactional scope around a series of operations."""
        session = self.get_session()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()
    
    @staticmethod
    def _drop_unsettled_bars(df: pd.DataFrame, code: str) -> pd.DataFrame:
        """Remove the still-forming bar of today while that market is in pre/regular session."""
        if "date" not in df.columns:
            return df
        try:
            from src.core.trading_calendar import (
                get_market_for_stock,
                get_market_session,
                get_market_today,
            )

            market = get_market_for_stock(code)
            if not market or get_market_session(market) not in ("pre_market", "trading"):
                return df
            today = get_market_today(market)
            settled = df[pd.to_datetime(df["date"]).dt.date < today]
            dropped = len(df) - len(settled)
            if dropped:
                logger.debug("[%s] 未收盘日线不入库（%s 行），等收盘后刷新", code, dropped)
            return settled.reset_index(drop=True)
        except Exception as exc:  # fail-open：判断失败时保持原行为
            logger.debug("[%s] 未收盘日线判断失败，按原样写入: %s", code, exc)
            return df

    def get_daily_updated_at(self, code: str, target_date: date) -> Optional[datetime]:
        """Server-local time when the (code, date) bar was last written, or None."""
        with self.get_session() as session:
            row = session.execute(
                select(StockDaily.updated_at, StockDaily.created_at).where(
                    and_(StockDaily.code == code, StockDaily.date == target_date)
                )
            ).first()
            if row is None:
                return None
            return row[0] or row[1]

    def has_today_data(self, code: str, target_date: Optional[date] = None) -> bool:
        """
        检查是否已有指定日期的数据
        
        用于断点续传逻辑：如果已有数据则跳过网络请求
        
        Args:
            code: 股票代码
            target_date: 目标日期（默认今天）
            
        Returns:
            是否存在数据
        """
        if target_date is None:
            target_date = date.today()
        # 注意：这里的 target_date 语义是“自然日”，而不是“最新交易日”。
        # 在周末/节假日/非交易日运行时，即使数据库已有最新交易日数据，这里也会返回 False。
        # 该行为目前保留（按需求不改逻辑）。
        
        with self.get_session() as session:
            result = session.execute(
                select(StockDaily).where(
                    and_(
                        StockDaily.code == code,
                        StockDaily.date == target_date
                    )
                )
            ).scalar_one_or_none()
            
            return result is not None
    
    def get_latest_data(
        self, 
        code: str, 
        days: int = 2
    ) -> List[StockDaily]:
        """
        获取最近 N 天的数据
        
        用于计算"相比昨日"的变化
        
        Args:
            code: 股票代码
            days: 获取天数
            
        Returns:
            StockDaily 对象列表（按日期降序）
        """
        with self.get_session() as session:
            results = session.execute(
                select(StockDaily)
                .where(StockDaily.code == code)
                .order_by(desc(StockDaily.date))
                .limit(days)
            ).scalars().all()
            
            return list(results)

    def save_news_intel(
        self,
        code: str,
        name: str,
        dimension: str,
        query: str,
        response: 'SearchResponse',
        query_context: Optional[Dict[str, str]] = None
    ) -> int:
        """
        保存新闻情报到数据库

        去重策略：
        - 优先按 URL 去重（唯一约束）
        - URL 缺失时按 title + source + published_date 进行软去重

        关联策略：
        - query_context 记录用户查询信息（平台、用户、会话、原始指令等）
        """
        if not response or not response.results:
            return 0

        query_ctx = query_context or {}
        current_query_id = (query_ctx.get("query_id") or "").strip()
        safe_name = _clip_to_column(NewsIntel, "name", name)
        safe_query = _clip_to_column(NewsIntel, "query", query)
        safe_dimension = _clip_to_column(NewsIntel, "dimension", dimension)
        safe_provider = _clip_to_column(NewsIntel, "provider", response.provider)
        safe_requester_query = _clip_to_column(
            NewsIntel, "requester_query", query_ctx.get("requester_query")
        )

        def _worker(session: Session) -> int:
            saved_count = 0
            for item in response.results:
                title = _clip_to_column(NewsIntel, "title", (item.title or "").strip()) or ""
                url = _clip_to_column(NewsIntel, "url", (item.url or "").strip()) or ""
                source = _clip_to_column(NewsIntel, "source", (item.source or "").strip()) or ""
                snippet = (item.snippet or "").strip()
                published_date = self._parse_published_date(item.published_date)

                if not title and not url:
                    continue

                url_key = url or self._build_fallback_url_key(
                    code=code,
                    title=title,
                    source=source,
                    published_date=published_date,
                )

                existing = session.execute(
                    select(NewsIntel).where(NewsIntel.url == url_key)
                ).scalar_one_or_none()

                if existing:
                    existing.name = safe_name or existing.name
                    existing.dimension = safe_dimension or existing.dimension
                    existing.query = safe_query or existing.query
                    existing.provider = safe_provider or existing.provider
                    existing.snippet = snippet or existing.snippet
                    existing.source = source or existing.source
                    existing.published_date = published_date or existing.published_date
                    existing.fetched_at = datetime.now()

                    if query_context:
                        if not existing.query_id and current_query_id:
                            existing.query_id = current_query_id
                        existing.query_source = (
                            query_context.get("query_source") or existing.query_source
                        )
                        existing.requester_platform = (
                            query_context.get("requester_platform") or existing.requester_platform
                        )
                        existing.requester_user_id = (
                            query_context.get("requester_user_id") or existing.requester_user_id
                        )
                        existing.requester_user_name = (
                            query_context.get("requester_user_name") or existing.requester_user_name
                        )
                        existing.requester_chat_id = (
                            query_context.get("requester_chat_id") or existing.requester_chat_id
                        )
                        existing.requester_message_id = (
                            query_context.get("requester_message_id") or existing.requester_message_id
                        )
                        existing.requester_query = (
                            safe_requester_query or existing.requester_query
                        )
                    continue

                try:
                    with session.begin_nested():
                        record = NewsIntel(
                            code=code,
                            name=safe_name,
                            dimension=safe_dimension,
                            query=safe_query,
                            provider=safe_provider,
                            title=title,
                            snippet=snippet,
                            url=url_key,
                            source=source,
                            published_date=published_date,
                            fetched_at=datetime.now(),
                            query_id=current_query_id or None,
                            query_source=query_ctx.get("query_source"),
                            requester_platform=query_ctx.get("requester_platform"),
                            requester_user_id=query_ctx.get("requester_user_id"),
                            requester_user_name=query_ctx.get("requester_user_name"),
                            requester_chat_id=query_ctx.get("requester_chat_id"),
                            requester_message_id=query_ctx.get("requester_message_id"),
                            requester_query=safe_requester_query,
                        )
                        session.add(record)
                        session.flush()
                    saved_count += 1
                except IntegrityError:
                    logger.debug("新闻情报重复（已跳过）: %s %s", code, url_key)

            return saved_count

        saved_count = self._run_write_transaction(
            _worker,
            operation_name=f"保存新闻情报 {code}",
            default=0,
        )
        logger.info("保存新闻情报成功: %s, 新增 %s 条", code, saved_count)
        return saved_count

    def save_fundamental_snapshot(
        self,
        query_id: str,
        code: str,
        payload: Optional[Dict[str, Any]],
        source_chain: Optional[Any] = None,
        coverage: Optional[Any] = None,
    ) -> int:
        """
        保存基本面快照（P0 write-only）。失败不抛异常，返回写入条数 0/1。
        """
        if not query_id or not code or payload is None:
            return 0

        def _worker(session: Session) -> int:
            session.add(
                FundamentalSnapshot(
                    query_id=query_id,
                    code=code,
                    payload=self._safe_json_dumps(payload),
                    source_chain=self._safe_json_dumps(source_chain or []),
                    coverage=self._safe_json_dumps(coverage or {}),
                )
            )
            return 1

        return self._run_write_transaction(
            _worker,
            operation_name=f"写入基本面快照 {code}",
            default=0,
            fail_open=True,
        )

    def get_recent_news(self, code: str, days: int = 7, limit: int = 20) -> List[NewsIntel]:
        """
        获取指定股票最近 N 天的新闻情报
        """
        cutoff_date = datetime.now() - timedelta(days=days)

        with self.get_session() as session:
            results = session.execute(
                select(NewsIntel)
                .where(
                    and_(
                        NewsIntel.code == code,
                        NewsIntel.fetched_at >= cutoff_date
                    )
                )
                .order_by(desc(NewsIntel.fetched_at))
                .limit(limit)
            ).scalars().all()

            return list(results)

    def get_news_intel_by_query_id(self, query_id: str, limit: int = 20) -> List[NewsIntel]:
        """
        根据 query_id 获取新闻情报列表

        Args:
            query_id: 分析记录唯一标识
            limit: 返回数量限制

        Returns:
            NewsIntel 列表（按发布时间或抓取时间倒序）
        """
        from sqlalchemy import func

        with self.get_session() as session:
            results = session.execute(
                select(NewsIntel)
                .where(NewsIntel.query_id == query_id)
                .order_by(
                    desc(func.coalesce(NewsIntel.published_date, NewsIntel.fetched_at)),
                    desc(NewsIntel.fetched_at)
                )
                .limit(limit)
            ).scalars().all()

            return list(results)

    def save_analysis_history(
        self,
        result: Any,
        query_id: str,
        report_type: str,
        news_content: Optional[str],
        context_snapshot: Optional[Dict[str, Any]] = None,
        save_snapshot: bool = True,
        strategy_id: Optional[str] = None,
    ) -> int:
        """
        保存分析结果历史记录
        """
        if result is None:
            return 0

        sniper_points = self._extract_sniper_points(result)
        raw_result = self._build_raw_result(result)
        context_text = None
        if save_snapshot and context_snapshot is not None:
            context_text = self._safe_json_dumps(
                self._filter_persisted_result_meta(context_snapshot)
            )

        record = AnalysisHistory(
            query_id=query_id,
            code=result.code,
            name=_clip_to_column(AnalysisHistory, "name", result.name),
            report_type=report_type,
            strategy_id=strategy_id,
            sentiment_score=result.sentiment_score,
            operation_advice=_clip_to_column(
                AnalysisHistory, "operation_advice", result.operation_advice
            ),
            trend_prediction=_clip_to_column(
                AnalysisHistory, "trend_prediction", result.trend_prediction
            ),
            analysis_summary=result.analysis_summary,
            raw_result=self._safe_json_dumps(raw_result),
            news_content=news_content,
            context_snapshot=context_text,
            ideal_buy=sniper_points.get("ideal_buy"),
            secondary_buy=sniper_points.get("secondary_buy"),
            stop_loss=sniper_points.get("stop_loss"),
            take_profit=sniper_points.get("take_profit"),
            created_at=datetime.now(),
        )

        def _worker(session: Session) -> int:
            session.add(record)
            return 1

        try:
            return self._run_write_transaction(
                _worker,
                operation_name=f"保存分析历史 {result.code}",
                default=0,
            )
        except Exception as e:
            logger.error(f"保存分析历史失败: {e}")
            return 0

    def get_analysis_history(
        self,
        code: Optional[str] = None,
        query_id: Optional[str] = None,
        days: int = 30,
        limit: int = 50,
        exclude_query_id: Optional[str] = None,
    ) -> List[AnalysisHistory]:
        """
        Query analysis history records.

        Notes:
        - If query_id is provided, perform exact lookup and ignore days window.
        - If query_id is not provided, apply days-based time filtering.
        - exclude_query_id: exclude records with this query_id (for history comparison).
        """
        cutoff_date = datetime.now() - timedelta(days=days)

        with self.get_session() as session:
            conditions = []

            if query_id:
                conditions.append(AnalysisHistory.query_id == query_id)
            else:
                conditions.append(AnalysisHistory.created_at >= cutoff_date)

            if code:
                conditions.append(AnalysisHistory.code == code)

            # exclude_query_id only applies when not doing exact lookup (query_id is None)
            if exclude_query_id and not query_id:
                conditions.append(AnalysisHistory.query_id != exclude_query_id)

            results = session.execute(
                select(AnalysisHistory)
                .where(and_(*conditions))
                .order_by(desc(AnalysisHistory.created_at))
                .limit(limit)
            ).scalars().all()

            return list(results)
    
    def get_analysis_history_paginated(
        self,
        code: Optional[str] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        offset: int = 0,
        limit: int = 20
    ) -> Tuple[List[AnalysisHistory], int]:
        """
        分页查询分析历史记录（带总数）
        
        Args:
            code: 股票代码筛选
            start_date: 开始日期（含）
            end_date: 结束日期（含）
            offset: 偏移量（跳过前 N 条）
            limit: 每页数量
            
        Returns:
            Tuple[List[AnalysisHistory], int]: (记录列表, 总数)
        """
        from sqlalchemy import func
        
        with self.get_session() as session:
            conditions = []
            
            if code:
                conditions.append(AnalysisHistory.code == code)
            if start_date:
                # created_at >= start_date 00:00:00
                conditions.append(AnalysisHistory.created_at >= datetime.combine(start_date, datetime.min.time()))
            if end_date:
                # created_at < end_date+1 00:00:00 (即 <= end_date 23:59:59)
                conditions.append(AnalysisHistory.created_at < datetime.combine(end_date + timedelta(days=1), datetime.min.time()))
            
            # 构建 where 子句
            where_clause = and_(*conditions) if conditions else True
            
            # 查询总数
            total_query = select(func.count(AnalysisHistory.id)).where(where_clause)
            total = session.execute(total_query).scalar() or 0
            
            # 查询分页数据
            data_query = (
                select(AnalysisHistory)
                .where(where_clause)
                .order_by(desc(AnalysisHistory.created_at))
                .offset(offset)
                .limit(limit)
            )
            results = session.execute(data_query).scalars().all()
            
            return list(results), total
    
    def get_analysis_history_by_id(self, record_id: int) -> Optional[AnalysisHistory]:
        """
        根据数据库主键 ID 查询单条分析历史记录
        
        由于 query_id 可能重复（批量分析时多条记录共享同一 query_id），
        使用主键 ID 确保精确查询唯一记录。
        
        Args:
            record_id: 分析历史记录的主键 ID
            
        Returns:
            AnalysisHistory 对象，不存在返回 None
        """
        with self.get_session() as session:
            result = session.execute(
                select(AnalysisHistory).where(AnalysisHistory.id == record_id)
            ).scalars().first()
            return result

    def delete_analysis_history_records(self, record_ids: List[int]) -> int:
        """
        删除指定的分析历史记录。

        同时清理依赖这些历史记录的回测结果，避免外键约束失败。

        Args:
            record_ids: 要删除的历史记录主键 ID 列表

        Returns:
            实际删除的历史记录数量
        """
        ids = sorted({int(record_id) for record_id in record_ids if record_id is not None})
        if not ids:
            return 0

        with self.session_scope() as session:
            session.execute(
                delete(BacktestResult).where(BacktestResult.analysis_history_id.in_(ids))
            )
            result = session.execute(
                delete(AnalysisHistory).where(AnalysisHistory.id.in_(ids))
            )
            return result.rowcount or 0

    def get_latest_analysis_by_query_id(self, query_id: str) -> Optional[AnalysisHistory]:
        """
        根据 query_id 查询最新一条分析历史记录

        query_id 在批量分析时可能重复，故返回最近创建的一条。

        Args:
            query_id: 分析记录关联的 query_id

        Returns:
            AnalysisHistory 对象，不存在返回 None
        """
        with self.get_session() as session:
            result = session.execute(
                select(AnalysisHistory)
                .where(AnalysisHistory.query_id == query_id)
                .order_by(desc(AnalysisHistory.created_at))
                .limit(1)
            ).scalars().first()
            return result
    
    def get_data_range(
        self, 
        code: str, 
        start_date: date, 
        end_date: date
    ) -> List[StockDaily]:
        """
        获取指定日期范围的数据
        
        Args:
            code: 股票代码
            start_date: 开始日期
            end_date: 结束日期
            
        Returns:
            StockDaily 对象列表
        """
        with self.get_session() as session:
            results = session.execute(
                select(StockDaily)
                .where(
                    and_(
                        StockDaily.code == code,
                        StockDaily.date >= start_date,
                        StockDaily.date <= end_date
                    )
                )
                .order_by(StockDaily.date)
            ).scalars().all()
            
            return list(results)
    
    def save_daily_data(
        self, 
        df: pd.DataFrame, 
        code: str,
        data_source: str = "Unknown",
        *,
        settled_only: bool = False,
    ) -> int:
        """
        保存日线数据到数据库
        
        策略：
        - 使用 UPSERT 逻辑（存在则更新，不存在则插入）
        - 跳过已存在的数据，避免重复
        
        Args:
            df: 包含日线数据的 DataFrame
            code: 股票代码
            data_source: 数据来源名称
            settled_only: 为 True 时，该股票所属市场仍在盘前/盘中，则不写入当日（及之后）
                尚未收盘的半截 K 线。回测补数、Agent 预取、基准下载等旁路写入都应打开，
                否则收盘后的主流程会因为 has_today_data 命中而跳过刷新。
            
        Returns:
            新增/更新的记录数
        """
        if df is None or df.empty:
            logger.warning(f"保存数据为空，跳过 {code}")
            return 0
        if settled_only:
            df = self._drop_unsettled_bars(df, code)
            if df is None or df.empty:
                return 0

        payloads: List[Dict[str, Any]] = []
        now = datetime.now()
        for _, row in df.iterrows():
            row_date = row.get("date")
            if isinstance(row_date, str):
                row_date = datetime.strptime(row_date, "%Y-%m-%d").date()
            elif isinstance(row_date, datetime):
                row_date = row_date.date()
            elif isinstance(row_date, pd.Timestamp):
                row_date = row_date.date()

            payloads.append(
                {
                    "code": code,
                    "date": row_date,
                    "open": row.get("open"),
                    "high": row.get("high"),
                    "low": row.get("low"),
                    "close": row.get("close"),
                    "volume": row.get("volume"),
                    "amount": row.get("amount"),
                    "pct_chg": row.get("pct_chg"),
                    "ma5": row.get("ma5"),
                    "ma10": row.get("ma10"),
                    "ma20": row.get("ma20"),
                    "volume_ratio": row.get("volume_ratio"),
                    "data_source": data_source,
                    "created_at": now,
                    "updated_at": now,
                }
            )

        def _worker(session: Session) -> int:
            # SQLite has a ~999 bind-parameter limit per statement.
            # 50 records × ~15 columns = 750 params — safely under the limit.
            _SQLITE_CHUNK = 50
            _update_columns = (
                "open", "high", "low", "close", "volume", "amount",
                "pct_chg", "ma5", "ma10", "ma20", "volume_ratio",
                "data_source", "updated_at",
            )

            if self._is_sqlite_engine:
                for i in range(0, len(payloads), _SQLITE_CHUNK):
                    chunk = payloads[i : i + _SQLITE_CHUNK]
                    stmt = sqlite_insert(StockDaily).values(chunk)
                    update_fields = {col: getattr(stmt.excluded, col) for col in _update_columns}
                    session.execute(
                        stmt.on_conflict_do_update(
                            index_elements=["code", "date"],
                            set_=update_fields,
                        )
                    )
                return len(payloads)

            saved_count = 0
            for payload in payloads:
                existing = session.execute(
                    select(StockDaily).where(
                        and_(
                            StockDaily.code == payload["code"],
                            StockDaily.date == payload["date"],
                        )
                    )
                ).scalar_one_or_none()
                if existing:
                    for key in _update_columns:
                        setattr(existing, key, payload[key])
                else:
                    session.add(StockDaily(**payload))
                saved_count += 1
            return saved_count

        try:
            saved_count = self._run_write_transaction(
                _worker,
                operation_name=f"保存日线数据 {code}",
                default=0,
            )
            logger.info("保存 %s 数据成功，新增/更新 %s 条", code, saved_count)
            return saved_count
        except Exception as e:
            logger.error(f"保存 {code} 数据失败: {e}")
            raise
    
    def get_analysis_context(
        self, 
        code: str,
        target_date: Optional[date] = None,
        history_days: int = 60
    ) -> Optional[Dict[str, Any]]:
        """
        获取分析所需的上下文数据
        
        返回今日数据 + 昨日数据的对比信息 + 近 N 日历史K线
        
        Args:
            code: 股票代码
            target_date: 目标日期（默认今天）
            history_days: 返回的历史K线天数（默认60，用于 LLM 判断触底反弹/回调）
            
        Returns:
            包含今日数据、昨日对比、历史K线等信息的字典
        """
        if target_date is None:
            target_date = date.today()

        # 拉取 history_days+1 条记录（today + history_days 天历史）
        fetch_limit = max(history_days + 1, 2)
        with self.get_session() as session:
            recent_data = session.execute(
                select(StockDaily)
                .where(
                    and_(
                        StockDaily.code == code,
                        StockDaily.date <= target_date,
                    )
                )
                .order_by(desc(StockDaily.date))
                .limit(fetch_limit)
            ).scalars().all()
        
        if not recent_data:
            logger.warning(f"未找到 {code} 的数据")
            return None
        
        today_data = recent_data[0]
        yesterday_data = recent_data[1] if len(recent_data) > 1 else None
        
        context = {
            'code': code,
            'date': today_data.date.isoformat(),
            'today': today_data.to_dict(),
        }
        
        if yesterday_data:
            context['yesterday'] = yesterday_data.to_dict()
            
            # 计算相比昨日的变化
            if yesterday_data.volume and yesterday_data.volume > 0:
                context['volume_change_ratio'] = round(
                    today_data.volume / yesterday_data.volume, 2
                )
            
            if yesterday_data.close and yesterday_data.close > 0:
                context['price_change_ratio'] = round(
                    (today_data.close - yesterday_data.close) / yesterday_data.close * 100, 2
                )
            
            # 均线形态判断
            context['ma_status'] = self._analyze_ma_status(today_data)

        # 历史K线（按日期正序，不含今日，用于 LLM 中期趋势判断）
        if len(recent_data) > 1:
            history_bars = recent_data[1:]  # 去掉 today
            history_bars.reverse()  # 按日期正序
            context['history'] = [
                {
                    'date': bar.date.isoformat(),
                    'open': bar.open,
                    'high': bar.high,
                    'low': bar.low,
                    'close': bar.close,
                    'volume': bar.volume,
                    'pct_chg': bar.pct_chg,
                }
                for bar in history_bars
            ]
        
        return context
    
    def _analyze_ma_status(self, data: StockDaily) -> str:
        """
        分析均线形态
        
        判断条件：
        - 多头排列：close > ma5 > ma10 > ma20
        - 空头排列：close < ma5 < ma10 < ma20
        - 震荡整理：其他情况
        """
        # 注意：这里的均线形态判断基于“close/ma5/ma10/ma20”静态比较，
        # 未考虑均线拐点、斜率、或不同数据源复权口径差异。
        # 该行为目前保留（按需求不改逻辑）。
        if data.close is None or data.ma5 is None or data.ma10 is None or data.ma20 is None:
            # 缺失时不能落进“震荡整理”：那会让模型以为已经确认了盘整
            return "数据不足，无法判断 ↔️"
        close = data.close
        ma5 = data.ma5
        ma10 = data.ma10
        ma20 = data.ma20
        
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
    def _parse_published_date(value: Optional[str]) -> Optional[datetime]:
        """
        解析发布时间字符串（失败返回 None）
        """
        if not value:
            return None

        if isinstance(value, datetime):
            return value

        text = str(value).strip()
        if not text:
            return None

        # 优先尝试 ISO 格式
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            pass

        for fmt in (
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M",
            "%Y-%m-%d",
            "%Y/%m/%d %H:%M:%S",
            "%Y/%m/%d %H:%M",
            "%Y/%m/%d",
        ):
            try:
                return datetime.strptime(text, fmt)
            except ValueError:
                continue

        return None

    @staticmethod
    def _safe_json_dumps(data: Any) -> str:
        """
        安全序列化为 JSON 字符串
        """
        try:
            return json.dumps(data, ensure_ascii=False, default=str)
        except Exception:
            return json.dumps(str(data), ensure_ascii=False)

    @staticmethod
    def _build_raw_result(result: Any) -> Dict[str, Any]:
        """
        生成完整分析结果字典
        """
        data = result.to_dict() if hasattr(result, "to_dict") else {}
        if not isinstance(data, dict):
            data = {}
        data = DatabaseManager._filter_persisted_result_meta(data)
        data["data_sources"] = getattr(result, "data_sources", "")
        return data

    @staticmethod
    def _filter_persisted_result_meta(data: Any) -> Any:
        """Keep history payload useful while recursively dropping sensitive runtime meta."""
        blocked_keys = {
            "raw_response",
            "raw",
            "prompt",
            "raw_prompt",
            "system_prompt",
            "user_prompt",
            "messages",
            "tool_calls_log",
            "conversation_history",
            "api_key",
            "api_keys",
            "access_token",
            "authorization",
            "proxy_authorization",
            "headers",
            "cookie",
            "set_cookie",
            "password",
            "secret",
            "credentials",
        }
        blocked_suffixes = (
            "_api_key",
            "_api_keys",
            "_token",
            "_secret",
            "_password",
            "_credentials",
        )

        if isinstance(data, list):
            return [DatabaseManager._filter_persisted_result_meta(item) for item in data]
        if isinstance(data, tuple):
            return [DatabaseManager._filter_persisted_result_meta(item) for item in data]
        if not isinstance(data, dict):
            return data

        filtered: Dict[str, Any] = {}
        for key, value in data.items():
            normalized_key = str(key).lower()
            if normalized_key in blocked_keys or normalized_key.endswith(blocked_suffixes):
                continue
            filtered[key] = DatabaseManager._filter_persisted_result_meta(value)
        return filtered

    @staticmethod
    def _parse_sniper_value(value: Any) -> Optional[float]:
        """
        Parse a sniper point value from various formats to float.

        Handles: numeric types, plain number strings, Chinese price formats
        like "18.50元", range formats like "18.50-19.00", and text with
        embedded numbers while filtering out MA indicators.
        """
        if value is None:
            return None
        if isinstance(value, (int, float)):
            v = float(value)
            return v if v > 0 else None

        text = str(value).replace(',', '').replace('，', '').strip()
        if not text or text == '-' or text == '—' or text == 'N/A':
            return None

        # 尝试直接解析纯数字字符串
        try:
            return float(text)
        except ValueError:
            pass

        # 优先截取 "：" 到 "元" 之间的价格，避免误提取 MA5/MA10 等技术指标数字
        colon_pos = max(text.rfind("："), text.rfind(":"))
        yuan_pos = text.find("元", colon_pos + 1 if colon_pos != -1 else 0)
        if yuan_pos != -1:
            segment_start = colon_pos + 1 if colon_pos != -1 else 0
            segment = text[segment_start:yuan_pos]
            
            # 使用 finditer 并过滤掉 MA 开头的数字
            matches = list(re.finditer(r"-?\d+(?:\.\d+)?", segment))
            valid_numbers = []
            for m in matches:
                # 检查前面是否是 "MA" (忽略大小写)
                start_idx = m.start()
                if start_idx >= 2:
                    prefix = segment[start_idx-2:start_idx].upper()
                    if prefix == "MA":
                        continue
                valid_numbers.append(m.group())
            
            if valid_numbers:
                try:
                    return abs(float(valid_numbers[-1]))
                except ValueError:
                    pass

        # 兜底：无"元"字时，先截去第一个括号后的内容，避免误提取括号内技术指标数字
        # 例如 "1.52-1.53 (回踩MA5/10附近)" → 仅在 "1.52-1.53 " 中搜索
        paren_pos = len(text)
        for paren_char in ('(', '（'):
            pos = text.find(paren_char)
            if pos != -1:
                paren_pos = min(paren_pos, pos)
        search_text = text[:paren_pos].strip() or text  # 括号前为空时降级用全文

        valid_numbers = []
        for m in re.finditer(r"\d+(?:\.\d+)?", search_text):
            start_idx = m.start()
            if start_idx >= 2 and search_text[start_idx-2:start_idx].upper() == "MA":
                continue
            valid_numbers.append(m.group())
        if valid_numbers:
            try:
                return float(valid_numbers[-1])
            except ValueError:
                pass
        return None

    def _extract_sniper_points(self, result: Any) -> Dict[str, Optional[float]]:
        """
        Extract sniper point values from an AnalysisResult.

        Tries multiple extraction paths to handle different dashboard structures:
        1. result.get_sniper_points() (standard path)
        2. Direct dashboard dict traversal with various nesting levels
        3. Fallback from raw_result dict if available
        """
        raw_points = {}

        # Path 1: standard method
        if hasattr(result, "get_sniper_points"):
            raw_points = result.get_sniper_points() or {}

        # Path 2: direct dashboard traversal when standard path yields empty values
        if not any(raw_points.get(k) for k in ("ideal_buy", "secondary_buy", "stop_loss", "take_profit")):
            dashboard = getattr(result, "dashboard", None)
            if isinstance(dashboard, dict):
                raw_points = self._find_sniper_in_dashboard(dashboard) or raw_points

        # Path 3: try raw_result for agent mode results
        if not any(raw_points.get(k) for k in ("ideal_buy", "secondary_buy", "stop_loss", "take_profit")):
            raw_response = getattr(result, "raw_response", None)
            if isinstance(raw_response, dict):
                raw_points = self._find_sniper_in_dashboard(raw_response) or raw_points

        return {
            "ideal_buy": self._parse_sniper_value(raw_points.get("ideal_buy")),
            "secondary_buy": self._parse_sniper_value(raw_points.get("secondary_buy")),
            "stop_loss": self._parse_sniper_value(raw_points.get("stop_loss")),
            "take_profit": self._parse_sniper_value(raw_points.get("take_profit")),
        }

    @staticmethod
    def _find_sniper_in_dashboard(d: dict) -> Optional[Dict[str, Any]]:
        """
        Recursively search for sniper_points in a dashboard dict.
        Handles various nesting: dashboard.battle_plan.sniper_points,
        dashboard.dashboard.battle_plan.sniper_points, etc.
        """
        if not isinstance(d, dict):
            return None

        # Direct: d has sniper_points keys at top level
        if "ideal_buy" in d:
            return d

        # d.sniper_points
        sp = d.get("sniper_points")
        if isinstance(sp, dict) and sp:
            return sp

        # d.battle_plan.sniper_points
        bp = d.get("battle_plan")
        if isinstance(bp, dict):
            sp = bp.get("sniper_points")
            if isinstance(sp, dict) and sp:
                return sp

        # d.dashboard.battle_plan.sniper_points (double-nested)
        inner = d.get("dashboard")
        if isinstance(inner, dict):
            bp = inner.get("battle_plan")
            if isinstance(bp, dict):
                sp = bp.get("sniper_points")
                if isinstance(sp, dict) and sp:
                    return sp

        return None

    @staticmethod
    def _build_fallback_url_key(
        code: str,
        title: str,
        source: str,
        published_date: Optional[datetime]
    ) -> str:
        """
        生成无 URL 时的去重键（确保稳定且较短）
        """
        date_str = published_date.isoformat() if published_date else ""
        raw_key = f"{code}|{title}|{source}|{date_str}"
        digest = hashlib.md5(raw_key.encode("utf-8")).hexdigest()
        return f"no-url:{code}:{digest}"

    def save_conversation_message(self, session_id: str, role: str, content: str) -> None:
        """
        保存 Agent 对话消息
        """
        with self.session_scope() as session:
            msg = ConversationMessage(
                session_id=session_id,
                role=role,
                content=content
            )
            session.add(msg)

    def get_conversation_history(self, session_id: str, limit: int = 20) -> List[Dict[str, Any]]:
        """
        获取 Agent 对话历史
        """
        with self.session_scope() as session:
            stmt = select(ConversationMessage).filter(
                ConversationMessage.session_id == session_id
            ).order_by(ConversationMessage.created_at.desc()).limit(limit)
            messages = session.execute(stmt).scalars().all()

            # 倒序返回，保证时间顺序
            return [{"role": msg.role, "content": msg.content} for msg in reversed(messages)]

    def conversation_session_exists(self, session_id: str) -> bool:
        """Return True when at least one message exists for the given session."""
        with self.session_scope() as session:
            stmt = (
                select(ConversationMessage.id)
                .where(ConversationMessage.session_id == session_id)
                .limit(1)
            )
            return session.execute(stmt).scalar() is not None

    def get_chat_sessions(
        self,
        limit: int = 50,
        session_prefix: Optional[str] = None,
        extra_session_ids: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """
        获取聊天会话列表（从 conversation_messages 聚合）

        Args:
            limit: Maximum number of sessions to return.
            session_prefix: If provided, only return sessions whose session_id
                starts with this prefix.  Used for per-user isolation (e.g.
                ``"telegram_12345"``).
            extra_session_ids: Optional exact session ids to include in
                addition to the scoped prefix.

        Returns:
            按最近活跃时间倒序的会话列表，每条包含 session_id, title, message_count, last_active
        """
        from sqlalchemy import func

        with self.session_scope() as session:
            normalized_prefix = None
            if session_prefix:
                normalized_prefix = session_prefix if session_prefix.endswith(":") else f"{session_prefix}:"
            exact_ids = [sid for sid in (extra_session_ids or []) if sid]

            # 聚合每个 session 的消息数和最后活跃时间
            base = (
                select(
                    ConversationMessage.session_id,
                    func.count(ConversationMessage.id).label("message_count"),
                    func.min(ConversationMessage.created_at).label("created_at"),
                    func.max(ConversationMessage.created_at).label("last_active"),
                )
            )
            conditions = []
            if normalized_prefix:
                conditions.append(ConversationMessage.session_id.startswith(normalized_prefix))
            if exact_ids:
                conditions.append(ConversationMessage.session_id.in_(exact_ids))
            if conditions:
                base = base.where(or_(*conditions))
            stmt = (
                base
                .group_by(ConversationMessage.session_id)
                .order_by(desc(func.max(ConversationMessage.created_at)))
                .limit(limit)
            )
            rows = session.execute(stmt).all()

            results = []
            for row in rows:
                sid = row.session_id
                # 取该会话第一条 user 消息作为标题
                first_user_msg = session.execute(
                    select(ConversationMessage.content)
                    .where(
                        and_(
                            ConversationMessage.session_id == sid,
                            ConversationMessage.role == "user",
                        )
                    )
                    .order_by(ConversationMessage.created_at)
                    .limit(1)
                ).scalar()
                title = (first_user_msg or "新对话")[:60]

                results.append({
                    "session_id": sid,
                    "title": title,
                    "message_count": row.message_count,
                    "created_at": row.created_at.isoformat() if row.created_at else None,
                    "last_active": row.last_active.isoformat() if row.last_active else None,
                })
            return results

    def get_conversation_messages(self, session_id: str, limit: int = 100) -> List[Dict[str, Any]]:
        """
        获取单个会话的完整消息列表（用于前端恢复历史）
        """
        with self.session_scope() as session:
            stmt = (
                select(ConversationMessage)
                .where(ConversationMessage.session_id == session_id)
                .order_by(ConversationMessage.created_at)
                .limit(limit)
            )
            messages = session.execute(stmt).scalars().all()
            return [
                {
                    "id": str(msg.id),
                    "role": msg.role,
                    "content": msg.content,
                    "created_at": msg.created_at.isoformat() if msg.created_at else None,
                }
                for msg in messages
            ]

    def delete_conversation_session(self, session_id: str) -> int:
        """
        删除指定会话的所有消息

        Returns:
            删除的消息数
        """
        with self.session_scope() as session:
            result = session.execute(
                delete(ConversationMessage).where(
                    ConversationMessage.session_id == session_id
                )
            )
            return result.rowcount

    # ------------------------------------------------------------------
    # LLM usage tracking
    # ------------------------------------------------------------------

    def record_llm_usage(
        self,
        call_type: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int,
        stock_code: Optional[str] = None,
    ) -> None:
        """Append one LLM call record to llm_usage."""
        row = LLMUsage(
            call_type=call_type,
            model=model or "unknown",
            stock_code=stock_code,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
        )
        with self.session_scope() as session:
            session.add(row)

    def get_llm_usage_summary(
        self,
        from_dt: datetime,
        to_dt: datetime,
    ) -> Dict[str, Any]:
        """Return aggregated token usage between from_dt and to_dt.

        Returns a dict with keys:
          total_calls, total_tokens,
          by_call_type: list of {call_type, calls, total_tokens},
          by_model:     list of {model, calls, total_tokens}
        """
        with self.session_scope() as session:
            base_filter = and_(
                LLMUsage.called_at >= from_dt,
                LLMUsage.called_at <= to_dt,
            )

            # Overall totals
            totals = session.execute(
                select(
                    func.count(LLMUsage.id).label("calls"),
                    func.coalesce(func.sum(LLMUsage.total_tokens), 0).label("tokens"),
                ).where(base_filter)
            ).one()

            # Breakdown by call_type
            by_type_rows = session.execute(
                select(
                    LLMUsage.call_type,
                    func.count(LLMUsage.id).label("calls"),
                    func.coalesce(func.sum(LLMUsage.total_tokens), 0).label("tokens"),
                )
                .where(base_filter)
                .group_by(LLMUsage.call_type)
                .order_by(desc(func.sum(LLMUsage.total_tokens)))
            ).all()

            # Breakdown by model
            by_model_rows = session.execute(
                select(
                    LLMUsage.model,
                    func.count(LLMUsage.id).label("calls"),
                    func.coalesce(func.sum(LLMUsage.total_tokens), 0).label("tokens"),
                )
                .where(base_filter)
                .group_by(LLMUsage.model)
                .order_by(desc(func.sum(LLMUsage.total_tokens)))
            ).all()

        return {
            "total_calls": totals.calls,
            "total_tokens": totals.tokens,
            "by_call_type": [
                {"call_type": r.call_type, "calls": r.calls, "total_tokens": r.tokens}
                for r in by_type_rows
            ],
            "by_model": [
                {"model": r.model, "calls": r.calls, "total_tokens": r.tokens}
                for r in by_model_rows
            ],
        }


# 便捷函数
def get_db() -> DatabaseManager:
    """获取数据库管理器实例的快捷方式"""
    return DatabaseManager.get_instance()


def check_database_connection() -> Tuple[bool, str]:
    """探测数据库连通性，供健康检查使用。

    不抛异常：返回 ``(是否可用, 错误描述)``。数据库未初始化或连接失败时，
    ``DatabaseManager.get_instance()`` 会尝试重新初始化，因此数据库恢复后
    下一次探测即可转为成功，不需要重启进程。
    """
    try:
        db = DatabaseManager.get_instance()
        with db.get_session() as session:
            session.execute(text("SELECT 1"))
        return True, ""
    except Exception as exc:  # noqa: BLE001 - 健康检查需要吞掉所有异常
        return False, f"{type(exc).__name__}: {exc}"


def persist_llm_usage(
    usage: Dict[str, Any],
    model: str,
    call_type: str,
    stock_code: Optional[str] = None,
) -> None:
    """Fire-and-forget: write one LLM call record to llm_usage. Never raises."""
    try:
        db = DatabaseManager.get_instance()
        db.record_llm_usage(
            call_type=call_type,
            model=model,
            prompt_tokens=usage.get("prompt_tokens", 0) or 0,
            completion_tokens=usage.get("completion_tokens", 0) or 0,
            total_tokens=usage.get("total_tokens", 0) or 0,
            stock_code=stock_code,
        )
    except Exception as exc:
        logging.getLogger(__name__).warning("[LLM usage] failed to persist usage record: %s", exc)


if __name__ == "__main__":
    # 测试代码
    logging.basicConfig(level=logging.DEBUG)
    
    db = get_db()
    
    print("=== 数据库测试 ===")
    print(f"数据库初始化成功")
    
    # 测试检查今日数据
    has_data = db.has_today_data('600519')
    print(f"茅台今日是否有数据: {has_data}")
    
    # 测试保存数据
    test_df = pd.DataFrame({
        'date': [date.today()],
        'open': [1800.0],
        'high': [1850.0],
        'low': [1780.0],
        'close': [1820.0],
        'volume': [10000000],
        'amount': [18200000000],
        'pct_chg': [1.5],
        'ma5': [1810.0],
        'ma10': [1800.0],
        'ma20': [1790.0],
        'volume_ratio': [1.2],
    })
    
    saved = db.save_daily_data(test_df, '600519', 'TestSource')
    print(f"保存测试数据: {saved} 条")
    
    # 测试获取上下文
    context = db.get_analysis_context('600519')
    print(f"分析上下文: {context}")
