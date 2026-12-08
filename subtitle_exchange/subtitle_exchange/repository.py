"""仓储查询层：把 SQLite 行转成 dict，并提供检索索引分词/查询。

检索索引是平台 SQLite 内的**真实倒排索引**（``search_terms`` 表），
与发布文件同一次发布事务重建，保证公开 API 与真实文件看到同一可见范围。
"""

from __future__ import annotations

import re
from typing import Any

from .db import Database


def row_to_dict(row) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


_CJK_RE = re.compile(r"[一-鿿]+")
_LATIN_RE = re.compile(r"[a-z0-9]+")


def tokenize(text: str) -> list[str]:
    """确定性分词：拉丁/数字按词；中文连续段取单字 + 相邻二元组。

    返回去重后的 term 列表（索引与查询共用，保证匹配口径一致）。
    """
    if not text:
        return []
    lowered = text.lower()
    terms: list[str] = []
    for m in _LATIN_RE.finditer(lowered):
        terms.append(m.group(0))
    for run in _CJK_RE.findall(text):
        chars = list(run)
        terms.extend(chars)  # 单字，保证短查询也能命中
        for i in range(len(chars) - 1):
            terms.append(chars[i] + chars[i + 1])
    # 去重保序
    seen: set[str] = set()
    out: list[str] = []
    for t in terms:
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out


class Repo:
    def __init__(self, db: Database):
        self.db = db

    # ---------- 通用 ----------
    def fetchone(self, sql: str, params: tuple = ()) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            return row_to_dict(conn.execute(sql, params).fetchone())

    def fetchall(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    # ---------- 站点 ----------
    def get_site(self, site_id: str) -> dict[str, Any] | None:
        return self.fetchone("SELECT * FROM sites WHERE site_id=?", (site_id,))

    def authenticate_site(self, site_id: str, token: str) -> dict[str, Any] | None:
        return self.fetchone(
            "SELECT * FROM sites WHERE site_id=? AND token=? AND enabled=1",
            (site_id, token),
        )

    # ---------- 作品 ----------
    def list_works(self) -> list[dict[str, Any]]:
        return self.fetchall("SELECT * FROM works ORDER BY work_id")

    def get_work(self, work_id: str) -> dict[str, Any] | None:
        return self.fetchone("SELECT * FROM works WHERE work_id=?", (work_id,))

    # ---------- 片段 / 修订 ----------
    def get_segment(self, key: str) -> dict[str, Any] | None:
        return self.fetchone("SELECT * FROM segments WHERE segment_key=?", (key,))

    def list_segments(self, work_id: str) -> list[dict[str, Any]]:
        return self.fetchall(
            "SELECT * FROM segments WHERE work_id=? "
            "ORDER BY COALESCE(seq, 999999), pub_start_ms, segment_key",
            (work_id,),
        )

    def get_revision(self, revision_id: str) -> dict[str, Any] | None:
        return self.fetchone(
            "SELECT * FROM track_revisions WHERE revision_id=?", (revision_id,)
        )

    def list_revisions(self, segment_key: str | None = None, role: str | None = None) -> list[dict]:
        sql = "SELECT * FROM track_revisions WHERE 1=1"
        params: list[Any] = []
        if segment_key:
            sql += " AND segment_key=?"
            params.append(segment_key)
        if role:
            sql += " AND track_role=?"
            params.append(role)
        sql += " ORDER BY received_at, revision_id"
        return self.fetchall(sql, tuple(params))

    # ---------- 批次 / 拒绝 ----------
    def get_batch(self, batch_id: str) -> dict[str, Any] | None:
        return self.fetchone("SELECT * FROM sync_batches WHERE batch_id=?", (batch_id,))

    def list_rejections(self, batch_id: str | None = None) -> list[dict]:
        if batch_id:
            return self.fetchall(
                "SELECT * FROM sync_rejections WHERE batch_id=? ORDER BY id", (batch_id,)
            )
        return self.fetchall("SELECT * FROM sync_rejections ORDER BY id DESC LIMIT 200")

    # ---------- 冲突 / 审核 ----------
    def get_conflict(self, conflict_id: str) -> dict[str, Any] | None:
        return self.fetchone("SELECT * FROM conflicts WHERE conflict_id=?", (conflict_id,))

    def list_conflicts(self, status: str | None = None) -> list[dict]:
        if status:
            return self.fetchall(
                "SELECT * FROM conflicts WHERE status=? ORDER BY created_at DESC", (status,)
            )
        return self.fetchall("SELECT * FROM conflicts ORDER BY created_at DESC")

    def list_audit(self, conflict_id: str) -> list[dict]:
        return self.fetchall(
            "SELECT * FROM review_audit WHERE conflict_id=? ORDER BY id", (conflict_id,)
        )

    # ---------- 授权 / 撤回 ----------
    def list_authorizations(self, work_id: str | None = None) -> list[dict]:
        if work_id:
            return self.fetchall(
                "SELECT * FROM authorizations WHERE work_id=? ORDER BY granted_at, auth_id",
                (work_id,),
            )
        return self.fetchall("SELECT * FROM authorizations ORDER BY granted_at, auth_id")

    def list_revocations(self, work_id: str | None = None) -> list[dict]:
        if work_id:
            return self.fetchall(
                "SELECT * FROM revocations WHERE work_id=? ORDER BY created_at, revocation_id",
                (work_id,),
            )
        return self.fetchall("SELECT * FROM revocations ORDER BY created_at, revocation_id")

    # ---------- 发布 ----------
    def get_release(self, release_id: str) -> dict[str, Any] | None:
        return self.fetchone("SELECT * FROM releases WHERE release_id=?", (release_id,))

    def current_release(self, work_id: str) -> dict[str, Any] | None:
        work = self.get_work(work_id)
        if work and work.get("current_release_id"):
            rel = self.get_release(work["current_release_id"])
            if rel:
                return rel
        return self.fetchone(
            "SELECT * FROM releases WHERE work_id=? AND is_current=1 ORDER BY created_at DESC LIMIT 1",
            (work_id,),
        )

    def list_releases(self, work_id: str) -> list[dict]:
        return self.fetchall(
            "SELECT * FROM releases WHERE work_id=? ORDER BY created_at DESC, release_id DESC",
            (work_id,),
        )

    def list_release_cues(self, release_id: str, kind: str | None = None) -> list[dict]:
        if kind:
            return self.fetchall(
                "SELECT * FROM release_cues WHERE release_id=? AND kind=? ORDER BY ord, id",
                (release_id, kind),
            )
        return self.fetchall(
            "SELECT * FROM release_cues WHERE release_id=? ORDER BY kind, ord, id",
            (release_id,),
        )

    # ---------- 检索 ----------
    def search(self, query: str, work_id: str | None = None, kind: str | None = None,
               limit: int = 50) -> list[dict[str, Any]]:
        terms = tokenize(query)
        if not terms:
            return []
        placeholders = ",".join("?" for _ in terms)
        sql = f"""
            SELECT rc.*, COUNT(st.term) AS matched_terms
            FROM search_terms st
            JOIN release_cues rc ON rc.id = st.cue_row_id
            WHERE st.term IN ({placeholders})
        """
        params: list[Any] = list(terms)
        if work_id:
            sql += " AND rc.work_id=?"
            params.append(work_id)
        if kind:
            sql += " AND rc.kind=?"
            params.append(kind)
        sql += """
            GROUP BY rc.id
            HAVING COUNT(DISTINCT st.term) = ?
            ORDER BY matched_terms DESC, rc.ord, rc.id
            LIMIT ?
        """
        params.append(len(set(terms)))
        params.append(limit)
        return self.fetchall(sql, tuple(params))

    # ---------- 站点发件箱 ----------
    def list_outbox(self, status: str | None = None) -> list[dict]:
        if status:
            return self.fetchall(
                "SELECT * FROM outbox WHERE status=? ORDER BY rowid", (status,)
            )
        return self.fetchall("SELECT * FROM outbox ORDER BY rowid")

    def pending_outbox(self) -> list[dict]:
        # 按 rowid（插入顺序）投递，保证“先导入底稿、后提交修改”
        return self.fetchall(
            "SELECT * FROM outbox WHERE status IN ('pending','error') ORDER BY rowid"
        )

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for table in ("sites", "works", "segments", "track_revisions", "conflicts",
                      "authorizations", "revocations", "releases", "release_cues",
                      "sync_batches", "sync_rejections", "outbox",
                      "live_rooms", "live_ops", "live_cues", "live_confirmations",
                      "live_confirmed_cues", "live_outbox"):
            row = self.fetchone(f"SELECT COUNT(*) AS n FROM {table}")
            out[table] = int(row["n"]) if row else 0
        return out
