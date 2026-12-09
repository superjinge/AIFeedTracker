# -*- coding: utf-8 -*-
"""置顶评论监控回归测试：防止风控熔断、偶发空回包或中途异常导致同一置顶评论重复推送。"""

import asyncio
import logging
import os
import tempfile
import time
import unittest
from typing import Any, Dict, List
from unittest.mock import patch

from services.bilibili_rate_limiter import BilibiliRateLimiter
from services.comment_fetcher import CommentFetcher
from services.feishu_channels import FeishuChannelRegistry
from services.monitor import Creator, JsonState, MonitorService
from services.notifier import NotificationRouter
from services.telegram import TelegramSender


class _FakeRiskError(RuntimeError):
    """模拟 B 站 412 风控异常。"""


class _FakeNotifier:
    supports_rich_payload = True

    def __init__(self) -> None:
        self.cards: List[Dict[str, Any]] = []

    async def send_card_message(
        self,
        influencer,
        platform,
        markdown_content,
        channel=None,
        addition_title="",
        addition_subtitle="",
        **kwargs,
    ) -> bool:
        self.cards.append(
            {
                "influencer": influencer,
                "platform": platform,
                "markdown_content": markdown_content,
                "channel": channel,
                "addition_title": addition_title,
                "kwargs": kwargs,
            }
        )
        return True


def _make_item(did: int, uid: int, oid: int, pub_ts: int) -> Dict[str, Any]:
    return {
        "id_str": str(did),
        "id": did,
        "basic": {"comment_id_str": str(oid), "comment_type": 11},
        "modules": {
            "module_author": {"mid": uid, "name": "笨笨的韭菜", "pub_ts": pub_ts},
            "module_dynamic": {
                "desc": {
                    "text": "真在学习投机做T，这种做好计划的当日一定要出。小仓位尝试就不会太蹑手蹑脚"
                }
            },
        },
    }


def _make_pinned_response(rpid: int, ctime: int, message: str) -> Dict[str, Any]:
    return {
        "upper": {
            "top": {
                "rpid": rpid,
                "rpid_str": str(rpid),
                "ctime": ctime,
                "like": 19,
                "rcount": 42,
                "floor": 24,
                "member": {"mid": 11473291, "uname": "笨笨的韭菜"},
                "content": {"message": message},
            }
        },
        "replies": [],
    }


class TestPinnedCommentDedup(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        fd, path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        self._state_path = path
        self.now = int(time.time())
        self.creator = Creator(
            uid=11473291,
            name="笨笨的韭菜",
            enable_comments=True,
            comment_poll_interval_seconds=0,
            channels=["telegram:default"],
        )

    def tearDown(self) -> None:
        for p in (self._state_path, self._state_path + ".tmp"):
            if os.path.exists(p):
                os.remove(p)

    def _build_service(
        self, *, notifier: Any = None, rate_limiter: Any = None
    ) -> MonitorService:
        svc = MonitorService.__new__(MonitorService)
        svc.logger = logging.getLogger("tests.test_pinned_comment_poll")
        svc.notifier = notifier if notifier is not None else _FakeNotifier()
        svc.feishu_bot = svc.notifier
        svc.feed_config = {"enable_push_quiet_hours": False}
        svc._SCHEDULER_TIMEZONE = "Asia/Shanghai"
        svc.state = JsonState(self._state_path)
        svc.rate_limiter = rate_limiter
        svc.comment_fetcher = CommentFetcher(
            credential=None, rate_limiter=rate_limiter
        )
        return svc

    async def test_circuit_open_does_not_clear_fingerprint_or_repush(self) -> None:
        """H1: 评论接口熔断期间不得清空置顶指纹，恢复后不得重复推送同一置顶评论。"""
        limiter = BilibiliRateLimiter(
            qps=1000.0, circuit_trips=1, circuit_cooldown=0.03
        )
        svc = self._build_service(rate_limiter=limiter)
        item = _make_item(1279679952465166340, 11473291, 418204393, self.now - 3600)
        pinned = _make_pinned_response(
            99887766, self.now - 86400, "有没有专业做T的指导下，这笔今天什么时候卖最优"
        )
        svc.state.set_pinned_comment_fingerprint(
            self.creator.uid, item["id_str"], "99887766"
        )

        with patch("bilibili_api.comment.get_comments", return_value=pinned):
            limiter.record_risk("comments")
            await svc._check_recent_pinned_comments(self.creator, [item])
            self.assertEqual(
                svc.state.get_pinned_comment_fingerprint(
                    self.creator.uid, item["id_str"]
                ),
                "99887766",
            )

            await asyncio.sleep(0.04)
            await svc._check_recent_pinned_comments(self.creator, [item])

        self.assertEqual(len(svc.notifier.cards), 0)

    async def test_circuit_open_on_first_seen_does_not_seed_empty_fingerprint(
        self,
    ) -> None:
        """首次见到动态若恰逢熔断，不得写入空指纹导致恢复后误把旧置顶当新置顶推送。"""
        limiter = BilibiliRateLimiter(
            qps=1000.0, circuit_trips=1, circuit_cooldown=0.03
        )
        svc = self._build_service(rate_limiter=limiter)
        item = _make_item(1279679952465166340, 11473291, 418204393, self.now - 3600)
        pinned = _make_pinned_response(99887766, self.now - 86400, "原有置顶评论")

        with patch("bilibili_api.comment.get_comments", return_value=pinned):
            limiter.record_risk("comments")
            await svc._check_recent_pinned_comments(self.creator, [item])
            self.assertIsNone(
                svc.state.get_pinned_comment_fingerprint(
                    self.creator.uid, item["id_str"]
                )
            )

            await asyncio.sleep(0.04)
            await svc._check_recent_pinned_comments(self.creator, [item])

        self.assertEqual(
            svc.state.get_pinned_comment_fingerprint(self.creator.uid, item["id_str"]),
            "99887766",
        )
        self.assertEqual(len(svc.notifier.cards), 0)

    async def test_transient_empty_response_does_not_repush_same_pinned_comment(
        self,
    ) -> None:
        """H2: B 站偶发返回缺少 top/upper 的空包后恢复，不得重复推送同一 rpid。"""
        svc = self._build_service(rate_limiter=None)
        item = _make_item(101, 11473291, 401, self.now - 3600)
        pinned = _make_pinned_response(99887766, self.now - 86400, "原有置顶评论")
        svc.state.set_pinned_comment_fingerprint(self.creator.uid, "101", "99887766")

        responses = iter([{"replies": [], "upper": {}}, pinned])
        with patch(
            "bilibili_api.comment.get_comments",
            side_effect=lambda **kwargs: next(responses),
        ):
            await svc._check_recent_pinned_comments(self.creator, [item])
            self.assertEqual(
                svc.state.get_pinned_comment_fingerprint(self.creator.uid, "101"),
                "99887766",
            )
            await svc._check_recent_pinned_comments(self.creator, [item])

        self.assertEqual(len(svc.notifier.cards), 0)

    async def test_new_pinned_rpid_still_pushes_after_empty_or_replacement(
        self,
    ) -> None:
        """更换为新的置顶评论 rpid（包括中间经历无置顶）仍须正常推送一次。"""
        svc = self._build_service(rate_limiter=None)
        item = _make_item(102, 11473291, 402, self.now - 3600)
        new_pinned = _make_pinned_response(22334455, self.now - 60, "新的置顶评论")
        svc.state.set_pinned_comment_fingerprint(self.creator.uid, "102", "99887766")

        responses = iter([{"replies": [], "upper": {}}, new_pinned, new_pinned])
        with patch(
            "bilibili_api.comment.get_comments",
            side_effect=lambda **kwargs: next(responses),
        ):
            await svc._check_recent_pinned_comments(self.creator, [item])
            await svc._check_recent_pinned_comments(self.creator, [item])
            await svc._check_recent_pinned_comments(self.creator, [item])

        self.assertEqual(len(svc.notifier.cards), 1)
        self.assertIn("新的置顶评论", svc.notifier.cards[0]["markdown_content"])
        self.assertEqual(
            svc.state.get_pinned_comment_fingerprint(self.creator.uid, "102"),
            "22334455",
        )

    async def test_mid_loop_exception_persists_already_pushed_fingerprint(self) -> None:
        """H3: 第 1 条动态推送成功后第 2 条抛 412，仍须将第 1 条指纹落盘防止重启重推。"""
        svc = self._build_service(rate_limiter=None)
        it1 = _make_item(201, 11473291, 501, self.now - 1800)
        it2 = _make_item(202, 11473291, 502, self.now - 3600)
        svc.state.set_pinned_comment_fingerprint(self.creator.uid, "201", "")
        svc.state.save()

        async def fake_get_comments(**kwargs):
            if kwargs["oid"] == 501:
                return _make_pinned_response(777888, self.now - 60, "刚置顶的评论")
            raise _FakeRiskError("网络错误，状态码：412")

        with patch("bilibili_api.comment.get_comments", side_effect=fake_get_comments):
            with self.assertRaises(_FakeRiskError):
                await svc._check_recent_pinned_comments(self.creator, [it1, it2])

        self.assertEqual(len(svc.notifier.cards), 1)
        reloaded = JsonState(self._state_path)
        self.assertEqual(
            reloaded.get_pinned_comment_fingerprint(self.creator.uid, "201"),
            "777888",
        )

    async def test_e2e_telegram_pushes_pinned_comment_once_across_412_and_circuit_open(
        self,
    ) -> None:
        """端到端链路（含 NotificationRouter + TelegramSender）：412 熔断恢复后 Telegram 只收到 1 条。"""
        registry = FeishuChannelRegistry(
            {
                "defaults": {
                    "content": "telegram:default",
                    "alert": "telegram:default",
                },
                "telegram": {
                    "default": {
                        "bot_token": "<REDACTED>",
                        "chat_id": "-1001234567890",
                    }
                },
            }
        )
        sent_texts: List[str] = []
        tg = TelegramSender()

        async def fake_api_call(
            target, method, *, json_payload=None, form_data_factory=None
        ):
            if method == "sendMessage" and json_payload:
                sent_texts.append(json_payload["text"])
            return True, {"message_id": len(sent_texts)}, None

        tg._api_call = fake_api_call  # type: ignore[method-assign]
        router = NotificationRouter(registry=registry, telegram_sender=tg)
        limiter = BilibiliRateLimiter(
            qps=1000.0,
            concurrency=2,
            backoff_base=0.01,
            backoff_max=0.05,
            circuit_trips=3,
            circuit_cooldown=0.04,
        )
        svc = self._build_service(notifier=router, rate_limiter=limiter)
        item = _make_item(1279679952465166340, 11473291, 418204393, self.now - 3600)
        pinned = _make_pinned_response(
            99887766, self.now - 86400, "有没有专业做T的指导下，这笔今天什么时候卖最优"
        )

        outcomes = iter(
            [
                {"upper": {}, "replies": []},
                pinned,
                _FakeRiskError("网络错误，状态码：412"),
                _FakeRiskError("网络错误，状态码：412"),
                _FakeRiskError("网络错误，状态码：412"),
                pinned,
            ]
        )

        async def fake_get_comments(**kwargs):
            nxt = next(outcomes)
            if isinstance(nxt, BaseException):
                raise nxt
            return nxt

        with patch("bilibili_api.comment.get_comments", side_effect=fake_get_comments):
            # 首次初始化（无置顶）-> 出现置顶（推 1 次）
            await svc._check_recent_pinned_comments(self.creator, [item])
            await svc._check_recent_pinned_comments(self.creator, [item])
            # 连续 3 次 412 触发熔断
            for _ in range(3):
                try:
                    await svc._check_recent_pinned_comments(self.creator, [item])
                except _FakeRiskError:
                    pass
            # 熔断期间轮询
            await svc._check_recent_pinned_comments(self.creator, [item])
            # 等待熔断冷却并恢复轮询
            await asyncio.sleep(0.05)
            await svc._check_recent_pinned_comments(self.creator, [item])

        self.assertEqual(len(sent_texts), 1)
        self.assertIn("置顶评论更新", sent_texts[0])
        self.assertIn("有没有专业做T的指导下", sent_texts[0])


if __name__ == "__main__":
    unittest.main()
