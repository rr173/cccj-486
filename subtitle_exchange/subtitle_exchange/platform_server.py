"""交换平台 HTTP 后端（进程独立、SQLite 独立）。

路由总览
--------
公开端（无鉴权，只读真实发布文件与检索索引）：
- GET  /health
- GET  /public/works
- GET  /public/scope?work_id=
- GET  /public/cues?work_id=&kind=source|translation|bilingual
- GET  /public/search?q=&work_id=&kind=
- GET  /public/files/<work_id>/<artifact>

站点同步（X-Site-Id + X-Site-Token）：
- POST /api/sync/batch

管理端（X-Admin-Token）：
- POST /api/works
- POST /api/import                 （直接导入 SRT/WebVTT/帧率交换 JSON/清单）
- POST /api/manifest/import        （清单回导并恢复治理状态）
- GET  /api/conflicts, GET /api/conflicts/<id>
- POST /api/conflicts/<id>/resolve
- GET/POST /api/authorizations
- GET/POST /api/revocations
- POST /api/publish
- GET  /api/releases?work_id=
- GET  /api/releases/<rid>/manifest
"""

from __future__ import annotations

import hmac
import json
import os
from typing import Any

from .admin import AdminService
from .db import Database, init_db
from .errors import AuthError, NotFound, SubxError, ValidationError
from .ingest import build_ops_for_content
from .publish import ARTIFACT_KEYS, CONTENT_TYPES, Publisher, artifact_filenames
from .repository import Repo
from .sync import SyncService
from .web import JsonHandler, make_server, safe_join_within


def create_platform_server(db_path: str, public_root: str, host: str = "127.0.0.1",
                           port: int = 18080, admin_token: str = "subx-admin-token"):
    db: Database = init_db(db_path)
    public_root = os.path.abspath(public_root)
    os.makedirs(public_root, exist_ok=True)
    repo = Repo(db)
    admin = AdminService(db)
    publisher = Publisher(db, public_root)

    class PlatformHandler(JsonHandler):
        handler_name = "platform"

        # ---------------- 鉴权 ----------------
        def _require_admin(self) -> None:
            token = self.bearer_or_header("X-Admin-Token")
            if not token or not hmac.compare_digest(token, admin_token):
                raise AuthError("需要有效的 X-Admin-Token")

        def _authenticate_site(self) -> dict[str, Any]:
            site_id = self.headers.get("X-Site-Id", "")
            token = self.headers.get("X-Site-Token", "")
            site = repo.authenticate_site(site_id, token) if site_id and token else None
            if site is None:
                raise AuthError("站点身份校验失败（X-Site-Id/X-Site-Token）")
            return site

        # ---------------- GET ----------------
        def do_GET(self) -> None:  # noqa: N802
            try:
                path = self.path_only
                q = self.query()
                if path == "/health":
                    self.send_json({"ok": True, "role": "platform",
                                    "counts": repo.counts()})
                elif path == "/api/works":
                    self._require_admin()
                    self.send_json({"works": repo.list_works()})
                elif path == "/api/conflicts":
                    self._require_admin()
                    self.send_json({"conflicts": repo.list_conflicts(q.get("status"))})
                elif path.startswith("/api/conflicts/"):
                    self._require_admin()
                    cid = path.rsplit("/", 1)[-1]
                    cf = repo.get_conflict(cid)
                    if not cf:
                        raise NotFound(f"冲突 {cid} 不存在")
                    self.send_json({"conflict": cf, "audit": repo.list_audit(cid)})
                elif path == "/api/authorizations":
                    self._require_admin()
                    self.send_json({"authorizations": repo.list_authorizations(q.get("work_id"))})
                elif path == "/api/revocations":
                    self._require_admin()
                    self.send_json({"revocations": repo.list_revocations(q.get("work_id"))})
                elif path == "/api/sync/rejections":
                    self._require_admin()
                    self.send_json({"rejections": repo.list_rejections(q.get("batch_id"))})
                elif path == "/api/releases":
                    self._require_admin()
                    wid = q.get("work_id")
                    if not wid:
                        raise ValidationError("需要 work_id")
                    self.send_json({"releases": repo.list_releases(wid)})
                elif path.startswith("/api/releases/") and path.endswith("/manifest"):
                    self._require_admin()
                    rid = path.split("/")[3]
                    rel = repo.get_release(rid)
                    if not rel:
                        raise NotFound(f"发布 {rid} 不存在")
                    with open(rel["manifest_path"], "rb") as f:
                        self.send_file_bytes(f.read(), "application/json; charset=utf-8",
                                             filename="manifest.json")
                elif path == "/public/works":
                    works = repo.list_works()
                    out = []
                    for w in works:
                        rel = repo.current_release(w["work_id"])
                        out.append({
                            "work_id": w["work_id"], "title": w["title"],
                            "source_lang": w["source_lang"], "translation_lang": w["translation_lang"],
                            "current_release_id": w.get("current_release_id"),
                            "release_created_at": rel["created_at"] if rel else None,
                        })
                    self.send_json({"works": out})
                elif path == "/public/scope":
                    wid = q.get("work_id")
                    if not wid:
                        raise ValidationError("需要 work_id")
                    rel = repo.current_release(wid)
                    if not rel:
                        raise NotFound(f"作品 {wid} 尚未发布")
                    self.send_json({
                        "work_id": wid, "release_id": rel["release_id"],
                        "counts": json.loads(rel["counts_json"]),
                        "decisions": json.loads(rel["decisions_json"]),
                    })
                elif path == "/public/cues":
                    wid = q.get("work_id")
                    kind = q.get("kind") or q.get("track") or "source"
                    if not wid:
                        raise ValidationError("需要 work_id")
                    if kind not in ("source", "translation", "bilingual"):
                        raise ValidationError("kind 必须是 source/translation/bilingual")
                    rel = repo.current_release(wid)
                    if not rel:
                        raise NotFound(f"作品 {wid} 尚未发布")
                    cues = repo.list_release_cues(rel["release_id"], kind)
                    self.send_json({
                        "work_id": wid, "release_id": rel["release_id"], "kind": kind,
                        "cues": [
                            {"segment_key": c["segment_key"], "start_ms": c["start_ms"],
                             "end_ms": c["end_ms"], "text": c["text"], "speaker": c["speaker"],
                             "lang": c["lang"], "decisive_auth": c["decisive_auth"]}
                            for c in cues
                        ],
                    })
                elif path == "/public/search":
                    wid = q.get("work_id") or None
                    query = q.get("q", "")
                    kind = q.get("kind") or None
                    if kind not in (None, "source", "translation", "bilingual"):
                        raise ValidationError("kind 必须是 source/translation/bilingual")
                    hits = repo.search(query, work_id=wid, kind=kind, limit=int(q.get("limit", "50")))
                    self.send_json({
                        "query": query, "work_id": wid, "kind": kind,
                        "hits": [
                            {"release_id": h["release_id"], "work_id": h["work_id"],
                             "segment_key": h["segment_key"], "kind": h["kind"],
                             "start_ms": h["start_ms"], "end_ms": h["end_ms"],
                             "text": h["text"], "speaker": h["speaker"],
                             "matched_terms": h["matched_terms"]}
                            for h in hits
                        ],
                    })
                elif path.startswith("/public/files/"):
                    self._serve_public_file(path)
                else:
                    raise NotFound(f"未知路径 {path}")
            except Exception as exc:  # noqa: BLE001
                self.handle_error(exc)

        # ---------------- POST ----------------
        def do_POST(self) -> None:  # noqa: N802
            try:
                path = self.path_only
                if path == "/api/sync/batch":
                    site = self._authenticate_site()
                    envelope = self.read_json()
                    envelope["site_id"] = site["site_id"]  # 以鉴权身份为准
                    resp = SyncService(db).apply_batch(envelope)
                    self.send_json(resp, status=int(resp.get("http_status", 200)))
                elif path == "/api/works":
                    self._require_admin()
                    body = self.read_json()
                    work = admin.create_work(
                        body["work_id"], body.get("title") or body["work_id"],
                        body.get("source_lang", "zh"), body.get("translation_lang", "en"),
                    )
                    self.send_json({"ok": True, "work": work}, 201)
                elif path == "/api/import":
                    self._require_admin()
                    body = self.read_json()
                    self._handle_import(body)
                elif path == "/api/manifest/import":
                    self._require_admin()
                    body = self.read_json()
                    raw = body.get("content")
                    if raw is None:
                        raise ValidationError("缺少 content（清单 JSON 文本或对象）")
                    result = publisher.reimport_manifest(raw, batch_id=body.get("batch_id"))
                    self.send_json(result, 201)
                elif path == "/api/authorizations":
                    self._require_admin()
                    self.send_json({"ok": True, "authorization": admin.add_authorization(self.read_json())}, 201)
                elif path == "/api/revocations":
                    self._require_admin()
                    self.send_json({"ok": True, "revocation": admin.add_revocation(self.read_json())}, 201)
                elif path.startswith("/api/conflicts/") and path.endswith("/resolve"):
                    self._require_admin()
                    cid = path.split("/")[3]
                    body = self.read_json()
                    cf = admin.resolve_conflict(
                        cid, body["chosen_revision_id"],
                        reviewer=body.get("reviewer", "reviewer"), note=body.get("note"),
                    )
                    self.send_json({"ok": True, "conflict": cf})
                elif path == "/api/publish":
                    self._require_admin()
                    body = self.read_json()
                    result = publisher.publish(body["work_id"], note=body.get("note"),
                                              release_id=body.get("release_id"))
                    self.send_json({"ok": True, "publish": result}, 201)
                else:
                    raise NotFound(f"未知路径 {path}")
            except Exception as exc:  # noqa: BLE001
                self.handle_error(exc)

        # ---------------- 公共文件 ----------------
        def _serve_public_file(self, path: str) -> None:
            # /public/files/<work_id>/<artifact>
            parts = path.strip("/").split("/")
            if len(parts) != 4 or parts[0] != "public" or parts[1] != "files":
                raise NotFound("文件路径应为 /public/files/<work_id>/<artifact>")
            work_id, artifact = parts[2], parts[3]
            if artifact not in ARTIFACT_KEYS:
                raise NotFound(f"未知交付文件 {artifact}；可选 {', '.join(ARTIFACT_KEYS)}")
            rel = repo.current_release(work_id)
            if not rel:
                raise NotFound(f"作品 {work_id} 尚未发布")
            work = repo.get_work(work_id)
            fname = artifact_filenames(work)[artifact]
            target = safe_join_within(rel["dir_path"], fname)
            if target is None or not os.path.isfile(target):
                raise NotFound("发布文件不存在或路径越界")
            fmt = "srt" if artifact.endswith("srt") else "vtt"
            self.send_file_path(target, CONTENT_TYPES[fmt], fname)

        # ---------------- 直接导入 ----------------
        def _handle_import(self, body: dict[str, Any]) -> None:
            fmt = body.get("format") or body.get("parser")
            content = body.get("content")
            if content is None:
                # 也允许直接传 parsed 对象
                content = body.get("document")
            if content is None:
                raise ValidationError("导入需要 format 与 content")
            options = body.get("options") or {}
            work_id = body.get("work_id") or options.get("work_id")
            site_id = body.get("site_id") or "direct-import"

            # 清单类导入走完整状态恢复
            fmt_l = str(fmt or "").lower()
            is_manifest = fmt_l in ("manifest", "companion-manifest") or (
                isinstance(content, str) and '"kind"' in content and "companion-manifest" in content
            ) or (isinstance(content, dict) and content.get("kind") == "companion-manifest")
            if is_manifest:
                result = publisher.reimport_manifest(content, batch_id=body.get("batch_id"))
                self.send_json({"ok": True, "mode": "manifest-restore", "result": result}, 201)
                return

            ops, meta = build_ops_for_content(fmt, content, work_id, site_id, options)
            envelope = {
                "batch_id": body.get("batch_id") or f"direct-import-{os.urandom(6).hex()}",
                "site_id": site_id,
                "operations": ops,
                "source_filename": body.get("filename"),
            }
            resp = SyncService(db).apply_batch(envelope)
            self.send_json({
                "ok": bool(resp.get("ok", True)),
                "mode": "file-import",
                "parse_meta": {k: v for k, v in meta.items() if k != "doc"},
                "sync": {k: resp.get(k) for k in ("batch_id", "counts", "conflict_ids", "http_status", "error_code", "error")},
                "outcomes": resp.get("outcomes", []),
            }, status=int(resp.get("http_status", 200) if resp.get("ok", True) else resp.get("http_status", 400)))

    return make_server(host, port, lambda: PlatformHandler)
