"""命令行入口：初始化库、注册站点、启动两个 HTTP 后端、导入/发布/授权/审核/清单校验。

用法示例：

    python -m subtitle_exchange.cli init-db --db runtime/platform.db
    python -m subtitle_exchange.cli register-site --db runtime/platform.db \
        --site-id hall-a --token tok-a
    python -m subtitle_exchange.cli serve-platform --db runtime/platform.db \
        --public-root runtime/public --port 18080
    python -m subtitle_exchange.cli serve-site --db runtime/hall-a.db \
        --site-id hall-a --site-token tok-a --platform-url http://127.0.0.1:18080 --port 18081
    python -m subtitle_exchange.cli publish --db runtime/platform.db \
        --public-root runtime/public --work-id W-QS-01
    python -m subtitle_exchange.cli manifest-verify --manifest runtime/.../manifest.json \
        --out-root runtime/verify
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from .admin import AdminService
from .db import init_db
from .publish import Publisher, verify_manifest_reproduction
from .site_server import create_site_server
from .platform_server import create_platform_server
from .web import run_server


def _load_json_arg(text: str | None) -> Any:
    if not text:
        return {}
    return json.loads(text)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="subtitle_exchange",
                               description="双语字幕交换平台（Python 标准库 + SQLite + HTTP）")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("init-db", help="初始化 SQLite 数据库 schema")
    sp.add_argument("--db", required=True)

    sp = sub.add_parser("register-site", help="在平台库注册站点与同步令牌")
    sp.add_argument("--db", required=True)
    sp.add_argument("--site-id", required=True)
    sp.add_argument("--token", required=True)
    sp.add_argument("--name", default=None)

    sp = sub.add_parser("create-work", help="创建节目/作品")
    sp.add_argument("--db", required=True)
    sp.add_argument("--work-id", required=True)
    sp.add_argument("--title", required=True)
    sp.add_argument("--source-lang", default="zh")
    sp.add_argument("--translation-lang", default="en")

    sp = sub.add_parser("serve-platform", help="启动交换平台 HTTP 后端")
    sp.add_argument("--db", required=True)
    sp.add_argument("--public-root", required=True)
    sp.add_argument("--host", default="127.0.0.1")
    sp.add_argument("--port", type=int, default=18080)
    sp.add_argument("--admin-token", default="subx-admin-token")
    sp.add_argument("--audience-token", default="subx-audience-token",
                    help="观众读取直播确认批次的令牌（与导播/站点权限分离）")

    sp = sub.add_parser("serve-site", help="启动社区会堂站点 HTTP 后端（独立进程/库）")
    sp.add_argument("--db", required=True)
    sp.add_argument("--site-id", required=True)
    sp.add_argument("--site-token", required=True)
    sp.add_argument("--platform-url", required=True)
    sp.add_argument("--host", default="127.0.0.1")
    sp.add_argument("--port", type=int, default=18081)

    sp = sub.add_parser("import-file", help="直接把字幕/交换文件导入指定库（平台式导入）")
    sp.add_argument("--db", required=True)
    sp.add_argument("--format", required=True,
                    help="srt / webvtt / frame_exchange / manifest")
    sp.add_argument("--path", required=True)
    sp.add_argument("--work-id", default=None)
    sp.add_argument("--site-id", default="direct-import")
    sp.add_argument("--options-json", default=None)
    sp.add_argument("--batch-id", default=None)

    sp = sub.add_parser("publish", help="按当前授权状态发布作品到 public-root")
    sp.add_argument("--db", required=True)
    sp.add_argument("--public-root", required=True)
    sp.add_argument("--work-id", required=True)
    sp.add_argument("--note", default=None)

    sp = sub.add_parser("grant", help="创建译者授权")
    sp.add_argument("--db", required=True)
    sp.add_argument("--auth-id", default=None)
    sp.add_argument("--work-id", required=True)
    sp.add_argument("--translator", required=True)
    sp.add_argument("--scope-type", required=True, choices=["work", "time_range", "segments"])
    sp.add_argument("--scope-ref", required=True, help="JSON，如 '{\"start_ms\":0,\"end_ms\":12000}'")
    sp.add_argument("--priority", type=int, default=0)
    sp.add_argument("--version", type=int, default=1)
    sp.add_argument("--note", default=None)

    sp = sub.add_parser("revoke", help="按声明作用域创建撤回")
    sp.add_argument("--db", required=True)
    sp.add_argument("--revocation-id", default=None)
    sp.add_argument("--auth-id", default=None)
    sp.add_argument("--translator", required=True)
    sp.add_argument("--work-id", required=True)
    sp.add_argument("--scope-type", required=True,
                    choices=["grant", "work", "time_range", "segments"])
    sp.add_argument("--scope-ref", required=True, help="JSON 作用域描述")
    sp.add_argument("--reason", default=None)

    sp = sub.add_parser("resolve", help="审核锁定冲突的一方修订")
    sp.add_argument("--db", required=True)
    sp.add_argument("--conflict-id", required=True)
    sp.add_argument("--revision-id", required=True)
    sp.add_argument("--reviewer", default="cli-reviewer")
    sp.add_argument("--note", default=None)

    sp = sub.add_parser("manifest-verify", help="清单导入全新临时库并重新发布，逐字节比对文件")
    sp.add_argument("--manifest", required=True)
    sp.add_argument("--out-root", required=True)

    sp = sub.add_parser("timecheck", help="打印关键有理数换算，便于人工核对")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cmd = args.cmd

    if cmd == "init-db":
        db = init_db(args.db)
        print(json.dumps({"ok": True, "db": args.db, "counts": Repo_counts(db)}, ensure_ascii=False))
        return 0

    if cmd == "register-site":
        db = init_db(args.db)
        site = AdminService(db).register_site(args.site_id, args.token, args.name)
        print(json.dumps({"ok": True, "site": site}, ensure_ascii=False))
        return 0

    if cmd == "create-work":
        db = init_db(args.db)
        w = AdminService(db).create_work(args.work_id, args.title, args.source_lang, args.translation_lang)
        print(json.dumps({"ok": True, "work": w}, ensure_ascii=False))
        return 0

    if cmd == "serve-platform":
        server = create_platform_server(args.db, args.public_root, args.host, args.port,
                                        args.admin_token, args.audience_token)
        run_server(server)
        return 0

    if cmd == "serve-site":
        server = create_site_server(args.db, args.site_id, args.site_token,
                                    args.platform_url, args.host, args.port)
        run_server(server)
        return 0

    if cmd == "import-file":
        from .ingest import build_ops_for_content
        from .sync import SyncService
        db = init_db(args.db)
        with open(args.path, "rb") as f:
            content = f.read()
        options = _load_json_arg(args.options_json)
        ops, meta = build_ops_for_content(args.format, content, args.work_id, args.site_id, options)
        resp = SyncService(db).apply_batch({
            "batch_id": args.batch_id or f"cli-import-{args.path}",
            "site_id": args.site_id,
            "operations": ops,
        })
        print(json.dumps({"ok": True, "parse_meta": {k: v for k, v in meta.items() if k != "doc"},
                          "sync": {k: resp.get(k) for k in ("counts", "conflict_ids", "http_status", "error_code")}},
                         ensure_ascii=False, indent=2))
        return 0 if resp.get("ok", True) else 1

    if cmd == "publish":
        db = init_db(args.db)
        result = Publisher(db, args.public_root).publish(args.work_id, note=args.note)
        print(json.dumps({"ok": True, "publish": {
            "release_id": result["release_id"], "dir": result["dir"],
            "counts": result["counts"],
        }}, ensure_ascii=False, indent=2))
        return 0

    if cmd == "grant":
        db = init_db(args.db)
        rec = AdminService(db).add_authorization({
            "auth_id": args.auth_id, "work_id": args.work_id, "translator_id": args.translator,
            "scope_type": args.scope_type, "scope_ref": _load_json_arg(args.scope_ref),
            "priority": args.priority, "version": args.version, "note": args.note,
        })
        print(json.dumps({"ok": True, "authorization": rec}, ensure_ascii=False, indent=2))
        return 0

    if cmd == "revoke":
        db = init_db(args.db)
        rec = AdminService(db).add_revocation({
            "revocation_id": args.revocation_id, "auth_id": args.auth_id,
            "translator_id": args.translator, "work_id": args.work_id,
            "scope_type": args.scope_type, "scope_ref": _load_json_arg(args.scope_ref),
            "reason": args.reason,
        })
        print(json.dumps({"ok": True, "revocation": rec}, ensure_ascii=False, indent=2))
        return 0

    if cmd == "resolve":
        db = init_db(args.db)
        cf = AdminService(db).resolve_conflict(args.conflict_id, args.revision_id,
                                               reviewer=args.reviewer, note=args.note)
        print(json.dumps({"ok": True, "conflict": cf}, ensure_ascii=False, indent=2))
        return 0

    if cmd == "manifest-verify":
        result = verify_manifest_reproduction(args.manifest, args.out_root)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["ok"] else 2

    if cmd == "timecheck":
        from .timecode import convert_frame_interval
        for fps, frames in (("24000/1001", [(0, 24), (1, 2), (240, 300)]), ("25", [(0, 25)])):
            for s, e in frames:
                print(fps, s, e, json.dumps(convert_frame_interval(s, e, fps), ensure_ascii=False))
        return 0

    print(f"未知命令 {cmd}", file=sys.stderr)
    return 2


def Repo_counts(db) -> dict:
    from .repository import Repo
    return Repo(db).counts()


if __name__ == "__main__":
    raise SystemExit(main())
