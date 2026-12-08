"""可重新导入的伴随清单（companion manifest）规范与字段声明。

SRT 与 WebVTT 是**公开播放格式**，只能承载时间码与纯文本行；
下列结构化字段无法由它们无损表达，因此由 ``manifest.json`` 独家无损保留，
并可通过 ``POST /api/import``（format=manifest）或 CLI 重新导入平台。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from .parsers.exchange import MANIFEST_KIND, SCHEMA_ID

MANIFEST_FILENAME = "manifest.json"

#: 明确声明：这些字段只能由伴随清单无损保留（SRT/WebVTT 交付中不存在等价结构）
LOSSLESS_ONLY_FIELDS: list[dict[str, str]] = [
    {
        "field": "segments[].tracks[].role",
        "meaning": "独立原文轨(source)与译文轨(translation)的轨身份/语言归属",
        "why_not_in_public_format": "SRT/WebVTT 的 cue 负载只是文本行序列，没有轨角色；"
        "双语文件中“哪几行是原文/译文”只能靠约定或行序推断，无法无损还原。",
    },
    {
        "field": "segments[].speaker(_id)",
        "meaning": "说话人结构化身份（id 与显示名）",
        "why_not_in_public_format": "SRT 无说话人语法；WebVTT 的 <v> 语音标签只是渲染提示，"
        "不保留稳定 speaker_id，且我方交付文件不注入标签以保证逐字节往返。",
    },
    {
        "field": "segments[].overlap_reason",
        "meaning": "时间重叠原因（如同台抢答、同时发声、更正重叠）",
        "why_not_in_public_format": "两种格式都允许时间重叠的 cue，但没有任何字段记录重叠原因。",
    },
    {
        "field": "segments[].time_refs.fps/start_frame/end_frame",
        "meaning": "帧率交换文件的原始帧号与精确有理数帧率（如 24000/1001）",
        "why_not_in_public_format": "SRT/WebVTT 只有毫秒时间码；帧号与帧率在换算舍入后不可反推。",
    },
    {
        "field": "segments[].time_refs.start_ms_exact/end_ms_exact",
        "meaning": "精确有理毫秒（Fraction 字符串）与声明的舍入策略",
        "why_not_in_public_format": "公开格式时间码只有整数毫秒，舍入前的有理值与舍入声明丢失。",
    },
    {
        "field": "track_revisions[]（revision_id/parent/site_id/content_hash/status）",
        "meaning": "每条修改的不可变修订谱系、来源站点、父子关系与冲突/锁定状态",
        "why_not_in_public_format": "播放文件不含修订历史；冲突两套修改与审核锁定结果无法从字幕文件恢复。",
    },
    {
        "field": "authorizations[] / revocations[]",
        "meaning": "译者授权、显式版本优先级(priority/version)、生效期与撤回声明作用域",
        "why_not_in_public_format": "授权与撤回是发布治理元数据，不属于字幕播放格式；"
        "文件里只能看到“当前可见”的结果，看不到规则与历史。",
    },
    {
        "field": "conflicts[] / review_audit[] / lock_epoch",
        "meaning": "跨站点同原文冲突的双方修订、审核选定结果与锁定纪元",
        "why_not_in_public_format": "公开字幕只呈现锁定后的文本，冲突过程与审核结论无法从文件重建。",
    },
    {
        "field": "visibility_decisions[].decisive_auth",
        "meaning": "每个片段命中的授权集合与按版本优先级选出的决定性授权",
        "why_not_in_public_format": "属于平台判定/审计信息，播放格式无对应位置。",
    },
    {
        "field": "文本行结构中的空行/精确换行语义",
        "meaning": "轨内多行换行的精确切分（尤其空行边界）",
        "why_not_in_public_format": "SRT/WebVTT 以空行分隔 cue，cue 内不能安全表达空行；"
        "清单以 lines 数组与 \\n 文本双重保留。",
    },
]


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def dump_manifest(doc: dict[str, Any]) -> bytes:
    doc = dict(doc)
    doc["schema"] = SCHEMA_ID
    doc["kind"] = MANIFEST_KIND
    doc.setdefault("lossless_only_fields", LOSSLESS_ONLY_FIELDS)
    return (json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=False) + "\n").encode("utf-8")


def load_manifest(raw: bytes | str | dict[str, Any]) -> dict[str, Any]:
    """读取清单为 dict（不做完整规范化，交给 reimport 流程）。"""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, bytes):
        return json.loads(raw.decode("utf-8-sig"))
    return json.loads(raw)
