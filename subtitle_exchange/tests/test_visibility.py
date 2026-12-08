"""授权可见性引擎：作用域、版本优先级、撤回扣除语义。"""
import unittest

from subtitle_exchange.visibility import build_visibility_map, evaluate_translation


def seg(key="seg-1", s=0, e=1000, work="W1"):
    return {"segment_key": key, "work_id": work, "pub_start_ms": s, "pub_end_ms": e}


def auth(aid, translator="T1", work="W1", scope_type="work", ref=None,
         priority=0, version=1, granted="2026-01-01T00:00:00+00:00"):
    return {"auth_id": aid, "work_id": work, "translator_id": translator,
            "priority": priority, "version": version, "scope_type": scope_type,
            "scope_ref": ref or {}, "granted_at": granted, "created_at": granted}


def rev(rid, scope_type="work", ref=None, auth_id=None, translator="T1", work="W1"):
    return {"revocation_id": rid, "auth_id": auth_id, "translator_id": translator,
            "work_id": work, "scope_type": scope_type, "scope_ref": ref or {}}


class TestVisibility(unittest.TestCase):
    def test_work_scope_grants_all(self):
        d = evaluate_translation(seg(), "T1", [auth("A1")], [])
        self.assertTrue(d.visible)
        self.assertEqual(d.decisive_auth, "A1")

    def test_missing_translator_hidden(self):
        d = evaluate_translation(seg(), None, [auth("A1")], [])
        self.assertFalse(d.visible)

    def test_time_range_overlap_semantics(self):
        a = auth("G1", scope_type="time_range", ref={"start_ms": 0, "end_ms": 12000}, priority=10)
        # seg [10010,12513] 与 [0,12000] 部分相交 -> 覆盖
        d = evaluate_translation(seg("seg-5", 10010, 12513), "T1", [a], [])
        self.assertTrue(d.visible)
        # 完全在窗外
        d2 = evaluate_translation(seg("seg-9", 20000, 21000), "T1", [a], [])
        self.assertFalse(d2.visible)

    def test_partial_overlap_priority_winner(self):
        g1 = auth("G1-LOW", scope_type="time_range", ref={"start_ms": 0, "end_ms": 12000},
                   priority=10, version=1)
        g2 = auth("G2-HIGH", scope_type="time_range", ref={"start_ms": 10000, "end_ms": 22022},
                  priority=100, version=2, granted="2026-11-20T00:00:00+00:00")
        d = evaluate_translation(seg("seg-4", 8008, 11011), "T1", [g1, g2], [])
        self.assertTrue(d.visible)
        self.assertEqual(set(d.candidate_auths), {"G1-LOW", "G2-HIGH"})
        self.assertEqual(d.decisive_auth, "G2-HIGH")

    def test_revoke_grant_scope_keeps_higher_overlap(self):
        g1 = auth("G1", scope_type="time_range", ref={"start_ms": 0, "end_ms": 12000}, priority=10)
        g2 = auth("G2", scope_type="time_range", ref={"start_ms": 10000, "end_ms": 22022}, priority=100)
        r1 = rev("R1", scope_type="grant", auth_id="G1")
        # seg1 仅 G1 -> 隐藏
        d1 = evaluate_translation(seg("seg-1", 0, 2002), "T1", [g1, g2], [r1])
        self.assertFalse(d1.visible)
        # seg4 重叠区仍由 G2 覆盖
        d4 = evaluate_translation(seg("seg-4", 8008, 11011), "T1", [g1, g2], [r1])
        self.assertTrue(d4.visible)
        self.assertEqual(d4.decisive_auth, "G2")

    def test_full_work_revocation_hides_everything(self):
        g1 = auth("G1")
        rw = rev("RW", scope_type="work")
        d = evaluate_translation(seg(), "T1", [g1], [rw])
        self.assertFalse(d.visible)
        self.assertIn("G1", d.hidden_by_revocations)

    def test_partial_time_range_revocation_carves_coverage(self):
        g1 = auth("G1", scope_type="work")
        rr = rev("RR", scope_type="time_range", ref={"start_ms": 5000, "end_ms": 8000})
        # seg3 [5005,8008] 命中撤回窗 -> 扣除
        d_hit = evaluate_translation(seg("seg-3", 5005, 8008), "T1", [g1], [rr])
        self.assertFalse(d_hit.visible)
        # seg1 [0,2002] 不在撤回窗 -> 仍可见
        d_free = evaluate_translation(seg("seg-1", 0, 2002), "T1", [g1], [rr])
        self.assertTrue(d_free.visible)

    def test_segments_scope_and_revocation(self):
        g = auth("G", scope_type="segments", ref={"segment_keys": ["seg-a", "seg-b"]})
        self.assertTrue(evaluate_translation(seg("seg-a"), "T1", [g], []).visible)
        self.assertFalse(evaluate_translation(seg("seg-c"), "T1", [g], []).visible)
        rr = rev("R", scope_type="segments", ref={"segment_keys": ["seg-a"]})
        self.assertFalse(evaluate_translation(seg("seg-a"), "T1", [g], [rr]).visible)
        self.assertTrue(evaluate_translation(seg("seg-b"), "T1", [g], [rr]).visible)

    def test_translator_isolation(self):
        g = auth("G-T1", translator="T1")
        d = evaluate_translation(seg(), "T2", [g], [])
        self.assertFalse(d.visible)

    def test_bulk_map(self):
        segs = [seg("a", 0, 100), seg("b", 200, 300)]
        m = build_visibility_map(segs, {"a": "T1", "b": "T1"}, [auth("G")], [])
        self.assertTrue(m["a"].visible and m["b"].visible)


if __name__ == "__main__":
    unittest.main()
