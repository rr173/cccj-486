"""SRT / WebVTT 确定性写出器。

同一组整数毫秒 cue 多次写出得到**逐字节相同**的结果；
配合解析器的整数毫秒往返，保证同格式重复导入导出不漂移。
"""

from __future__ import annotations

from typing import Any, Iterable

from .timecode import format_srt_time, format_vtt_time


def _field(cue: Any, name: str) -> Any:
    if isinstance(cue, dict):
        return cue[name]
    return getattr(cue, name)


def _text(cue: Any) -> str:
    text = _field(cue, "text")
    return str(text).replace("\r\n", "\n").replace("\r", "\n").strip("\n")


def render_srt(cues: Iterable[Any]) -> str:
    """渲染为标准 SubRip 文本（LF 行尾，序号从 1 连续）。"""
    blocks: list[str] = []
    for i, cue in enumerate(cues, start=1):
        start = int(_field(cue, "start_ms"))
        end = int(_field(cue, "end_ms"))
        text = _text(cue)
        blocks.append(
            f"{i}\n{format_srt_time(start)} --> {format_srt_time(end)}\n{text}"
        )
    if not blocks:
        # 合法的空 SRT：空文件（无 cue）。调用方仍可写出 0 字节或仅换行。
        return ""
    return "\n\n".join(blocks) + "\n"


def render_vtt(cues: Iterable[Any], title: str | None = None) -> str:
    """渲染为标准 WebVTT 文本（``WEBVTT`` 头、点号毫秒、LF 行尾）。"""
    header = "WEBVTT" + (f" - {title}" if title else "")
    blocks: list[str] = []
    for cue in cues:
        start = int(_field(cue, "start_ms"))
        end = int(_field(cue, "end_ms"))
        text = _text(cue)
        blocks.append(f"{format_vtt_time(start)} --> {format_vtt_time(end)}\n{text}")
    body = "\n\n".join(blocks)
    if body:
        return f"{header}\n\n{body}\n"
    # 无可见 cue 时仍输出合法的 WebVTT 头
    return f"{header}\n"


def compose_bilingual(source_text: str, translation_text: str | None) -> str:
    """把原文轨与（可能被授权隐藏的）译文轨组合成一条双语 cue 文本。

    译文为空/None 时只输出原文 —— 撤权后双语文件自然退化为合法原文。
    各轨内部换行保留；两轨之间用一个换行分隔（行结构由清单无损记录）。
    """
    src = (source_text or "").replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if not translation_text:
        return src
    tr = translation_text.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if not tr:
        return src
    return f"{src}\n{tr}"


def subtitle_bytes(content: str) -> bytes:
    return content.encode("utf-8")
