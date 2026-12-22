# -*- coding: utf-8 -*-
"""
===================================
趋势交易分析器 - 基于用户交易理念
===================================

交易理念核心原则：
1. A股更强调不追高和 MA 回踩
2. 港股/美股允许趋势跟踪、突破确认和事件催化后的再进场
3. 趋势交易 - 先看趋势，再结合市场约束决定入场方式
4. 不同市场不强制共用一套 MA5/MA10 买点模板

技术标准：
- 多头排列：MA5 > MA10 > MA20
- 乖离率：(Close - MA5) / MA5 < 5%（不追高）
- 量能形态：缩量回调优先
"""

import logging
import math
from dataclasses import dataclass, field
from typing import Dict, Any, List
from enum import Enum

import pandas as pd
import numpy as np

from src.config import get_config
from src.core.trading_calendar import get_market_for_stock
from data_provider.base import is_st_stock, is_kc_cy_stock, is_bse_code

logger = logging.getLogger(__name__)


class TrendStatus(Enum):
    """趋势状态枚举"""
    STRONG_BULL = "强势多头"      # MA5 > MA10 > MA20，且间距扩大
    BULL = "多头排列"             # MA5 > MA10 > MA20
    WEAK_BULL = "弱势多头"        # MA5 > MA10，但 MA10 < MA20
    CONSOLIDATION = "盘整"        # 均线缠绕
    WEAK_BEAR = "弱势空头"        # MA5 < MA10，但 MA10 > MA20
    BEAR = "空头排列"             # MA5 < MA10 < MA20
    STRONG_BEAR = "强势空头"      # MA5 < MA10 < MA20，且间距扩大


class VolumeStatus(Enum):
    """量能状态枚举"""
    HEAVY_VOLUME_UP = "放量上涨"       # 量价齐升
    HEAVY_VOLUME_DOWN = "放量下跌"     # 放量杀跌
    SHRINK_VOLUME_UP = "缩量上涨"      # 无量上涨
    SHRINK_VOLUME_DOWN = "缩量回调"    # 缩量回调（好）
    NORMAL = "量能正常"
    # 盘中拿到的当日成交量只是盘中累计值，和完整交易日的均量不可比，
    # 直接比较会把每一只票都判成"缩量"。
    INTRADAY_UNKNOWN = "盘中量能未知"


class BuySignal(Enum):
    """买入信号枚举"""
    STRONG_BUY = "强烈买入"       # 多条件满足
    BUY = "买入"                  # 基本条件满足
    HOLD = "持有"                 # 已持有可继续
    WAIT = "观望"                 # 等待更好时机
    SELL = "卖出"                 # 趋势转弱
    STRONG_SELL = "强烈卖出"      # 趋势破坏


class MACDStatus(Enum):
    """MACD状态枚举"""
    GOLDEN_CROSS_ZERO = "零轴上金叉"      # DIF上穿DEA，且在零轴上方
    GOLDEN_CROSS = "金叉"                # DIF上穿DEA
    BULLISH = "多头"                    # DIF>DEA>0
    CROSSING_UP = "上穿零轴"             # DIF上穿零轴
    CROSSING_DOWN = "下穿零轴"           # DIF下穿零轴
    BEARISH = "空头"                    # DIF<DEA<0
    DEATH_CROSS = "死叉"                # DIF下穿DEA


class RSIStatus(Enum):
    """RSI状态枚举"""
    OVERBOUGHT = "超买"        # RSI > 70
    STRONG_BUY = "强势买入"    # 50 < RSI < 70
    NEUTRAL = "中性"          # 40 <= RSI <= 60
    WEAK = "弱势"             # 30 < RSI < 40
    OVERSOLD = "超卖"         # RSI < 30


@dataclass
class TrendAnalysisResult:
    """趋势分析结果"""
    code: str
    
    # 趋势判断
    trend_status: TrendStatus = TrendStatus.CONSOLIDATION
    ma_alignment: str = ""           # 均线排列描述
    trend_strength: float = 0.0      # 趋势强度 0-100
    
    # 均线数据
    ma5: float = 0.0
    ma10: float = 0.0
    ma20: float = 0.0
    ma50: float = 0.0
    ma60: float = 0.0
    ma200: float = 0.0
    current_price: float = 0.0
    
    # 乖离率（与 MA5 的偏离度）
    bias_ma5: float = 0.0            # (Close - MA5) / MA5 * 100
    bias_ma10: float = 0.0
    bias_ma20: float = 0.0
    
    # 量能分析
    volume_status: VolumeStatus = VolumeStatus.NORMAL
    volume_ratio_5d: float = 0.0     # 当日成交量/5日均量
    volume_trend: str = ""           # 量能趋势描述
    
    # 支撑压力
    support_ma5: bool = False        # MA5 是否构成支撑
    support_ma10: bool = False       # MA10 是否构成支撑
    resistance_levels: List[float] = field(default_factory=list)
    support_levels: List[float] = field(default_factory=list)

    # MACD 指标
    macd_dif: float = 0.0          # DIF 快线
    macd_dea: float = 0.0          # DEA 慢线
    macd_bar: float = 0.0           # MACD 柱状图
    macd_status: MACDStatus = MACDStatus.BULLISH
    macd_signal: str = ""            # MACD 信号描述

    # RSI 指标
    rsi_6: float = 0.0              # RSI(6) 短期
    rsi_12: float = 0.0             # RSI(12) 中期
    rsi_24: float = 0.0             # RSI(24) 长期
    rsi_status: RSIStatus = RSIStatus.NEUTRAL
    rsi_signal: str = ""              # RSI 信号描述

    # 买入信号
    buy_signal: BuySignal = BuySignal.WAIT
    signal_score: int = 0            # 综合评分 0-100
    signal_reasons: List[str] = field(default_factory=list)
    risk_factors: List[str] = field(default_factory=list)
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            'code': self.code,
            'trend_status': self.trend_status.value,
            'ma_alignment': self.ma_alignment,
            'trend_strength': self.trend_strength,
            'ma5': self.ma5,
            'ma10': self.ma10,
            'ma20': self.ma20,
            'ma50': self.ma50,
            'ma60': self.ma60,
            'ma200': self.ma200,
            'current_price': self.current_price,
            'bias_ma5': self.bias_ma5,
            'bias_ma10': self.bias_ma10,
            'bias_ma20': self.bias_ma20,
            'volume_status': self.volume_status.value,
            'volume_ratio_5d': self.volume_ratio_5d,
            'volume_trend': self.volume_trend,
            'support_ma5': self.support_ma5,
            'support_ma10': self.support_ma10,
            'buy_signal': self.buy_signal.value,
            'signal_score': self.signal_score,
            'signal_reasons': self.signal_reasons,
            'risk_factors': self.risk_factors,
            'macd_dif': self.macd_dif,
            'macd_dea': self.macd_dea,
            'macd_bar': self.macd_bar,
            'macd_status': self.macd_status.value,
            'macd_signal': self.macd_signal,
            'rsi_6': self.rsi_6,
            'rsi_12': self.rsi_12,
            'rsi_24': self.rsi_24,
            'rsi_status': self.rsi_status.value,
            'rsi_signal': self.rsi_signal,
        }


def resolve_market_profile(code: str, stock_name: str = "") -> Dict[str, Any]:
    """按市场返回追高阈值与措辞。

    只保留一份，供系统评分与提示词共用：两边各写一套阈值时，
    模型看到的"安全范围"和系统实际打分用的阈值会互相矛盾。
    """
    market = get_market_for_stock(code) or "cn"
    profile = {
        "cn": {
            "base_threshold_floor": 5.0,
            "strong_multiplier": 1.5,
            "near_ma_band": 2.0,
            "pullback_near_band": 3.0,
            "pullback_mid_band": 5.0,
            "support_tolerance": 0.02,
            "near_ma_reason": "介入好时机",
            "slightly_high_reason": "可小仓介入",
            "high_bias_risk": "严禁追高！",
            "strong_trend_reason": "可轻仓追踪",
            "pullback_near_reason": "回踩买点",
            "pullback_mid_reason": "观察支撑",
            "deep_pullback_risk": "可能破位",
            "support_ma5_score": 5,
            "support_ma10_score": 5,
            "support_ma5_reason": "MA5支撑有效",
            "support_ma10_reason": "MA10支撑有效",
        },
        "hk": {
            # 与系统提示词【港股】的 ≤3% 安全区保持同一口径
            "base_threshold_floor": 6.0,
            "strong_multiplier": 1.5,
            "near_ma_band": 3.0,
            "pullback_near_band": 4.0,
            "pullback_mid_band": 7.0,
            "support_tolerance": 0.03,
            "near_ma_reason": "可结合公告/回踩确认再介入",
            "slightly_high_reason": "可少量跟踪，但更适合等公告或回踩确认",
            "high_bias_risk": "不宜重仓追价，等待回踩或公告确认",
            "strong_trend_reason": "强势趋势中可小仓跟踪，但不宜重仓追价",
            "pullback_near_reason": "回踩后可结合公告或区间确认再介入",
            "pullback_mid_reason": "观察关键支撑与公告确认位",
            "deep_pullback_risk": "回撤过深，警惕区间失守",
            "support_ma5_score": 2,
            "support_ma10_score": 4,
            "support_ma5_reason": "短线均线附近企稳，可作为跟踪参考",
            "support_ma10_reason": "关键支撑位附近企稳，可作为回测确认",
        },
        "us": {
            # 与系统提示词【美股】的 ≤5% 安全区、>8% 不宜追高保持同一口径。
            # 此前 base 是 15%、安全区仍是 A 股的 2%，两处都偏离美股习惯。
            "base_threshold_floor": 8.0,
            "strong_multiplier": 1.6,
            "near_ma_band": 5.0,
            "pullback_near_band": 5.0,
            "pullback_mid_band": 9.0,
            "support_tolerance": 0.03,
            "near_ma_reason": "回踩后可考虑分批跟踪",
            "slightly_high_reason": "趋势延续可轻仓跟踪，避免一次性追价",
            "high_bias_risk": "追价风险较高，等待回踩、breakout retest 或下一次确认",
            "strong_trend_reason": "强势趋势中可继续跟踪，但宜分批并设置波动止损",
            "pullback_near_reason": "回踩后可考虑继续跟踪，但需结合市场环境确认",
            "pullback_mid_reason": "观察趋势线、VWAP 或关键均线附近是否重新企稳",
            "deep_pullback_risk": "回撤过深，趋势可能转弱",
            "support_ma5_score": 1,
            "support_ma10_score": 3,
            "support_ma5_reason": "短线回踩企稳，可辅助观察但不单独构成买点",
            "support_ma10_reason": "关键均线回踩企稳，可作为趋势延续确认",
        },
    }
    resolved = dict(profile.get(market, profile["cn"]))
    resolved["market"] = market

    # A-share sub-type adjustments: ST(±5%), 科创板/创业板(±20%), 北交所(±30%)
    if market == "cn":
        if is_st_stock(stock_name):
            resolved["base_threshold_floor"] = 3.0
            resolved["strong_multiplier"] = 1.3
            resolved["high_bias_risk"] = "ST 股涨跌停仅 ±5%，严禁追高！"
        elif is_bse_code(code):
            resolved["base_threshold_floor"] = 10.0
            resolved["strong_multiplier"] = 1.6
            resolved["high_bias_risk"] = "北交所涨跌幅 ±30%，高乖离率风险极大！"
        elif is_kc_cy_stock(code):
            resolved["base_threshold_floor"] = 8.0
            resolved["strong_multiplier"] = 1.6
            resolved["high_bias_risk"] = "科创板/创业板涨跌幅 ±20%，注意追高风险！"

    return resolved


class StockTrendAnalyzer:
    """
    股票趋势分析器

    基于用户交易理念实现：
    1. 趋势判断 - 按市场区分多头结构与趋势延续
    2. 乖离率检测 - 不追高，但港美股允许趋势跟踪
    3. 量能分析 - 关注缩量回踩、放量突破与放量下跌
    4. 买点识别 - A股偏 MA 回踩，港美股偏确认位/趋势延续
    5. MACD 指标 - 趋势确认和金叉死叉信号
    6. RSI 指标 - 超买超卖判断
    """
    
    # 交易参数配置（BIAS_THRESHOLD 从 Config 读取，见 _generate_signal）
    VOLUME_SHRINK_RATIO = 0.7   # 缩量判断阈值（当日量/5日均量）
    VOLUME_HEAVY_RATIO = 1.5    # 放量判断阈值
    MA_SUPPORT_TOLERANCE = 0.02  # MA 支撑判断容忍度（2%）

    # MACD 参数（标准12/26/9）
    MACD_FAST = 12              # 快线周期
    MACD_SLOW = 26             # 慢线周期
    MACD_SIGNAL = 9             # 信号线周期

    # RSI 参数
    RSI_SHORT = 6               # 短期RSI周期
    RSI_MID = 12               # 中期RSI周期
    RSI_LONG = 24              # 长期RSI周期
    RSI_OVERBOUGHT = 70        # 超买阈值
    RSI_OVERSOLD = 30          # 超卖阈值
    
    def __init__(self):
        """初始化分析器"""
        pass

    @staticmethod
    def _resolve_market_profile(code: str, stock_name: str = "") -> Dict[str, Any]:
        return resolve_market_profile(code, stock_name)

    def analyze(
        self,
        df: pd.DataFrame,
        code: str,
        stock_name: str = "",
        *,
        intraday: bool = False,
    ) -> TrendAnalysisResult:
        """
        分析股票趋势
        
        Args:
            df: 包含 OHLCV 数据的 DataFrame
            code: 股票代码
            stock_name: 股票名称（用于判断 ST 等特殊类型）
            intraday: 当日是否仍在交易时段；此时最后一根 K 线的成交量只是盘中累计值
            
        Returns:
            TrendAnalysisResult 分析结果
        """
        result = TrendAnalysisResult(code=code)
        result._stock_name = stock_name  # 暂存以便 _generate_signal 使用

        
        if df is None or df.empty or len(df) < 20:
            logger.warning(f"{code} 数据不足，无法进行趋势分析")
            result.risk_factors.append("数据不足，无法完成分析")
            return result
        
        # 确保数据按日期排序
        df = df.sort_values('date').reset_index(drop=True)
        
        # 计算均线
        df = self._calculate_mas(df)

        # 计算 MACD 和 RSI
        df = self._calculate_macd(df)
        df = self._calculate_rsi(df)

        # 获取最新数据
        latest = df.iloc[-1]
        result.current_price = float(latest['close'])
        result.ma5 = float(latest['MA5'])
        result.ma10 = float(latest['MA10'])
        result.ma20 = float(latest['MA20'])
        _ma50_raw = latest.get('MA50', 0)
        result.ma50 = 0.0 if (pd.isna(_ma50_raw)) else float(_ma50_raw)
        _ma60_raw = latest.get('MA60', 0)
        result.ma60 = 0.0 if (pd.isna(_ma60_raw)) else float(_ma60_raw)
        _ma200_raw = latest.get('MA200', 0)
        result.ma200 = 0.0 if (pd.isna(_ma200_raw)) else float(_ma200_raw)

        # 1. 趋势判断
        self._analyze_trend(df, result)

        # 2. 乖离率计算
        self._calculate_bias(result)

        # 3. 量能分析
        self._analyze_volume(df, result, intraday=intraday)

        # 4. 支撑压力分析
        self._analyze_support_resistance(df, result)

        # 5. MACD 分析
        self._analyze_macd(df, result)

        # 6. RSI 分析
        self._analyze_rsi(df, result)

        # 7. 生成买入信号
        self._generate_signal(result)

        return result
    
    def _calculate_mas(self, df: pd.DataFrame) -> pd.DataFrame:
        """计算均线。

        MA50 / MA200 是美股机构的常用趋势锚点（agent 提示词也引用它们），
        之前只算到 MA60，导致提示词要求关注的指标根本不存在。
        """
        df = df.copy()
        for period in (5, 10, 20, 50, 60):
            df[f'MA{period}'] = df['close'].rolling(window=period).mean()
        if len(df) >= 200:
            df['MA200'] = df['close'].rolling(window=200).mean()
        else:
            # 数据不足时设为 NaN，避免用短周期均线冒充长周期
            df['MA200'] = float('nan')
            logger.debug("数据不足 200 条（当前 %d 条），MA200 设为 NaN", len(df))
        return df

    def _calculate_macd(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        计算 MACD 指标

        公式：
        - EMA(12)：12日指数移动平均
        - EMA(26)：26日指数移动平均
        - DIF = EMA(12) - EMA(26)
        - DEA = EMA(DIF, 9)
        - MACD = (DIF - DEA) * 2
        """
        df = df.copy()

        # 计算快慢线 EMA
        ema_fast = df['close'].ewm(span=self.MACD_FAST, adjust=False).mean()
        ema_slow = df['close'].ewm(span=self.MACD_SLOW, adjust=False).mean()

        # 计算快线 DIF
        df['MACD_DIF'] = ema_fast - ema_slow

        # 计算信号线 DEA
        df['MACD_DEA'] = df['MACD_DIF'].ewm(span=self.MACD_SIGNAL, adjust=False).mean()

        # 计算柱状图
        df['MACD_BAR'] = (df['MACD_DIF'] - df['MACD_DEA']) * 2

        return df

    def _calculate_rsi(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        计算 RSI 指标（Wilder's smoothing）

        使用 Wilder 平滑移动平均（EWM alpha=1/n），与主流行情软件
        （TradingView、Wind、通达信）一致。

        公式：
        - RS = 平均上涨幅度 / 平均下跌幅度
        - RSI = 100 - (100 / (1 + RS))
        - 当 avg_loss == 0 时，RSI = 100（纯上涨周期）
        """
        df = df.copy()

        for period in [self.RSI_SHORT, self.RSI_MID, self.RSI_LONG]:
            # 计算价格变化
            delta = df['close'].diff()

            # 分离上涨和下跌
            gain = delta.where(delta > 0, 0)
            loss = -delta.where(delta < 0, 0)

            # 使用 Wilder's smoothing（EWM with alpha=1/period）
            avg_gain = gain.ewm(alpha=1 / period, adjust=False).mean()
            avg_loss = loss.ewm(alpha=1 / period, adjust=False).mean()

            # 计算 RS 和 RSI，显式处理 avg_loss == 0（纯上涨）的情况
            rs = avg_gain / avg_loss.replace(0, float('nan'))
            rsi = 100 - (100 / (1 + rs))
            # avg_loss == 0 → RS = inf → RSI = 100
            rsi = rsi.where(avg_loss != 0, 100.0)

            # 填充 NaN 值（数据不足时的起始段）
            rsi = rsi.fillna(50)  # 默认中性值

            # 添加到 DataFrame
            col_name = f'RSI_{period}'
            df[col_name] = rsi

        return df
    
    def _analyze_trend(self, df: pd.DataFrame, result: TrendAnalysisResult) -> None:
        """
        分析趋势状态
        
        核心逻辑：判断均线排列和趋势强度
        """
        ma5, ma10, ma20 = result.ma5, result.ma10, result.ma20
        
        # 判断均线排列
        if ma5 > ma10 > ma20:
            # 检查间距是否在扩大（强势）
            prev = df.iloc[-5] if len(df) >= 5 else df.iloc[-1]
            prev_spread = (prev['MA5'] - prev['MA20']) / prev['MA20'] * 100 if prev['MA20'] > 0 else 0
            curr_spread = (ma5 - ma20) / ma20 * 100 if ma20 > 0 else 0
            
            if curr_spread > prev_spread and curr_spread > 5:
                result.trend_status = TrendStatus.STRONG_BULL
                result.ma_alignment = "强势多头排列，均线发散上行"
                result.trend_strength = 90
            else:
                result.trend_status = TrendStatus.BULL
                result.ma_alignment = "多头排列 MA5>MA10>MA20"
                result.trend_strength = 75
                
        elif ma5 > ma10 and ma10 <= ma20:
            result.trend_status = TrendStatus.WEAK_BULL
            result.ma_alignment = "弱势多头，MA5>MA10 但 MA10≤MA20"
            result.trend_strength = 55
            
        elif ma5 < ma10 < ma20:
            prev = df.iloc[-5] if len(df) >= 5 else df.iloc[-1]
            prev_spread = (prev['MA20'] - prev['MA5']) / prev['MA5'] * 100 if prev['MA5'] > 0 else 0
            curr_spread = (ma20 - ma5) / ma5 * 100 if ma5 > 0 else 0
            
            if curr_spread > prev_spread and curr_spread > 5:
                result.trend_status = TrendStatus.STRONG_BEAR
                result.ma_alignment = "强势空头排列，均线发散下行"
                result.trend_strength = 10
            else:
                result.trend_status = TrendStatus.BEAR
                result.ma_alignment = "空头排列 MA5<MA10<MA20"
                result.trend_strength = 25
                
        elif ma5 < ma10 and ma10 >= ma20:
            result.trend_status = TrendStatus.WEAK_BEAR
            result.ma_alignment = "弱势空头，MA5<MA10 但 MA10≥MA20"
            result.trend_strength = 40
            
        else:
            result.trend_status = TrendStatus.CONSOLIDATION
            result.ma_alignment = "均线缠绕，趋势不明"
            result.trend_strength = 50
    
    def _calculate_bias(self, result: TrendAnalysisResult) -> None:
        """
        计算乖离率
        
        乖离率 = (现价 - 均线) / 均线 * 100%
        
        严进策略：乖离率超过 5% 不追高
        """
        price = result.current_price
        
        if result.ma5 > 0:
            result.bias_ma5 = (price - result.ma5) / result.ma5 * 100
        if result.ma10 > 0:
            result.bias_ma10 = (price - result.ma10) / result.ma10 * 100
        if result.ma20 > 0:
            result.bias_ma20 = (price - result.ma20) / result.ma20 * 100
    
    def _analyze_volume(
        self,
        df: pd.DataFrame,
        result: TrendAnalysisResult,
        *,
        intraday: bool = False,
    ) -> None:
        """
        分析量能

        偏好：缩量回调 > 放量上涨 > 缩量上涨 > 放量下跌

        盘中最后一根 K 线的成交量只是当日累计值，与"前 5 个完整交易日均量"
        不可比（10:00 时通常只到全天的一到两成）。若不区分，每只票都会被判成
        缩量，进而拿到 15 分和"缩量回调、洗盘"的正面解读。
        """
        if len(df) < 5:
            return
        
        latest = df.iloc[-1]
        # 前5个交易日的均量（不包含今日），需至少6行数据
        if len(df) >= 6:
            vol_5d_avg = df['volume'].iloc[-6:-1].mean()
        else:
            # 数据不足6行时，用除今日外的所有历史均量
            vol_5d_avg = df['volume'].iloc[:-1].mean()
        
        if vol_5d_avg > 0:
            result.volume_ratio_5d = float(latest['volume']) / vol_5d_avg

        if intraday:
            result.volume_status = VolumeStatus.INTRADAY_UNKNOWN
            result.volume_trend = "盘中成交量尚未走完，暂不判断量能形态"
            return
        
        # 判断价格变化
        prev_close = df.iloc[-2]['close']
        if not prev_close:
            result.volume_status = VolumeStatus.NORMAL
            result.volume_trend = "量能正常"
            return
        price_change = (latest['close'] - prev_close) / prev_close * 100
        
        # 量能状态判断
        if result.volume_ratio_5d >= self.VOLUME_HEAVY_RATIO:
            if price_change > 0:
                result.volume_status = VolumeStatus.HEAVY_VOLUME_UP
                result.volume_trend = "放量上涨，多头力量强劲"
            else:
                result.volume_status = VolumeStatus.HEAVY_VOLUME_DOWN
                result.volume_trend = "放量下跌，注意风险"
        elif result.volume_ratio_5d <= self.VOLUME_SHRINK_RATIO:
            if price_change > 0:
                result.volume_status = VolumeStatus.SHRINK_VOLUME_UP
                result.volume_trend = "缩量上涨，上攻动能不足"
            else:
                result.volume_status = VolumeStatus.SHRINK_VOLUME_DOWN
                result.volume_trend = "缩量回调，抛压减轻"
        else:
            result.volume_status = VolumeStatus.NORMAL
            result.volume_trend = "量能正常"
    
    def _analyze_support_resistance(self, df: pd.DataFrame, result: TrendAnalysisResult) -> None:
        """
        分析支撑压力位

        A股更偏 MA5/MA10 回踩支撑，港美股更偏关键均线或确认位
        """
        price = result.current_price
        profile = resolve_market_profile(result.code, getattr(result, '_stock_name', ''))
        tolerance = float(profile.get("support_tolerance", self.MA_SUPPORT_TOLERANCE))
        
        # 检查是否在 MA5 附近获得支撑
        if result.ma5 > 0:
            ma5_distance = abs(price - result.ma5) / result.ma5
            if ma5_distance <= tolerance and price >= result.ma5:
                result.support_ma5 = True
                result.support_levels.append(result.ma5)
        
        # 检查是否在 MA10 附近获得支撑
        if result.ma10 > 0:
            ma10_distance = abs(price - result.ma10) / result.ma10
            if ma10_distance <= tolerance and price >= result.ma10:
                result.support_ma10 = True
                if result.ma10 not in result.support_levels:
                    result.support_levels.append(result.ma10)
        
        # MA20 作为重要支撑
        if result.ma20 > 0 and price >= result.ma20:
            result.support_levels.append(result.ma20)
        
        # 近期高点作为压力
        if len(df) >= 20:
            recent_high = df['high'].iloc[-20:].max()
            if recent_high > price:
                result.resistance_levels.append(recent_high)

    def _analyze_macd(self, df: pd.DataFrame, result: TrendAnalysisResult) -> None:
        """
        分析 MACD 指标

        核心信号：
        - 零轴上金叉：最强买入信号
        - 金叉：DIF 上穿 DEA
        - 死叉：DIF 下穿 DEA
        """
        if len(df) < self.MACD_SLOW:
            result.macd_signal = "数据不足"
            return

        latest = df.iloc[-1]
        prev = df.iloc[-2]

        # 获取 MACD 数据
        result.macd_dif = float(latest['MACD_DIF'])
        result.macd_dea = float(latest['MACD_DEA'])
        result.macd_bar = float(latest['MACD_BAR'])

        # 判断金叉死叉
        prev_dif_dea = prev['MACD_DIF'] - prev['MACD_DEA']
        curr_dif_dea = result.macd_dif - result.macd_dea

        # 金叉：DIF 上穿 DEA
        is_golden_cross = prev_dif_dea <= 0 and curr_dif_dea > 0

        # 死叉：DIF 下穿 DEA
        is_death_cross = prev_dif_dea >= 0 and curr_dif_dea < 0

        # 零轴穿越
        prev_zero = prev['MACD_DIF']
        curr_zero = result.macd_dif
        is_crossing_up = prev_zero <= 0 and curr_zero > 0
        is_crossing_down = prev_zero >= 0 and curr_zero < 0

        # 判断 MACD 状态
        if is_golden_cross and curr_zero > 0:
            result.macd_status = MACDStatus.GOLDEN_CROSS_ZERO
            result.macd_signal = "⭐ 零轴上金叉，强烈买入信号！"
        elif is_crossing_up:
            result.macd_status = MACDStatus.CROSSING_UP
            result.macd_signal = "⚡ DIF上穿零轴，趋势转强"
        elif is_golden_cross:
            result.macd_status = MACDStatus.GOLDEN_CROSS
            result.macd_signal = "✅ 金叉，趋势向上"
        elif is_death_cross:
            result.macd_status = MACDStatus.DEATH_CROSS
            result.macd_signal = "❌ 死叉，趋势向下"
        elif is_crossing_down:
            result.macd_status = MACDStatus.CROSSING_DOWN
            result.macd_signal = "⚠️ DIF下穿零轴，趋势转弱"
        elif result.macd_dif > 0 and result.macd_dea > 0:
            result.macd_status = MACDStatus.BULLISH
            result.macd_signal = "✓ MACD 零轴上多头运行，动能偏强"
        elif result.macd_dif < 0 and result.macd_dea < 0:
            result.macd_status = MACDStatus.BEARISH
            result.macd_signal = "⚠ MACD 零轴下弱势运行，上行动能待修复"
        else:
            result.macd_status = MACDStatus.BULLISH
            result.macd_signal = "MACD 中性区域"

    def _analyze_rsi(self, df: pd.DataFrame, result: TrendAnalysisResult) -> None:
        """
        分析 RSI 指标

        核心判断：
        - RSI > 70：超买，谨慎追高
        - RSI < 30：超卖，关注反弹
        - 40-60：中性区域
        """
        if len(df) < self.RSI_LONG:
            result.rsi_signal = "数据不足"
            return

        latest = df.iloc[-1]

        # 获取 RSI 数据
        result.rsi_6 = float(latest[f'RSI_{self.RSI_SHORT}'])
        result.rsi_12 = float(latest[f'RSI_{self.RSI_MID}'])
        result.rsi_24 = float(latest[f'RSI_{self.RSI_LONG}'])

        # 以中期 RSI(12) 为主进行判断
        rsi_mid = result.rsi_12

        # 判断 RSI 状态
        if rsi_mid > self.RSI_OVERBOUGHT:
            result.rsi_status = RSIStatus.OVERBOUGHT
            result.rsi_signal = f"⚠️ RSI超买({rsi_mid:.1f}>70)，短期回调风险高"
        elif rsi_mid > 60:
            result.rsi_status = RSIStatus.STRONG_BUY
            result.rsi_signal = f"✅ RSI强势({rsi_mid:.1f})，多头力量充足"
        elif rsi_mid >= 40:
            result.rsi_status = RSIStatus.NEUTRAL
            result.rsi_signal = f" RSI中性({rsi_mid:.1f})，震荡整理中"
        elif rsi_mid >= self.RSI_OVERSOLD:
            result.rsi_status = RSIStatus.WEAK
            result.rsi_signal = f"⚡ RSI弱势({rsi_mid:.1f})，关注反弹"
        else:
            result.rsi_status = RSIStatus.OVERSOLD
            result.rsi_signal = f"⭐ RSI超卖({rsi_mid:.1f}<30)，反弹机会大"

    def _generate_signal(self, result: TrendAnalysisResult) -> None:
        """
        生成买入信号

        综合评分系统：
        - 趋势（30分）：多头排列得分高
        - 乖离率（20分）：接近 MA5 得分高
        - 量能（15分）：缩量回调得分高
        - 支撑（10分）：获得均线支撑得分高
        - MACD（15分）：金叉和多头得分高
        - RSI（10分）：超卖和强势得分高
        """
        score = 0
        reasons = []
        risks = []

        # === 趋势评分（30分）===
        trend_scores = {
            TrendStatus.STRONG_BULL: 30,
            TrendStatus.BULL: 26,
            TrendStatus.WEAK_BULL: 18,
            TrendStatus.CONSOLIDATION: 12,
            TrendStatus.WEAK_BEAR: 8,
            TrendStatus.BEAR: 4,
            TrendStatus.STRONG_BEAR: 0,
        }
        trend_score = trend_scores.get(result.trend_status, 12)
        score += trend_score

        if result.trend_status in [TrendStatus.STRONG_BULL, TrendStatus.BULL]:
            reasons.append(f"✅ {result.trend_status.value}，顺势做多")
        elif result.trend_status in [TrendStatus.BEAR, TrendStatus.STRONG_BEAR]:
            risks.append(f"⚠️ {result.trend_status.value}，不宜做多")

        # === 乖离率评分（20分，强势趋势补偿）===
        bias = result.bias_ma5
        if bias is None or (isinstance(bias, float) and math.isnan(bias)):
            bias = 0.0
        market_profile = self._resolve_market_profile(result.code, getattr(result, '_stock_name', ''))
        base_threshold = max(
            float(get_config().bias_threshold),
            float(market_profile["base_threshold_floor"]),
        )

        # Strong trend compensation: relax threshold for STRONG_BULL with high strength
        trend_strength = result.trend_strength
        if trend_strength is None or (isinstance(trend_strength, float) and math.isnan(trend_strength)):
            trend_strength = 0.0
        if result.trend_status == TrendStatus.STRONG_BULL and (trend_strength or 0) >= 70:
            effective_threshold = base_threshold * float(market_profile["strong_multiplier"])
            is_strong_trend = True
        else:
            effective_threshold = base_threshold
            is_strong_trend = False

        near_ma_band = float(market_profile.get("near_ma_band", 2.0))
        pullback_near_band = float(market_profile.get("pullback_near_band", 3.0))
        pullback_mid_band = float(market_profile.get("pullback_mid_band", 5.0))
        is_bearish_alignment = result.trend_status in (TrendStatus.BEAR, TrendStatus.STRONG_BEAR)
        if is_bearish_alignment:
            # 空头排列（MA5 < MA10 < MA20）下，价格位于 MA5 下方或贴近 MA5 属于均线反压/阴跌延续，
            # 不能当成多头趋势回踩买点加高分，否则会把空头弱势股误抬成“持有/观望”
            if bias < 0:
                if bias > -pullback_mid_band:
                    score += 4
                    risks.append(f"⚠️ 空头排列下受制于MA5({bias:.1f}%)，尚未止跌企稳")
                else:
                    score += 2
                    risks.append(f"⚠️ 空头趋势加速下探({bias:.1f}%)，切勿盲目左侧接刀")
            elif bias < near_ma_band:
                score += 8
                risks.append(f"⚡ 空头排列中短线反抽MA5({bias:+.1f}%)，上方MA10/MA20仍有压制")
            elif bias < base_threshold:
                score += 6
                risks.append(f"⚡ 空头趋势中短线反弹偏离MA5({bias:+.1f}%)，需确认能否扭转均线压制")
            else:
                score += 2
                risks.append(
                    f"❌ 空头趋势中短线乖离偏大({bias:+.1f}%>{base_threshold:.1f}%)，警惕超跌反抽遇阻回落"
                )
        elif result.trend_status == TrendStatus.WEAK_BEAR:
            if bias < 0:
                if bias > -pullback_near_band:
                    score += 12
                    reasons.append(f"⚡ 弱势调整中贴近MA5({bias:.1f}%)，需观察下方支撑确认")
                elif bias > -pullback_mid_band:
                    score += 10
                    reasons.append(f"⚡ 价格低于MA5({bias:.1f}%)，{market_profile['pullback_mid_reason']}")
                else:
                    score += 4
                    risks.append(f"⚠️ 乖离率过大({bias:.1f}%)，{market_profile['deep_pullback_risk']}")
            elif bias < near_ma_band:
                score += 12
                reasons.append(f"⚡ 价格重回MA5上方({bias:+.1f}%)，观察MA10压制能否化解")
            elif bias < base_threshold:
                score += 10
                reasons.append(f"⚡ 价格略高于MA5({bias:.1f}%)，{market_profile['slightly_high_reason']}")
            else:
                score += 4
                risks.append(
                    f"❌ 乖离率过高({bias:.1f}%>{base_threshold:.1f}%)，{market_profile['high_bias_risk']}"
                )
        elif bias < 0:
            # Price below MA5 (pullback in non-bearish structure)
            if bias > -pullback_near_band:
                score += 20
                reasons.append(f"✅ 价格略低于MA5({bias:.1f}%)，{market_profile['pullback_near_reason']}")
            elif bias > -pullback_mid_band:
                score += 16
                reasons.append(f"✅ 价格回踩MA5({bias:.1f}%)，{market_profile['pullback_mid_reason']}")
            else:
                score += 8
                risks.append(f"⚠️ 乖离率过大({bias:.1f}%)，{market_profile['deep_pullback_risk']}")
        elif bias < near_ma_band:
            score += 18
            reasons.append(f"✅ 价格贴近MA5({bias:.1f}%)，{market_profile['near_ma_reason']}")
        elif bias < base_threshold:
            score += 14
            reasons.append(f"⚡ 价格略高于MA5({bias:.1f}%)，{market_profile['slightly_high_reason']}")
        elif bias > effective_threshold:
            score += 4
            risks.append(
                f"❌ 乖离率过高({bias:.1f}%>{effective_threshold:.1f}%)，{market_profile['high_bias_risk']}"
            )
        elif bias > base_threshold and is_strong_trend:
            score += 10
            reasons.append(
                f"⚡ 强势趋势中乖离率偏高({bias:.1f}%)，{market_profile['strong_trend_reason']}"
            )
        else:
            score += 4
            risks.append(
                f"❌ 乖离率过高({bias:.1f}%>{base_threshold:.1f}%)，{market_profile['high_bias_risk']}"
            )

        # === 量能评分（15分）===
        volume_scores = {
            VolumeStatus.SHRINK_VOLUME_DOWN: 15,  # 缩量回调最佳
            VolumeStatus.HEAVY_VOLUME_UP: 12,     # 放量上涨次之
            VolumeStatus.NORMAL: 10,
            VolumeStatus.INTRADAY_UNKNOWN: 10,    # 盘中量能不可判定，按中性处理
            VolumeStatus.SHRINK_VOLUME_UP: 6,     # 无量上涨较差
            VolumeStatus.HEAVY_VOLUME_DOWN: 0,    # 放量下跌最差
        }
        vol_score = volume_scores.get(result.volume_status, 8)
        score += vol_score

        if result.volume_status == VolumeStatus.SHRINK_VOLUME_DOWN:
            reasons.append("✅ 缩量回调，抛压减轻")
        elif result.volume_status == VolumeStatus.HEAVY_VOLUME_DOWN:
            risks.append("⚠️ 放量下跌，注意风险")

        # === 支撑评分（按市场区别解释；空头排列下不把均线反抽当成回踩支撑买点）===
        if not is_bearish_alignment:
            if result.support_ma5:
                score += int(market_profile["support_ma5_score"])
                reasons.append(f"✅ {market_profile['support_ma5_reason']}")
            if result.support_ma10:
                score += int(market_profile["support_ma10_score"])
                reasons.append(f"✅ {market_profile['support_ma10_reason']}")

        # === MACD 评分（15分）===
        macd_scores = {
            MACDStatus.GOLDEN_CROSS_ZERO: 15,  # 零轴上金叉最强
            MACDStatus.GOLDEN_CROSS: 12,      # 金叉
            MACDStatus.CROSSING_UP: 10,       # 上穿零轴
            MACDStatus.BULLISH: 8,            # 多头
            MACDStatus.BEARISH: 2,            # 空头
            MACDStatus.CROSSING_DOWN: 0,       # 下穿零轴
            MACDStatus.DEATH_CROSS: 0,        # 死叉
        }
        macd_score = macd_scores.get(result.macd_status, 5)
        score += macd_score

        if result.macd_status in [MACDStatus.GOLDEN_CROSS_ZERO, MACDStatus.GOLDEN_CROSS]:
            reasons.append(f"✅ {result.macd_signal}")
        elif result.macd_status in [MACDStatus.DEATH_CROSS, MACDStatus.CROSSING_DOWN]:
            risks.append(f"⚠️ {result.macd_signal}")
        else:
            reasons.append(result.macd_signal)

        # === RSI 评分（10分）===
        rsi_scores = {
            RSIStatus.OVERSOLD: 10,       # 超卖最佳
            RSIStatus.STRONG_BUY: 8,     # 强势
            RSIStatus.NEUTRAL: 5,        # 中性
            RSIStatus.WEAK: 3,            # 弱势
            RSIStatus.OVERBOUGHT: 0,       # 超买最差
        }
        rsi_score = rsi_scores.get(result.rsi_status, 5)
        score += rsi_score

        if result.rsi_status in [RSIStatus.OVERSOLD, RSIStatus.STRONG_BUY]:
            reasons.append(f"✅ {result.rsi_signal}")
        elif result.rsi_status == RSIStatus.OVERBOUGHT:
            risks.append(f"⚠️ {result.rsi_signal}")
        else:
            reasons.append(result.rsi_signal)

        # === 综合判断 ===
        result.signal_score = score
        result.signal_reasons = reasons
        result.risk_factors = risks

        # 生成买入信号（空头排列下禁止给出“持有”，避免把下跌趋势反抽误标为持有）
        if score >= 75 and result.trend_status in [TrendStatus.STRONG_BULL, TrendStatus.BULL]:
            result.buy_signal = BuySignal.STRONG_BUY
        elif score >= 60 and result.trend_status in [TrendStatus.STRONG_BULL, TrendStatus.BULL, TrendStatus.WEAK_BULL]:
            result.buy_signal = BuySignal.BUY
        elif score >= 45 and not is_bearish_alignment:
            result.buy_signal = BuySignal.HOLD
        elif score >= 32:
            result.buy_signal = BuySignal.WAIT
        elif result.trend_status in [TrendStatus.BEAR, TrendStatus.STRONG_BEAR] and score < 25:
            result.buy_signal = BuySignal.STRONG_SELL
        else:
            result.buy_signal = BuySignal.SELL
    
    def format_analysis(self, result: TrendAnalysisResult) -> str:
        """
        格式化分析结果为文本

        Args:
            result: 分析结果

        Returns:
            格式化的分析文本
        """
        lines = [
            f"=== {result.code} 趋势分析 ===",
            f"",
            f"📊 趋势判断: {result.trend_status.value}",
            f"   均线排列: {result.ma_alignment}",
            f"   趋势强度: {result.trend_strength}/100",
            f"",
            f"📈 均线数据:",
            f"   现价: {result.current_price:.2f}",
            f"   MA5:  {result.ma5:.2f} (乖离 {result.bias_ma5:+.2f}%)",
            f"   MA10: {result.ma10:.2f} (乖离 {result.bias_ma10:+.2f}%)",
            f"   MA20: {result.ma20:.2f} (乖离 {result.bias_ma20:+.2f}%)",
            f"",
            f"📊 量能分析: {result.volume_status.value}",
            f"   量比(vs5日): {result.volume_ratio_5d:.2f}",
            f"   量能趋势: {result.volume_trend}",
            f"",
            f"📈 MACD指标: {result.macd_status.value}",
            f"   DIF: {result.macd_dif:.4f}",
            f"   DEA: {result.macd_dea:.4f}",
            f"   MACD: {result.macd_bar:.4f}",
            f"   信号: {result.macd_signal}",
            f"",
            f"📊 RSI指标: {result.rsi_status.value}",
            f"   RSI(6): {result.rsi_6:.1f}",
            f"   RSI(12): {result.rsi_12:.1f}",
            f"   RSI(24): {result.rsi_24:.1f}",
            f"   信号: {result.rsi_signal}",
            f"",
            f"🎯 操作建议: {result.buy_signal.value}",
            f"   综合评分: {result.signal_score}/100",
        ]

        if result.signal_reasons:
            lines.append(f"")
            lines.append(f"✅ 买入理由:")
            for reason in result.signal_reasons:
                lines.append(f"   {reason}")

        if result.risk_factors:
            lines.append(f"")
            lines.append(f"⚠️ 风险因素:")
            for risk in result.risk_factors:
                lines.append(f"   {risk}")

        return "\n".join(lines)


def analyze_stock(df: pd.DataFrame, code: str) -> TrendAnalysisResult:
    """
    便捷函数：分析单只股票
    
    Args:
        df: 包含 OHLCV 数据的 DataFrame
        code: 股票代码
        
    Returns:
        TrendAnalysisResult 分析结果
    """
    analyzer = StockTrendAnalyzer()
    return analyzer.analyze(df, code)


if __name__ == "__main__":
    # 测试代码
    logging.basicConfig(level=logging.INFO)
    
    # 模拟数据测试
    import numpy as np
    
    dates = pd.date_range(start='2025-01-01', periods=60, freq='D')
    np.random.seed(42)
    
    # 模拟多头排列的数据
    base_price = 10.0
    prices = [base_price]
    for i in range(59):
        change = np.random.randn() * 0.02 + 0.003  # 轻微上涨趋势
        prices.append(prices[-1] * (1 + change))
    
    df = pd.DataFrame({
        'date': dates,
        'open': prices,
        'high': [p * (1 + np.random.uniform(0, 0.02)) for p in prices],
        'low': [p * (1 - np.random.uniform(0, 0.02)) for p in prices],
        'close': prices,
        'volume': [np.random.randint(1000000, 5000000) for _ in prices],
    })
    
    analyzer = StockTrendAnalyzer()
    result = analyzer.analyze(df, '000001')
    print(analyzer.format_analysis(result))
