"""站点 -> 平台 的批量同步应用器。

关键语义
--------
- ``batch_id`` 幂等：同一批次重放返回首次结果（``idempotent=True``）。
- 每条修订 ``revision_id`` 全局不可变；所有版本都保留在 ``track_revisions``。
- 跨站点对**同一原文片段**的不同文本修订 -> 生成 open conflict，两套修改都保留。
- 审核锁定后，该片段只接受锁定修订本身与已记录修订的幂等重放；
  任何带新 revision_id 的旧回放/篡改回放一律 ``409 segment_locked``
  并写入 ``sync_rejections``，锁定结果在进程重启后由 SQLite 持久状态继续生效。
- 内容哈希去重：与历史任一修订文本相同（例如另一站点导入同一底稿）记为 duplicate，
  不会因为当前指针已经前进而误报冲突。
"""

from __future__ import annotations

import json
import uuid
from collections import Counter
from typing import Any

from .db import Database, utc_now_iso
from .errors import ConflictLocked
from .ingest import hash_text
from .repository import Repo


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def ensure_work(conn, work_id: str, title: str | None = None,
                source_lang: str = "zh", translation_lang: str = "en") -> None:
    conn.execute(
        "INSERT OR IGNORE INTO works(work_id,title,source_lang,translation_lang,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?)",
        (work_id, title or work_id, source_lang, translation_lang, utc_now_iso(), utc_now_iso()),
    )
    if title:
        conn.execute(
            "UPDATE works SET title=?, updated_at=? WHERE work_id=? AND title=?",
            (title, utc_now_iso(), work_id, work_id),
        )


def upsert_segment_row(conn, op: dict[str, Any]) -> dict[str, Any]:
    """按 op.timing 合并片段时间元数据；已有的帧率精确引用不被空值覆盖。"""
    key = op["segment_key"]
    work_id = op["work_id"]
    timing = op.get("timing") or {}
    now = utc_now_iso()
    existing = conn.execute(
        "SELECT * FROM segments WHERE segment_key=?", (key,)
    ).fetchone()

    pub_start = timing.get("pub_start_ms")
    pub_end = timing.get("pub_end_ms")
    exact_start = timing.get("start_ms_exact")
    exact_end = timing.get("end_ms_exact")

    if existing is None:
        if pub_start is None or pub_end is None or exact_start is None or exact_end is None:
            from .errors import ValidationError
            raise ValidationError(
                f"片段 {key} 尚不存在且 op 未提供完整时间信息，无法创建"
            )
        conn.execute(
            """INSERT INTO segments(
                segment_key, work_id, seq, time_basis, fps, start_frame, end_frame,
                start_ms_exact, end_ms_exact, pub_start_ms, pub_end_ms, rounding,
                overlap_reason, created_at, updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                key, work_id, op.get("seq"),
                timing.get("time_basis", "ms"),
                timing.get("fps"), timing.get("start_frame"), timing.get("end_frame"),
                str(exact_start), str(exact_end), int(pub_start), int(pub_end),
                timing.get("rounding", "half_up"), op.get("overlap_reason"),
                now, now,
            ),
        )
    else:
        # 合并：多站点/多格式先后到达同一片段时，保留最精确的时间来源。
        # - 帧基准带来的 Fraction 有理毫秒（含 "/"）不被后续毫秒整数覆盖；
        # - 帧号/帧率等引用在新 op 未提供时保留；
        # - overlap_reason 保留第一个非空（显式原因优先于自动检测）。
        incoming_basis = timing.get("time_basis", "ms")
        if existing["time_basis"] == "frame":
            merged_basis = "frame"  # 已有帧基准，不被毫秒导入降级
        elif incoming_basis == "frame" and timing.get("fps"):
            merged_basis = "frame"
        else:
            merged_basis = existing["time_basis"] or incoming_basis

        def merge_exact(old_val, new_val):
            if new_val is None:
                return old_val
            if incoming_basis == "frame":
                return str(new_val)
            if old_val is None:
                return str(new_val)
            if "/" in str(old_val):
                return old_val  # 已有帧换算的精确有理值，保留
            return str(new_val)

        merged = {
            "seq": op.get("seq") if op.get("seq") is not None else existing["seq"],
            "time_basis": merged_basis,
            "fps": timing.get("fps") or existing["fps"],
            "start_frame": timing.get("start_frame") if timing.get("start_frame") is not None else existing["start_frame"],
            "end_frame": timing.get("end_frame") if timing.get("end_frame") is not None else existing["end_frame"],
            "start_ms_exact": merge_exact(existing["start_ms_exact"], exact_start),
            "end_ms_exact": merge_exact(existing["end_ms_exact"], exact_end),
            "pub_start_ms": int(pub_start) if pub_start is not None else existing["pub_start_ms"],
            "pub_end_ms": int(pub_end) if pub_end is not None else existing["pub_end_ms"],
            "rounding": timing.get("rounding") or existing["rounding"],
            "overlap_reason": existing["overlap_reason"] or op.get("overlap_reason"),
        }
        conn.execute(
            """UPDATE segments SET
                work_id=?, seq=?, time_basis=?, fps=?, start_frame=?, end_frame=?,
                start_ms_exact=?, end_ms_exact=?, pub_start_ms=?, pub_end_ms=?,
                rounding=?, overlap_reason=?, updated_at=?
              WHERE segment_key=?""",
            (
                work_id, merged["seq"], merged["time_basis"], merged["fps"],
                merged["start_frame"], merged["end_frame"],
                merged["start_ms_exact"], merged["end_ms_exact"],
                merged["pub_start_ms"], merged["pub_end_ms"],
                merged["rounding"], merged["overlap_reason"], now, key,
            ),
        )
    row = conn.execute("SELECT * FROM segments WHERE segment_key=?", (key,)).fetchone()
    return dict(row)


def insert_revision_row(conn, track: dict[str, Any], op: dict[str, Any],
                        site_id: str, batch_id: str, status: str) -> None:
    rid = track["revision_id"]
    payload = {"op": op, "track": track}
    conn.execute(
        """INSERT INTO track_revisions(
            revision_id, segment_key, track_role, site_id, translator_id,
            parent_revision_id, text, speaker, content_hash, status,
            batch_id, client_created_at, received_at, payload_json)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            rid, op["segment_key"], track["track_role"],
            track.get("site_id") or site_id, track.get("translator_id"),
            track.get("parent_revision_id"), track["text"], track.get("speaker"),
            hash_text(track["text"]), status, batch_id,
            track.get("client_created_at"), utc_now_iso(), _dumps(payload),
        ),
    )


class SyncService:
    def __init__(self, db: Database):
        self.db = db
        self.repo = Repo(db)

    def apply_batch(self, envelope: dict[str, Any]) -> dict[str, Any]:
        batch_id = str(envelope.get("batch_id") or f"batch-{uuid.uuid4().hex[:12]}")
        envelope_site = envelope.get("site_id")
        existing = self.repo.get_batch(batch_id)
        if existing is not None:
            resp = json.loads(existing["response_json"])
            resp["idempotent_replay"] = True
            return resp

        ops = envelope.get("operations") or envelope.get("ops") or []
        if not isinstance(ops, list) or not ops:
            from .errors import ValidationError
            raise ValidationError("同步批次缺少 operations")

        outcomes: list[dict[str, Any]] = []
        counts: Counter = Counter()
        conflict_ids: list[str] = []
        now = utc_now_iso()

        try:
            with self.db.connect() as conn:
                conn.execute("BEGIN")
                for op in ops:
                    self._apply_op(conn, op, envelope_site, batch_id, outcomes, counts, conflict_ids)
                response = {
                    "ok": True,
                    "batch_id": batch_id,
                    "site_id": envelope_site,
                    "received_at": now,
                    "counts": dict(counts),
                    "conflict_ids": sorted(set(conflict_ids)),
                    "outcomes": outcomes,
                    "idempotent_replay": False,
                }
                conn.execute(
                    "INSERT INTO sync_batches(batch_id,site_id,received_at,status,request_json,response_json) "
                    "VALUES(?,?,?,?,?,?)",
                    (batch_id, envelope_site, now, "applied",
                     _dumps(envelope), _dumps(response)),
                )
                conn.execute("COMMIT")
        except ConflictLocked as exc:
            return self._record_locked_rejection(envelope, batch_id, exc, ops)

        return response

    def _apply_op(self, conn, op: dict[str, Any], envelope_site, batch_id,
                  outcomes, counts: Counter, conflict_ids: list[str]) -> None:
        kind = op.get("kind", "segment")
        key = op["segment_key"]
        work_id = op["work_id"]
        ensure_work(conn, work_id)
        seg = upsert_segment_row(conn, op)

        for track in op.get("tracks", []):
            role = track["track_role"]
            rid = track["revision_id"]
            outcome = self._apply_track(
                conn, seg, track, role, rid, envelope_site, batch_id,
                outcomes, counts, conflict_ids,
            )
            outcomes.append(outcome)
            counts[outcome["result"]] += 1

    def _apply_track(self, conn, seg: dict, track: dict, role: str, rid: str,
                     envelope_site, batch_id, outcomes, counts, conflict_ids) -> dict:
        key = seg["segment_key"]
        now = utc_now_iso()
        existing = conn.execute(
            "SELECT * FROM track_revisions WHERE revision_id=?", (rid,)
        ).fetchone()

        # 1) 审核锁定守卫（仅原文轨；译文授权由发布引擎控制，不锁修订）
        locked_rid = seg.get("locked_source_rev")
        if role == "source" and locked_rid:
            if rid == locked_rid:
                conn.execute("UPDATE track_revisions SET status='locked' WHERE revision_id=?", (rid,))
                return {"revision_id": rid, "segment_key": key, "role": role, "result": "locked_echo"}
            if existing is not None:
                # 已记录过的旧修订（如冲突落败方）重放：原样保留，不动锁定
                return {"revision_id": rid, "segment_key": key, "role": role,
                        "result": "already_recorded", "status": existing["status"]}
            raise ConflictLocked(
                f"片段 {key} 原文已经审核锁定（locked={locked_rid}），"
                f"拒绝新修订/旧回放 {rid}"
            )

        # 2) 同一 revision_id 已存在
        if existing is not None:
            if existing["content_hash"] == hash_text(track["text"]):
                return {"revision_id": rid, "segment_key": key, "role": role,
                        "result": "already_applied"}
            from .errors import ValidationError
            raise ValidationError(
                f"revision_id {rid} 已存在但内容不同（revision_id 冲突）"
            )

        digest = hash_text(track["text"])

        # 3) 内容与历史任一修订相同 -> 跨站点同一底稿的重复投递
        same_hash = conn.execute(
            "SELECT revision_id FROM track_revisions WHERE segment_key=? AND track_role=? "
            "AND content_hash=? LIMIT 1",
            (key, role, digest),
        ).fetchone()
        if same_hash is not None:
            insert_revision_row(conn, track, {"segment_key": key, "work_id": seg["work_id"]},
                                envelope_site or track.get("site_id"), batch_id, "duplicate")
            return {"revision_id": rid, "segment_key": key, "role": role,
                    "result": "duplicate", "matches": same_hash["revision_id"]}

        pointer_col = "current_source_rev" if role == "source" else "current_translation_rev"
        current_id = seg.get(pointer_col)
        current = None
        if current_id:
            current = conn.execute(
                "SELECT * FROM track_revisions WHERE revision_id=?", (current_id,)
            ).fetchone()

        # 4) 跨站点的不同原文修订 -> 冲突，两套都保留并送审。
        #    同一站点对自己当前 head 的连续编辑属于正常前进，不产生冲突。
        incoming_site = track.get("site_id") or envelope_site
        current_site = current["site_id"] if current is not None else None
        cross_site = current is not None and (current_site or "") != (incoming_site or "")
        if role == "source" and current is not None and current["content_hash"] != digest and cross_site:
            open_conflict = None
            if seg.get("conflict_id"):
                open_conflict = conn.execute(
                    "SELECT * FROM conflicts WHERE conflict_id=? AND status='open'",
                    (seg["conflict_id"],),
                ).fetchone()
            if open_conflict is None:
                cid = f"CF-{key}"
                conn.execute(
                    """INSERT INTO conflicts(conflict_id,segment_key,track_role,revision_a,revision_b,
                                              status,lock_epoch,created_at)
                       VALUES(?,?,?,?,?,'open',0,?)""",
                    (cid, key, role, current["revision_id"], rid, now),
                )
                conn.execute(
                    "UPDATE segments SET conflict_id=?, updated_at=? WHERE segment_key=?",
                    (cid, now, key),
                )
                conflict_ids.append(cid)
            else:
                cid = open_conflict["conflict_id"]
                conn.execute(
                    "UPDATE conflicts SET revision_b=? WHERE conflict_id=?", (rid, cid)
                )
                conflict_ids.append(cid)

            insert_revision_row(conn, track, {"segment_key": key, "work_id": seg["work_id"]},
                                envelope_site or track.get("site_id"), batch_id, "conflict")
            conn.execute(
                "INSERT INTO review_audit(conflict_id,action,reviewer,chosen_revision_id,detail,created_at) "
                "VALUES(?,?,?,?,?,?)",
                (cid, "conflict_detected", None, None,
                 f"站点 {track.get('site_id')} 的修订 {rid} 与当前修订 {current['revision_id']} 文本不同",
                 now),
            )
            return {"revision_id": rid, "segment_key": key, "role": role,
                    "result": "conflict", "conflict_id": cid,
                    "revision_a": current["revision_id"]}

        # 5) 常规前进（同站点新编辑 / 译文轨 / 首条）
        insert_revision_row(conn, track, {"segment_key": key, "work_id": seg["work_id"]},
                            envelope_site or track.get("site_id"), batch_id, "current")
        conn.execute(
            f"UPDATE segments SET {pointer_col}=?, updated_at=? WHERE segment_key=?",
            (rid, now, key),
        )
        return {"revision_id": rid, "segment_key": key, "role": role, "result": "current"}

    def _record_locked_rejection(self, envelope, batch_id, exc: ConflictLocked,
                                 ops: list[dict]) -> dict[str, Any]:
        now = utc_now_iso()
        rejected = []
        for op in ops:
            for tr in op.get("tracks", []):
                rejected.append({
                    "op_id": op.get("op_id"),
                    "segment_key": op.get("segment_key"),
                    "revision_id": tr.get("revision_id"),
                    "reason": exc.code,
                    "detail": str(exc),
                })
        response = {
            "ok": False,
            "batch_id": batch_id,
            "site_id": envelope.get("site_id"),
            "received_at": now,
            "error_code": exc.code,
            "error": str(exc),
            "rejected": rejected,
            "idempotent_replay": False,
            "http_status": exc.http_status,
        }
        with self.db.connect() as conn:
            for r in rejected:
                conn.execute(
                    """INSERT INTO sync_rejections(batch_id,site_id,op_id,segment_key,reason,detail,created_at)
                       VALUES(?,?,?,?,?,?,?)""",
                    (batch_id, envelope.get("site_id"), r["op_id"], r["segment_key"],
                     r["reason"], r["detail"], now),
                )
            conn.execute(
                "INSERT OR REPLACE INTO sync_batches(batch_id,site_id,received_at,status,request_json,response_json) "
                "VALUES(?,?,?,?,?,?)",
                (batch_id, envelope.get("site_id"), now, "rejected",
                 _dumps(envelope), _dumps(response)),
            )
        return response


def store_ops_in_site_db(db: Database, site_id: str, ops: list[dict[str, Any]],
                         batch_id: str) -> None:
    """站点本地库：保存解析/编辑得到的片段与修订（离线可用，不做冲突判定）。"""
    now = utc_now_iso()
    with db.connect() as conn:
        conn.execute("BEGIN")
        for op in ops:
            ensure_work(conn, op["work_id"])
            seg = upsert_segment_row(conn, op)
            for track in op.get("tracks", []):
                rid = track["revision_id"]
                exists = conn.execute(
                    "SELECT 1 FROM track_revisions WHERE revision_id=?", (rid,)
                ).fetchone()
                if not exists:
                    insert_revision_row(conn, track, op, site_id, batch_id, "stored")
                pointer_col = (
                    "current_source_rev" if track["track_role"] == "source"
                    else "current_translation_rev"
                )
                if not seg.get(pointer_col):
                    conn.execute(
                        f"UPDATE segments SET {pointer_col}=? WHERE segment_key=?",
                        (rid, op["segment_key"]),
                    )
        conn.execute("COMMIT")
