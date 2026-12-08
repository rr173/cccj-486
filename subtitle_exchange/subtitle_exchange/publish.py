"""发布：把授权判定后的可见范围渲染为真实 SRT/WebVTT 文件、伴随清单与检索索引。

一次发布产生一个不可变 release 目录：

```
<public_root>/<work_id>/releases/<release_id>/
    <work>.src.<sl>.srt / .vtt        # 合法原文（始终全量）
    <work>.tr.<tl>.srt / .vtt         # 仅授权生效的译文
    <work>.bi.<sl>-<tl>.srt / .vtt    # 双语（撤权片段译文行缺失，退化为原文）
    manifest.json                     # 全量可重导清单（含被隐藏轨与治理状态）
```

``release_cues`` 行与六个文件由同一份内存视图渲染，检索倒排索引在同一事务重建，
因此“真实文件”和“检索索引”天然读到同一可见范围。
"""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from typing import Any

from .db import Database, utc_now_iso
from .errors import NotFound
from .ingest import hash_text, ops_from_exchange
from .manifest import LOSSLESS_ONLY_FIELDS, dump_manifest, sha256_bytes
from .parsers.exchange import parse_exchange
from .repository import Repo, tokenize
from .sync import SyncService
from .visibility import build_visibility_map
from .writers import compose_bilingual, render_srt, render_vtt

ARTIFACT_KEYS = (
    "source-srt", "source-vtt",
    "translation-srt", "translation-vtt",
    "bilingual-srt", "bilingual-vtt",
)

CONTENT_TYPES = {
    "srt": "application/x-subrip; charset=utf-8",
    "vtt": "text/vtt; charset=utf-8",
}


def artifact_filenames(work: dict[str, Any]) -> dict[str, str]:
    wid = work["work_id"]
    sl = work.get("source_lang") or "zh"
    tl = work.get("translation_lang") or "en"
    return {
        "source-srt": f"{wid}.src.{sl}.srt",
        "source-vtt": f"{wid}.src.{sl}.vtt",
        "translation-srt": f"{wid}.tr.{tl}.srt",
        "translation-vtt": f"{wid}.tr.{tl}.vtt",
        "bilingual-srt": f"{wid}.bi.{sl}-{tl}.srt",
        "bilingual-vtt": f"{wid}.bi.{sl}-{tl}.vtt",
    }


def _atomic_write(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class Publisher:
    def __init__(self, db: Database, public_root: str):
        self.db = db
        self.repo = Repo(db)
        self.public_root = os.path.abspath(public_root)

    # ------------------------------------------------------------------
    def publish(self, work_id: str, note: str | None = None,
                release_id: str | None = None) -> dict[str, Any]:
        work = self.repo.get_work(work_id)
        if work is None:
            raise NotFound(f"作品 {work_id} 不存在")

        segments = self.repo.list_segments(work_id)
        auths = self.repo.list_authorizations(work_id)
        revs = self.repo.list_revocations(work_id)
        all_conflicts = [
            c for c in self.repo.list_conflicts() if c["segment_key"] in {s["segment_key"] for s in segments}
        ]

        # 选定每个片段的有效原文/译文修订
        source_rev: dict[str, dict] = {}
        trans_rev: dict[str, dict] = {}
        skipped: list[dict[str, str]] = []
        for seg in segments:
            key = seg["segment_key"]
            if seg.get("conflict_id"):
                cf = self.repo.get_conflict(seg["conflict_id"])
                if cf and cf["status"] == "open":
                    skipped.append({"segment_key": key, "reason": "open_conflict_needs_review"})
                    continue
            sid = seg.get("locked_source_rev") or seg.get("current_source_rev")
            srow = self.repo.get_revision(sid) if sid else None
            if srow is None:
                skipped.append({"segment_key": key, "reason": "missing_source_revision"})
                continue
            source_rev[key] = srow
            tid = seg.get("current_translation_rev")
            trow = self.repo.get_revision(tid) if tid else None
            if trow is not None:
                trans_rev[key] = trow

        eval_segments = [s for s in segments if s["segment_key"] in source_rev]
        translator_by_key = {
            s["segment_key"]: (trans_rev.get(s["segment_key"]) or {}).get("translator_id")
            for s in eval_segments
        }
        decisions = build_visibility_map(eval_segments, translator_by_key, auths, revs)

        # 构造三类 cue 行（文件与索引共用）
        source_cues: list[dict[str, Any]] = []
        trans_cues: list[dict[str, Any]] = []
        bi_cues: list[dict[str, Any]] = []
        cue_rows: list[dict[str, Any]] = []
        decision_dicts = []
        visible_translation_keys: set[str] = set()

        for ord_index, seg in enumerate(eval_segments, start=1):
            key = seg["segment_key"]
            start = int(seg["pub_start_ms"])
            end = int(seg["pub_end_ms"])
            srev = source_rev[key]
            d = decisions[key]
            decision_dicts.append(d.to_dict())

            source_cue = {
                "start_ms": start, "end_ms": end,
                "text": srev["text"], "speaker": srev.get("speaker"),
            }
            source_cues.append(source_cue)
            cue_rows.append({
                "kind": "source", "lang": work.get("source_lang") or "zh",
                "ord": len(source_cues), "segment_key": key,
                "start_ms": start, "end_ms": end,
                "speaker": srev.get("speaker"),
                "translator_id": None, "decisive_auth": None,
                "text": srev["text"],
            })

            trow = trans_rev.get(key)
            tr_text = None
            decisive = None
            if d.visible and trow is not None:
                tr_text = trow["text"]
                decisive = d.decisive_auth
                visible_translation_keys.add(key)
                trans_cues.append({
                    "start_ms": start, "end_ms": end,
                    "text": trow["text"], "speaker": trow.get("speaker"),
                })
                cue_rows.append({
                    "kind": "translation", "lang": work.get("translation_lang") or "en",
                    "ord": len(trans_cues), "segment_key": key,
                    "start_ms": start, "end_ms": end,
                    "speaker": trow.get("speaker"),
                    "translator_id": trow.get("translator_id"),
                    "decisive_auth": decisive,
                    "text": trow["text"],
                })

            bi_text = compose_bilingual(srev["text"], tr_text)
            bi_cues.append({"start_ms": start, "end_ms": end, "text": bi_text})
            cue_rows.append({
                "kind": "bilingual",
                "lang": f"{work.get('source_lang','zh')}-{work.get('translation_lang','en')}",
                "ord": ord_index, "segment_key": key,
                "start_ms": start, "end_ms": end,
                "speaker": srev.get("speaker"),
                "translator_id": (trow or {}).get("translator_id") if tr_text else None,
                "decisive_auth": decisive,
                "text": bi_text,
            })

        # 渲染六个公开文件
        names = artifact_filenames(work)
        contents = {
            "source-srt": render_srt(source_cues),
            "source-vtt": render_vtt(source_cues, title=work["title"]),
            "translation-srt": render_srt(trans_cues),
            "translation-vtt": render_vtt(trans_cues, title=work["title"]),
            "bilingual-srt": render_srt(bi_cues),
            "bilingual-vtt": render_vtt(bi_cues, title=work["title"]),
        }

        rid = release_id or f"rel-{utc_now_iso().replace('-', '').replace(':', '').split('T')[0]}-{uuid.uuid4().hex[:6]}"
        rel_dir = os.path.join(self.public_root, work_id, "releases", rid)
        os.makedirs(rel_dir, exist_ok=True)

        artifacts_meta = []
        file_blobs: dict[str, bytes] = {}
        for key in ARTIFACT_KEYS:
            blob = contents[key].encode("utf-8")
            file_blobs[key] = blob
            fname = names[key]
            _atomic_write(os.path.join(rel_dir, fname), blob)
            artifacts_meta.append({
                "key": key, "filename": fname,
                "format": "srt" if key.endswith("srt") else "webvtt",
                "bytes": len(blob), "sha256": sha256_bytes(blob),
            })

        # 清单（全量 canonical + 治理状态 + 声明）
        manifest_segments = []
        for seg in segments:
            key = seg["segment_key"]
            history = self.repo.list_revisions(key)
            tracks_effective = []
            srev = source_rev.get(key)
            if srev:
                tracks_effective.append({
                    "role": "source", "lang": work.get("source_lang") or "zh",
                    "revision_id": srev["revision_id"], "site_id": srev.get("site_id"),
                    "translator_id": srev.get("translator_id"),
                    "speaker": srev.get("speaker"), "text": srev["text"],
                    "lines": srev["text"].split("\n"),
                })
            trow = trans_rev.get(key)
            if trow:
                tracks_effective.append({
                    "role": "translation", "lang": work.get("translation_lang") or "en",
                    "revision_id": trow["revision_id"], "site_id": trow.get("site_id"),
                    "translator_id": trow.get("translator_id"),
                    "speaker": trow.get("speaker"), "text": trow["text"],
                    "lines": trow["text"].split("\n"),
                })
            manifest_segments.append({
                "segment_key": key,
                "seq": seg.get("seq"),
                "time_basis": seg["time_basis"],
                "fps": seg.get("fps"),
                "start_frame": seg.get("start_frame"),
                "end_frame": seg.get("end_frame"),
                "start_ms_exact": seg["start_ms_exact"],
                "end_ms_exact": seg["end_ms_exact"],
                "pub_start_ms": seg["pub_start_ms"],
                "pub_end_ms": seg["pub_end_ms"],
                "rounding": seg.get("rounding"),
                "overlap_reason": seg.get("overlap_reason"),
                "speaker": (srev or {}).get("speaker") if srev else None,
                "effective": {
                    "source_revision_id": seg.get("locked_source_rev") or seg.get("current_source_rev"),
                    "locked_source_rev": seg.get("locked_source_rev"),
                    "translation_revision_id": seg.get("current_translation_rev"),
                    "conflict_id": seg.get("conflict_id"),
                },
                "tracks": tracks_effective,
                "revisions": [
                    {
                        "revision_id": r["revision_id"],
                        "track_role": r["track_role"],
                        "site_id": r["site_id"],
                        "translator_id": r["translator_id"],
                        "parent_revision_id": r["parent_revision_id"],
                        "text": r["text"],
                        "speaker": r["speaker"],
                        "content_hash": r["content_hash"],
                        "status": r["status"],
                        "batch_id": r["batch_id"],
                        "client_created_at": r["client_created_at"],
                    }
                    for r in history
                ],
            })

        counts = {
            "segments_total": len(segments),
            "segments_published": len(eval_segments),
            "source_cues": len(source_cues),
            "translation_cues_visible": len(trans_cues),
            "bilingual_cues": len(bi_cues),
            "visible_translation_keys": sorted(visible_translation_keys),
            "skipped": skipped,
        }
        manifest_doc = {
            "schema": "subtitle-exchange/1",
            "kind": "companion-manifest",
            "manifest_version": 1,
            "release_id": rid,
            "work_id": work_id,
            "title": work["title"],
            "source_lang": work.get("source_lang"),
            "translation_lang": work.get("translation_lang"),
            "generated_at": utc_now_iso(),
            "release_note": note,
            "time_conversion": {
                "canonical_unit": "millisecond as exact Fraction string",
                "frame_formula": "ms = frame * 1000 / fps (Fraction, no float)",
                "declared_rounding": segments[0]["rounding"] if segments else "half_up",
                "rounding_policy": "half_up = floor(x + 1/2) for non-negative ms",
                "public_time_granularity": "integer milliseconds",
                "idempotency": "SRT/WebVTT round-trip preserves integer ms exactly",
            },
            "public_formats": ["srt", "webvtt"],
            "lossless_only_fields": LOSSLESS_ONLY_FIELDS,
            "artifacts": artifacts_meta,
            "segments": manifest_segments,
            "authorizations": auths,
            "revocations": revs,
            "conflicts": all_conflicts,
            "visibility_decisions": decision_dicts,
            "counts": counts,
        }
        manifest_bytes = dump_manifest(manifest_doc)
        manifest_path = os.path.join(rel_dir, "manifest.json")
        _atomic_write(manifest_path, manifest_bytes)

        # 数据库事务：release + cue 行 + 倒排索引 + 当前指针
        decisions_json = json.dumps(decision_dicts, ensure_ascii=False)
        counts_json = json.dumps(counts, ensure_ascii=False)
        with self.db.connect() as conn:
            conn.execute("BEGIN")
            conn.execute("UPDATE releases SET is_current=0 WHERE work_id=?", (work_id,))
            # 公开检索索引只保留当前可见范围：清掉本作品历史 cue 的索引词
            # （release_cues 历史行与文件保留作审计/回滚，但不再参与公开搜索）。
            conn.execute(
                "DELETE FROM search_terms WHERE cue_row_id IN "
                "(SELECT id FROM release_cues WHERE work_id=?)",
                (work_id,),
            )
            conn.execute(
                """INSERT INTO releases(release_id,work_id,created_at,note,rounding,
                       dir_path,manifest_path,counts_json,decisions_json,is_current)
                   VALUES(?,?,?,?,?,?,?,?,?,1)""",
                (rid, work_id, utc_now_iso(), note,
                 segments[0]["rounding"] if segments else "half_up",
                 rel_dir, manifest_path, counts_json, decisions_json),
            )
            for row in cue_rows:
                cur = conn.execute(
                    """INSERT INTO release_cues(release_id,work_id,segment_key,kind,lang,ord,
                           start_ms,end_ms,speaker,translator_id,decisive_auth,text)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (rid, work_id, row["segment_key"], row["kind"], row["lang"], row["ord"],
                     row["start_ms"], row["end_ms"], row["speaker"], row["translator_id"],
                     row["decisive_auth"], row["text"]),
                )
                cue_id = cur.lastrowid
                for term in tokenize(row["text"]):
                    conn.execute(
                        "INSERT OR IGNORE INTO search_terms(term,cue_row_id) VALUES(?,?)",
                        (term, cue_id),
                    )
            conn.execute(
                "UPDATE works SET current_release_id=?, updated_at=? WHERE work_id=?",
                (rid, utc_now_iso(), work_id),
            )
            conn.execute("COMMIT")

        pointer = os.path.join(self.public_root, work_id, "current.json")
        _atomic_write(pointer, json.dumps(
            {"work_id": work_id, "release_id": rid, "dir": rel_dir,
             "updated_at": utc_now_iso()}, ensure_ascii=False, indent=2,
        ).encode("utf-8"))

        return {
            "release_id": rid,
            "dir": rel_dir,
            "manifest_path": manifest_path,
            "counts": counts,
            "artifacts": artifacts_meta,
            "decisions": decision_dicts,
        }

    # ------------------------------------------------------------------
    def release_file_path(self, release: dict[str, Any], artifact_key: str) -> str:
        work = self.repo.get_work(release["work_id"])
        names = artifact_filenames(work)
        if artifact_key not in names:
            raise NotFound(f"未知交付文件类型 {artifact_key}")
        return os.path.join(release["dir_path"], names[artifact_key])

    # ------------------------------------------------------------------
    def reimport_manifest(self, raw: bytes | str | dict[str, Any],
                          batch_id: str | None = None) -> dict[str, Any]:
        """把伴随清单重新导入平台库并恢复治理状态；随后可直接 publish 复现文件。"""
        doc = parse_exchange(raw)  # 规范化 + 校验
        work_id = doc["work_id"]
        work_doc = doc["raw"] if isinstance(doc.get("raw"), dict) else {}
        with self.db.connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO works(work_id,title,source_lang,translation_lang,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?)",
                (work_id, doc["title"], doc["source_lang"], doc["translation_lang"],
                 utc_now_iso(), utc_now_iso()),
            )

        # 1) 规范 ops 走同步引擎（保留清单中的全局 revision_id）
        ops = ops_from_exchange(doc, site_id="manifest-import")
        rid_hint = work_doc.get("release_id") or uuid.uuid4().hex[:8]
        bid = batch_id or f"manifest-import-{rid_hint}"
        sync_resp = SyncService(self.db).apply_batch({
            "batch_id": bid,
            "site_id": "manifest-import",
            "operations": ops,
        })

        # 2) 恢复完整修订历史 / 授权 / 撤回 / 冲突锁定（INSERT OR IGNORE，可重复导入）
        stats = {"revisions": 0, "authorizations": 0, "revocations": 0, "conflicts": 0}
        with self.db.connect() as conn:
            conn.execute("BEGIN")
            for cue in work_doc.get("segments", []):
                for r in cue.get("revisions", []):
                    exists = conn.execute(
                        "SELECT 1 FROM track_revisions WHERE revision_id=?", (r["revision_id"],)
                    ).fetchone()
                    if not exists:
                        conn.execute(
                            """INSERT INTO track_revisions(revision_id,segment_key,track_role,site_id,
                                   translator_id,parent_revision_id,text,speaker,content_hash,status,
                                   batch_id,client_created_at,received_at,payload_json)
                               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (r["revision_id"], cue["segment_key"], r["track_role"],
                             r.get("site_id"), r.get("translator_id"), r.get("parent_revision_id"),
                             r["text"], r.get("speaker"),
                             r.get("content_hash") or hash_text(r["text"]),
                             r.get("status", "stored"), r.get("batch_id"),
                             r.get("client_created_at"), utc_now_iso(),
                             json.dumps({"restored_from": "manifest"}, ensure_ascii=False)),
                        )
                        stats["revisions"] += 1
            for a in work_doc.get("authorizations", []):
                conn.execute(
                    """INSERT OR IGNORE INTO authorizations(auth_id,work_id,translator_id,priority,version,
                           scope_type,scope_ref,granted_at,valid_from,valid_to,note,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (a["auth_id"], a["work_id"], a["translator_id"], int(a.get("priority", 0)),
                     int(a.get("version", 1)), a["scope_type"],
                     a["scope_ref"] if isinstance(a["scope_ref"], str) else json.dumps(a["scope_ref"], ensure_ascii=False),
                     a.get("granted_at") or utc_now_iso(), a.get("valid_from"),
                     a.get("valid_to"), a.get("note"), a.get("created_at") or utc_now_iso()),
                )
                stats["authorizations"] += 1
            for r in work_doc.get("revocations", []):
                conn.execute(
                    """INSERT OR IGNORE INTO revocations(revocation_id,auth_id,translator_id,work_id,
                           scope_type,scope_ref,reason,created_by,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?)""",
                    (r["revocation_id"], r.get("auth_id"), r["translator_id"], r["work_id"],
                     r["scope_type"],
                     r["scope_ref"] if isinstance(r["scope_ref"], str) else json.dumps(r["scope_ref"], ensure_ascii=False),
                     r.get("reason"), r.get("created_by"), r.get("created_at") or utc_now_iso()),
                )
                stats["revocations"] += 1
            for c in work_doc.get("conflicts", []):
                conn.execute(
                    """INSERT OR IGNORE INTO conflicts(conflict_id,segment_key,track_role,revision_a,revision_b,
                           status,resolved_revision_id,reviewer,resolution_note,lock_epoch,created_at,resolved_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (c["conflict_id"], c["segment_key"], c.get("track_role", "source"),
                     c["revision_a"], c["revision_b"], c["status"],
                     c.get("resolved_revision_id"), c.get("reviewer"), c.get("resolution_note"),
                     c.get("lock_epoch", 0), c.get("created_at") or utc_now_iso(), c.get("resolved_at")),
                )
                stats["conflicts"] += 1
                if c["status"] == "resolved_locked" and c.get("resolved_revision_id"):
                    conn.execute(
                        "UPDATE segments SET locked_source_rev=?, current_source_rev=?, conflict_id=? "
                        "WHERE segment_key=?",
                        (c["resolved_revision_id"], c["resolved_revision_id"],
                         c["conflict_id"], c["segment_key"]),
                    )
                    conn.execute(
                        "UPDATE track_revisions SET status='locked' WHERE revision_id=?",
                        (c["resolved_revision_id"],),
                    )
            conn.execute("COMMIT")

        return {
            "ok": True,
            "work_id": work_id,
            "sync": sync_resp.get("counts", {}),
            "restored": stats,
            "batch_id": bid,
        }


def verify_manifest_reproduction(manifest_path: str, out_root: str) -> dict[str, Any]:
    """CLI/验收用：把清单导入全新临时库并重新发布，逐字节比对六个公开文件。"""
    import shutil
    import tempfile

    from .db import init_db

    manifest_path = os.path.abspath(manifest_path)
    release_dir = os.path.dirname(manifest_path)
    with open(manifest_path, "rb") as f:
        manifest_bytes = f.read()
    manifest = json.loads(manifest_bytes.decode("utf-8"))
    work_id = manifest["work_id"]

    tmp_dir = tempfile.mkdtemp(prefix="subx-manifest-verify-")
    try:
        db_path = os.path.join(tmp_dir, "verify.db")
        db = init_db(db_path)
        pub = Publisher(db, out_root)
        reimport = pub.reimport_manifest(manifest_bytes)
        result = pub.publish(work_id, note="manifest-reproduction-check")
        names = artifact_filenames({"work_id": work_id,
                                    "source_lang": manifest.get("source_lang", "zh"),
                                    "translation_lang": manifest.get("translation_lang", "en")})
        compared = []
        all_match = True
        for key, fname in names.items():
            original = os.path.join(release_dir, fname)
            reproduced = os.path.join(result["dir"], fname)
            with open(original, "rb") as f:
                a = f.read()
            with open(reproduced, "rb") as f:
                b = f.read()
            match = a == b
            all_match = all_match and match
            compared.append({"key": key, "filename": fname, "match": match,
                             "original_sha256": sha256_bytes(a),
                             "reproduced_sha256": sha256_bytes(b)})
        return {
            "ok": all_match,
            "manifest": manifest_path,
            "reimport": reimport,
            "new_release_id": result["release_id"],
            "compared": compared,
            "counts": result["counts"],
            "tmp_dir": tmp_dir,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        # out_root 保留以便排查；由调用方决定清理
