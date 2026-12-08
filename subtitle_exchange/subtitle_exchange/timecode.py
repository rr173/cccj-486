"""时间换算：全部走 :class:`fractions.Fraction` 精确有理数。

设计要点
--------
1. 帧率（如 ``24000/1001``、``25``、``23.976``）一律解析为 Fraction，
   帧 -> 毫秒的换算是 ``frame * 1000 / fps``，中途不做浮点近似。
2. 只有在写入 SRT/WebVTT（毫秒整数时间码）时才按**声明的舍入策略**取整，
   舍入结果与原始精确值同时入库（``*_ms_exact`` 为 Fraction 字符串，
   ``pub_*_ms`` 为对外发布的整数毫秒）。
3. SRT/WebVTT 原生时间本身就是整数毫秒，解析后即为 ``Fraction(ms)``，
   因此同格式“导入 -> 导出 -> 再导入”的时间码严格相等，不会继续漂移。
"""

from __future__ import annotations

from fractions import Fraction
from enum import Enum
from typing import Union

# 类型别名：毫秒精确值统一用 Fraction，持久化时写成 "分子/分母" 或 "整数"
MsValue = Union[int, Fraction, str]


class Rounding(str, Enum):
    """声明的舍入策略（发布到毫秒整数时间码时使用）。"""

    HALF_UP = "half_up"        # 四舍五入（0.5 向上）—— 本项目默认
    HALF_EVEN = "half_even"    # 银行家舍入（0.5 取偶）
    FLOOR = "floor"            # 向下取整
    CEIL = "ceil"              # 向上取整
    TRUNC = "trunc"            # 截断小数


DEFAULT_ROUNDING = Rounding.HALF_UP


def parse_fps(value: Union[str, int, float, Fraction]) -> Fraction:
    """把帧率声明解析为精确 Fraction。

    支持 ``"25"``、``"24000/1001"``、``"23.976"``（十进制字符串按字面精确解析，
    即 23976/1000）、``25``、``Fraction``。
    """
    if isinstance(value, Fraction):
        fps = value
    elif isinstance(value, int):
        fps = Fraction(value, 1)
    elif isinstance(value, float):
        # 不允许 float 隐式带来二进制误差；要求调用方传字符串。
        fps = Fraction(str(value))
    else:
        text = str(value).strip()
        if "/" in text:
            num, den = text.split("/", 1)
            fps = Fraction(int(num.strip()), int(den.strip()))
        else:
            fps = Fraction(text)  # 十进制字符串精确
    if fps <= 0:
        raise ValueError(f"帧率必须为正数，得到 {value!r}")
    return fps


def frame_to_ms_exact(frame: int, fps: Union[str, Fraction]) -> Fraction:
    """帧号 -> 精确毫秒（Fraction）。``ms = frame * 1000 / fps``。"""
    if frame < 0:
        raise ValueError(f"帧号不能为负: {frame}")
    f = parse_fps(fps)
    return Fraction(frame * 1000, 1) / f


def fraction_to_ms_string(value: MsValue) -> str:
    """把毫秒精确值序列化为无损字符串（整数或 ``n/d``）。"""
    if isinstance(value, Fraction):
        return str(value.numerator) if value.denominator == 1 else f"{value.numerator}/{value.denominator}"
    if isinstance(value, int):
        return str(value)
    # 字符串：可能是 "1001/24" 或 "42"
    text = str(value).strip()
    if "/" in text:
        num, den = text.split("/", 1)
        return str(Fraction(int(num), int(den)))  # 约分后输出
    return str(Fraction(text))


def parse_ms_string(text: str) -> Fraction:
    """读取 :func:`fraction_to_ms_string` 产出的字符串。"""
    return Fraction(str(text).strip())


def round_ms(value: Union[Fraction, int, str], mode: Union[Rounding, str] = DEFAULT_ROUNDING) -> int:
    """按声明策略把精确毫秒舍入为非负整数毫秒。"""
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        value = parse_ms_string(value)
    if not isinstance(value, Fraction):
        value = Fraction(value)
    if value < 0:
        raise ValueError("字幕时间不能为负")
    r = Rounding(mode) if not isinstance(mode, Rounding) else mode
    if r is Rounding.HALF_UP:
        # 非负数：floor(x + 1/2)
        return int((value + Fraction(1, 2)).__floor__())
    if r is Rounding.HALF_EVEN:
        # 显式银行家舍入，避免依赖 round() 的浮点行为
        n, d = value.numerator, value.denominator
        q, rem = divmod(n, d)
        if rem * 2 < d:
            return q
        if rem * 2 > d:
            return q + 1
        return q if q % 2 == 0 else q + 1
    if r is Rounding.FLOOR:
        return value.__floor__()
    if r is Rounding.CEIL:
        return value.__ceil__()
    if r is Rounding.TRUNC:
        return int(value)
    raise ValueError(f"未知舍入策略: {mode}")


def hmsms(ms: int) -> tuple[int, int, int, int]:
    """整数毫秒 -> (时, 分, 秒, 毫秒)。"""
    if ms < 0:
        raise ValueError("时间码不能为负")
    h, rem = divmod(int(ms), 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, milli = divmod(rem, 1000)
    return h, m, s, milli


def format_srt_time(ms: int) -> str:
    """SRT 时间码：``HH:MM:SS,mmm``（逗号毫秒分隔）。"""
    h, m, s, milli = hmsms(ms)
    return f"{h:02d}:{m:02d}:{s:02d},{milli:03d}"


def format_vtt_time(ms: int) -> str:
    """WebVTT 时间码：``HH:MM:SS.mmm``（点号毫秒分隔）。"""
    h, m, s, milli = hmsms(ms)
    return f"{h:02d}:{m:02d}:{s:02d}.{milli:03d}"


_TIME_RE = None  # 延迟编译


def parse_timecode(text: str) -> int:
    """解析 SRT/VTT 时间码为整数毫秒。

    接受 ``HH:MM:SS,mmm``、``HH:MM:SS.mmm``、``MM:SS.mmm``，
    毫秒分隔符逗号/点均可（解析器对两种公开格式都宽容，格式归属由调用方决定）。
    """
    import re

    t = text.strip()
    m = re.fullmatch(
        r"(?:(\d{1,2}):)?(\d{1,2}):(\d{1,2})[,.](\d{1,3})",
        t,
    )
    if not m:
        # 也允许没有小数的 HH:MM:SS
        m2 = re.fullmatch(r"(?:(\d{1,2}):)?(\d{1,2}):(\d{1,2})", t)
        if not m2:
            raise ValueError(f"无法解析时间码: {text!r}")
        hh = int(m2.group(1) or 0)
        mm = int(m2.group(2))
        ss = int(m2.group(3))
        milli = 0
    else:
        hh = int(m.group(1) or 0)
        mm = int(m.group(2))
        ss = int(m.group(3))
        frac = m.group(4)
        milli = int(frac.ljust(3, "0")[:3])  # 1-2 位小数按十分/百分秒处理
    if mm >= 60 or ss >= 60:
        raise ValueError(f"时间码分/秒越界: {text!r}")
    return ((hh * 60 + mm) * 60 + ss) * 1000 + milli


def convert_frame_interval(
    start_frame: int,
    end_frame: int,
    fps: Union[str, Fraction],
    rounding: Union[Rounding, str] = DEFAULT_ROUNDING,
) -> dict:
    """一次性产出帧区间的完整时间换算记录。

    返回字段同时包含精确有理数字符串与声明舍入后的发布毫秒，
    供入库与清单声明使用。
    """
    start_exact = frame_to_ms_exact(start_frame, fps)
    end_exact = frame_to_ms_exact(end_frame, fps)
    if end_exact <= start_exact:
        raise ValueError(
            f"帧区间非法: start_frame={start_frame} end_frame={end_frame} fps={fps}"
        )
    return {
        "fps": str(fps) if not isinstance(fps, Fraction) else (
            f"{fps.numerator}/{fps.denominator}" if fps.denominator != 1 else str(fps.numerator)
        ),
        "start_frame": start_frame,
        "end_frame": end_frame,
        "start_ms_exact": fraction_to_ms_string(start_exact),
        "end_ms_exact": fraction_to_ms_string(end_exact),
        "pub_start_ms": round_ms(start_exact, rounding),
        "pub_end_ms": round_ms(end_exact, rounding),
        "rounding": Rounding(rounding).value if not isinstance(rounding, Rounding) else rounding.value,
    }
