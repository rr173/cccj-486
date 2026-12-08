"""译者授权可见性判定引擎（纯函数，便于单测与验收复用）。

核心规则
--------
1. 每条译文修订带有 ``translator_id``；只有**该译者**在该作品上的授权
   覆盖当前片段时，译文行才允许公开。
2. 授权作用域 ``scope_type``：
   - ``work``：整个作品；
   - ``segments``：显式片段键列表；
   - ``time_range``：``{start_ms,end_ms}`` 时间窗，区间相交即覆盖。
3. 后补授权与旧授权在部分重叠时段同时命中时，按显式
   ``(priority, version, granted_at)`` 取优先级最高者作为**决定性授权**
   （清单与发布计数中记录 ``decisive_auth``，可审计）。
4. 撤回按声明作用域生效：
   - ``grant`` + ``auth_id``：整条授权作废；
   - ``work``：该译者在该作品的全部授权作废；
   - ``time_range`` / ``segments``：把撤回范围从相关授权覆盖中**扣除**
     （局部撤权），命中片段的译文不可见。
5. 原文轨不经过译者授权：任何情况下都可单独合法发布。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

SCOPE_WORK = "work"
SCOPE_SEGMENTS = "segments"
SCOPE_TIME_RANGE = "time_range"

REV_GRANT = "grant"
REV_WORK = "work"
REV_TIME_RANGE = "time_range"
REV_SEGMENTS = "segments"


def _loads(ref: Any) -> dict[str, Any]:
    if isinstance(ref, dict):
        return ref
    if not ref:
        return {}
    try:
        data = json.loads(ref)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def _interval_overlap(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    return a_start <= b_end and b_start <= a_end


def scope_covers_segment(scope_type: str, scope_ref: Any, segment: dict[str, Any]) -> bool:
    """授权/撤回的声明作用域是否覆盖某个片段（时间用发布整数毫秒）。"""
    ref = _loads(scope_ref)
    key = segment["segment_key"]
    s = int(segment["pub_start_ms"])
    e = int(segment["pub_end_ms"])

    if scope_type == SCOPE_WORK:
        return True
    if scope_type == SCOPE_SEGMENTS:
        keys = ref.get("segment_keys") or ref.get("keys") or []
        return key in list(keys)
    if scope_type == SCOPE_TIME_RANGE:
        start = int(ref.get("start_ms", ref.get("start") or 0))
        end = int(ref.get("end_ms", ref.get("end") or 0))
        return _interval_overlap(s, e, start, end)
    # 未知作用域保守处理：不覆盖
    return False


def _valid_now(auth: dict[str, Any], now: datetime | None) -> bool:
    now = now or datetime.now(timezone.utc)
    for field_name, op in (("valid_from", ">="), ("valid_to", "<=")):
        raw = auth.get(field_name)
        if not raw:
            continue
        try:
            dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if op == ">=" and now < dt:
                return False
            if op == "<=" and now > dt:
                return False
        except ValueError:
            continue
    return True


def _revocation_neutralizes_grant(rev: dict[str, Any], auth: dict[str, Any]) -> bool:
    """撤回记录是否使某条授权整体作废。"""
    if rev.get("translator_id") != auth.get("translator_id"):
        return False
    if rev.get("work_id") != auth.get("work_id"):
        return False
    st = rev.get("scope_type")
    if st == REV_WORK:
        return True
    if st == REV_GRANT:
        return bool(rev.get("auth_id")) and rev["auth_id"] == auth.get("auth_id")
    return False  # 局部撤回不整体作废，只做覆盖扣除


def _partial_revocation_hits(rev: dict[str, Any], segment: dict[str, Any]) -> bool:
    """局部撤回（时间窗/片段列表）是否命中该片段。"""
    st = rev.get("scope_type")
    if st in (REV_TIME_RANGE, REV_SEGMENTS):
        return scope_covers_segment(st, rev.get("scope_ref"), segment)
    return False


@dataclass
class VisibilityDecision:
    segment_key: str
    translator_id: str | None
    visible: bool
    candidate_auths: list[str] = field(default_factory=list)
    decisive_auth: str | None = None
    hidden_by_revocations: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "segment_key": self.segment_key,
            "translator_id": self.translator_id,
            "visible": self.visible,
            "candidate_auths": self.candidate_auths,
            "decisive_auth": self.decisive_auth,
            "hidden_by_revocations": self.hidden_by_revocations,
            "reasons": self.reasons,
        }


def evaluate_translation(
    segment: dict[str, Any],
    translator_id: str | None,
    authorizations: Iterable[dict[str, Any]],
    revocations: Iterable[dict[str, Any]],
    now: datetime | None = None,
) -> VisibilityDecision:
    """判定单个片段的某译者译文是否可公开。"""
    key = segment["segment_key"]
    revs = list(revocations)
    auths = list(authorizations)
    reasons: list[str] = []

    if not translator_id:
        return VisibilityDecision(
            key, None, False, reasons=["译文修订缺少 translator_id，无授权主体"]
        )

    # 该译者 + 该作品的授权与撤回
    my_auths = [
        a for a in auths
        if a.get("translator_id") == translator_id and a.get("work_id") == segment.get("work_id")
    ]
    my_revs = [
        r for r in revs
        if r.get("translator_id") == translator_id and r.get("work_id") == segment.get("work_id")
    ]

    candidates: list[dict[str, Any]] = []
    carved: list[str] = []
    for auth in my_auths:
        aid = auth["auth_id"]
        if not _valid_now(auth, now):
            reasons.append(f"授权 {aid} 不在生效时间内")
            continue
        if any(_revocation_neutralizes_grant(r, auth) for r in my_revs):
            carved.append(aid)
            reasons.append(f"授权 {aid} 被声明作用域的撤回整体作废")
            continue
        if not scope_covers_segment(auth.get("scope_type"), auth.get("scope_ref"), segment):
            continue
        if any(_partial_revocation_hits(r, segment) for r in my_revs):
            carved.append(aid)
            reasons.append(f"授权 {aid} 的覆盖被局部撤回范围扣除（片段 {key}）")
            continue
        candidates.append(auth)

    if not candidates:
        return VisibilityDecision(
            key, translator_id, False,
            candidate_auths=[], decisive_auth=None,
            hidden_by_revocations=carved,
            reasons=reasons or ["没有任何生效授权覆盖该片段"],
        )

    # 明确版本优先级：priority 优先，其次 version，再次授予时间
    def rank(a: dict[str, Any]) -> tuple:
        return (
            int(a.get("priority") or 0),
            int(a.get("version") or 1),
            str(a.get("granted_at") or a.get("created_at") or ""),
        )

    winner = max(candidates, key=rank)
    return VisibilityDecision(
        key, translator_id, True,
        candidate_auths=[a["auth_id"] for a in candidates],
        decisive_auth=winner["auth_id"],
        hidden_by_revocations=carved,
        reasons=[
            f"命中授权 {[a['auth_id'] for a in candidates]}；"
            f"按 priority/version 选定决定性授权 {winner['auth_id']}"
            f"(priority={winner.get('priority')}, version={winner.get('version')})"
        ],
    )


def build_visibility_map(
    segments: Iterable[dict[str, Any]],
    translator_by_key: dict[str, str | None],
    authorizations: Iterable[dict[str, Any]],
    revocations: Iterable[dict[str, Any]],
    now: datetime | None = None,
) -> dict[str, VisibilityDecision]:
    """批量判定。``translator_by_key`` 给出每个片段当前译文修订的译者。"""
    auths = list(authorizations)
    revs = list(revocations)
    result: dict[str, VisibilityDecision] = {}
    for seg in segments:
        key = seg["segment_key"]
        result[key] = evaluate_translation(
            seg, translator_by_key.get(key), auths, revs, now=now
        )
    return result
