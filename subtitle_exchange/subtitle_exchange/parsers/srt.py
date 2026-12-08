"""生产用 SRT（SubRip）解析器 —— 验收时另有一套独立解析器。

严格遵循 SubRip 常见块结构：

```
序号
HH:MM:SS,mmm --> HH:MM:SS,mmm
文本行1
文本行2

```

- 毫秒分隔符为逗号；本解析器同时容忍点号（容错，不影响交付格式判定）。
- 支持 CRLF/CR/LF 行尾、UTF-8 BOM、块内 ``<i>`` 等标签。
- 不做任何时间漂移：时间码直接转整数毫秒。
"""

from __future__ import annotations

import re

from ..errors import ParseError
from ..timecode import parse_timecode
from .common import Cue, ParseResult, decode_text, is_blank, split_physical_lines, strip_tags

_TIMING_RE = re.compile(r"-->")


def parse_srt(raw: bytes | str) -> ParseResult:
    text = decode_text(raw)
    lines = split_physical_lines(text)

    # 切成块：以空行分隔；连续空行视为一个分隔
    blocks: list[list[str]] = []
    current: list[str] = []
    for line in lines:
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
    expected_index = 1

    for block_no, block in enumerate(blocks, start=1):
        timing_pos = next((i for i, ln in enumerate(block) if _TIMING_RE.search(ln)), -1)
        if timing_pos < 0:
            # 非字幕块（例如误混入的说明）——SRT 没有 NOTE 语法，直接报错更安全
            raise ParseError(
                f"SRT 第 {block_no} 块缺少时间码行（-->）: {block[:2]!r}"
            )

        head_lines = block[:timing_pos]
        timing_line = block[timing_pos]
        body_lines = block[timing_pos + 1 :]

        index: int | None = None
        if head_lines:
            first = head_lines[0].strip()
            if re.fullmatch(r"\d+", first):
                index = int(first)
                if index != expected_index:
                    warnings.append(
                        f"SRT 序号不连续: 期望 {expected_index}，实际 {index}（块 {block_no}）"
                    )
                expected_index = index + 1
            else:
                warnings.append(f"SRT 块 {block_no} 时间码前存在非序号行: {first!r}")

        tokens = timing_line.split()
        if len(tokens) < 3 or "-->" not in tokens:
            raise ParseError(f"SRT 时间码行格式错误: {timing_line!r}")
        try:
            start_ms = parse_timecode(tokens[0])
            end_ms = parse_timecode(tokens[2]) if tokens[1] == "-->" else parse_timecode(tokens[1])
        except ValueError as exc:
            raise ParseError(f"SRT 块 {block_no} 时间解析失败: {exc}") from exc
        if end_ms <= start_ms:
            raise ParseError(
                f"SRT 块 {block_no} 结束时间必须晚于开始时间: {start_ms}->{end_ms}"
            )

        if not body_lines or all(is_blank(ln) for ln in body_lines):
            raise ParseError(f"SRT 块 {block_no} 没有字幕文本")

        raw_text = "\n".join(body_lines)
        speaker, plain = (None, strip_tags(raw_text))
        # SRT 没有标准说话人语法；支持常见的 "姓名：台词" 仅作为文本保留，不结构化。
        plain_lines = [ln for ln in plain.split("\n")]
        text = "\n".join(plain_lines).strip("\n")
        if not text.strip():
            raise ParseError(f"SRT 块 {block_no} 字幕文本为空")

        cues.append(
            Cue(
                start_ms=start_ms,
                end_ms=end_ms,
                text=text,
                index=index,
                speaker=speaker,
                lines=text.split("\n"),
                meta={"block_no": block_no},
            )
        )

    if not cues:
        raise ParseError("SRT 文件未解析出任何 cue")
    return ParseResult(cues=cues, format="srt", warnings=warnings, meta={"cue_count": len(cues)})
