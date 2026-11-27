# -*- coding: utf-8 -*-

import importlib
import json
import logging
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from services.ai_summary.service import VideoSummaryResult
from services.feishu_channels import ChannelTarget, FeishuChannelRegistry
from services.monitor import Creator, MonitorService
from services.notifier import NotificationRouter
from services.telegram import TelegramTarget


def _reload_config():
    import config

    importlib.reload(config)
    return config


class _FakeFeishuBot:
    LEVEL_INFO = "INFO"
    LEVEL_WARNING = "WARNING"
    LEVEL_ERROR = "ERROR"

    def __init__(self, *, card_result=True, text_result=True, alert_result=True, raise_on_card=False):
        self.cards = []
        self.texts = []
        self.alerts = []
        self.uploaded_images = []
        self.card_result = card_result
        self.text_result = text_result
        self.alert_result = alert_result
        self.raise_on_card = raise_on_card

    async def send_card_message(
        self,
        influencer,
        platform,
        markdown_content,
        channel=None,
        addition_title="",
        addition_subtitle="",
    ):
        if self.raise_on_card:
            raise RuntimeError("feishu boom")
        self.cards.append(
            {
                "influencer": influencer,
                "platform": platform,
                "markdown_content": markdown_content,
                "channel": channel,
                "addition_title": addition_title,
                "addition_subtitle": addition_subtitle,
            }
        )
        return self.card_result

    async def send_text(self, text, channel=None):
        self.texts.append({"text": text, "channel": channel})
        return self.text_result

    async def send_system_notification(self, level, title, content, channel=None):
        self.alerts.append(
            {"level": level, "title": title, "content": content, "channel": channel}
        )
        return self.alert_result

    async def upload_local_image(self, image_path):
        self.uploaded_images.append(image_path)
        return "img_fake_qr_key"


class _FakeTelegramSender:
    def __init__(self, *, card_result=True, text_result=True, alert_result=True, raise_on_card=False):
        self.cards = []
        self.texts = []
        self.alerts = []
        self.closed = False
        self.card_result = card_result
        self.text_result = text_result
        self.alert_result = alert_result
        self.raise_on_card = raise_on_card

    async def send_card_message(
        self,
        target,
        influencer_name,
        content,
        addition_title="",
        addition_subtitle="",
        *,
        platform="bilibili",
        links=None,
        knowledge_doc_url=None,
        summary_markdown=None,
        cover_url=None,
        image_urls=None,
    ):
        if self.raise_on_card:
            raise RuntimeError("telegram boom")
        self.cards.append(
            {
                "target": target,
                "influencer_name": influencer_name,
                "content": content,
                "addition_title": addition_title,
                "addition_subtitle": addition_subtitle,
                "platform": platform,
                "links": links,
                "knowledge_doc_url": knowledge_doc_url,
                "summary_markdown": summary_markdown,
                "cover_url": cover_url,
                "image_urls": image_urls,
            }
        )
        return self.card_result

    async def send_text(self, target, text, *, links=None):
        self.texts.append({"target": target, "text": text, "links": links})
        return self.text_result

    async def send_system_notification(
        self, target, title, content, *, local_image_path=None
    ):
        self.alerts.append(
            {
                "target": target,
                "title": title,
                "content": content,
                "local_image_path": local_image_path,
            }
        )
        return self.alert_result

    async def close(self):
        self.closed = True


class TestChannelRegistryMultiChannel(unittest.TestCase):
    def setUp(self):
        self._env_patch = mock.patch.dict(os.environ, {}, clear=False)
        self._env_patch.start()
        for key in (
            "CHANNELS_CONFIG",
            "FEISHU_CHANNELS_CONFIG",
            "FEISHU_TEMPLATE_ID",
            "TELEGRAM_BOT_TOKEN",
            "TELEGRAM_CHAT_ID",
            "TELEGRAM_THREAD_ID",
            "TELEGRAM_ALERT_CHAT_ID",
            "TELEGRAM_ALERT_THREAD_ID",
            "TELEGRAM_PROXY",
            "TELEGRAM_API_BASE_URL",
            "TELEGRAM_API_SECRET_HEADER",
            "TELEGRAM_API_SECRET_VALUE",
        ):
            os.environ.pop(key, None)

    def tearDown(self):
        self._env_patch.stop()

    def test_telegram_inline_topic_override_and_multi_channel_fanout(self):
        registry = FeishuChannelRegistry(
            {
                "defaults": {
                    "content": ["app:default", "telegram:default"],
                    "alert": "telegram:alerts",
                },
                "apps": {
                    "default": {
                        "app_id": "cli_1",
                        "app_secret": "sec_1",
                        "receive_id_type": "chat_id",
                        "receive_id": "oc_1",
                    }
                },
                "telegram": {
                    "default": {
                        "bot_token": "111:AAA",
                        "chat_id": "-100999",
                        "message_thread_id": 5,
                        "proxy": "http://127.0.0.1:7890",
                    },
                    "alerts": {
                        "bot_token": "111:AAA",
                        "chat_id": "-100888",
                        "message_thread_id": 99,
                    },
                },
            }
        )

        # defaults list fan-out
        targets = registry.pick_channels("content")
        self.assertEqual(len(targets), 2)
        self.assertIsInstance(targets[0], ChannelTarget)
        self.assertEqual(targets[0].kind, "app")
        self.assertEqual(targets[1].kind, "telegram")
        self.assertIsInstance(targets[1].config, TelegramTarget)
        self.assertEqual(targets[1].config.message_thread_id, 5)

        # pick_channel backward compatibility: returns first target channel string
        self.assertEqual(registry.pick_channel("content"), "app:default")

        # inline topic override telegram:<name>#<thread_id>
        topic_targets = registry.pick_channels(
            "content", ["telegram:default#42", "telegram:default#42"]
        )
        self.assertEqual(len(topic_targets), 1)
        self.assertEqual(topic_targets[0].channel, "telegram:default#42")
        self.assertEqual(topic_targets[0].config.name, "default")
        self.assertEqual(topic_targets[0].config.chat_id, "-100999")
        self.assertEqual(topic_targets[0].config.message_thread_id, 42)
        self.assertEqual(topic_targets[0].config.proxy, "http://127.0.0.1:7890")

        # invalid thread_id raises ValueError
        with self.assertRaises(ValueError):
            registry.pick_channels("content", "telegram:default#notanint")
        with self.assertRaises(ValueError):
            registry.pick_channels("content", "telegram:default#0")
        with self.assertRaises(ValueError):
            registry.pick_channels("content", "telegram:default#")

    def test_telegram_only_json_file_and_channels_config_precedence(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            primary_path = os.path.join(tmpdir, "channels.json")
            fallback_path = os.path.join(tmpdir, "feishu_channels.json")
            with open(primary_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "defaults": {
                            "content": "telegram:main",
                            "alert": "telegram:main#7",
                        },
                        "telegram": {
                            "main": {
                                "bot_token": "222:BBB",
                                "chat_id": "-100777",
                            }
                        },
                    },
                    f,
                )
            with open(fallback_path, "w", encoding="utf-8") as f:
                json.dump({"defaults": {}, "webhooks": {}}, f)

            os.environ["CHANNELS_CONFIG"] = primary_path
            os.environ["FEISHU_CHANNELS_CONFIG"] = fallback_path

            registry = FeishuChannelRegistry.load()
            self.assertFalse(registry.has_feishu_channels())
            self.assertTrue(registry.has_telegram_channels())
            content_targets = registry.pick_channels("content")
            alert_targets = registry.pick_channels("alert")
            self.assertEqual(content_targets[0].config.chat_id, "-100777")
            self.assertIsNone(content_targets[0].config.message_thread_id)
            self.assertEqual(alert_targets[0].config.message_thread_id, 7)

    def test_pure_telegram_env_fallback_without_channels_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            missing_path = os.path.join(tmpdir, "does_not_exist.json")
            os.environ["CHANNELS_CONFIG"] = missing_path
            os.environ["TELEGRAM_BOT_TOKEN"] = "333:CCC"
            os.environ["TELEGRAM_CHAT_ID"] = "-100111"
            os.environ["TELEGRAM_THREAD_ID"] = "10"
            os.environ["TELEGRAM_ALERT_CHAT_ID"] = "-100222"
            os.environ["TELEGRAM_ALERT_THREAD_ID"] = "20"
            os.environ["TELEGRAM_PROXY"] = "http://127.0.0.1:7890"
            os.environ["TELEGRAM_API_BASE_URL"] = "https://tg-proxy.example.com"
            os.environ["TELEGRAM_API_SECRET_HEADER"] = "X-Secret"
            os.environ["TELEGRAM_API_SECRET_VALUE"] = "s3cr3t"

            registry = FeishuChannelRegistry.load()
            self.assertFalse(registry.has_feishu_channels())
            self.assertTrue(registry.has_telegram_channels())

            content = registry.pick_channels("content")[0].config
            alert = registry.pick_channels("alert")[0].config
            self.assertEqual(content.bot_token, "333:CCC")
            self.assertEqual(content.chat_id, "-100111")
            self.assertEqual(content.message_thread_id, 10)
            self.assertEqual(content.proxy, "http://127.0.0.1:7890")
            self.assertEqual(content.api_base, "https://tg-proxy.example.com")
            self.assertEqual(content.secret_header_name, "X-Secret")
            self.assertEqual(content.secret_header_value, "s3cr3t")

            self.assertEqual(alert.chat_id, "-100222")
            self.assertEqual(alert.message_thread_id, 20)

    def test_missing_file_and_missing_env_raises_file_not_found(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            os.environ["CHANNELS_CONFIG"] = os.path.join(tmpdir, "missing.json")
            with self.assertRaises(FileNotFoundError):
                FeishuChannelRegistry.load()

    def test_get_config_status_supports_pure_telegram_and_feishu(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            missing_path = os.path.join(tmpdir, "missing.json")

            # 1) Pure Telegram via env (no feishu_channels.json, no FEISHU_TEMPLATE_ID)
            os.environ["CHANNELS_CONFIG"] = missing_path
            os.environ["TELEGRAM_BOT_TOKEN"] = "123:XYZ"
            os.environ["TELEGRAM_CHAT_ID"] = "-100555"
            cfg = _reload_config()
            status = cfg.get_config_status()
            self.assertFalse(status["feishu_configured"])
            self.assertTrue(status["telegram_configured"])
            self.assertTrue(status["notification_configured"])

            # 2) Telegram-only JSON file without FEISHU_TEMPLATE_ID
            os.environ.pop("TELEGRAM_BOT_TOKEN", None)
            os.environ.pop("TELEGRAM_CHAT_ID", None)
            tg_file = os.path.join(tmpdir, "tg_only.json")
            with open(tg_file, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "defaults": {"content": "telegram:default"},
                        "telegram": {
                            "default": {"bot_token": "123:XYZ", "chat_id": "-100555"}
                        },
                    },
                    f,
                )
            os.environ["CHANNELS_CONFIG"] = tg_file
            cfg = _reload_config()
            status = cfg.get_config_status()
            self.assertFalse(status["feishu_configured"])
            self.assertTrue(status["telegram_configured"])
            self.assertTrue(status["notification_configured"])

            # 3) Feishu-only JSON file without FEISHU_TEMPLATE_ID -> not ready
            fs_file = os.path.join(tmpdir, "fs_only.json")
            with open(fs_file, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "defaults": {"content": "webhook:default"},
                        "webhooks": {
                            "default": {"url": "https://open.feishu.cn/hook/1"}
                        },
                    },
                    f,
                )
            os.environ["CHANNELS_CONFIG"] = fs_file
            os.environ["FEISHU_TEMPLATE_ID"] = "YOUR_TEMPLATE_ID"
            cfg = _reload_config()
            status = cfg.get_config_status()
            self.assertFalse(status["feishu_configured"])
            self.assertFalse(status["telegram_configured"])
            self.assertFalse(status["notification_configured"])

            # 4) Feishu-only JSON file WITH valid FEISHU_TEMPLATE_ID -> ready
            os.environ["FEISHU_TEMPLATE_ID"] = "tmpl_valid"
            cfg = _reload_config()
            status = cfg.get_config_status()
            self.assertTrue(status["feishu_configured"])
            self.assertTrue(status["notification_configured"])

    def test_placeholder_telegram_token_is_ignored_in_registry_and_status(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            channels_file = os.path.join(tmpdir, "feishu_channels.json")
            with open(channels_file, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "defaults": {"content": "app:default", "alert": "webhook:alerts"},
                        "apps": {
                            "default": {
                                "app_id": "cli_real",
                                "app_secret": "sec_real",
                                "receive_id_type": "chat_id",
                                "receive_id": "oc_real",
                            }
                        },
                        "webhooks": {
                            "alerts": {
                                "url": "https://open.feishu.cn/open-apis/bot/v2/hook/REAL",
                                "secret": "",
                            }
                        },
                        "telegram": {
                            "default": {
                                "bot_token": "REPLACE_ME",
                                "chat_id": "-1001234567890",
                            }
                        },
                    },
                    f,
                )

            os.environ["CHANNELS_CONFIG"] = channels_file
            os.environ["FEISHU_TEMPLATE_ID"] = "tmpl_real"
            # Even if env has TELEGRAM_BOT_TOKEN, an explicit REPLACE_ME placeholder in file must not activate Telegram
            os.environ["TELEGRAM_BOT_TOKEN"] = "123:ENV_TOKEN"
            os.environ["TELEGRAM_CHAT_ID"] = "-100999"

            registry = FeishuChannelRegistry.load()
            self.assertTrue(registry.has_feishu_channels())
            self.assertFalse(registry.has_telegram_channels())
            self.assertIsNone(registry.resolve_telegram("telegram:default"))

            cfg = _reload_config()
            status = cfg.get_config_status()
            self.assertTrue(status["feishu_configured"])
            self.assertFalse(status["telegram_configured"])
            self.assertTrue(status["notification_configured"])

    def test_get_config_status_matches_load_priority_when_file_exists_without_telegram(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fs_file = os.path.join(tmpdir, "feishu_only.json")
            with open(fs_file, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "defaults": {"content": "webhook:default"},
                        "webhooks": {
                            "default": {"url": "https://open.feishu.cn/hook/1"}
                        },
                    },
                    f,
                )
            os.environ["CHANNELS_CONFIG"] = fs_file
            os.environ["FEISHU_TEMPLATE_ID"] = "tmpl_valid"
            os.environ["TELEGRAM_BOT_TOKEN"] = "123:XYZ"
            os.environ["TELEGRAM_CHAT_ID"] = "-100555"

            registry = FeishuChannelRegistry.load()
            self.assertFalse(registry.has_telegram_channels())

            cfg = _reload_config()
            status = cfg.get_config_status()
            self.assertTrue(status["feishu_configured"])
            self.assertFalse(status["telegram_configured"])
            self.assertTrue(status["notification_configured"])


class TestNotificationRouterPlanB1(unittest.IsolatedAsyncioTestCase):
    def _build_mixed_registry(self) -> FeishuChannelRegistry:
        return FeishuChannelRegistry(
            {
                "defaults": {
                    "content": ["app:default", "telegram:default#12"],
                    "alert": ["webhook:alerts", "telegram:alerts"],
                },
                "apps": {
                    "default": {
                        "app_id": "cli_1",
                        "app_secret": "sec_1",
                        "receive_id_type": "chat_id",
                        "receive_id": "oc_1",
                    }
                },
                "webhooks": {
                    "alerts": {
                        "url": "https://open.feishu.cn/open-apis/bot/v2/hook/ALERTS",
                        "secret": "",
                    }
                },
                "telegram": {
                    "default": {
                        "bot_token": "111:AAA",
                        "chat_id": "-100999",
                    },
                    "alerts": {
                        "bot_token": "111:AAA",
                        "chat_id": "-100888",
                        "message_thread_id": 77,
                    },
                },
            }
        )

    async def test_plan_b1_feishu_vs_telegram_knowledge_doc_behavior(self):
        registry = self._build_mixed_registry()
        fake_feishu = _FakeFeishuBot()
        fake_tg = _FakeTelegramSender()
        router = NotificationRouter(
            registry=registry, feishu_bot=fake_feishu, telegram_sender=fake_tg
        )

        summary_md = "## 核心观点\n- 要点1\n\n## 细化时间线\n- [00:10] 细节"
        doc_url = "https://tenant.feishu.cn/wiki/doc123"
        links = [
            ("📺 原视频", "https://www.bilibili.com/video/BV1test"),
            ("📄 原动态", "https://t.bilibili.com/101"),
        ]

        ok = await router.send_card_message(
            "测试UP",
            "哔哩哔哩",
            "**视频标题**\n\n[原视频链接](https://www.bilibili.com/video/BV1test)",
            addition_title="发布新视频",
            links=links,
            knowledge_doc_url=doc_url,
            summary_markdown=summary_md,
            cover_url="https://i0.hdslb.com/cover.jpg",
        )

        self.assertTrue(ok)

        # Feishu: placeholder in card + follow-up bare URL text message
        self.assertEqual(len(fake_feishu.cards), 1)
        feishu_card = fake_feishu.cards[0]
        self.assertEqual(feishu_card["channel"], "app:default")
        self.assertIn("已写入飞书知识库", feishu_card["markdown_content"])
        self.assertNotIn("细化时间线", feishu_card["markdown_content"])
        self.assertEqual(len(fake_feishu.texts), 1)
        self.assertEqual(fake_feishu.texts[0]["text"], doc_url)
        self.assertEqual(fake_feishu.texts[0]["channel"], "app:default")

        # Telegram: summary_markdown + knowledge_doc_url + cover_url + links, NO extra send_text
        self.assertEqual(len(fake_tg.cards), 1)
        tg_card = fake_tg.cards[0]
        self.assertEqual(tg_card["target"].message_thread_id, 12)
        self.assertEqual(tg_card["summary_markdown"], summary_md)
        self.assertEqual(tg_card["knowledge_doc_url"], doc_url)
        self.assertEqual(tg_card["cover_url"], "https://i0.hdslb.com/cover.jpg")
        self.assertEqual(tg_card["links"], links)
        self.assertNotIn("已写入飞书知识库", tg_card["content"])
        self.assertEqual(len(fake_tg.texts), 0)

        await router.close()
        self.assertTrue(fake_tg.closed)

    async def test_pure_telegram_router_does_not_instantiate_feishu(self):
        registry = FeishuChannelRegistry(
            {
                "defaults": {"content": "telegram:default", "alert": "telegram:default"},
                "telegram": {
                    "default": {"bot_token": "111:AAA", "chat_id": "-100999"}
                },
            }
        )
        fake_tg = _FakeTelegramSender()
        router = NotificationRouter(registry=registry, telegram_sender=fake_tg)

        ok = await router.send_card_message("UP", "哔哩哔哩", "正文")
        self.assertTrue(ok)
        self.assertIsNone(router._feishu_bot)
        self.assertEqual(len(fake_tg.cards), 1)

    async def test_router_lazy_builds_real_telegram_sender_from_config(self):
        from services.telegram import TelegramSender

        registry = FeishuChannelRegistry(
            {
                "defaults": {"content": "telegram:default", "alert": "telegram:default"},
                "telegram": {
                    "default": {"bot_token": "111:AAA", "chat_id": "-100999"}
                },
            }
        )
        router = NotificationRouter(
            registry=registry,
            telegram_proxy="http://127.0.0.1:7890",
            telegram_api_base="https://tg-proxy.example.com",
            telegram_secret_header_name="X-Proxy-Secret",
            telegram_secret_header_value="token123",
        )
        sender = router._get_telegram_sender()
        self.assertIsInstance(sender, TelegramSender)
        self.assertIsNone(router._feishu_bot)
        await router.close()

    async def test_monitor_qr_dispatch_uses_local_image_path_with_router(self):
        registry = self._build_mixed_registry()
        fake_feishu = _FakeFeishuBot()
        fake_tg = _FakeTelegramSender()
        router = NotificationRouter(
            registry=registry, feishu_bot=fake_feishu, telegram_sender=fake_tg
        )

        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
            qr_path = tf.name
            tf.write(b"png")
        try:
            class _FakeAuth:
                QR_CODE_PATH = Path(qr_path)

                def has_active_qr_login(self):
                    return True

            monitor = MonitorService.__new__(MonitorService)
            monitor.logger = logging.getLogger("tests.test_notifier_and_channels.qr")
            monitor.notifier = router
            monitor.auth = _FakeAuth()

            await monitor._dispatch_qr_login_notification("Cookie 过期")
            self.assertEqual(fake_feishu.uploaded_images, [qr_path])
            self.assertEqual(fake_tg.alerts[0]["local_image_path"], qr_path)
            self.assertIn("Cookie 过期", fake_tg.alerts[0]["content"])
        finally:
            os.unlink(qr_path)

    async def test_qr_local_image_path_dispatches_differently_to_feishu_and_telegram(self):
        registry = self._build_mixed_registry()
        fake_feishu = _FakeFeishuBot()
        fake_tg = _FakeTelegramSender()
        router = NotificationRouter(
            registry=registry, feishu_bot=fake_feishu, telegram_sender=fake_tg
        )

        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
            qr_path = tf.name
            tf.write(b"fake-png-bytes")
        try:
            ok = await router.send_system_notification(
                router.LEVEL_WARNING,
                "B站登录过期，需要扫码",
                "检测到B站登录已失效，需要扫码重新登录。",
                local_image_path=qr_path,
            )
            self.assertTrue(ok)

            self.assertEqual(fake_feishu.uploaded_images, [qr_path])
            self.assertEqual(len(fake_feishu.alerts), 1)
            self.assertEqual(fake_feishu.alerts[0]["channel"], "webhook:alerts")
            self.assertIn("![B站登录二维码](img_fake_qr_key)", fake_feishu.alerts[0]["content"])

            self.assertEqual(len(fake_tg.alerts), 1)
            self.assertEqual(fake_tg.alerts[0]["local_image_path"], qr_path)
            self.assertEqual(fake_tg.alerts[0]["target"].message_thread_id, 77)
            self.assertNotIn("img_fake_qr_key", fake_tg.alerts[0]["content"])
        finally:
            os.unlink(qr_path)

    async def test_fanout_failure_isolation_and_all_fail_returns_false(self):
        registry = self._build_mixed_registry()
        fake_feishu = _FakeFeishuBot(raise_on_card=True)
        fake_tg = _FakeTelegramSender(card_result=True)
        router = NotificationRouter(
            registry=registry, feishu_bot=fake_feishu, telegram_sender=fake_tg
        )

        # Feishu raises, Telegram succeeds -> overall True
        ok = await router.send_card_message("UP", "哔哩哔哩", "hello")
        self.assertTrue(ok)
        self.assertEqual(len(fake_tg.cards), 1)

        # Both fail -> overall False
        fake_tg.card_result = False
        ok2 = await router.send_card_message("UP", "哔哩哔哩", "hello")
        self.assertFalse(ok2)

    async def test_monitor_integration_plan_b1_and_failure_cursor_protection(self):
        registry = self._build_mixed_registry()
        fake_feishu = _FakeFeishuBot()
        fake_tg = _FakeTelegramSender()
        router = NotificationRouter(
            registry=registry, feishu_bot=fake_feishu, telegram_sender=fake_tg
        )

        monitor = MonitorService.__new__(MonitorService)
        monitor.logger = logging.getLogger("tests.test_notifier_and_channels")
        monitor.notifier = router
        monitor.feed_config = {"enable_push_quiet_hours": False}
        monitor._summary_queue = []

        class _FakeSummarizer:
            async def summarize_video(self, video_url):
                return (
                    True,
                    "ok",
                    VideoSummaryResult(
                        video_url=video_url,
                        summary_source="subtitle",
                        summary_markdown="## 关键要点\n- A\n\n## 时间线总结\n- 00:00 B",
                    ),
                )

        class _FakeDocsService:
            async def upsert_video_summary(self, **kwargs):
                return "https://feishu.cn/docx/doc_abc"

            async def to_shareable_url(self, url):
                return "https://tenant.feishu.cn/wiki/wiki_abc"

        async def _no_comments(*args, **kwargs):
            return None

        monitor.summarizer = _FakeSummarizer()
        monitor.feishu_docs_service = _FakeDocsService()
        monitor._fetch_video_comments = _no_comments

        item = {
            "id_str": "201",
            "modules": {
                "module_author": {"pub_ts": int(time.time()), "pub_time": "2026-11-27 12:00:00"},
                "module_dynamic": {
                    "major": {
                        "type": "MAJOR_TYPE_ARCHIVE",
                        "archive": {
                            "title": "视频标题",
                            "bvid": "BV1planB1test",
                            "cover": "//i0.hdslb.com/bfs/archive/cover.jpg",
                        },
                    }
                },
            },
        }
        creator = Creator(
            uid=1001,
            name="测试UP",
            channels=["app:default", "telegram:default#88"],
        )

        sent = await monitor._process_video_dynamic(
            item, ("BV1planB1test", "视频标题"), creator, "https://t.bilibili.com/201"
        )
        self.assertTrue(sent)
        self.assertEqual(len(fake_feishu.cards), 1)
        self.assertEqual(fake_feishu.texts[0]["text"], "https://tenant.feishu.cn/wiki/wiki_abc")
        self.assertEqual(len(fake_tg.cards), 1)
        self.assertEqual(fake_tg.cards[0]["target"].message_thread_id, 88)
        self.assertEqual(
            fake_tg.cards[0]["knowledge_doc_url"],
            "https://tenant.feishu.cn/wiki/wiki_abc",
        )
        self.assertEqual(
            fake_tg.cards[0]["cover_url"],
            "https://i0.hdslb.com/bfs/archive/cover.jpg",
        )
        self.assertIn("关键要点", fake_tg.cards[0]["summary_markdown"])

        # Delivery failure should NOT advance last_seen in _dispatch_creator_items
        class _MemState:
            def __init__(self):
                self.last = "200"
                self.saved = 0

            def get_last_seen(self, uid):
                return self.last

            def set_last_seen(self, uid, val):
                self.last = str(val)

            def save(self):
                self.saved += 1

        monitor.state = _MemState()
        monitor._allow_backfill_on_start = False
        fake_feishu.card_result = False
        fake_tg.card_result = False

        await monitor._dispatch_creator_items(creator, [item])
        self.assertEqual(monitor.state.last, "200")
        self.assertEqual(monitor.state.saved, 0)

    def test_load_creators_supports_channels_list_and_legacy_feishu_channel(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "creators.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(
                    [
                        {"uid": 1, "name": "A", "feishu_channel": "webhook:default"},
                        {"uid": 2, "name": "B", "channel": "telegram:default#12"},
                        {
                            "uid": 3,
                            "name": "C",
                            "channels": ["app:default", "telegram:default#34"],
                        },
                    ],
                    f,
                )
            creators = MonitorService.load_creators_from_file(path)
            self.assertEqual(len(creators), 3)
            self.assertEqual(creators[0].feishu_channel, "webhook:default")
            self.assertEqual(creators[0].channels, ["webhook:default"])
            self.assertEqual(creators[1].feishu_channel, "telegram:default#12")
            self.assertEqual(creators[1].channels, ["telegram:default#12"])
            self.assertEqual(creators[2].feishu_channel, "app:default")
            self.assertEqual(
                creators[2].channels, ["app:default", "telegram:default#34"]
            )


if __name__ == "__main__":
    unittest.main()
