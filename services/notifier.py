# -*- coding: utf-8 -*-
"""Unified multi-channel notification router (Feishu webhook/app + Telegram).

Routes content and system alerts by channel prefix:
- webhook:* / app:* -> lazy-initialized FeishuBot
- telegram:* / telegram:<name>#<thread_id> -> lazy-initialized TelegramSender
"""

from __future__ import annotations

import logging
from typing import Any, List, Optional, Sequence, Tuple, Union

import config as app_config

from .feishu import FeishuBot
from .feishu_channels import ChannelOverride, ChannelTarget, FeishuChannelRegistry


class NotificationRouter:
    """多通道路由器，兼容 FeishuBot 常用调用接口并支持扇出与方案 B1。"""

    LEVEL_INFO = "INFO"
    LEVEL_WARNING = "WARNING"
    LEVEL_ERROR = "ERROR"

    LEVEL_EMOJI = {
        "INFO": "✅",
        "WARNING": "⚠️",
        "ERROR": "❌",
    }

    # 供 MonitorService 识别该实例支持富载荷（links / knowledge_doc_url / summary_markdown / local_image_path）
    supports_rich_payload = True

    def __init__(
        self,
        registry: Optional[FeishuChannelRegistry] = None,
        feishu_bot: Optional[FeishuBot] = None,
        telegram_sender: Optional[Any] = None,
        *,
        telegram_proxy: Optional[str] = None,
        telegram_api_base: Optional[str] = None,
        telegram_secret_header_name: Optional[str] = None,
        telegram_secret_header_value: Optional[str] = None,
    ):
        self.logger = logging.getLogger(f"{__name__}.{self.__class__.__name__}")
        self.registry = (
            registry if registry is not None else FeishuChannelRegistry.load()
        )
        self._feishu_bot = feishu_bot
        self._telegram_sender = telegram_sender
        self._telegram_proxy = telegram_proxy
        self._telegram_api_base = telegram_api_base
        self._telegram_secret_header_name = telegram_secret_header_name
        self._telegram_secret_header_value = telegram_secret_header_value

    def _get_feishu_bot(self) -> FeishuBot:
        if self._feishu_bot is None:
            self._feishu_bot = FeishuBot(registry=self.registry)
        return self._feishu_bot

    def _get_telegram_sender(self) -> Any:
        if self._telegram_sender is None:
            from .telegram import TelegramSender

            proxy = (
                self._telegram_proxy
                if self._telegram_proxy is not None
                else (app_config.TELEGRAM_PROXY or None)
            )
            api_base = (
                self._telegram_api_base
                if self._telegram_api_base is not None
                else (app_config.TELEGRAM_API_BASE_URL or None)
            )
            secret_header_name = (
                self._telegram_secret_header_name
                if self._telegram_secret_header_name is not None
                else (app_config.TELEGRAM_API_SECRET_HEADER or None)
            )
            secret_header_value = (
                self._telegram_secret_header_value
                if self._telegram_secret_header_value is not None
                else (app_config.TELEGRAM_API_SECRET_VALUE or None)
            )
            self._telegram_sender = TelegramSender(
                default_proxy=proxy,
                default_api_base=api_base,
                default_secret_header_name=secret_header_name,
                default_secret_header_value=secret_header_value,
            )
        return self._telegram_sender

    def _resolve_targets(
        self, kind: str, channel: ChannelOverride
    ) -> List[ChannelTarget]:
        try:
            return self.registry.pick_channels(kind, channel)
        except Exception as exc:
            self.logger.error("解析通知通道失败 (kind=%s, channel=%r): %s", kind, channel, exc)
            return []

    @staticmethod
    def _compose_feishu_markdown(
        base_markdown: str,
        *,
        summary_markdown: Optional[str] = None,
        summary_fallback_text: Optional[str] = None,
        knowledge_doc_url: Optional[str] = None,
    ) -> str:
        content = base_markdown
        if knowledge_doc_url and (summary_markdown or summary_fallback_text):
            placeholder = "**AI 总结**\n\n已写入飞书知识库，完整内容见下条链接预览。"
            if placeholder not in content:
                content = f"{content}\n\n{placeholder}" if content else placeholder
        elif summary_markdown:
            summary_block = f"**AI 总结**\n\n{summary_markdown}"
            content = f"{content}\n\n{summary_block}" if content else summary_block
        elif summary_fallback_text:
            content = (
                f"{content}\n\n{summary_fallback_text}"
                if content
                else summary_fallback_text
            )
        return content

    @staticmethod
    def _compose_telegram_content(
        base_markdown: str,
        *,
        summary_markdown: Optional[str] = None,
        summary_fallback_text: Optional[str] = None,
    ) -> str:
        content = base_markdown
        if not summary_markdown and summary_fallback_text:
            content = (
                f"{content}\n\n{summary_fallback_text}"
                if content
                else summary_fallback_text
            )
        return content

    async def send_card_message(
        self,
        influencer: str,
        platform: str,
        markdown_content: str,
        channel: ChannelOverride = None,
        addition_title: str = "",
        addition_subtitle: str = "",
        *,
        links: Optional[List[Tuple[str, str]]] = None,
        knowledge_doc_url: Optional[str] = None,
        knowledge_doc_preview_url: Optional[str] = None,
        summary_markdown: Optional[str] = None,
        summary_fallback_text: Optional[str] = None,
        cover_url: Optional[str] = None,
        image_urls: Optional[List[str]] = None,
    ) -> bool:
        """发送内容卡片，支持单通道及多通道扇出（飞书 / Telegram 差异化渲染）。"""
        targets = self._resolve_targets("content", channel)
        if not targets:
            return False

        effective_doc_url = knowledge_doc_preview_url or knowledge_doc_url
        any_success = False

        for target in targets:
            try:
                if target.kind in ("webhook", "app"):
                    feishu_bot = self._get_feishu_bot()
                    feishu_md = self._compose_feishu_markdown(
                        markdown_content,
                        summary_markdown=summary_markdown,
                        summary_fallback_text=summary_fallback_text,
                        knowledge_doc_url=effective_doc_url,
                    )
                    ok = await feishu_bot.send_card_message(
                        influencer,
                        platform,
                        feishu_md,
                        channel=target.channel,
                        addition_title=addition_title,
                        addition_subtitle=addition_subtitle,
                    )
                    if ok and effective_doc_url:
                        await feishu_bot.send_text(
                            effective_doc_url,
                            channel=target.channel,
                        )
                    any_success = any_success or bool(ok)
                elif target.kind == "telegram":
                    tg_sender = self._get_telegram_sender()
                    tg_content = self._compose_telegram_content(
                        markdown_content,
                        summary_markdown=summary_markdown,
                        summary_fallback_text=summary_fallback_text,
                    )
                    ok = await tg_sender.send_card_message(
                        target.config,
                        influencer,
                        tg_content,
                        addition_title=addition_title,
                        addition_subtitle=addition_subtitle,
                        platform=platform,
                        links=links,
                        knowledge_doc_url=effective_doc_url,
                        summary_markdown=summary_markdown,
                        cover_url=cover_url,
                        image_urls=image_urls,
                    )
                    any_success = any_success or bool(ok)
                else:
                    self.logger.error("未知目标类型: %s", target.kind)
            except Exception as exc:
                self.logger.error(
                    "发送内容消息到通道 %s 失败: %s", target.channel, exc
                )

        return any_success

    async def send_text(
        self,
        text: str,
        channel: ChannelOverride = None,
        *,
        links: Optional[List[Tuple[str, str]]] = None,
    ) -> bool:
        """发送纯文本消息，支持多通道扇出。"""
        targets = self._resolve_targets("content", channel)
        if not targets:
            return False

        any_success = False
        for target in targets:
            try:
                if target.kind in ("webhook", "app"):
                    ok = await self._get_feishu_bot().send_text(
                        text, channel=target.channel
                    )
                    any_success = any_success or bool(ok)
                elif target.kind == "telegram":
                    ok = await self._get_telegram_sender().send_text(
                        target.config, text, links=links
                    )
                    any_success = any_success or bool(ok)
                else:
                    self.logger.error("未知目标类型: %s", target.kind)
            except Exception as exc:
                self.logger.error(
                    "发送文本消息到通道 %s 失败: %s", target.channel, exc
                )

        return any_success

    async def send_system_notification(
        self,
        level: str,
        title: str,
        content: str,
        *,
        local_image_path: Optional[str] = None,
        channel: ChannelOverride = None,
    ) -> bool:
        """发送系统告警通知（走 defaults.alert，支持可选本地图片如 QR 码）。"""
        targets = self._resolve_targets("alert", channel)
        if not targets:
            return False

        emoji = self.LEVEL_EMOJI.get(level, "📢")
        tg_title = f"{emoji} [{level}] {title}"
        cached_feishu_image_key: Optional[str] = None
        feishu_image_uploaded = False
        any_success = False

        for target in targets:
            try:
                if target.kind in ("webhook", "app"):
                    feishu_bot = self._get_feishu_bot()
                    feishu_content = content
                    if local_image_path:
                        if not feishu_image_uploaded:
                            cached_feishu_image_key = (
                                await feishu_bot.upload_local_image(local_image_path)
                            )
                            feishu_image_uploaded = True
                        if cached_feishu_image_key:
                            feishu_content = (
                                f"{feishu_content}\n\n![B站登录二维码]({cached_feishu_image_key})"
                            )
                        else:
                            feishu_content = (
                                f"{feishu_content}\n\n二维码文件: {local_image_path}"
                                "\n\n⚠️ 未配置飞书应用凭证，无法上传图片。"
                            )
                    ok = await feishu_bot.send_system_notification(
                        level,
                        title,
                        feishu_content,
                        channel=target.channel,
                    )
                    any_success = any_success or bool(ok)
                elif target.kind == "telegram":
                    tg_sender = self._get_telegram_sender()
                    ok = await tg_sender.send_system_notification(
                        target.config,
                        tg_title,
                        content,
                        local_image_path=local_image_path,
                    )
                    any_success = any_success or bool(ok)
                else:
                    self.logger.error("未知目标类型: %s", target.kind)
            except Exception as exc:
                self.logger.error(
                    "发送系统通知到通道 %s 失败: %s", target.channel, exc
                )

        return any_success

    async def upload_local_image(self, image_path: str) -> Optional[str]:
        """兼容旧调用方：若存在飞书通道则委托飞书上传本地图片。"""
        if self._feishu_bot is not None or self.registry.has_feishu_channels():
            return await self._get_feishu_bot().upload_local_image(image_path)
        return None

    async def close(self) -> None:
        """释放底层网络会话资源。"""
        if self._telegram_sender is not None and hasattr(
            self._telegram_sender, "close"
        ):
            await self._telegram_sender.close()
