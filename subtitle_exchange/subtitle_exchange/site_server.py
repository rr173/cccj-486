"""社区会堂站点 HTTP 后端（进程独立、SQLite 独立、可完全离线工作）。

- 离线导入/编辑写入本站 SQLite 与 ``outbox`` 发件箱；
- ``POST /site/sync`` 把待发批次按顺序推送到交换平台，成功标记 acked；
- 平台不可达时批次保持 pending，站点重启后仍可继续同步（离线修改不丢失）。
"""

from __future__ import annotations

import json
import os
import uuid
from typing import Any

from .db import Database, init_db, utc_now_iso
from .errors import NotFound, ValidationError
from .httpclient import HttpError, request_json
from .ingest import build_ops_for_content, edit_op
from .repository import Repo
from .sync import store_ops_in_site_db
from .web import JsonHandler, make_server


def create_site_server(db_path: str, site_id: str, site_token: str,
                       platform_url: str, host: str = "127.0.0.1",
                       port: int = 18081):
    db: Database = init_db(db_path)
    repo = Repo(db)
    platform_url = platform_url.rstrip("/")

    class SiteHandler(JsonHandler):
        handler_name = f"site:{site_id}"

        # ---------------- GET ----------------
        def do_GET(self) -> None:  # noqa: N802
            try:
                path = self.path_only
                q = self.query()
                if path == "/health":
                    self.send_json({"ok": True, "role": "site", "site_id": site_id,
                                    "platform_url": platform_url, "counts": repo.counts()})
                elif path == "/site/info":
                    self.send_json({"site_id": site_id, "platform_url": platform_url,
                                    "counts": repo.counts()})
                elif path == "/site/segments":
                    work_id = q.get("work_id")
                    if work_id:
                        segs = repo.list_segments(work_id)
                    else:
                        segs = repo.fetchall("SELECT * FROM segments ORDER BY work_id, seq")
                    self.send_json({"site_id": site_id, "segments": segs})
                elif path.startswith("/site/segments/"):
                    key = path.split("/", 3)[-1]
                    seg = repo.get_segment(key)
                    if not seg:
                        raise NotFound(f"片段 {key} 不存在")
                    self.send_json({"segment": seg, "revisions": repo.list_revisions(key)})
                elif path == "/site/outbox":
                    self.send_json({"outbox": repo.list_outbox(q.get("status"))})
                else:
                    raise NotFound(f"未知路径 {path}")
            except Exception as exc:  # noqa: BLE001
                self.handle_error(exc)

        # ---------------- POST ----------------
        def do_POST(self) -> None:  # noqa: N802
            try:
                path = self.path_only
                if path == "/site/ingest":
                    self._handle_ingest()
                elif path == "/site/edit":
                    self._handle_edit()
                elif path == "/site/sync":
                    self._handle_sync()
                else:
                    raise NotFound(f"未知路径 {path}")
            except Exception as exc:  # noqa: BLE001
                self.handle_error(exc)

        # ---------------- 离线导入文件 ----------------
        def _handle_ingest(self) -> None:
            body = self.read_json()
            fmt = body.get("format") or body.get("parser")
            content = body.get("content")
            if content is None:
                raise ValidationError("导入需要 format 与 content")
            options = dict(body.get("options") or {})
            work_id = body.get("work_id") or options.get("work_id")
            batch_id = body.get("batch_id") or f"ingest-{uuid.uuid4().hex[:12]}"

            ops, meta = build_ops_for_content(fmt, content, work_id, site_id, options)
            store_ops_in_site_db(db, site_id, ops, batch_id)

            envelope = {
                "batch_id": batch_id,
                "site_id": site_id,
                "site_name": body.get("site_name") or site_id,
                "source_filename": body.get("filename"),
                "created_at": utc_now_iso(),
                "operations": ops,
            }
            event_id = f"evt-{uuid.uuid4().hex[:16]}"
            with db.connect() as conn:
                conn.execute(
                    "INSERT INTO outbox(event_id,batch_id,payload_json,status,attempts,created_at) "
                    "VALUES(?,?,?,'pending',0,?)",
                    (event_id, batch_id, json.dumps(envelope, ensure_ascii=False), utc_now_iso()),
                )
            self.send_json({
                "ok": True, "site_id": site_id, "batch_id": batch_id, "event_id": event_id,
                "ops": len(ops),
                "parse_meta": {k: v for k, v in meta.items() if k != "doc"},
            }, 201)

        # ---------------- 离线修改一条轨 ----------------
        def _handle_edit(self) -> None:
            body = self.read_json()
            required = ["work_id", "segment_key", "track_role", "text"]
            for f in required:
                if body.get(f) in (None, ""):
                    raise ValidationError(f"编辑缺少字段 {f}")
            role = body["track_role"]
            key = body["segment_key"]
            rev_id = body.get("revision_id") or f"{site_id}:{key}:{role}:edit-{uuid.uuid4().hex[:8]}"
            parent = body.get("parent_revision_id")
            if parent is None:
                row = repo.fetchone(
                    "SELECT revision_id FROM track_revisions WHERE segment_key=? AND track_role=? "
                    "ORDER BY received_at DESC, rowid DESC LIMIT 1",
                    (key, role),
                )
                parent = row["revision_id"] if row else None

            op = edit_op(
                body["work_id"], key, role, body["text"],
                site_id=site_id, revision_id=rev_id, parent_revision_id=parent,
                speaker=body.get("speaker"), translator_id=body.get("translator_id"),
                timing=body.get("timing"), overlap_reason=body.get("overlap_reason"),
                lang=body.get("lang"),
            )
            batch_id = body.get("batch_id") or f"edit-{uuid.uuid4().hex[:12]}"
            store_ops_in_site_db(db, site_id, [op], batch_id)

            envelope = {
                "batch_id": batch_id,
                "site_id": site_id,
                "site_name": body.get("site_name") or site_id,
                "created_at": utc_now_iso(),
                "operations": [op],
            }
            event_id = f"evt-{uuid.uuid4().hex[:16]}"
            with db.connect() as conn:
                conn.execute(
                    "INSERT INTO outbox(event_id,batch_id,payload_json,status,attempts,created_at) "
                    "VALUES(?,?,?,'pending',0,?)",
                    (event_id, batch_id, json.dumps(envelope, ensure_ascii=False), utc_now_iso()),
                )
            self.send_json({"ok": True, "batch_id": batch_id, "event_id": event_id,
                            "revision_id": rev_id, "parent_revision_id": parent}, 201)

        # ---------------- 同步发件箱 ----------------
        def _handle_sync(self) -> None:
            pending = repo.pending_outbox()
            sent, failed = [], []
            headers = {"X-Site-Id": site_id, "X-Site-Token": site_token}
            for evt in pending:
                envelope = json.loads(evt["payload_json"])
                try:
                    status, resp = request_json(
                        "POST", f"{platform_url}/api/sync/batch",
                        payload=envelope, headers=headers, timeout=30,
                    )
                except (ConnectionError, HttpError) as exc:
                    # 平台不可达或被拒：记录错误；连接类错误保留 pending 以便重启后重发
                    err = str(exc)
                    with db.connect() as conn:
                        conn.execute(
                            "UPDATE outbox SET attempts=attempts+1, last_error=? WHERE event_id=?",
                            (err[:500], evt["event_id"]),
                        )
                    failed.append({"event_id": evt["event_id"], "batch_id": evt["batch_id"],
                                   "error": err})
                    if isinstance(exc, HttpError) and exc.status in (401, 409, 422):
                        with db.connect() as conn:
                            conn.execute(
                                "UPDATE outbox SET status='error', last_error=? WHERE event_id=?",
                                (err[:500], evt["event_id"]),
                            )
                    continue
                with db.connect() as conn:
                    conn.execute(
                        "UPDATE outbox SET status='acked', attempts=attempts+1, "
                        "last_error=NULL, sent_at=? WHERE event_id=?",
                        (utc_now_iso(), evt["event_id"]),
                    )
                sent.append({"event_id": evt["event_id"], "batch_id": evt["batch_id"],
                             "status": status,
                             "counts": resp.get("counts"),
                             "conflict_ids": resp.get("conflict_ids"),
                             "idempotent_replay": resp.get("idempotent_replay", False)})
            self.send_json({"ok": len(failed) == 0, "sent": sent, "failed": failed,
                            "pending_remaining": len(repo.pending_outbox())})

    return make_server(host, port, lambda: SiteHandler)
