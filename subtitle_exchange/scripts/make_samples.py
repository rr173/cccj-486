#!/usr/bin/env python3
"""生成验收样例（幂等，可反复运行）。

产出：
- samples/hall_a_frame_exchange.json   有帧率（24000/1001）的富字段交换文件
                                        （双轨/说话人/多行/重叠原因/精确帧）
- samples/hall_b_web.vtt               带毫秒时刻的 WebVTT（CRLF、cue id=seg-*、
                                        <v> 说话人、--- 分隔原文/译文块、多行）
- samples/special_linebreaks.vtt/.srt  特殊换行样例（CRLF、多行、行尾空格）
- samples/special_expected.json        验收脚本使用的期望值
"""

from __future__ import annotations

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from subtitle_exchange.timecode import format_vtt_time, convert_frame_interval  # noqa: E402

SAMPLES = os.path.join(ROOT, "samples")
WORK_ID = "W-QS-01"
FPS = "24000/1001"
ROUNDING = "half_up"
TRANSLATOR = "tr-chen"

# 同一张 cue 表驱动两种格式，保证 Hall A 帧换算后的发布毫秒与 Hall B VTT 完全一致
CUES = [
    {
        "key": "seg-001", "seq": 1, "sf": 0, "ef": 48,
        "speaker_id": "host-lin", "speaker": "林秀兰（主持人）",
        "source": ["各位邻居，晚上好！"],
        "translation": ["Good evening, everyone!"],
        "overlap_reason": None,
    },
    {
        "key": "seg-002", "seq": 2, "sf": 48, "ef": 120,
        "speaker_id": "host-lin", "speaker": "林秀兰（主持人）",
        "source": ["今天我们请来", "社区医生周大夫，", "讲讲春季养生。"],
        "translation": ["Today Dr. Zhou from the community clinic",
                        "will talk about spring health."],
        "overlap_reason": None,
    },
    {
        "key": "seg-003", "seq": 3, "sf": 120, "ef": 192,
        "speaker_id": "doctor-zhou", "speaker": "周明（社区医生）",
        "source": ["春季养肝，", "要早睡早起，多喝水。"],
        "translation": ["In spring, nourish the liver:",
                        "sleep early, rise early, drink more water."],
        "overlap_reason": None,
    },
    {
        "key": "seg-004", "seq": 4, "sf": 192, "ef": 264,
        "speaker_id": "doctor-zhou", "speaker": "周明（社区医生）",
        "source": ["这里有三个简单的动作。"],
        "translation": ["Here are three simple exercises."],
        "overlap_reason": "重叠：主讲示范与画面动作说明同时进行（与 seg-005 时间相交）",
    },
    {
        "key": "seg-005", "seq": 5, "sf": 240, "ef": 300,
        "speaker_id": "audience-wu", "speaker": "小吴（听众）",
        "source": ["周大夫，", "这个动作我能做吗？"],
        "translation": ["Doctor Zhou,", "can I do this exercise?"],
        "overlap_reason": "重叠：听众插话提问，与 seg-004 主讲时段部分重叠",
    },
    {
        "key": "seg-006", "seq": 6, "sf": 300, "ef": 360,
        "speaker_id": "doctor-zhou", "speaker": "周明（社区医生）",
        "source": ["当然可以，", "慢一点就好。"],
        "translation": ["Of course.", "Just take it slow."],
        "overlap_reason": None,
    },
    {
        # 冲突共用片段：Hall A / Hall B 底稿文本相同，随后两站分别修改
        "key": "seg-007", "seq": 7, "sf": 360, "ef": 456,
        "speaker_id": "host-lin", "speaker": "林秀兰（主持人）",
        "source": ["谢谢各位邻居的到来。"],
        "translation": ["Thank you all for coming, neighbors."],
        "overlap_reason": None,
    },
    {
        "key": "seg-008", "seq": 8, "sf": 456, "ef": 528,
        "speaker_id": "host-lin", "speaker": "林秀兰（主持人）",
        "source": ["下周六同一时间，", "我们再见。"],
        "translation": ["See you again", "same time next Saturday."],
        "overlap_reason": None,
    },
]


def build_frame_document() -> dict:
    doc_cues = []
    timing_map = {}
    for c in CUES:
        t = convert_frame_interval(c["sf"], c["ef"], FPS, ROUNDING)
        timing_map[c["key"]] = t
        doc_cues.append({
            "segment_key": c["key"],
            "seq": c["seq"],
            "start_frame": c["sf"],
            "end_frame": c["ef"],
            "overlap_reason": c["overlap_reason"],
            "speaker": {"id": c["speaker_id"], "name": c["speaker"]},
            "tracks": [
                {
                    "role": "source", "lang": "zh",
                    "text": "\n".join(c["source"]), "lines": c["source"],
                },
                {
                    "role": "translation", "lang": "en",
                    "translator_id": TRANSLATOR,
                    "text": "\n".join(c["translation"]), "lines": c["translation"],
                },
            ],
        })
    return {
        "schema": "subtitle-exchange/1",
        "kind": "frame-exchange",
        "format": "frame-rate-subtitle-exchange",
        "work_id": WORK_ID,
        "title": "青石社区会堂 · 春季邻里讲座",
        "source_lang": "zh",
        "translation_lang": "en",
        "fps": FPS,
        "rounding": ROUNDING,
        "exported_by": "hall-a-offline-editor",
        "export_note": "站点 A 离线编辑工具导出；帧时间按精确有理数换算，毫秒按 half_up 声明舍入",
        "cues": doc_cues,
    }, timing_map


def build_hall_b_vtt(timing_map: dict) -> str:
    lines = [
        "WEBVTT - Hall B web editor export",
        "NOTE 导入约定：每个 cue 内单独一行 --- 分隔原文块与译文块；原文/译文块内部可含多行。",
        "NOTE 本文件使用 CRLF 行尾；时间为毫秒整数（由同一帧表按 half_up 换算）。",
        "",
    ]
    for c in CUES:
        t = timing_map[c["key"]]
        lines.append(c["key"])
        lines.append(f"{format_vtt_time(t['pub_start_ms'])} --> {format_vtt_time(t['pub_end_ms'])}")
        src_block = "\n".join(c["source"])
        # 用 <v> 包裹原文块以携带说话人（生产解析器提取后输出纯文本）
        lines.append(f"<v {c['speaker']}>{src_block}</v>")
        lines.append("---")
        lines.extend(c["translation"])
        lines.append("")  # 块间空行
    return "\n".join(lines)


SPECIAL_VTT_LINES = [
    "WEBVTT - special line breaks",
    "",
    "NOTE 特殊换行样例：CRLF、块内多行、行首/行尾空白。",
    "",
    "sb-vtt-1",
    "00:00:00.500 --> 00:00:02.500",
    "特殊换行第一行",
    "特殊换行第二行",
    "",
    "sb-vtt-2",
    "00:00:03.000 --> 00:00:06.000",
    "三行换行样例：",
    "春风吹过青石巷，",
    "邻里围坐话家常。",
    "",
    "sb-vtt-3",
    "00:00:06.500 --> 00:00:09.500",
    "  行首保留两个空格",
    "行尾保留三个空格   ",  # 显式行尾空白，验收逐字节核对
    "Mixed 中文 and English line",
    "",
]

SPECIAL_SRT_LINES = [
    "1",
    "00:00:01,000 --> 00:00:03,000",
    "SRT 特殊换行第一行",
    "SRT 特殊换行第二行",
    "",
    "2",
    "00:00:04,000 --> 00:00:07,500",
    "SRT 三行样例：",
    "第一行内容",
    "第二行内容",
    "第三行内容",
    "",
    "3",
    "00:00:08,000 --> 00:00:10,500",
    "SRT 与 WebVTT 都应逐行保留换行",
    "Special break check OK",
    "",
]


def write_crlf(path: str, text: str) -> None:
    # 先统一为 LF，再整体转 CRLF，确保行尾一致
    lf = text.replace("\r\n", "\n").replace("\r", "\n")
    with open(path, "wb") as f:
        f.write(lf.replace("\n", "\r\n").encode("utf-8"))


def main() -> int:
    os.makedirs(SAMPLES, exist_ok=True)
    doc, timing_map = build_frame_document()
    frame_path = os.path.join(SAMPLES, "hall_a_frame_exchange.json")
    with open(frame_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
        f.write("\n")

    vtt_path = os.path.join(SAMPLES, "hall_b_web.vtt")
    write_crlf(vtt_path, build_hall_b_vtt(timing_map))

    svtt_path = os.path.join(SAMPLES, "special_linebreaks.vtt")
    write_crlf(svtt_path, "\n".join(SPECIAL_VTT_LINES))

    ssrt_path = os.path.join(SAMPLES, "special_linebreaks.srt")
    write_crlf(ssrt_path, "\n".join(SPECIAL_SRT_LINES))

    expected = {
        "work_id": WORK_ID,
        "fps": FPS,
        "rounding": ROUNDING,
        "timing": {k: {kk: v[kk] for kk in ("start_ms_exact", "end_ms_exact",
                                            "pub_start_ms", "pub_end_ms",
                                            "start_frame", "end_frame")}
                   for k, v in timing_map.items()},
        "seg005_end_rounds_half_up": {
            "exact_end_ms": timing_map["seg-005"]["end_ms_exact"],
            "pub_end_ms": timing_map["seg-005"]["pub_end_ms"],
        },
        "special_vtt": {
            "work_id": "W-SPECIAL-VTT",
            "keys": ["sb-vtt-1", "sb-vtt-2", "sb-vtt-3"],
            "texts": [
                "特殊换行第一行\n特殊换行第二行",
                "三行换行样例：\n春风吹过青石巷，\n邻里围坐话家常。",
                "  行首保留两个空格\n行尾保留三个空格   \nMixed 中文 and English line",
            ],
        },
        "special_srt": {
            "work_id": "W-SPECIAL-SRT",
            "texts": [
                "SRT 特殊换行第一行\nSRT 特殊换行第二行",
                "SRT 三行样例：\n第一行内容\n第二行内容\n第三行内容",
                "SRT 与 WebVTT 都应逐行保留换行\nSpecial break check OK",
            ],
        },
        "conflict": {
            "segment_key": "seg-007",
            "site_a_revision": "hall-a:seg-007:source:edit-a",
            "site_a_text": "感谢各位邻居今晚的到来！",
            "site_b_revision": "hall-b:seg-007:source:edit-b",
            "site_b_text": "谢谢大家今晚来参加讲座。",
            "chosen": "hall-b:seg-007:source:edit-b",
        },
        "grants": {
            "g1": {"auth_id": "AUTH-CHEN-BROAD-1", "priority": 10, "version": 1,
                   "scope_type": "time_range", "scope_ref": {"start_ms": 0, "end_ms": 12000}},
            "g2": {"auth_id": "AUTH-CHEN-SUPP-2", "priority": 100, "version": 2,
                   "scope_type": "time_range", "scope_ref": {"start_ms": 10000, "end_ms": 22022}},
        },
        "revocations": {
            "r1": {"revocation_id": "REV-G1-GRANT", "scope_type": "grant",
                   "auth_id": "AUTH-CHEN-BROAD-1"},
            "r2": {"revocation_id": "REV-CHEN-WORK", "scope_type": "work"},
        },
        "visible_after_revoke_g1": ["seg-004", "seg-005", "seg-006", "seg-007", "seg-008"],
        "visible_after_full_revoke": [],
        "hidden_phrase_after_r1": "Good evening, everyone!",
        "all_english_phrases": [c["translation"][0] for c in CUES],
    }
    with open(os.path.join(SAMPLES, "special_expected.json"), "w", encoding="utf-8", newline="\n") as f:
        json.dump(expected, f, ensure_ascii=False, indent=2)
        f.write("\n")

    print("samples generated:")
    for p in (frame_path, vtt_path, svtt_path, ssrt_path):
        print(" -", os.path.relpath(p, ROOT), os.path.getsize(p), "bytes")
    print("seg-005 end exact =", timing_map["seg-005"]["end_ms_exact"],
          "-> pub", timing_map["seg-005"]["pub_end_ms"], "(half_up)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
