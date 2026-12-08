"""把解析结果转换为平台/站点统一的规范操作（ops）。

- 帧率交换 JSON：帧号 + 精确有理帧率 -> Fraction 毫秒 -> 声明舍入的发布毫秒；
- SRT / WebVTT：整数毫秒原生时间，精确值即整数，绝不二次漂移；
- WebVTT 双语约定：cue 内单独一行 ``---`` 分隔原文块与译文块，
  每块内部可含多行（特殊换行样例）；也可用 ``line_tracks`` 按物理行映射。
"""

from __future__ import annotations

import hashlib
from typing import Any

from .parsers.common import ParseResult
from .parsers.exchange import FRAME_KIND, MANIFEST_KIND, parse_exchange
from .timecode import Rounding, convert_frame_interval, round_ms


def hash_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def base_revision_id(site_id: str, segment_key: str, role: str) -> str:
    return f"{site_id}:{segment_key}:{role}:base"


def _timing_from_frame_cue(cue: dict[str, Any], default_rounding: str) -> dict[str, Any]:
    conv = convert_frame_interval(
        cue["start_frame"], cue["end_frame"], cue["fps"],
        cue.get("rounding") or default_rounding or Rounding.HALF_UP.value,
    )
    return {
        "time_basis": "frame",
        "fps": conv["fps"],
        "start_frame": conv["start_frame"],
        "end_frame": conv["end_frame"],
        "start_ms_exact": conv["start_ms_exact"],
        "end_ms_exact": conv["end_ms_exact"],
        "pub_start_ms": conv["pub_start_ms"],
        "pub_end_ms": conv["pub_end_ms"],
        "rounding": conv["rounding"],
    }


def _timing_from_manifest_cue(cue: dict[str, Any], default_rounding: str) -> dict[str, Any]:
    rounding = cue.get("rounding") or default_rounding or Rounding.HALF_UP.value
    start_exact = str(cue["start_ms_exact"])
    end_exact = str(cue["end_ms_exact"])
    pub_start = cue.get("pub_start_ms")
    pub_end = cue.get("pub_end_ms")
    if pub_start is None:
        pub_start = round_ms(start_exact, rounding)
    if pub_end is None:
        pub_end = round_ms(end_exact, rounding)
    return {
        "time_basis": "ms",
        "fps": cue.get("fps"),
        "start_frame": cue.get("start_frame"),
        "end_frame": cue.get("end_frame"),
        "start_ms_exact": start_exact,
        "end_ms_exact": end_exact,
        "pub_start_ms": int(pub_start),
        "pub_end_ms": int(pub_end),
        "rounding": rounding,
    }


def _track_op(t: dict[str, Any], cue_speaker: str | None, site_id: str,
              force_revision_ids: bool) -> dict[str, Any]:
    role = t["role"]
    rid = t.get("revision_id")
    if force_revision_ids or not rid:
        rid = base_revision_id(site_id, t.get("_segment_key", ""), role)
    return {
        "track_role": role,
        "lang": t.get("lang"),
        "text": t["text"],
        "speaker": t.get("speaker") or cue_speaker,
        "translator_id": t.get("translator_id"),
        "revision_id": rid,
        "parent_revision_id": t.get("parent_revision_id"),
        "site_id": t.get("site_id") or site_id,
    }


def ops_from_exchange(doc: dict[str, Any], site_id: str) -> list[dict[str, Any]]:
    """规范化交换文档 -> 一个片段一个 ``segment`` op（含全部轨）。"""
    ops: list[dict[str, Any]] = []
    for cue in doc["cues"]:
        key = cue["segment_key"]
        if doc["kind"] == FRAME_KIND:
            timing = _timing_from_frame_cue(cue, doc.get("rounding", Rounding.HALF_UP.value))
        else:
            timing = _timing_from_manifest_cue(cue, doc.get("rounding", Rounding.HALF_UP.value))
        tracks = []
        for t in cue["tracks"]:
            t2 = dict(t)
            t2["_segment_key"] = key
            # 清单自带全局 revision_id 时必须保留（无损再导入）；
            # 帧率交换文件的初始轨由站点生成本地 base id。
            force = doc["kind"] == FRAME_KIND
            tracks.append(_track_op(t2, cue.get("speaker"), site_id, force))
        ops.append({
            "op_id": f"op-{key}",
            "kind": "segment",
            "work_id": doc["work_id"],
            "segment_key": key,
            "seq": cue.get("seq"),
            "overlap_reason": cue.get("overlap_reason"),
            "timing": timing,
            "tracks": tracks,
            "doc_kind": doc["kind"],
        })
    return ops


def _split_bilingual_lines(lines: list[str], separator: str | None,
                           line_tracks: list[str] | None) -> dict[str, list[str]]:
    """把一个 VTT/SRT cue 的物理行分配到轨。"""
    if separator is not None:
        sep = separator.strip()
        idx = next((i for i, ln in enumerate(lines) if ln.strip() == sep), -1)
        if idx >= 0:
            source_lines = lines[:idx]
            trans_lines = lines[idx + 1:]
            return {
                "source": [ln for ln in source_lines],
                "translation": [ln for ln in trans_lines],
            }
    if line_tracks:
        # 按物理行顺序映射（每轨取一行；若需要多行请用分隔符约定）
        mapping: dict[str, list[str]] = {r: [] for r in line_tracks}
        for role, ln in zip(line_tracks, lines):
            mapping.setdefault(role, []).append(ln)
        return mapping
    return {"source": list(lines)}


def ops_from_cue_result(result: ParseResult, work_id: str, site_id: str,
                        options: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """SRT/VTT 解析结果 -> segment ops。"""
    options = options or {}
    separator = options.get("track_separator", "---") if options.get("bilingual") else None
    line_tracks = options.get("line_tracks")
    default_translator = options.get("default_translator_id")
    key_prefix = options.get("key_prefix")
    detect_overlap = options.get("detect_overlap", True)

    # 自动重叠检测（按发布毫秒区间相交）
    overlap_keys: set[str] = set()
    if detect_overlap:
        for i, a in enumerate(result.cues):
            for b in result.cues[i + 1:]:
                if a.start_ms < b.end_ms and b.start_ms < a.end_ms:
                    overlap_keys.add(a.cue_id or f"cue-{a.index or i+1:03d}")
                    overlap_keys.add(b.cue_id or f"cue-{b.index or i+2:03d}")

    ops: list[dict[str, Any]] = []
    for i, cue in enumerate(result.cues, start=1):
        if cue.cue_id:
            key = cue.cue_id
        elif key_prefix:
            key = f"{key_prefix}-{i:03d}"
        else:
            key = f"{work_id}/cue-{i:03d}"
        lines = cue.lines or cue.text.split("\n")
        blocks = _split_bilingual_lines(lines, separator, line_tracks)

        tracks: list[dict[str, Any]] = []
        for role, role_lines in blocks.items():
            text = "\n".join(role_lines).strip("\n")
            if not text.strip():
                continue
            rid = base_revision_id(site_id, key, role)
            tracks.append({
                "track_role": role,
                "lang": "zh" if role == "source" else (options.get("translation_lang") or "en"),
                "text": text,
                "speaker": cue.speaker,
                "translator_id": default_translator if role == "translation" else None,
                "revision_id": rid,
                "parent_revision_id": None,
                "site_id": site_id,
            })
        if not tracks:
            continue

        reason = options.get("overlap_reason")
        if key in overlap_keys and not reason:
            reason = "导入自动检测：与同批其他字幕时间重叠（overlap detected）"
        timing = {
            "time_basis": "ms",
            "fps": None,
            "start_frame": None,
            "end_frame": None,
            "start_ms_exact": str(cue.start_ms),
            "end_ms_exact": str(cue.end_ms),
            "pub_start_ms": cue.start_ms,
            "pub_end_ms": cue.end_ms,
            "rounding": Rounding.HALF_UP.value,
        }
        ops.append({
            "op_id": f"op-{key}",
            "kind": "segment",
            "work_id": work_id,
            "segment_key": key,
            "seq": i,
            "overlap_reason": reason,
            "timing": timing,
            "tracks": tracks,
            "doc_kind": result.format,
        })
    return ops


def build_ops_for_content(fmt: str, content: bytes | str | dict[str, Any],
                          work_id: str | None, site_id: str,
                          options: dict[str, Any] | None = None) -> tuple[list[dict], dict]:
    """统一入口：解析任意受支持格式并产出 ops + 解析元信息。"""
    options = dict(options or {})
    fmt_norm = str(fmt or "").strip().lower()
    if fmt_norm in ("frame_exchange", "frame", "exchange", "manifest", "json") or (
        isinstance(content, (dict,)) or (isinstance(content, str) and content.lstrip().startswith("{"))
    ):
        doc = parse_exchange(content)
        if work_id:
            doc["work_id"] = work_id
        ops = ops_from_exchange(doc, site_id)
        meta = {
            "parser": "exchange-json",
            "kind": doc["kind"],
            "cues": len(doc["cues"]),
            "warnings": [],
            "doc": doc,
        }
        return ops, meta

    from .parsers import parse_content
    result = parse_content(fmt, content)
    if not work_id:
        raise ValueError("SRT/WebVTT 导入必须通过 options/work_id 指定作品号")
    ops = ops_from_cue_result(result, work_id, site_id, options)
    meta = {
        "parser": f"{result.format}-parser",
        "kind": result.format,
        "cues": len(result.cues),
        "warnings": result.warnings,
        "meta": result.meta,
    }
    return ops, meta


def edit_op(work_id: str, segment_key: str, track_role: str, text: str, *,
            site_id: str, revision_id: str, parent_revision_id: str | None,
            speaker: str | None = None, translator_id: str | None = None,
            timing: dict[str, Any] | None = None, overlap_reason: str | None = None,
            lang: str | None = None) -> dict[str, Any]:
    """构造单轨编辑 op（站点离线修改 / 冲突修改都走它）。"""
    track = {
        "track_role": track_role,
        "lang": lang or ("zh" if track_role == "source" else "en"),
        "text": text,
        "speaker": speaker,
        "translator_id": translator_id,
        "revision_id": revision_id,
        "parent_revision_id": parent_revision_id,
        "site_id": site_id,
    }
    op: dict[str, Any] = {
        "op_id": f"op-{revision_id}",
        "kind": "track",
        "work_id": work_id,
        "segment_key": segment_key,
        "seq": None,
        "overlap_reason": overlap_reason,
        "timing": timing,
        "tracks": [track],
        "doc_kind": "edit",
    }
    return op
