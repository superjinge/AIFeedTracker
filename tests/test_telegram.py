# -*- coding: utf-8 -*-
"""Unit tests for services.telegram."""

from __future__ import annotations

import asyncio
import html
import json
import os
import re
import struct
import tempfile
import unittest
from html.parser import HTMLParser
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import aiohttp

from services.telegram import (
    DEFAULT_BILIBILI_REFERER,
    MAX_CAPTION_LEN,
    MAX_TEXT_LEN,
    TelegramSender,
    TelegramTarget,
    _is_telegram_photo_compatible,
    _plain_utf16_len,
    _probe_image_dimensions,
    _utf16_len,
    extract_markdown_images,
    format_video_summary_html,
    markdown_to_telegram_html,
    split_telegram_html,
)


def _make_png(width: int, height: int) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", len(ihdr)) + b"IHDR" + ihdr + b"\x00\x00\x00\x00"


def _make_jpeg(width: int, height: int, *, sof_marker: int = 0xC0) -> bytes:
    # SOI + APP0 dummy segment + SOF* segment + EOI
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + (b"\x00" * 14)
    sof_payload = struct.pack(">BHHB", 8, height, width, 3) + (b"\x00" * 9)
    sof = bytes([0xFF, sof_marker]) + struct.pack(">H", len(sof_payload) + 2) + sof_payload
    return b"\xff\xd8" + app0 + sof + b"\xff\xd9"


def _make_gif(width: int, height: int) -> bytes:
    return b"GIF89a" + struct.pack("<HH", width, height) + b"\x00\x00\x00"


def _make_webp_vp8x(width: int, height: int) -> bytes:
    payload = b"\x00\x00\x00\x00" + (width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little")
    return b"RIFF" + struct.pack("<I", 4 + 8 + len(payload)) + b"WEBP" + b"VP8X" + struct.pack("<I", len(payload)) + payload


def _make_webp_vp8(width: int, height: int) -> bytes:
    # 3-byte frame tag + 3-byte start code 9d 01 2a + 2-byte width + 2-byte height
    payload = b"\x00\x00\x00\x9d\x01\x2a" + struct.pack("<HH", width, height)
    return b"RIFF" + struct.pack("<I", 4 + 8 + len(payload)) + b"WEBP" + b"VP8 " + struct.pack("<I", len(payload)) + payload


def _make_webp_vp8l(width: int, height: int) -> bytes:
    bits = ((width - 1) & 0x3FFF) | (((height - 1) & 0x3FFF) << 14)
    payload = b"\x2f" + struct.pack("<I", bits)
    return b"RIFF" + struct.pack("<I", 4 + 8 + len(payload)) + b"WEBP" + b"VP8L" + struct.pack("<I", len(payload)) + payload


class _StrictTagBalanceParser(HTMLParser):
    """Verify Telegram HTML chunks have strictly balanced open/close tags."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []
        self.errors: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        self.stack.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if not self.stack or self.stack[-1] != tag:
            self.errors.append(f"Unexpected </{tag}> with stack={self.stack}")
            return
        self.stack.pop()

    def assert_balanced(self) -> None:
        if self.errors or self.stack:
            raise AssertionError(
                f"Unbalanced HTML: errors={self.errors}, unclosed={self.stack}"
            )


def _assert_valid_telegram_html(snippet: str) -> None:
    parser = _StrictTagBalanceParser()
    parser.feed(snippet)
    parser.close()
    parser.assert_balanced()


class _FakeResponse:
    def __init__(
        self,
        status: int = 200,
        json_data: Optional[dict[str, Any]] = None,
        raw_bytes: bytes = b"",
        headers: Optional[dict[str, str]] = None,
    ) -> None:
        self.status = status
        self._json_data = json_data
        self._raw_bytes = raw_bytes
        self.headers = headers or {}

    async def __aenter__(self) -> "_FakeResponse":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def json(self, content_type=None) -> Any:
        if self._json_data is not None:
            return self._json_data
        raise ValueError("no json")

    async def text(self) -> str:
        if self._json_data is not None:
            return json.dumps(self._json_data)
        return self._raw_bytes.decode("utf-8", errors="replace")

    async def read(self) -> bytes:
        return self._raw_bytes


class _FakeSession:
    def __init__(self, post_handler=None, get_handler=None) -> None:
        self.closed = False
        self._post_handler = post_handler
        self._get_handler = get_handler
        self.post_calls: list[dict[str, Any]] = []
        self.get_calls: list[dict[str, Any]] = []

    def post(self, url: str, **kwargs: Any) -> _FakeResponse:
        record = {"url": url, **kwargs}
        # Capture FormData fields into a readable snapshot for assertions
        if isinstance(kwargs.get("data"), aiohttp.FormData):
            fields: dict[str, Any] = {}
            for type_options, headers, value in kwargs["data"]._fields:
                name = type_options.get("name")
                fields[name] = {
                    "value": value,
                    "filename": type_options.get("filename"),
                    "headers": dict(headers),
                }
            record["form_fields"] = fields
        self.post_calls.append(record)
        if self._post_handler:
            return self._post_handler(url, record)
        return _FakeResponse(
            200, {"ok": True, "result": {"message_id": len(self.post_calls)}}
        )

    def get(self, url: str, **kwargs: Any) -> _FakeResponse:
        record = {"url": url, **kwargs}
        self.get_calls.append(record)
        if self._get_handler:
            return self._get_handler(url, record)
        return _FakeResponse(200, raw_bytes=b"\xff\xd8\xff\xe0fakejpg", headers={"Content-Type": "image/jpeg"})

    async def close(self) -> None:
        self.closed = True


class TestPureFormattingFunctions(unittest.TestCase):
    def test_extract_markdown_images_dedup_and_normalize(self) -> None:
        md = (
            "正文开始\n\n"
            "![封面](//i0.hdslb.com/bfs/archive/cover.jpg)\n"
            "![重复](https://i0.hdslb.com/bfs/archive/cover.jpg)\n"
            "![图2](http://example.com/2.png \"desc\")\n\n"
            "正文结束"
        )
        cleaned, urls = extract_markdown_images(md)
        self.assertEqual(
            urls,
            [
                "https://i0.hdslb.com/bfs/archive/cover.jpg",
                "http://example.com/2.png",
            ],
        )
        self.assertNotIn("![", cleaned)
        self.assertIn("正文开始", cleaned)
        self.assertIn("正文结束", cleaned)

    def test_markdown_to_telegram_html_escaping_and_features(self) -> None:
        md = (
            "## 视频重点\n"
            "聊聊 #AI话题# 和 [00:59] 时间点，满足 a < b & c > d，snake_case_name 不斜体。\n"
            "<script>alert('xss')</script>\n\n"
            "- **粗体** 与 *斜体* 以及 ~~删除线~~ 和 `inline_code <1>`\n"
            "  - 二级要点 [点击查看](https://example.com/a?x=1&y=2)\n"
            "> 引用一段话\n"
            "> 第二行引用\n\n"
            "```python\n"
            "if x < 10 and y > 0:\n"
            "    print('ok')\n"
            "```"
        )
        rendered = markdown_to_telegram_html(md)
        _assert_valid_telegram_html(rendered)

        self.assertIn("<b>视频重点</b>", rendered)
        # #话题# and [00:59] preserved verbatim
        self.assertIn("#AI话题#", rendered)
        self.assertIn("[00:59]", rendered)
        self.assertIn("snake_case_name", rendered)
        self.assertNotIn("<i>case</i>", rendered)
        # Raw HTML escaped
        self.assertIn("a &lt; b &amp; c &gt; d", rendered)
        self.assertIn("&lt;script&gt;alert('xss')&lt;/script&gt;", rendered)
        self.assertNotIn("<script>", rendered)
        # Inline formatting & code
        self.assertIn("<b>粗体</b>", rendered)
        self.assertIn("<i>斜体</i>", rendered)
        self.assertIn("<s>删除线</s>", rendered)
        self.assertIn("<code>inline_code &lt;1&gt;</code>", rendered)
        self.assertIn(
            '<a href="https://example.com/a?x=1&amp;y=2">点击查看</a>', rendered
        )
        self.assertIn("• ", rendered)
        self.assertIn("  ◦ ", rendered)
        self.assertIn("<blockquote>引用一段话\n第二行引用</blockquote>", rendered)
        self.assertIn(
            '<pre><code class="language-python">if x &lt; 10 and y &gt; 0:\n    print(\'ok\')</code></pre>',
            rendered,
        )

    def test_markdown_to_telegram_html_protocol_relative_links(self) -> None:
        md = "开播啦！[进入直播间](//live.bilibili.com/21452505) 与 [看专栏](//www.bilibili.com/read/cv123)"
        rendered = markdown_to_telegram_html(md)
        _assert_valid_telegram_html(rendered)
        self.assertIn(
            '<a href="https://live.bilibili.com/21452505">进入直播间</a>', rendered
        )
        self.assertIn(
            '<a href="https://www.bilibili.com/read/cv123">看专栏</a>', rendered
        )
        self.assertNotIn("[进入直播间](", rendered)

    def test_format_video_summary_html_folds_timeline_section(self) -> None:
        summary = (
            "## 关键信息和观点\n"
            "- 核心观点一：**算力效率提升**\n"
            "- 核心观点二：端侧模型成熟\n\n"
            "## 时间线总结\n"
            "- 00:00 - 📌 开场背景：介绍行业趋势\n"
            "  - 细节 A\n"
            "- 05:30 - 📌 技术拆解：核心架构分析\n"
            "  - 细节 B\n"
        )
        rendered = format_video_summary_html(summary)
        _assert_valid_telegram_html(rendered)

        # Key takeaways are outside expandable blockquote
        bq_idx = rendered.index("<blockquote expandable>")
        self.assertIn("<b>关键信息和观点</b>", rendered[:bq_idx])
        self.assertIn("<b>算力效率提升</b>", rendered[:bq_idx])
        # Timeline body is inside expandable blockquote
        self.assertIn("<blockquote expandable>", rendered)
        self.assertIn("00:00 - 📌 开场背景", rendered[bq_idx:])
        self.assertIn("05:30 - 📌 技术拆解", rendered[bq_idx:])
        self.assertIn("</blockquote>", rendered[bq_idx:])

    def test_format_video_summary_html_long_without_timeline_folds_tail(self) -> None:
        paragraphs = [f"第 {i} 段核心论述：" + ("很长的分析内容" * 30) for i in range(1, 9)]
        summary = "\n\n".join(paragraphs)
        self.assertGreater(len(summary), 1200)

        rendered = format_video_summary_html(summary)
        _assert_valid_telegram_html(rendered)
        self.assertIn("<blockquote expandable>", rendered)
        bq_idx = rendered.index("<blockquote expandable>")
        self.assertIn("第 1 段核心论述", rendered[:bq_idx])
        self.assertIn("第 8 段核心论述", rendered[bq_idx:])

    def test_format_video_summary_html_flattens_nested_blockquotes(self) -> None:
        summary = (
            "## 关键观点\n- 要点1\n\n"
            "## 细化时间线\n"
            "- 00:10 开场\n"
            "> 原话摘录\n"
        )
        rendered = format_video_summary_html(summary)
        _assert_valid_telegram_html(rendered)
        self.assertEqual(rendered.count("<blockquote"), 1)
        self.assertIn("▎ 原话摘录", rendered)

    def test_split_telegram_html_preserves_balanced_tags_across_chunks(self) -> None:
        lines = [f"• 0{i}:00 <b>要点 {i}</b>：说明 &amp; 细节 &lt;{i}&gt;" for i in range(1, 25)]
        html_doc = (
            "<b>标题</b>\n\n"
            "<blockquote expandable>" + "\n".join(lines) + "</blockquote>"
        )
        chunks = split_telegram_html(html_doc, max_len=160)
        self.assertGreater(len(chunks), 2)

        for chunk in chunks:
            _assert_valid_telegram_html(chunk)
            self.assertLessEqual(_plain_utf16_len(chunk), 160)

        # Verify expandable blockquote was closed in earlier chunk and reopened in next
        self.assertTrue(any(c.endswith("</blockquote>") for c in chunks[:-1]))
        self.assertTrue(any(c.startswith("<blockquote expandable>") for c in chunks[1:]))

        # Verify no text lost
        combined_plain = "\n".join(
            html.unescape(re.sub(r"<[^>]+>", "", c)) for c in chunks
        )
        for i in range(1, 25):
            self.assertIn(f"要点 {i}", combined_plain)

    def test_split_telegram_html_handles_code_block_split(self) -> None:
        code_body = "\n".join(f"line_{i} = {i} &amp; 1" for i in range(40))
        html_doc = f'<pre><code class="language-python">{code_body}</code></pre>'
        chunks = split_telegram_html(html_doc, max_len=120)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            _assert_valid_telegram_html(chunk)
            self.assertLessEqual(_plain_utf16_len(chunk), 120)
            self.assertTrue(chunk.startswith('<pre><code class="language-python">'))
            self.assertTrue(chunk.endswith("</code></pre>"))


class TestTelegramSender(unittest.IsolatedAsyncioTestCase):
    def _make_target(self, **overrides: Any) -> TelegramTarget:
        defaults = {
            "name": "default",
            "bot_token": "TEST_BOT_TOKEN_PLACEHOLDER",
            "chat_id": "-1001234567890",
            "message_thread_id": 42,
        }
        defaults.update(overrides)
        return TelegramTarget(**defaults)

    def _make_sender(
        self,
        api_session: _FakeSession,
        media_session: Optional[_FakeSession] = None,
        **kwargs: Any,
    ) -> TelegramSender:
        sender = TelegramSender(**kwargs)
        sender._api_session = api_session  # type: ignore[assignment]
        sender._media_session = media_session or _FakeSession()  # type: ignore[assignment]
        # Avoid real rate limit sleeps in unit tests unless specifically tested
        sender.PRIVATE_RATE_LIMIT_INTERVAL = 0.0
        sender.GROUP_RATE_LIMIT_COUNT = 1000
        return sender

    async def test_send_card_message_no_images_with_links_and_kb_button(self) -> None:
        api = _FakeSession()
        sender = self._make_sender(api)
        target = self._make_target()

        ok = await sender.send_card_message(
            target,
            "测试UP主",
            "发布了一条动态 #日常# [00:12]",
            addition_title="新动态通知",
            links=[
                ("📺 原视频", "https://www.bilibili.com/video/BV1test"),
                ("📄 原动态", "https://t.bilibili.com/12345"),
            ],
            knowledge_doc_url="https://feishu.cn/wiki/doc123",
        )
        self.assertTrue(ok)
        self.assertEqual(len(api.post_calls), 1)
        call = api.post_calls[0]
        self.assertTrue(call["url"].endswith("/botTEST_BOT_TOKEN_PLACEHOLDER/sendMessage"))
        payload = call["json"]
        self.assertEqual(payload["chat_id"], "-1001234567890")
        self.assertEqual(payload["message_thread_id"], 42)
        self.assertEqual(payload["parse_mode"], "HTML")
        self.assertIn("新动态通知", payload["text"])
        self.assertIn("#日常#", payload["text"])
        _assert_valid_telegram_html(payload["text"])

        # Keyboard: 2 buttons on first row, 1 KB button on second row
        kb = payload["reply_markup"]["inline_keyboard"]
        self.assertEqual(len(kb), 2)
        self.assertEqual(len(kb[0]), 2)
        self.assertEqual(kb[1][0]["text"], "📖 飞书知识库")
        self.assertEqual(kb[1][0]["url"], "https://feishu.cn/wiki/doc123")

    async def test_send_card_message_single_photo_short_caption(self) -> None:
        api = _FakeSession()
        media = _FakeSession()
        sender = self._make_sender(api, media)
        target = self._make_target()

        ok = await sender.send_card_message(
            target,
            "短动态博主",
            "一条带封面的短动态",
            cover_url="https://i0.hdslb.com/bfs/archive/short.jpg",
            links=[("📺 原视频", "https://www.bilibili.com/video/BV1short")],
        )
        self.assertTrue(ok)
        # Downloaded with Bilibili Referer & desktop User-Agent (no proxy)
        self.assertEqual(len(media.get_calls), 1)
        self.assertEqual(
            media.get_calls[0]["headers"]["Referer"], DEFAULT_BILIBILI_REFERER
        )
        self.assertIn("Mozilla/5.0", media.get_calls[0]["headers"]["User-Agent"])

        # Single sendPhoto call with caption + reply_markup
        self.assertEqual(len(api.post_calls), 1)
        call = api.post_calls[0]
        self.assertTrue(call["url"].endswith("/sendPhoto"))
        fields = call["form_fields"]
        self.assertEqual(fields["parse_mode"]["value"], "HTML")
        self.assertEqual(fields["message_thread_id"]["value"], "42")
        self.assertIn("一条带封面的短动态", fields["caption"]["value"])
        self.assertIn("photo", fields)
        self.assertIn("reply_markup", fields)

    async def test_send_card_message_single_photo_long_video_summary_with_kb(self) -> None:
        api = _FakeSession()
        media = _FakeSession()
        sender = self._make_sender(api, media)
        target = self._make_target()

        long_timeline = "\n".join(
            f"- 0{i}:00 - 📌 章节 {i}：" + ("详细内容展开说明" * 20) for i in range(1, 10)
        )
        summary_md = (
            "## 关键信息和观点\n"
            "- 核心观点 A：非常重要\n"
            "- 核心观点 B：值得关注\n\n"
            "## 时间线总结\n" + long_timeline
        )
        ok = await sender.send_card_message(
            target,
            "深度科技UP",
            "标题：超长视频解析",
            addition_title="视频 AI 总结",
            cover_url="https://i0.hdslb.com/bfs/archive/long.jpg",
            summary_markdown=summary_md,
            links=[
                ("📺 原视频", "https://www.bilibili.com/video/BV1long"),
                ("📖 重复链接", "https://feishu.cn/wiki/longdoc"),
            ],
            knowledge_doc_url="https://feishu.cn/wiki/longdoc",
        )
        self.assertTrue(ok)
        self.assertGreaterEqual(len(api.post_calls), 2)

        # First message: sendPhoto with concise caption <= 980 and buttons (URL deduplicated)
        first = api.post_calls[0]
        self.assertTrue(first["url"].endswith("/sendPhoto"))
        caption = first["form_fields"]["caption"]["value"]
        self.assertLessEqual(_plain_utf16_len(caption), MAX_CAPTION_LEN)
        self.assertIn("标题：超长视频解析", caption)
        first_kb = json.loads(first["form_fields"]["reply_markup"]["value"])[
            "inline_keyboard"
        ]
        # Duplicate URL between links and knowledge_doc_url deduplicated to 2 buttons total
        self.assertEqual(len(first_kb), 1)
        self.assertEqual(len(first_kb[0]), 2)
        self.assertEqual(first_kb[0][1]["url"], "https://feishu.cn/wiki/longdoc")

        # Follow-up message(s): sendMessage replying to photo with expandable timeline & buttons on last chunk,
        # and WITHOUT repeating the metadata already placed in the photo caption.
        follow = api.post_calls[1]
        self.assertTrue(follow["url"].endswith("/sendMessage"))
        self.assertEqual(follow["json"]["reply_parameters"]["message_id"], 1)
        self.assertNotIn("标题：超长视频解析", follow["json"]["text"])
        self.assertIn("核心观点 A", follow["json"]["text"])
        self.assertIn("<blockquote expandable>", follow["json"]["text"])
        _assert_valid_telegram_html(follow["json"]["text"])
        last_kb = api.post_calls[-1]["json"]["reply_markup"]["inline_keyboard"]
        self.assertEqual(last_kb[0][1]["url"], "https://feishu.cn/wiki/longdoc")

    async def test_entity_parse_fallback_truncates_by_utf16_units(self) -> None:
        # Each 🚀 is 2 UTF-16 code units; 2500 emojis = 5000 UTF-16 units (> 4096)
        # and 600 emojis = 1200 UTF-16 units (> 980).
        def _handler(url: str, rec: dict[str, Any]) -> _FakeResponse:
            if url.endswith("/sendMessage") and rec["json"].get("parse_mode") == "HTML":
                return _FakeResponse(
                    400,
                    {
                        "ok": False,
                        "error_code": 400,
                        "description": "Bad Request: can't parse entities",
                    },
                )
            if url.endswith("/sendPhoto") and "parse_mode" in rec.get("form_fields", {}):
                return _FakeResponse(
                    400,
                    {
                        "ok": False,
                        "error_code": 400,
                        "description": "Bad Request: can't parse entities",
                    },
                )
            return _FakeResponse(200, {"ok": True, "result": {"message_id": 55}})

        api = _FakeSession(post_handler=_handler)
        sender = self._make_sender(api)
        target = self._make_target()

        ok_msg, _ = await sender._send_html_message(target, "<b>" + ("🚀" * 2500) + "</b>")
        self.assertTrue(ok_msg)
        fallback_text = api.post_calls[1]["json"]["text"]
        self.assertNotIn("parse_mode", api.post_calls[1]["json"])
        self.assertLessEqual(_utf16_len(fallback_text), MAX_TEXT_LEN)

        ok_photo, _ = await sender._send_photo_bytes(
            target,
            b"\xff\xd8\xff\xe0jpg",
            "a.jpg",
            "image/jpeg",
            caption_html="<b>" + ("🚀" * 600) + "</b>",
        )
        self.assertTrue(ok_photo)
        fallback_caption = api.post_calls[3]["form_fields"]["caption"]["value"]
        self.assertNotIn("parse_mode", api.post_calls[3]["form_fields"])
        self.assertLessEqual(_utf16_len(fallback_caption), MAX_CAPTION_LEN)

    async def test_format_video_summary_html_implicit_timestamp_block(self) -> None:
        summary = (
            "这是一段视频的核心概述。\n\n"
            "- [00:00] 开场介绍\n"
            "- [02:15] 架构演进\n"
            "- [06:40] 性能压测\n"
            "- [12:00] 总结展望\n"
        )
        rendered = format_video_summary_html(summary)
        _assert_valid_telegram_html(rendered)
        self.assertIn("<blockquote expandable>", rendered)
        bq_idx = rendered.index("<blockquote expandable>")
        self.assertIn("核心概述", rendered[:bq_idx])
        self.assertIn("[00:00]", rendered[bq_idx:])

    async def test_transient_5xx_retry_succeeds(self) -> None:
        attempts = {"n": 0}

        def _handler(url: str, rec: dict[str, Any]) -> _FakeResponse:
            attempts["n"] += 1
            if attempts["n"] == 1:
                return _FakeResponse(502, {"ok": False, "description": "Bad Gateway"})
            return _FakeResponse(200, {"ok": True, "result": {"message_id": 7}})

        api = _FakeSession(post_handler=_handler)
        sender = self._make_sender(api)
        target = self._make_target()

        sleep_mock = AsyncMock()
        with patch("services.telegram.asyncio.sleep", sleep_mock):
            ok = await sender.send_text(target, "5xx重试测试")

        self.assertTrue(ok)
        self.assertEqual(attempts["n"], 2)
        self.assertEqual(sleep_mock.await_count, 1)

    async def test_group_rate_limiter_enforces_window(self) -> None:
        api = _FakeSession()
        sender = TelegramSender()
        sender._api_session = api  # type: ignore[assignment]
        sender.GROUP_RATE_LIMIT_COUNT = 2
        sender.GROUP_RATE_LIMIT_WINDOW = 60.0
        target = self._make_target(chat_id="-100999")

        clock = {"t": 100.0}

        def _fake_monotonic() -> float:
            return clock["t"]

        async def _fake_sleep(sec: float) -> None:
            clock["t"] += sec

        sleep_mock = AsyncMock(side_effect=_fake_sleep)
        with (
            patch("services.telegram.time.monotonic", side_effect=_fake_monotonic),
            patch("services.telegram.asyncio.sleep", sleep_mock),
        ):
            self.assertTrue(await sender.send_text(target, "m1"))
            self.assertTrue(await sender.send_text(target, "m2"))
            self.assertEqual(sleep_mock.await_count, 0)
            self.assertTrue(await sender.send_text(target, "m3"))
            self.assertEqual(sleep_mock.await_count, 1)

    def test_probe_image_dimensions_and_compatibility(self) -> None:
        # Normal images
        self.assertEqual(_probe_image_dimensions(_make_jpeg(1320, 2848)), (1320, 2848))
        self.assertEqual(
            _probe_image_dimensions(_make_jpeg(1920, 1080, sof_marker=0xC2)),
            (1920, 1080),
        )
        self.assertEqual(_probe_image_dimensions(_make_png(800, 600)), (800, 600))
        self.assertEqual(_probe_image_dimensions(_make_gif(320, 240)), (320, 240))
        self.assertEqual(
            _probe_image_dimensions(_make_webp_vp8x(1320, 14250)), (1320, 14250)
        )
        self.assertEqual(_probe_image_dimensions(_make_webp_vp8(640, 480)), (640, 480))
        self.assertEqual(_probe_image_dimensions(_make_webp_vp8l(512, 512)), (512, 512))

        # Telegram sendPhoto compatibility checks
        self.assertTrue(_is_telegram_photo_compatible(_make_jpeg(1320, 2848)))
        # w + h = 15570 > 10000 -> incompatible
        self.assertFalse(_is_telegram_photo_compatible(_make_jpeg(1320, 14250)))
        self.assertFalse(_is_telegram_photo_compatible(_make_png(1320, 14250)))
        self.assertFalse(_is_telegram_photo_compatible(_make_webp_vp8x(1320, 14250)))
        # Aspect ratio 2100 / 100 = 21 > 20 -> incompatible
        self.assertFalse(_is_telegram_photo_compatible(_make_png(100, 2100)))
        # Unknown header -> optimistic True
        self.assertTrue(_is_telegram_photo_compatible(b"unknown-binary-bytes-123456"))

    async def test_single_tall_image_goes_directly_to_send_document(self) -> None:
        api = _FakeSession()
        tall_jpg = _make_jpeg(1320, 14250)
        media = _FakeSession(
            get_handler=lambda url, rec: _FakeResponse(
                200, raw_bytes=tall_jpg, headers={"Content-Type": "image/jpeg"}
            )
        )
        sender = self._make_sender(api, media)
        target = self._make_target()

        ok = await sender.send_card_message(
            target,
            "长图博主",
            "超长复盘截图",
            cover_url="https://i0.hdslb.com/bfs/new_dyn/tall.jpg",
            links=[("📄 原动态", "https://t.bilibili.com/1275329983848382488")],
        )
        self.assertTrue(ok)
        self.assertEqual(len(api.post_calls), 1)
        call = api.post_calls[0]
        self.assertTrue(call["url"].endswith("/sendDocument"))
        self.assertIn("document", call["form_fields"])
        self.assertIn("超长复盘截图", call["form_fields"]["caption"]["value"])
        self.assertIn("reply_markup", call["form_fields"])

    async def test_single_photo_runtime_invalid_dimensions_falls_back_to_document(self) -> None:
        def _post_handler(url: str, rec: dict[str, Any]) -> _FakeResponse:
            if url.endswith("/sendPhoto"):
                return _FakeResponse(
                    400,
                    {
                        "ok": False,
                        "error_code": 400,
                        "description": "Bad Request: PHOTO_INVALID_DIMENSIONS",
                    },
                )
            return _FakeResponse(200, {"ok": True, "result": {"message_id": 77}})

        api = _FakeSession(post_handler=_post_handler)
        # Unprobed bytes -> optimistic sendPhoto -> runtime 400 -> auto sendDocument
        media = _FakeSession(
            get_handler=lambda url, rec: _FakeResponse(
                200, raw_bytes=b"opaque-image-bytes", headers={"Content-Type": "image/jpeg"}
            )
        )
        sender = self._make_sender(api, media)
        target = self._make_target()

        ok = await sender.send_card_message(
            target,
            "博主B",
            "运行时降级测试",
            cover_url="https://i0.hdslb.com/bfs/new_dyn/opaque.jpg",
        )
        self.assertTrue(ok)
        self.assertEqual(len(api.post_calls), 2)
        self.assertTrue(api.post_calls[0]["url"].endswith("/sendPhoto"))
        self.assertTrue(api.post_calls[1]["url"].endswith("/sendDocument"))
        self.assertEqual(
            api.post_calls[1]["form_fields"]["document"]["value"], b"opaque-image-bytes"
        )

    async def test_mixed_normal_and_tall_images_dispatches_photo_plus_document(self) -> None:
        """Simulate did=1275329983848382488: 1320x2848 (normal) + 1320x14250 (tall)."""
        api = _FakeSession()
        normal_jpg = _make_jpeg(1320, 2848)
        tall_jpg = _make_jpeg(1320, 14250)

        def _get_handler(url: str, rec: dict[str, Any]) -> _FakeResponse:
            if "tall" in url:
                return _FakeResponse(
                    200, raw_bytes=tall_jpg, headers={"Content-Type": "image/jpeg"}
                )
            return _FakeResponse(
                200, raw_bytes=normal_jpg, headers={"Content-Type": "image/jpeg"}
            )

        media = _FakeSession(get_handler=_get_handler)
        sender = self._make_sender(api, media)
        target = self._make_target()

        ok = await sender.send_card_message(
            target,
            "财经UP",
            "盘后复盘长图动态",
            addition_title="新动态",
            image_urls=[
                "https://i0.hdslb.com/bfs/new_dyn/normal.jpg",
                "https://i0.hdslb.com/bfs/new_dyn/tall.jpg",
            ],
            links=[("📄 原动态", "https://t.bilibili.com/1275329983848382488")],
        )
        self.assertTrue(ok)
        # 1) normal photo via sendPhoto (with header caption), 2) tall image via sendDocument (replying to photo),
        # 3) body text + keyboard via sendMessage (replying to photo).
        self.assertEqual(len(api.post_calls), 3)
        self.assertTrue(api.post_calls[0]["url"].endswith("/sendPhoto"))
        self.assertIn("新动态", api.post_calls[0]["form_fields"]["caption"]["value"])

        self.assertTrue(api.post_calls[1]["url"].endswith("/sendDocument"))
        self.assertEqual(
            json.loads(api.post_calls[1]["form_fields"]["reply_parameters"]["value"])["message_id"],
            1,
        )
        self.assertEqual(api.post_calls[1]["form_fields"]["document"]["value"], tall_jpg)

        self.assertTrue(api.post_calls[2]["url"].endswith("/sendMessage"))
        self.assertEqual(api.post_calls[2]["json"]["reply_parameters"]["message_id"], 1)
        self.assertIn("盘后复盘长图动态", api.post_calls[2]["json"]["text"])
        self.assertIn("reply_markup", api.post_calls[2]["json"])

    async def test_media_group_failure_degrades_per_image_without_losing_photos(self) -> None:
        def _post_handler(url: str, rec: dict[str, Any]) -> _FakeResponse:
            if url.endswith("/sendMediaGroup"):
                return _FakeResponse(
                    400,
                    {
                        "ok": False,
                        "error_code": 400,
                        "description": 'Bad Request: failed to send message #2 with the error message "PHOTO_INVALID_DIMENSIONS"',
                    },
                )
            if url.endswith("/sendPhoto") and rec["form_fields"]["photo"]["value"] == b"opaque-bad":
                return _FakeResponse(
                    400,
                    {
                        "ok": False,
                        "error_code": 400,
                        "description": "Bad Request: PHOTO_INVALID_DIMENSIONS",
                    },
                )
            return _FakeResponse(
                200, {"ok": True, "result": {"message_id": len(api.post_calls)}}
            )

        api = _FakeSession(post_handler=_post_handler)

        def _get_handler(url: str, rec: dict[str, Any]) -> _FakeResponse:
            payload = b"opaque-bad" if "img2" in url else b"opaque-good"
            return _FakeResponse(200, raw_bytes=payload, headers={"Content-Type": "image/jpeg"})

        media = _FakeSession(get_handler=_get_handler)
        sender = self._make_sender(api, media)
        target = self._make_target()

        ok = await sender.send_card_message(
            target,
            "多图博主",
            "两张图相册降级测试",
            addition_title="图集动态",
            image_urls=[
                "https://i0.hdslb.com/img1.jpg",
                "https://i0.hdslb.com/img2.jpg",
            ],
            links=[("📄 原动态", "https://t.bilibili.com/555")],
        )
        self.assertTrue(ok)
        # Sequence:
        # 1: sendMediaGroup (400)
        # 2: sendPhoto img1 (200, msg_id=2, carries header caption)
        # 3: sendPhoto img2 (400 PHOTO_INVALID_DIMENSIONS)
        # 4: sendDocument img2 (200, replies to msg_id=2)
        # 5: sendMessage body + buttons (200, replies to msg_id=2)
        endpoints = [c["url"].rsplit("/", 1)[-1] for c in api.post_calls]
        self.assertEqual(
            endpoints,
            ["sendMediaGroup", "sendPhoto", "sendPhoto", "sendDocument", "sendMessage"],
        )
        self.assertIn("图集动态", api.post_calls[1]["form_fields"]["caption"]["value"])
        self.assertEqual(
            json.loads(api.post_calls[3]["form_fields"]["reply_parameters"]["value"])["message_id"],
            2,
        )
        self.assertEqual(api.post_calls[4]["json"]["reply_parameters"]["message_id"], 2)
        self.assertIn("两张图相册降级测试", api.post_calls[4]["json"]["text"])
        self.assertIn("reply_markup", api.post_calls[4]["json"])

    async def test_send_card_message_multi_images_media_group(self) -> None:
        api = _FakeSession(
            post_handler=lambda url, rec: _FakeResponse(
                200,
                {
                    "ok": True,
                    "result": [{"message_id": 101}, {"message_id": 102}]
                    if url.endswith("/sendMediaGroup")
                    else {"message_id": 103},
                },
            )
        )
        media = _FakeSession()
        sender = self._make_sender(api, media)
        target = self._make_target()

        ok = await sender.send_card_message(
            target,
            "画师UP",
            "九宫格图集\n![图1](https://i0.hdslb.com/1.jpg)\n![图2](https://i0.hdslb.com/2.jpg)",
            image_urls=["https://i0.hdslb.com/3.jpg"],
            links=[("📄 原动态", "https://t.bilibili.com/999")],
        )
        self.assertTrue(ok)
        self.assertEqual(len(media.get_calls), 3)
        self.assertEqual(len(api.post_calls), 2)
        self.assertTrue(api.post_calls[0]["url"].endswith("/sendMediaGroup"))
        media_spec = json.loads(api.post_calls[0]["form_fields"]["media"]["value"])
        self.assertEqual(len(media_spec), 3)

        self.assertTrue(api.post_calls[1]["url"].endswith("/sendMessage"))
        self.assertEqual(
            api.post_calls[1]["json"]["reply_parameters"]["message_id"], 101
        )
        self.assertIn("reply_markup", api.post_calls[1]["json"])

    async def test_image_download_failure_degrades_to_text(self) -> None:
        api = _FakeSession()
        media = _FakeSession(get_handler=lambda url, rec: _FakeResponse(403))
        sender = self._make_sender(api, media)
        target = self._make_target()

        ok = await sender.send_card_message(
            target,
            "博主A",
            "图片403时不能丢消息",
            cover_url="https://i0.hdslb.com/forbidden.jpg",
        )
        self.assertTrue(ok)
        self.assertEqual(len(api.post_calls), 1)
        self.assertTrue(api.post_calls[0]["url"].endswith("/sendMessage"))
        self.assertIn("图片403时不能丢消息", api.post_calls[0]["json"]["text"])

    async def test_send_system_notification_with_local_qr_image(self) -> None:
        api = _FakeSession()
        sender = self._make_sender(api)
        target = self._make_target(name="alert")

        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
            tmp.write(b"\x89PNG\r\n\x1a\nfakeqrdata")
            qr_path = tmp.name

        try:
            ok = await sender.send_system_notification(
                target,
                "B站登录过期，需要扫码",
                "请使用 B 站 App 扫描下方二维码登录。",
                local_image_path=qr_path,
            )
            self.assertTrue(ok)
            self.assertEqual(len(api.post_calls), 1)
            call = api.post_calls[0]
            self.assertTrue(call["url"].endswith("/sendPhoto"))
            self.assertIn("B站登录过期", call["form_fields"]["caption"]["value"])
            self.assertEqual(
                call["form_fields"]["photo"]["value"], b"\x89PNG\r\n\x1a\nfakeqrdata"
            )
        finally:
            os.unlink(qr_path)

    async def test_send_system_notification_local_image_long_content_splits_reply(self) -> None:
        api = _FakeSession()
        sender = self._make_sender(api)
        target = self._make_target(name="alert")

        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
            tmp.write(b"\x89PNG\r\n\x1a\nfakeqrdata")
            qr_path = tmp.name

        try:
            long_desc = "详细日志说明：" + ("超长错误上下文" * 200)
            ok = await sender.send_system_notification(
                target, "系统告警", long_desc, local_image_path=qr_path
            )
            self.assertTrue(ok)
            self.assertEqual(len(api.post_calls), 2)
            self.assertTrue(api.post_calls[0]["url"].endswith("/sendPhoto"))
            self.assertTrue(api.post_calls[1]["url"].endswith("/sendMessage"))
            self.assertEqual(
                api.post_calls[1]["json"]["reply_parameters"]["message_id"], 1
            )
        finally:
            os.unlink(qr_path)

    async def test_retry_on_429_respects_retry_after(self) -> None:
        attempts = {"n": 0}

        def _handler(url: str, rec: dict[str, Any]) -> _FakeResponse:
            attempts["n"] += 1
            if attempts["n"] <= 2:
                return _FakeResponse(
                    429,
                    {
                        "ok": False,
                        "error_code": 429,
                        "description": "Too Many Requests: retry after 2",
                        "parameters": {"retry_after": 2},
                    },
                )
            return _FakeResponse(200, {"ok": True, "result": {"message_id": 88}})

        api = _FakeSession(post_handler=_handler)
        sender = self._make_sender(api)
        target = self._make_target()

        sleep_mock = AsyncMock()
        with patch("services.telegram.asyncio.sleep", sleep_mock):
            ok = await sender.send_text(target, "限流重试测试")

        self.assertTrue(ok)
        self.assertEqual(attempts["n"], 3)
        self.assertEqual(sleep_mock.await_count, 2)
        # retry_after (2) + 0.5 buffer = 2.5
        sleep_mock.assert_any_await(2.5)

    async def test_custom_api_base_proxy_and_secret_header(self) -> None:
        api = _FakeSession()
        sender = self._make_sender(
            api,
            default_proxy="http://127.0.0.1:7890",
            default_api_base="https://tg-proxy.example.com/",
            default_secret_header_name="X-Proxy-Secret",
            default_secret_header_value="my-secret-value",
        )
        target = self._make_target(message_thread_id=None)

        ok = await sender.send_text(target, "自定义反代与代理测试")
        self.assertTrue(ok)
        call = api.post_calls[0]
        self.assertEqual(
            call["url"],
            "https://tg-proxy.example.com/botTEST_BOT_TOKEN_PLACEHOLDER/sendMessage",
        )
        self.assertEqual(call["proxy"], "http://127.0.0.1:7890")
        self.assertEqual(call["headers"], {"X-Proxy-Secret": "my-secret-value"})
        self.assertNotIn("message_thread_id", call["json"])

    async def test_socks5_proxy_without_aiohttp_socks_returns_false_gracefully(self) -> None:
        api = _FakeSession()
        sender = self._make_sender(api, default_proxy="socks5://127.0.0.1:1080")
        target = self._make_target()

        with patch.dict("sys.modules", {"aiohttp_socks": None}):
            ok = await sender.send_text(target, "SOCKS5 缺失依赖降级测试")

        self.assertFalse(ok)
        self.assertEqual(len(api.post_calls), 0)

    async def test_client_sessions_disable_trust_env(self) -> None:
        sender = TelegramSender()
        try:
            api_sess = sender._get_api_session()
            media_sess = sender._get_media_session()
            self.assertFalse(api_sess.trust_env)
            self.assertFalse(media_sess.trust_env)
        finally:
            await sender.close()


if __name__ == "__main__":
    unittest.main()
