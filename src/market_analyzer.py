# -*- coding: utf-8 -*-
"""
===================================
大盘复盘分析模块
===================================

职责：
1. 获取大盘指数数据（上证、深证、创业板）
2. 搜索市场新闻形成复盘情报
3. 使用大模型生成每日大盘复盘报告
"""

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional, Dict, Any, List

import pandas as pd

from src.config import get_config
from src.search_service import SearchService
from src.core.market_profile import get_profile, MarketProfile
from src.core.market_strategy import get_market_strategy_blueprint
from data_provider.base import DataFetcherManager

logger = logging.getLogger(__name__)


MARKET_REVIEW_SYSTEM_PROMPT = (
    "你是一位专业的大盘复盘分析师。"
    "必须严格遵循用户给出的市场、语言、结构和输出格式要求。"
    "除非用户明确要求，否则不要输出 JSON 或代码块。"
)


@dataclass
class MarketIndex:
    """大盘指数数据"""
    code: str                    # 指数代码
    name: str                    # 指数名称
    current: float = 0.0         # 当前点位
    change: float = 0.0          # 涨跌点数
    change_pct: float = 0.0      # 涨跌幅(%)
    open: float = 0.0            # 开盘点位
    high: float = 0.0            # 最高点位
    low: float = 0.0             # 最低点位
    prev_close: float = 0.0      # 昨收点位
    volume: float = 0.0          # 成交量（手）
    amount: float = 0.0          # 成交额（元）
    amplitude: float = 0.0       # 振幅(%)
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            'code': self.code,
            'name': self.name,
            'current': self.current,
            'change': self.change,
            'change_pct': self.change_pct,
            'open': self.open,
            'high': self.high,
            'low': self.low,
            'volume': self.volume,
            'amount': self.amount,
            'amplitude': self.amplitude,
        }


@dataclass
class MarketOverview:
    """市场概览数据"""
    date: str                           # 日期
    indices: List[MarketIndex] = field(default_factory=list)  # 主要指数
    up_count: int = 0                   # 上涨家数
    down_count: int = 0                 # 下跌家数
    flat_count: int = 0                 # 平盘家数
    limit_up_count: int = 0             # 涨停家数
    limit_down_count: int = 0           # 跌停家数
    total_amount: float = 0.0           # 两市成交额（亿元）
    northbound_flow: Optional[float] = None  # 北向资金净流入（亿元）
    macro_snapshot: Dict[str, Dict[str, Any]] = field(default_factory=dict)  # 美股宏观快照
    session: str = "closed"             # 市场时段: pre_market / trading / post_market / closed
    us_extended_context: Dict[str, Any] = field(default_factory=dict)  # SPY/QQQ/SMH盘前+恐慌贪婪+宏观日历
    
    # 板块涨幅榜
    top_sectors: List[Dict] = field(default_factory=list)     # 涨幅前5板块
    bottom_sectors: List[Dict] = field(default_factory=list)  # 跌幅前5板块


class MarketAnalyzer:
    """
    大盘复盘分析器
    
    功能：
    1. 获取大盘指数实时行情
    2. 获取市场涨跌统计
    3. 获取板块涨跌榜
    4. 搜索市场新闻
    5. 生成大盘复盘报告
    """
    
    def __init__(
        self,
        search_service: Optional[SearchService] = None,
        analyzer=None,
        region: str = "cn",
    ):
        """
        初始化大盘分析器

        Args:
            search_service: 搜索服务实例
            analyzer: AI分析器实例（用于调用LLM）
            region: 市场区域 cn=A股 hk=港股 us=美股
        """
        self.config = get_config()
        self.search_service = search_service
        self.analyzer = analyzer
        self.data_manager = DataFetcherManager()
        self.region = region if region in ("cn", "hk", "us") else "cn"
        self.profile: MarketProfile = get_profile(self.region)
        self.strategy = get_market_strategy_blueprint(self.region)

    def get_market_overview(self) -> MarketOverview:
        """
        获取市场概览数据
        
        Returns:
            MarketOverview: 市场概览数据对象
        """
        try:
            from src.core.trading_calendar import get_market_session, get_market_today

            today = get_market_today(self.region).isoformat()
            session = get_market_session(self.region)
        except Exception:
            today = datetime.now().strftime('%Y-%m-%d')
            session = "closed"
        overview = MarketOverview(date=today, session=session)
        
        # 1. 获取主要指数行情（按 region 切换 A 股/美股）
        overview.indices = self._get_main_indices()

        # 2. 获取涨跌统计（A 股有，美股无等效数据）
        if self.profile.has_market_stats:
            self._get_market_statistics(overview)

        # 3. 获取板块涨跌榜（A 股有，美股暂无）
        if self.profile.has_sector_rankings:
            self._get_sector_rankings(overview)
        
        # 4. 获取市场关键资金/宏观信号
        if self.region == "cn":
            self._get_northbound_flow(overview)
        elif self.region == "us":
            self._get_us_macro_snapshot(overview)
        
        return overview

    
    def _get_main_indices(self) -> List[MarketIndex]:
        """获取主要指数实时行情"""
        indices = []

        try:
            logger.info("[大盘] 获取主要指数实时行情...")

            # 使用 DataFetcherManager 获取指数行情（按 region 切换）
            data_list = self.data_manager.get_main_indices(region=self.region)

            if data_list:
                for item in data_list:
                    index = MarketIndex(
                        code=item['code'],
                        name=item['name'],
                        current=item['current'],
                        change=item['change'],
                        change_pct=item['change_pct'],
                        open=item['open'],
                        high=item['high'],
                        low=item['low'],
                        prev_close=item['prev_close'],
                        volume=item['volume'],
                        amount=item['amount'],
                        amplitude=item['amplitude']
                    )
                    indices.append(index)

            if not indices:
                logger.warning("[大盘] 所有行情数据源失败，将依赖新闻搜索进行分析")
            else:
                logger.info(f"[大盘] 获取到 {len(indices)} 个指数行情")

        except Exception as e:
            logger.error(f"[大盘] 获取指数行情失败: {e}")

        return indices

    def _get_market_statistics(self, overview: MarketOverview):
        """获取市场涨跌统计"""
        try:
            logger.info("[大盘] 获取市场涨跌统计...")

            stats = self.data_manager.get_market_stats()

            if stats:
                overview.up_count = stats.get('up_count', 0)
                overview.down_count = stats.get('down_count', 0)
                overview.flat_count = stats.get('flat_count', 0)
                overview.limit_up_count = stats.get('limit_up_count', 0)
                overview.limit_down_count = stats.get('limit_down_count', 0)
                overview.total_amount = stats.get('total_amount', 0.0)

                logger.info(f"[大盘] 涨:{overview.up_count} 跌:{overview.down_count} 平:{overview.flat_count} "
                          f"涨停:{overview.limit_up_count} 跌停:{overview.limit_down_count} "
                          f"成交额:{overview.total_amount:.0f}亿")

        except Exception as e:
            logger.error(f"[大盘] 获取涨跌统计失败: {e}")

    def _get_sector_rankings(self, overview: MarketOverview):
        """获取板块涨跌榜"""
        try:
            logger.info("[大盘] 获取板块涨跌榜...")

            top_sectors, bottom_sectors = self.data_manager.get_sector_rankings(5)

            if top_sectors or bottom_sectors:
                overview.top_sectors = top_sectors
                overview.bottom_sectors = bottom_sectors

                logger.info(f"[大盘] 领涨板块: {[s['name'] for s in overview.top_sectors]}")
                logger.info(f"[大盘] 领跌板块: {[s['name'] for s in overview.bottom_sectors]}")

        except Exception as e:
            logger.error(f"[大盘] 获取板块涨跌榜失败: {e}")

    def _get_northbound_flow(self, overview: MarketOverview):
        """获取北向资金净流入。"""
        try:
            logger.info("[大盘] 获取北向资金...")
            payload = self.data_manager.get_northbound_flow()
            flow = payload.get("net_inflow")
            if flow is not None:
                overview.northbound_flow = float(flow)
                logger.info(f"[大盘] 北向资金净流入: {overview.northbound_flow:.2f}亿")
        except Exception as e:
            logger.warning(f"[大盘] 获取北向资金失败: {e}")

    def _get_us_macro_snapshot(self, overview: MarketOverview):
        """获取美股宏观快照 + SPY/QQQ/SMH 盘前/盘中状态 + 恐慌贪婪指数 + 宏观日历。"""
        try:
            logger.info("[大盘] 获取美股宏观快照...")
            snapshot = self.data_manager.get_macro_snapshot(region="us")
            if snapshot:
                overview.macro_snapshot = snapshot
                logger.info(f"[大盘] 获取到 {len(snapshot)} 个宏观指标")
        except Exception as e:
            logger.warning(f"[大盘] 获取美股宏观快照失败: {e}")

        try:
            if hasattr(self.data_manager, "get_us_macro_and_index_context"):
                ext_ctx = self.data_manager.get_us_macro_and_index_context()
                if isinstance(ext_ctx, dict) and ext_ctx:
                    overview.us_extended_context = ext_ctx
                    if not overview.macro_snapshot and isinstance(ext_ctx.get("macro"), dict):
                        overview.macro_snapshot = ext_ctx["macro"]
        except Exception as exc:
            logger.debug("[大盘] 获取美股扩展盘前/恐慌贪婪/宏观日历快照跳过: %s", exc)

    @staticmethod
    def _format_us_extended_briefing_lines(overview: MarketOverview, locale: str = "zh") -> List[str]:
        """格式化 SPY/QQQ/SMH 盘前/盘中风向、恐慌贪婪指数与宏观高危日历。"""
        ext = getattr(overview, "us_extended_context", None)
        if not isinstance(ext, dict) or not ext:
            return []
        lines: List[str] = []

        indices = ext.get("indices") if isinstance(ext.get("indices"), dict) else {}
        etf_bits: List[str] = []
        for sym in ("SPY", "QQQ", "SMH"):
            info = indices.get(sym)
            if not isinstance(info, dict) or info.get("price") is None:
                continue
            chg = info.get("change_pct")
            chg_txt = f" ({chg:+.2f}%)" if isinstance(chg, (int, float)) else ""
            tag = ""
            if info.get("is_premarket"):
                tag = " [盘前]" if locale != "en" else " [Pre-Mkt]"
            vwap_flag = info.get("above_vwap")
            if vwap_flag is True:
                vwap_txt = " 站上VWAP" if locale != "en" else " >VWAP"
            elif vwap_flag is False:
                vwap_txt = " 跌破VWAP" if locale != "en" else " <VWAP"
            else:
                vwap_txt = ""
            etf_bits.append(f"{sym} ${info['price']}{chg_txt}{tag}{vwap_txt}")
        if etf_bits:
            prefix = "核心ETF实时风向" if locale != "en" else "Core ETF Live Tape"
            lines.append(f"- {prefix}: {' | '.join(etf_bits)}")

        fg = ext.get("fear_greed") if isinstance(ext.get("fear_greed"), dict) else {}
        if fg.get("score") is not None:
            fg_label = fg.get("label_zh") if locale != "en" else (fg.get("rating") or fg.get("label_zh") or "")
            prefix = "市场恐慌与贪婪指数" if locale != "en" else "Fear & Greed Index"
            lines.append(f"- {prefix}: {fg['score']}/100 ({fg_label})")

        mcal = ext.get("macro_calendar") if isinstance(ext.get("macro_calendar"), dict) else {}
        if mcal.get("warning_banner"):
            prefix = "今日宏观排雷日历" if locale != "en" else "Macro Event Alert"
            lines.append(f"- {prefix}: {mcal['warning_banner']}")
        elif mcal.get("upcoming_events"):
            ev_names = ", ".join(
                f"{ev.get('date')} {ev.get('name')}"
                for ev in (mcal.get("upcoming_events") or [])[:2]
                if isinstance(ev, dict)
            )
            if ev_names:
                prefix = "近期宏观日程" if locale != "en" else "Upcoming Macro Schedule"
                lines.append(f"- {prefix}: {ev_names}")
        if mcal.get("yield_spread_10y2y") is not None:
            prefix = "10Y-2Y美债利差" if locale != "en" else "10Y-2Y Yield Spread"
            lines.append(f"- {prefix}: {mcal['yield_spread_10y2y']:+.2f}%")

        return lines

    @staticmethod
    def _format_macro_snapshot_lines(snapshot: Dict[str, Dict[str, Any]], locale: str = "zh") -> List[str]:
        """格式化宏观快照为文本行。"""
        label_map = {
            "treasury_10y": ("10Y Treasury Yield", "10年美债收益率"),
            "dxy": ("US Dollar Index", "美元指数"),
            "vix": ("VIX", "VIX波动率"),
        }
        lines: List[str] = []
        for key in ("treasury_10y", "dxy", "vix"):
            item = snapshot.get(key) or {}
            value = item.get("value")
            if value is None:
                continue
            change_pct = item.get("change_pct")
            unit = item.get("unit") or ""
            label = label_map.get(key, (key, key))[0 if locale == "en" else 1]
            change_text = ""
            if isinstance(change_pct, (int, float)):
                change_text = f" ({change_pct:+.2f}%)"
            lines.append(f"- {label}: {value}{unit}{change_text}")
        return lines
    
    def search_market_news(self) -> List[Dict]:
        """
        搜索市场新闻
        
        Returns:
            新闻列表
        """
        if not self.search_service:
            logger.warning("[大盘] 搜索服务未配置，跳过新闻搜索")
            return []
        
        all_news = []

        # 按 region（及美股盘前时段）使用高时效新闻搜索词，避免匹配到门户行情导航首页或数日前旧综述
        search_queries = list(self.profile.news_queries)
        if self.region == "us":
            try:
                from src.core.trading_calendar import get_market_session

                us_sess = get_market_session("us")
                if us_sess == "pre_market":
                    search_queries = [
                        "US stock market premarket futures today news",
                        "Wall Street S&P 500 Nasdaq overnight earnings macro news",
                        "美股 盘前 期指 华尔街 最新消息",
                    ]
                elif us_sess == "post_market":
                    search_queries = [
                        "US stock market close today Wall Street S&P 500 Nasdaq wrap",
                        "US stocks after hours earnings movers market recap today",
                        "美股 收盘 复盘 华尔街 今日行情",
                    ]
            except Exception:
                pass
        
        try:
            logger.info("[大盘] 开始搜索市场新闻...")
            
            # 根据 region 设置搜索上下文名称，避免美股搜索被解读为 A 股语境
            market_name = {
                "cn": "A股大盘",
                "hk": "港股大盘",
                "us": "US market",
            }.get(self.region, "大盘")
            for query in search_queries:
                response = self.search_service.search_stock_news(
                    stock_code="market",
                    stock_name=market_name,
                    max_results=3,
                    focus_keywords=query.split()
                )
                if response and response.results:
                    all_news.extend(response.results)
                    logger.info(f"[大盘] 搜索 '{query}' 获取 {len(response.results)} 条结果")
            
            logger.info(f"[大盘] 共获取 {len(all_news)} 条市场新闻")
            
        except Exception as e:
            logger.error(f"[大盘] 搜索市场新闻失败: {e}")
        
        return all_news
    
    def generate_market_review(self, overview: MarketOverview, news: List) -> str:
        """
        使用大模型生成大盘复盘报告
        
        Args:
            overview: 市场概览数据
            news: 市场新闻列表 (SearchResult 对象列表)
            
        Returns:
            大盘复盘报告文本
        """
        if not self.analyzer or not self.analyzer.is_available():
            logger.warning("[大盘] AI分析器未配置或不可用，使用模板生成报告")
            return self._generate_template_review(overview, news)
        
        # 构建 Prompt
        prompt = self._build_review_prompt(overview, news)
        
        logger.info("[大盘] 调用大模型生成复盘报告...")
        # Use the public generate_text() entry point — never access private analyzer attributes.
        review = self.analyzer.generate_text(
            prompt,
            max_tokens=8192,
            temperature=get_config().llm_temperature,
            system_prompt=MARKET_REVIEW_SYSTEM_PROMPT,
        )

        if review:
            logger.info("[大盘] 复盘报告生成成功，长度: %d 字符", len(review))
            # Inject structured data tables into LLM prose sections
            return self._inject_data_into_review(review, overview)
        else:
            logger.warning("[大盘] 大模型返回为空，使用模板报告")
            return self._generate_template_review(overview, news)
    
    def _inject_data_into_review(self, review: str, overview: MarketOverview) -> str:
        """Inject structured data tables into the corresponding LLM prose sections."""
        import re

        # Build data blocks
        stats_block = self._build_stats_block(overview)
        indices_block = self._build_indices_block(overview)
        sector_block = self._build_sector_block(overview)

        # Inject market stats after "### 一、市场总结" / "### 1. Market Summary" (allowing optional heading emoji)
        if stats_block:
            review = self._insert_after_section(
                review,
                r'###[^\r\n]*?(?:一、市场总结|1\.\s*Market Summary)',
                stats_block,
            )

        # Inject indices table after "### 二、指数点评" / "### 2. Index Commentary" (allowing optional heading emoji)
        if indices_block:
            review = self._insert_after_section(
                review,
                r'###[^\r\n]*?(?:二、指数点评|2\.\s*Index Commentary)',
                indices_block,
            )

        # Inject sector rankings after "### 四、热点解读" / "### 4. Sector/Theme Highlights" (allowing optional heading emoji)
        if sector_block:
            review = self._insert_after_section(
                review,
                r'###[^\r\n]*?(?:四、热点解读|4\.\s*Sector/Theme Highlights)',
                sector_block,
            )

        return review

    @staticmethod
    def _insert_after_section(text: str, heading_pattern: str, block: str) -> str:
        """Insert a data block at the end of a markdown section (before the next ### heading)."""
        import re
        # Find the heading
        match = re.search(heading_pattern, text)
        if not match:
            return text
        start = match.end()
        # Find the next ### heading after this one
        next_heading = re.search(r'\n###\s', text[start:])
        if next_heading:
            insert_pos = start + next_heading.start()
        else:
            # No next heading — append at end
            insert_pos = len(text)
        # Insert the block before the next heading, with spacing
        return text[:insert_pos].rstrip() + '\n\n' + block + '\n\n' + text[insert_pos:].lstrip('\n')

    def _build_stats_block(self, overview: MarketOverview) -> str:
        """Build market statistics block."""
        has_stats = overview.up_count or overview.down_count or overview.total_amount
        if not has_stats:
            return ""
        lines = [
            f"> [市场广度] 上涨 **{overview.up_count}** 家 / 下跌 **{overview.down_count}** 家 / "
            f"平盘 **{overview.flat_count}** 家 | "
            f"涨停 **{overview.limit_up_count}** / 跌停 **{overview.limit_down_count}** | "
            f"成交额 **{overview.total_amount:.0f}** 亿"
        ]
        return "\n".join(lines)

    def _build_indices_block(self, overview: MarketOverview) -> str:
        """构建指数行情表格（不含振幅）"""
        if not overview.indices:
            return ""
        lines = [
            "| 指数 | 最新 | 涨跌幅 | 成交额(亿) |",
            "|------|------|--------|-----------|"]
        for idx in overview.indices:
            arrow = "-" if idx.change_pct < 0 else "+" if idx.change_pct > 0 else "="
            amount_raw = idx.amount or 0.0
            if amount_raw == 0.0:
                # Yahoo Finance 不提供成交额，显示 N/A 避免误解
                amount_str = "N/A"
            elif amount_raw > 1e6:
                amount_str = f"{amount_raw / 1e8:.0f}"
            else:
                amount_str = f"{amount_raw:.0f}"
            lines.append(f"| {idx.name} | {idx.current:.2f} | {arrow} {idx.change_pct:+.2f}% | {amount_str} |")
        return "\n".join(lines)

    def _build_sector_block(self, overview: MarketOverview) -> str:
        """Build sector ranking block."""
        if not overview.top_sectors and not overview.bottom_sectors:
            return ""
        lines = []
        if overview.top_sectors:
            top = " | ".join(
                [f"**{s['name']}**({s['change_pct']:+.2f}%)" for s in overview.top_sectors[:5]]
            )
            lines.append(f"> [领涨] {top}")
        if overview.bottom_sectors:
            bot = " | ".join(
                [f"**{s['name']}**({s['change_pct']:+.2f}%)" for s in overview.bottom_sectors[:5]]
            )
            lines.append(f"> [领跌] {bot}")
        return "\n".join(lines)

    def _build_review_prompt(self, overview: MarketOverview, news: List) -> str:
        """构建复盘报告 Prompt"""
        # 指数行情信息（简洁格式，不用emoji）
        indices_text = ""
        for idx in overview.indices:
            direction = "↑" if idx.change_pct > 0 else "↓" if idx.change_pct < 0 else "-"
            indices_text += f"- {idx.name}: {idx.current:.2f} ({direction}{abs(idx.change_pct):.2f}%)\n"
        
        # 板块信息
        top_sectors_text = ", ".join([f"{s['name']}({s['change_pct']:+.2f}%)" for s in overview.top_sectors[:3]])
        bottom_sectors_text = ", ".join([f"{s['name']}({s['change_pct']:+.2f}%)" for s in overview.bottom_sectors[:3]])
        us_macro_lines = self._format_macro_snapshot_lines(overview.macro_snapshot, locale="en")
        cn_macro_lines = self._format_macro_snapshot_lines(overview.macro_snapshot, locale="zh")
        
        # 新闻信息 - 支持 SearchResult 对象或字典
        news_text = ""
        for i, n in enumerate(news[:6], 1):
            # 兼容 SearchResult 对象和字典
            if hasattr(n, 'title'):
                title = n.title[:50] if n.title else ''
                snippet = n.snippet[:100] if n.snippet else ''
            else:
                title = n.get('title', '')[:50]
                snippet = n.get('snippet', '')[:100]
            news_text += f"{i}. {title}\n   {snippet}\n"
        
        # 按 region 组装市场概况与板块区块（美股无涨跌家数、板块数据）
        stats_block = ""
        sector_block = ""
        macro_block = ""
        if self.region == "us":
            if self.profile.has_market_stats:
                stats_block = f"""## Market Overview
- Up: {overview.up_count} | Down: {overview.down_count} | Flat: {overview.flat_count}
- Limit up: {overview.limit_up_count} | Limit down: {overview.limit_down_count}
- Total volume (CNY bn): {overview.total_amount:.0f}"""
            else:
                stats_block = "## Market Overview\n(US market has no equivalent advance/decline stats.)"

            macro_block = (
                "## Macro & Flows\n" + "\n".join(us_macro_lines)
                if us_macro_lines
                else "## Macro & Flows\n(No macro snapshot available.)"
            )

            if self.profile.has_sector_rankings:
                sector_block = f"""## Sector Performance
Leading: {top_sectors_text if top_sectors_text else "N/A"}
Lagging: {bottom_sectors_text if bottom_sectors_text else "N/A"}"""
            else:
                sector_block = "## Sector Performance\n(US sector data not available.)"
        else:
            if self.profile.has_market_stats:
                stats_block = f"""## 市场概况
- 上涨: {overview.up_count} 家 | 下跌: {overview.down_count} 家 | 平盘: {overview.flat_count} 家
- 涨停: {overview.limit_up_count} 家 | 跌停: {overview.limit_down_count} 家
- 两市成交额: {overview.total_amount:.0f} 亿元"""
                if overview.northbound_flow is not None:
                    stats_block += f"\n- 北向资金净流入: {overview.northbound_flow:.2f} 亿元"
            else:
                stats_block = "## 市场概况\n（港股暂无统一涨跌家数统计，请重点看指数、权重股与南向资金/公司事件。）"

            if self.profile.has_sector_rankings:
                sector_block = f"""## 板块表现
领涨: {top_sectors_text if top_sectors_text else "暂无数据"}
领跌: {bottom_sectors_text if bottom_sectors_text else "暂无数据"}"""
            else:
                sector_block = "## 板块表现\n（港股暂无统一板块榜单，请重点看权重行业与公司事件。）"
            if cn_macro_lines:
                macro_block = "## 宏观与资金\n" + "\n".join(cn_macro_lines)

        data_no_indices_hint = (
            "注意：由于行情数据获取失败，请主要根据【市场新闻】进行定性分析和总结，不要编造具体的指数点位。"
            if not indices_text
            else ""
        )
        indices_placeholder = indices_text if indices_text else ("No index data (API error)" if self.region == "us" else "暂无指数数据（接口异常）")
        news_placeholder = news_text if news_text else ("No relevant news" if self.region == "us" else "暂无相关新闻")

        # 美股场景：遵循 REPORT_LANGUAGE（默认 zh 输出中文，en 输出英文），并识别盘前 vs 盘后时段
        if self.region == "us":
            cfg_obj = getattr(self, "config", None) or get_config()
            report_lang = str(getattr(cfg_obj, "report_language", "zh") or "zh").strip().lower()
            is_us_premarket = getattr(overview, "session", "closed") == "pre_market"
            ext_lines = self._format_us_extended_briefing_lines(
                overview,
                locale="en" if report_lang == "en" else "zh",
            )
            combined_macro_lines = list(us_macro_lines) + ext_lines
            macro_block = (
                "## Macro & Flows\n" + "\n".join(combined_macro_lines)
                if combined_macro_lines
                else "## Macro & Flows\n(No macro snapshot available.)"
            )

            if report_lang == "en":
                data_no_indices_hint_en = (
                    "Note: Market data fetch failed. Rely mainly on [Market News] for qualitative analysis. Do not invent index levels."
                    if not indices_text
                    else ""
                )
                title_en = f"{overview.date} US Pre-Market Briefing" if is_us_premarket else f"{overview.date} US Market Recap"
                premarket_note_en = (
                    "\n- IMPORTANT: US market is currently in PRE-MARKET (before 09:30 ET open). Major Indices show the PRIOR regular close baseline, while Core ETF Live Tape (SPY/QQQ/SMH) shows live pre-market direction. Do NOT describe prior close moves as today's closed session."
                    if is_us_premarket
                    else ""
                )
                return f"""You are a professional US market analyst. Please produce a concise US market report based on the data below.

[Requirements]
- Output pure Markdown only
- No JSON
- No code blocks
- Use emoji sparingly in headings (at most one per heading){premarket_note_en}

---

# Today's Market Data

## Date
{overview.date}

## Major Indices
{indices_placeholder}

{stats_block}

{macro_block}

{sector_block}

## Market News
{news_placeholder}

{data_no_indices_hint_en}

{self.strategy.to_prompt_block()}

---

# Output Template (follow this structure)

## {title_en}

### 1. Market Summary
(2-3 sentences on overall market regime, overnight/pre-market direction, volatility)

### 2. Index Commentary
(Analyse S&P 500, Nasdaq, Dow and SPY/QQQ/SMH ETF structure.)

### 3. Fund Flows
(Interpret yield, DXY, VIX, Fear & Greed and ETF VWAP implications)

### 4. Sector/Theme Highlights
(Analyze drivers behind leading/lagging tech, semiconductor and macro themes)

### 5. Outlook
(Intraday / short-term view based on price action and news)

### 6. Risk Alerts
(Key macro calendar events and risks to watch)

### 7. Strategy Plan
(Provide risk-on/neutral/risk-off stance, position sizing guideline, and one invalidation trigger.)

---

Output the report content directly, no extra commentary.
"""

            # 中文美股报告（REPORT_LANGUAGE=zh）：保留 Macro & Flows / Strategy Plan 策略块，正文强制全中文
            us_title_zh = (
                f"{overview.date} 美股盘前大盘风向与宏观排雷晨报"
                if is_us_premarket
                else f"{overview.date} 美股大盘复盘"
            )
            us_timeliness_rule = (
                "- 【盘前时效铁律】当前处于美股盘前时段（尚未正式开盘）！下方“主要指数”点位为上一交易日正规盘收盘基准，"
                "“Macro & Flows”中的 SPY/QQQ/SMH 为今日最新盘前实时表现。严禁把上一交易日收盘涨跌误写成“今日已收盘表现”，"
                "必须按【隔夜收盘结构回顾 + 今日盘前 ETF/期指风向 + 今日开盘作战总基调】撰写！"
                if is_us_premarket
                else "- 请结合最新指数点位、美债/美元/VIX/恐慌贪婪指数与市场新闻，给出清晰的美股市场复盘。"
            )
            return f"""你是一位华尔街资深美股宏观与策略分析师，请根据以下数据生成一份专业、简洁的中文美股大盘报告。

【重要】输出要求：
- 必须全程使用**简体中文**输出纯 Markdown 文本（除 SPY/QQQ/SMH/VIX/FOMC/CPI 等专有代码缩写外，严禁输出整段英文）
- 禁止输出 JSON 格式或代码块
- emoji 仅在标题处少量使用（每个标题最多1个）
{us_timeliness_rule}

---

# 美股市场与宏观数据

## 日期
{overview.date}（时段：{getattr(overview, "session", "closed")}）

## 主要指数（盘前时段代表上一交易日收盘基准）
{indices_text if indices_text else "暂无指数数据（接口异常）"}

{macro_block}

## 市场新闻
{news_text if news_text else "暂无相关新闻"}

{data_no_indices_hint}

{self.strategy.to_prompt_block()}

---

# 输出格式模板（请严格按此中文标题结构输出，以便注入指数行情表）

## {us_title_zh}

### 一、市场总结
（2-3句话定调：概括隔夜三大指数收盘强弱、今日盘前 SPY/QQQ/SMH 期指跳空方向与市场恐慌贪婪情绪）

### 二、指数点评
（点评标普500、纳斯达克、道指及半导体 SMH 的关键支撑/阻力位与强弱分化）

### 三、资金动向
（解读 10Y美债收益率、美元指数 DXY、VIX 波动率及盘前 ETF 站上/跌破 VWAP 对科技成长股估值和买盘的含义）

### 四、热点解读
（结合新闻梳理 AI 芯片/科技巨头/宏观政策当前主线催化与领涨领跌逻辑）

### 五、后市展望
（给出今日 09:30 ET 开盘后的关键观察窗口与多空推演）

### 六、风险提示
（重点排查今日是否有 FOMC/CPI/非农/PCE 等宏观核弹日程及潜在诱多/踩踏风险）

### 七、策略计划 (Strategy Plan)
（明确给出 进攻 Risk-on / 均衡 Neutral / 防守 Risk-off 总姿态、建议总仓位上限、开盘前10分钟纪律及一条明确的失效触发条件；最后补充“建议仅供参考，不构成投资建议”。）

---

请直接输出中文报告内容，不要输出其他说明文字。
"""

        # A 股场景使用中文提示语
        return f"""你是一位专业的A/H/美股市场分析师，请根据以下数据生成一份简洁的大盘复盘报告。

【重要】输出要求：
- 必须输出纯 Markdown 文本格式
- 禁止输出 JSON 格式
- 禁止输出代码块
- emoji 仅在标题处少量使用（每个标题最多1个）

---

# 今日市场数据

## 日期
{overview.date}

## 主要指数
{indices_placeholder}

{stats_block}

{macro_block}

{sector_block}

## 市场新闻
{news_placeholder}

{data_no_indices_hint}

{self.strategy.to_prompt_block()}

---

# 输出格式模板（请严格按此格式输出）

## {overview.date} 大盘复盘

### 一、市场总结
（2-3句话概括今日市场整体表现，包括指数涨跌、成交量变化）

### 二、指数点评
（{self.profile.prompt_index_hint}）

### 三、资金动向
（解读成交额流向的含义）

### 四、热点解读
（分析领涨领跌板块背后的逻辑和驱动因素）

### 五、后市展望
（结合当前走势和新闻，给出明日市场预判）

### 六、风险提示
（需要关注的风险点）

### 七、策略计划
（给出进攻/均衡/防守结论，对应仓位建议，并给出一个触发失效条件；最后补充“建议仅供参考，不构成投资建议”。）

---

请直接输出复盘报告内容，不要输出其他说明文字。
"""
    
    def _generate_template_review(self, overview: MarketOverview, news: List) -> str:
        """使用模板生成复盘报告（无大模型时的备选方案）"""
        mood_code = self.profile.mood_index_code
        # 根据 mood_index_code 查找对应指数
        # cn: mood_code="000001"，idx.code 可能为 "sh000001"（以 mood_code 结尾）
        # us: mood_code="SPX"，idx.code 直接为 "SPX"
        mood_index = next(
            (
                idx
                for idx in overview.indices
                if idx.code == mood_code or idx.code.endswith(mood_code)
            ),
            None,
        )
        if mood_index:
            if mood_index.change_pct > 1:
                market_mood = "强势上涨"
            elif mood_index.change_pct > 0:
                market_mood = "小幅上涨"
            elif mood_index.change_pct > -1:
                market_mood = "小幅下跌"
            else:
                market_mood = "明显下跌"
        else:
            market_mood = "震荡整理"
        
        # 指数行情（简洁格式）
        indices_text = ""
        for idx in overview.indices[:4]:
            direction = "↑" if idx.change_pct > 0 else "↓" if idx.change_pct < 0 else "-"
            indices_text += f"- **{idx.name}**: {idx.current:.2f} ({direction}{abs(idx.change_pct):.2f}%)\n"
        
        # 板块信息
        top_text = "、".join([s['name'] for s in overview.top_sectors[:3]])
        bottom_text = "、".join([s['name'] for s in overview.bottom_sectors[:3]])
        macro_lines = self._format_macro_snapshot_lines(
            overview.macro_snapshot,
            locale="en" if self.region == "us" else "zh",
        )
        if self.region == "us":
            macro_lines = list(macro_lines) + self._format_us_extended_briefing_lines(overview, locale="zh")
        
        # 按 region 决定是否包含涨跌统计和板块（美股无）
        stats_section = ""
        if self.profile.has_market_stats:
            stats_section = f"""
### 三、涨跌统计
| 指标 | 数值 |
|------|------|
| 上涨家数 | {overview.up_count} |
| 下跌家数 | {overview.down_count} |
| 涨停 | {overview.limit_up_count} |
| 跌停 | {overview.limit_down_count} |
| 两市成交额 | {overview.total_amount:.0f}亿 |
"""
            if overview.northbound_flow is not None:
                stats_section += f"| 北向资金净流入 | {overview.northbound_flow:.2f}亿 |\n"
        sector_section = ""
        if self.profile.has_sector_rankings and (top_text or bottom_text):
            sector_section = f"""
### 四、板块表现
- **领涨**: {top_text}
- **领跌**: {bottom_text}
"""
        macro_section = ""
        if macro_lines:
            title = "### 四、宏观与资金" if self.region == "cn" else "### 4. Macro & Flows"
            macro_section = "\n" + title + "\n" + "\n".join(macro_lines) + "\n"
        market_label = {
            "cn": "A股",
            "hk": "港股",
            "us": "美股",
        }.get(self.region, self.region)
        is_us_premarket = self.region == "us" and getattr(overview, "session", "closed") == "pre_market"
        report_title = f"{overview.date} 美股盘前大盘风向晨报" if is_us_premarket else f"{overview.date} 大盘复盘"
        summary_sentence = (
            f"上一交易日{market_label}收盘整体呈现**{market_mood}**态势（当前处于美股盘前时段，请结合下方盘前 ETF 与宏观日历排雷）。"
            if is_us_premarket
            else f"今日{market_label}市场整体呈现**{market_mood}**态势。"
        )
        strategy_summary = self.strategy.to_markdown_block()
        report = f"""## {report_title}

### 一、市场总结
{summary_sentence}

### 二、主要指数
{indices_text}
{stats_section}
{sector_section}
{macro_section}
### 五、风险提示
市场有风险，投资需谨慎。以上数据仅供参考，不构成投资建议。

{strategy_summary}

---
*复盘时间: {datetime.now().strftime('%H:%M')}*
"""
        return report
    
    def run_daily_review(self) -> str:
        """
        执行每日大盘复盘流程
        
        Returns:
            复盘报告文本
        """
        logger.info("========== 开始大盘复盘分析 ==========")
        
        # 1. 获取市场概览
        overview = self.get_market_overview()
        
        # 2. 搜索市场新闻
        news = self.search_market_news()
        
        # 3. 生成复盘报告
        report = self.generate_market_review(overview, news)
        
        logger.info("========== 大盘复盘分析完成 ==========")
        
        return report


# 测试入口
if __name__ == "__main__":
    import sys
    sys.path.insert(0, '.')
    
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s | %(levelname)-8s | %(name)-20s | %(message)s',
    )
    
    analyzer = MarketAnalyzer()
    
    # 测试获取市场概览
    overview = analyzer.get_market_overview()
    print(f"\n=== 市场概览 ===")
    print(f"日期: {overview.date}")
    print(f"指数数量: {len(overview.indices)}")
    for idx in overview.indices:
        print(f"  {idx.name}: {idx.current:.2f} ({idx.change_pct:+.2f}%)")
    print(f"上涨: {overview.up_count} | 下跌: {overview.down_count}")
    print(f"成交额: {overview.total_amount:.0f}亿")
    
    # 测试生成模板报告
    report = analyzer._generate_template_review(overview, [])
    print(f"\n=== 复盘报告 ===")
    print(report)
