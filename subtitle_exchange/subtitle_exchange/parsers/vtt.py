"""生产用 WebVTT 解析器 —— 验收时另有一套独立解析器。

支持：
- 首行 ``WEBVTT`` 头（可带标题）与 UTF-8 BOM；
- cue 标识符（时间码前的任意非空行，作为 cue_id 保留，可承载稳定片段键）；
- ``NOTE`` / ``STYLE`` / ``REGION`` 块跳过；
- 毫秒点号时间码与 cue settings（``align``/``position`` 等）；
- 多行负载（真实换行即换行）、CRLF/CR 行尾；
- ``<v Speaker>…</v>`` 说话人标记、``<b>/<i>/<u>/<c>`` 与内联时间戳标签。
"""

from __future__ import annotations

import re

from ..errors import ParseError
from ..timecode import parse_timecode
from .common import Cue, ParseResult, decode_text, extract_voice, is_blank, split_physical_lines

_TIMING_RE = re.compile(r"-->")
_HEADER_RE = re.compile(r"^WEBVTT(?:[ \t].*)?$")


def parse_vtt(raw: bytes | str) -> ParseResult:
    text = decode_text(raw)
    lines = split_physical_lines(text)

    # 去掉开头可能的空行后校验 WEBVTT 头
    idx = 0
    while idx < len(lines) and is_blank(lines[idx]):
        idx += 1
    if idx >= len(lines) or not _HEADER_RE.match(lines[idx].strip()):
        raise ParseError("WebVTT 文件必须以 'WEBVTT' 开头")
    header = lines[idx].strip()
    idx += 1

    # 切块
    blocks: list[list[str]] = []
    current: list[str] = []
    for line in lines[idx:]:
        if is_blank(line):
            if current:
                blocks.append(current)
                current = []
        else:
            current.append(line.rstrip("\r"))
    if current:
        blocks.append(current)

    cues: list[Cue] = []
    warnings: list[str] = []
    notes = 0
    skipped_blocks = 0

    for block_no, block in enumerate(blocks, start=1):
        first = block[0].strip()
        upper = first.upper()
        if upper.startswith("NOTE") or upper.startswith("STYLE") or upper.startswith("REGION"):
            notes += 1
            skipped_blocks += 1
            continue

        timing_pos = next((i for i, ln in enumerate(block) if _TIMING_RE.search(ln)), -1)
        if timing_pos < 0:
            # 无法识别的块：VTT 中可能是畸形内容，记录警告并跳过而不是误判成 cue
            warnings.append(f"VTT 块 {block_no} 缺少时间码，已跳过: {first[:40]!r}")
            skipped_blocks += 1
            continue

        cue_id: str | None = None
        if timing_pos >= 1:
            # 时间码之前的行作为 cue 标识符（标准规定标识符不得含 -->）
            id_lines = [ln.strip() for ln in block[:timing_pos] if ln.strip()]
            if id_lines:
                cue_id = "\n".join(id_lines)
        timing_line = block[timing_pos]
        body_lines = block[timing_pos + 1 :]

        tokens = timing_line.split()
        arrow_i = next((i for i, t in enumerate(tokens) if t == "-->"), None)
        if arrow_i is None or arrow_i == 0 or arrow_i + 1 >= len(tokens):
            raise ParseError(f"VTT 块 {block_no} 时间码行格式错误: {timing_line!r}")
        try:
            start_ms = parse_timecode(tokens[arrow_i - 1])
            end_ms = parse_timecode(tokens[arrow_i + 1])
        except ValueError as exc:
            raise ParseError(f"VTT 块 {block_no} 时间解析失败: {exc}") from exc
        if end_ms <= start_ms:
            raise ParseError(
                f"VTT 块 {block_no} 结束时间必须晚于开始时间: {start_ms}->{end_ms}"
            )

        if not body_lines or all(is_blank(ln) for ln in body_lines):
            raise ParseError(f"VTT 块 {block_no} 没有字幕文本")

        raw_text = "\n".join(body_lines)
        speaker, plain = extract_voice(raw_text)
        text = "\n".join(plain.split("\n")).strip("\n")
        if not text.strip():
            raise ParseError(f"VTT 块 {block_no} 字幕文本为空")

        cues.append(
            Cue(
                start_ms=start_ms,
                end_ms=end_ms,
                text=text,
                index=len(cues) + 1,
                cue_id=cue_id,
                speaker=speaker,
                lines=text.split("\n"),
                meta={"block_no": block_no, "settings": tokens[arrow_i + 2 :]},
            )
        )

    if not cues:
        raise ParseError("WebVTT 文件未解析出任何 cue")
    return ParseResult(
        cues=cues,
        format="webvtt",
        warnings=warnings,
        meta={"cue_count": len(cues), "note_blocks": notes, "skipped_blocks": skipped_blocks,
              "header": header,
              "title": header[len("WEBVTT"):].lstrip(" \t-").strip() if len(header) > 6 else None},
    )
