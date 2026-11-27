# -*- coding: utf-8 -*-
"""Telegram Bot API sender for AIFeedTracker.

Design goals:
- Built directly on existing ``aiohttp`` with zero heavy framework dependencies.
- Uses ``parse_mode="HTML"`` exclusively (never ``MarkdownV2``) with strict escaping.
- Formats Bilibili video AI summaries with direct key takeaways + collapsible
  ``<blockquote expandable>`` timelines and inline action buttons.
- Downloads Bilibili/external images via a separate direct session (never using
  ``TELEGRAM_PROXY``) with Referer + desktop User-Agent, uploading via multipart.
- Per-chat async rate limiting, HTTP 429 ``retry_after`` backoff, custom reverse
  proxy ``api_base`` + secret header, and optional HTTP/SOCKS proxy support.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import mimetypes
import os
import re
import struct
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Optional
from urllib.parse import urlparse

import aiohttp

DEFAULT_TELEGRAM_API_BASE = "https://api.telegram.org"
DEFAULT_MEDIA_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
DEFAULT_BILIBILI_REFERER = "https://www.bilibili.com/"

MAX_TEXT_LEN = 4096
SAFE_TEXT_LEN = 4000
MAX_CAPTION_LEN = 980
MAX_PHOTO_BYTES = 10 * 1024 * 1024  # 10 MB Telegram multipart sendPhoto limit
MAX_DOCUMENT_BYTES = 50 * 1024 * 1024  # 50 MB Telegram multipart sendDocument limit
MAX_PHOTO_DIMENSION_SUM = 10000
MAX_PHOTO_ASPECT_RATIO = 20.0
MAX_MEDIA_GROUP_SIZE = 10

_PHOTO_FALLBACK_ERRORS = (
    "photo_invalid_dimensions",
    "image_process_failed",
    "photo_ext_invalid",
    "photo_save_file_invalid",
    "webp_media_empty",
)
_JPEG_SOF_MARKERS = frozenset(
    (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF)
)

_MD_IMAGE_RE = re.compile(
    r'!\[([^\]]*)\]\(\s*((?:https?:)?//[^\s)"\']+)(?:\s+["\'][^"\']*["\'])?\s*\)'
)
_MD_LINK_RE = re.compile(
    r'\[([^\]]+)\]\(\s*((?:https?://|//|tg://|mailto:)[^\s)]+)\s*\)'
)
_FENCE_START_RE = re.compile(r"^\s*```([A-Za-z0-9_+-]*)\s*$")
_FENCE_END_RE = re.compile(r"^\s*```\s*$")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_HR_RE = re.compile(r"^\s*(?:---+|\*\*\*+|___+)\s*$")
_UL_RE = re.compile(r"^(\s*)[-*+]\s+(.+)$")
_OL_RE = re.compile(r"^(\s*)(\d+)\.\s+(.+)$")
_BLOCKQUOTE_LINE_RE = re.compile(r"^\s*>\s?(.*)$")

_TIMELINE_KEYWORDS = (
    "细化时间线",
    "时间线总结",
    "时间线",
    "时间轴",
    "分段总结",
    "timeline",
    "timestamps",
)
_TIMESTAMP_LINE_RE = re.compile(
    r"^\s*(?:[-*+•]\s*)?(?:\[\d{1,2}:\d{2}(?::\d{2})?\]|\d{1,2}:\d{2}(?::\d{2})?\s*[-–—:：])"
)

_HTML_TOKEN_RE = re.compile(
    r"(?P<close></(?P<close_name>[a-zA-Z0-9-]+)\s*>)"
    r"|(?P<open><(?P<open_name>[a-zA-Z0-9-]+)(?:\s+[^>]*)?>)"
    r"|(?P<entity>&(?:#\d+|#x[0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]+);)"
)
_HTML_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_INNER_BLOCKQUOTE_RE = re.compile(
    r"<blockquote(?:\s+expandable)?>(.*?)</blockquote>", re.DOTALL
)


@dataclass(frozen=True)
class TelegramTarget:
    name: str
    bot_token: str
    chat_id: str
    message_thread_id: Optional[int] = None
    proxy: Optional[str] = None
    api_base: Optional[str] = None
    disable_notification: bool = False
    secret_header_name: Optional[str] = None
    secret_header_value: Optional[str] = None


def _normalize_image_url(url: str) -> Optional[str]:
    u = (url or "").strip()
    if not u:
        return None
    if u.startswith("//"):
        u = f"https:{u}"
    parsed = urlparse(u)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return u


def _utf16_len(text: str) -> int:
    if not text:
        return 0
    return len(text.encode("utf-16-le")) // 2


def _truncate_utf16(text: str, max_units: int) -> str:
    """Truncate plain text so its UTF-16 code unit length is <= ``max_units``."""
    if not text or max_units <= 0:
        return ""
    if _utf16_len(text) <= max_units:
        return text
    out: list[str] = []
    used = 0
    for ch in text:
        ch_len = _utf16_len(ch)
        if used + ch_len > max_units:
            break
        out.append(ch)
        used += ch_len
    return "".join(out)


def _plain_utf16_len(html_text: str) -> int:
    if not html_text:
        return 0
    stripped = _HTML_TAG_STRIP_RE.sub("", html_text)
    unescaped = html.unescape(stripped)
    return _utf16_len(unescaped)


def extract_markdown_images(text: str) -> tuple[str, list[str]]:
    """Extract ``![alt](url)`` HTTP(S) images from Markdown text.

    Returns ``(cleaned_text, deduplicated_image_urls)``.
    """
    if not text:
        return "", []

    urls: list[str] = []
    seen: set[str] = set()

    def _replace(match: re.Match[str]) -> str:
        raw_url = match.group(2)
        normalized = _normalize_image_url(raw_url)
        if normalized and normalized not in seen:
            seen.add(normalized)
            urls.append(normalized)
        return ""

    cleaned = _MD_IMAGE_RE.sub(_replace, text)
    # Clean up blank lines left behind by standalone image lines
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, urls


def _inline_markdown_to_html(text: str) -> str:
    """Convert inline Markdown constructs to safe Telegram HTML."""
    if not text:
        return ""

    placeholders: list[str] = []

    def _stash(rendered: str) -> str:
        idx = len(placeholders)
        placeholders.append(rendered)
        return f"\x00TGPH{idx}\x00"

    # 1. Protect inline code spans first (double or single backticks)
    def _code_repl(match: re.Match[str]) -> str:
        code = match.group(2)
        return _stash(f"<code>{html.escape(code, quote=False)}</code>")

    work = re.sub(r"(`+)([^`\n]+?)\1", _code_repl, text)

    # 2. Protect inline Markdown images (when markdown_to_telegram_html is called directly)
    def _img_repl(match: re.Match[str]) -> str:
        alt = (match.group(1) or "").strip() or "图片"
        url = _normalize_image_url(match.group(2))
        if not url:
            return html.escape(match.group(0), quote=False)
        safe_url = html.escape(url, quote=True)
        safe_alt = html.escape(alt, quote=False)
        return _stash(f'<a href="{safe_url}">🖼 {safe_alt}</a>')

    work = _MD_IMAGE_RE.sub(_img_repl, work)

    # 3. Protect Markdown links [label](url)
    def _link_repl(match: re.Match[str]) -> str:
        label = match.group(1)
        url = match.group(2).strip()
        if url.startswith("//"):
            url = f"https:{url}"
        safe_url = html.escape(url, quote=True)
        # Render basic emphasis inside link label safely
        safe_label = html.escape(label, quote=False)
        safe_label = re.sub(
            r"\*\*(?=\S)(.+?)(?<=\S)\*\*", r"<b>\1</b>", safe_label
        )
        return _stash(f'<a href="{safe_url}">{safe_label}</a>')

    work = _MD_LINK_RE.sub(_link_repl, work)

    # 4. Escape all remaining raw HTML characters (&, <, >)
    work = html.escape(work, quote=False)

    # 5. Inline emphasis (order matters: bold before italic)
    work = re.sub(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", r"<b>\1</b>", work)
    work = re.sub(
        r"(?<!\w)__(?=\S)(.+?)(?<=\S)__(?!\w)", r"<b>\1</b>", work
    )
    work = re.sub(r"~~(?=\S)(.+?)(?<=\S)~~", r"<s>\1</s>", work)
    work = re.sub(
        r"(?<!\*)\*(?!\s)([^*\n]+?)(?<!\s)\*(?!\*)", r"<i>\1</i>", work
    )
    work = re.sub(
        r"(?<!\w)_(?!\s)([^_\n]+?)(?<!\s)_(?!\w)", r"<i>\1</i>", work
    )

    # 6. Restore stashed HTML fragments
    for idx, rendered in enumerate(placeholders):
        work = work.replace(f"\x00TGPH{idx}\x00", rendered)

    return work


def markdown_to_telegram_html(text: str) -> str:
    """Convert Markdown text into valid Telegram Bot API HTML.

    Telegram HTML does not support ``<h1>``-``<h6>``, ``<ul>``/``<li>``,
    ``<p>``, ``<br>``, or ``<table>``; these are rendered using supported
    tags (``<b>``, ``<i>``, ``<s>``, ``<code>``, ``<pre>``, ``<a>``,
    ``<blockquote>``) and plain Unicode bullets/newlines.
    """
    if not text:
        return ""

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    out: list[str] = []
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]

        # Fenced code block
        fence_match = _FENCE_START_RE.match(line)
        if fence_match:
            lang = fence_match.group(1).strip()
            code_lines: list[str] = []
            i += 1
            while i < n and not _FENCE_END_RE.match(lines[i]):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1  # consume closing fence
            escaped_code = html.escape("\n".join(code_lines), quote=False)
            if lang:
                safe_lang = html.escape(lang, quote=True)
                out.append(
                    f'<pre><code class="language-{safe_lang}">{escaped_code}</code></pre>'
                )
            else:
                out.append(f"<pre><code>{escaped_code}</code></pre>")
            continue

        # Blockquote block (consecutive '>' lines)
        bq_match = _BLOCKQUOTE_LINE_RE.match(line)
        if bq_match:
            bq_lines: list[str] = []
            while i < n:
                m = _BLOCKQUOTE_LINE_RE.match(lines[i])
                if not m:
                    break
                bq_lines.append(_inline_markdown_to_html(m.group(1)))
                i += 1
            bq_joined = "\n".join(bq_lines)
            out.append(f"<blockquote>{bq_joined}</blockquote>")
            continue

        # Heading (# ... ###### ...) — note '#话题#' has no whitespace so won't match
        heading_match = _HEADING_RE.match(line)
        if heading_match:
            raw_title = heading_match.group(2).strip()
            # Avoid redundant <b><b>...</b></b> when heading is already wrapped in **
            if (
                raw_title.startswith("**")
                and raw_title.endswith("**")
                and len(raw_title) > 4
                and "**" not in raw_title[2:-2]
            ):
                raw_title = raw_title[2:-2].strip()
            rendered_title = _inline_markdown_to_html(raw_title)
            if rendered_title.startswith("<b>") and rendered_title.endswith("</b>"):
                out.append(rendered_title)
            else:
                out.append(f"<b>{rendered_title}</b>")
            i += 1
            continue

        # Horizontal rule
        if _HR_RE.match(line):
            out.append("──────────")
            i += 1
            continue

        # Unordered list
        ul_match = _UL_RE.match(line)
        if ul_match:
            indent = ul_match.group(1).replace("\t", "    ")
            item_html = _inline_markdown_to_html(ul_match.group(2))
            if len(indent) >= 2:
                out.append(f"  ◦ {item_html}")
            else:
                out.append(f"• {item_html}")
            i += 1
            continue

        # Ordered list
        ol_match = _OL_RE.match(line)
        if ol_match:
            indent = ol_match.group(1).replace("\t", "    ")
            num = ol_match.group(2)
            item_html = _inline_markdown_to_html(ol_match.group(3))
            prefix = "  " if len(indent) >= 2 else ""
            out.append(f"{prefix}{num}. {item_html}")
            i += 1
            continue

        # Regular line
        out.append(_inline_markdown_to_html(line))
        i += 1

    result = "\n".join(out)
    result = re.sub(r"\n{3,}", "\n\n", result).strip()
    return result


def _flatten_inner_blockquotes(html_text: str) -> str:
    """Replace nested ``<blockquote>`` inside an expandable blockquote."""

    def _repl(match: re.Match[str]) -> str:
        inner = match.group(1).strip()
        if not inner:
            return ""
        return "\n".join(f"▎ {ln}" for ln in inner.split("\n"))

    return _INNER_BLOCKQUOTE_RE.sub(_repl, html_text)


def _match_timeline_heading(line: str) -> Optional[tuple[int, str]]:
    """Return ``(heading_level, clean_title)`` if ``line`` is a timeline heading."""
    stripped = line.strip()
    if not stripped:
        return None

    level = 0
    candidate = stripped
    h_match = _HEADING_RE.match(stripped)
    if h_match:
        level = len(h_match.group(1))
        candidate = h_match.group(2).strip()
    else:
        # Match standalone bold or short plain section titles like "**细化时间线**"
        if _UL_RE.match(stripped) or _OL_RE.match(stripped):
            return None
        if len(stripped) > 48:
            return None
        if stripped.startswith("**") and stripped.endswith("**") and len(stripped) > 4:
            candidate = stripped[2:-2].strip()
            level = 2
        else:
            # Plain short heading line (e.g. "时间线总结：" or "Timeline")
            candidate = stripped.rstrip(":：").strip()
            level = 2

    clean_title = candidate.strip("* ").rstrip(":：").strip()
    lower = clean_title.lower()
    if any(kw in lower for kw in _TIMELINE_KEYWORDS):
        return level, clean_title
    return None


def _find_timestamp_block_start(lines: list[str]) -> Optional[int]:
    """Detect start index of a large block (>= 4 lines) of timestamped items."""
    ts_indices = [
        idx for idx, ln in enumerate(lines) if _TIMESTAMP_LINE_RE.match(ln)
    ]
    if len(ts_indices) < 4:
        return None
    return ts_indices[0]


def _split_long_summary_for_fold(text: str, target_chars: int = 600) -> tuple[str, str]:
    """Split a long summary without explicit timeline into (direct_front, folded_tail)."""
    paragraphs = re.split(r"\n\s*\n", text)
    if len(paragraphs) >= 2:
        acc: list[str] = []
        acc_len = 0
        for idx, para in enumerate(paragraphs):
            next_len = acc_len + len(para) + (2 if acc else 0)
            if acc and next_len > 900:
                return "\n\n".join(acc).strip(), "\n\n".join(paragraphs[idx:]).strip()
            acc.append(para)
            acc_len = next_len
            if acc_len >= 350 and idx + 1 < len(paragraphs):
                if acc_len >= target_chars or (
                    acc_len + len(paragraphs[idx + 1]) > 950
                ):
                    return (
                        "\n\n".join(acc).strip(),
                        "\n\n".join(paragraphs[idx + 1 :]).strip(),
                    )

    lines = text.split("\n")
    if len(lines) >= 2:
        acc_lines: list[str] = []
        acc_len = 0
        for idx, ln in enumerate(lines):
            next_len = acc_len + len(ln) + (1 if acc_lines else 0)
            if acc_lines and next_len > 900:
                return "\n".join(acc_lines).strip(), "\n".join(lines[idx:]).strip()
            acc_lines.append(ln)
            acc_len = next_len
            if acc_len >= target_chars and idx + 1 < len(lines):
                return (
                    "\n".join(acc_lines).strip(),
                    "\n".join(lines[idx + 1 :]).strip(),
                )

    cut = min(max(target_chars, 400), len(text) // 2)
    return text[:cut].strip(), text[cut:].strip()


def format_video_summary_html(summary_markdown: str) -> str:
    """Format an AI video summary into Telegram HTML.

    - Key points / overview are shown directly.
    - Timeline sections (matching ``细化时间线`` / ``时间线总结`` / ``时间线`` /
      ``Timeline`` headings or dense timestamp blocks) are wrapped in
      ``<blockquote expandable>`` so they collapse by default.
    - If no timeline marker exists and plain length exceeds ~1200 chars,
      keeps front takeaways direct and folds the remainder.
    """
    if not summary_markdown or not summary_markdown.strip():
        return ""

    cleaned, _ = extract_markdown_images(summary_markdown)
    if not cleaned:
        return ""

    normalized = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")

    # 1. Explicit timeline heading detection
    for idx, line in enumerate(lines):
        matched = _match_timeline_heading(line)
        if matched is None:
            continue
        heading_level, clean_title = matched
        # Determine end of this timeline section (until next sibling/higher heading)
        end_idx = len(lines)
        for j in range(idx + 1, len(lines)):
            h_next = _HEADING_RE.match(lines[j].strip())
            if h_next and len(h_next.group(1)) <= heading_level:
                end_idx = j
                break

        before_md = "\n".join(lines[:idx]).strip()
        timeline_body_md = "\n".join(lines[idx + 1 : end_idx]).strip()
        after_md = "\n".join(lines[end_idx:]).strip()

        parts: list[str] = []
        if before_md:
            parts.append(markdown_to_telegram_html(before_md))

        heading_html = f"<b>{html.escape(clean_title, quote=False)}</b>"
        if timeline_body_md:
            timeline_html = _flatten_inner_blockquotes(
                markdown_to_telegram_html(timeline_body_md)
            )
            parts.append(
                f"{heading_html}\n<blockquote expandable>{timeline_html}</blockquote>"
            )
        else:
            parts.append(heading_html)

        if after_md:
            parts.append(markdown_to_telegram_html(after_md))

        return "\n\n".join(p for p in parts if p)

    # 2. Implicit large timestamp block detection
    ts_start = _find_timestamp_block_start(lines)
    if ts_start is not None:
        before_md = "\n".join(lines[:ts_start]).strip()
        ts_md = "\n".join(lines[ts_start:]).strip()
        parts = []
        if before_md:
            parts.append(markdown_to_telegram_html(before_md))
        if ts_md:
            ts_html = _flatten_inner_blockquotes(markdown_to_telegram_html(ts_md))
            parts.append(f"<blockquote expandable>{ts_html}</blockquote>")
        return "\n\n".join(p for p in parts if p)

    # 3. Long summary fallback (> 1200 chars without timeline marker)
    if len(normalized) > 1200:
        front_md, tail_md = _split_long_summary_for_fold(normalized)
        if front_md and tail_md:
            front_html = markdown_to_telegram_html(front_md)
            tail_html = _flatten_inner_blockquotes(markdown_to_telegram_html(tail_md))
            return f"{front_html}\n\n<blockquote expandable>{tail_html}</blockquote>"

    # 4. Short summary without timeline
    return markdown_to_telegram_html(normalized)


def _tokenize_telegram_html(html_text: str) -> list[tuple[Any, ...]]:
    """Tokenize Telegram HTML into atomic open/close tags, entities, and chars."""
    tokens: list[tuple[Any, ...]] = []
    pos = 0
    for match in _HTML_TOKEN_RE.finditer(html_text):
        start, end = match.span()
        if start > pos:
            for ch in html_text[pos:start]:
                tokens.append(("char", ch, _utf16_len(ch)))
        if match.group("close") is not None:
            tokens.append(("close", match.group("close_name").lower(), match.group("close")))
        elif match.group("open") is not None:
            tokens.append(("open", match.group("open_name").lower(), match.group("open")))
        elif match.group("entity") is not None:
            raw_ent = match.group("entity")
            decoded = html.unescape(raw_ent)
            tokens.append(("entity", raw_ent, _utf16_len(decoded)))
        pos = end

    if pos < len(html_text):
        for ch in html_text[pos:]:
            tokens.append(("char", ch, _utf16_len(ch)))
    return tokens


def _pop_matching_tag(stack: list[tuple[str, str]], tag_name: str) -> None:
    for idx in range(len(stack) - 1, -1, -1):
        if stack[idx][0] == tag_name:
            del stack[idx]
            return


def split_telegram_html(html_text: str, max_len: int = MAX_TEXT_LEN) -> list[str]:
    """Split Telegram HTML into chunks whose parsed UTF-16 length <= ``max_len``.

    Preserves paragraph/line boundaries when possible, never splits inside an
    HTML tag or entity, and properly closes/reopens active HTML tags (such as
    ``<b>``, ``<i>``, ``<code>``, ``<pre>``, ``<a>``, ``<blockquote expandable>``)
    across chunk boundaries.
    """
    if max_len <= 0:
        raise ValueError("max_len must be > 0")
    if not html_text or not html_text.strip():
        return []
    if _plain_utf16_len(html_text) <= max_len:
        return [html_text]

    tokens = _tokenize_telegram_html(html_text)
    chunks: list[str] = []
    active_stack: list[tuple[str, str]] = []
    i = 0
    total = len(tokens)
    min_para_len = max(1, int(max_len * 0.25))
    min_line_len = max(1, int(max_len * 0.20))
    soft_break_chars = (" ", "\t", "。", "！", "？", "；", "，", "、")

    while i < total:
        # Skip leading bare newlines between chunks
        if chunks:
            while i < total and tokens[i][0] == "char" and tokens[i][1] == "\n":
                i += 1
            if i >= total:
                break

        chunk_parts: list[str] = [open_tag for _, open_tag in active_stack]
        stack: list[tuple[str, str]] = list(active_stack)
        cur_len = 0
        prev_was_newline = False

        best_para: Optional[tuple[int, int, list[tuple[str, str]], int]] = None
        best_line: Optional[tuple[int, int, list[tuple[str, str]], int]] = None
        best_space: Optional[tuple[int, int, list[tuple[str, str]], int]] = None

        while i < total:
            tok = tokens[i]
            kind = tok[0]

            if kind == "open":
                chunk_parts.append(tok[2])
                stack.append((tok[1], tok[2]))
                i += 1
                continue

            if kind == "close":
                chunk_parts.append(tok[2])
                _pop_matching_tag(stack, tok[1])
                i += 1
                continue

            tok_text = tok[1]
            tok_len = tok[2]

            if cur_len + tok_len > max_len:
                if best_para is not None and best_para[3] >= min_para_len:
                    split_i, split_parts_len, split_stack, _ = best_para
                elif best_line is not None and best_line[3] >= min_line_len:
                    split_i, split_parts_len, split_stack, _ = best_line
                elif best_space is not None and best_space[3] >= min_line_len:
                    split_i, split_parts_len, split_stack, _ = best_space
                elif cur_len > 0:
                    split_i, split_parts_len, split_stack = i, len(chunk_parts), list(stack)
                else:
                    # Force progress even if a single surrogate pair exceeds max_len=1
                    chunk_parts.append(tok_text)
                    i += 1
                    split_i, split_parts_len, split_stack = i, len(chunk_parts), list(stack)

                chunk_parts = chunk_parts[:split_parts_len]
                stack = list(split_stack)
                i = split_i
                break

            chunk_parts.append(tok_text)
            cur_len += tok_len

            if kind == "char" and tok_text == "\n":
                if prev_was_newline:
                    best_para = (i + 1, len(chunk_parts), list(stack), cur_len)
                best_line = (i + 1, len(chunk_parts), list(stack), cur_len)
                prev_was_newline = True
            else:
                prev_was_newline = False
                if kind == "char" and tok_text in soft_break_chars:
                    best_space = (i + 1, len(chunk_parts), list(stack), cur_len)
            i += 1

        next_active_stack = list(stack) if i < total else []

        # Trim trailing whitespace-only characters inside the chunk before closing tags
        while chunk_parts and chunk_parts[-1] in ("\n", " ", "\t"):
            chunk_parts.pop()

        # Drop trailing open tags that had zero content emitted before the split
        while stack and chunk_parts and chunk_parts[-1] == stack[-1][1]:
            chunk_parts.pop()
            stack.pop()

        # Close all remaining open tags in reverse order
        for tag_name, _ in reversed(stack):
            chunk_parts.append(f"</{tag_name}>")

        chunk_str = "".join(chunk_parts).strip()
        if chunk_str and _HTML_TAG_STRIP_RE.sub("", chunk_str).strip():
            chunks.append(chunk_str)

        active_stack = next_active_stack

    return chunks


def _build_inline_keyboard(
    links: Optional[list[tuple[str, str]]] = None,
    knowledge_doc_url: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Build Telegram ``InlineKeyboardMarkup`` with up to 2 buttons per row."""
    items: list[tuple[str, str]] = []
    seen_urls: set[str] = set()

    def _add(label: str, url: str) -> None:
        clean_label = (label or "").strip()
        clean_url = (url or "").strip()
        if not clean_label or not clean_url:
            return
        if clean_url.startswith("//"):
            clean_url = f"https:{clean_url}"
        parsed = urlparse(clean_url)
        if parsed.scheme not in ("http", "https", "tg"):
            return
        if clean_url in seen_urls:
            return
        seen_urls.add(clean_url)
        items.append((clean_label, clean_url))

    if links:
        for label, url in links:
            _add(label, url)

    if knowledge_doc_url:
        _add("📖 飞书知识库", knowledge_doc_url)

    if not items:
        return None

    rows: list[list[dict[str, str]]] = []
    for idx in range(0, len(items), 2):
        row = [
            {"text": lbl, "url": u}
            for lbl, u in items[idx : idx + 2]
        ]
        rows.append(row)
    return {"inline_keyboard": rows}


def _guess_image_filename_and_ctype(
    url: str, content_type: Optional[str], index: int = 0
) -> tuple[str, str]:
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    ext_map = {
        "image/jpeg": ".jpg",
        "image/jpg": ".jpg",
        "image/png": ".png",
        "image/webp": ".webp",
        "image/gif": ".gif",
    }
    if ctype in ext_map:
        return f"image_{index}{ext_map[ctype]}", ctype

    path = urlparse(url).path
    guessed_ctype, _ = mimetypes.guess_type(path)
    if guessed_ctype and guessed_ctype in ext_map:
        return f"image_{index}{ext_map[guessed_ctype]}", guessed_ctype

    return f"image_{index}.jpg", "image/jpeg"


def _probe_image_dimensions(data: bytes) -> Optional[tuple[int, int]]:
    """Pure-Python image dimension probe for JPEG, PNG, GIF, and WebP.

    Returns ``(width, height)`` or ``None`` if the format/header cannot be parsed.
    """
    if not data or len(data) < 10:
        return None

    # PNG: 8-byte signature + IHDR chunk
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        w, h = struct.unpack(">II", data[16:24])
        if w > 0 and h > 0:
            return w, h
        return None

    # GIF: GIF87a / GIF89a
    if data[:6] in (b"GIF87a", b"GIF89a"):
        w, h = struct.unpack("<HH", data[6:10])
        if w > 0 and h > 0:
            return w, h
        return None

    # WebP: RIFF....WEBP + VP8X / VP8 / VP8L
    if len(data) >= 25 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        chunk = data[12:16]
        if chunk == b"VP8X" and len(data) >= 30:
            w = int.from_bytes(data[24:27], "little") + 1
            h = int.from_bytes(data[27:30], "little") + 1
            if w > 0 and h > 0:
                return w, h
            return None
        if chunk == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
            raw_w, raw_h = struct.unpack("<HH", data[26:30])
            w = raw_w & 0x3FFF
            h = raw_h & 0x3FFF
            if w > 0 and h > 0:
                return w, h
            return None
        if chunk == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
            bits = struct.unpack("<I", data[21:25])[0]
            w = (bits & 0x3FFF) + 1
            h = ((bits >> 14) & 0x3FFF) + 1
            if w > 0 and h > 0:
                return w, h
            return None
        return None

    # JPEG: SOI (FF D8) + marker scan to SOF*
    if data[:2] == b"\xff\xd8":
        pos = 2
        n = len(data)
        while pos < n:
            # Find marker prefix 0xFF
            while pos < n and data[pos] != 0xFF:
                pos += 1
            while pos < n and data[pos] == 0xFF:
                pos += 1
            if pos >= n:
                break
            marker = data[pos]
            pos += 1

            # EOI / SOS / stuffed byte
            if marker in (0xD9, 0xDA, 0x00):
                break
            # Standalone markers without length
            if marker == 0x01 or 0xD0 <= marker <= 0xD8:
                continue

            if pos + 2 > n:
                break
            seg_len = struct.unpack(">H", data[pos : pos + 2])[0]
            if seg_len < 2:
                break

            if marker in _JPEG_SOF_MARKERS:
                if pos + 7 <= n:
                    h, w = struct.unpack(">HH", data[pos + 3 : pos + 7])
                    if w > 0 and h > 0:
                        return w, h
                return None

            pos += seg_len

    return None


def _is_telegram_photo_compatible(data: bytes) -> bool:
    """Check whether image bytes satisfy Telegram ``sendPhoto`` limits.

    - File size <= 10 MB
    - If dimensions are detected: ``w + h <= 10000`` and aspect ratio <= 20
    - If dimensions cannot be detected, returns ``True`` optimistically so
      runtime fallback handles unexpected server rejections.
    """
    if not data or len(data) > MAX_PHOTO_BYTES:
        return False
    dims = _probe_image_dimensions(data)
    if dims is None:
        return True
    w, h = dims
    if w <= 0 or h <= 0:
        return True
    if w + h > MAX_PHOTO_DIMENSION_SUM:
        return False
    if max(w, h) / max(1, min(w, h)) > MAX_PHOTO_ASPECT_RATIO:
        return False
    return True


def _is_photo_fallback_error(err: Optional[str]) -> bool:
    if not err:
        return False
    lower = err.lower()
    return any(code in lower for code in _PHOTO_FALLBACK_ERRORS)


class TelegramSender:
    """Async Telegram Bot API client built directly on ``aiohttp``."""

    GROUP_RATE_LIMIT_COUNT = 16
    GROUP_RATE_LIMIT_WINDOW = 60.0
    PRIVATE_RATE_LIMIT_INTERVAL = 1.0
    MAX_429_RETRIES = 3
    MAX_TRANSIENT_RETRIES = 2

    def __init__(
        self,
        default_proxy: Optional[str] = None,
        default_api_base: Optional[str] = None,
        default_secret_header_name: Optional[str] = None,
        default_secret_header_value: Optional[str] = None,
        timeout: float = 25.0,
    ):
        self.logger = logging.getLogger(f"{__name__}.{self.__class__.__name__}")
        self.default_proxy = (default_proxy or "").strip() or None
        self.default_api_base = (
            (default_api_base or DEFAULT_TELEGRAM_API_BASE).strip().rstrip("/")
            or DEFAULT_TELEGRAM_API_BASE
        )
        self.default_secret_header_name = (
            (default_secret_header_name or "").strip() or None
        )
        self.default_secret_header_value = (
            default_secret_header_value
            if default_secret_header_value not in (None, "")
            else None
        )
        self.timeout = float(timeout)

        self._api_session: Optional[aiohttp.ClientSession] = None
        self._socks_sessions: dict[str, aiohttp.ClientSession] = {}
        self._media_session: Optional[aiohttp.ClientSession] = None

        self._chat_locks: dict[str, asyncio.Lock] = {}
        self._chat_timestamps: dict[str, deque[float]] = {}

    def _get_api_session(self) -> aiohttp.ClientSession:
        if self._api_session is None or self._api_session.closed:
            self._api_session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout),
                trust_env=False,
            )
        return self._api_session

    def _get_media_session(self) -> aiohttp.ClientSession:
        if self._media_session is None or self._media_session.closed:
            self._media_session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout),
                trust_env=False,
            )
        return self._media_session

    def _resolve_session_and_proxy(
        self, target: TelegramTarget
    ) -> tuple[Optional[aiohttp.ClientSession], Optional[str]]:
        proxy = (target.proxy or self.default_proxy or "").strip() or None
        if not proxy:
            return self._get_api_session(), None

        lower = proxy.lower()
        if lower.startswith(("http://", "https://")):
            return self._get_api_session(), proxy

        if lower.startswith(("socks4://", "socks4a://", "socks5://", "socks5h://")):
            existing = self._socks_sessions.get(proxy)
            if existing is not None and not existing.closed:
                return existing, None
            try:
                from aiohttp_socks import ProxyConnector  # type: ignore
            except ImportError:
                self.logger.error(
                    "Telegram 通道 '%s' 配置了 SOCKS 代理，但未安装 aiohttp-socks。"
                    "请运行 `uv add aiohttp-socks` 或改用 HTTP 代理 / api_base 反代。",
                    target.name,
                )
                return None, None

            connector = ProxyConnector.from_url(proxy)
            session = aiohttp.ClientSession(
                connector=connector,
                timeout=aiohttp.ClientTimeout(total=self.timeout),
                trust_env=False,
            )
            self._socks_sessions[proxy] = session
            return session, None

        self.logger.error(
            "Telegram 通道 '%s' 配置了不支持的代理协议: %s",
            target.name,
            urlparse(proxy).scheme or proxy,
        )
        return None, None

    async def close(self) -> None:
        """Close all managed ``aiohttp`` sessions."""
        sessions: list[aiohttp.ClientSession] = []
        if self._api_session is not None and not self._api_session.closed:
            sessions.append(self._api_session)
        self._api_session = None

        if self._media_session is not None and not self._media_session.closed:
            sessions.append(self._media_session)
        self._media_session = None

        for sess in self._socks_sessions.values():
            if not sess.closed:
                sessions.append(sess)
        self._socks_sessions.clear()

        for sess in sessions:
            try:
                await sess.close()
            except Exception as exc:
                self.logger.debug("关闭 Telegram aiohttp session 异常: %s", exc)

    async def _acquire_rate_limit(self, chat_id: str) -> None:
        key = str(chat_id)
        lock = self._chat_locks.setdefault(key, asyncio.Lock())
        is_group = key.startswith("-") or key.startswith("@")

        async with lock:
            timestamps = self._chat_timestamps.setdefault(key, deque())
            while True:
                now = time.monotonic()
                if is_group:
                    window = self.GROUP_RATE_LIMIT_WINDOW
                    while timestamps and now - timestamps[0] >= window:
                        timestamps.popleft()
                    if len(timestamps) < self.GROUP_RATE_LIMIT_COUNT:
                        timestamps.append(now)
                        return
                    wait = window - (now - timestamps[0]) + 0.05
                else:
                    interval = self.PRIVATE_RATE_LIMIT_INTERVAL
                    if not timestamps or now - timestamps[-1] >= interval:
                        timestamps.clear()
                        timestamps.append(now)
                        return
                    wait = interval - (now - timestamps[-1])

                await asyncio.sleep(max(0.01, wait))

    def _build_api_url_and_headers(
        self, target: TelegramTarget, method: str
    ) -> tuple[str, dict[str, str]]:
        api_base = (
            (target.api_base or self.default_api_base or DEFAULT_TELEGRAM_API_BASE)
            .strip()
            .rstrip("/")
        )
        url = f"{api_base}/bot{target.bot_token}/{method}"

        headers: dict[str, str] = {}
        header_name = (
            target.secret_header_name or self.default_secret_header_name or ""
        ).strip()
        header_value = (
            target.secret_header_value
            if target.secret_header_value not in (None, "")
            else self.default_secret_header_value
        )
        if header_name and header_value is not None:
            headers[header_name] = str(header_value)
        return url, headers

    async def _api_call(
        self,
        target: TelegramTarget,
        method: str,
        *,
        json_payload: Optional[dict[str, Any]] = None,
        form_data_factory: Optional[Callable[[], aiohttp.FormData]] = None,
    ) -> tuple[bool, Any, Optional[str]]:
        """Execute a Telegram Bot API call with rate limiting and retries.

        Returns ``(ok, result, error_description)``.
        """
        if not target.bot_token or not target.chat_id:
            self.logger.error("Telegram 目标 '%s' 缺少 bot_token 或 chat_id", target.name)
            return False, None, "missing credentials"

        session, http_proxy = self._resolve_session_and_proxy(target)
        if session is None:
            return False, None, "proxy unavailable"

        url, headers = self._build_api_url_and_headers(target, method)
        rate_limit_retries = 0
        transient_retries = 0

        while True:
            await self._acquire_rate_limit(target.chat_id)
            post_kwargs: dict[str, Any] = {"headers": headers}
            if http_proxy:
                post_kwargs["proxy"] = http_proxy
            if form_data_factory is not None:
                post_kwargs["data"] = form_data_factory()
            else:
                post_kwargs["json"] = json_payload or {}

            try:
                async with session.post(url, **post_kwargs) as resp:
                    status = resp.status
                    try:
                        body = await resp.json(content_type=None)
                    except Exception:
                        text_body = await resp.text()
                        body = {"ok": False, "description": text_body[:300]}

                    if status == 200 and isinstance(body, dict) and body.get("ok"):
                        return True, body.get("result"), None

                    if status == 429:
                        retry_after: float = 1.0
                        if isinstance(body, dict):
                            params = body.get("parameters")
                            if isinstance(params, dict) and params.get("retry_after") is not None:
                                try:
                                    retry_after = float(params["retry_after"])
                                except (TypeError, ValueError):
                                    retry_after = 1.0
                        if retry_after == 1.0 and resp.headers.get("Retry-After"):
                            try:
                                retry_after = float(resp.headers["Retry-After"])
                            except (TypeError, ValueError):
                                pass

                        if rate_limit_retries < self.MAX_429_RETRIES:
                            rate_limit_retries += 1
                            sleep_sec = max(0.5, retry_after) + 0.5
                            self.logger.warning(
                                "Telegram API %s 触发 429 限流 (target=%s)，%.1fs 后进行第 %d/%d 次重试",
                                method,
                                target.name,
                                sleep_sec,
                                rate_limit_retries,
                                self.MAX_429_RETRIES,
                            )
                            await asyncio.sleep(sleep_sec)
                            continue

                        desc = (
                            body.get("description")
                            if isinstance(body, dict)
                            else "Too Many Requests"
                        )
                        self.logger.error(
                            "Telegram API %s 429 重试耗尽 (target=%s): %s",
                            method,
                            target.name,
                            desc,
                        )
                        return False, None, str(desc)

                    if 500 <= status < 600:
                        if transient_retries < self.MAX_TRANSIENT_RETRIES:
                            transient_retries += 1
                            sleep_sec = float(transient_retries)
                            self.logger.warning(
                                "Telegram API %s 返回 HTTP %d (target=%s)，%.1fs 后第 %d/%d 次重试",
                                method,
                                status,
                                target.name,
                                sleep_sec,
                                transient_retries,
                                self.MAX_TRANSIENT_RETRIES,
                            )
                            await asyncio.sleep(sleep_sec)
                            continue

                    desc = (
                        body.get("description")
                        if isinstance(body, dict)
                        else f"HTTP {status}"
                    )
                    self.logger.error(
                        "Telegram API %s 调用失败 (target=%s, status=%d): %s",
                        method,
                        target.name,
                        status,
                        desc,
                    )
                    return False, None, str(desc)

            except (asyncio.TimeoutError, aiohttp.ClientError) as exc:
                if transient_retries < self.MAX_TRANSIENT_RETRIES:
                    transient_retries += 1
                    sleep_sec = float(transient_retries)
                    self.logger.warning(
                        "Telegram API %s 网络异常 (target=%s): %s，%.1fs 后第 %d/%d 次重试",
                        method,
                        target.name,
                        exc.__class__.__name__,
                        sleep_sec,
                        transient_retries,
                        self.MAX_TRANSIENT_RETRIES,
                    )
                    await asyncio.sleep(sleep_sec)
                    continue

                self.logger.error(
                    "Telegram API %s 网络异常重试耗尽 (target=%s): %s",
                    method,
                    target.name,
                    exc,
                )
                return False, None, str(exc)

    def _base_fields(
        self,
        target: TelegramTarget,
        *,
        reply_to_message_id: Optional[int] = None,
    ) -> dict[str, Any]:
        fields: dict[str, Any] = {"chat_id": str(target.chat_id)}
        if target.message_thread_id is not None:
            fields["message_thread_id"] = int(target.message_thread_id)
        if target.disable_notification:
            fields["disable_notification"] = True
        if reply_to_message_id is not None:
            fields["reply_parameters"] = {
                "message_id": int(reply_to_message_id),
                "allow_sending_without_reply": True,
            }
        return fields

    async def _send_html_message(
        self,
        target: TelegramTarget,
        html_text: str,
        *,
        reply_markup: Optional[dict[str, Any]] = None,
        reply_to_message_id: Optional[int] = None,
    ) -> tuple[bool, Optional[int]]:
        payload = self._base_fields(target, reply_to_message_id=reply_to_message_id)
        payload["text"] = html_text
        payload["parse_mode"] = "HTML"
        payload["link_preview_options"] = {"is_disabled": True}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup

        ok, result, err = await self._api_call(
            target, "sendMessage", json_payload=payload
        )
        if not ok and err and "can't parse entities" in err.lower():
            # Defensive fallback: strip HTML tags and resend as UTF-16 safe plain text
            fallback_payload = dict(payload)
            fallback_payload.pop("parse_mode", None)
            fallback_payload["text"] = _truncate_utf16(
                html.unescape(_HTML_TAG_STRIP_RE.sub("", html_text)),
                MAX_TEXT_LEN,
            )
            ok, result, _ = await self._api_call(
                target, "sendMessage", json_payload=fallback_payload
            )

        msg_id = (
            result.get("message_id")
            if ok and isinstance(result, dict)
            else None
        )
        return ok, msg_id

    async def _send_html_chunks(
        self,
        target: TelegramTarget,
        html_text: str,
        *,
        reply_markup: Optional[dict[str, Any]] = None,
        reply_to_message_id: Optional[int] = None,
    ) -> tuple[bool, Optional[int]]:
        chunks = split_telegram_html(html_text, max_len=SAFE_TEXT_LEN)
        if not chunks:
            return False, None

        first_msg_id: Optional[int] = None
        current_reply_id = reply_to_message_id
        all_ok = True

        for idx, chunk in enumerate(chunks):
            is_last = idx == len(chunks) - 1
            ok, msg_id = await self._send_html_message(
                target,
                chunk,
                reply_markup=reply_markup if is_last else None,
                reply_to_message_id=current_reply_id,
            )
            if ok:
                if first_msg_id is None and msg_id is not None:
                    first_msg_id = msg_id
                    if current_reply_id is None:
                        current_reply_id = first_msg_id
            else:
                all_ok = False
                break

        return all_ok, first_msg_id

    async def _send_photo_bytes_with_error(
        self,
        target: TelegramTarget,
        image_bytes: bytes,
        filename: str,
        content_type: str,
        *,
        caption_html: Optional[str] = None,
        reply_markup: Optional[dict[str, Any]] = None,
        reply_to_message_id: Optional[int] = None,
    ) -> tuple[bool, Optional[int], Optional[str]]:
        base = self._base_fields(target, reply_to_message_id=reply_to_message_id)

        def _make_form(use_html: bool = True) -> aiohttp.FormData:
            form = aiohttp.FormData()
            form.add_field("chat_id", str(base["chat_id"]))
            if "message_thread_id" in base:
                form.add_field("message_thread_id", str(base["message_thread_id"]))
            if base.get("disable_notification"):
                form.add_field("disable_notification", "true")
            if "reply_parameters" in base:
                form.add_field(
                    "reply_parameters", json.dumps(base["reply_parameters"])
                )
            if caption_html:
                if use_html:
                    form.add_field("caption", caption_html)
                    form.add_field("parse_mode", "HTML")
                else:
                    plain = _truncate_utf16(
                        html.unescape(_HTML_TAG_STRIP_RE.sub("", caption_html)),
                        MAX_CAPTION_LEN,
                    )
                    form.add_field("caption", plain)
            if reply_markup is not None:
                form.add_field("reply_markup", json.dumps(reply_markup))
            form.add_field(
                "photo",
                image_bytes,
                filename=filename,
                content_type=content_type,
            )
            return form

        ok, result, err = await self._api_call(
            target, "sendPhoto", form_data_factory=lambda: _make_form(True)
        )
        if not ok and caption_html and err and "can't parse entities" in err.lower():
            ok, result, err = await self._api_call(
                target, "sendPhoto", form_data_factory=lambda: _make_form(False)
            )

        msg_id = (
            result.get("message_id")
            if ok and isinstance(result, dict)
            else None
        )
        return ok, msg_id, err

    async def _send_photo_bytes(
        self,
        target: TelegramTarget,
        image_bytes: bytes,
        filename: str,
        content_type: str,
        *,
        caption_html: Optional[str] = None,
        reply_markup: Optional[dict[str, Any]] = None,
        reply_to_message_id: Optional[int] = None,
    ) -> tuple[bool, Optional[int]]:
        ok, msg_id, _ = await self._send_photo_bytes_with_error(
            target,
            image_bytes,
            filename,
            content_type,
            caption_html=caption_html,
            reply_markup=reply_markup,
            reply_to_message_id=reply_to_message_id,
        )
        return ok, msg_id

    async def _send_document_bytes(
        self,
        target: TelegramTarget,
        file_bytes: bytes,
        filename: str,
        content_type: str,
        *,
        caption_html: Optional[str] = None,
        reply_markup: Optional[dict[str, Any]] = None,
        reply_to_message_id: Optional[int] = None,
    ) -> tuple[bool, Optional[int]]:
        base = self._base_fields(target, reply_to_message_id=reply_to_message_id)

        def _make_form(use_html: bool = True) -> aiohttp.FormData:
            form = aiohttp.FormData()
            form.add_field("chat_id", str(base["chat_id"]))
            if "message_thread_id" in base:
                form.add_field("message_thread_id", str(base["message_thread_id"]))
            if base.get("disable_notification"):
                form.add_field("disable_notification", "true")
            if "reply_parameters" in base:
                form.add_field(
                    "reply_parameters", json.dumps(base["reply_parameters"])
                )
            if caption_html:
                if use_html:
                    form.add_field("caption", caption_html)
                    form.add_field("parse_mode", "HTML")
                else:
                    plain = _truncate_utf16(
                        html.unescape(_HTML_TAG_STRIP_RE.sub("", caption_html)),
                        MAX_CAPTION_LEN,
                    )
                    form.add_field("caption", plain)
            if reply_markup is not None:
                form.add_field("reply_markup", json.dumps(reply_markup))
            form.add_field(
                "document",
                file_bytes,
                filename=filename,
                content_type=content_type,
            )
            return form

        ok, result, err = await self._api_call(
            target, "sendDocument", form_data_factory=lambda: _make_form(True)
        )
        if not ok and caption_html and err and "can't parse entities" in err.lower():
            ok, result, _ = await self._api_call(
                target, "sendDocument", form_data_factory=lambda: _make_form(False)
            )

        msg_id = (
            result.get("message_id")
            if ok and isinstance(result, dict)
            else None
        )
        return ok, msg_id

    async def _send_photo_or_document_bytes(
        self,
        target: TelegramTarget,
        image_bytes: bytes,
        filename: str,
        content_type: str,
        *,
        caption_html: Optional[str] = None,
        reply_markup: Optional[dict[str, Any]] = None,
        reply_to_message_id: Optional[int] = None,
    ) -> tuple[bool, Optional[int]]:
        """Send as ``sendPhoto`` when compatible, otherwise degrade cleanly to ``sendDocument``."""
        if not _is_telegram_photo_compatible(image_bytes):
            dims = _probe_image_dimensions(image_bytes)
            self.logger.info(
                "图片不满足 Telegram sendPhoto 限制 (filename=%s, bytes=%d, dims=%s)，改用 sendDocument 原图发送",
                filename,
                len(image_bytes),
                f"{dims[0]}x{dims[1]}" if dims else "unknown",
            )
            return await self._send_document_bytes(
                target,
                image_bytes,
                filename,
                content_type,
                caption_html=caption_html,
                reply_markup=reply_markup,
                reply_to_message_id=reply_to_message_id,
            )

        ok, msg_id, err = await self._send_photo_bytes_with_error(
            target,
            image_bytes,
            filename,
            content_type,
            caption_html=caption_html,
            reply_markup=reply_markup,
            reply_to_message_id=reply_to_message_id,
        )
        if ok:
            return True, msg_id

        if _is_photo_fallback_error(err):
            self.logger.warning(
                "sendPhoto 返回图片尺寸/格式错误 (%s)，自动降级为 sendDocument 发送原图 (filename=%s)",
                err,
                filename,
            )
            return await self._send_document_bytes(
                target,
                image_bytes,
                filename,
                content_type,
                caption_html=caption_html,
                reply_markup=reply_markup,
                reply_to_message_id=reply_to_message_id,
            )

        return False, None

    async def _send_media_group_bytes(
        self,
        target: TelegramTarget,
        images: list[tuple[bytes, str, str]],
        *,
        caption_html: Optional[str] = None,
    ) -> tuple[bool, Optional[int]]:
        base = self._base_fields(target)
        limited = images[:MAX_MEDIA_GROUP_SIZE]

        def _make_form() -> aiohttp.FormData:
            form = aiohttp.FormData()
            form.add_field("chat_id", str(base["chat_id"]))
            if "message_thread_id" in base:
                form.add_field("message_thread_id", str(base["message_thread_id"]))
            if base.get("disable_notification"):
                form.add_field("disable_notification", "true")

            media_items: list[dict[str, Any]] = []
            for idx, (img_bytes, filename, ctype) in enumerate(limited):
                attach_name = f"photo{idx}"
                item: dict[str, Any] = {
                    "type": "photo",
                    "media": f"attach://{attach_name}",
                }
                if idx == 0 and caption_html:
                    item["caption"] = caption_html
                    item["parse_mode"] = "HTML"
                media_items.append(item)
                form.add_field(
                    attach_name,
                    img_bytes,
                    filename=filename,
                    content_type=ctype,
                )

            form.add_field("media", json.dumps(media_items))
            return form

        ok, result, _ = await self._api_call(
            target, "sendMediaGroup", form_data_factory=_make_form
        )
        first_msg_id: Optional[int] = None
        if ok and isinstance(result, list) and result and isinstance(result[0], dict):
            first_msg_id = result[0].get("message_id")
        return ok, first_msg_id

    async def _download_image(
        self, url: str, index: int = 0
    ) -> Optional[tuple[bytes, str, str]]:
        """Download an external image directly (no Telegram proxy) with Bilibili Referer."""
        normalized = _normalize_image_url(url)
        if not normalized:
            return None

        session = self._get_media_session()
        headers = {
            "User-Agent": DEFAULT_MEDIA_USER_AGENT,
            "Referer": DEFAULT_BILIBILI_REFERER,
        }
        try:
            async with session.get(normalized, headers=headers) as resp:
                if resp.status != 200:
                    self.logger.warning(
                        "下载图片失败 (status=%d): %s", resp.status, normalized
                    )
                    return None
                data = await resp.read()
                if not data:
                    self.logger.warning("下载图片内容为空: %s", normalized)
                    return None
                if len(data) > MAX_DOCUMENT_BYTES:
                    self.logger.warning(
                        "图片超过 50MB 限制 (%d bytes)，已跳过: %s",
                        len(data),
                        normalized,
                    )
                    return None
                filename, ctype = _guess_image_filename_and_ctype(
                    normalized, resp.headers.get("Content-Type"), index=index
                )
                return data, filename, ctype
        except Exception as exc:
            self.logger.warning("下载图片异常，将降级处理 (%s): %s", normalized, exc)
            return None

    async def _download_images(
        self, urls: list[str]
    ) -> list[tuple[bytes, str, str]]:
        if not urls:
            return []
        tasks = [
            self._download_image(u, idx)
            for idx, u in enumerate(urls[:MAX_MEDIA_GROUP_SIZE])
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        downloaded: list[tuple[bytes, str, str]] = []
        for item in results:
            if isinstance(item, tuple):
                downloaded.append(item)
        return downloaded

    @staticmethod
    def _build_header_html(
        influencer_name: str,
        addition_title: str = "",
        addition_subtitle: str = "",
        platform: str = "bilibili",
    ) -> str:
        safe_influencer = html.escape((influencer_name or "").strip(), quote=False)
        safe_platform = html.escape((platform or "").strip(), quote=False)
        safe_title = html.escape((addition_title or "").strip(), quote=False)
        safe_subtitle = html.escape((addition_subtitle or "").strip(), quote=False)

        lines: list[str] = []
        if safe_title:
            lines.append(f"<b>{safe_title}</b>")
            meta_parts = [p for p in (safe_influencer, safe_platform) if p]
            if meta_parts:
                lines.append(f"<i>{' · '.join(meta_parts)}</i>")
        elif safe_influencer:
            if safe_platform:
                lines.append(f"<b>{safe_influencer}</b> · <i>{safe_platform}</i>")
            else:
                lines.append(f"<b>{safe_influencer}</b>")
        elif safe_platform:
            lines.append(f"<b>{safe_platform}</b>")

        if safe_subtitle:
            lines.append(f"<i>{safe_subtitle}</i>")

        return "\n".join(lines)

    async def send_card_message(
        self,
        target: TelegramTarget,
        influencer_name: str,
        content: str,
        addition_title: str = "",
        addition_subtitle: str = "",
        *,
        platform: str = "bilibili",
        links: Optional[list[tuple[str, str]]] = None,
        knowledge_doc_url: Optional[str] = None,
        summary_markdown: Optional[str] = None,
        cover_url: Optional[str] = None,
        image_urls: Optional[list[str]] = None,
    ) -> bool:
        """Send a rich card-like message with smart image/caption/summary layout."""
        cleaned_content, content_images = extract_markdown_images(content or "")

        # Merge and deduplicate image URLs in priority order
        merged_image_urls: list[str] = []
        seen_imgs: set[str] = set()
        candidates: list[Optional[str]] = [cover_url]
        if image_urls:
            candidates.extend(image_urls)
        candidates.extend(content_images)
        for raw_u in candidates:
            if not raw_u:
                continue
            norm = _normalize_image_url(raw_u)
            if norm and norm not in seen_imgs:
                seen_imgs.add(norm)
                merged_image_urls.append(norm)

        header_html = self._build_header_html(
            influencer_name=influencer_name,
            addition_title=addition_title,
            addition_subtitle=addition_subtitle,
            platform=platform,
        )

        content_html = (
            markdown_to_telegram_html(cleaned_content) if cleaned_content else ""
        )
        summary_html = (
            format_video_summary_html(summary_markdown)
            if (summary_markdown and summary_markdown.strip())
            else ""
        )

        body_parts: list[str] = [p for p in (content_html, summary_html) if p]
        body_html = "\n\n".join(body_parts)
        full_html = "\n\n".join(p for p in (header_html, body_html) if p)
        if not full_html:
            full_html = html.escape(influencer_name or "新通知", quote=False)

        keyboard = _build_inline_keyboard(
            links=links, knowledge_doc_url=knowledge_doc_url
        )

        downloaded_images = await self._download_images(merged_image_urls)

        # Case 1: No images (or all downloads failed) -> text sendMessage
        if not downloaded_images:
            ok, _ = await self._send_html_chunks(
                target, full_html, reply_markup=keyboard
            )
            return ok

        # Case 2: Single image
        if len(downloaded_images) == 1:
            img_bytes, filename, ctype = downloaded_images[0]
            if _plain_utf16_len(full_html) <= MAX_CAPTION_LEN:
                ok, _ = await self._send_photo_or_document_bytes(
                    target,
                    img_bytes,
                    filename,
                    ctype,
                    caption_html=full_html,
                    reply_markup=keyboard,
                )
                if ok:
                    return True
                # Fallback to text if photo/document upload rejected
                self.logger.warning(
                    "单图上传失败，降级为纯文本推送 (target=%s)", target.name
                )
                text_ok, _ = await self._send_html_chunks(
                    target, full_html, reply_markup=keyboard
                )
                return text_ok

            # Long content (> 980): photo/document with concise header/meta caption + buttons,
            # followed by reply message(s) with complete HTML body + buttons on last chunk.
            caption_candidates: list[str] = []
            if header_html:
                caption_candidates.append(header_html)
            content_fully_in_caption = False
            if content_html and summary_html:
                combined_meta = "\n\n".join(caption_candidates + [content_html])
                if _plain_utf16_len(combined_meta) <= MAX_CAPTION_LEN:
                    caption_candidates.append(content_html)
                    content_fully_in_caption = True

            concise_caption = "\n\n".join(caption_candidates)
            if not concise_caption:
                concise_caption = split_telegram_html(
                    full_html, max_len=MAX_CAPTION_LEN
                )[0]
                content_fully_in_caption = False
            elif _plain_utf16_len(concise_caption) > MAX_CAPTION_LEN:
                concise_caption = split_telegram_html(
                    concise_caption, max_len=MAX_CAPTION_LEN
                )[0]
                content_fully_in_caption = False

            photo_ok, photo_msg_id = await self._send_photo_or_document_bytes(
                target,
                img_bytes,
                filename,
                ctype,
                caption_html=concise_caption,
                reply_markup=keyboard,
            )
            if not photo_ok:
                self.logger.warning(
                    "长文单图上传失败，降级为纯文本推送 (target=%s)", target.name
                )
                text_ok, _ = await self._send_html_chunks(
                    target, full_html, reply_markup=keyboard
                )
                return text_ok

            if content_fully_in_caption and summary_html:
                reply_body = summary_html
            else:
                reply_body = body_html if body_html else full_html
            body_ok, _ = await self._send_html_chunks(
                target,
                reply_body,
                reply_markup=keyboard,
                reply_to_message_id=photo_msg_id,
            )
            return body_ok

        # Case 3: 2-10 images -> split photo-compatible vs oversized/long document-only
        album_caption = header_html
        if album_caption and _plain_utf16_len(album_caption) > MAX_CAPTION_LEN:
            album_caption = split_telegram_html(
                album_caption, max_len=MAX_CAPTION_LEN
            )[0]

        photo_compatible: list[tuple[bytes, str, str]] = []
        document_only: list[tuple[bytes, str, str]] = []
        for img_item in downloaded_images:
            if _is_telegram_photo_compatible(img_item[0]):
                photo_compatible.append(img_item)
            else:
                document_only.append(img_item)

        first_media_msg_id: Optional[int] = None
        caption_sent = False

        if len(photo_compatible) >= 2:
            album_ok, album_first_msg_id = await self._send_media_group_bytes(
                target,
                photo_compatible,
                caption_html=album_caption or None,
            )
            if album_ok:
                first_media_msg_id = album_first_msg_id
                caption_sent = bool(album_caption)
            else:
                self.logger.warning(
                    "sendMediaGroup 失败，逐张降级发送以防丢图 (target=%s, count=%d)",
                    target.name,
                    len(photo_compatible),
                )
                for img_bytes, filename, ctype in photo_compatible:
                    cap = album_caption if (not caption_sent and album_caption) else None
                    item_ok, item_msg_id = await self._send_photo_or_document_bytes(
                        target,
                        img_bytes,
                        filename,
                        ctype,
                        caption_html=cap,
                        reply_to_message_id=first_media_msg_id,
                    )
                    if item_ok:
                        if cap:
                            caption_sent = True
                        if first_media_msg_id is None and item_msg_id is not None:
                            first_media_msg_id = item_msg_id
        elif len(photo_compatible) == 1:
            img_bytes, filename, ctype = photo_compatible[0]
            cap = album_caption or None
            item_ok, item_msg_id = await self._send_photo_or_document_bytes(
                target,
                img_bytes,
                filename,
                ctype,
                caption_html=cap,
            )
            if item_ok:
                if cap:
                    caption_sent = True
                first_media_msg_id = item_msg_id

        for img_bytes, filename, ctype in document_only:
            cap = album_caption if (not caption_sent and album_caption) else None
            doc_ok, doc_msg_id = await self._send_document_bytes(
                target,
                img_bytes,
                filename,
                ctype,
                caption_html=cap,
                reply_to_message_id=first_media_msg_id,
            )
            if doc_ok:
                if cap:
                    caption_sent = True
                if first_media_msg_id is None and doc_msg_id is not None:
                    first_media_msg_id = doc_msg_id

        follow_text = (
            body_html if (caption_sent and body_html) else full_html
        )
        text_ok, _ = await self._send_html_chunks(
            target,
            follow_text,
            reply_markup=keyboard,
            reply_to_message_id=first_media_msg_id,
        )
        return text_ok

    async def send_text(
        self,
        target: TelegramTarget,
        text: str,
        *,
        links: Optional[list[tuple[str, str]]] = None,
    ) -> bool:
        """Send a plain/Markdown text message converted safely to Telegram HTML."""
        html_text = markdown_to_telegram_html(text or "")
        if not html_text:
            return False
        keyboard = _build_inline_keyboard(links=links)
        ok, _ = await self._send_html_chunks(
            target, html_text, reply_markup=keyboard
        )
        return ok

    async def send_system_notification(
        self,
        target: TelegramTarget,
        title: str,
        content: str,
        *,
        local_image_path: Optional[str] = None,
    ) -> bool:
        """Send a system alert/notification, optionally attaching a local image (e.g. QR)."""
        safe_title = html.escape((title or "系统通知").strip(), quote=False)
        header_html = f"<b>{safe_title}</b>"
        body_html = markdown_to_telegram_html(content or "")
        full_html = "\n\n".join(p for p in (header_html, body_html) if p)

        if local_image_path and os.path.isfile(local_image_path):
            try:
                with open(local_image_path, "rb") as f:
                    img_bytes = f.read()
                if img_bytes and len(img_bytes) <= MAX_PHOTO_BYTES:
                    filename = os.path.basename(local_image_path) or "image.png"
                    ctype, _ = mimetypes.guess_type(filename)
                    ctype = ctype or "image/png"

                    if _plain_utf16_len(full_html) <= MAX_CAPTION_LEN:
                        ok, _ = await self._send_photo_bytes(
                            target,
                            img_bytes,
                            filename,
                            ctype,
                            caption_html=full_html,
                        )
                        if ok:
                            return True
                    else:
                        caption = (
                            header_html
                            if _plain_utf16_len(header_html) <= MAX_CAPTION_LEN
                            else split_telegram_html(
                                header_html, max_len=MAX_CAPTION_LEN
                            )[0]
                        )
                        photo_ok, photo_msg_id = await self._send_photo_bytes(
                            target,
                            img_bytes,
                            filename,
                            ctype,
                            caption_html=caption,
                        )
                        if photo_ok:
                            if body_html:
                                body_ok, _ = await self._send_html_chunks(
                                    target,
                                    body_html,
                                    reply_to_message_id=photo_msg_id,
                                )
                                return body_ok
                            return True
            except Exception as exc:
                self.logger.warning(
                    "读取或上传本地系统通知图片失败 (%s)，降级为纯文本: %s",
                    local_image_path,
                    exc,
                )

        ok, _ = await self._send_html_chunks(target, full_html)
        return ok
