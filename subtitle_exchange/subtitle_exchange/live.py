"""直播房间：会堂交接、按序接收、校对确认与观众续读。

语义总览
--------
- 直播房间以**已有作品**开设，指定参与会堂与初始主会堂，节目轴从 0 毫秒开始；
  同一作品可开设多个房间，各房间的切点、确认、观众进度完全独立。
- 会堂（站点）按房间提交操作，平台按 ``(room_id, site_id, seq)`` 连续序号接收：
  - 请求可乱序到达：缺前序的操作先排队（``queued``），前序齐全后按序处理；
  - 相同序号重送同一内容 -> 返回首次结果（幂等，只处理一次）；
  - 相同序号提交不同内容 -> 拒绝并写入 ``live_seq_conflicts``（可查询）；
  - 违规操作（改已校对范围 / 校对后退）-> 记为 ``rejected`` 并给出原因，
    序号已被消耗，后续序号照常处理。
- 校对水位每房间每站点单调不减；新增/替换/删除不得触及已校对范围
  （与 ``[0, upto_ms)`` 相交的字幕受保护）。
- 导播在**尚未确认**的节目时刻安排/改派接管站；已安排的其他切点继续有效；
  已确认区间不可改派。
- 确认至 T 时，``[confirmed_to, T)`` 按切点分段，每段须由负责会堂校对到段末
  （无字幕的空段也需要该会堂的校对声明）；未齐备则整批不生效并返回缺哪段。
  确认成功时把各段负责会堂当时的草稿**按有效区间截取**后快照为观众可见内容，
  同一确认的全部时段在一个事务里一起生效；重试已成功的确认返回原批次。
- 观众按游标分页读取已确认批次；批次是不可变快照，站点补传、导播改派、
  平台重启后按原游标读到的内容不变；空批次同样能推进游标。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from .db import Database, utc_now_iso
from .errors import AuthError, NotFound, SubxError, ValidationError


class LiveError(SubxError):
    http_status = 409
    code = "live_error"


class ConfirmedRangeLocked(LiveError):
    code = "confirmed_range_locked"


class ProofreadMissing(LiveError):
    code = "proofread_missing"

    def __init__(self, message: str, missing: list[dict[str, Any]]):
        super().__init__(message)
        self.missing = missing


class AlreadyConfirmed(LiveError):
    code = "already_confirmed"


class ConfirmIdConflict(LiveError):
    code = "confirm_id_conflict"


class RoomHallForbidden(AuthError):
    http_status = 403
    code = "not_room_hall"


def _canon(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _op_hash(op_content: dict[str, Any]) -> str:
    return hashlib.sha256(_canon(op_content).encode("utf-8")).hexdigest()


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _validate_op_content(op: dict[str, Any]) -> str | None:
    """校验操作内容（不含 seq）；返回 None 表示合法，否则返回拒绝原因。"""
    kind = op.get("kind")
    if kind == "upsert":
        cue_id = op.get("cue_id")
        start, end = op.get("start_ms"), op.get("end_ms")
        text = op.get("text")
        if not isinstance(cue_id, str) or not cue_id:
            return "invalid_op: upsert 缺少 cue_id"
        if not _is_int(start) or not _is_int(end) or start < 0 or end <= start:
            return "invalid_op: upsert 需要 0 <= start_ms < end_ms（整数毫秒，半开区间）"
        if not isinstance(text, str) or not text:
            return "invalid_op: upsert 需要非空 text"
        return None
    if kind == "delete":
        cue_id = op.get("cue_id")
        if not isinstance(cue_id, str) or not cue_id:
            return "invalid_op: delete 缺少 cue_id"
        return None
    if kind == "proofread":
        upto = op.get("upto_ms")
        if not _is_int(upto) or upto < 0:
            return "invalid_op: proofread 需要 upto_ms >= 0（整数毫秒）"
        return None
    return f"invalid_op: 未知操作类型 {kind!r}（应为 upsert/delete/proofread）"


class LiveService:
    """平台侧直播服务：房间、切点、按序操作、确认、观众续读。"""

    def __init__(self, db: Database):
        self.db = db

    # ------------------------------------------------------------------
    # 房间
    # ------------------------------------------------------------------
    def create_room(self, room_id: str, work_id: str, halls: list[str],
                    initial_hall: str) -> dict[str, Any]:
        if not room_id:
            raise ValidationError("缺少 room_id")
        if not isinstance(halls, list) or not halls or any(not isinstance(h, str) or not h for h in halls):
            raise ValidationError("halls 必须是非空站点 id 列表")
        halls = list(dict.fromkeys(halls))  # 去重保序
        if initial_hall not in halls:
            raise ValidationError("initial_hall 必须包含在 halls 中")
        now = utc_now_iso()
        with self.db.connect() as conn:
            work = conn.execute("SELECT work_id FROM works WHERE work_id=?", (work_id,)).fetchone()
            if work is None:
                raise NotFound(f"作品 {work_id} 不存在（直播房间须以已有作品开设）")
            registered = {
                r["site_id"]
                for r in conn.execute(
                    f"SELECT site_id FROM sites WHERE enabled=1 AND site_id IN "
                    f"({','.join('?' for _ in halls)})", tuple(halls),
                ).fetchall()
            }
            unknown = [h for h in halls if h not in registered]
            if unknown:
                raise ValidationError(f"会堂未在平台注册为站点: {', '.join(unknown)}")
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT * FROM live_rooms WHERE room_id=?", (room_id,)
                ).fetchone()
                if existing is not None:
                    same = (existing["work_id"] == work_id
                            and existing["initial_hall"] == initial_hall
                            and self._halls(conn, room_id) == halls)
                    if same:
                        room_id_val = existing["room_id"]
                        conn.execute("COMMIT")
                        return self.get_room(room_id_val)
                    raise LiveError(f"直播房间 {room_id} 已存在且配置不同，拒绝重复开设")
                conn.execute(
                    "INSERT INTO live_rooms(room_id,work_id,initial_hall,confirmed_to,created_at) "
                    "VALUES(?,?,?,0,?)",
                    (room_id, work_id, initial_hall, now),
                )
                for h in halls:
                    conn.execute(
                        "INSERT INTO live_room_halls(room_id,site_id) VALUES(?,?)",
                        (room_id, h),
                    )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return self.get_room(room_id)

    def _halls(self, conn, room_id: str) -> list[str]:
        rows = conn.execute(
            "SELECT site_id FROM live_room_halls WHERE room_id=? ORDER BY rowid", (room_id,)
        ).fetchall()
        return [r["site_id"] for r in rows]

    def get_room(self, room_id: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            room = conn.execute(
                "SELECT * FROM live_rooms WHERE room_id=?", (room_id,)
            ).fetchone()
            if room is None:
                raise NotFound(f"直播房间 {room_id} 不存在")
            return self._room_detail(conn, dict(room))

    def _room_detail(self, conn, room: dict[str, Any]) -> dict[str, Any]:
        room_id = room["room_id"]
        switches = [dict(r) for r in conn.execute(
            "SELECT at_ms, site_id FROM live_switches WHERE room_id=? ORDER BY at_ms",
            (room_id,)).fetchall()]
        proof = {r["site_id"]: r["upto_ms"] for r in conn.execute(
            "SELECT site_id, upto_ms FROM live_proofread WHERE room_id=?", (room_id,)).fetchall()}
        next_seq: dict[str, int] = {}
        queued: dict[str, int] = {}
        site_ids = [r["site_id"] for r in conn.execute(
            "SELECT DISTINCT site_id FROM live_ops WHERE room_id=?", (room_id,)).fetchall()]
        for sid in site_ids:
            seq = 1
            while True:
                row = conn.execute(
                    "SELECT status FROM live_ops WHERE room_id=? AND site_id=? AND seq=?",
                    (room_id, sid, seq)).fetchone()
                if row is None or row["status"] == "queued":
                    break
                seq += 1
            next_seq[sid] = seq
            queued[sid] = int(conn.execute(
                "SELECT COUNT(*) AS n FROM live_ops WHERE room_id=? AND site_id=? "
                "AND status='queued'", (room_id, sid)).fetchone()["n"])
        return {
            "room_id": room_id,
            "work_id": room["work_id"],
            "initial_hall": room["initial_hall"],
            "halls": self._halls(conn, room_id),
            "confirmed_to": room["confirmed_to"],
            "created_at": room["created_at"],
            "switches": switches,
            "proofread_upto": proof,
            "next_seq": next_seq,
            "queued_ops": queued,
        }

    def list_rooms(self, work_id: str | None = None) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            if work_id:
                rows = conn.execute(
                    "SELECT * FROM live_rooms WHERE work_id=? ORDER BY room_id", (work_id,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM live_rooms ORDER BY room_id").fetchall()
            return [self._room_detail(conn, dict(r)) for r in rows]

    def _require_hall(self, conn, room_id: str, site_id: str) -> None:
        row = conn.execute(
            "SELECT 1 FROM live_room_halls WHERE room_id=? AND site_id=?",
            (room_id, site_id)).fetchone()
        if row is None:
            raise RoomHallForbidden(f"站点 {site_id} 不是房间 {room_id} 的参与会堂")

    # ------------------------------------------------------------------
    # 导播切点
    # ------------------------------------------------------------------
    def schedule_switch(self, room_id: str, at_ms: int, site_id: str) -> dict[str, Any]:
        if not _is_int(at_ms) or at_ms < 0:
            raise ValidationError("at_ms 必须是 >= 0 的整数毫秒")
        now = utc_now_iso()
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                room = conn.execute(
                    "SELECT * FROM live_rooms WHERE room_id=?", (room_id,)).fetchone()
                if room is None:
                    raise NotFound(f"直播房间 {room_id} 不存在")
                self._require_hall(conn, room_id, site_id)
                confirmed_to = room["confirmed_to"]
                if at_ms < confirmed_to:
                    raise ConfirmedRangeLocked(
                        f"时刻 {at_ms}ms 位于已确认区间 [0,{confirmed_to}) 内，导播不可改派已确认区间"
                    )
                existing = conn.execute(
                    "SELECT * FROM live_switches WHERE room_id=? AND at_ms=?",
                    (room_id, at_ms)).fetchone()
                if existing is not None and existing["site_id"] == site_id:
                    conn.execute("COMMIT")
                    return {"ok": True, "room_id": room_id, "switch": {"at_ms": at_ms, "site_id": site_id},
                            "idempotent_replay": True}
                conn.execute(
                    "INSERT INTO live_switches(room_id,at_ms,site_id,created_at,updated_at) "
                    "VALUES(?,?,?,?,?) "
                    "ON CONFLICT(room_id,at_ms) DO UPDATE SET site_id=excluded.site_id, "
                    "updated_at=excluded.updated_at",
                    (room_id, at_ms, site_id, now, now),
                )
                conn.execute("COMMIT")
                return {"ok": True, "room_id": room_id,
                        "switch": {"at_ms": at_ms, "site_id": site_id},
                        "reassigned": existing is not None,
                        "idempotent_replay": False}
            except Exception:
                conn.execute("ROLLBACK")
                raise

    # ------------------------------------------------------------------
    # 站点操作接收（每房间每站点连续序号，可乱序到达）
    # ------------------------------------------------------------------
    def submit_ops(self, room_id: str, site_id: str, ops: list[dict[str, Any]]
                   ) -> dict[str, Any]:
        if not isinstance(ops, list) or not ops:
            raise ValidationError("需要非空 ops 列表")
        now = utc_now_iso()
        results: list[dict[str, Any]] = []
        any_seq_conflict = False
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                room = conn.execute(
                    "SELECT * FROM live_rooms WHERE room_id=?", (room_id,)).fetchone()
                if room is None:
                    raise NotFound(f"直播房间 {room_id} 不存在")
                self._require_hall(conn, room_id, site_id)

                for op in ops:
                    res = self._ingest_one(conn, room_id, site_id, op, now)
                    if res["status"] == "seq_conflict":
                        any_seq_conflict = True
                    results.append(res)
                # 前序齐全后按序处理排队操作（含本次新到的与历史缓冲的）
                self._drain(conn, room_id, site_id, now)
                # 回填本次各 op 的最终状态
                for res in results:
                    if res["status"] == "queued":
                        row = conn.execute(
                            "SELECT status, reason FROM live_ops WHERE room_id=? AND site_id=? AND seq=?",
                            (room_id, site_id, res["seq"])).fetchone()
                        res["status"] = row["status"]
                        res["reason"] = row["reason"]
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        resp: dict[str, Any] = {
            "ok": not any_seq_conflict,
            "room_id": room_id,
            "site_id": site_id,
            "results": results,
            "http_status": 409 if any_seq_conflict else 200,
        }
        return resp

    def _ingest_one(self, conn, room_id: str, site_id: str,
                    op: dict[str, Any], now: str) -> dict[str, Any]:
        seq = op.get("seq")
        if not _is_int(seq) or seq <= 0:
            raise ValidationError("每个操作需要正整数 seq（每房间每站点连续序号）")
        content = {k: v for k, v in op.items() if k != "seq"}
        digest = _op_hash(content)
        existing = conn.execute(
            "SELECT * FROM live_ops WHERE room_id=? AND site_id=? AND seq=?",
            (room_id, site_id, seq)).fetchone()
        if existing is not None:
            if existing["op_hash"] == digest:
                # 相同序号重送同一内容：只处理一次，返回首次结果
                return {"seq": seq, "status": existing["status"], "reason": existing["reason"],
                        "idempotent_replay": True}
            # 相同序号不同内容：拒绝并留痕（可查询）
            conn.execute(
                "INSERT INTO live_seq_conflicts(room_id,site_id,seq,first_hash,offending_hash,"
                "detail,created_at) VALUES(?,?,?,?,?,?,?)",
                (room_id, site_id, seq, existing["op_hash"], digest,
                 f"序号 {seq} 已接收内容哈希 {existing['op_hash'][:12]}…，"
                 f"本次提交哈希 {digest[:12]}… 不同", now),
            )
            return {"seq": seq, "status": "seq_conflict",
                    "reason": f"序号 {seq} 已接收过不同内容，拒绝覆盖",
                    "idempotent_replay": False}
        conn.execute(
            "INSERT INTO live_ops(room_id,site_id,seq,op_hash,kind,payload,status,received_at) "
            "VALUES(?,?,?,?,?,?,'queued',?)",
            (room_id, site_id, seq, digest, str(content.get("kind")), _canon(content), now),
        )
        return {"seq": seq, "status": "queued", "reason": None, "idempotent_replay": False}

    def _drain(self, conn, room_id: str, site_id: str, now: str) -> None:
        """从最小未处理序号起，按序处理所有已到达的连续操作。"""
        seq = 1
        while True:
            row = conn.execute(
                "SELECT status FROM live_ops WHERE room_id=? AND site_id=? AND seq=?",
                (room_id, site_id, seq)).fetchone()
            if row is None:
                return  # 缺口：后续一律等待前序
            if row["status"] == "queued":
                self._process_one(conn, room_id, site_id, seq, now)
            seq += 1

    def _process_one(self, conn, room_id: str, site_id: str, seq: int, now: str) -> None:
        row = conn.execute(
            "SELECT * FROM live_ops WHERE room_id=? AND site_id=? AND seq=?",
            (room_id, site_id, seq)).fetchone()
        content = json.loads(row["payload"])
        kind = content.get("kind")
        status, reason = "applied", None

        invalid = _validate_op_content(content)
        if invalid is not None:
            status, reason = "rejected", invalid
        elif kind == "proofread":
            upto = content["upto_ms"]
            cur = self._proofread_upto(conn, room_id, site_id)
            if upto < cur:
                status, reason = "rejected", (
                    f"proofread_regress: 校对时刻不得后退（当前水位 {cur}ms，声明 {upto}ms）")
            else:
                conn.execute(
                    "INSERT INTO live_proofread(room_id,site_id,upto_ms) VALUES(?,?,?) "
                    "ON CONFLICT(room_id,site_id) DO UPDATE SET upto_ms=excluded.upto_ms",
                    (room_id, site_id, upto),
                )
        elif kind == "upsert":
            watermark = self._proofread_upto(conn, room_id, site_id)
            old = conn.execute(
                "SELECT start_ms FROM live_cues WHERE room_id=? AND site_id=? AND cue_id=?",
                (room_id, site_id, content["cue_id"])).fetchone()
            if content["start_ms"] < watermark or (old is not None and old["start_ms"] < watermark):
                status, reason = "rejected", (
                    f"proofread_range_locked: 新增/替换不得改变已校对范围 "
                    f"[0,{watermark}ms) 内的字幕")
            else:
                conn.execute(
                    "INSERT INTO live_cues(room_id,site_id,cue_id,start_ms,end_ms,text,updated_seq) "
                    "VALUES(?,?,?,?,?,?,?) "
                    "ON CONFLICT(room_id,site_id,cue_id) DO UPDATE SET "
                    "start_ms=excluded.start_ms, end_ms=excluded.end_ms, "
                    "text=excluded.text, updated_seq=excluded.updated_seq",
                    (room_id, site_id, content["cue_id"], content["start_ms"],
                     content["end_ms"], content["text"], seq),
                )
        elif kind == "delete":
            watermark = self._proofread_upto(conn, room_id, site_id)
            old = conn.execute(
                "SELECT start_ms FROM live_cues WHERE room_id=? AND site_id=? AND cue_id=?",
                (room_id, site_id, content["cue_id"])).fetchone()
            if old is not None and old["start_ms"] < watermark:
                status, reason = "rejected", (
                    f"proofread_range_locked: 删除不得改变已校对范围 "
                    f"[0,{watermark}ms) 内的字幕")
            else:
                conn.execute(
                    "DELETE FROM live_cues WHERE room_id=? AND site_id=? AND cue_id=?",
                    (room_id, site_id, content["cue_id"]),
                )
        conn.execute(
            "UPDATE live_ops SET status=?, reason=?, processed_at=? "
            "WHERE room_id=? AND site_id=? AND seq=?",
            (status, reason, now, room_id, site_id, seq),
        )

    def _proofread_upto(self, conn, room_id: str, site_id: str) -> int:
        row = conn.execute(
            "SELECT upto_ms FROM live_proofread WHERE room_id=? AND site_id=?",
            (room_id, site_id)).fetchone()
        return int(row["upto_ms"]) if row else 0

    # ------------------------------------------------------------------
    # 查询：操作与拒绝结果
    # ------------------------------------------------------------------
    def list_ops(self, room_id: str, site_id: str | None = None,
                 status: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM live_ops WHERE room_id=?"
        params: list[Any] = [room_id]
        if site_id:
            sql += " AND site_id=?"
            params.append(site_id)
        if status:
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY site_id, seq"
        with self.db.connect() as conn:
            return [
                {"room_id": r["room_id"], "site_id": r["site_id"], "seq": r["seq"],
                 "kind": r["kind"], "payload": json.loads(r["payload"]),
                 "status": r["status"], "reason": r["reason"],
                 "received_at": r["received_at"], "processed_at": r["processed_at"]}
                for r in conn.execute(sql, tuple(params)).fetchall()
            ]

    def list_seq_conflicts(self, room_id: str) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM live_seq_conflicts WHERE room_id=? ORDER BY id",
                (room_id,)).fetchall()]

    def list_draft_cues(self, room_id: str, site_id: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM live_cues WHERE room_id=?"
        params: list[Any] = [room_id]
        if site_id:
            sql += " AND site_id=?"
            params.append(site_id)
        sql += " ORDER BY site_id, start_ms, cue_id"
        with self.db.connect() as conn:
            return [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]

    # ------------------------------------------------------------------
    # 确认
    # ------------------------------------------------------------------
    def _responsible_timeline(self, conn, room_id: str) -> list[tuple[int, str]]:
        """[(起点ms, 负责会堂)]，覆盖 [0, +∞)，按起点升序。"""
        room = conn.execute(
            "SELECT initial_hall FROM live_rooms WHERE room_id=?", (room_id,)).fetchone()
        points: list[tuple[int, str]] = [(0, room["initial_hall"])]
        for r in conn.execute(
                "SELECT at_ms, site_id FROM live_switches WHERE room_id=? ORDER BY at_ms",
                (room_id,)).fetchall():
            points.append((r["at_ms"], r["site_id"]))
        points.sort(key=lambda p: p[0])
        # 同一切点只有一行（主键），但 at_ms=0 的切点会覆盖初始会堂
        merged: list[tuple[int, str]] = []
        for at, hall in points:
            if merged and merged[-1][0] == at:
                merged[-1] = (at, hall)
            else:
                merged.append((at, hall))
        return merged

    def _segments_for(self, conn, room_id: str, from_ms: int, to_ms: int
                      ) -> list[dict[str, Any]]:
        timeline = self._responsible_timeline(conn, room_id)
        boundaries = [from_ms]
        for at, _hall in timeline:
            if from_ms < at < to_ms:
                boundaries.append(at)
        boundaries.append(to_ms)
        segments = []
        for a, b in zip(boundaries, boundaries[1:]):
            hall = timeline[0][1]
            for at, h in timeline:
                if at <= a:
                    hall = h
                else:
                    break
            segments.append({"start_ms": a, "end_ms": b, "site_id": hall})
        return segments

    def confirm(self, room_id: str, confirm_id: str, to_ms: int) -> dict[str, Any]:
        if not confirm_id:
            raise ValidationError("缺少 confirm_id（确认批次幂等键）")
        if not _is_int(to_ms) or to_ms <= 0:
            raise ValidationError("to_ms 必须是正整数毫秒")
        now = utc_now_iso()
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                room = conn.execute(
                    "SELECT * FROM live_rooms WHERE room_id=?", (room_id,)).fetchone()
                if room is None:
                    raise NotFound(f"直播房间 {room_id} 不存在")
                existing = conn.execute(
                    "SELECT * FROM live_confirmations WHERE room_id=? AND confirm_id=?",
                    (room_id, confirm_id)).fetchone()
                if existing is not None:
                    if existing["to_ms"] == to_ms:
                        # 重试已成功的确认：返回原批次
                        batch = self._confirmation_batch(conn, room_id, confirm_id)
                        batch["idempotent_replay"] = True
                        conn.execute("COMMIT")
                        return batch
                    raise ConfirmIdConflict(
                        f"confirm_id {confirm_id} 已用于确认至 {existing['to_ms']}ms，"
                        f"本次请求至 {to_ms}ms，拒绝")
                confirmed_to = room["confirmed_to"]
                if to_ms <= confirmed_to:
                    raise AlreadyConfirmed(
                        f"节目区间 [0,{confirmed_to}) 已确认，to_ms={to_ms} 未前进")
                segments = self._segments_for(conn, room_id, confirmed_to, to_ms)
                missing = []
                for seg in segments:
                    upto = self._proofread_upto(conn, room_id, seg["site_id"])
                    if upto < seg["end_ms"]:
                        missing.append({
                            "site_id": seg["site_id"],
                            "start_ms": seg["start_ms"],
                            "end_ms": seg["end_ms"],
                            "proofread_upto": upto,
                        })
                if missing:
                    raise ProofreadMissing(
                        "确认未齐备：以下时段负责会堂尚未校对到段末；观众可读进度保持原样",
                        missing)
                # 全部时段一起生效：确认行 + 时段 + 字幕快照 + 推进进度，同一事务
                conn.execute(
                    "INSERT INTO live_confirmations(room_id,confirm_id,from_ms,to_ms,created_at) "
                    "VALUES(?,?,?,?,?)",
                    (room_id, confirm_id, confirmed_to, to_ms, now),
                )
                ord_counter = 0
                for seg in segments:
                    conn.execute(
                        "INSERT INTO live_confirmed_segments(room_id,confirm_id,start_ms,end_ms,"
                        "site_id) VALUES(?,?,?,?,?)",
                        (room_id, confirm_id, seg["start_ms"], seg["end_ms"], seg["site_id"]),
                    )
                    cues = conn.execute(
                        "SELECT * FROM live_cues WHERE room_id=? AND site_id=? "
                        "AND start_ms < ? AND end_ms > ? ORDER BY start_ms, end_ms, cue_id",
                        (room_id, seg["site_id"], seg["end_ms"], seg["start_ms"])).fetchall()
                    for c in cues:
                        clip_start = max(c["start_ms"], seg["start_ms"])
                        clip_end = min(c["end_ms"], seg["end_ms"])
                        conn.execute(
                            "INSERT INTO live_confirmed_cues(room_id,confirm_id,seg_start_ms,"
                            "site_id,cue_id,start_ms,end_ms,text,ord) VALUES(?,?,?,?,?,?,?,?,?)",
                            (room_id, confirm_id, seg["start_ms"], seg["site_id"],
                             c["cue_id"], clip_start, clip_end, c["text"], ord_counter),
                        )
                        ord_counter += 1
                conn.execute(
                    "UPDATE live_rooms SET confirmed_to=? WHERE room_id=?",
                    (to_ms, room_id),
                )
                batch = self._confirmation_batch(conn, room_id, confirm_id)
                batch["idempotent_replay"] = False
                conn.execute("COMMIT")
                return batch
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def _confirmation_batch(self, conn, room_id: str, confirm_id: str) -> dict[str, Any]:
        conf = conn.execute(
            "SELECT * FROM live_confirmations WHERE room_id=? AND confirm_id=?",
            (room_id, confirm_id)).fetchone()
        segments = [dict(r) for r in conn.execute(
            "SELECT start_ms, end_ms, site_id FROM live_confirmed_segments "
            "WHERE room_id=? AND confirm_id=? ORDER BY start_ms",
            (room_id, confirm_id)).fetchall()]
        cues = [dict(r) for r in conn.execute(
            "SELECT seg_start_ms, site_id, cue_id, start_ms, end_ms, text "
            "FROM live_confirmed_cues WHERE room_id=? AND confirm_id=? ORDER BY ord",
            (room_id, confirm_id)).fetchall()]
        return {
            "ok": True,
            "room_id": room_id,
            "confirm_id": confirm_id,
            "from_ms": conf["from_ms"],
            "to_ms": conf["to_ms"],
            "created_at": conf["created_at"],
            "segments": segments,
            "cues": cues,
        }

    def list_confirmations(self, room_id: str) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            return [self._confirmation_batch(conn, room_id, r["confirm_id"])
                    for r in conn.execute(
                        "SELECT confirm_id FROM live_confirmations WHERE room_id=? "
                        "ORDER BY to_ms", (room_id,)).fetchall()]

    # ------------------------------------------------------------------
    # 观众游标分页
    # ------------------------------------------------------------------
    def feed(self, room_id: str, cursor: str | None, limit: int) -> dict[str, Any]:
        if limit <= 0 or limit > 100:
            raise ValidationError("limit 须在 1..100 之间")
        after = 0
        if cursor not in (None, "", "0"):
            try:
                after = int(str(cursor))
            except (TypeError, ValueError):
                raise ValidationError(f"无法识别的游标 {cursor!r}") from None
            if after < 0:
                raise ValidationError("游标不得为负")
        with self.db.connect() as conn:
            room = conn.execute(
                "SELECT room_id, confirmed_to FROM live_rooms WHERE room_id=?",
                (room_id,)).fetchone()
            if room is None:
                raise NotFound(f"直播房间 {room_id} 不存在")
            conf_rows = conn.execute(
                "SELECT confirm_id FROM live_confirmations WHERE room_id=? AND to_ms > ? "
                "ORDER BY to_ms LIMIT ?",
                (room_id, after, limit)).fetchall()
            batches = [self._confirmation_batch(conn, room_id, r["confirm_id"])
                       for r in conf_rows]
            for b in batches:
                b.pop("ok", None)
            next_cursor = str(batches[-1]["to_ms"]) if batches else str(after)
            more = conn.execute(
                "SELECT 1 FROM live_confirmations WHERE room_id=? AND to_ms > ? LIMIT 1",
                (room_id, int(next_cursor))).fetchone()
            return {
                "room_id": room_id,
                "confirmed_to": room["confirmed_to"],
                "batches": batches,
                "next_cursor": next_cursor,
                "has_more": more is not None,
            }


class LiveSiteStore:
    """站端直播存储：本地草稿镜像 + 发件箱（断网可录，重启后续发）。"""

    def __init__(self, db: Database):
        self.db = db

    def next_seq(self, room_id: str) -> int:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq),0)+1 AS nxt FROM live_outbox WHERE room_id=?",
                (room_id,)).fetchone()
            return int(row["nxt"])

    def enqueue(self, room_id: str, op: dict[str, Any], seq: int | None) -> dict[str, Any]:
        invalid = _validate_op_content(op)
        if invalid is not None:
            raise ValidationError(invalid)
        now = utc_now_iso()
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if seq is None:
                    row = conn.execute(
                        "SELECT COALESCE(MAX(seq),0)+1 AS nxt FROM live_outbox WHERE room_id=?",
                        (room_id,)).fetchone()
                    seq = int(row["nxt"])
                else:
                    if not _is_int(seq) or seq <= 0:
                        raise ValidationError("seq 必须是正整数")
                    dup = conn.execute(
                        "SELECT 1 FROM live_outbox WHERE room_id=? AND seq=?",
                        (room_id, seq)).fetchone()
                    if dup is not None:
                        raise LiveError(f"房间 {room_id} 本地已存在序号 {seq} 的操作")
                wire = dict(op)
                wire["seq"] = seq
                conn.execute(
                    "INSERT INTO live_outbox(room_id,seq,payload_json,status,attempts,created_at) "
                    "VALUES(?,?,?,'pending',0,?)",
                    (room_id, seq, json.dumps(wire, ensure_ascii=False), now),
                )
                self._apply_local(conn, room_id, op)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return {"ok": True, "room_id": room_id, "seq": seq, "status": "pending"}

    def _apply_local(self, conn, room_id: str, op: dict[str, Any]) -> None:
        kind = op.get("kind")
        if kind == "upsert":
            conn.execute(
                "INSERT INTO live_cues_local(room_id,cue_id,start_ms,end_ms,text) "
                "VALUES(?,?,?,?,?) "
                "ON CONFLICT(room_id,cue_id) DO UPDATE SET start_ms=excluded.start_ms, "
                "end_ms=excluded.end_ms, text=excluded.text",
                (room_id, op["cue_id"], op["start_ms"], op["end_ms"], op["text"]),
            )
        elif kind == "delete":
            conn.execute(
                "DELETE FROM live_cues_local WHERE room_id=? AND cue_id=?",
                (room_id, op["cue_id"]),
            )
        elif kind == "proofread":
            cur = conn.execute(
                "SELECT upto_ms FROM live_proof_local WHERE room_id=?", (room_id,)).fetchone()
            upto = op["upto_ms"]
            if cur is None or upto > int(cur["upto_ms"]):
                conn.execute(
                    "INSERT INTO live_proof_local(room_id,upto_ms) VALUES(?,?) "
                    "ON CONFLICT(room_id) DO UPDATE SET upto_ms=excluded.upto_ms",
                    (room_id, upto),
                )

    def pending(self, room_id: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM live_outbox WHERE status='pending'"
        params: tuple = ()
        if room_id:
            sql += " AND room_id=?"
            params = (room_id,)
        sql += " ORDER BY room_id, seq"
        with self.db.connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def list_outbox(self, room_id: str | None = None,
                    status: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM live_outbox WHERE 1=1"
        params: list[Any] = []
        if room_id:
            sql += " AND room_id=?"
            params.append(room_id)
        if status:
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY room_id, seq"
        with self.db.connect() as conn:
            return [
                {**{k: r[k] for k in ("room_id", "seq", "status", "attempts",
                                      "last_error", "created_at", "sent_at")},
                 "op": json.loads(r["payload_json"]),
                 "result": json.loads(r["result_json"]) if r["result_json"] else None}
                for r in conn.execute(sql, tuple(params)).fetchall()
            ]

    def mark_acked(self, room_id: str, seq: int, result: dict[str, Any]) -> None:
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE live_outbox SET status='acked', attempts=attempts+1, result_json=?, "
                "last_error=NULL, sent_at=? WHERE room_id=? AND seq=?",
                (json.dumps(result, ensure_ascii=False), utc_now_iso(), room_id, seq),
            )

    def mark_error(self, room_id: str, seq: int, message: str) -> None:
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE live_outbox SET status='error', attempts=attempts+1, last_error=? "
                "WHERE room_id=? AND seq=?",
                (message[:500], room_id, seq),
            )

    def bump_attempt(self, room_id: str, seq: int, message: str) -> None:
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE live_outbox SET attempts=attempts+1, last_error=? "
                "WHERE room_id=? AND seq=?",
                (message[:500], room_id, seq),
            )

    def local_state(self, room_id: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            cues = [dict(r) for r in conn.execute(
                "SELECT cue_id, start_ms, end_ms, text FROM live_cues_local "
                "WHERE room_id=? ORDER BY start_ms, cue_id", (room_id,)).fetchall()]
            proof = conn.execute(
                "SELECT upto_ms FROM live_proof_local WHERE room_id=?", (room_id,)).fetchone()
            return {
                "room_id": room_id,
                "cues": cues,
                "proofread_upto": int(proof["upto_ms"]) if proof else 0,
                "next_seq": self.next_seq(room_id),
            }
