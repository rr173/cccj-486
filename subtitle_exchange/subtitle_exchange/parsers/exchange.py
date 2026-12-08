"""帧率字幕交换文件 / 伴随清单的 JSON 解析与校验。

两种文档共用同一规范（``subtitle-exchange/1``）：

- ``kind="frame-exchange"``：站点离线编辑工具导出的**有帧率**交换文件，
  时间用 ``start_frame/end_frame + fps`` 表达，携带双轨、说话人、换行、重叠原因；
- ``kind="companion-manifest"``：平台交付 SRT/WebVTT 时输出的**可重新导入**清单，
  时间同时保留精确有理毫秒与声明舍入后的发布毫秒，并携带授权/撤回/冲突/锁定全量状态。
"""

from __future__ import annotations

import json
from typing import Any

from ..errors import ParseError
from ..timecode import Rounding, parse_fps

SCHEMA_ID = "subtitle-exchange/1"
FRAME_KIND = "frame-exchange"
MANIFEST_KIND = "companion-manifest"


def _as_list(value: Any, name: str) -> list:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ParseError(f"交换文档字段 {name} 必须是数组")
    return value


def _norm_speaker(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        # 优先 name，其次 id；都没有则 None
        name = value.get("name") or value.get("display") or value.get("id")
        return str(name) if name is not None else None
    return str(value)


def _norm_track(t: Any, cue_key: str, idx: int) -> dict[str, Any]:
    if not isinstance(t, dict):
        raise ParseError(f"片段 {cue_key} 的第 {idx} 条轨不是对象")
    role = t.get("role")
    if role not in ("source", "translation"):
        raise ParseError(f"片段 {cue_key} 的轨 role 必须是 source/translation，得到 {role!r}")
    text = t.get("text")
    if text is None:
        lines = t.get("lines")
        if isinstance(lines, list) and lines:
            text = "\n".join(str(x) for x in lines)
        else:
            raise ParseError(f"片段 {cue_key} 的 {role} 轨缺少 text/lines")
    text = str(text)
    lines = t.get("lines")
    if not isinstance(lines, list) or not lines:
        lines = text.split("\n")
    else:
        lines = [str(x) for x in lines]
    return {
        "role": role,
        "lang": str(t.get("lang") or ("zh" if role == "source" else "en")),
        "text": text,
        "lines": lines,
        "speaker": _norm_speaker(t.get("speaker")),
        "translator_id": t.get("translator_id"),
        "revision_id": t.get("revision_id"),
        "site_id": t.get("site_id"),
        "parent_revision_id": t.get("parent_revision_id"),
    }


def normalize_document(doc: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(doc, dict):
        raise ParseError("交换文档顶层必须是 JSON 对象")
    schema = doc.get("schema", SCHEMA_ID)
    if schema != SCHEMA_ID:
        raise ParseError(f"不支持的交换文档 schema: {schema!r}（期望 {SCHEMA_ID}）")

    kind = doc.get("kind") or doc.get("format")
    # 兼容写法：format == "frame-rate-subtitle-exchange"
    if kind == "frame-rate-subtitle-exchange":
        kind = FRAME_KIND
    if kind not in (FRAME_KIND, MANIFEST_KIND):
        raise ParseError(
            f"交换文档 kind 必须是 {FRAME_KIND!r} 或 {MANIFEST_KIND!r}，得到 {kind!r}"
        )

    work_id = doc.get("work_id")
    if not work_id:
        raise ParseError("交换文档缺少 work_id")

    rounding = doc.get("rounding", Rounding.HALF_UP.value)
    try:
        rounding = Rounding(rounding).value
    except ValueError as exc:
        raise ParseError(f"未知舍入策略 rounding={rounding!r}") from exc

    fps = doc.get("fps")
    fps_text: str | None = None
    if kind == FRAME_KIND:
        if fps is None:
            raise ParseError("帧率交换文件必须声明 fps（精确有理数，如 '24000/1001'）")
        fps_f = parse_fps(fps)  # 校验
        fps_text = f"{fps_f.numerator}/{fps_f.denominator}" if fps_f.denominator != 1 else str(fps_f.numerator)

    raw_cues = _as_list(doc.get("cues") if doc.get("cues") is not None else doc.get("segments"), "cues/segments")
    if not raw_cues:
        raise ParseError("交换文档没有任何 cues/segments")

    cues: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for i, c in enumerate(raw_cues, start=1):
        if not isinstance(c, dict):
            raise ParseError(f"第 {i} 个 cue 不是对象")
        key = str(c.get("segment_key") or c.get("cue_key") or f"seg-{i:03d}")
        if key in seen_keys:
            raise ParseError(f"片段键重复: {key}")
        seen_keys.add(key)

        cue: dict[str, Any] = {
            "segment_key": key,
            "seq": int(c.get("seq") or i),
            "overlap_reason": c.get("overlap_reason"),
            "speaker": _norm_speaker(c.get("speaker")),
            "tracks": [_norm_track(t, key, j) for j, t in enumerate(_as_list(c.get("tracks"), f"cues[{i}].tracks"), start=1)],
        }
        if not cue["tracks"]:
            raise ParseError(f"片段 {key} 至少需要一条轨")
        roles = {t["role"] for t in cue["tracks"]}
        if "source" not in roles:
            raise ParseError(f"片段 {key} 缺少独立原文轨(source)")

        if kind == FRAME_KIND:
            sf = c.get("start_frame")
            ef = c.get("end_frame")
            if sf is None or ef is None:
                raise ParseError(f"帧率片段 {key} 缺少 start_frame/end_frame")
            cue["start_frame"] = int(sf)
            cue["end_frame"] = int(ef)
            cue["fps"] = fps_text
        else:
            # 清单：优先精确毫秒字符串；允许直接给整数
            for field_exact, field_pub in (
                ("start_ms_exact", "pub_start_ms"),
                ("end_ms_exact", "pub_end_ms"),
            ):
                exact = c.get(field_exact)
                pub = c.get(field_pub)
                if exact is None and pub is None:
                    raise ParseError(f"清单片段 {key} 缺少 {field_exact}/{field_pub}")
                cue[field_exact] = str(exact) if exact is not None else str(int(pub))
                cue[field_pub] = int(pub) if pub is not None else None
            cue["fps"] = c.get("fps")
            cue["start_frame"] = c.get("start_frame")
            cue["end_frame"] = c.get("end_frame")
            cue["rounding"] = c.get("rounding") or rounding

        cues.append(cue)

    return {
        "schema": SCHEMA_ID,
        "kind": kind,
        "work_id": str(work_id),
        "title": doc.get("title") or str(work_id),
        "source_lang": str(doc.get("source_lang") or "zh"),
        "translation_lang": str(doc.get("translation_lang") or "en"),
        "fps": fps_text,
        "rounding": rounding,
        "generated_at": doc.get("generated_at"),
        "produced_by": doc.get("produced_by"),
        "lossless_only_fields": doc.get("lossless_only_fields") or [],
        "cues": cues,
        "authorizations": _as_list(doc.get("authorizations"), "authorizations"),
        "revocations": _as_list(doc.get("revocations"), "revocations"),
        "conflicts": _as_list(doc.get("conflicts"), "conflicts"),
        "releases": _as_list(doc.get("releases"), "releases"),
        "raw": doc,
    }


def parse_exchange(raw: bytes | str | dict[str, Any]) -> dict[str, Any]:
    """解析交换文档；接受 JSON 文本、字节或已解析 dict。"""
    if isinstance(raw, dict):
        doc = raw
    elif isinstance(raw, bytes):
        try:
            doc = json.loads(raw.decode("utf-8-sig"))
        except json.JSONDecodeError as exc:
            raise ParseError(f"交换文件不是合法 JSON: {exc}") from exc
    else:
        try:
            doc = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ParseError(f"交换文件不是合法 JSON: {exc}") from exc
    return normalize_document(doc)
