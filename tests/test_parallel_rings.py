"""验证并联支路拓扑、采样步长与 G-code 抬笔顺序。"""

from contextlib import redirect_stdout
import io
import math
from pathlib import Path
import re
import tempfile
import unittest
import xml.etree.ElementTree as ET

from codes.for_area_circle import parallel_rings_2 as rings


def intersects(a, b, c, d):
    def cross(p, q, r):
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    def on_segment(p, q, r):
        return (abs(cross(p, q, r)) < 1e-8 and
                min(p[0], q[0]) - 1e-8 <= r[0] <= max(p[0], q[0]) + 1e-8 and
                min(p[1], q[1]) - 1e-8 <= r[1] <= max(p[1], q[1]) + 1e-8)

    if any((on_segment(a, b, c), on_segment(a, b, d),
            on_segment(c, d, a), on_segment(c, d, b))):
        return True
    return cross(a, b, c) * cross(a, b, d) < 0 and cross(c, d, a) * cross(c, d, b) < 0


class ParallelRingsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.output = Path(self.temp.name) / "heater.gcode"

    def generate(self, **options):
        with redirect_stdout(io.StringIO()):
            return rings.generate_parallel_rings_gcode(output_path=self.output, **options)

    def test_parallel_branches_and_center_lead_have_no_extra_junctions(self):
        paths = self.generate()
        left, right, bottom_lead = paths[1:4]
        self.assertEqual(left[0], (87.0, 136.0))
        self.assertEqual(left[-1], (87.0, 60.0))
        self.assertEqual(right[0], left[0])
        self.assertEqual(right[-1], left[-1])
        self.assertEqual(bottom_lead[0], left[-1])
        # 不同支路/引线之间，除指定端点外不允许任何交点（短接）。
        for first, second, allowed in (
            (left, right, [left[0], left[-1]]),
            (left, bottom_lead, [left[-1]]),
            (right, bottom_lead, [left[-1]]),
        ):
            for a, b in zip(first, first[1:]):
                for c, d in zip(second, second[1:]):
                    shared_join = any(p in (a, b) and p in (c, d) for p in allowed)
                    if not shared_join:
                        self.assertFalse(intersects(a, b, c, d), (a, b, c, d))

    def test_sampling_bounds_hollow_center_and_equal_branch_lengths(self):
        paths = self.generate()
        lengths = []
        for path in paths:
            lengths.append(sum(math.dist(a, b) for a, b in zip(path, path[1:])))
            for a, b in zip(path, path[1:]):
                self.assertLessEqual(math.dist(a, b), 1.0 + 1e-9)
        for path in paths[1:3]:
            for x, y in path:
                self.assertTrue(rings.x_min <= x <= rings.x_max)
                self.assertTrue(rings.y_min <= y <= rings.y_max)
        self.assertAlmostEqual(lengths[1], lengths[2])
        self.assertAlmostEqual(lengths[0] + lengths[3], 46.0)
        for path in paths[1:3]:
            for a, b in zip(path, path[1:]):
                midpoint = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
                self.assertGreaterEqual(math.dist(midpoint, (87, 90)), 29.99)

    def test_gcode_travels_at_safe_height_and_preview_is_valid_svg(self):
        preview = Path(self.temp.name) / "preview.svg"
        self.generate(load_mesh=True, pen_down_z=1.0, preview_path=preview)
        lines = self.output.read_text(encoding="utf-8").splitlines()
        self.assertIn("BED_MESH_PROFILE LOAD=default ; 载入曲面网格补偿", lines)
        self.assertEqual(sum(line.startswith("G1 Z1.000 ") for line in lines), 2)
        z = None
        travels = 0
        for line in lines:
            if line.startswith(("G0", "G1")) and "Z" in line:
                z = float(re.search(r"Z([-\d.]+)", line)[1])
            if line.startswith("G0 X"):
                self.assertEqual(z, rings.safe_z)
                travels += 1
        self.assertEqual(travels, 3)  # 初始定位 + 两支路间空移 + 停机位
        self.assertEqual(lines[-1], "M2")
        root = ET.parse(preview).getroot()
        self.assertEqual(len(root.findall(".//{http://www.w3.org/2000/svg}polyline")), 4)
        self.assertNotIn("pad", self.output.read_text(encoding="utf-8").lower())

    def test_enlarged_default_covers_bowl_and_keeps_edge_margin(self):
        paths = self.generate()
        points = [point for path in paths[1:3] for point in path]
        # 外圆直径约 92 mm；主体左右各留约 4 mm，引线可超出绘图区。
        xs, ys = zip(*points)
        self.assertAlmostEqual(min(xs) - rings.x_min, 4.0, delta=0.01)
        self.assertAlmostEqual(rings.x_max - max(xs), 4.0, delta=0.01)
        self.assertGreaterEqual(min(ys), rings.y_min)
        self.assertLessEqual(max(ys), rings.y_max)
        for point in points:
            self.assertLessEqual(math.dist(point, (87, 90)), 46.0 + 1e-9)
        self.assertEqual(paths[0][0], (87.0, 151.0))
        self.assertEqual(paths[3][-1], (87.0, 29.0))
        # 在水平中线上测量各圆弧的位置：中心留白半径 30 mm，层间距仍为 4 mm。
        radii = []
        for a, b in zip(paths[1], paths[1][1:]):
            if a[1] <= 90 < b[1] or b[1] <= 90 < a[1]:
                t = (90 - a[1]) / (b[1] - a[1])
                radii.append(87 - (a[0] + t * (b[0] - a[0])))
        self.assertEqual(len(radii), 5)
        for actual, expected in zip(sorted(radii), (30, 34, 38, 42, 46)):
            self.assertAlmostEqual(actual, expected, delta=0.01)

    def test_leads_can_extend_but_body_outside_bounds_is_rejected(self):
        for rotation in (0, 90):
            with self.subTest(rotation=rotation):
                paths = self.generate(lead_length=25, rotation_deg=rotation)
                for path in paths[1:3]:
                    for x, y in path:
                        self.assertTrue(rings.x_min <= x <= rings.x_max)
                        self.assertTrue(rings.y_min <= y <= rings.y_max)
                x, y = paths[0][0]
                self.assertFalse(rings.x_min <= x <= rings.x_max and
                                 rings.y_min <= y <= rings.y_max)
        self.output.write_text("previous result", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "圆环主体超出绘图范围"):
            self.generate(inner_radius=31)
        self.assertEqual(self.output.read_text(encoding="utf-8"), "previous result")

    def test_connected_paths_keep_pen_down_and_terminals_are_lines(self):
        for rotation in (0, 90, 17.5):
            with self.subTest(rotation=rotation):
                paths = self.generate(rotation_deg=rotation)
                self.assertEqual(len(paths), 4)
                self.assertEqual(paths[0][-1], paths[1][0])
                self.assertEqual(paths[2][-1], paths[3][0])
                # 两端仅为直线引线，没有矩形填充路径。
                for path in (paths[0], paths[3]):
                    for point in path:
                        self.assertAlmostEqual(math.dist(path[0], point) +
                                               math.dist(point, path[-1]),
                                               math.dist(path[0], path[-1]))
                lines = self.output.read_text(encoding="utf-8").splitlines()
                for label in ("Left branch", "Bottom lead"):
                    start = lines.index(f"; --- {label} ---") + 1
                    end = next((i for i in range(start, len(lines))
                                if lines[i].startswith(("; ---", "G0"))), len(lines))
                    self.assertGreater(end, start)
                    self.assertTrue(all(line.startswith("G1 X") for line in lines[start:end]))
                    if label == "Left branch":
                        self.assertTrue(lines[end].startswith("; --- Right branch"))

    def test_zero_length_leads_do_not_trigger_pen_moves(self):
        self.generate(rings=1, lead_length=0)
        lines = self.output.read_text(encoding="utf-8").splitlines()
        self.assertEqual(sum(line.startswith("G1 Z") for line in lines), 2)
        top = lines.index("; --- Top lead ---")
        self.assertEqual(lines[top + 1], "; --- Left branch ---")
        bottom = lines.index("; --- Bottom lead ---")
        self.assertFalse(any(line.startswith("G1") for line in lines[bottom + 1:]))

    def test_parameter_variants_and_invalid_input_preserves_file(self):
        for count in (1, 3, 5):
            with self.subTest(rings=count):
                paths = self.generate(rings=count, rotation_deg=90, step_length=0.4)
                self.assertEqual(paths[1][0], paths[2][0])
                self.assertEqual(paths[1][-1], paths[2][-1])
        self.output.write_text("previous result", encoding="utf-8")
        for options in (
            {"rings": 4}, {"rings": True}, {"top_gap": 60},
            {"bottom_gap": 61}, {"step_length": 0}, {"spacing_d": -1},
            {"draw_speed": float("nan")}, {"pen_down_z": 5},
            {"lead_length": -1}, {"inner_radius": 40}, {"center_x": 200},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.generate(**options)
            self.assertEqual(self.output.read_text(encoding="utf-8"), "previous result")


if __name__ == "__main__":
    unittest.main()
