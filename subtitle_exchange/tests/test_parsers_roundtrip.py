"""两种公开格式解析器与确定性往返测试（样例文件含 CRLF 与特殊换行）。"""
import os
import unittest

from subtitle_exchange.parsers.srt import parse_srt
from subtitle_exchange.parsers.vtt import parse_vtt
from subtitle_exchange.parsers.exchange import parse_exchange
from subtitle_exchange.writers import render_srt, render_vtt

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SAMPLES = os.path.join(ROOT, "samples")


class TestParsersRoundtrip(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 确保样例已生成
        if not os.path.exists(os.path.join(SAMPLES, "hall_b_web.vtt")):
            import subprocess
            import sys
            subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "make_samples.py")],
                           check=True, capture_output=True)

    def test_hall_b_vtt_crlf_bilingual_convention(self):
        raw = open(os.path.join(SAMPLES, "hall_b_web.vtt"), "rb").read()
        self.assertIn(b"\r\n", raw)  # CRLF 样例
        res = parse_vtt(raw)
        self.assertEqual(len(res.cues), 8)
        self.assertEqual(res.cues[0].cue_id, "seg-001")
        self.assertEqual(res.cues[0].speaker, "林秀兰（主持人）")
        self.assertEqual(res.cues[0].start_ms, 0)
        self.assertEqual(res.cues[0].end_ms, 2002)
        # 多行轨
        self.assertIn("社区医生周大夫，", res.cues[1].text)
        self.assertIn("讲讲春季养生。", res.cues[1].text)

    def test_special_vtt_line_breaks_and_trailing_spaces(self):
        res = parse_vtt(open(os.path.join(SAMPLES, "special_linebreaks.vtt"), "rb").read())
        self.assertEqual(len(res.cues), 3)
        self.assertEqual(res.cues[0].text, "特殊换行第一行\n特殊换行第二行")
        self.assertEqual(
            res.cues[2].text,
            "  行首保留两个空格\n行尾保留三个空格   \nMixed 中文 and English line",
        )

    def test_special_srt_multiline(self):
        res = parse_srt(open(os.path.join(SAMPLES, "special_linebreaks.srt"), "rb").read())
        self.assertEqual(len(res.cues), 3)
        self.assertEqual(res.cues[1].text,
                         "SRT 三行样例：\n第一行内容\n第二行内容\n第三行内容")
        # 序号连续
        self.assertEqual([c.index for c in res.cues], [1, 2, 3])

    def test_srt_vtt_render_is_byte_stable_across_repeat_cycles(self):
        for name, parser, renderer, title in [
            ("special_linebreaks.srt", parse_srt, render_srt, None),
            ("special_linebreaks.vtt", parse_vtt, render_vtt, None),
            ("hall_b_web.vtt", parse_vtt, render_vtt, "Hall B web editor export"),
        ]:
            original = open(os.path.join(SAMPLES, name), encoding="utf-8").read()
            # 输入是 CRLF 且带 cue id/标签；第一次规范化写出后必须自稳定
            first = parser(original)
            out1 = renderer(first.cues, title=title) if title else renderer(first.cues)
            second = parser(out1)
            out2 = renderer(second.cues, title=title) if title else renderer(second.cues)
            self.assertEqual(out1, out2, f"{name} 二次往返字节漂移")
            self.assertEqual([(c.start_ms, c.end_ms) for c in first.cues],
                             [(c.start_ms, c.end_ms) for c in second.cues],
                             f"{name} 时间漂移")
            # 我们自己的交付形态（LF、无标签）应当 parse->render 逐字节相等
            delivered_like = out1
            reparsed = parser(delivered_like)
            self.assertEqual(
                renderer(reparsed.cues, title=title) if title else renderer(reparsed.cues),
                delivered_like, f"{name} 交付形态不能逐字节往返",
            )

    def test_frame_exchange_document(self):
        doc = parse_exchange(open(os.path.join(SAMPLES, "hall_a_frame_exchange.json"), "rb").read())
        self.assertEqual(doc["kind"], "frame-exchange")
        self.assertEqual(doc["fps"], "24000/1001")
        self.assertEqual(len(doc["cues"]), 8)
        seg5 = next(c for c in doc["cues"] if c["segment_key"] == "seg-005")
        self.assertEqual(seg5["start_frame"], 240)
        self.assertEqual(seg5["end_frame"], 300)
        roles = {t["role"] for t in seg5["tracks"]}
        self.assertEqual(roles, {"source", "translation"})
        self.assertIsNotNone(seg5["overlap_reason"])

    def test_empty_translation_render_is_valid_header(self):
        vtt = render_vtt([])
        self.assertTrue(vtt.startswith("WEBVTT"))
        self.assertEqual(render_srt([]), "")


if __name__ == "__main__":
    unittest.main()
