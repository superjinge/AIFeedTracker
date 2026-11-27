# -*- coding: utf-8 -*-
"""评论轮询：多博主应各自独立推送。"""

import logging
import os
import tempfile
import time
import unittest
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock

from bilibili_api.comment import CommentResourceType

from services.monitor import Creator, JsonState, MonitorService


class _FakeFeishuBot:
    def __init__(self):
        self.cards: List[Dict[str, Any]] = []

    async def send_card_message(
        self,
        influencer,
        platform,
        markdown_content,
        channel=None,
        addition_title="",
        addition_subtitle="",
    ):
        self.cards.append(
            {
                "influencer": influencer,
                "platform": platform,
                "markdown_content": markdown_content,
                "channel": channel,
                "addition_title": addition_title,
            }
        )
        return True


class _FakeCommentFetcher:
    def __init__(self, comments_by_oid: Dict[int, List[Dict[str, Any]]]):
        self.comments_by_oid = comments_by_oid
        self.calls: List[Dict[str, Any]] = []

    async def fetch_recent_comments_by_oid(
        self, oid: int, type_, page_index: int = 1
    ) -> List[Dict[str, Any]]:
        self.calls.append({"oid": oid, "type": type_, "page_index": page_index})
        if page_index > 1:
            return []
        return list(self.comments_by_oid.get(int(oid), []))

    async def fetch_comment_by_rpid(self, **kwargs):
        return None

    def format_comment_for_display(self, comm: Dict[str, Any]) -> str:
        return comm.get("content", {}).get("message", "")


def _make_comment(uid: int, rpid: int, ctime: int, message: str) -> Dict[str, Any]:
    return {
        "rpid": rpid,
        "rpid_str": str(rpid),
        "ctime": ctime,
        "member": {"mid": uid, "uname": f"up-{uid}"},
        "content": {"message": message},
        "like": 0,
        "rcount": 0,
    }


def _make_item(
    did: int,
    uid: int,
    oid: int,
    comment_type: Any = 17,
    pub_ts: Optional[int] = None,
    comment_id_str: Any = None,
) -> Dict[str, Any]:
    if comment_id_str is None:
        comment_id_str = str(oid)
    return {
        "id_str": str(did),
        "id": did,
        "basic": {
            "comment_id_str": comment_id_str,
            "comment_type": comment_type,
        },
        "modules": {
            "module_author": {
                "mid": uid,
                "name": f"up-{uid}",
                "pub_ts": pub_ts if pub_ts is not None else int(time.time()),
            },
            "module_dynamic": {"desc": {"text": f"dynamic-{did}"}},
        },
    }


class TestCommentPollMultiCreator(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.svc = MonitorService.__new__(MonitorService)
        self.svc.logger = logging.getLogger("tests.test_comment_poll")
        self.svc.feishu_bot = _FakeFeishuBot()
        self.svc.feed_config = {"enable_push_quiet_hours": False}
        self.svc._SCHEDULER_TIMEZONE = "Asia/Shanghai"
        fd, path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        self._state_path = path
        self.svc.state = JsonState(path)

    def tearDown(self):
        if os.path.exists(self._state_path):
            os.remove(self._state_path)
        tmp = self._state_path + ".tmp"
        if os.path.exists(tmp):
            os.remove(tmp)

    def _creator(self, uid: int, name: str) -> Creator:
        return Creator(
            uid=uid,
            name=name,
            enable_comments=True,
            comment_poll_interval_seconds=0,
            comment_length_min=10,
            feishu_channel="app:default",
        )

    async def _run_loop_body(self, creators: List[Creator]) -> None:
        """复现 _comment_poll_loop 单轮对 enable_comments 博主的处理。"""
        comment_creators = [c for c in creators if c.enable_comments]
        for creator in comment_creators:
            data = await self.svc.fetch_user_space_dynamics(creator.uid, 20)
            items = data.get("data", {}).get("items", [])
            if not items:
                continue
            await self.svc._poll_creator_comments(creator, items)

    async def test_loop_pushes_new_comments_for_every_enabled_creator(self):
        """用户症状：多个博主开了评论，却只收到其中一个。

        三个博主各有一条近期动态 + 一条足够长的博主新评论时，应各推一张卡片。
        """
        now = int(time.time())
        specs = [
            (322005137, "史诗级韭菜", 101, 1001),
            (11473291, "笨笨的韭菜", 102, 1002),
            (260581706, "TeranceJiang", 103, 1003),
        ]
        items_by_uid: Dict[int, List[Dict[str, Any]]] = {}
        comments_by_oid: Dict[int, List[Dict[str, Any]]] = {}
        creators: List[Creator] = []
        for uid, name, did, oid in specs:
            creators.append(self._creator(uid, name))
            items_by_uid[uid] = [_make_item(did, uid, oid, pub_ts=now)]
            self.svc.state.set_comment_poll_state(
                uid,
                0.0,
                {f"{oid}:17": {"last_seen_rpid": "1", "last_seen_ctime": now - 60}},
            )
            comments_by_oid[oid] = [
                _make_comment(uid, rpid=99, ctime=now, message="这是一条足够长的博主评论内容")
            ]

        self.svc.comment_fetcher = _FakeCommentFetcher(comments_by_oid)
        self.svc.fetch_user_space_dynamics = AsyncMock(
            side_effect=lambda uid, limit_recent=20: {
                "code": 0,
                "data": {"items": items_by_uid[int(uid)]},
            }
        )

        await self._run_loop_body(creators)

        names = [c["influencer"] for c in self.svc.feishu_bot.cards]
        self.assertEqual(
            names,
            ["史诗级韭菜", "笨笨的韭菜", "TeranceJiang"],
            f"只推到了 {names}，用户症状就是多博主开评论却只收到其中一个",
        )
        self.assertTrue(
            all(c["addition_title"] == "博主新评论" for c in self.svc.feishu_bot.cards)
        )

    async def test_loop_skips_creator_with_empty_space_feed(self):
        now = int(time.time())
        a = self._creator(1, "A")
        b = self._creator(2, "B")
        self.svc.state.set_comment_poll_state(
            2, 0.0, {"200:17": {"last_seen_rpid": "1", "last_seen_ctime": now - 60}}
        )
        self.svc.comment_fetcher = _FakeCommentFetcher(
            {200: [_make_comment(2, 99, now, "这是一条足够长的博主评论内容")]}
        )
        self.svc.fetch_user_space_dynamics = AsyncMock(
            side_effect=lambda uid, limit_recent=20: {
                "code": 0,
                "data": {"items": [] if uid == 1 else [_make_item(20, 2, 200, pub_ts=now)]},
            }
        )
        await self._run_loop_body([a, b])
        self.assertEqual([c["influencer"] for c in self.svc.feishu_bot.cards], ["B"])

    def test_thread_info_drops_unmapped_comment_type(self):
        item = _make_item(1, 1, 9, comment_type=4)
        self.assertIsNone(self.svc._get_comment_thread_info(item))

    def test_thread_info_drops_int_comment_id_str(self):
        item = _make_item(1, 1, 9, comment_id_str=9)
        self.assertIsNone(self.svc._get_comment_thread_info(item))

    async def test_comment_on_fetched_dynamic_older_than_24h_is_still_pushed(self):
        """久未发新动态的博主仍会在旧动态下评论，窗口内 0 条时应回填已拉取动态。"""
        now = int(time.time())
        uid, oid, did = 260581706, 48377407, 1197083380569604101
        creator = self._creator(uid, "TeranceJiang")
        item = _make_item(did, uid, oid, comment_type=17, pub_ts=now - 48 * 3600)
        self.svc.state.set_comment_poll_state(
            uid,
            0.0,
            {f"{oid}:17": {"last_seen_rpid": "1", "last_seen_ctime": now - 3600}},
        )
        self.svc.comment_fetcher = _FakeCommentFetcher(
            {oid: [_make_comment(uid, 99, now, "这是一条足够长的博主评论内容")]}
        )
        self.svc.fetch_user_space_dynamics = AsyncMock(
            return_value={"code": 0, "data": {"items": [item]}}
        )
        await self._run_loop_body([creator])
        self.assertEqual(
            [c["influencer"] for c in self.svc.feishu_bot.cards],
            ["TeranceJiang"],
            "24h 窗口把已拉取到的旧动态整段丢掉，多博主开评论时就会只剩最近还在发动态的那一个",
        )

    async def test_backfills_older_dynamic_when_in_window_slots_remain(self):
        now = int(time.time())
        uid = 11473291
        creator = self._creator(uid, "笨笨的韭菜")
        recent = _make_item(1, uid, 11, pub_ts=now)
        old = _make_item(2, uid, 22, pub_ts=now - 48 * 3600)
        self.svc.state.set_comment_poll_state(
            uid,
            0.0,
            {
                "11:17": {"last_seen_rpid": "1", "last_seen_ctime": now - 60},
                "22:17": {"last_seen_rpid": "1", "last_seen_ctime": now - 60},
            },
        )
        self.svc.comment_fetcher = _FakeCommentFetcher(
            {
                11: [],
                22: [_make_comment(uid, 99, now, "这是一条足够长的博主评论内容")],
            }
        )
        self.svc.fetch_user_space_dynamics = AsyncMock(
            return_value={"code": 0, "data": {"items": [recent, old]}}
        )
        await self._run_loop_body([creator])
        self.assertEqual(
            [c["influencer"] for c in self.svc.feishu_bot.cards],
            ["笨笨的韭菜"],
        )

    async def test_loop_pushes_all_creators_when_only_one_posted_today(self):
        now = int(time.time())
        specs = [
            (322005137, "史诗级韭菜", 101, 1001, now - 3600),
            (11473291, "笨笨的韭菜", 102, 1002, now - 3600),
            (260581706, "TeranceJiang", 103, 1003, now - 180 * 86400),
        ]
        items_by_uid: Dict[int, List[Dict[str, Any]]] = {}
        comments_by_oid: Dict[int, List[Dict[str, Any]]] = {}
        creators: List[Creator] = []
        for uid, name, did, oid, pub_ts in specs:
            creators.append(self._creator(uid, name))
            items_by_uid[uid] = [_make_item(did, uid, oid, pub_ts=pub_ts)]
            self.svc.state.set_comment_poll_state(
                uid,
                0.0,
                {f"{oid}:17": {"last_seen_rpid": "1", "last_seen_ctime": now - 60}},
            )
            comments_by_oid[oid] = [
                _make_comment(uid, 99, now, "这是一条足够长的博主评论内容")
            ]
        self.svc.comment_fetcher = _FakeCommentFetcher(comments_by_oid)
        self.svc.fetch_user_space_dynamics = AsyncMock(
            side_effect=lambda uid, limit_recent=20: {
                "code": 0,
                "data": {"items": items_by_uid[int(uid)]},
            }
        )
        await self._run_loop_body(creators)
        self.assertEqual(
            [c["influencer"] for c in self.svc.feishu_bot.cards],
            ["史诗级韭菜", "笨笨的韭菜", "TeranceJiang"],
        )

    def test_thread_info_accepts_mapped_types(self):
        for ctype, expected in (
            (1, CommentResourceType.VIDEO),
            (11, CommentResourceType.DYNAMIC_DRAW),
            (12, CommentResourceType.ARTICLE),
            (17, CommentResourceType.DYNAMIC),
        ):
            item = _make_item(1, 1, 9, comment_type=ctype)
            self.assertEqual(self.svc._get_comment_thread_info(item), (9, expected))


if __name__ == "__main__":
    unittest.main()
