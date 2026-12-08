#!/usr/bin/env python3
"""直播房间端到端可重跑验收（真实 HTTP 服务，独立进程/独立 SQLite）。

场景覆盖：
  1. 以已有作品开设两个直播房间（同一作品多房间、各自独立交接与确认）；
     导播/站点/观众三类权限分离；
  2. 站端断网录入字幕草稿 -> 站端进程重启 -> 平台恢复后按序续发；
  3. 平台侧乱序到达、同内容重送幂等、同序号不同内容 409 且可查询、
     校对不得后退、已校对范围保护（拒绝可查询、后续序号继续）；
  4. 导播安排/改派切点；确认未齐备时返回缺哪个会堂哪段且观众进度不变；
     确认整批生效（跨交接点/批次边界的字幕按有效区间截取）；
     重试成功确认返回原批次；已确认区间不可改派；
  5. 观众游标分页：空批次也能推进游标；站点补传、导播改派未确认区、
     平台重启后按原游标重读结果逐字节一致（观众重连）。

每次运行清空 runtime/acceptance-live，可反复重跑；端口动态分配。

用法：
    python3 scripts/acceptance_live.py [--keep]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import traceback
from typing import Any

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from subtitle_exchange.httpclient import HttpError, get_json, request_json  # noqa: E402

RUNTIME = os.path.join(ROOT, "runtime", "acceptance-live")
ADMIN_TOKEN = "admin-live-token"
AUDIENCE_TOKEN = "audience-live-token"
TOK = {"hall-a": "tok-live-a", "hall-b": "tok-live-b", "hall-c": "tok-live-c"}
WORK = "W-LIVE-01"
ROOM = "LR-1"
ROOM2 = "LR-2"

CHECKS: list[dict[str, Any]] = []
FAILURES: list[str] = []
PROCS: list[subprocess.Popen] = []
LOG_HANDLES: list[Any] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    CHECKS.append({"name": name, "ok": bool(ok), "detail": str(detail)[:1200]})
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


def admin() -> dict[str, str]:
    return {"X-Admin-Token": ADMIN_TOKEN}


def audience() -> dict[str, str]:
    return {"X-Audience-Token": AUDIENCE_TOKEN}


def site(site_id: str) -> dict[str, str]:
    return {"X-Site-Id": site_id, "X-Site-Token": TOK[site_id]}


def up(seq: int, cue: str, s: int, e: int, text: str) -> dict:
    return {"seq": seq, "kind": "upsert", "cue_id": cue,
            "start_ms": s, "end_ms": e, "text": text}


def dele(seq: int, cue: str) -> dict:
    return {"seq": seq, "kind": "delete", "cue_id": cue}


def proof(seq: int, upto: int) -> dict:
    return {"seq": seq, "kind": "proofread", "upto_ms": upto}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args()

    if os.path.exists(RUNTIME):
        shutil.rmtree(RUNTIME, ignore_errors=True)
    for sub in ("logs", "sites", "public"):
        os.makedirs(os.path.join(RUNTIME, sub), exist_ok=True)

    report: dict[str, Any] = {"started_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "checks": CHECKS}
    plat_p = site_a_p = site_b_p = None
    try:
        # -----------------------------------------------------------
        section("阶段 1：平台库 + 三个会堂站点 + 已有作品；启动平台与两个站端")
        plat_db = os.path.join(RUNTIME, "platform.db")
        db_a = os.path.join(RUNTIME, "sites", "hall-a.db")
        db_b = os.path.join(RUNTIME, "sites", "hall-b.db")
        public_root = os.path.join(RUNTIME, "public")
        run_cli(["init-db", "--db", plat_db])
        for h, name in (("hall-a", "东巷会堂"), ("hall-b", "西巷会堂"), ("hall-c", "备用会堂")):
            run_cli(["register-site", "--db", plat_db, "--site-id", h,
                     "--token", TOK[h], "--name", name])
        run_cli(["create-work", "--db", plat_db, "--work-id", WORK,
                 "--title", "社区会堂 · 晚间邻里活动"])

        p_plat, p_a, p_b = free_port(), free_port(), free_port()
        with open(os.path.join(RUNTIME, "run_info.json"), "w", encoding="utf-8") as f:
            json.dump({"ports": {"platform": p_plat, "site_a": p_a, "site_b": p_b},
                       "tokens": {"admin": ADMIN_TOKEN, "audience": AUDIENCE_TOKEN, **TOK}},
                      f, ensure_ascii=False, indent=2)

        plat_args = ["serve-platform", "--db", plat_db, "--public-root", public_root,
                     "--host", "127.0.0.1", "--port", str(p_plat),
                     "--admin-token", ADMIN_TOKEN, "--audience-token", AUDIENCE_TOKEN]
        site_a_args = ["serve-site", "--db", db_a, "--site-id", "hall-a",
                       "--site-token", TOK["hall-a"],
                       "--platform-url", f"http://127.0.0.1:{p_plat}",
                       "--host", "127.0.0.1", "--port", str(p_a)]
        site_b_args = ["serve-site", "--db", db_b, "--site-id", "hall-b",
                       "--site-token", TOK["hall-b"],
                       "--platform-url", f"http://127.0.0.1:{p_plat}",
                       "--host", "127.0.0.1", "--port", str(p_b)]
        plat_p = spawn_server("launch_platform.py", plat_args, "platform.log")
        wait_health(p_plat, "platform", plat_p)
        site_a_p = spawn_server("launch_site.py", site_a_args, "site-a.log")
        site_b_p = spawn_server("launch_site.py", site_b_args, "site-b.log")
        wait_health(p_a, "site-a", site_a_p)
        wait_health(p_b, "site-b", site_b_p)

        # -----------------------------------------------------------
        section("阶段 2：以已有作品开设两个直播房间；三类权限分离")
        st, r1 = api("POST", p_plat, "/api/live/rooms",
                     {"room_id": ROOM, "work_id": WORK,
                      "halls": ["hall-a", "hall-b", "hall-c"], "initial_hall": "hall-a"},
                     headers=admin())
        check("live-room-created", st == 201 and r1["room"]["confirmed_to"] == 0
              and r1["room"]["initial_hall"] == "hall-a", json.dumps(r1, ensure_ascii=False)[:400])
        st, r2 = api("POST", p_plat, "/api/live/rooms",
                     {"room_id": ROOM2, "work_id": WORK,
                      "halls": ["hall-a", "hall-b"], "initial_hall": "hall-b"},
                     headers=admin())
        check("live-room2-same-work", st == 201 and r2["room"]["initial_hall"] == "hall-b")
        st, dup = api("POST", p_plat, "/api/live/rooms",
                      {"room_id": ROOM, "work_id": WORK,
                       "halls": ["hall-a", "hall-b", "hall-c"], "initial_hall": "hall-a"},
                      headers=admin())
        check("live-room-create-idempotent", st == 201 and dup["room"]["room_id"] == ROOM)
        st, bad = api("POST", p_plat, "/api/live/rooms",
                      {"room_id": "LR-X", "work_id": "W-NOPE",
                       "halls": ["hall-a"], "initial_hall": "hall-a"},
                      headers=admin(), expect_error=True)
        check("live-room-requires-existing-work", st == 404)
        st, bad2 = api("POST", p_plat, "/api/live/rooms",
                       {"room_id": "LR-Y", "work_id": WORK,
                        "halls": ["hall-a", "ghost"], "initial_hall": "hall-a"},
                       headers=admin(), expect_error=True)
        check("live-room-requires-registered-halls", st == 422)

        # 权限分离：导播/站点/观众各自令牌互不通用
        st, _ = api("GET", p_plat, "/api/live/rooms", expect_error=True)
        check("perm-admin-requires-token", st == 401)
        st, _ = api("GET", p_plat, "/api/live/rooms", headers=audience(), expect_error=True)
        check("perm-admin-rejects-audience-token", st == 401)
        st, _ = api("GET", p_plat, f"/public/live/rooms/{ROOM}/feed", expect_error=True)
        check("perm-feed-requires-audience-token", st == 401)
        st, _ = api("GET", p_plat, f"/public/live/rooms/{ROOM}/feed",
                    headers=admin(), expect_error=True)
        check("perm-feed-rejects-admin-token", st == 401)
        st, feed0 = api("GET", p_plat, f"/public/live/rooms/{ROOM}/feed", headers=audience())
        check("perm-feed-accepts-audience-token",
              st == 200 and feed0["batches"] == [] and feed0["confirmed_to"] == 0)
        st, _ = api("POST", p_plat, f"/api/live/rooms/{ROOM}/ops",
                    {"ops": [proof(1, 1000)]},
                    headers={"X-Site-Id": "hall-a", "X-Site-Token": "wrong"}, expect_error=True)
        check("perm-site-token-enforced", st == 401)
        st, forb = api("POST", p_plat, f"/api/live/rooms/{ROOM2}/ops",
                       {"ops": [proof(1, 1000)]}, headers=site("hall-c"), expect_error=True)
        check("perm-non-member-hall-403", st == 403 and forb.get("error_code") == "not_room_hall")

        # -----------------------------------------------------------
        section("阶段 3：站端断网录入 -> 站端重启 -> 平台恢复后按序续发")
        stop_proc(plat_p, "platform")  # 模拟平台不可达（断网）
        for op in (up(0, "a1", 0, 4000, "观众朋友们，晚上好"),
                   up(0, "a2", 4000, 9000, "今晚由东巷会堂为您转播"),
                   proof(0, 9000)):
            st, enq = api("POST", p_a, "/site/live/op", {"room_id": ROOM, "op":
                          {k: v for k, v in op.items() if k != "seq"}})
        check("site-offline-enqueue-3", st == 201 and enq["seq"] == 3, json.dumps(enq)[:200])
        out = api("GET", p_a, f"/site/live/outbox?room_id={ROOM}")[1]["live_outbox"]
        check("site-offline-outbox-pending",
              [e["seq"] for e in out] == [1, 2, 3]
              and all(e["status"] == "pending" for e in out))

        # 站端进程重启：本地草稿与发件箱仍在
        stop_proc(site_a_p, "site-a")
        site_a_p = spawn_server("launch_site.py", site_a_args, "site-a.log", mode="a")
        wait_health(p_a, "site-a", site_a_p)
        state = api("GET", p_a, f"/site/live/rooms/{ROOM}/state")[1]["state"]
        check("site-restart-keeps-drafts",
              state["proofread_upto"] == 9000 and state["next_seq"] == 4
              and [c["cue_id"] for c in state["cues"]] == ["a1", "a2"],
              json.dumps(state, ensure_ascii=False)[:300])
        st, sync_fail = api("POST", p_a, "/site/live/sync", {"room_id": ROOM})
        check("site-sync-fails-while-platform-down",
              sync_fail["pending_remaining"] == 3 and len(sync_fail["sent"]) == 0)

        plat_p = spawn_server("launch_platform.py", plat_args, "platform.log", mode="a")
        wait_health(p_plat, "platform", plat_p)
        st, synced = api("POST", p_a, "/site/live/sync", {"room_id": ROOM})
        check("site-sync-after-reconnect",
              len(synced["sent"]) == 3 and synced["pending_remaining"] == 0
              and all(s["status"] == "applied" for s in synced["sent"]),
              json.dumps(synced, ensure_ascii=False)[:400])
        room_now = api("GET", p_plat, f"/api/live/rooms/{ROOM}", headers=admin())[1]["room"]
        check("platform-received-in-order",
              room_now["proofread_upto"] == {"hall-a": 9000}
              and room_now["next_seq"] == {"hall-a": 4})

        # -----------------------------------------------------------
        section("阶段 4：乱序到达 / 幂等重送 / 同序号冲突 / 校对守卫")
        # hall-b 的操作乱序直接打到平台（模拟网络重排）：seq2、seq3 先到，seq1 后到
        st, o2 = api("POST", p_plat, f"/api/live/rooms/{ROOM}/ops",
                     {"ops": [up(2, "b1", 10000, 16000, "西巷接管画面（修订）")]},
                     headers=site("hall-b"))
        st, o3 = api("POST", p_plat, f"/api/live/rooms/{ROOM}/ops",
                     {"ops": [proof(3, 20000)]}, headers=site("hall-b"))
        check("out-of-order-queued", o2["results"][0]["status"] == "queued"
              and o3["results"][0]["status"] == "queued")
        room_mid = api("GET", p_plat, f"/api/live/rooms/{ROOM}", headers=admin())[1]["room"]
        check("proofread-not-acknowledged-before-predecessors",
              "hall-b" not in room_mid["proofread_upto"]
              and room_mid["queued_ops"].get("hall-b") == 2)
        st, o1 = api("POST", p_plat, f"/api/live/rooms/{ROOM}/ops",
                     {"ops": [up(1, "b1", 10000, 16000, "西巷接管画面")]},
                     headers=site("hall-b"))
        check("out-of-order-drained-in-seq-order",
              o1["results"][0]["status"] == "applied")
        b_cues = api("GET", p_plat, f"/api/live/rooms/{ROOM}/cues?site_id=hall-b",
                     headers=admin())[1]["cues"]
        room_b = api("GET", p_plat, f"/api/live/rooms/{ROOM}", headers=admin())[1]["room"]
        check("ordered-application-final-state",
              len(b_cues) == 1 and b_cues[0]["text"] == "西巷接管画面（修订）"
              and b_cues[0]["updated_seq"] == 2
              and room_b["proofread_upto"]["hall-b"] == 20000)

        # 同序号同内容重送：幂等，只处理一次
        st, again = api("POST", p_plat, f"/api/live/rooms/{ROOM}/ops",
                        {"ops": [up(1, "b1", 10000, 16000, "西巷接管画面")]},
                        headers=site("hall-b"))
        check("same-seq-same-content-idempotent",
              again["results"][0]["status"] == "applied"
              and again["results"][0]["idempotent_replay"] is True)
        ops_b = api("GET", p_plat, f"/api/live/rooms/{ROOM}/ops?site_id=hall-b",
                    headers=admin())[1]["ops"]
        check("idempotent-processed-once", len(ops_b) == 3)

        # 同序号不同内容：409 拒绝并可查询
        st, conflict = api("POST", p_plat, f"/api/live/rooms/{ROOM}/ops",
                           {"ops": [up(1, "b1", 10000, 16000, "篡改内容")]},
                           headers=site("hall-b"), expect_error=True)
        check("same-seq-different-content-409",
              st == 409 and conflict["results"][0]["status"] == "seq_conflict")
        sc = api("GET", p_plat, f"/api/live/rooms/{ROOM}/seq-conflicts",
                 headers=admin())[1]["seq_conflicts"]
        check("seq-conflict-queryable", len(sc) == 1 and sc[0]["site_id"] == "hall-b"
              and sc[0]["seq"] == 1)
        b_cues2 = api("GET", p_plat, f"/api/live/rooms/{ROOM}/cues?site_id=hall-b",
                      headers=admin())[1]["cues"]
        check("seq-conflict-did-not-overwrite", b_cues2[0]["text"] == "西巷接管画面（修订）")

        # hall-a 经站端提交违规操作：校对后退 + 改动已校对范围
        for op in (proof(0, 5000),                      # seq4 后退 -> rejected
                   up(0, "a3", 9000, 12000, "跨越交接点的字幕"),  # seq5 合法
                   dele(0, "a1"),                       # seq6 删已校对范围 -> rejected
                   up(0, "ax", 2000, 3000, "塞进已校对范围"),     # seq7 -> rejected
                   proof(0, 13000)):                    # seq8 继续前进
            api("POST", p_a, "/site/live/op", {"room_id": ROOM, "op":
                {k: v for k, v in op.items() if k != "seq"}})
        st, sync2 = api("POST", p_a, "/site/live/sync", {"room_id": ROOM})
        sent_by_seq = {s["seq"]: s for s in sync2["sent"]}
        check("proofread-regress-rejected",
              sent_by_seq[4]["status"] == "rejected"
              and "proofread_regress" in (sent_by_seq[4]["reason"] or ""))
        check("proofread-range-protected",
              sent_by_seq[6]["status"] == "rejected"
              and "proofread_range_locked" in (sent_by_seq[6]["reason"] or "")
              and sent_by_seq[7]["status"] == "rejected")
        check("later-seq-continues-after-rejections",
              sent_by_seq[5]["status"] == "applied" and sent_by_seq[8]["status"] == "applied")
        rej_ops = api("GET", p_plat, f"/api/live/rooms/{ROOM}/ops?site_id=hall-a&status=rejected",
                      headers=admin())[1]["ops"]
        check("rejections-queryable-on-platform",
              [o["seq"] for o in rej_ops] == [4, 6, 7])
        out_a = api("GET", p_a, f"/site/live/outbox?room_id={ROOM}")[1]["live_outbox"]
        check("site-outbox-keeps-platform-results",
              all(e["status"] == "acked" for e in out_a)
              and out_a[3]["result"]["status"] == "rejected")
        a_cues = api("GET", p_plat, f"/api/live/rooms/{ROOM}/cues?site_id=hall-a",
                     headers=admin())[1]["cues"]
        check("protected-cues-untouched",
              {(c["cue_id"], c["text"]) for c in a_cues}
              == {("a1", "观众朋友们，晚上好"), ("a2", "今晚由东巷会堂为您转播"),
                  ("a3", "跨越交接点的字幕")})

        # -----------------------------------------------------------
        section("阶段 5：导播切点 -> 确认未齐备 -> 齐备后整批确认（字幕截取）")
        st, sw1 = api("POST", p_plat, f"/api/live/rooms/{ROOM}/switches",
                      {"at_ms": 10000, "site_id": "hall-b"}, headers=admin())
        st, sw2 = api("POST", p_plat, f"/api/live/rooms/{ROOM}/switches",
                      {"at_ms": 20000, "site_id": "hall-b"}, headers=admin())
        st, sw3 = api("POST", p_plat, f"/api/live/rooms/{ROOM}/switches",
                      {"at_ms": 20000, "site_id": "hall-c"}, headers=admin())
        switches = api("GET", p_plat, f"/api/live/rooms/{ROOM}/switches",
                       headers=admin())[1]["switches"]
        check("director-reassign-keeps-other-switches",
              sw3.get("reassigned") is True and switches
              == [{"at_ms": 10000, "site_id": "hall-b"},
                  {"at_ms": 20000, "site_id": "hall-c"}],
              json.dumps(switches, ensure_ascii=False))

        # hall-c 此时一个字幕都没有：确认仍要求它校对到段末
        st, miss = api("POST", p_plat, f"/api/live/rooms/{ROOM}/confirmations",
                       {"confirm_id": "CF-1", "to_ms": 25000},
                       headers=admin(), expect_error=True)
        check("confirm-missing-proofread-409",
              st == 409 and miss.get("error_code") == "proofread_missing"
              and miss["missing"] == [{"site_id": "hall-c", "start_ms": 20000,
                                       "end_ms": 25000, "proofread_upto": 0}],
              json.dumps(miss, ensure_ascii=False)[:400])
        room_blocked = api("GET", p_plat, f"/api/live/rooms/{ROOM}", headers=admin())[1]["room"]
        feed_blocked = api("GET", p_plat, f"/public/live/rooms/{ROOM}/feed",
                           headers=audience())[1]
        check("audience-progress-unchanged-on-failed-confirm",
              room_blocked["confirmed_to"] == 0 and feed_blocked["batches"] == [])

        # hall-c 补齐：字幕跨批次边界 [22000,27000)，并校对到 26000
        api("POST", p_plat, f"/api/live/rooms/{ROOM}/ops",
            {"ops": [up(1, "c1", 22000, 27000, "备用会堂信号"), proof(2, 26000)]},
            headers=site("hall-c"))
        st, cf1 = api("POST", p_plat, f"/api/live/rooms/{ROOM}/confirmations",
                      {"confirm_id": "CF-1", "to_ms": 25000}, headers=admin())
        segs = cf1.get("segments", [])
        cues = {(c["cue_id"], c["start_ms"], c["end_ms"], c["site_id"]) for c in cf1.get("cues", [])}
        check("confirm-success-atomic-segments", st == 201 and segs == [
            {"start_ms": 0, "end_ms": 10000, "site_id": "hall-a"},
            {"start_ms": 10000, "end_ms": 20000, "site_id": "hall-b"},
            {"start_ms": 20000, "end_ms": 25000, "site_id": "hall-c"}], json.dumps(segs))
        check("confirm-clips-cues-at-switch-and-batch-boundaries", cues == {
            ("a1", 0, 4000, "hall-a"),
            ("a2", 4000, 9000, "hall-a"),
            ("a3", 9000, 10000, "hall-a"),     # 跨交接点：截到 10000
            ("b1", 10000, 16000, "hall-b"),
            ("c1", 22000, 25000, "hall-c"),    # 跨批次边界：截到 25000
        }, json.dumps(sorted(cues), ensure_ascii=False))

        # 重试已成功的确认：返回原批次；改 to_ms 则冲突
        st, cf1r = api("POST", p_plat, f"/api/live/rooms/{ROOM}/confirmations",
                       {"confirm_id": "CF-1", "to_ms": 25000}, headers=admin())
        check("confirm-retry-returns-original-batch",
              st == 200 and cf1r.get("idempotent_replay") is True
              and cf1r["cues"] == cf1["cues"] and cf1r["created_at"] == cf1["created_at"])
        st, cf1x = api("POST", p_plat, f"/api/live/rooms/{ROOM}/confirmations",
                       {"confirm_id": "CF-1", "to_ms": 30000},
                       headers=admin(), expect_error=True)
        check("confirm-id-conflict-409", st == 409
              and cf1x.get("error_code") == "confirm_id_conflict")

        # 已确认区间不可改派；未确认区间仍可安排
        st, lock1 = api("POST", p_plat, f"/api/live/rooms/{ROOM}/switches",
                        {"at_ms": 5000, "site_id": "hall-c"}, headers=admin(), expect_error=True)
        st, lock2 = api("POST", p_plat, f"/api/live/rooms/{ROOM}/switches",
                        {"at_ms": 10000, "site_id": "hall-c"}, headers=admin(), expect_error=True)
        check("confirmed-range-not-reassignable",
              lock1.get("error_code") == "confirmed_range_locked"
              and lock2.get("error_code") == "confirmed_range_locked")
        st, sw4 = api("POST", p_plat, f"/api/live/rooms/{ROOM}/switches",
                      {"at_ms": 25000, "site_id": "hall-a"}, headers=admin())
        check("unconfirmed-range-still-schedulable", st == 201 and sw4.get("ok") is True)

        # 第二、三批确认：含空批次（无字幕也需 hall-a 校对声明）
        api("POST", p_a, "/site/live/op",
            {"room_id": ROOM, "op": {"kind": "upsert", "cue_id": "a4",
                                     "start_ms": 26000, "end_ms": 29000,
                                     "text": "画面切回东巷会堂"}})
        api("POST", p_a, "/site/live/op", {"room_id": ROOM, "op": {"kind": "proofread", "upto_ms": 33000}})
        api("POST", p_a, "/site/live/sync", {"room_id": ROOM})
        st, cf2 = api("POST", p_plat, f"/api/live/rooms/{ROOM}/confirmations",
                      {"confirm_id": "CF-2", "to_ms": 30000}, headers=admin())
        check("confirm-second-batch", st == 201 and cf2["segments"]
              == [{"start_ms": 25000, "end_ms": 30000, "site_id": "hall-a"}]
              and [(c["cue_id"], c["start_ms"], c["end_ms"]) for c in cf2["cues"]]
              == [("a4", 26000, 29000)])
        st, cf3 = api("POST", p_plat, f"/api/live/rooms/{ROOM}/confirmations",
                      {"confirm_id": "CF-3", "to_ms": 33000}, headers=admin())
        check("confirm-empty-batch", st == 201 and cf3["cues"] == []
              and cf3["segments"] == [{"start_ms": 30000, "end_ms": 33000,
                                       "site_id": "hall-a"}])

        # -----------------------------------------------------------
        section("阶段 6：观众游标分页与重连（补传/改派/重启后结果不变）")
        st, pg1 = api("GET", p_plat, f"/public/live/rooms/{ROOM}/feed?limit=1",
                      headers=audience())
        check("feed-page1", pg1["batches"][0]["confirm_id"] == "CF-1"
              and pg1["next_cursor"] == "25000" and pg1["has_more"] is True)
        st, pg2 = api("GET", p_plat,
                      f"/public/live/rooms/{ROOM}/feed?cursor={pg1['next_cursor']}&limit=1",
                      headers=audience())
        check("feed-page2-by-cursor", pg2["batches"][0]["confirm_id"] == "CF-2")
        st, pg3 = api("GET", p_plat,
                      f"/public/live/rooms/{ROOM}/feed?cursor={pg2['next_cursor']}&limit=1",
                      headers=audience())
        check("feed-empty-batch-advances-cursor",
              pg3["batches"][0]["confirm_id"] == "CF-3"
              and pg3["batches"][0]["cues"] == []
              and pg3["next_cursor"] == "33000" and pg3["has_more"] is False)
        st, pg4 = api("GET", p_plat,
                      f"/public/live/rooms/{ROOM}/feed?cursor={pg3['next_cursor']}&limit=1",
                      headers=audience())
        check("feed-cursor-stable-at-end", pg4["batches"] == []
              and pg4["next_cursor"] == "33000")

        st, full_before = api("GET", p_plat, f"/public/live/rooms/{ROOM}/feed?limit=50",
                              headers=audience())

        # 站点补传新草稿 + 导播在未确认区安排新切点：已交付批次不得改变
        api("POST", p_a, "/site/live/op",
            {"room_id": ROOM, "op": {"kind": "upsert", "cue_id": "a5",
                                     "start_ms": 34000, "end_ms": 38000, "text": "补传草稿"}})
        api("POST", p_a, "/site/live/op", {"room_id": ROOM, "op": {"kind": "proofread", "upto_ms": 40000}})
        api("POST", p_a, "/site/live/sync", {"room_id": ROOM})
        api("POST", p_plat, f"/api/live/rooms/{ROOM}/switches",
            {"at_ms": 36000, "site_id": "hall-b"}, headers=admin())

        # 平台重启（状态全部来自 SQLite）
        stop_proc(plat_p, "platform")
        plat_p = spawn_server("launch_platform.py", plat_args, "platform.log", mode="a")
        wait_health(p_plat, "platform", plat_p)

        st, full_after = api("GET", p_plat, f"/public/live/rooms/{ROOM}/feed?limit=50",
                             headers=audience())
        check("audience-reconnect-identical-after-restart-and-late-changes",
              full_after == full_before
              and [b["confirm_id"] for b in full_after["batches"]] == ["CF-1", "CF-2", "CF-3"])
        st, mid = api("GET", p_plat, f"/public/live/rooms/{ROOM}/feed?cursor=25000&limit=50",
                      headers=audience())
        check("audience-resume-from-old-cursor",
              [b["confirm_id"] for b in mid["batches"]] == ["CF-2", "CF-3"]
              and mid["batches"][0]["cues"] == full_before["batches"][1]["cues"])

        # -----------------------------------------------------------
        section("阶段 7：同一作品的第二个房间独立交接与确认")
        api("POST", p_b, "/site/live/op",
            {"room_id": ROOM2, "op": {"kind": "upsert", "cue_id": "r2-1",
                                      "start_ms": 0, "end_ms": 5000, "text": "另一房间的转播"}})
        api("POST", p_b, "/site/live/op", {"room_id": ROOM2, "op": {"kind": "proofread", "upto_ms": 8000}})
        st, sync_b = api("POST", p_b, "/site/live/sync", {"room_id": ROOM2})
        check("room2-site-sync", len(sync_b["sent"]) == 2
              and all(s["status"] == "applied" for s in sync_b["sent"]))
        st, cf_r2 = api("POST", p_plat, f"/api/live/rooms/{ROOM2}/confirmations",
                        {"confirm_id": "R2-CF-1", "to_ms": 8000}, headers=admin())
        check("room2-independent-confirmation",
              st == 201 and cf_r2["segments"] == [{"start_ms": 0, "end_ms": 8000,
                                                   "site_id": "hall-b"}])
        st, feed_r2 = api("GET", p_plat, f"/public/live/rooms/{ROOM2}/feed", headers=audience())
        st, feed_r1_again = api("GET", p_plat, f"/public/live/rooms/{ROOM}/feed?limit=50",
                                headers=audience())
        check("rooms-fully-independent",
              [b["confirm_id"] for b in feed_r2["batches"]] == ["R2-CF-1"]
              and feed_r1_again == full_before)

        # 既有入口仍在：字幕同步与文件发布未受影响
        health = api("GET", p_plat, "/health")[1]
        works = api("GET", p_plat, "/public/works")[1]
        check("legacy-entries-preserved",
              health["role"] == "platform"
              and any(w["work_id"] == WORK for w in works["works"]))

    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        check("acceptance-live-exception", False, f"{type(exc).__name__}: {exc}")
    finally:
        report["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        report["total_checks"] = len(CHECKS)
        report["passed"] = sum(1 for c in CHECKS if c["ok"])
        report["failed"] = len(FAILURES)
        report["failure_names"] = FAILURES
        report["ok"] = not FAILURES
        report_path = os.path.join(RUNTIME, "acceptance-live-report.json")
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        print("\n" + "#" * 78)
        print(f"  直播验收报告: {report_path}")
        print(f"  检查 {report['passed']}/{report['total_checks']} 通过；失败 {len(FAILURES)}")
        if FAILURES:
            print("  失败项:")
            for n in FAILURES:
                print("   -", n)
        print("#" * 78)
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

    print("ACCEPTANCE-LIVE", "OK" if not FAILURES else "FAILED")
    return 0 if not FAILURES else 1


if __name__ == "__main__":
    raise SystemExit(main())
