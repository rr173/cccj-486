"""平台管理操作：站点注册、作品、授权、撤回、审核锁定。"""

from __future__ import annotations

import json
import uuid
from typing import Any

from .db import Database, utc_now_iso
from .errors import NotFound, ValidationError
from .repository import Repo


class AdminService:
    def __init__(self, db: Database):
        self.db = db
        self.repo = Repo(db)

    # ---------- 站点 ----------
    def register_site(self, site_id: str, token: str, name: str | None = None) -> dict:
        if not site_id or not token:
            raise ValidationError("site_id 与 token 必填")
        now = utc_now_iso()
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO sites(site_id,name,token,enabled,created_at) VALUES(?,?,?,1,?) "
                "ON CONFLICT(site_id) DO UPDATE SET token=excluded.token, name=excluded.name, enabled=1",
                (site_id, name or site_id, token, now),
            )
        return self.repo.get_site(site_id)  # type: ignore[return-value]

    # ---------- 作品 ----------
    def create_work(self, work_id: str, title: str, source_lang: str = "zh",
                    translation_lang: str = "en") -> dict:
        now = utc_now_iso()
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO works(work_id,title,source_lang,translation_lang,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(work_id) DO UPDATE SET title=excluded.title",
                (work_id, title, source_lang, translation_lang, now, now),
            )
        return self.repo.get_work(work_id)  # type: ignore[return-value]

    # ---------- 授权 ----------
    def add_authorization(self, payload: dict[str, Any]) -> dict:
        auth_id = payload.get("auth_id") or f"AUTH-{uuid.uuid4().hex[:10].upper()}"
        required = ["work_id", "translator_id", "scope_type", "scope_ref"]
        for f in required:
            if payload.get(f) in (None, ""):
                raise ValidationError(f"授权缺少字段 {f}")
        scope_ref = payload["scope_ref"]
        if not isinstance(scope_ref, str):
            scope_ref = json.dumps(scope_ref, ensure_ascii=False)
        scope_type = payload["scope_type"]
        if scope_type not in ("work", "segments", "time_range"):
            raise ValidationError("scope_type 必须是 work/segments/time_range")
        now = utc_now_iso()
        row = (
            auth_id, payload["work_id"], payload["translator_id"],
            int(payload.get("priority", 0)), int(payload.get("version", 1)),
            scope_type, scope_ref,
            payload.get("granted_at") or now,
            payload.get("valid_from"), payload.get("valid_to"),
            payload.get("note"), now,
        )
        with self.db.connect() as conn:
            conn.execute(
                """INSERT INTO authorizations(auth_id,work_id,translator_id,priority,version,
                       scope_type,scope_ref,granted_at,valid_from,valid_to,note,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(auth_id) DO UPDATE SET
                     priority=excluded.priority, version=excluded.version,
                     scope_type=excluded.scope_type, scope_ref=excluded.scope_ref,
                     note=excluded.note""",
                row,
            )
            conn.execute(
                "INSERT INTO audit_log(actor,action,target,detail,created_at) VALUES(?,?,?,?,?)",
                (payload.get("created_by", "admin"), "grant", auth_id,
                 json.dumps({"work_id": payload["work_id"], "translator": payload["translator_id"],
                              "priority": row[3], "version": row[4], "scope": scope_type},
                             ensure_ascii=False), now),
            )
        return self.repo.fetchone("SELECT * FROM authorizations WHERE auth_id=?", (auth_id,))

    # ---------- 撤回 ----------
    def add_revocation(self, payload: dict[str, Any]) -> dict:
        rev_id = payload.get("revocation_id") or f"REV-{uuid.uuid4().hex[:10].upper()}"
        for f in ("translator_id", "work_id", "scope_type", "scope_ref"):
            if payload.get(f) in (None, ""):
                raise ValidationError(f"撤回缺少字段 {f}")
        scope_type = payload["scope_type"]
        if scope_type not in ("grant", "work", "time_range", "segments"):
            raise ValidationError("撤回 scope_type 必须是 grant/work/time_range/segments")
        scope_ref = payload["scope_ref"]
        if not isinstance(scope_ref, str):
            scope_ref = json.dumps(scope_ref, ensure_ascii=False)
        if scope_type == "grant" and not payload.get("auth_id"):
            raise ValidationError("grant 作用域撤回必须声明 auth_id")
        now = utc_now_iso()
        with self.db.connect() as conn:
            conn.execute(
                """INSERT INTO revocations(revocation_id,auth_id,translator_id,work_id,
                       scope_type,scope_ref,reason,created_by,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (rev_id, payload.get("auth_id"), payload["translator_id"], payload["work_id"],
                 scope_type, scope_ref, payload.get("reason"),
                 payload.get("created_by", "admin"), now),
            )
            conn.execute(
                "INSERT INTO audit_log(actor,action,target,detail,created_at) VALUES(?,?,?,?,?)",
                (payload.get("created_by", "admin"), "revoke", rev_id,
                 json.dumps({"auth_id": payload.get("auth_id"), "scope": scope_type,
                             "scope_ref": scope_ref, "reason": payload.get("reason")},
                            ensure_ascii=False), now),
            )
        return self.repo.fetchone("SELECT * FROM revocations WHERE revocation_id=?", (rev_id,))  # type: ignore[return-value]

    # ---------- 审核锁定 ----------
    def resolve_conflict(self, conflict_id: str, chosen_revision_id: str,
                         reviewer: str = "reviewer", note: str | None = None) -> dict:
        conflict = self.repo.get_conflict(conflict_id)
        if conflict is None:
            raise NotFound(f"冲突 {conflict_id} 不存在")
        if conflict["status"] == "resolved_locked":
            # 幂等：重复审核返回现状（但不允许改选）
            if conflict["resolved_revision_id"] != chosen_revision_id:
                from .errors import ConflictLocked
                raise ConflictLocked(
                    f"冲突 {conflict_id} 已锁定为 {conflict['resolved_revision_id']}，不可改选"
                )
            return conflict
        if chosen_revision_id not in (conflict["revision_a"], conflict["revision_b"]):
            raise ValidationError(
                f"选定修订 {chosen_revision_id} 不在冲突双方 "
                f"{conflict['revision_a']} / {conflict['revision_b']} 中"
            )
        now = utc_now_iso()
        other = conflict["revision_b"] if chosen_revision_id == conflict["revision_a"] else conflict["revision_a"]
        with self.db.connect() as conn:
            conn.execute("BEGIN")
            conn.execute(
                """UPDATE conflicts SET status='resolved_locked',
                       resolved_revision_id=?, reviewer=?, resolution_note=?,
                       lock_epoch=lock_epoch+1, resolved_at=?
                   WHERE conflict_id=?""",
                (chosen_revision_id, reviewer, note, now, conflict_id),
            )
            conn.execute(
                "UPDATE track_revisions SET status='locked' WHERE revision_id=?",
                (chosen_revision_id,),
            )
            conn.execute(
                "UPDATE track_revisions SET status='loser' WHERE revision_id=?",
                (other,),
            )
            conn.execute(
                """UPDATE segments SET locked_source_rev=?, current_source_rev=?,
                       updated_at=? WHERE segment_key=?""",
                (chosen_revision_id, chosen_revision_id, now, conflict["segment_key"]),
            )
            conn.execute(
                "INSERT INTO review_audit(conflict_id,action,reviewer,chosen_revision_id,detail,created_at) "
                "VALUES(?,?,?,?,?,?)",
                (conflict_id, "resolve_lock", reviewer, chosen_revision_id,
                 note or "审核选定并锁定", now),
            )
            conn.execute(
                "INSERT INTO audit_log(actor,action,target,detail,created_at) VALUES(?,?,?,?,?)",
                (reviewer, "review_lock", conflict_id,
                 json.dumps({"chosen": chosen_revision_id, "loser": other}, ensure_ascii=False), now),
            )
            conn.execute("COMMIT")
        return self.repo.get_conflict(conflict_id)  # type: ignore[return-value]
