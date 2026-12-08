"""解析器公共数据结构与文本工具。

生产解析器与 ``scripts/independent_verify.py`` 中的验收解析器是**两套独立实现**，
互不 import，避免“用同一套代码自证正确”。
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Cue:
    """一条字幕 cue 的规范中间表示。

    ``text`` 是去掉标签后的纯文本，多行以 ``\\n`` 连接；
    ``speaker`` 仅当格式本身携带说话人标记时提取（WebVTT 的 ``<v>``）。
    """

    start_ms: int
    end_ms: int
    text: str
    index: int | None = None
    cue_id: str | None = None
    speaker: str | None = None
    lines: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.lines and self.text:
            self.lines = self.text.split("\n")


@dataclass
class ParseResult:
    cues: list[Cue]
    format: str
    warnings: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)


def decode_text(raw: bytes | str) -> str:
    """按 UTF-8（容忍 BOM）解码；输入已是 str 时原样返回。"""
    if isinstance(raw, bytes):
        return raw.decode("utf-8-sig")
    if raw and raw[0] == "﻿":
        return raw.lstrip("﻿")
    return raw


def split_physical_lines(text: str) -> list[str]:
    """只按 CR LF / CR / LF 切物理行（不使用 str.splitlines，避免误切 U+2028 等）。"""
    return re.split(r"\r\n|\r|\n", text)


_TAG_RE = re.compile(r"<[^>]+>")
_VOICE_RE = re.compile(r"<v(?:\s+([^>]*?))?\s*>(.*?)</v\s*>", re.IGNORECASE | re.DOTALL)
_INLINE_TS_RE = re.compile(r"<\d{2}:\d{2}:\d{2}[.,]\d{3}>")


def strip_tags(text: str) -> str:
    """去除字幕标签并反转义实体；返回纯文本（保留内部换行）。"""
    # 先去掉 WebVTT 内联时间戳标签
    text = _INLINE_TS_RE.sub("", text)
    # 提取并移除 voice 标签（speaker 由 extract_voice 单独处理，这里去标签留文本）
    text = _VOICE_RE.sub(lambda m: m.group(2), text)
    text = _TAG_RE.sub("", text)
    text = html.unescape(text)
    text = text.replace("\xa0", " ")
    return text


def extract_voice(text: str) -> tuple[str | None, str]:
    """从 WebVTT 负载中提取第一个 ``<v Speaker>...</v>`` 的说话人与去标签文本。"""
    m = _VOICE_RE.search(text)
    speaker = None
    if m:
        attr = (m.group(1) or "").strip()
        if attr:
            # voice 标签属性即说话人名（可能带引号）
            speaker = attr.strip('"').strip("'").strip() or None
    return speaker, strip_tags(text)


def is_blank(line: str) -> bool:
    return line.strip() == ""
