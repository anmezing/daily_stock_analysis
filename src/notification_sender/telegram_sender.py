# -*- coding: utf-8 -*-
"""
Telegram 发送提醒服务

职责：
1. 通过 Telegram Bot API 发送 文本消息
2. 通过 Telegram Bot API 发送 图片消息
"""
import logging
from typing import Any, Dict, List, Optional
import requests
import time
import re

from src.config import Config


logger = logging.getLogger(__name__)


def escape_telegram_markdown_v1(value: Any) -> str:
    """Escape Telegram Legacy Markdown v1 control chars (`_`, `*`, `` ` ``, `[`) outside entities."""
    text = str(value if value is not None else "")
    for ch in ("_", "*", "`", "["):
        text = text.replace(ch, f"\\{ch}")
    return text


def sanitize_telegram_code_span(value: Any) -> str:
    """Sanitize dynamic text placed inside backtick `` `...` `` spans (no backslash escaping)."""
    return str(value if value is not None else "").replace("`", "'").replace("\r", " ").replace("\n", " ")


class TelegramSender:
    
    def __init__(self, config: Config):
        """
        初始化 Telegram 配置

        Args:
            config: 配置对象
        """
        self._telegram_config = {
            'bot_token': getattr(config, 'telegram_bot_token', None),
            'chat_id': getattr(config, 'telegram_chat_id', None),
            'message_thread_id': getattr(config, 'telegram_message_thread_id', None),
        }
    
    def _is_telegram_configured(self) -> bool:
        """检查 Telegram 配置是否完整"""
        return bool(self._telegram_config['bot_token'] and self._telegram_config['chat_id'])
   
    def send_to_telegram(self, content: str) -> bool:
        """
        推送消息到 Telegram 机器人
        
        Telegram Bot API 格式：
        POST https://api.telegram.org/bot<token>/sendMessage
        {
            "chat_id": "xxx",
            "text": "消息内容",
            "parse_mode": "Markdown"
        }
        
        Args:
            content: 消息内容（Markdown 格式）
            
        Returns:
            是否发送成功
        """
        if not self._is_telegram_configured():
            logger.warning("Telegram 配置不完整，跳过推送")
            return False
        
        bot_token = self._telegram_config['bot_token']
        chat_id = self._telegram_config['chat_id']
        message_thread_id = self._telegram_config.get('message_thread_id')
        
        try:
            # Telegram API 端点
            api_url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
            
            # Telegram 消息最大长度 4096 UTF-16 字符单元
            max_length = 4096
            
            if self._fits_telegram_limit(content, max_length):
                # 单条消息发送
                return self._send_telegram_message(api_url, chat_id, content, message_thread_id)
            else:
                # 分段发送长消息
                return self._send_telegram_chunked(api_url, chat_id, content, max_length, message_thread_id)
                
        except Exception as e:
            logger.error(f"发送 Telegram 消息失败: {e}")
            import traceback
            logger.debug(traceback.format_exc())
            return False

    def send_telegram_with_keyboard(
        self,
        content: str,
        inline_keyboard: Optional[List[List[Dict[str, str]]]] = None,
        target_chat_id: Optional[str] = None,
    ) -> bool:
        """推送带 Inline Keyboard 快捷按钮的消息到 Telegram。"""
        bot_token = self._telegram_config.get('bot_token')
        chat_id = target_chat_id or self._telegram_config.get('chat_id')
        if not bot_token or not chat_id:
            logger.warning("Telegram 配置不完整，跳过按钮消息推送")
            return False

        message_thread_id = self._telegram_config.get('message_thread_id')
        reply_markup: Optional[Dict[str, Any]] = (
            {"inline_keyboard": inline_keyboard} if inline_keyboard else None
        )
        try:
            api_url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
            max_length = 4096
            if self._fits_telegram_limit(content, max_length):
                return self._send_telegram_message(
                    api_url, chat_id, content, message_thread_id, reply_markup=reply_markup
                )
            return self._send_telegram_chunked(
                api_url, chat_id, content, max_length, message_thread_id, reply_markup=reply_markup
            )
        except Exception as e:
            logger.error(f"发送 Telegram 按钮消息失败: {e}")
            return False
    
    def _send_telegram_message(
        self,
        api_url: str,
        chat_id: str,
        text: str,
        message_thread_id: Optional[str] = None,
        reply_markup: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Send a single Telegram message with exponential backoff retry (Fixes #287)"""
        # Convert Markdown to Telegram-compatible format
        telegram_text = self._convert_to_telegram_markdown(text)
        
        payload: Dict[str, Any] = {
            "chat_id": chat_id,
            "text": telegram_text,
            "parse_mode": "Markdown",
            "disable_web_page_preview": True
        }

        if message_thread_id:
            payload['message_thread_id'] = message_thread_id
        if reply_markup:
            payload['reply_markup'] = reply_markup

        max_retries = 3
        for attempt in range(1, max_retries + 1):
            try:
                response = requests.post(api_url, json=payload, timeout=10)
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                if attempt < max_retries:
                    delay = 2 ** attempt  # 2s, 4s
                    logger.warning(f"Telegram request failed (attempt {attempt}/{max_retries}): {e}, "
                                   f"retrying in {delay}s...")
                    time.sleep(delay)
                    continue
                else:
                    logger.error(f"Telegram request failed after {max_retries} attempts: {e}")
                    return False
        
            if response.status_code == 200:
                result = response.json()
                if result.get('ok'):
                    logger.info("Telegram 消息发送成功")
                    return True
                else:
                    error_desc = result.get('description', '未知错误')
                    logger.error(f"Telegram 返回错误: {error_desc}")
                    
                    # If Markdown parsing failed, fall back to plain text
                    if 'parse' in error_desc.lower() or 'markdown' in error_desc.lower():
                        logger.info("尝试使用纯文本格式重新发送...")
                        plain_payload = dict(payload)
                        plain_payload.pop('parse_mode', None)
                        plain_payload['text'] = text  # Use original text
                        
                        try:
                            response = requests.post(api_url, json=plain_payload, timeout=10)
                            if response.status_code == 200 and response.json().get('ok'):
                                logger.info("Telegram 消息发送成功（纯文本）")
                                return True
                        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                            logger.error(f"Telegram plain-text fallback failed: {e}")
                    
                    return False
            elif response.status_code == 429:
                # Rate limited — respect Retry-After header
                retry_after = int(response.headers.get('Retry-After', 2 ** attempt))
                if attempt < max_retries:
                    logger.warning(f"Telegram rate limited, retrying in {retry_after}s "
                                   f"(attempt {attempt}/{max_retries})...")
                    time.sleep(retry_after)
                    continue
                else:
                    logger.error(f"Telegram rate limited after {max_retries} attempts")
                    return False
            else:
                low_body = (response.text or "").lower()
                if response.status_code == 400 and (
                    'parse' in low_body
                    or 'entities' in low_body
                    or 'markdown' in low_body
                ):
                    logger.info("Telegram Markdown 实体解析失败 (HTTP 400)，尝试纯文本格式重新发送...")
                    plain_payload = dict(payload)
                    plain_payload.pop('parse_mode', None)
                    plain_payload['text'] = text
                    try:
                        plain_resp = requests.post(api_url, json=plain_payload, timeout=10)
                        if plain_resp.status_code == 200 and plain_resp.json().get('ok'):
                            logger.info("Telegram 消息发送成功（纯文本回退）")
                            return True
                    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                        logger.error(f"Telegram plain-text fallback failed: {e}")

                if response.status_code == 400 and reply_markup and (
                    'button_data_invalid' in low_body or 'reply_markup' in low_body
                ):
                    logger.warning("Telegram 按钮数据异常 (HTTP 400)，移除按钮降级发送正文...")
                    no_btn_payload = dict(payload)
                    no_btn_payload.pop('reply_markup', None)
                    no_btn_payload.pop('parse_mode', None)
                    no_btn_payload['text'] = text
                    try:
                        nb_resp = requests.post(api_url, json=no_btn_payload, timeout=10)
                        if nb_resp.status_code == 200 and nb_resp.json().get('ok'):
                            return True
                    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
                        pass

                if attempt < max_retries and response.status_code >= 500:
                    delay = 2 ** attempt
                    logger.warning(f"Telegram server error HTTP {response.status_code} "
                                   f"(attempt {attempt}/{max_retries}), retrying in {delay}s...")
                    time.sleep(delay)
                    continue
                logger.error(f"Telegram 请求失败: HTTP {response.status_code}")
                logger.error(f"响应内容: {response.text}")
                return False

        return False
    
    @staticmethod
    def _telegram_utf16_len(text: str) -> int:
        """Telegram enforces 4096 UTF-16 code units (surrogate-pair emojis count as 2)."""
        return len((text or "").encode("utf-16-le", errors="surrogatepass")) // 2

    def _has_visible_telegram_text(self, text: str) -> bool:
        """Return True only if text remains non-empty after whitespace and Telegram Markdown stripping."""
        if not text or not text.strip():
            return False
        return bool(self._convert_to_telegram_markdown(text).strip())

    def _fits_telegram_limit(self, text: str, max_length: int = 4096) -> bool:
        """Check whether both raw text and converted Telegram Markdown fit within max_length UTF-16 units."""
        if self._telegram_utf16_len(text) > max_length:
            return False
        converted = self._convert_to_telegram_markdown(text)
        return self._telegram_utf16_len(converted) <= max_length

    def _split_oversized_section(self, section: str, max_length: int) -> List[str]:
        """Recursively split a single section that exceeds max_length (e.g. market review without \\n---\\n)."""
        if not self._has_visible_telegram_text(section):
            return []
        if self._fits_telegram_limit(section, max_length):
            return [section]

        # Try hierarchical semantic boundaries: ## headings -> ### headings -> blank lines -> single lines
        for pattern, restore_prefix in (
            ("\n## ", "## "),
            ("\n### ", "### "),
            ("\n\n", ""),
            ("\n", ""),
        ):
            if pattern not in section:
                continue
            raw_parts = section.split(pattern)
            joiner = "\n\n" if restore_prefix else pattern
            pieces = [raw_parts[0]] + [f"{restore_prefix}{p}" for p in raw_parts[1:]]
            pieces = [p for p in pieces if self._has_visible_telegram_text(p)]
            if len(pieces) <= 1:
                continue

            packed: List[str] = []
            buf: List[str] = []
            for piece in pieces:
                candidate = joiner.join(buf + [piece]) if buf else piece
                if self._fits_telegram_limit(candidate, max_length):
                    buf.append(piece)
                else:
                    if buf:
                        packed.append(joiner.join(buf))
                        buf = []
                    if self._fits_telegram_limit(piece, max_length):
                        buf = [piece]
                    else:
                        packed.extend(self._split_oversized_section(piece, max_length))
            if buf:
                packed.append(joiner.join(buf))
            return [c for c in packed if self._has_visible_telegram_text(c)]

        # Last-resort hard character slice (accounting for surrogate pairs / bracket escaping headroom)
        slices: List[str] = []
        step = max(1, max_length // 2)
        start = 0
        while start < len(section):
            end = min(len(section), start + max_length)
            while end > start + 1 and not self._fits_telegram_limit(section[start:end], max_length):
                end = max(start + 1, end - max(1, (end - start) // 4) if (end - start) > 32 else end - 1)
            if end <= start:
                end = min(len(section), start + step)
            seg = section[start:end]
            if self._has_visible_telegram_text(seg):
                slices.append(seg)
            start = end
        return slices

    def _split_telegram_chunks(self, content: str, max_length: int = 4096) -> List[str]:
        """Split long Telegram content into <= max_length chunks without dropping oversized sections."""
        sections = [s for s in content.split("\n---\n") if self._has_visible_telegram_text(s)]
        chunks: List[str] = []
        current_chunk: List[str] = []

        for section in sections:
            candidate = "\n---\n".join(current_chunk + [section]) if current_chunk else section
            if self._fits_telegram_limit(candidate, max_length):
                current_chunk.append(section)
                continue

            if current_chunk:
                chunks.append("\n---\n".join(current_chunk))
                current_chunk = []

            if self._fits_telegram_limit(section, max_length):
                current_chunk = [section]
            else:
                chunks.extend(self._split_oversized_section(section, max_length))

        if current_chunk:
            chunks.append("\n---\n".join(current_chunk))

        return [c for c in chunks if self._has_visible_telegram_text(c)]

    def _send_telegram_chunked(
        self,
        api_url: str,
        chat_id: str,
        content: str,
        max_length: int,
        message_thread_id: Optional[str] = None,
        reply_markup: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """分段发送长 Telegram 消息"""
        chunks = self._split_telegram_chunks(content, max_length)
        if not chunks:
            logger.warning("Telegram 待发送消息为空，跳过发送")
            return False
        all_success = True
        total_chunks = len(chunks)

        for chunk_index, chunk_content in enumerate(chunks, 1):
            is_last = chunk_index == total_chunks
            logger.info(f"发送 Telegram 消息块 {chunk_index}/{total_chunks}...")
            if not self._send_telegram_message(
                api_url,
                chat_id,
                chunk_content,
                message_thread_id,
                reply_markup=reply_markup if is_last else None,
            ):
                all_success = False

        return all_success

    def _send_telegram_photo(self, image_bytes: bytes) -> bool:
        """Send image via Telegram sendPhoto API (Issue #289)."""
        if not self._is_telegram_configured():
            return False
        bot_token = self._telegram_config['bot_token']
        chat_id = self._telegram_config['chat_id']
        message_thread_id = self._telegram_config.get('message_thread_id')
        api_url = f"https://api.telegram.org/bot{bot_token}/sendPhoto"
        try:
            data = {"chat_id": chat_id}
            if message_thread_id:
                data['message_thread_id'] = message_thread_id
            files = {"photo": ("report.png", image_bytes, "image/png")}
            response = requests.post(api_url, data=data, files=files, timeout=30)
            if response.status_code == 200 and response.json().get('ok'):
                logger.info("Telegram 图片发送成功")
                return True
            logger.error("Telegram 图片发送失败: %s", response.text[:200])
            return False
        except Exception as e:
            logger.error("Telegram 图片发送异常: %s", e)
            return False

    def _convert_to_telegram_markdown(self, text: str) -> str:
        """
        将标准 Markdown 转换为 Telegram Legacy Markdown (v1) 支持的格式：
        - 保护 ```代码块``` 与 `行内代码` 不被二次替换
        - 移除 # 标题标记（Telegram 不支持）
        - 转换 **bold** 为 *bold*
        - 仅保留合法的 [text](http(s)://url) 链接，其余散落 `[` 转义为 `\\[`
          （注意：Legacy Markdown v1 中 `(`, `)`, `]` 不可转义，加反斜杠会原样显示 `\\(`）
        """
        import uuid as _uuid

        token = _uuid.uuid4().hex[:8]
        code_ph = f"@@TGCODE{token}@@"
        link_ph = f"@@TGLINK{token}@@"
        saved_codes: List[str] = []
        saved_links: List[str] = []

        def _save_code(m: re.Match) -> str:
            saved_codes.append(m.group(0))
            return f"{code_ph}{len(saved_codes) - 1}@@"

        def _save_link(m: re.Match) -> str:
            saved_links.append(m.group(0))
            return f"{link_ph}{len(saved_links) - 1}@@"

        # Step 1: protect fenced code blocks and inline code spans first
        result = re.sub(r'```[\s\S]*?```|`[^`\n]+`', _save_code, text)

        # Step 2: strip markdown heading markers & convert **bold** -> *bold*
        result = re.sub(r'^#{1,6}\s+', '', result, flags=re.MULTILINE)
        result = re.sub(r'\*\*(.+?)\*\*', r'*\1*', result)

        # Step 3: protect valid http(s) markdown links only
        result = re.sub(r'\[([^\]]+)\]\((https?://[^)\s]+)\)', _save_link, result)

        # Step 4: escape stray unescaped '[' outside valid links and code spans (avoid turning '\[' into '\\[')
        result = re.sub(r'(?<!\\)\[', r'\\[', result)

        # Step 5: restore links then code blocks
        for i, link in enumerate(saved_links):
            result = result.replace(f"{link_ph}{i}@@", link)
        for i, code_seg in enumerate(saved_codes):
            result = result.replace(f"{code_ph}{i}@@", code_seg)

        return result
    