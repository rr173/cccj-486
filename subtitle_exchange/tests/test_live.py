"""直播房间服务级单元测试（内存/临时 SQLite，不经 HTTP）。

覆盖：房间开设、连续序号乱序接收、幂等重送、同序号不同内容拒绝、
校对单调性与已校对范围保护、切点安排/改派边界、确认分段与快照截取、
观众游标分页稳定性。
"""

from __future__ import annotations

import os
import tempfile
import unittest

from subtitle_exchange.admin import AdminService
from subtitle_exchange.db import init_db
from subtitle_exchange.errors import NotFound, ValidationError
from subtitle_exchange.live import (
    AlreadyConfirmed,
    ConfirmedRangeLocked,
    ConfirmIdConflict,
    LiveError,
    LiveService,
    LiveSiteStore,
    ProofreadMissing,
    RoomHallForbidden,
)


class LiveTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = init_db(os.path.join(self.tmp.name, "platform.db"))
        admin = AdminService(self.db)
        admin.register_site("hall-a", "tok-a", "东巷会堂")
        admin.register_site("hall-b", "tok-b", "西巷会堂")
        admin.register_site("hall-c", "tok-c", "备用会堂")
        admin.create_work("W-1", "邻里讲座")
        self.live = LiveService(self.db)
        self.live.create_room("LR-1", "W-1", ["hall-a", "hall-b", "hall-c"], "hall-a")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def submit(self, room: str, site: str, *ops: dict) -> dict:
        return self.live.submit_ops(room, site, list(ops))

    def up(self, seq: int, cue: str, s: int, e: int, text: str = "t") -> dict:
        return {"seq": seq, "kind": "upsert", "cue_id": cue,
                "start_ms": s, "end_ms": e, "text": text}

    def dele(self, seq: int, cue: str) -> dict:
        return {"seq": seq, "kind": "delete", "cue_id": cue}

    def proof(self, seq: int, upto: int) -> dict:
        return {"seq": seq, "kind": "proofread", "upto_ms": upto}


class TestRoom(LiveTestBase):
    def test_create_room_requires_existing_work(self):
        with self.assertRaises(NotFound):
            self.live.create_room("LR-X", "W-NOPE", ["hall-a"], "hall-a")

    def test_create_room_requires_registered_halls(self):
        with self.assertRaises(ValidationError):
            self.live.create_room("LR-X", "W-1", ["hall-a", "ghost"], "hall-a")

    def test_initial_hall_must_be_member(self):
        with self.assertRaises(ValidationError):
            self.live.create_room("LR-X", "W-1", ["hall-a"], "hall-b")

    def test_same_work_multiple_rooms_independent(self):
        self.live.create_room("LR-2", "W-1", ["hall-a", "hall-b"], "hall-b")
        self.live.schedule_switch("LR-1", 5000, "hall-b")
        r1 = self.live.get_room("LR-1")
        r2 = self.live.get_room("LR-2")
        self.assertEqual(r1["switches"], [{"at_ms": 5000, "site_id": "hall-b"}])
        self.assertEqual(r2["switches"], [])
        self.assertEqual(r2["initial_hall"], "hall-b")

    def test_create_room_idempotent_same_config(self):
        room = self.live.create_room("LR-1", "W-1", ["hall-a", "hall-b", "hall-c"], "hall-a")
        self.assertEqual(room["room_id"], "LR-1")
        with self.assertRaises(LiveError):
            self.live.create_room("LR-1", "W-1", ["hall-a", "hall-b"], "hall-b")


class TestOpsOrdering(LiveTestBase):
    def test_out_of_order_buffered_then_applied_in_order(self):
        # 先发 seq2（替换），再发 seq1（原始）：最终应按序处理，v2 生效
        r2 = self.submit("LR-1", "hall-a", self.up(2, "c1", 0, 4000, "v2"))
        self.assertEqual(r2["results"][0]["status"], "queued")
        r1 = self.submit("LR-1", "hall-a", self.up(1, "c1", 0, 4000, "v1"))
        self.assertEqual(r1["results"][0]["status"], "applied")
        cues = self.live.list_draft_cues("LR-1", "hall-a")
        self.assertEqual(len(cues), 1)
        self.assertEqual(cues[0]["text"], "v2")
        self.assertEqual(cues[0]["updated_seq"], 2)

    def test_proofread_waits_for_predecessors(self):
        # 校对声明 seq3 在 seq1/seq2 齐全前不被承认
        r = self.submit("LR-1", "hall-a", self.proof(3, 9000))
        self.assertEqual(r["results"][0]["status"], "queued")
        self.assertEqual(self.live.get_room("LR-1")["proofread_upto"].get("hall-a"), None)
        self.submit("LR-1", "hall-a", self.up(2, "c2", 4000, 8000, "x"))
        self.assertEqual(self.live.get_room("LR-1")["proofread_upto"].get("hall-a"), None)
        self.submit("LR-1", "hall-a", self.up(1, "c1", 0, 4000, "y"))
        self.assertEqual(self.live.get_room("LR-1")["proofread_upto"]["hall-a"], 9000)

    def test_idempotent_resend_same_content(self):
        self.submit("LR-1", "hall-a", self.up(1, "c1", 0, 4000, "v1"))
        again = self.submit("LR-1", "hall-a", self.up(1, "c1", 0, 4000, "v1"))
        self.assertEqual(again["results"][0]["status"], "applied")
        self.assertTrue(again["results"][0]["idempotent_replay"])
        self.assertEqual(len(self.live.list_ops("LR-1", "hall-a")), 1)

    def test_same_seq_different_content_rejected_and_queryable(self):
        self.submit("LR-1", "hall-a", self.up(1, "c1", 0, 4000, "v1"))
        resp = self.submit("LR-1", "hall-a", self.up(1, "c1", 0, 4000, "DIFFERENT"))
        self.assertEqual(resp["http_status"], 409)
        self.assertEqual(resp["results"][0]["status"], "seq_conflict")
        conflicts = self.live.list_seq_conflicts("LR-1")
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["seq"], 1)
        # 原内容未被覆盖
        self.assertEqual(self.live.list_draft_cues("LR-1", "hall-a")[0]["text"], "v1")

    def test_proofread_monotonic(self):
        self.submit("LR-1", "hall-a", self.proof(1, 8000))
        r = self.submit("LR-1", "hall-a", self.proof(2, 5000))
        self.assertEqual(r["results"][0]["status"], "rejected")
        self.assertIn("proofread_regress", r["results"][0]["reason"])
        # 后续序号仍可继续处理
        r2 = self.submit("LR-1", "hall-a", self.proof(3, 9000))
        self.assertEqual(r2["results"][0]["status"], "applied")
        self.assertEqual(self.live.get_room("LR-1")["proofread_upto"]["hall-a"], 9000)

    def test_proofread_range_protection(self):
        self.submit("LR-1", "hall-a",
                    self.up(1, "c1", 0, 4000, "a"),
                    self.up(2, "c2", 4000, 8000, "b"),
                    self.proof(3, 6000))
        # 替换已校对范围内的字幕 -> 拒绝
        r = self.submit("LR-1", "hall-a", self.up(4, "c1", 0, 4000, "CHANGED"))
        self.assertEqual(r["results"][0]["status"], "rejected")
        self.assertIn("proofread_range_locked", r["results"][0]["reason"])
        # 删除已校对范围内的字幕 -> 拒绝
        r = self.submit("LR-1", "hall-a", self.dele(5, "c1"))
        self.assertEqual(r["results"][0]["status"], "rejected")
        # 把范围外字幕移入范围内 -> 拒绝（新位置 start<水位）
        r = self.submit("LR-1", "hall-a", self.up(6, "c2", 1000, 5000, "moved"))
        self.assertEqual(r["results"][0]["status"], "rejected")
        # 新字幕进入已校对范围 -> 拒绝
        r = self.submit("LR-1", "hall-a", self.up(7, "c9", 2000, 3000, "new"))
        self.assertEqual(r["results"][0]["status"], "rejected")
        # 范围外操作正常
        r = self.submit("LR-1", "hall-a", self.up(8, "c3", 6000, 9000, "ok"))
        self.assertEqual(r["results"][0]["status"], "applied")
        texts = {c["cue_id"]: c["text"] for c in self.live.list_draft_cues("LR-1", "hall-a")}
        self.assertEqual(texts, {"c1": "a", "c2": "b", "c3": "ok"})
        # 拒绝结果可查询
        rejected = self.live.list_ops("LR-1", "hall-a", status="rejected")
        self.assertEqual([op["seq"] for op in rejected], [4, 5, 6, 7])

    def test_delete_then_readd_outside_proofread(self):
        self.submit("LR-1", "hall-a",
                    self.up(1, "c1", 0, 4000, "a"),
                    self.dele(2, "c1"),
                    self.up(3, "c1", 5000, 8000, "a2"))
        cues = self.live.list_draft_cues("LR-1", "hall-a")
        self.assertEqual(len(cues), 1)
        self.assertEqual((cues[0]["start_ms"], cues[0]["text"]), (5000, "a2"))

    def test_non_member_site_forbidden(self):
        with self.assertRaises(RoomHallForbidden):
            self.live.submit_ops("LR-1", "hall-z", [self.up(1, "c1", 0, 1, "x")])


class TestSwitches(LiveTestBase):
    def test_reassign_keeps_other_switches(self):
        self.live.schedule_switch("LR-1", 10000, "hall-b")
        self.live.schedule_switch("LR-1", 20000, "hall-c")
        r = self.live.schedule_switch("LR-1", 20000, "hall-a")  # 改派
        self.assertTrue(r["reassigned"])
        switches = self.live.get_room("LR-1")["switches"]
        self.assertEqual(switches, [{"at_ms": 10000, "site_id": "hall-b"},
                                    {"at_ms": 20000, "site_id": "hall-a"}])

    def test_switch_same_point_same_hall_idempotent(self):
        self.live.schedule_switch("LR-1", 10000, "hall-b")
        r = self.live.schedule_switch("LR-1", 10000, "hall-b")
        self.assertTrue(r["idempotent_replay"])

    def test_switch_requires_room_hall(self):
        with self.assertRaises(RoomHallForbidden):
            self.live.schedule_switch("LR-1", 1000, "hall-z")


class TestConfirmation(LiveTestBase):
    def _setup_basic(self):
        self.live.schedule_switch("LR-1", 10000, "hall-b")
        self.live.schedule_switch("LR-1", 20000, "hall-a")
        self.submit("LR-1", "hall-a",
                    self.up(1, "a1", 0, 4000, "甲一"),
                    self.up(2, "a2", 8000, 12000, "甲二跨切点"),   # 跨交接点
                    self.proof(3, 10000))
        self.submit("LR-1", "hall-b",
                    self.up(1, "b1", 10000, 16000, "乙一"),
                    self.proof(2, 20000))
        self.submit("LR-1", "hall-a",
                    self.up(4, "a3", 22000, 27000, "甲三跨批次"),  # 跨批次边界
                    self.proof(5, 25000))

    def test_confirm_requires_proofread_per_segment(self):
        self.live.schedule_switch("LR-1", 10000, "hall-b")
        self.submit("LR-1", "hall-a", self.proof(1, 10000))
        # hall-b 完全没校对（即使它没有任何字幕，也必须确认空段）
        with self.assertRaises(ProofreadMissing) as ctx:
            self.live.confirm("LR-1", "CF-1", 20000)
        missing = ctx.exception.missing
        self.assertEqual(missing, [{"site_id": "hall-b", "start_ms": 10000,
                                    "end_ms": 20000, "proofread_upto": 0}])
        # 观众可读进度保持原样
        self.assertEqual(self.live.get_room("LR-1")["confirmed_to"], 0)
        self.assertEqual(self.live.feed("LR-1", None, 10)["batches"], [])

    def test_confirm_atomic_segments_and_clipping(self):
        self._setup_basic()
        batch = self.live.confirm("LR-1", "CF-1", 25000)
        self.assertEqual(batch["from_ms"], 0)
        self.assertEqual(batch["to_ms"], 25000)
        self.assertEqual(batch["segments"], [
            {"start_ms": 0, "end_ms": 10000, "site_id": "hall-a"},
            {"start_ms": 10000, "end_ms": 20000, "site_id": "hall-b"},
            {"start_ms": 20000, "end_ms": 25000, "site_id": "hall-a"},
        ])
        cues = {(c["cue_id"], c["start_ms"], c["end_ms"], c["site_id"]) for c in batch["cues"]}
        self.assertEqual(cues, {
            ("a1", 0, 4000, "hall-a"),
            ("a2", 8000, 10000, "hall-a"),    # 跨切点：截到段末 10000
            ("b1", 10000, 16000, "hall-b"),   # 乙一段只见乙的字幕
            ("a3", 22000, 25000, "hall-a"),   # 跨批次边界：截到 25000
        })
        self.assertEqual(self.live.get_room("LR-1")["confirmed_to"], 25000)

    def test_confirm_idempotent_replay_returns_original_batch(self):
        self._setup_basic()
        first = self.live.confirm("LR-1", "CF-1", 25000)
        again = self.live.confirm("LR-1", "CF-1", 25000)
        self.assertTrue(again["idempotent_replay"])
        self.assertEqual(again["cues"], first["cues"])
        self.assertEqual(again["created_at"], first["created_at"])
        with self.assertRaises(ConfirmIdConflict):
            self.live.confirm("LR-1", "CF-1", 30000)

    def test_confirm_must_advance(self):
        self._setup_basic()
        self.live.confirm("LR-1", "CF-1", 25000)
        with self.assertRaises(AlreadyConfirmed):
            self.live.confirm("LR-1", "CF-2", 20000)

    def test_confirmed_range_cannot_be_reassigned(self):
        self._setup_basic()
        self.live.confirm("LR-1", "CF-1", 25000)
        with self.assertRaises(ConfirmedRangeLocked):
            self.live.schedule_switch("LR-1", 5000, "hall-c")
        with self.assertRaises(ConfirmedRangeLocked):
            self.live.schedule_switch("LR-1", 10000, "hall-c")
        # 未确认区间仍可安排
        r = self.live.schedule_switch("LR-1", 30000, "hall-c")
        self.assertTrue(r["ok"])

    def test_snapshot_immutable_after_late_changes(self):
        self._setup_basic()
        batch = self.live.confirm("LR-1", "CF-1", 25000)
        # 站点补传新草稿、导播改派未确认区间 —— 已确认批次不变
        self.submit("LR-1", "hall-a", self.up(6, "a9", 26000, 28000, "后补"))
        self.live.schedule_switch("LR-1", 26000, "hall-c")
        feed = self.live.feed("LR-1", None, 10)
        self.assertEqual(len(feed["batches"]), 1)
        self.assertEqual(feed["batches"][0]["cues"], batch["cues"])
        self.assertEqual(feed["batches"][0]["segments"], batch["segments"])


class TestFeed(LiveTestBase):
    def test_cursor_pagination_and_empty_batch(self):
        self.submit("LR-1", "hall-a",
                    self.up(1, "a1", 0, 4000, "甲一"),
                    self.proof(2, 10000))
        self.live.confirm("LR-1", "CF-1", 10000)
        # 第二段无字幕：仍需校对声明，确认后空批次也能推进游标
        self.submit("LR-1", "hall-a", self.proof(3, 20000))
        self.live.confirm("LR-1", "CF-2", 20000)

        page1 = self.live.feed("LR-1", None, 1)
        self.assertEqual(len(page1["batches"]), 1)
        self.assertEqual(page1["batches"][0]["confirm_id"], "CF-1")
        self.assertTrue(page1["has_more"])
        page2 = self.live.feed("LR-1", page1["next_cursor"], 1)
        self.assertEqual(page2["batches"][0]["confirm_id"], "CF-2")
        self.assertEqual(page2["batches"][0]["cues"], [])  # 空批次
        self.assertFalse(page2["has_more"])
        # 游标到头后稳定
        page3 = self.live.feed("LR-1", page2["next_cursor"], 1)
        self.assertEqual(page3["batches"], [])
        self.assertEqual(page3["next_cursor"], page2["next_cursor"])
        # 观众重连：从头再读结果一致
        refetch = self.live.feed("LR-1", None, 10)
        self.assertEqual([b["confirm_id"] for b in refetch["batches"]], ["CF-1", "CF-2"])

    def test_feed_unknown_room(self):
        with self.assertRaises(NotFound):
            self.live.feed("LR-NOPE", None, 5)


class TestSiteStore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = init_db(os.path.join(self.tmp.name, "site.db"))
        self.store = LiveSiteStore(self.db)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_enqueue_auto_seq_and_local_mirror(self):
        r1 = self.store.enqueue("LR-1", {"kind": "upsert", "cue_id": "c1",
                                         "start_ms": 0, "end_ms": 4000, "text": "你好"}, None)
        r2 = self.store.enqueue("LR-1", {"kind": "proofread", "upto_ms": 5000}, None)
        self.assertEqual((r1["seq"], r2["seq"]), (1, 2))
        state = self.store.local_state("LR-1")
        self.assertEqual(state["proofread_upto"], 5000)
        self.assertEqual(state["next_seq"], 3)
        self.assertEqual(state["cues"][0]["text"], "你好")
        # 本地状态在“重启”（新建连接）后仍在
        store2 = LiveSiteStore(self.db)
        self.assertEqual(store2.local_state("LR-1")["cues"][0]["cue_id"], "c1")
        self.assertEqual(len(store2.pending("LR-1")), 2)

    def test_enqueue_explicit_seq_conflict(self):
        self.store.enqueue("LR-1", {"kind": "proofread", "upto_ms": 100}, 7)
        with self.assertRaises(LiveError):
            self.store.enqueue("LR-1", {"kind": "proofread", "upto_ms": 200}, 7)

    def test_enqueue_invalid_op_rejected_locally(self):
        with self.assertRaises(ValidationError):
            self.store.enqueue("LR-1", {"kind": "upsert", "cue_id": "c",
                                        "start_ms": 5000, "end_ms": 1000, "text": "x"}, None)


if __name__ == "__main__":
    unittest.main()
