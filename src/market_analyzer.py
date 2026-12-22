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
        llm_temp = get_config().llm_temperature

        logger.info("[大盘] 调用大模型生成复盘报告...")
        # Use the public generate_text() entry point — never access private analyzer attributes.
        review = self.analyzer.generate_text(
            prompt,
            max_tokens=8192,
            temperature=llm_temp,
            system_prompt=MARKET_REVIEW_SYSTEM_PROMPT,
        )

        if review:
            if self._is_review_incomplete(review):
                review = self._continue_incomplete_review(
                    base_prompt=prompt,
                    partial_review=review,
                    temperature=llm_temp,
                )
            logger.info("[大盘] 复盘报告生成成功，长度: %d 字符", len(review))
            # Inject structured data tables into LLM prose sections
            return self._inject_data_into_review(review, overview)
        else:
            logger.warning("[大盘] 大模型返回为空，使用模板报告")
            return self._generate_template_review(overview, news)

    @classmethod
    def _extract_section_number(cls, heading_line: str) -> Optional[int]:
        """Extract canonical section index 1..7 from a ## / ### section heading line."""
        import re

        m = re.match(
            r'^#{2,3}(?!#)\s*(?:[^\w\u4e00-\u9fff\r\n]{0,6}\s*)?'
            r'(?:第?\s*([一二三四五六七])\s*[章节、.．:：\s]|(?<!\d)([1-7])\s*[.．、):：]\s*\S)',
            heading_line.strip(),
        )
        if not m:
            return None
        zh_map = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7}
        if m.group(1):
            return zh_map.get(m.group(1))
        if m.group(2):
            return int(m.group(2))
        return None

    @classmethod
    def _find_section_spans(cls, text: str) -> List[Any]:
        """Return [(section_num, start_idx, end_of_heading_line), ...] for all numbered ##/### headings."""
        import re

        spans = []
        for m in re.finditer(r'(?:^|\n)(#{2,3}(?!#)[^\r\n]*)', text):
            line_str = m.group(1)
            sec_num = cls._extract_section_number(line_str)
            if sec_num is not None:
                spans.append((sec_num, m.start(1), m.end(1)))
        return spans

    @classmethod
    def _is_review_incomplete(cls, review: str) -> bool:
        """Detect if a structured 7-section market review was cut off mid-generation.

        Short unit-test stub outputs without template section headings return False so
        mocked single-call assertions remain unaffected.
        """
        import re

        if not review or not review.strip():
            return False
        text = review.strip()
        spans = cls._find_section_spans(text)
        # Only enforce 7-section completeness when the output actually follows the numbered section template
        if not spans:
            return False

        sec7_spans = [sp for sp in spans if sp[0] == 7]
        if not sec7_spans:
            return True

        sec7_end_heading = sec7_spans[-1][2]
        sec7_body = text[sec7_end_heading:].strip()
        # Strip optional trailing markdown horizontal rule(s)
        sec7_body = re.sub(r'(?:\n|\s)*-{3,}\s*$', '', sec7_body).strip()
        if len(sec7_body) < 12:
            return True

        terminal_chars = set("。！？.!?”\"'’）)]】」》%*_~`")
        if sec7_body[-1] in terminal_chars:
            return False

        # Accept standard closing disclaimers without a trailing period
        low_tail = sec7_body[-80:].lower()
        closing_phrases = (
            "不构成投资建议",
            "投资需谨慎",
            "入市需谨慎",
            "仅供参考",
            "not investment advice",
            "not financial advice",
            "informational purposes only",
        )
        if any(low_tail.endswith(p) for p in closing_phrases):
            return False

        # Accept complete Markdown bullet-list endings (e.g. "- **Invalidation**: QQQ below $520 VWAP")
        last_line = sec7_body.splitlines()[-1].strip()
        if re.match(r'^(?:[-*•]|\d+[.)])\s+\S', last_line) and len(last_line) >= 12:
            dangling_tail = re.search(
                r'(?:[,:;，：；、/\-—~]|'
                r'\b(?:and|or|to|of|in|on|at|by|for|with|from|the|a|an|is|are|if|when|below|above|near)\s*)$',
                last_line,
                flags=re.IGNORECASE,
            )
            if not dangling_tail:
                return False

        return True

    @classmethod
    def _stitch_review_continuation(cls, prefix: str, continuation: str) -> str:
        """Seamlessly stitch an LLM continuation onto a truncated market review."""
        import re

        if not continuation or not continuation.strip():
            return prefix

        raw_cont = continuation
        # Strip accidental outer markdown fences if the model wrapped the continuation
        stripped_fence = raw_cont.strip()
        if stripped_fence.startswith("```"):
            raw_cont = re.sub(r'^\s*```[a-zA-Z]*\r?\n?', '', raw_cont)
            raw_cont = re.sub(r'\r?\n?```\s*$', '', raw_cont)

        cont_clean = raw_cont.strip()
        if not cont_clean:
            return prefix

        had_boundary_space = bool(
            (prefix and prefix[-1] in " \t\r\n")
            or (raw_cont and raw_cont[0] in " \t\r\n")
        )

        # 1) Model regenerated the ENTIRE report (must contain both Section 1 AND Section 7 cleanly)
        cont_spans = cls._find_section_spans(cont_clean)
        cont_sec_nums = {sp[0] for sp in cont_spans}
        if 1 in cont_sec_nums and 7 in cont_sec_nums and not cls._is_review_incomplete(cont_clean):
            return cont_clean

        prefix_r = prefix.rstrip()

        # Strip a dangling unfinished heading line at the very tail of prefix when continuation starts with '#'
        if cont_clean.startswith("#"):
            prefix_r = re.sub(r'(?:^|\n)#{1,4}\s*[^\r\n]{0,12}$', '', prefix_r).rstrip()

        # 2) Model restarted from an already-opened numbered section heading in prefix (check from latest backwards)
        first_cont_line = cont_clean.splitlines()[0]
        cont_first_sec = cls._extract_section_number(first_cont_line)
        if cont_first_sec is not None:
            prefix_spans = cls._find_section_spans(prefix_r)
            for sec_num, start_idx, _ in reversed(prefix_spans):
                if sec_num == cont_first_sec:
                    head = prefix_r[:start_idx].rstrip()
                    return f"{head}\n\n{cont_clean}" if head else cont_clean

        # 3) Continuation starts directly at the next section heading
        if cont_clean.startswith("#"):
            return f"{prefix_r}\n\n{cont_clean}" if prefix_r else cont_clean

        # 4) Exact suffix-prefix overlap deduplication (e.g. "...面临通" + "面临通胀考验..." or 1-char CJK "通胀...")
        max_k = min(len(prefix_r), len(cont_clean), 160)
        for k in range(max_k, 1, -1):
            if prefix_r.endswith(cont_clean[:k]):
                return prefix_r + cont_clean[k:]
        if (
            prefix_r
            and cont_clean
            and prefix_r[-1] == cont_clean[0]
            and "\u4e00" <= cont_clean[0] <= "\u9fff"
            and (len(cont_clean) == 1 or cont_clean[1] != cont_clean[0])
            and (len(prefix_r) == 1 or prefix_r[-2] != prefix_r[-1])
        ):
            return prefix_r + cont_clean[1:]

        # 5) Direct character join: preserve word space ONLY when boundary originally had whitespace,
        # never breaking mid-word ASCII/ticker continuations like "inflat" + "ionary" or "VW" + "AP"
        if (
            had_boundary_space
            and prefix_r
            and prefix_r[-1].isascii()
            and prefix_r[-1].isalnum()
            and cont_clean[0].isascii()
            and cont_clean[0].isalnum()
        ):
            return f"{prefix_r} {cont_clean}"
        return prefix_r + cont_clean

    def _continue_incomplete_review(
        self,
        *,
        base_prompt: str,
        partial_review: str,
        temperature: float,
    ) -> str:
        """Request seamless continuation (up to 2 hops, plus 1 concise fallback) when truncated."""
        current = partial_review
        cfg_obj = getattr(self, "config", None) or get_config()
        is_en = self.region == "us" and str(getattr(cfg_obj, "report_language", "zh") or "zh").strip().lower() == "en"

        for attempt in range(1, 3):
            tail_anchor = current.rstrip()[-36:]
            logger.warning(
                "[大盘] 检测到复盘报告未完整收尾（长度 %d 字符，末尾: %r），正在执行第 %d 次自动续写...",
                len(current),
                tail_anchor,
                attempt,
            )
            if is_en:
                cont_prompt = (
                    f"{base_prompt}\n\n---\n\n"
                    f"# Partial Output Generated So Far (truncated)\n{current.rstrip()}\n\n---\n\n"
                    f"[Continuation Instruction]\n"
                    f"Your previous output was cut off right at `{tail_anchor}`. "
                    f"Continue IMMEDIATELY from the exact cutoff character to finish the incomplete sentence "
                    f"and all remaining sections through `### 7. Strategy Plan`. "
                    f"Do NOT repeat earlier sections and do NOT add meta commentary."
                )
            else:
                cont_prompt = (
                    f"{base_prompt}\n\n---\n\n"
                    f"# 已生成的前半部分报告（在此处中断）\n{current.rstrip()}\n\n---\n\n"
                    f"【无缝续写指令】\n"
                    f"上一轮输出在「{tail_anchor}」处被截断。请**紧接在截断处最后一个字之后**直接续写，"
                    f"先补完当前未写完的句子，再依次输出后续所有尚未输出的章节，直至「### 七、策略计划」完整收尾。"
                    f"严禁重写前面已输出的章节，严禁输出“好的/以下是续写”等说明文字，每节保持精炼（2-3句话）。"
                )

            piece = self.analyzer.generate_text(
                cont_prompt,
                max_tokens=8192,
                temperature=temperature,
                system_prompt=MARKET_REVIEW_SYSTEM_PROMPT,
            )
            if not piece:
                break
            current = self._stitch_review_continuation(current, piece)
            if not self._is_review_incomplete(current):
                logger.info("[大盘] 复盘报告自动续写完成，完整长度: %d 字符", len(current))
                return current

        # Final fallback: if still missing Section 7, ask for a compact full report in one shot
        if self._is_review_incomplete(current):
            logger.warning("[大盘] 续写后报告仍未完整覆盖全部章节，尝试精简版全量重生成...")
            compact_suffix = (
                "\n\n[CRITICAL LENGTH LIMIT] Keep every section to strictly 1-2 concise sentences (under 600 words total) so all 7 sections complete without truncation."
                if is_en
                else "\n\n【强制精简要求】上一轮输出过长导致截断。本次请将一至七节每节严格压缩在 2 句话以内（全文不超过 900 字），确保第一至第七节全部完整输出并正常句号收尾！"
            )
            compact = self.analyzer.generate_text(
                base_prompt + compact_suffix,
                max_tokens=8192,
                temperature=temperature,
                system_prompt=MARKET_REVIEW_SYSTEM_PROMPT,
            )
            if compact and not self._is_review_incomplete(compact):
                return compact

        return current
    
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
            arrow = "↓" if idx.change_pct < 0 else "↑" if idx.change_pct > 0 else "="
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

        # 美股场景：遵循 REPORT_LANGUAGE（默认 zh 输出中文，en 输出英文），并识别盘前 vs 盘中 vs 盘后时段
        if self.region == "us":
            cfg_obj = getattr(self, "config", None) or get_config()
            report_lang = str(getattr(cfg_obj, "report_language", "zh") or "zh").strip().lower()
            us_session = str(getattr(overview, "session", "closed") or "closed").strip().lower()
            is_us_premarket = us_session == "pre_market"
            is_us_intraday = us_session == "trading"
            is_us_non_trading_day = False
            if us_session == "closed":
                try:
                    from src.core.trading_calendar import get_market_now, is_market_open

                    ov_date = datetime.strptime(str(overview.date)[:10], "%Y-%m-%d").date()
                    if not is_market_open("us", ov_date):
                        is_us_non_trading_day = True
                    else:
                        now_us = get_market_now("us")
                        if now_us.date() == ov_date and (now_us.hour + now_us.minute / 60.0) < 9.5:
                            is_us_premarket = True
                except Exception:
                    pass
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
                title_en = (
                    f"{overview.date} US Pre-Market Briefing"
                    if is_us_premarket
                    else (
                        f"{overview.date} US Intraday Market Update"
                        if is_us_intraday
                        else f"{overview.date} US Market Close Recap"
                    )
                )
                if is_us_premarket:
                    session_note_en = (
                        "\n- IMPORTANT: US market is currently in PRE-MARKET (before 09:30 ET open). Major Indices show the PRIOR regular close baseline, while Core ETF Live Tape (SPY/QQQ/SMH) shows live pre-market direction. Do NOT describe prior close moves as today's closed session."
                    )
                    summary_hint_en = "(2-3 sentences on overall market regime, overnight/pre-market direction, volatility)"
                    outlook_hint_en = "(09:30 ET opening window and intraday view based on pre-market tape and news)"
                elif is_us_intraday:
                    session_note_en = (
                        "\n- IMPORTANT: US market is currently in LIVE REGULAR TRADING (09:30–16:00 ET). Major Indices and ETF tape reflect intraday action."
                    )
                    summary_hint_en = "(2-3 sentences on live intraday market regime, breadth/divergence, and volatility)"
                    outlook_hint_en = "(Power-hour / closing window view based on intraday VWAP and news)"
                elif is_us_non_trading_day:
                    session_note_en = (
                        "\n- IMPORTANT: US market is CLOSED today (weekend/holiday). Major Indices represent the MOST RECENT trading session's final close. Summarize the latest closed session and outlook for the upcoming week/trading day."
                    )
                    summary_hint_en = "(2-3 sentences on the latest trading session's closing performance and volatility)"
                    outlook_hint_en = "(Next trading session outlook based on latest close and macro calendar)"
                else:
                    session_note_en = (
                        "\n- IMPORTANT: US regular trading (09:30–16:00 ET) has CLOSED for today. Major Indices and regular ETF closes represent TODAY'S FINAL CLOSE (NOT prior day's close). Do NOT preview 'today's 09:30 ET open'; instead summarize today's full session, after-hours reaction, and next trading day's setup."
                    )
                    summary_hint_en = "(2-3 sentences on today's final closing performance, intraday gap-hold vs fade structure, and volatility)"
                    outlook_hint_en = "(After-hours reaction and next trading session outlook based on today's close)"
                return f"""You are a professional US market analyst. Please produce a concise US market report based on the data below.

[Requirements]
- Output pure Markdown only
- No JSON
- No code blocks
- Use emoji sparingly in headings (at most one per heading)
- Keep each section concise and high-signal (2-4 sentences per section) so all 7 sections finish completely{session_note_en}

---

# Today's Market Data

## Date
{overview.date} (session: {us_session})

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
{summary_hint_en}

### 2. Index Commentary
(Analyse S&P 500, Nasdaq, Dow and SPY/QQQ/SMH ETF structure.)

### 3. Fund Flows
(Interpret yield, DXY, VIX, Fear & Greed and ETF VWAP implications)

### 4. Sector/Theme Highlights
(Analyze drivers behind leading/lagging tech, semiconductor and macro themes)

### 5. Outlook
{outlook_hint_en}

### 6. Risk Alerts
(Key macro calendar events and risks to watch)

### 7. Strategy Plan
(Provide risk-on/neutral/risk-off stance, position sizing guideline, and one invalidation trigger.)

---

Output the report content directly, no extra commentary.
"""

            # 中文美股报告（REPORT_LANGUAGE=zh）：保留 Macro & Flows / Strategy Plan 策略块，正文强制全中文
            if is_us_premarket:
                us_title_zh = f"{overview.date} 美股盘前大盘风向与宏观排雷晨报"
                us_timeliness_rule = (
                    "- 【盘前时效铁律】当前处于美股盘前时段（尚未正式开盘）！下方“主要指数”点位为上一交易日正规盘收盘基准，"
                    "“Macro & Flows”中的 SPY/QQQ/SMH 为今日最新盘前实时表现。严禁把上一交易日收盘涨跌误写成“今日已收盘表现”，"
                    "必须按【隔夜收盘结构回顾 + 今日盘前 ETF/期指风向 + 今日开盘作战总基调】撰写！"
                )
                indices_heading_zh = "## 主要指数（盘前时段代表上一交易日收盘基准）"
                sec1_hint = "（2-3句话定调：概括隔夜三大指数收盘强弱、今日盘前 SPY/QQQ/SMH 期指跳空方向与市场恐慌贪婪情绪）"
                sec3_hint = "（解读 10Y美债收益率、美元指数 DXY、VIX 波动率及盘前 ETF 站上/跌破 VWAP 对科技成长股估值和买盘的含义）"
                sec5_hint = "（给出今日 09:30 ET 开盘后的关键观察窗口与多空推演）"
                sec7_hint = "（明确给出 进攻 Risk-on / 均衡 Neutral / 防守 Risk-off 总姿态、建议总仓位上限、开盘前10分钟纪律及一条明确的失效触发条件；最后补充“建议仅供参考，不构成投资建议”。）"
            elif is_us_intraday:
                us_title_zh = f"{overview.date} 美股盘中大盘动态复盘"
                us_timeliness_rule = (
                    "- 【盘中时效铁律】当前处于美股正规盘交易时段（09:30–16:00 ET）！下方指数与 ETF 为今日盘中实时表现，"
                    "请聚焦盘中多空承接、日内 VWAP 得失与尾盘观察重点撰写。"
                )
                indices_heading_zh = "## 主要指数（今日盘中实时表现）"
                sec1_hint = "（2-3句话定调：概括今日盘中三大指数与 SPY/QQQ/SMH 强弱分化及市场恐慌贪婪情绪）"
                sec3_hint = "（解读 10Y美债收益率、美元指数 DXY、VIX 波动率及盘中 ETF 相对日内 VWAP 位置对买盘承接的含义）"
                sec5_hint = "（给出今日尾盘收盘前关键支撑/阻力观察窗口与多空推演）"
                sec7_hint = "（明确给出当前 进攻 Risk-on / 均衡 Neutral / 防守 Risk-off 总姿态、建议总仓位上限、盘中风控纪律及一条明确的失效触发条件；最后补充“建议仅供参考，不构成投资建议”。）"
            elif is_us_non_trading_day:
                us_title_zh = f"{overview.date} 美股休市大盘复盘"
                us_timeliness_rule = (
                    "- 【休市复盘铁律】当前处于美股周末/节假日休市时段！下方“主要指数”代表最近一个已完成交易日的正规盘收盘表现，"
                    "严禁出现“今日 09:30 ET 开盘后观察”等错位表述，请按【最近交易日收盘总结 + 宏观与板块复盘 + 下一交易日展望】撰写！"
                )
                indices_heading_zh = "## 主要指数（最近交易日正规盘收盘表现）"
                sec1_hint = "（2-3句话定调：概括最近一交易日三大指数收盘涨跌、市场结构与恐慌贪婪情绪）"
                sec3_hint = "（解读 10Y美债收益率、美元指数 DXY、VIX 波动率对科技成长股估值与资金偏好的含义）"
                sec5_hint = "（结合宏观日历给出下一交易日关键支撑/阻力观察窗口与多空推演）"
                sec7_hint = "（明确给出下一交易日 进攻 Risk-on / 均衡 Neutral / 防守 Risk-off 总姿态、建议总仓位上限及一条明确的失效触发条件；最后补充“建议仅供参考，不构成投资建议”。）"
            else:
                us_title_zh = f"{overview.date} 美股盘后大盘复盘"
                us_timeliness_rule = (
                    "- 【盘后收盘铁律】当前美股今日常规交易时段（09:30–16:00 ET）已正式收盘！下方“主要指数”与“Macro & Flows”中的正规盘点位即为**今日最终收盘表现**（绝非上一交易日！）。"
                    "严禁将今日收盘表现误写成“上交易日/隔夜收盘”，也严禁出现“今日 09:30 ET 开盘后观察”等盘前错位表述！"
                    "必须按【今日正规盘完整收盘总结 + 全天量价承接与板块分化 + 盘后 ETF 异动跟踪 + 下一交易日关键位推演】撰写！"
                )
                indices_heading_zh = "## 主要指数（今日正规盘最终收盘表现）"
                sec1_hint = "（2-3句话定调：概括今日三大指数最终收盘涨跌、全天冲高回落或低开高走分时结构、盘后 ETF 异动与市场恐慌贪婪情绪）"
                sec3_hint = "（解读 10Y美债收益率、美元指数 DXY、VIX 波动率及今日 SPY/QQQ/SMH 收盘相对日内 VWAP 位置对主力资金承接与派发的含义）"
                sec5_hint = "（基于今日收盘K线结构与盘后消息，给出下一交易日关键支撑/阻力观察窗口与多空推演）"
                sec7_hint = "（明确给出下一交易日 进攻 Risk-on / 均衡 Neutral / 防守 Risk-off 总姿态、建议总仓位上限、次日开盘应对纪律及一条明确的失效触发条件；最后补充“建议仅供参考，不构成投资建议”。）"

            return f"""你是一位华尔街资深美股宏观与策略分析师，请根据以下数据生成一份专业、简洁的中文美股大盘报告。

【重要】输出要求：
- 必须全程使用**简体中文**输出纯 Markdown 文本（除 SPY/QQQ/SMH/VIX/FOMC/CPI 等专有代码缩写外，严禁输出整段英文）
- 禁止输出 JSON 格式或代码块
- emoji 仅在标题处少量使用（每个标题最多1个）
- 篇幅精炼高密度：每个小节控制在 2-4 句话（全文约 1000-1500 字），确保一至七节全部完整收尾，严禁半途截断
{us_timeliness_rule}

---

# 美股市场与宏观数据

## 日期
{overview.date}（时段：{us_session}）

{indices_heading_zh}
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
{sec1_hint}

### 二、指数点评
（点评标普500、纳斯达克、道指及半导体 SMH 的关键支撑/阻力位与强弱分化）

### 三、资金动向
{sec3_hint}

### 四、热点解读
（结合新闻梳理 AI 芯片/科技巨头/宏观政策当前主线催化与领涨领跌逻辑）

### 五、后市展望
{sec5_hint}

### 六、风险提示
（重点排查近期是否有 FOMC/CPI/非农/PCE 等宏观核弹日程及潜在诱多/踩踏风险）

### 七、策略计划 (Strategy Plan)
{sec7_hint}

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
- 篇幅精炼高密度：每个小节控制在 2-4 句话（全文约 1000-1500 字），确保一至七节全部完整收尾，严禁半途截断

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
