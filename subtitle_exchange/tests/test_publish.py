"""发布一致性测试：可见范围视图 -> 文件/索引同范围；清单回导复现字节。"""
import json
import os
import tempfile
import unittest

from subtitle_exchange.admin import AdminService
from subtitle_exchange.db import init_db
from subtitle_exchange.publish import Publisher, verify_manifest_reproduction
from subtitle_exchange.repository import Repo
from subtitle_exchange.sync import SyncService


def make_env():
    cues = [
        ("seg-1", 0, 2002, "你好世界", "Hello world", "A1"),
        ("seg-2", 2002, 5005, "第二句", "Second line", "A1"),
        ("seg-3", 5005, 8008, "第三句", "Third line", "A2"),
    ]
    ops = []
    for key, s, e, zh, en, translator in cues:
        ops.append({
            "op_id": f"op-{key}", "kind": "segment", "work_id": "W1",
            "segment_key": key, "seq": int(key[-1]), "overlap_reason": None,
            "timing": {"time_basis": "ms", "fps": None, "start_frame": None, "end_frame": None,
                       "start_ms_exact": str(s), "end_ms_exact": str(e),
                       "pub_start_ms": s, "pub_end_ms": e, "rounding": "half_up"},
            "tracks": [
                {"track_role": "source", "lang": "zh", "text": zh, "speaker": "host",
                 "translator_id": None, "revision_id": f"hall-a:{key}:source:base",
                 "parent_revision_id": None, "site_id": "hall-a"},
                {"track_role": "translation", "lang": "en", "text": en, "speaker": "host",
                 "translator_id": translator, "revision_id": f"hall-a:{key}:translation:base",
                 "parent_revision_id": None, "site_id": "hall-a"},
            ],
        })
    return ops


class TestPublishVisibility(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="subx-pub-")
        self.db = init_db(os.path.join(self.tmp, "p.db"))
        self.admin = AdminService(self.db)
        self.admin.create_work("W1", "测试作品", "zh", "en")
        self.svc = SyncService(self.db)
        self.pub = Publisher(self.db, os.path.join(self.tmp, "public"))
        self.repo = Repo(self.db)
        self.svc.apply_batch({"batch_id": "b1", "site_id": "hall-a", "operations": make_env()})

    def _grant_all(self):
        self.admin.add_authorization({
            "auth_id": "G-ALL", "work_id": "W1", "translator_id": "A1",
            "scope_type": "work", "scope_ref": {}, "priority": 1})
        self.admin.add_authorization({
            "auth_id": "G-LATE", "work_id": "W1", "translator_id": "A2",
            "scope_type": "time_range", "scope_ref": {"start_ms": 4000, "end_ms": 9000},
            "priority": 10})

    def test_files_and_index_share_visible_scope(self):
        self._grant_all()
        rel = self.pub.publish("W1", note="r1")
        # A1 覆盖 seg1/2；A2 时间窗覆盖 seg3
        self.assertEqual(rel["counts"]["translation_cues_visible"], 3)

        # 文件存在且内容正确
        srt = open(os.path.join(rel["dir"], "W1.tr.en.srt"), encoding="utf-8").read()
        self.assertIn("Hello world", srt)
        self.assertEqual(srt.count("-->"), 3)

        # 索引与 API 行同范围
        hits = self.repo.search("Hello world", work_id="W1", kind="translation")
        self.assertEqual([h["segment_key"] for h in hits], ["seg-1"])
        cues = self.repo.list_release_cues(rel["release_id"], "translation")
        self.assertEqual(len(cues), 3)

        # 撤回 A1 的 work 授权 -> seg1/2 译文隐藏，seg3 仍由 A2 可见
        self.admin.add_revocation({
            "revocation_id": "R-A1", "translator_id": "A1", "work_id": "W1",
            "scope_type": "work", "scope_ref": {}})
        rel2 = self.pub.publish("W1", note="r2")
        self.assertEqual(rel2["counts"]["translation_cues_visible"], 1)
        tr2 = open(os.path.join(rel2["dir"], "W1.tr.en.srt"), encoding="utf-8").read()
        self.assertNotIn("Hello world", tr2)
        self.assertIn("Third line", tr2)
        # 旧 release 索引词已清除：搜索 Hello world 无结果
        self.assertEqual(self.repo.search("Hello world", work_id="W1"), [])
        # 原文始终全量
        src = open(os.path.join(rel2["dir"], "W1.src.zh.srt"), encoding="utf-8").read()
        self.assertEqual(src.count("-->"), 3)
        # 当前指针切换
        self.assertEqual(self.repo.get_work("W1")["current_release_id"], rel2["release_id"])

    def test_manifest_reproduction_byte_identical(self):
        self._grant_all()
        self.admin.add_revocation({
            "revocation_id": "R-A1", "translator_id": "A1", "work_id": "W1",
            "scope_type": "work", "scope_ref": {}})
        rel = self.pub.publish("W1")
        result = verify_manifest_reproduction(
            rel["manifest_path"], os.path.join(self.tmp, "repro"))
        self.assertTrue(result["ok"], msg=json.dumps(result["compared"], ensure_ascii=False))
        self.assertTrue(all(c["match"] for c in result["compared"]))

    def test_manifest_contains_lossless_declaration(self):
        self._grant_all()
        rel = self.pub.publish("W1")
        doc = json.load(open(rel["manifest_path"], encoding="utf-8"))
        self.assertEqual(doc["kind"], "companion-manifest")
        fields = {f["field"] for f in doc["lossless_only_fields"]}
        self.assertIn("segments[].tracks[].role", fields)
        self.assertIn("authorizations[] / revocations[]", fields)
        self.assertEqual(len(doc["segments"]), 3)


if __name__ == "__main__":
    unittest.main()
