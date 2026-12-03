"""运行：python -m unittest discover -s tests -v"""

from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from svgpathtools import parse_path

from codes.svg_to_gcode_multi import create_gcode
from codes import svg_to_gcode_multi as converter


ROOT = Path(__file__).resolve().parents[1]


class SvgToGcodeMultiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.source = Path(self.temp.name) / "input.svg"
        self.output = Path(self.temp.name) / "output.gcode"

    def convert(self, content, **kwargs):
        self.source.write_text(content, encoding="utf-8")
        # 原有解析测试单独验证几何；去重与补水在下面各自检查。
        options = dict(dedup_distance=0, refill_enabled=False)
        options.update(kwargs)
        result = create_gcode(self.source, self.output, **options)
        return result, self.output.read_text(encoding="utf-8").splitlines()

    @staticmethod
    def xy(line):
        return complex(float(re.search(r"X([-\d.]+)", line)[1]),
                       float(re.search(r"Y([-\d.]+)", line)[1]))

    def test_all_repository_svgs_and_safe_travels(self):
        expected = {"for_test.svg": 1, "for_test_11.svg": 4,
                    "for_test_flower.svg": 14, "test_1.svg": 5,
                    "test_2.svg": 1, "test_20260727.svg": 5}
        for name, count in expected.items():
            with self.subTest(name=name):
                result = create_gcode(ROOT / "resources" / name, self.output,
                                      dedup_distance=0, refill_enabled=False)
                self.assertEqual(result["strokes"], count)
                pen_z = None
                travels = 0
                for line in self.output.read_text().splitlines():
                    if line.startswith("G0 X"):
                        self.assertEqual(pen_z, converter.SAFE_Z)
                        travels += 1
                    if line.startswith(("G0", "G1")) and "Z" in line:
                        pen_z = float(re.search(r"Z([-\d.]+)", line)[1])
                    if line.startswith(("G0 X", "G1 X")):
                        point = self.xy(line)
                        self.assertTrue(36 <= point.real <= 130)
                        self.assertTrue(46 <= point.imag <= 139)
                self.assertEqual(travels, count)
                self.assertEqual(pen_z, converter.SAFE_Z)

    def test_fill_hole_and_white_background(self):
        svg = '''<svg viewBox="0 0 100 100">
          <rect width="100" height="100" fill="white"/>
          <path fill="black" fill-rule="evenodd"
                d="M10 10H90V90H10Z M30 30H70V70H30Z"/>
        </svg>'''
        result, lines = self.convert(svg)
        self.assertEqual(result["strokes"], 2)
        self.assertEqual(result["segments"], 8)
        self.assertEqual(sum(line.startswith("G1 Z") for line in lines), 2)
        result, _ = self.convert(svg, include_white=True)
        self.assertEqual(result["strokes"], 3)

    def test_relative_moveto_and_coincident_moveto_remain_separate(self):
        result, lines = self.convert('''<svg viewBox="0 0 100 100" fill="none">
          <path stroke="black" d="M10 10l10 0 m20 0l10 0 M50 10l10 0"/>
        </svg>''')
        self.assertEqual(result["strokes"], 3)
        self.assertEqual(result["segments"], 3)
        starts = [self.xy(line) for line in lines if line.startswith("G0 X")]
        self.assertAlmostEqual(starts[1].real - starts[0].real, 30 * 0.93)
        self.assertAlmostEqual(starts[2].real - starts[1].real, 10 * 0.93)

    def test_inline_style_inheritance_transforms_and_hidden_elements(self):
        result, lines = self.convert('''<svg viewBox="0 0 100 100">
          <g transform="translate(10 20)" style="fill:none;stroke:black">
            <path transform="scale(2)" d="M0 0L10 10"/>
            <g style="display:none"><path d="M0 0L100 100"/></g>
            <path style="stroke-opacity:0" d="M0 0L100 100"/>
          </g>
        </svg>''')
        self.assertEqual(result["strokes"], 1)
        start = self.xy(next(line for line in lines if line.startswith("G0 X")))
        end = self.xy(next(line for line in lines if line.startswith("G1 X")))
        self.assertAlmostEqual(start.real, 45.8)
        self.assertAlmostEqual(start.imag, 120.4)
        self.assertAlmostEqual(end.real - start.real, 18.6)
        self.assertAlmostEqual(end.imag - start.imag, -18.6)

    def test_nonzero_viewbox_origin_and_aspect_ratio(self):
        _, lines = self.convert('''<svg viewBox="10 20 200 100" fill="none">
          <path stroke="black" d="M10 20L210 120"/>
        </svg>''')
        start = self.xy(next(line for line in lines if line.startswith("G0 X")))
        end = self.xy(next(line for line in lines if line.startswith("G1 X")))
        self.assertEqual(start, complex(36, 116))
        self.assertEqual(end, complex(130, 69))

    def test_s_curve_accuracy(self):
        data = "M0 50C0 0 100 100 100 50"
        _, lines = self.convert(f'<svg viewBox="0 0 100 100" fill="none"><path stroke="black" d="{data}"/></svg>')
        points = [self.xy(line) for line in lines if line.startswith(("G0 X", "G1 X"))]
        curve = parse_path(data)[0]
        self.assertGreater(len(points), 100)
        for index in range(201):
            point = curve.point(index / 200)
            target = complex(36.5 + point.real * 0.93, 139 - point.imag * 0.93)
            distances = []
            for a, b in zip(points, points[1:]):
                delta = b - a
                fraction = max(0, min(1, ((target - a) / delta).real)) if delta else 0
                distances.append(abs(target - a - fraction * delta))
            self.assertLess(min(distances), 0.021)

    def test_arc_and_basic_shapes(self):
        result, _ = self.convert('''<svg viewBox="0 0 100 100" fill="none" stroke="black">
          <circle cx="20" cy="20" r="10"/>
          <ellipse cx="50" cy="50" rx="20" ry="10"/>
          <rect x="5" y="70" width="20" height="20" rx="2"/>
          <polyline points="60,70 65,80 70,70"/>
          <polygon points="80,70 85,80 90,70"/>
        </svg>''')
        self.assertEqual(result["strokes"], 5)

    def test_real_clipping_is_rejected_without_overwriting_output(self):
        self.output.write_text("previous result", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "需要实际裁切"):
            self.convert('''<svg viewBox="0 0 100 100">
              <defs><clipPath id="clip"><rect width="10" height="10"/></clipPath></defs>
              <path clip-path="url(#clip)" fill="none" stroke="black" d="M0 0L50 50"/>
            </svg>''')
        self.assertEqual(self.output.read_text(), "previous result")

    def test_no_viewbox_horizontal_line(self):
        result, _ = self.convert('<svg><line x1="-10" y1="2" x2="10" y2="2" stroke="black"/></svg>')
        self.assertEqual(result["strokes"], 1)

    def test_empty_drawing_and_invalid_parameters(self):
        with self.assertRaisesRegex(ValueError, "没有找到"):
            self.convert('<svg viewBox="0 0 10 10"><rect width="10" height="10" fill="white"/></svg>')
        with self.assertRaisesRegex(ValueError, "高度必须满足"):
            self.convert('<svg/>', pen_up_z=-1)
        with self.assertRaisesRegex(ValueError, "超出绘图范围"):
            self.convert('<svg viewBox="0 0 10 10"><path d="M0 0L20 20"/></svg>')

    def test_duplicate_reverse_and_partially_overlapping_lines(self):
        result, lines = self.convert('''<svg viewBox="0 0 100 100" fill="none" stroke="black">
          <path d="M10 10L50 10 M50 10L10 10 M30 10L70 10"/>
        </svg>''', dedup_distance=0.4)
        self.assertEqual(result["strokes"], 2)
        self.assertAlmostEqual(result["drawing_length"], 60 * 0.93, places=3)
        self.assertAlmostEqual(result["removed_length"], 60 * 0.93, places=3)
        # 后半段仍从已画线的末端继续，而不是越过缺口落笔。
        starts = [self.xy(line) for line in lines if line.startswith("G0 X")]
        self.assertAlmostEqual(starts[1].real, 36.5 + 50 * 0.93, places=3)

    def test_near_parallel_duplicates_crossings_and_separate_details(self):
        result, lines = self.convert('''<svg viewBox="0 0 100 100" fill="none" stroke="black">
          <path d="M10 50L90 50 M10 50.3L90 50.3 M10 52L90 52 M50 10L50 90"/>
          <path d="M5 5L5.1 5"/>
        </svg>''', dedup_distance=0.4)
        self.assertEqual(result["strokes"], 4)
        self.assertAlmostEqual(result["removed_length"], 80 * 0.93, places=3)
        starts = [self.xy(line) for line in lines if line.startswith("G0 X")]
        self.assertIn(complex(83, 129.7), starts)  # 垂直交叉线完整保留

    def test_flower_reduces_outline_distance_without_losing_separate_features(self):
        result = create_gcode(ROOT / "resources/for_test_flower.svg", self.output)
        self.assertGreater(result["removed_length"], 200)
        self.assertTrue(250 < result["drawing_length"] < 320)
        self.assertLess(result["strokes"], 30)  # 没有大量细碎的重复抬落笔
        self.assertEqual(result["refills"], 1)
        lines = self.output.read_text().splitlines()
        # 去重后的每个间断都先抬笔，再空移，不产生额外的绘图连线。
        for index, line in enumerate(lines):
            if line.startswith("G0 X"):
                self.assertEqual(lines[index - 1], f"G0 Z{converter.SAFE_Z:.3f} F1500")

    def test_refill_at_halfway_restores_z_and_draw_speed(self):
        result, lines = self.convert('''<svg viewBox="0 0 100 100" fill="none">
          <path stroke="black" d="M0 50L100 50"/>
        </svg>''', refill_enabled=True, pen_down_z=1.5)
        self.assertEqual(result["refills"], 1)
        index = lines.index("G4 P1000")
        self.assertEqual(lines[index - 1], "G1 Z-0.500 F300")
        self.assertEqual(lines[index + 1], "G1 Z1.500 F300")
        self.assertEqual(self.xy(lines[index - 3]), complex(83, 92.5))
        self.assertEqual(lines[index + 2], "G1 X129.500 Y92.500 Z1.500 F500")
        self.assertEqual(sum(line.startswith("G4") for line in lines), 1)

    def test_refill_uses_drawing_distance_excludes_travel_and_can_be_disabled(self):
        svg = '''<svg viewBox="0 0 100 100" fill="none" stroke="black">
          <path d="M0 0L10 0 M80 100L100 100"/>
        </svg>'''
        result, lines = self.convert(svg, refill_enabled=True)
        index = lines.index("G4 P1000")
        self.assertEqual(self.xy(lines[index - 3]), complex(115.55, 46))
        self.assertEqual(result["refills"], 1)
        result, lines = self.convert(svg, refill_enabled=False)
        self.assertEqual(result["refills"], 0)
        self.assertFalse(any(line.startswith("G4") for line in lines))

    def test_top_level_configuration_is_read_at_call_time(self):
        self.source.write_text('<svg viewBox="0 0 10 10"><path d="M0 0L10 10" stroke="black" fill="none"/></svg>')
        with patch.multiple(converter, X_MIN=1, X_MAX=11, Y_MIN=2, Y_MAX=12,
                            SAFE_Z=8, PEN_DOWN_Z=1, PEN_UP_Z=4, REFILL_PRESS_DEPTH=1.5,
                            REFILL_DWELL_MS=1500):
            result = create_gcode(self.source, self.output)
        lines = self.output.read_text().splitlines()
        self.assertIn("G0 Z8.000 F1500", lines)
        self.assertIn("G0 Z4.000 F1000", lines)
        self.assertIn("G1 Z-0.500 F300", lines)
        self.assertIn("G4 P1500", lines)
        self.assertEqual(result["refills"], 1)
        for line in lines:
            if line.startswith(("G0 X", "G1 X")):
                point = self.xy(line)
                self.assertTrue(1 <= point.real <= 11 and 2 <= point.imag <= 12)


if __name__ == "__main__":
    unittest.main()
