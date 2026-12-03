"""将 SVG 的描边或填充轮廓转换为多笔绘图 G-code。

依赖：pip install svgpathtools（与原脚本相同）。在仓库根目录运行：
    python codes/svg_to_gcode_multi.py resources/for_test_flower.svg
    python codes/svg_to_gcode_multi.py resources/test_1.svg output.gcode

默认保持 viewBox 的长宽比，居中放入 X=36..130、Y=46..139 mm。
每个 M/m 子路径单独抬笔，填充图形描轮廓，并按可调距离去除近邻重复走线。
默认在实际绘图距离的一半处下压 2 mm，等待 1 秒，恢复高度后继续。
默认忽略纯白填充；--include-white 可保留。stroke-width 不改变实际笔宽。
支持基本几何、嵌套 g、transform、属性及内联 style；不支持 CSS 样式表、
use、文字、位图、遮罩或实际裁切。完全包住图案的矩形 clipPath 可直接通过。
"""

from __future__ import annotations

import argparse
import math
from pathlib import Path
import re
import xml.etree.ElementTree as ET

import numpy as np
from svgpathtools import Line, parse_path
from svgpathtools.document import CONVERSIONS
from svgpathtools.parser import parse_transform


# ==================== 手动调整参数（长度 mm，速度 mm/min） ====================
X_MIN, X_MAX = 36.0, 130.0       # 图案 X 边界
Y_MIN, Y_MAX = 46.0, 139.0       # 图案 Y 边界
PEN_DOWN_Z = 0.0                # 正常绘图高度
PEN_UP_Z = 3.0                  # 落笔前的准备高度
SAFE_Z = 10.0                   # 笔画之间空移及结束时的抬笔高度
TRAVEL_SPEED = 3000.0           # XY 空移速度
DRAW_SPEED = 500.0              # XY 绘图速度
SAFE_Z_SPEED = 1500.0           # 抬至安全高度的速度
PEN_UP_SPEED = 1000.0           # 移至准备高度的速度
PRESS_SPEED = 300.0             # 落笔、补水下压和恢复高度的速度

CURVE_TOLERANCE = 0.02          # 曲线离散误差
CURVE_MAX_STEP = 0.5            # 曲线离散最大步长
INCLUDE_WHITE = False           # 是否绘制白色填充轮廓
DEDUP_DISTANCE = 0.4            # 近邻平行笔迹的去重距离；0 关闭。太大会损失细节
DEDUP_ANGLE = 20.0              # 去重时允许的最大方向差（度），保留交叉线

REFILL_ENABLED = True           # 是否在绘图中补水一次
REFILL_FRACTION = 0.5           # 按实际绘图长度，在此比例处补水（0..1 之间）
REFILL_PRESS_DEPTH = 2.0         # 相对正常绘图高度额外下压距离
REFILL_DWELL_MS = 1000           # 下压后的等待时间（毫秒）
# ============================================================================


_NUMBER = r"[-+]?(?:\d*\.\d+|\d+\.?\d*)(?:[eE][-+]?\d+)?"
_WHITE = {"white", "#fff", "#ffffff", "rgb(255,255,255)", "rgb(100%,100%,100%)"}
_INHERITED = ("fill", "stroke", "fill-opacity", "stroke-opacity", "visibility", "stroke-width")


def _tag(element):
    return element.tag.rsplit("}", 1)[-1]


def _style(element, inherited):
    style = {key: inherited[key] for key in _INHERITED if key in inherited}
    style.update({key: value for key, value in element.attrib.items() if key != "style"})
    for declaration in element.get("style", "").split(";"):
        if ":" in declaration:
            key, value = declaration.split(":", 1)
            style[key.strip()] = value.strip()
    for key in _INHERITED:
        if style.get(key) == "inherit":
            style[key] = inherited.get(key, {"fill": "black", "stroke": "none"}.get(key, "1"))
    return style


def _number(value):
    """解析 SVG 无单位数值；几何属性的百分比/物理单位不能当成用户坐标。"""
    value = str(value).strip()
    if not re.fullmatch(_NUMBER, value):
        raise ValueError(f"不支持的 SVG 数值 {value!r}，请先将几何坐标转换为无单位数值。")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("SVG 含有非有限数值。")
    return result


def _opacity(value):
    value = str(value).strip()
    return _number(value[:-1]) / 100 if value.endswith("%") else _number(value)


def _subpaths(data):
    # continuous_subpaths() 仅按端点判断连续性；这里保留每一个显式 M/m，
    # 即使两次移动恰好同点，也必须作为不同笔画处理。
    current = 0j
    if data.strip() and not re.match(r"\s*[Mm]", data):
        raise ValueError("SVG path 必须以 M/m 开始。")
    for match in re.finditer(r"[Mm][^Mm]*", data):
        chunk = match.group()
        path = parse_path(chunk, current_pos=current)
        if path:
            current = path.end
            yield path
        else:
            coords = re.findall(_NUMBER, chunk)
            if len(coords) < 2:
                raise ValueError("SVG M/m 缺少坐标。")
            point = complex(float(coords[0]), float(coords[1]))
            current = current + point if chunk[0] == "m" else point


def _point(matrix, point):
    xy = matrix @ np.array([point.real, point.imag, 1.0])
    return complex(xy[0], xy[1])


def _bounds(path, matrix):
    x0, x1, y0, y1 = path.bbox()
    corners = [_point(matrix, complex(x, y)) for x in (x0, x1) for y in (y0, y1)]
    return (min(p.real for p in corners), max(p.real for p in corners),
            min(p.imag for p in corners), max(p.imag for p in corners))


def _clip_bounds(reference, elements, matrix):
    match = re.fullmatch(r"url\(\s*#([^\s)]+)\s*\)", reference)
    clip = elements.get(match[1]) if match else None
    if clip is None or _tag(clip) != "clipPath":
        raise ValueError(f"无法解析裁切路径：{reference}")
    children = list(clip)
    if (clip.get("clipPathUnits", "userSpaceOnUse") != "userSpaceOnUse"
            or len(children) != 1 or _tag(children[0]) != "rect"
            or children[0].get("rx") or children[0].get("ry")):
        raise ValueError("仅支持完全包住图案的普通矩形 clipPath；请先在 SVG 编辑器中应用裁切。")
    rect = children[0]
    clip_matrix = matrix @ parse_transform(clip.get("transform")) @ parse_transform(rect.get("transform"))
    if abs(clip_matrix[0, 1]) > 1e-12 or abs(clip_matrix[1, 0]) > 1e-12:
        raise ValueError("不支持旋转/倾斜的裁切矩形，请先应用裁切。")
    return _bounds(parse_path(CONVERSIONS["rect"](rect)), clip_matrix)


def _read_svg(svg_file_path, include_white):
    root = ET.parse(svg_file_path).getroot()
    if _tag(root) != "svg":
        raise ValueError("输入文件的根元素不是 svg。")
    elements = {e.get("id"): e for e in root.iter() if e.get("id")}
    if any(_tag(e) == "style" for e in root.iter()):
        raise ValueError("暂不支持 CSS 样式表，请先将样式转为元素属性或内联 style。")
    paths = []

    def visit(element, inherited, matrix, opacity, clips):
        tag = _tag(element)
        if tag in {"defs", "clipPath", "metadata", "title", "desc", "namedview"}:
            return
        style = _style(element, inherited)
        opacity *= _opacity(style.get("opacity", "1"))
        if style.get("display") == "none" or opacity <= 0:
            return
        matrix = matrix @ parse_transform(element.get("transform"))
        if not np.isfinite(matrix).all():
            raise ValueError("SVG transform 含有非有限数值。")
        for effect in ("mask", "filter"):
            if style.get(effect, "none") != "none":
                raise ValueError(f"暂不支持 {effect}，请先在 SVG 编辑器中展开效果。")
        clip = style.get("clip-path", "none")
        if clip != "none":
            clips = [*clips, _clip_bounds(clip, elements, matrix)]
        if tag in {"svg", "g", "a"}:
            if tag == "svg" and element is not root:
                raise ValueError("暂不支持嵌套 svg 视口，请先转为普通分组。")
            for child in element:
                visit(child, style, matrix, opacity, clips)
            return
        if style.get("visibility", "visible") in {"hidden", "collapse"}:
            return
        if tag not in CONVERSIONS:
            raise ValueError(f"暂不支持 <{tag}>，请先将其转换为路径。")
        stroke = style.get("stroke", "none").lower().replace(" ", "")
        fill = style.get("fill", "black").lower().replace(" ", "")
        has_stroke = (stroke != "none" and _opacity(style.get("stroke-opacity", "1")) > 0
                      and _number(style.get("stroke-width", "1")) > 0)
        has_fill = (tag != "line" and fill != "none" and _opacity(style.get("fill-opacity", "1")) > 0
                    and (include_white or fill not in _WHITE))
        if not has_stroke and not has_fill:
            return
        if any(paint.startswith("url(") for paint in (stroke, fill)):
            raise ValueError("暂不支持渐变/图案填充，请先转为纯色路径。")
        for path in _subpaths(CONVERSIONS[tag](element)):
            # SVG 填充会隐式闭合开放轮廓；描边仍沿原路径绘制。
            if has_fill and not has_stroke and path.end != path.start:
                path.append(Line(path.end, path.start))
            bounds = _bounds(path, matrix)
            if not all(math.isfinite(v) for v in bounds):
                raise ValueError("SVG 路径含有非有限坐标。")
            for x0, x1, y0, y1 in clips:
                if not (x0 - 1e-6 <= bounds[0] <= bounds[1] <= x1 + 1e-6
                        and y0 - 1e-6 <= bounds[2] <= bounds[3] <= y1 + 1e-6):
                    raise ValueError("图案超出 clipPath，当前需要实际裁切；请先在 SVG 编辑器中应用裁切。")
            paths.append((path, matrix, bounds))

    visit(root, {}, np.eye(3), 1.0, [])
    if not paths:
        raise ValueError("没有找到可绘制的描边或非白色填充轮廓。")
    if root.get("viewBox"):
        frame = [_number(v) for v in re.split(r"[\s,]+", root.get("viewBox").strip())]
        if len(frame) != 4 or frame[2] <= 0 or frame[3] <= 0:
            raise ValueError("viewBox 必须为 min_x min_y width height，宽高必须大于 0。")
    else:
        # 没有 viewBox 时使用实际几何范围，避免把 px/mm 等单位直接当成毫米。
        x0 = min(b[0] for _, _, b in paths)
        x1 = max(b[1] for _, _, b in paths)
        y0 = min(b[2] for _, _, b in paths)
        y1 = max(b[3] for _, _, b in paths)
        frame = [x0, y0, x1 - x0, y1 - y0]
    return paths, frame


def _flatten(segment, convert, tolerance, max_step):
    """在打印机毫米坐标下自适应采样，兼顾曲率和最大步长。"""
    def subdivide(t0, t1, start, end, depth):
        samples = [convert(segment.point(t0 + (t1 - t0) * f)) for f in (0.25, 0.5, 0.75)]
        delta = end - start
        deviations = []
        for point in samples:
            fraction = max(0.0, min(1.0, ((point - start) / delta).real)) if delta else 0.0
            deviations.append(abs(point - (start + fraction * delta)))
        if abs(delta) <= max_step and max(deviations) <= tolerance:
            yield end
        else:
            if depth >= 24:
                raise ValueError("曲线细分过深，请增大 tolerance/max_step 或检查 SVG。")
            mid = (t0 + t1) / 2
            yield from subdivide(t0, mid, start, samples[1], depth + 1)
            yield from subdivide(mid, t1, samples[1], end, depth + 1)

    if isinstance(segment, Line):
        yield convert(segment.end)
    else:
        yield from subdivide(0, 1, convert(segment.start), convert(segment.end), 0)


def _settings():
    # 每次调用时读取，确保修改顶部参数后，函数调用和命令行行为一致。
    return dict(bounds=(X_MIN, X_MAX, Y_MIN, Y_MAX), pen_down_z=PEN_DOWN_Z,
                pen_up_z=PEN_UP_Z, safe_z=SAFE_Z, travel_speed=TRAVEL_SPEED,
                draw_speed=DRAW_SPEED, safe_z_speed=SAFE_Z_SPEED,
                pen_up_speed=PEN_UP_SPEED, press_speed=PRESS_SPEED,
                tolerance=CURVE_TOLERANCE, max_step=CURVE_MAX_STEP,
                include_white=INCLUDE_WHITE, dedup_distance=DEDUP_DISTANCE,
                dedup_angle=DEDUP_ANGLE, refill_enabled=REFILL_ENABLED,
                refill_fraction=REFILL_FRACTION, refill_press_depth=REFILL_PRESS_DEPTH,
                refill_dwell_ms=REFILL_DWELL_MS)


def _remove_overlaps(strokes, distance, angle):
    """按已绘制线段去重，保留交叉线；切开的笔画由调用方抬笔连接。

    使用短线段的空间索引，并检查两端及中点的垂直距离、投影和方向。
    投影必须落在已绘线段上，避免把正常向前延伸误认为重复。
    """
    if distance == 0:
        return strokes
    cells = {}
    result = []
    parallel = math.cos(math.radians(angle))

    def cell(point):
        return math.floor(point.real / distance), math.floor(point.imag / distance)

    def covered(point, direction, require_projection=False, check_direction=True):
        cx, cy = cell(point)
        for ix in range(cx - 2, cx + 3):
            for iy in range(cy - 2, cy + 3):
                for start, delta, length in cells.get((ix, iy), ()):
                    if check_direction and abs((direction / (delta / length)).real) < parallel:
                        continue
                    projection = ((point - start) / delta).real
                    if require_projection and not -1e-9 <= projection <= 1 + 1e-9:
                        continue
                    projection = max(0.0, min(1.0, projection))
                    if abs(point - start - projection * delta) <= distance:
                        return True
        return False

    for points in strokes:
        run = []
        for start, end in zip(points, points[1:]):
            count = max(1, math.ceil(abs(end - start) / (distance / 2)))
            for index in range(count):
                a = start + (end - start) * (index / count)
                b = start + (end - start) * ((index + 1) / count)
                delta = b - a
                length = abs(delta)
                if length <= 1e-9:
                    continue
                direction = delta / length
                if (covered((a + b) / 2, direction, require_projection=True)
                        and covered(a, direction) and covered(b, direction)):
                    if len(run) > 1:
                        result.append(run)
                    run = []
                    continue
                # 索引中的线段长度 <= distance/2，中点周围两格覆盖端点查询。
                cells.setdefault(cell((a + b) / 2), []).append((a, delta, length))
                if not run:
                    run = [a, b]
                elif (abs(((run[-1] - run[-2]) / delta).imag) < 1e-8
                      and ((run[-1] - run[-2]) / delta).real > 0):
                    run[-1] = b  # 合并同一直线上的细分点，减少无用 G-code 行
                else:
                    run.append(b)
        if len(run) > 1:
            result.append(run)
    # 曲线转角附近可能留下极短残段。仅当残段整段已被其他笔迹覆盖时去掉，
    # 避免为本已画过的叶尖反复抬落笔；独立短线仍保留。
    cells.clear()
    keep = set()
    for index in sorted(range(len(result)), key=lambda i: -_drawing_length([result[i]])):
        run = result[index]
        samples = [*run, *((a + b) / 2 for a, b in zip(run, run[1:]))]
        if (_drawing_length([run]) <= 2 * distance
                and all(covered(p, 1, check_direction=False) for p in samples)):
            continue
        keep.add(index)
        for start, end in zip(run, run[1:]):
            count = max(1, math.ceil(abs(end - start) / (distance / 2)))
            for part in range(count):
                a = start + (end - start) * (part / count)
                b = start + (end - start) * ((part + 1) / count)
                cells.setdefault(cell((a + b) / 2), []).append((a, b - a, abs(b - a)))
    return [run for i, run in enumerate(result) if i in keep]


def _rounded_strokes(strokes):
    """按输出精度量化，避免 G-code 中出现同坐标的零长度移动。"""
    result = []
    for points in strokes:
        rounded = []
        for point in points:
            point = complex(round(point.real, 3), round(point.imag, 3))
            if not rounded or point != rounded[-1]:
                rounded.append(point)
        if len(rounded) > 1:
            result.append(rounded)
    return result


def _drawing_length(strokes):
    return sum(abs(b - a) for points in strokes for a, b in zip(points, points[1:]))


def create_gcode(svg_file_path, gcode_file_path, **options):
    """生成文件并返回笔画数、线段数、长度及补水次数。

    默认使用顶部参数；可用命名参数覆盖，例如 safe_z=10、refill_enabled=False。
    参数名与命令行一致（横线改为下划线），完整名称见 _settings()。
    """
    config = _settings()
    unknown = options.keys() - config.keys()
    if unknown:
        raise TypeError(f"未知参数：{', '.join(sorted(unknown))}")
    config.update(options)
    bounds = config["bounds"]
    pen_down_z, pen_up_z, safe_z = (config[k] for k in ("pen_down_z", "pen_up_z", "safe_z"))
    travel_speed, draw_speed = config["travel_speed"], config["draw_speed"]
    tolerance, max_step = config["tolerance"], config["max_step"]
    x_min, x_max, y_min, y_max = bounds
    values = (*bounds, *(v for k, v in config.items() if k != "bounds"))
    if not all(math.isfinite(v) for v in values):
        raise ValueError("参数必须是有限数值。")
    if x_min >= x_max or y_min >= y_max:
        raise ValueError("绘图范围的最小值必须小于最大值。")
    if not pen_down_z < pen_up_z <= safe_z:
        raise ValueError("高度必须满足 pen_down_z < pen_up_z <= safe_z。")
    if min(travel_speed, draw_speed, tolerance, max_step) <= 0:
        raise ValueError("速度、误差和曲线步长必须大于 0。")
    if min(config[k] for k in ("safe_z_speed", "pen_up_speed", "press_speed")) <= 0:
        raise ValueError("Z 轴速度必须大于 0。")
    if config["dedup_distance"] < 0 or not 0 <= config["dedup_angle"] < 90:
        raise ValueError("去重距离必须非负，方向差必须在 0..90 度之间（不含 90）。")
    if not 0 < config["refill_fraction"] < 1:
        raise ValueError("补水位置比例必须在 0 和 1 之间。")
    if config["refill_press_depth"] <= 0 or config["refill_dwell_ms"] <= 0:
        raise ValueError("补水下压距离和等待时间必须大于 0。")
    if Path(svg_file_path).resolve() == Path(gcode_file_path).resolve():
        raise ValueError("输出路径不能与输入 SVG 相同。")
    paths, (vx, vy, width, height) = _read_svg(svg_file_path, config["include_white"])
    ratios = [available / extent for available, extent in
              ((x_max - x_min, width), (y_max - y_min, height)) if extent > 0]
    if not ratios:
        raise ValueError("SVG 的宽和高均为 0。")
    scale = min(ratios)
    left = x_min + (x_max - x_min - width * scale) / 2
    top = y_min + (y_max - y_min + height * scale) / 2
    original_strokes = []
    for path, matrix, _ in paths:
        def convert(point):
            point = _point(matrix, point)
            x = left + (point.real - vx) * scale
            y = top - (point.imag - vy) * scale
            if not (math.isfinite(x) and math.isfinite(y)
                    and x_min - 1e-6 <= x <= x_max + 1e-6
                    and y_min - 1e-6 <= y <= y_max + 1e-6):
                raise ValueError(f"图案坐标 X={x:.3f}, Y={y:.3f} 超出绘图范围，请检查 viewBox。")
            return complex(max(x_min, min(x_max, x)), max(y_min, min(y_max, y)))

        points = [convert(path.start)]
        for segment in path:
            for point in _flatten(segment, convert, tolerance, max_step):
                if abs(point - points[-1]) > 1e-9:
                    points.append(point)
        if len(points) > 1:
            original_strokes.append(points)
    original_strokes = _rounded_strokes(original_strokes)
    drawing = _rounded_strokes(_remove_overlaps(original_strokes, config["dedup_distance"], config["dedup_angle"]))
    if not drawing:
        raise ValueError("SVG 仅含零长度笔画，未生成 G-code。")
    original_length = _drawing_length(original_strokes)
    drawing_length = _drawing_length(drawing)
    refill_at = drawing_length * config["refill_fraction"]
    travelled = 0.0
    refills = segments = 0
    lines = ["; SVG contours with near-parallel overlap removal", "G21", "G90",
             f"G0 Z{safe_z:.3f} F{config['safe_z_speed']:g}"]

    def draw_to(point):
        nonlocal segments
        lines.append(f"G1 X{point.real:.3f} Y{point.imag:.3f} Z{pen_down_z:.3f} F{draw_speed:g}")
        segments += 1

    for strokes, points in enumerate(drawing, 1):
        start = points[0]
        lines.extend([f"; stroke {strokes}", f"G0 Z{safe_z:.3f} F{config['safe_z_speed']:g}",
                      f"G0 X{start.real:.3f} Y{start.imag:.3f} F{travel_speed:g}",
                      f"G0 Z{pen_up_z:.3f} F{config['pen_up_speed']:g}",
                      f"G1 Z{pen_down_z:.3f} F{config['press_speed']:g}"])
        for start, point in zip(points, points[1:]):
            length = abs(point - start)
            if config["refill_enabled"] and not refills and travelled + length >= refill_at:
                fraction = max(0.0, min(1.0, (refill_at - travelled) / length))
                middle = start + fraction * (point - start)
                middle = complex(round(middle.real, 3), round(middle.imag, 3))
                if middle != start:
                    draw_to(middle)
                lines.extend([f"; ink refill at {refill_at:.3f} mm: press, dwell, restore drawing Z",
                              f"G1 Z{pen_down_z - config['refill_press_depth']:.3f} F{config['press_speed']:g}",
                              f"G4 P{config['refill_dwell_ms']:g}",
                              f"G1 Z{pen_down_z:.3f} F{config['press_speed']:g}"])
                refills += 1
                if middle != point:
                    draw_to(point)
            else:
                draw_to(point)
            travelled += length
    # 终点停在图案末端的安全高度，避免固定停靠点落在自定义范围之外。
    lines.extend([f"G0 Z{safe_z:.3f} F{config['safe_z_speed']:g}", "M2"])
    output = Path(gcode_file_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"strokes": len(drawing), "segments": segments, "scale": scale,
            "drawing_length": drawing_length, "removed_length": original_length - drawing_length,
            "refills": refills}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("svg", type=Path, help="输入 SVG")
    parser.add_argument("output", type=Path, nargs="?", help="默认：gcode_result/<SVG文件名>_multi.gcode")
    parser.add_argument("--bounds", type=float, nargs=4,
                        metavar=("X_MIN", "X_MAX", "Y_MIN", "Y_MAX"))
    for name in _settings():
        if name not in {"bounds", "include_white", "refill_enabled"}:
            parser.add_argument(f"--{name.replace('_', '-')}", type=float)
    parser.add_argument("--include-white", action="store_true", default=None, help="也绘制白色填充的轮廓")
    parser.add_argument("--no-refill", dest="refill_enabled", action="store_false", default=None,
                        help="关闭中途补水")
    args = vars(parser.parse_args())
    source = args.pop("svg")
    output = args.pop("output") or Path("gcode_result") / f"{source.stem}_multi.gcode"
    try:
        result = create_gcode(source, output, **{k: v for k, v in args.items() if v is not None})
    except (ValueError, OSError, ET.ParseError) as error:
        parser.exit(1, f"转换失败：{error}\n")
    print(f"已生成 {output}：{result['strokes']} 个独立笔画，{result['segments']} 条绘图线段，"
          f"绘图长度 {result['drawing_length']:.1f} mm，去除重复 {result['removed_length']:.1f} mm，"
          f"补水 {result['refills']} 次。")


if __name__ == "__main__":
    main()
