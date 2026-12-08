"""解析器统一入口。

支持的导入格式标识：
- ``srt``：SubRip（毫秒时间码，逗号）
- ``webvtt`` / ``vtt``：WebVTT（毫秒时间码，点号）
- ``frame_exchange`` / ``frame`` / ``exchange`` / ``manifest``：
  帧率交换 JSON 或伴随清单 JSON
"""

from __future__ import annotations

from typing import Any

from ..errors import ValidationError
from .common import ParseResult
from .exchange import parse_exchange
from .srt import parse_srt
from .vtt import parse_vtt

FORMAT_ALIASES = {
    "srt": "srt",
    "subrip": "srt",
    "webvtt": "webvtt",
    "vtt": "webvtt",
    "web-vtt": "webvtt",
    "frame_exchange": "exchange",
    "frame": "exchange",
    "frame-sub": "exchange",
    "exchange": "exchange",
    "manifest": "exchange",
    "companion-manifest": "exchange",
    "json": "exchange",
}


def normalize_format(fmt: str) -> str:
    key = str(fmt or "").strip().lower().replace("_", "-")
    # 允许 frame_exchange 这类下划线
    key_under = str(fmt or "").strip().lower()
    mapped = FORMAT_ALIASES.get(key) or FORMAT_ALIASES.get(key_under)
    if not mapped:
        raise ValidationError(
            f"不支持的导入格式 {fmt!r}；可选 srt / webvtt / frame_exchange / manifest"
        )
    return mapped


def parse_content(fmt: str, content: bytes | str | dict[str, Any]) -> ParseResult | dict[str, Any]:
    """按格式分发解析。JSON 交换文档返回规范化 dict，其余返回 :class:`ParseResult`。"""
    mapped = normalize_format(fmt)
    if mapped == "srt":
        return parse_srt(content)  # type: ignore[arg-type]
    if mapped == "webvtt":
        return parse_vtt(content)  # type: ignore[arg-type]
    return parse_exchange(content)
