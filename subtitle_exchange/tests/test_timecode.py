"""时间换算精确有理数与舍入策略测试。"""
import unittest
from fractions import Fraction

from subtitle_exchange.timecode import (
    Rounding, convert_frame_interval, format_srt_time, format_vtt_time,
    frame_to_ms_exact, parse_timecode, parse_fps, round_ms,
)


class TestTimecode(unittest.TestCase):
    def test_fps_rational_exact(self):
        self.assertEqual(parse_fps("24000/1001"), Fraction(24000, 1001))
        self.assertEqual(parse_fps("25"), Fraction(25, 1))
        self.assertEqual(parse_fps("23.976"), Fraction(23976, 1000))

    def test_frame_conversion_exact(self):
        # 24 帧 @24000/1001 => 恰好 1001ms
        self.assertEqual(frame_to_ms_exact(24, "24000/1001"), Fraction(1001, 1))
        # 1 帧 => 1001/24 ≈ 41.7083
        self.assertEqual(frame_to_ms_exact(1, "24000/1001"), Fraction(1001, 24))
        # 25 帧 @25fps => 1000ms
        self.assertEqual(frame_to_ms_exact(25, "25"), Fraction(1000, 1))

    def test_rounding_policies(self):
        x = Fraction(25025, 2)  # 12512.5
        self.assertEqual(round_ms(x, Rounding.HALF_UP), 12513)
        self.assertEqual(round_ms(x, Rounding.HALF_EVEN), 12512)  # 偶数
        self.assertEqual(round_ms(x, Rounding.FLOOR), 12512)
        self.assertEqual(round_ms(x, Rounding.CEIL), 12513)
        self.assertEqual(round_ms(Fraction(1001, 24), "half_up"), 42)

    def test_timecode_format_parse_roundtrip(self):
        for ms in (0, 1, 999, 1000, 3661005, 22022):
            srt = format_srt_time(ms)
            vtt = format_vtt_time(ms)
            self.assertEqual(parse_timecode(srt), ms)
            self.assertEqual(parse_timecode(vtt), ms)
            self.assertIn(",", srt)
            self.assertIn(".", vtt)
        self.assertEqual(format_srt_time(3661005), "01:01:01,005")
        self.assertEqual(format_vtt_time(3661005), "01:01:01.005")

    def test_convert_interval_record(self):
        rec = convert_frame_interval(240, 300, "24000/1001", "half_up")
        self.assertEqual(rec["start_ms_exact"], "10010")
        self.assertEqual(rec["end_ms_exact"], "25025/2")
        self.assertEqual(rec["pub_end_ms"], 12513)
        self.assertEqual(rec["rounding"], "half_up")

    def test_bad_fps(self):
        with self.assertRaises(ValueError):
            parse_fps("0")


if __name__ == "__main__":
    unittest.main()
