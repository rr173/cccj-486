#!/usr/bin/env python3
"""端到端可重跑验收脚本（唯一入口场景）。

覆盖任务要求的全部场景：
  1. 生成样例（帧率交换 JSON / CRLF 毫秒 WebVTT / 特殊换行 SRT+VTT）；
  2. 两个相互独立的站端先离线导入+修改（平台未启动），再启动平台并同步；
  3. 跨站点同一原文冲突 -> 两套修改都保留 -> 审核锁定；
  4. 相互独立地重启站端 A/B 与平台（锁定后再次重启平台），旧回放被 409 拒绝；
  5. 授权 G1/G2 部分重叠 + 显式版本优先级；撤 G1（grant 作用域）-> 部分译文隐藏；
     再按 work 作用域全撤 -> 仅原文可发布；每次撤权后重新导出；
  6. 六个公开文件经 HTTP 真实下发，独立解析器（scripts/independent_verify.py）
     验收文件 vs /public/cues vs 检索索引同一可见范围；
  7. 同格式 parse->render 逐字节稳定、精确有理数换算断言；
  8. 特殊换行样例经平台直接导入两种格式并验收；
  9. 伴随清单导入全新库复现六文件逐字节一致；HTTP 回导后再发布与 R3 字节相同。

每次运行清空 runtime/acceptance，因此可反复重跑。

用法：
    python3 scripts/acceptance.py [--keep]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import traceback
import urllib.parse
import urllib.request
from fractions import Fraction
from typing import Any

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from subtitle_exchange.httpclient import HttpError, get_json, request_json  # noqa: E402
from subtitle_exchange.ingest import edit_op  # noqa: E402
from subtitle_exchange.parsers.srt import parse_srt  # noqa: E402
from subtitle_exchange.parsers.vtt import parse_vtt  # noqa: E402
from subtitle_exchange.writers import render_srt, render_vtt  # noqa: E402

RUNTIME = os.path.join(ROOT, "runtime", "acceptance")
SAMPLES = os.path.join(ROOT, "samples")
ADMIN_TOKEN = "admin-demo-token"
TOK_A = "tok-hall-a-demo"
TOK_B = "tok-hall-b-demo"
WORK = "W-QS-01"
WORK_SVTT = "W-SPECIAL-VTT"
WORK_SSRT = "W-SPECIAL-SRT"

CHECKS: list[dict[str, Any]] = []
FAILURES: list[str] = []
PROCS: list[subprocess.Popen] = []
LOG_HANDLES: list[Any] = []


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------
def check(name: str, ok: bool, detail: str = "") -> bool:
    CHECKS.append({"name": name, "ok": bool(ok), "detail": str(detail)[:1000]})
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        FAILURES.append(name)
    return bool(ok)


def section(title: str) -> None:
    print("\n" + "=" * 78)
    print(f"  {title}")
    print("=" * 78)


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def run_cli(args: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    cmd = [sys.executable, "-I", os.path.join(ROOT, "launch_platform.py")] + args
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        print("CLI FAILED:", " ".join(args))
        print("STDOUT:", proc.stdout[-3000:])
        print("STDERR:", proc.stderr[-3000:])
        raise RuntimeError(f"CLI 失败: {args[0]} rc={proc.returncode}")
    return proc


def spawn_server(launcher: str, args: list[str], log_name: str, mode: str = "w") -> subprocess.Popen:
    log_path = os.path.join(RUNTIME, "logs", log_name)
    fh = open(log_path, mode, encoding="utf-8")
    LOG_HANDLES.append(fh)
    cmd = [sys.executable, "-I", os.path.join(ROOT, launcher)] + args
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    p = subprocess.Popen(cmd, cwd=ROOT, stdout=fh, stderr=subprocess.STDOUT, env=env)
    PROCS.append(p)
    return p


def stop_proc(p: subprocess.Popen, name: str) -> None:
    if p.poll() is None:
        p.terminate()
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait(timeout=10)
    print(f"[restart] {name} 已停止 (rc={p.returncode})")


def wait_health(port: int, name: str, proc: subprocess.Popen | None = None,
                timeout: float = 40.0) -> dict:
    deadline = time.time() + timeout
    last = "未开始"
    while time.time() < deadline:
        if proc is not None and proc.poll() is not None:
            log = os.path.join(RUNTIME, "logs", f"{name}.log")
            tail = ""
            if os.path.exists(log):
                with open(log, encoding="utf-8", errors="replace") as f:
                    tail = f.read()[-3000:]
            raise RuntimeError(f"{name} 进程提前退出 rc={proc.returncode}\n{tail}")
        try:
            status, body = get_json(f"http://127.0.0.1:{port}/health", timeout=2)
            if status == 200 and body.get("ok"):
                return body
        except Exception as exc:  # noqa: BLE001
            last = repr(exc)
        time.sleep(0.4)
    raise RuntimeError(f"等待 {name} 健康检查超时: {last}")


def api(method: str, port: int, path: str, payload: dict | None = None,
        headers: dict[str, str] | None = None, expect_error: bool = False
        ) -> tuple[int, dict]:
    url = f"http://127.0.0.1:{port}{path}"
    try:
        return request_json(method, url, payload=payload, headers=headers, timeout=60)
    except HttpError as exc:
        if expect_error:
            return exc.status, exc.body
        raise


def admin_headers() -> dict[str, str]:
    return {"X-Admin-Token": ADMIN_TOKEN}


def site_headers(site_id: str, token: str) -> dict[str, str]:
    return {"X-Site-Id": site_id, "X-Site-Token": token}


def read_sample(name: str, binary: bool = False):
    path = os.path.join(SAMPLES, name)
    if binary:
        with open(path, "rb") as f:
            return f.read()
    with open(path, encoding="utf-8") as f:
        return f.read()


def db_rows(path: str, sql: str, params: tuple = ()) -> list[dict]:
    con = sqlite3.connect(path, timeout=15)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql, params).fetchall()]
    finally:
        con.close()


def run_independent_verify(port: int, work_id: str, release_dir: str, report_name: str,
                             expects: list[str], forbids: list[str]) -> dict:
    report_path = os.path.join(RUNTIME, "reports", report_name)
    cmd = [sys.executable, os.path.join(ROOT, "scripts", "independent_verify.py"),
           "--base-url", f"http://127.0.0.1:{port}", "--work-id", work_id,
           "--release-dir", release_dir, "--report-out", report_path]
    for e in expects:
        cmd += ["--expect", e]
    for f in forbids:
        cmd += ["--forbidden", f]
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=120)
    print(proc.stdout.strip())
    if proc.returncode != 0:
        print(proc.stderr[-3000:])
    report = {}
    if os.path.exists(report_path):
        with open(report_path, encoding="utf-8") as f:
            report = json.load(f)
    return {"rc": proc.returncode, "report": report, "stdout": proc.stdout}


def drift_check_release(release: dict, label: str) -> None:
    """生产解析器 parse->render 两次，逐字节稳定；时间码不漂移。

    撤权后译文文件可能是合法的空 SRT（0 字节）或仅 WEBVTT 头，
    生产导入解析器对“零 cue 输入”会报错，但交付形态本身必须确定性稳定。
    """
    d = release["dir"]
    visible_tr = release.get("counts", {}).get("translation_cues_visible", -1)
    for art in release["artifacts"]:
        key, fname = art["key"], art["filename"]
        with open(os.path.join(d, fname), encoding="utf-8") as f:
            original = f.read()

        if key.startswith("translation") and visible_tr == 0:
            if key.endswith("srt"):
                check(f"drift-empty:{label}:{key}", original == "",
                      f"空译文 SRT 应为 0 字节，实际 {len(original)}")
                continue
            header_line = original.splitlines()[0] if original.splitlines() else "WEBVTT"
            title = header_line[len("WEBVTT"):].lstrip(" \t-").strip() or None
            check(f"drift-empty:{label}:{key}", render_vtt([], title=title) == original,
                  f"空译文 VTT 头不稳定: {original!r}")
            continue

        if key.endswith("srt"):
            r1 = parse_srt(original)
            rendered1 = render_srt(r1.cues)
            title = None
        else:
            r1 = parse_vtt(original)
            title = r1.meta.get("title")
            rendered1 = render_vtt(r1.cues, title=title)
        r2 = parse_content_again(key, rendered1)
        rendered2 = render_for(key, r2.cues, title)
        times1 = [(c.start_ms, c.end_ms) for c in r1.cues]
        times2 = [(c.start_ms, c.end_ms) for c in r2.cues]
        check(f"drift-byte-stable:{label}:{key}", rendered1 == original,
              f"首次 parse->render 与交付文件不一致 (title={title!r})")
        check(f"drift-repeat-stable:{label}:{key}", rendered2 == rendered1 and times2 == times1,
              "第二次循环出现字节或时间漂移")


def parse_content_again(key: str, text: str):
    return parse_srt(text) if key.endswith("srt") else parse_vtt(text)


def render_for(key: str, cues, title):
    return render_srt(cues) if key.endswith("srt") else render_vtt(cues, title=title)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true", help="失败时也保留运行目录（默认每次清空重建）")
    args = ap.parse_args()

    if os.path.exists(RUNTIME):
        shutil.rmtree(RUNTIME, ignore_errors=True)
    for sub in ("logs", "reports", "sites", "public"):
        os.makedirs(os.path.join(RUNTIME, sub), exist_ok=True)

    report: dict[str, Any] = {"started_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "checks": CHECKS}
    plat_p = site_a_p = site_b_p = None
    try:
        # ---------------------------------------------------------------
        section("阶段 0：生成样例（帧率交换文件 / 毫秒 VTT / 特殊换行）")
        gen = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "make_samples.py")],
                              cwd=ROOT, capture_output=True, text=True, timeout=60)
        print(gen.stdout)
        check("samples-generate", gen.returncode == 0, gen.stderr[-1000:])
        expected = json.loads(read_sample("special_expected.json"))

        # 精确有理数换算断言（帧 -> Fraction 毫秒 -> 声明舍入）
        from subtitle_exchange.timecode import frame_to_ms_exact, round_ms
        check("rational-24000-1001-frame24-exact-1001",
              frame_to_ms_exact(24, "24000/1001") == Fraction(1001, 1))
        check("rational-seg005-end-half-up-12513",
              round_ms("25025/2", "half_up") == 12513)
        check("rational-frame1-rounded-42",
              round_ms(frame_to_ms_exact(1, "24000/1001"), "half_up") == 42)

        # ---------------------------------------------------------------
        section("阶段 1：初始化平台库、注册两个独立站点、创建作品（CLI）")
        plat_db = os.path.join(RUNTIME, "platform.db")
        db_a = os.path.join(RUNTIME, "sites", "hall-a.db")
        db_b = os.path.join(RUNTIME, "sites", "hall-b.db")
        public_root = os.path.join(RUNTIME, "public")

        run_cli(["init-db", "--db", plat_db])
        run_cli(["register-site", "--db", plat_db, "--site-id", "hall-a", "--token", TOK_A,
                 "--name", "青石会堂 A（东巷）"])
        run_cli(["register-site", "--db", plat_db, "--site-id", "hall-b", "--token", TOK_B,
                 "--name", "青石会堂 B（西巷）"])
        run_cli(["create-work", "--db", plat_db, "--work-id", WORK,
                 "--title", "青石社区会堂 · 春季邻里讲座"])
        run_cli(["create-work", "--db", plat_db, "--work-id", WORK_SVTT,
                 "--title", "特殊换行样例 VTT"])
        run_cli(["create-work", "--db", plat_db, "--work-id", WORK_SSRT,
                 "--title", "特殊换行样例 SRT"])
        sites = db_rows(plat_db, "SELECT site_id FROM sites ORDER BY site_id")
        check("platform-sites-registered", [r["site_id"] for r in sites] == ["hall-a", "hall-b"])

        p_plat, p_a, p_b = free_port(), free_port(), free_port()
        with open(os.path.join(RUNTIME, "run_info.json"), "w", encoding="utf-8") as f:
            json.dump({"ports": {"platform": p_plat, "site_a": p_a, "site_b": p_b},
                       "tokens": {"admin": ADMIN_TOKEN, "hall-a": TOK_A, "hall-b": TOK_B}},
                      f, ensure_ascii=False, indent=2)

        # ---------------------------------------------------------------
        section("阶段 2：平台未启动 —— 两个站端独立启动并离线导入/修改")
        site_a_args = ["serve-site", "--db", db_a, "--site-id", "hall-a", "--site-token", TOK_A,
                       "--platform-url", f"http://127.0.0.1:{p_plat}", "--host", "127.0.0.1",
                       "--port", str(p_a)]
        site_b_args = ["serve-site", "--db", db_b, "--site-id", "hall-b", "--site-token", TOK_B,
                       "--platform-url", f"http://127.0.0.1:{p_plat}", "--host", "127.0.0.1",
                       "--port", str(p_b)]
        site_a_p = spawn_server("launch_site.py", site_a_args, "site-a.log")
        site_b_p = spawn_server("launch_site.py", site_b_args, "site-b.log")
        ha = wait_health(p_a, "site-a", site_a_p)
        hb = wait_health(p_b, "site-b", site_b_p)
        check("site-a-health-offline", ha["role"] == "site" and ha["site_id"] == "hall-a")
        check("site-b-health-offline", hb["role"] == "site" and hb["site_id"] == "hall-b")

        frame_content = read_sample("hall_a_frame_exchange.json")
        vtt_content = read_sample("hall_b_web.vtt")

        st, ra = api("POST", p_a, "/site/ingest", {
            "format": "frame_exchange", "filename": "hall_a_frame_exchange.json",
            "batch_id": "batch-a-ingest",
            "content": frame_content})
        check("site-a-ingest-frame", st == 201 and ra.get("ops") == 8
              and ra["parse_meta"]["kind"] == "frame-exchange",
              json.dumps(ra, ensure_ascii=False)[:500])

        st, rb = api("POST", p_b, "/site/ingest", {
            "format": "webvtt", "filename": "hall_b_web.vtt", "work_id": WORK,
            "batch_id": "batch-b-ingest",
            "content": vtt_content,
            "options": {"bilingual": True, "track_separator": "---",
                        "default_translator_id": "tr-chen"}})
        check("site-b-ingest-vtt-ms", st == 201 and rb.get("ops") == 8
              and rb["parse_meta"]["parser"] == "webvtt-parser",
              json.dumps(rb, ensure_ascii=False)[:500])

        # 两站对同一原文 seg-007 分别离线修改（冲突伏笔）
        cf = expected["conflict"]
        st, ea = api("POST", p_a, "/site/edit", {
            "work_id": WORK, "segment_key": "seg-007", "track_role": "source",
            "text": cf["site_a_text"], "revision_id": cf["site_a_revision"],
            "parent_revision_id": "hall-a:seg-007:source:base",
            "speaker": "林秀兰（主持人）", "batch_id": "batch-a-edit-demo"})
        check("site-a-offline-edit", st == 201 and ea.get("revision_id") == cf["site_a_revision"], str(ea)[:300])
        st, eb = api("POST", p_b, "/site/edit", {
            "work_id": WORK, "segment_key": "seg-007", "track_role": "source",
            "text": cf["site_b_text"], "revision_id": cf["site_b_revision"],
            "parent_revision_id": "hall-b:seg-007:source:base",
            "speaker": "林秀兰（主持人）", "batch_id": "batch-b-edit-demo"})
        check("site-b-offline-edit", st == 201 and eb.get("revision_id") == cf["site_b_revision"], str(eb)[:300])

        out_a = api("GET", p_a, "/site/outbox")[1]["outbox"]
        out_b = api("GET", p_b, "/site/outbox")[1]["outbox"]
        check("offline-outbox-pending-a", len(out_a) == 2 and all(e["status"] == "pending" for e in out_a),
              f"{[(e['batch_id'], e['status']) for e in out_a]}")
        check("offline-outbox-pending-b", len(out_b) == 2 and all(e["status"] == "pending" for e in out_b),
              f"{[(e['batch_id'], e['status']) for e in out_b]}")
        seg7_a = api("GET", p_a, "/site/segments/seg-007")[1]
        check("site-a-local-edit-persisted",
              any(r["revision_id"] == cf["site_a_revision"] and r["text"] == cf["site_a_text"]
                  for r in seg7_a["revisions"]))

        # ---------------------------------------------------------------
        section("阶段 3：启动平台，两站先后同步；冲突产生且两套修改都保留")
        plat_args = ["serve-platform", "--db", plat_db, "--public-root", public_root,
                     "--host", "127.0.0.1", "--port", str(p_plat),
                     "--admin-token", ADMIN_TOKEN]
        plat_p = spawn_server("launch_platform.py", plat_args, "platform.log")
        hp = wait_health(p_plat, "platform", plat_p)
        check("platform-health", hp["role"] == "platform" and hp["counts"]["sites"] == 2,
              json.dumps(hp.get("counts"), ensure_ascii=False))

        st, sync_a = api("POST", p_a, "/site/sync", {})
        check("site-a-sync-ok", st == 200 and len(sync_a["sent"]) == 2 and not sync_a["failed"],
              json.dumps(sync_a, ensure_ascii=False)[:800])
        st, sync_b = api("POST", p_b, "/site/sync", {})
        check("site-b-sync-ok", st == 200 and len(sync_b["sent"]) == 2 and not sync_b["failed"],
              json.dumps(sync_b, ensure_ascii=False)[:800])

        # 发件箱全部 acked
        out_a2 = api("GET", p_a, "/site/outbox")[1]["outbox"]
        out_b2 = api("GET", p_b, "/site/outbox")[1]["outbox"]
        check("outbox-acked-a", all(e["status"] == "acked" for e in out_a2))
        check("outbox-acked-b", all(e["status"] == "acked" for e in out_b2))
        sync_again = api("POST", p_a, "/site/sync", {})[1]
        check("sync-empty-after-acked", sync_again["sent"] == [] and sync_again["pending_remaining"] == 0)

        # 平台冲突
        st, confs = api("GET", p_plat, "/api/conflicts?status=open", headers=admin_headers())
        open_conflicts = confs["conflicts"]
        check("conflict-created-one", len(open_conflicts) == 1 and open_conflicts[0]["conflict_id"] == "CF-seg-007",
              json.dumps(open_conflicts, ensure_ascii=False)[:600])
        c = open_conflicts[0]
        check("conflict-keeps-both-revisions",
              c["revision_a"] == cf["site_a_revision"] and c["revision_b"] == cf["site_b_revision"],
              f"{c['revision_a']} vs {c['revision_b']}")

        revs = db_rows(plat_db,
                       "SELECT revision_id, site_id, status, text FROM track_revisions "
                       "WHERE segment_key='seg-007' AND track_role='source' ORDER BY revision_id")
        texts = {r["revision_id"]: r for r in revs}
        check("both-conflicting-texts-retained-in-sqlite",
              texts.get(cf["site_a_revision"], {}).get("text") == cf["site_a_text"]
              and texts.get(cf["site_b_revision"], {}).get("text") == cf["site_b_text"],
              json.dumps(revs, ensure_ascii=False)[:800])
        check("conflict-revisions-status",
              texts[cf["site_a_revision"]]["status"] in ("conflict", "current")
              and texts[cf["site_b_revision"]]["status"] == "conflict")

        # batch_id 幂等：用 A 站发件箱里保存的原始信封直接重放
        a_ingest_evt = next(e for e in out_a2 if e["batch_id"] == "batch-a-ingest")
        envelope = json.loads(a_ingest_evt["payload_json"])
        st, replay = api("POST", p_plat, "/api/sync/batch", envelope,
                         headers=site_headers("hall-a", TOK_A))
        check("batch-idempotent-replay", st == 200 and replay.get("idempotent_replay") is True,
              f"status={st} replay={json.dumps(replay, ensure_ascii=False)[:300]}")

        # 站点鉴权失败
        st, bad = api("POST", p_plat, "/api/sync/batch", envelope,
                      headers=site_headers("hall-a", "wrong-token"), expect_error=True)
        check("site-token-auth-enforced", st == 401 and bad.get("error_code") == "unauthorized",
              f"{st} {bad}")
        st, admin_bad = api("GET", p_plat, "/api/works", headers={"X-Admin-Token": "nope"},
                            expect_error=True)
        check("admin-token-enforced", st == 401)

        # ---------------------------------------------------------------
        section("阶段 4：相互独立重启 —— 站端 A/B 与平台分别重启，状态持久")
        stop_proc(site_a_p, "site-a")
        site_a_p = spawn_server("launch_site.py", site_a_args, "site-a.log", mode="a")
        ha2 = wait_health(p_a, "site-a-restart", site_a_p)
        seg7_a2 = api("GET", p_a, "/site/segments/seg-007")[1]
        check("site-a-restart-persists-edit", ha2["ok"] and
              any(r["revision_id"] == cf["site_a_revision"] for r in seg7_a2["revisions"]))
        check("site-a-restart-outbox-acked",
              all(e["status"] == "acked" for e in api("GET", p_a, "/site/outbox")[1]["outbox"]))

        stop_proc(site_b_p, "site-b")
        site_b_p = spawn_server("launch_site.py", site_b_args, "site-b.log", mode="a")
        hb2 = wait_health(p_b, "site-b-restart", site_b_p)
        check("site-b-restart-health", hb2["ok"] and hb2["site_id"] == "hall-b")

        stop_proc(plat_p, "platform")
        plat_p = spawn_server("launch_platform.py", plat_args, "platform.log", mode="a")
        hp2 = wait_health(p_plat, "platform-restart", plat_p)
        confs2 = api("GET", p_plat, "/api/conflicts?status=open", headers=admin_headers())[1]["conflicts"]
        check("platform-restart-keeps-open-conflict",
              hp2["ok"] and any(x["conflict_id"] == "CF-seg-007" for x in confs2))

        # ---------------------------------------------------------------
        section("阶段 5：审核锁定 B 方案；再次重启平台；旧回放被抵住")
        st, resolved = api("POST", p_plat, "/api/conflicts/CF-seg-007/resolve",
                           {"chosen_revision_id": cf["chosen"], "reviewer": "acceptance-reviewer",
                            "note": "审核锁定 B 站（西巷）措辞"}, headers=admin_headers())
        check("review-resolve-lock", st == 200 and
              resolved["conflict"]["status"] == "resolved_locked" and
              resolved["conflict"]["resolved_revision_id"] == cf["chosen"] and
              resolved["conflict"]["lock_epoch"] == 1, json.dumps(resolved, ensure_ascii=False)[:400])

        # 锁定后改选必须被拒绝
        st, retwist = api("POST", p_plat, "/api/conflicts/CF-seg-007/resolve",
                          {"chosen_revision_id": cf["site_a_revision"]},
                          headers=admin_headers(), expect_error=True)
        check("lock-immutable-against-reselect", st == 409 and retwist.get("error_code") == "segment_locked")

        # 再次重启平台，验证锁定结果来自 SQLite 而非内存
        stop_proc(plat_p, "platform-after-lock")
        plat_p = spawn_server("launch_platform.py", plat_args, "platform.log", mode="a")
        wait_health(p_plat, "platform-after-lock-restart", plat_p)
        c_after = api("GET", p_plat, "/api/conflicts/CF-seg-007", headers=admin_headers())[1]
        check("lock-survives-platform-restart",
              c_after["conflict"]["status"] == "resolved_locked" and
              c_after["conflict"]["resolved_revision_id"] == cf["chosen"]
              and any(a["action"] == "resolve_lock" for a in c_after["audit"]))
        seg_row = db_rows(plat_db, "SELECT locked_source_rev, current_source_rev, conflict_id "
                                  "FROM segments WHERE segment_key='seg-007'")[0]
        check("sqlite-lock-pointer-persisted",
              seg_row["locked_source_rev"] == cf["chosen"]
              and seg_row["current_source_rev"] == cf["chosen"]
              and seg_row["conflict_id"] == "CF-seg-007")

        # 旧回放 1：B 站编辑批次原样重放（同 batch_id -> 幂等缓存结果）
        out_b_all = api("GET", p_b, "/site/outbox")[1]["outbox"]
        b_edit_evt = next(e for e in out_b_all if e["batch_id"] == "batch-b-edit-demo")
        b_edit_env = json.loads(b_edit_evt["payload_json"])
        st, replay_b = api("POST", p_plat, "/api/sync/batch", b_edit_env,
                           headers=site_headers("hall-b", TOK_B))
        check("old-replay-same-batch-idempotent",
              st == 200 and replay_b.get("idempotent_replay") is True)

        # 旧回放 2：落败修订 id 用新 batch 重投 -> already_recorded，锁定不变
        loser_op = edit_op(WORK, "seg-007", "source", cf["site_a_text"],
                           site_id="hall-a", revision_id=cf["site_a_revision"],
                           parent_revision_id="hall-a:seg-007:source:base")
        st, replay_loser = api("POST", p_plat, "/api/sync/batch",
                               {"batch_id": "replay-loser-new-batch-1", "site_id": "hall-a",
                                "operations": [loser_op]},
                               headers=site_headers("hall-a", TOK_A))
        check("old-replay-loser-revision-recorded",
              st == 200 and replay_loser["outcomes"][0]["result"] == "already_recorded",
              json.dumps(replay_loser, ensure_ascii=False)[:300])

        # 旧回放 3：重启后的“旧发件箱”携带全新 revision_id 试图覆盖锁定 -> 409
        stale_op = edit_op(WORK, "seg-007", "source", "旧回放：试图用旧措辞覆盖审核锁定",
                           site_id="hall-b", revision_id="hall-b:seg-007:stale-replay-001",
                           parent_revision_id="hall-b:seg-007:source:base")
        st, stale_resp = api("POST", p_plat, "/api/sync/batch",
                             {"batch_id": "replay-stale-new-revision-1", "site_id": "hall-b",
                              "operations": [stale_op]},
                             headers=site_headers("hall-b", TOK_B), expect_error=True)
        check("old-replay-stale-new-revision-rejected-409",
              st == 409 and stale_resp.get("error_code") == "segment_locked",
              f"status={st} body={json.dumps(stale_resp, ensure_ascii=False)[:300]}")

        rej = api("GET", p_plat, "/api/sync/rejections", headers=admin_headers())[1]["rejections"]
        check("rejection-audited", any(r["reason"] == "segment_locked" and r["segment_key"] == "seg-007"
                                      and r["batch_id"] == "replay-stale-new-revision-1" for r in rej),
              json.dumps(rej[-3:], ensure_ascii=False)[:500])
        final_seg = db_rows(plat_db, "SELECT text FROM track_revisions WHERE revision_id=?",
                            (cf["chosen"],))
        stale_row = db_rows(plat_db, "SELECT 1 FROM track_revisions WHERE revision_id=?",
                            ("hall-b:seg-007:stale-replay-001",))
        check("lock-result-unchanged-after-replays",
              final_seg and final_seg[0]["text"] == cf["site_b_text"] and not stale_row)

        # ---------------------------------------------------------------
        section("阶段 6：授权 G1/G2（部分重叠 + 显式优先级）-> R1 全量发布与独立验收")
        g1, g2 = expected["grants"]["g1"], expected["grants"]["g2"]
        api("POST", p_plat, "/api/authorizations", {
            "auth_id": g1["auth_id"], "work_id": WORK, "translator_id": "tr-chen",
            "priority": g1["priority"], "version": g1["version"],
            "scope_type": g1["scope_type"], "scope_ref": g1["scope_ref"],
            "granted_at": "2026-11-01T09:00:00+00:00",
            "note": "初始授权：覆盖活动前段 [0,12000ms]"}, headers=admin_headers())
        api("POST", p_plat, "/api/authorizations", {
            "auth_id": g2["auth_id"], "work_id": WORK, "translator_id": "tr-chen",
            "priority": g2["priority"], "version": g2["version"],
            "scope_type": g2["scope_type"], "scope_ref": g2["scope_ref"],
            "granted_at": "2026-11-20T09:00:00+00:00",
            "note": "后补授权：覆盖 [10000,22022]，与 G1 部分重叠，显式高优先级"},
            headers=admin_headers())

        # DB 时间与样例精确换算逐字段一致
        seg_times = {r["segment_key"]: r for r in db_rows(
            plat_db, "SELECT segment_key,start_ms_exact,end_ms_exact,pub_start_ms,pub_end_ms "
                     "FROM segments WHERE work_id=? ORDER BY seq", (WORK,))}
        time_ok = True
        for key, exp_t in expected["timing"].items():
            got = seg_times.get(key)
            if not got or got["start_ms_exact"] != exp_t["start_ms_exact"] \
                    or got["end_ms_exact"] != exp_t["end_ms_exact"] \
                    or got["pub_start_ms"] != exp_t["pub_start_ms"] \
                    or got["pub_end_ms"] != exp_t["pub_end_ms"]:
                time_ok = False
                print("  TIME MISMATCH", key, got, exp_t)
        check("time-conversion-exact-rational-and-rounded-persisted", time_ok)

        st, p1 = api("POST", p_plat, "/api/publish",
                     {"work_id": WORK, "note": "R1 双授权生效"}, headers=admin_headers())
        p1 = p1["publish"]
        check("publish-r1-counts", st == 201 and p1["counts"]["source_cues"] == 8
              and p1["counts"]["translation_cues_visible"] == 8
              and p1["counts"]["bilingual_cues"] == 8, json.dumps(p1["counts"], ensure_ascii=False))
        report["releases"] = report.get("releases", {})
        report["releases"]["R1"] = {"release_id": p1["release_id"], "dir": p1["dir"]}

        scope1 = api("GET", p_plat, f"/public/scope?work_id={WORK}")[1]
        dec1 = {d["segment_key"]: d for d in scope1["decisions"]}
        check("r1-priority-overlap-seg45-decisive-g2",
              dec1["seg-004"]["decisive_auth"] == "AUTH-CHEN-SUPP-2"
              and dec1["seg-005"]["decisive_auth"] == "AUTH-CHEN-SUPP-2"
              and set(dec1["seg-004"]["candidate_auths"]) == {g1["auth_id"], g2["auth_id"]},
              json.dumps({k: dec1[k] for k in ("seg-004", "seg-005")}, ensure_ascii=False)[:500])
        check("r1-early-segments-g1",
              all(dec1[k]["visible"] and dec1[k]["decisive_auth"] == g1["auth_id"]
                  for k in ("seg-001", "seg-002", "seg-003")))
        check("r1-late-segments-g2",
              all(dec1[k]["visible"] and dec1[k]["decisive_auth"] == g2["auth_id"]
                  for k in ("seg-006", "seg-007", "seg-008")))
        # seg-007 公开原文必须是审核锁定的 B 方案
        cues7 = api("GET", p_plat, f"/public/cues?work_id={WORK}&kind=source")[1]["cues"]
        s7 = next(c for c in cues7 if c["segment_key"] == "seg-007")
        check("public-source-seg007-is-locked-version", s7["text"] == cf["site_b_text"], s7["text"])

        # 生产解析器往返不漂移
        drift_check_release(p1, "R1")

        # HTTP 下发真实文件与磁盘逐字节一致 + Content-Type
        for art in p1["artifacts"]:
            url = f"http://127.0.0.1:{p_plat}/public/files/{WORK}/{art['key']}"
            with urllib.request.urlopen(url, timeout=20) as resp:
                served = resp.read()
                ctype = resp.headers.get("Content-Type", "")
            disk = open(os.path.join(p1["dir"], art["filename"]), "rb").read()
            check(f"http-file-bytes:{art['key']}", served == disk and
                  ("subrip" in ctype if art["key"].endswith("srt") else "text/vtt" in ctype),
                  f"ctype={ctype} bytes={len(served)}")

        # 独立解析器验收 R1
        v1 = run_independent_verify(
            p_plat, WORK, p1["dir"], "verify-r1.json",
            expects=["source=8", "translation=8", "bilingual=8"], forbids=[])
        check("independent-verify-r1", v1["rc"] == 0 and v1["report"].get("ok") is True,
              f"rc={v1['rc']}")

        # 检索索引与文件同范围（API 级抽查）
        h_zh = api("GET", p_plat, "/public/search?q=" + urllib.parse.quote("春季养生")
                   + f"&work_id={WORK}")[1]["hits"]
        check("search-chinese-source-index", any(h["segment_key"] == "seg-002" for h in h_zh),
              f"{len(h_zh)} hits")
        h_en = api("GET", p_plat, "/public/search?q=spring%20health&work_id=" + WORK
                   + "&kind=translation")[1]["hits"]
        check("search-english-translation-index-r1", any(h["segment_key"] == "seg-002" for h in h_en),
              f"{len(h_en)} hits")

        # ---------------------------------------------------------------
        section("阶段 7：撤回 G1（声明 grant 作用域）-> R2 部分译文不可见并再导出")
        r1 = expected["revocations"]["r1"]
        st, rv1 = api("POST", p_plat, "/api/revocations", {
            "revocation_id": r1["revocation_id"], "auth_id": r1["auth_id"],
            "translator_id": "tr-chen", "work_id": WORK,
            "scope_type": r1["scope_type"], "scope_ref": {},
            "reason": "验收：仅撤回初始授权 G1 本身"}, headers=admin_headers())
        check("revoke-g1-created", st == 201 and rv1["revocation"]["revocation_id"] == r1["revocation_id"])

        st, p2resp = api("POST", p_plat, "/api/publish",
                         {"work_id": WORK, "note": "R2 撤回 G1（grant 作用域）"},
                         headers=admin_headers())
        p2 = p2resp["publish"]
        report["releases"]["R2"] = {"release_id": p2["release_id"], "dir": p2["dir"]}
        check("publish-r2-partial", p2["counts"]["translation_cues_visible"] == 5 and
              p2["counts"]["visible_translation_keys"] == expected["visible_after_revoke_g1"],
              json.dumps(p2["counts"]["visible_translation_keys"], ensure_ascii=False))
        scope2 = api("GET", p_plat, f"/public/scope?work_id={WORK}")[1]
        dec2 = {d["segment_key"]: d for d in scope2["decisions"]}
        check("r2-early-hidden-via-g1-revocation",
              all(not dec2[k]["visible"] for k in ("seg-001", "seg-002", "seg-003"))
              and all(g1["auth_id"] in dec2[k]["hidden_by_revocations"] for k in ("seg-001", "seg-002", "seg-003")),
              json.dumps({k: dec2[k] for k in ("seg-001", "seg-002")}, ensure_ascii=False)[:500])
        check("r2-overlap-survives-via-g2-priority",
              all(dec2[k]["visible"] and dec2[k]["decisive_auth"] == g2["auth_id"]
                  for k in expected["visible_after_revoke_g1"]))

        drift_check_release(p2, "R2")
        v2 = run_independent_verify(
            p_plat, WORK, p2["dir"], "verify-r2.json",
            expects=["source=8", "translation=5", "bilingual=8"],
            forbids=["Good evening, everyone!"])
        check("independent-verify-r2-revoked-partial", v2["rc"] == 0 and v2["report"].get("ok") is True)

        # 撤权短语在检索索引中也消失，保留的英文仍可检索
        h_gone = api("GET", p_plat, "/public/search?q=Good%20evening&work_id=" + WORK)[1]["hits"]
        check("r2-search-hidden-phrase-gone", len(h_gone) == 0, f"{len(h_gone)} hits")
        h_keep = api("GET", p_plat, "/public/search?q=simple%20exercises&work_id=" + WORK
                     + "&kind=translation")[1]["hits"]
        check("r2-search-kept-g2-phrase", any(h["segment_key"] == "seg-004" for h in h_keep))
        src_srt_r2 = open(os.path.join(p2["dir"], f"{WORK}.src.zh.srt"), encoding="utf-8").read()
        check("r2-source-still-full-8", src_srt_r2.count("-->") == 8)

        # ---------------------------------------------------------------
        section("阶段 8：特殊换行样例经平台直接导入 SRT 与 WebVTT 并验收")
        svtt = read_sample("special_linebreaks.vtt")
        ssrt = read_sample("special_linebreaks.srt")
        st, imp_v = api("POST", p_plat, "/api/import", {
            "format": "webvtt", "filename": "special_linebreaks.vtt",
            "work_id": WORK_SVTT, "content": svtt,
            "options": {"detect_overlap": False}}, headers=admin_headers())
        check("platform-direct-import-special-vtt", st == 200 and imp_v["parse_meta"]["cues"] == 3,
              json.dumps(imp_v, ensure_ascii=False)[:400])
        st, imp_s = api("POST", p_plat, "/api/import", {
            "format": "srt", "filename": "special_linebreaks.srt",
            "work_id": WORK_SSRT, "content": ssrt,
            "options": {"detect_overlap": False}}, headers=admin_headers())
        check("platform-direct-import-special-srt", st == 200 and imp_s["parse_meta"]["cues"] == 3,
              json.dumps(imp_s, ensure_ascii=False)[:400])

        st, pv = api("POST", p_plat, "/api/publish", {"work_id": WORK_SVTT, "note": "特殊换行 VTT"},
                     headers=admin_headers())
        pv = pv["publish"]
        st, ps = api("POST", p_plat, "/api/publish", {"work_id": WORK_SSRT, "note": "特殊换行 SRT"},
                     headers=admin_headers())
        ps = ps["publish"]
        report["releases"]["SPECIAL-VTT"] = {"release_id": pv["release_id"], "dir": pv["dir"]}
        report["releases"]["SPECIAL-SRT"] = {"release_id": ps["release_id"], "dir": ps["dir"]}

        cues_v = api("GET", p_plat, f"/public/cues?work_id={WORK_SVTT}&kind=source")[1]["cues"]
        got_v = [c["text"] for c in sorted(cues_v, key=lambda c: c["start_ms"])]
        check("special-vtt-linebreaks-exact", got_v == expected["special_vtt"]["texts"],
              json.dumps(got_v, ensure_ascii=False)[:600])
        cues_s = api("GET", p_plat, f"/public/cues?work_id={WORK_SSRT}&kind=source")[1]["cues"]
        got_s = [c["text"] for c in sorted(cues_s, key=lambda c: c["start_ms"])]
        check("special-srt-linebreaks-exact", got_s == expected["special_srt"]["texts"],
              json.dumps(got_s, ensure_ascii=False)[:600])

        drift_check_release(pv, "SPECIAL-VTT")
        drift_check_release(ps, "SPECIAL-SRT")
        vv = run_independent_verify(p_plat, WORK_SVTT, pv["dir"], "verify-special-vtt.json",
                                    expects=["source=3", "translation=0", "bilingual=3"], forbids=[])
        check("independent-verify-special-vtt", vv["rc"] == 0 and vv["report"].get("ok") is True)
        vs = run_independent_verify(p_plat, WORK_SSRT, ps["dir"], "verify-special-srt.json",
                                    expects=["source=3", "translation=0", "bilingual=3"], forbids=[])
        check("independent-verify-special-srt", vs["rc"] == 0 and vs["report"].get("ok") is True)
        h_sp = api("GET", p_plat, "/public/search?q=" + urllib.parse.quote("青石巷")
                   + f"&work_id={WORK_SVTT}")[1]["hits"]
        check("special-chinese-bigram-search", any(h["segment_key"] == "sb-vtt-2" for h in h_sp))
        h_sp2 = api("GET", p_plat, "/public/search?q=Special%20break&work_id=" + WORK_SSRT)[1]["hits"]
        check("special-latin-search", any(h["segment_key"].endswith("cue-003") for h in h_sp2))

        # ---------------------------------------------------------------
        section("阶段 9：按 work 作用域全撤 -> R3 译文全部不可见，原文单独合法发布")
        r2 = expected["revocations"]["r2"]
        api("POST", p_plat, "/api/revocations", {
            "revocation_id": r2["revocation_id"], "translator_id": "tr-chen", "work_id": WORK,
            "scope_type": r2["scope_type"], "scope_ref": {},
            "reason": "验收：按声明作用域撤回 tr-chen 在 W-QS-01 的全部译文授权"},
            headers=admin_headers())
        st, p3resp = api("POST", p_plat, "/api/publish",
                         {"work_id": WORK, "note": "R3 全撤权再导出"}, headers=admin_headers())
        p3 = p3resp["publish"]
        report["releases"]["R3"] = {"release_id": p3["release_id"], "dir": p3["dir"],
                                    "manifest": p3["manifest_path"]}
        check("publish-r3-no-translation", p3["counts"]["translation_cues_visible"] == 0
              and p3["counts"]["source_cues"] == 8 and p3["counts"]["bilingual_cues"] == 8,
              json.dumps(p3["counts"], ensure_ascii=False))

        tr_srt_path = os.path.join(p3["dir"], f"{WORK}.tr.en.srt")
        tr_vtt_path = os.path.join(p3["dir"], f"{WORK}.tr.en.vtt")
        check("r3-translation-srt-empty", os.path.getsize(tr_srt_path) == 0)
        check("r3-translation-vtt-header-only",
              open(tr_vtt_path, encoding="utf-8").read().strip() == f"WEBVTT - 青石社区会堂 · 春季邻里讲座")
        src_srt3 = open(os.path.join(p3["dir"], f"{WORK}.src.zh.srt"), encoding="utf-8").read()
        src_vtt3 = open(os.path.join(p3["dir"], f"{WORK}.src.zh.vtt"), encoding="utf-8").read()
        check("r3-source-srt-8-locked", src_srt3.count("-->") == 8 and cf["site_b_text"] in src_srt3)
        check("r3-source-vtt-8-locked", src_vtt3.count("-->") == 8 and cf["site_b_text"] in src_vtt3)
        bi3 = open(os.path.join(p3["dir"], f"{WORK}.bi.zh-en.vtt"), encoding="utf-8").read()
        # 双语文件中不应再有任何英文字母词（WEBVTT 头与作品 id 不含在 cue 内；标题含中文）
        cue_part = bi3.split("\n\n", 1)[1] if "\n\n" in bi3 else bi3
        check("r3-bilingual-degenerates-to-source-only",
              not re.search(r"[A-Za-z]{2,}", cue_part), cue_part[:200])

        drift_check_release(p3, "R3")
        v3 = run_independent_verify(
            p_plat, WORK, p3["dir"], "verify-r3.json",
            expects=["source=8", "translation=0", "bilingual=8"],
            forbids=["Good evening, everyone!", "spring health",
                     "Thank you all for coming, neighbors."])
        check("independent-verify-r3-full-revocation", v3["rc"] == 0 and v3["report"].get("ok") is True)

        # 公开端文件与索引在 R3 同一范围
        h_en3 = api("GET", p_plat, "/public/search?q=welcome&work_id=" + WORK)[1]["hits"]
        h_en3b = api("GET", p_plat, "/public/search?q=exercises&work_id=" + WORK)[1]["hits"]
        h_zh3 = api("GET", p_plat, "/public/search?q=" + urllib.parse.quote("春季养生")
                    + f"&work_id={WORK}")[1]["hits"]
        check("r3-search-english-empty", len(h_en3) == 0 and len(h_en3b) == 0)
        check("r3-search-chinese-still-visible", any(h["segment_key"] == "seg-002" for h in h_zh3))
        # 当前发布指针指向 R3，HTTP 文件即 R3 磁盘文件
        rel_now = api("GET", p_plat, f"/public/scope?work_id={WORK}")[1]
        check("public-pointer-is-r3", rel_now["release_id"] == p3["release_id"])

        # ---------------------------------------------------------------
        section("阶段 10：伴随清单可重新导入 —— 全新库逐字节复现 + HTTP 回导再发布不漂移")
        manifest_path = p3["manifest_path"]
        mv = run_cli(["manifest-verify", "--manifest", manifest_path,
                      "--out-root", os.path.join(RUNTIME, "manifest-repro")])
        mv_report = json.loads(mv.stdout)
        check("manifest-verify-cli-ok", mv_report.get("ok") is True,
              json.dumps({c["key"]: c["match"] for c in mv_report.get("compared", [])}, ensure_ascii=False))
        manifest_doc = json.loads(read_sample_rel(manifest_path))
        check("manifest-declares-lossless-fields",
              os.path.basename(manifest_path) == "manifest.json"
              and len(manifest_doc.get("lossless_only_fields", [])) >= 8
              and manifest_doc.get("kind") == "companion-manifest")

        manifest_text = open(manifest_path, encoding="utf-8").read()
        st, mi = api("POST", p_plat, "/api/manifest/import", {"content": manifest_text},
                     headers=admin_headers())
        check("http-manifest-reimport", st == 201 and mi.get("ok") is True
              and mi.get("work_id") == WORK,
              json.dumps(mi, ensure_ascii=False)[:500])

        st, p4resp = api("POST", p_plat, "/api/publish",
                         {"work_id": WORK, "note": "R4 清单回导后再发布"}, headers=admin_headers())
        p4 = p4resp["publish"]
        report["releases"]["R4"] = {"release_id": p4["release_id"], "dir": p4["dir"]}
        same_bytes = True
        diffs = []
        for a3 in p3["artifacts"]:
            f3 = open(os.path.join(p3["dir"], a3["filename"]), "rb").read()
            f4 = open(os.path.join(p4["dir"], a3["filename"]), "rb").read()
            if f3 != f4:
                same_bytes = False
                diffs.append(a3["key"])
        check("manifest-reimport-republish-byte-identical", same_bytes, f"diff={diffs}")
        v4 = run_independent_verify(p_plat, WORK, p4["dir"], "verify-r4.json",
                                    expects=["source=8", "translation=0", "bilingual=8"], forbids=[])
        check("independent-verify-r4", v4["rc"] == 0 and v4["report"].get("ok") is True)

        # 公开作品列表
        works = api("GET", p_plat, "/public/works")[1]["works"]
        check("public-works-list", {w["work_id"] for w in works} ==
              {WORK, WORK_SVTT, WORK_SSRT}, json.dumps([w["work_id"] for w in works], ensure_ascii=False))

        # ---------------------------------------------------------------
        section("阶段 11：另起一个干净平台实例，直接导入帧率交换文件并交付验收")
        # 主流程的帧率样例经站端解析+同步；这里证明平台自身的 /api/import
        # 也能直接吃“有帧率的字幕交换文件”，完成精确换算 -> 授权 -> SRT/VTT 交付。
        p_fmt = free_port()
        fmt_db = os.path.join(RUNTIME, "fmt-platform.db")
        fmt_public = os.path.join(RUNTIME, "fmt-public")
        run_cli(["init-db", "--db", fmt_db])
        fmt_args = ["serve-platform", "--db", fmt_db, "--public-root", fmt_public,
                    "--host", "127.0.0.1", "--port", str(p_fmt),
                    "--admin-token", ADMIN_TOKEN]
        fmt_p = spawn_server("launch_platform.py", fmt_args, "fmt-platform.log")
        wait_health(p_fmt, "fmt-platform", fmt_p)

        st, imp_fmt = api("POST", p_fmt, "/api/import", {
            "format": "frame_exchange", "filename": "hall_a_frame_exchange.json",
            "content": frame_content}, headers=admin_headers())
        check("fmt-platform-direct-import-frame-exchange",
              st == 200 and imp_fmt["parse_meta"]["kind"] == "frame-exchange"
              and imp_fmt["parse_meta"]["cues"] == 8
              and imp_fmt["sync"]["counts"].get("current") == 16,
              json.dumps(imp_fmt, ensure_ascii=False)[:500])

        # 干净库中帧换算结果同样落库（有理精确值 + half_up 发布毫秒）
        fmt_seg = {r["segment_key"]: r for r in db_rows(
            fmt_db, "SELECT segment_key,start_ms_exact,end_ms_exact,pub_end_ms "
                    "FROM segments WHERE work_id='W-QS-01'")}
        check("fmt-frame-rational-persisted",
              fmt_seg["seg-005"]["end_ms_exact"] == "25025/2"
              and fmt_seg["seg-005"]["pub_end_ms"] == 12513
              and fmt_seg["seg-001"]["end_ms_exact"] == "2002",
              json.dumps(fmt_seg.get("seg-005"), ensure_ascii=False))

        api("POST", p_fmt, "/api/authorizations", {
            "auth_id": "AUTH-FMT-WORK", "work_id": WORK, "translator_id": "tr-chen",
            "priority": 1, "version": 1, "scope_type": "work", "scope_ref": {}},
            headers=admin_headers())
        st, fmt_pub_resp = api("POST", p_fmt, "/api/publish",
                               {"work_id": WORK, "note": "帧率直导交付"}, headers=admin_headers())
        fmt_pub = fmt_pub_resp["publish"]
        check("fmt-frame-publish-bilingual-8", st == 201
              and fmt_pub["counts"]["source_cues"] == 8
              and fmt_pub["counts"]["translation_cues_visible"] == 8,
              json.dumps(fmt_pub["counts"], ensure_ascii=False))
        report["releases"]["FMT-FRAME"] = {"release_id": fmt_pub["release_id"],
                                            "dir": fmt_pub["dir"], "port": p_fmt}
        vf = run_independent_verify(
            p_fmt, WORK, fmt_pub["dir"], "verify-fmt-frame.json",
            expects=["source=8", "translation=8", "bilingual=8"], forbids=[])
        check("independent-verify-fmt-frame", vf["rc"] == 0 and vf["report"].get("ok") is True)

    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        check("acceptance-exception", False, f"{type(exc).__name__}: {exc}")
    finally:
        # 写报告
        report["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        report["total_checks"] = len(CHECKS)
        report["passed"] = sum(1 for c in CHECKS if c["ok"])
        report["failed"] = len(FAILURES)
        report["failure_names"] = FAILURES
        report["ok"] = not FAILURES
        report_path = os.path.join(RUNTIME, "acceptance-report.json")
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        print("\n" + "#" * 78)
        print(f"  验收报告: {report_path}")
        print(f"  检查 {report['passed']}/{report['total_checks']} 通过；失败 {len(FAILURES)}")
        if FAILURES:
            print("  失败项:")
            for n in FAILURES:
                print("   -", n)
        print("#" * 78)
        # 停止所有子进程
        for p in list(PROCS):
            if p.poll() is None:
                p.terminate()
        deadline = time.time() + 8
        for p in list(PROCS):
            try:
                p.wait(timeout=max(1, deadline - time.time()))
            except subprocess.TimeoutExpired:
                p.kill()
        for fh in LOG_HANDLES:
            try:
                fh.close()
            except OSError:
                pass
        if not args.keep and FAILURES:
            print(f"  运行目录保留于 {RUNTIME} 以便排查（重跑会自动清空）")

    print("ACCEPTANCE", "OK" if not FAILURES else "FAILED")
    return 0 if not FAILURES else 1


def read_sample_rel(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read()


if __name__ == "__main__":
    raise SystemExit(main())
