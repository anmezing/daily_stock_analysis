# -*- coding: utf-8 -*-
"""
===================================
股票智能分析系统 - 大盘复盘模块（支持 A 股 / 港股 / 美股）
===================================

职责：
1. 根据 MARKET_REVIEW_REGION 配置选择市场区域（cn / hk / us / both / all）
2. 执行大盘复盘分析并生成复盘报告
3. 保存和发送复盘报告
"""

import logging
from datetime import datetime
from typing import Optional

from src.config import get_config
from src.notification import NotificationService
from src.market_analyzer import MarketAnalyzer
from src.search_service import SearchService
from src.analyzer import GeminiAnalyzer


logger = logging.getLogger(__name__)


def run_market_review(
    notifier: NotificationService,
    analyzer: Optional[GeminiAnalyzer] = None,
    search_service: Optional[SearchService] = None,
    send_notification: bool = True,
    merge_notification: bool = False,
    override_region: Optional[str] = None,
) -> Optional[str]:
    """
    执行大盘复盘分析

    Args:
        notifier: 通知服务
        analyzer: AI分析器（可选）
        search_service: 搜索服务（可选）
        send_notification: 是否发送通知
        merge_notification: 是否合并推送（跳过本次推送，由 main 层合并个股+大盘后统一发送，Issue #190）
        override_region: 覆盖 config 的 market_review_region（Issue #373 交易日过滤后有效子集）

    Returns:
        复盘报告文本
    """
    logger.info("开始执行大盘复盘分析...")
    config = get_config()
    region = (
        override_region
        if override_region is not None
        else (getattr(config, 'market_review_region', 'cn') or 'cn')
    )
    if region not in ('cn', 'hk', 'us', 'both', 'all', 'cn+hk', 'cn+us', 'hk+us'):
        region = 'cn'

    try:
        if region in {'both', 'all', 'cn+hk', 'cn+us', 'hk+us'}:
            region_parts = {
                'both': ['cn', 'us'],
                'all': ['cn', 'hk', 'us'],
                'cn+hk': ['cn', 'hk'],
                'cn+us': ['cn', 'us'],
                'hk+us': ['hk', 'us'],
            }[region]
            label_map = {'cn': 'A股', 'hk': '港股', 'us': '美股'}
            report_parts = []
            for part in region_parts:
                logger.info(f"生成 {label_map.get(part, part)}大盘复盘报告...")
                part_analyzer = MarketAnalyzer(
                    search_service=search_service,
                    analyzer=analyzer,
                    region=part,
                )
                part_report = part_analyzer.run_daily_review()
                if part_report:
                    report_parts.append(f"# {label_map.get(part, part)}大盘复盘\n\n{part_report}")
            review_report = "\n\n---\n\n".join(report_parts) if report_parts else None
        else:
            market_analyzer = MarketAnalyzer(
                search_service=search_service,
                analyzer=analyzer,
                region=region,
            )
            review_report = market_analyzer.run_daily_review()
        
        if review_report:
            is_us_premarket = False
            if region == "us":
                try:
                    from src.core.trading_calendar import get_market_session

                    is_us_premarket = get_market_session("us") == "pre_market"
                except Exception:
                    is_us_premarket = False
            header_title = "🎯 美股盘前大盘风向晨报" if is_us_premarket else "🎯 大盘复盘"

            # 保存报告到文件
            date_str = datetime.now().strftime('%Y%m%d')
            report_filename = f"market_review_{date_str}.md"
            filepath = notifier.save_report_to_file(
                f"# {header_title}\n\n{review_report}", 
                report_filename
            )
            logger.info(f"大盘复盘报告已保存: {filepath}")
            
            # 推送通知（合并模式下跳过，由 main 层统一发送）
            if merge_notification and send_notification:
                logger.info("合并推送模式：跳过大盘复盘单独推送，将在个股+大盘复盘后统一发送")
            elif send_notification and notifier.is_available():
                # 添加标题
                report_content = f"{header_title}\n\n{review_report}"

                success = notifier.send(report_content, email_send_to_all=True)
                if success:
                    logger.info("大盘复盘推送成功")
                else:
                    logger.warning("大盘复盘推送失败")
            elif not send_notification:
                logger.info("已跳过推送通知 (--no-notify)")
            
            return review_report
        
    except Exception as e:
        logger.error(f"大盘复盘分析失败: {e}")
    
    return None
