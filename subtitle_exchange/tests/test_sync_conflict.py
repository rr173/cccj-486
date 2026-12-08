"""同步/冲突/审核锁定/旧回放抵抗 的持久化测试（含“重启”= 重新打开同一 SQLite）。"""
import json
import os
import tempfile
import unittest

from subtitle_exchange.admin import AdminService
from subtitle_exchange.db import init_db
from subtitle_exchange.errors import ConflictLocked
from subtitle_exchange.ingest import edit_op
from subtitle_exchange.sync import SyncService


def segment_op(key="seg-1", text="原文底稿", site="hall-a", role="source",
               rid=None, work="W1", start=0, end=1000):
    return {
        "op_id": f"op-{key}-{role}", "kind": "segment", "work_id": work,
        "segment_key": key, "seq": 1, "overlap_reason": None,
        "timing": {"time_basis": "ms", "fps": None, "start_frame": None, "end_frame": None,
                   "start_ms_exact": str(start), "end_ms_exact": str(end),
                   "pub_start_ms": start, "pub_end_ms": end, "rounding": "half_up"},
        "tracks": [{
            "track_role": role, "lang": "zh" if role == "source" else "en",
            "text": text, "speaker": None, "translator_id": "T1" if role == "translation" else None,
            "revision_id": rid or f"{site}:{key}:{role}:base",
            "parent_revision_id": None, "site_id": site,
        }],
    }


class TestConflictLock(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="subx-test-")
        self.db_path = os.path.join(self.tmp, "t.db")
        self.db = init_db(self.db_path)
        self.svc = SyncService(self.db)
        self.admin = AdminService(self.db)
        self.admin.create_work("W1", "测试作品")

    def _reopen(self):
        # 模拟进程重启：丢弃内存中的一切，重新打开同一个 SQLite 文件
        self.db = init_db(self.db_path)
        self.svc = SyncService(self.db)
        self.admin = AdminService(self.db)

    def test_two_sites_conflict_both_retained_then_lock_resists_replay(self):
        # A 站导入底稿并做同站连续编辑（应正常前进，不冲突）
        r1 = self.svc.apply_batch({"batch_id": "b-a-base", "site_id": "hall-a",
                                   "operations": [segment_op(text="同一原文", site="hall-a")]})
        self.assertEqual(r1["counts"].get("current"), 1)
        edit_a = edit_op("W1", "seg-1", "source", "A 站修改", site_id="hall-a",
                         revision_id="hall-a:seg-1:source:edit",
                         parent_revision_id="hall-a:seg-1:source:base")
        r2 = self.svc.apply_batch({"batch_id": "b-a-edit", "site_id": "hall-a",
                                   "operations": [edit_a]})
        self.assertEqual(r2["outcomes"][0]["result"], "current")

        # B 站导入同一底稿（哈希重复，不冲突）
        r3 = self.svc.apply_batch({"batch_id": "b-b-base", "site_id": "hall-b",
                                   "operations": [segment_op(text="同一原文", site="hall-b")]})
        self.assertEqual(r3["counts"].get("duplicate"), 1)

        # B 站不同修改 -> 冲突
        edit_b = edit_op("W1", "seg-1", "source", "B 站修改", site_id="hall-b",
                         revision_id="hall-b:seg-1:source:edit",
                         parent_revision_id="hall-b:seg-1:source:base")
        r4 = self.svc.apply_batch({"batch_id": "b-b-edit", "site_id": "hall-b",
                                   "operations": [edit_b]})
        self.assertEqual(r4["outcomes"][0]["result"], "conflict")
        cid = r4["conflict_ids"][0]
        cf = self.admin.repo.get_conflict(cid)
        self.assertEqual(cf["revision_a"], "hall-a:seg-1:source:edit")
        self.assertEqual(cf["revision_b"], "hall-b:seg-1:source:edit")

        # 两套修改都在
        rows = self.admin.repo.list_revisions("seg-1", "source")
        texts = {r["revision_id"]: r["text"] for r in rows}
        self.assertEqual(texts["hall-a:seg-1:source:edit"], "A 站修改")
        self.assertEqual(texts["hall-b:seg-1:source:edit"], "B 站修改")

        # 审核锁定 B
        locked = self.admin.resolve_conflict(cid, "hall-b:seg-1:source:edit", reviewer="r1")
        self.assertEqual(locked["status"], "resolved_locked")

        # 重启平台
        self._reopen()
        cf2 = self.admin.repo.get_conflict(cid)
        self.assertEqual(cf2["status"], "resolved_locked")
        seg = self.admin.repo.get_segment("seg-1")
        self.assertEqual(seg["locked_source_rev"], "hall-b:seg-1:source:edit")

        # 同 batch 重放幂等
        replay = self.svc.apply_batch({"batch_id": "b-b-edit", "site_id": "hall-b",
                                       "operations": [edit_b]})
        self.assertTrue(replay.get("idempotent_replay"))

        # 落败修订重放 -> already_recorded
        replay_loser = self.svc.apply_batch({
            "batch_id": "replay-loser", "site_id": "hall-a",
            "operations": [edit_op("W1", "seg-1", "source", "A 站修改", site_id="hall-a",
                                   revision_id="hall-a:seg-1:source:edit",
                                   parent_revision_id="hall-a:seg-1:source:base")]})
        self.assertEqual(replay_loser["outcomes"][0]["result"], "already_recorded")

        # 全新旧回放修订 -> 409 语义
        stale = edit_op("W1", "seg-1", "source", "旧回放", site_id="hall-b",
                        revision_id="hall-b:seg-1:stale", parent_revision_id="hall-b:seg-1:source:base")
        resp = self.svc.apply_batch({"batch_id": "replay-stale", "site_id": "hall-b",
                                     "operations": [stale]})
        self.assertEqual(resp["http_status"], 409)
        self.assertEqual(resp["error_code"], "segment_locked")
        rej = self.admin.repo.list_rejections("replay-stale")
        self.assertEqual(len(rej), 1)
        # 锁定文本未变，stale 修订未入库
        self.assertEqual(self.admin.repo.get_revision("hall-b:seg-1:source:edit")["text"], "B 站修改")
        self.assertIsNone(self.admin.repo.get_revision("hall-b:seg-1:stale"))

    def test_batch_idempotency_returns_first_response(self):
        op = segment_op()
        env = {"batch_id": "same-batch", "site_id": "hall-a", "operations": [op]}
        first = self.svc.apply_batch(env)
        second = self.svc.apply_batch(env)
        self.assertFalse(first.get("idempotent_replay"))
        self.assertTrue(second.get("idempotent_replay"))
        self.assertEqual(
            self.admin.repo.fetchone("SELECT COUNT(*) AS n FROM track_revisions")["n"], 1)


if __name__ == "__main__":
    unittest.main()
