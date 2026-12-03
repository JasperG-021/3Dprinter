"""生成并联圆环折返加热图案（两条镜像支路、上下引线）。

直接运行：python codes/for_area_circle/parallel_rings.py
参数调整方式同 serpentine.py / bifilar_spiral.py，修改下面函数的默认值即可。
主体由奇数条同心圆弧组成，两侧分别串联折返，再在上下端并联。
外半径 = inner_radius + (rings - 1) * spacing_d；中心留空半径约为 inner_radius。
默认内半径 30 mm、线间距 4 mm、外半径 46 mm；增大 inner_radius 可向外移动整组圆弧。
圆环主体左右各留约 4 mm，主体须在绘图区内；上下引线允许超出绘图区。
top_gap / bottom_gap 是左右线中心之间的开口宽度，需要大于实际笔迹宽度。
bottom_gap 还要容纳中央下引线，并留足绝缘间隙。
"""

import math
from pathlib import Path


x_min = 37.0             # 圆环主体绘图区左下角 X 坐标 (mm)，引线可超出
y_min = 44.0             # 圆环主体绘图区左下角 Y 坐标 (mm)
x_max = 137.0            # 圆环主体绘图区右上角 X 坐标 (mm)
y_max = 136.0            # 圆环主体绘图区右上角 Y 坐标 (mm)

safe_z = 60.0           # 全局避障高度 (mm)
output_file = "gcode_result/parallel_ring_heater_test_concave.gcode"


def generate_parallel_rings_gcode(
    center_x=(x_min + x_max) / 2.0,
    center_y=(y_min + y_max) / 2.0,
    inner_radius=20.0,   # 中心留空区的边界线中心半径 (mm)；通过此参数扩大中心留白
    spacing_d=4.0,       # 相邻圆弧的径向线中心距 (mm)；保持原始间距，默认外径 92 mm
    rings=5,            # 圆弧层数，必须为正奇数；减少层数可缩短支路
    top_gap=5.0,         # 顶部折返处左右支路的线中心间距 (mm)
    bottom_gap=9.0,      # 底部开口，中央下引线从这里穿出 (mm)
    step_length=1.0,    # 最大 XY 采样步长 (mm)，直角顶点均保留
    lead_length=15.0,    # 上下引线超出最外圆顶部/底部的长度 (mm)，允许超出主体绘图区
    pen_up_z=5.0,
    pen_down_z=0.0,     # 同 serpentine.py，按实际笔尖高度调整
    travel_speed=3000,
    plunge_speed=400,
    draw_speed=300,
    load_mesh=False,    # 是否载入 Klipper default heightmap
    rotation_deg=0.0,   # 绕主体中心逆时针旋转；0 度时引线在上下
    output_path=None,   # None 时使用上面的 output_file
    preview_path=None,  # 可选 SVG 预览文件路径
):
    """写入 G-code，返回四段 XY 路径：上引线、左/右支路、下引线。

    支路只有公共首尾端点相接；相邻路径端点 XY 相同时保持落笔，空移时抬笔。
    仅圆环主体须在 x_min..x_max、y_min..y_max 内，引线不受此绘图区限制。
    """
    for name, value in (
        ("inner_radius", inner_radius), ("spacing_d", spacing_d),
        ("top_gap", top_gap), ("bottom_gap", bottom_gap),
        ("step_length", step_length),
        ("travel_speed", travel_speed), ("plunge_speed", plunge_speed),
        ("draw_speed", draw_speed),
    ):
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"{name} 必须为有限正数")
    if isinstance(rings, bool) or not isinstance(rings, int) or rings < 1 or rings % 2 == 0:
        raise ValueError("rings 必须为正奇数，才能从最外圆顶部走到最内圆底部")
    if max(top_gap, bottom_gap) >= 2 * inner_radius:
        raise ValueError("top_gap 和 bottom_gap 必须小于最内圆直径")
    if not math.isfinite(lead_length) or lead_length < 0:
        raise ValueError("lead_length 必须为有限非负数")
    if not all(math.isfinite(v) for v in (
        center_x, center_y, rotation_deg, safe_z, pen_up_z, pen_down_z,
        x_min, x_max, y_min, y_max,
    )):
        raise ValueError("坐标、角度和高度必须为有限数")
    if not safe_z >= pen_up_z > pen_down_z:
        raise ValueError("高度必须满足 safe_z >= pen_up_z > pen_down_z")
    if not x_min < x_max or not y_min < y_max:
        raise ValueError("绘图区域的最小坐标必须小于最大坐标")

    outer_radius = inner_radius + (rings - 1) * spacing_d

    def add_line(points, end):
        start = points[-1]
        distance = math.dist(start, end)
        if distance == 0:
            return
        steps = max(1, math.ceil(distance / step_length))
        for i in range(1, steps + 1):
            t = i / steps
            points.append((start[0] + (end[0] - start[0]) * t,
                           start[1] + (end[1] - start[1]) * t))

    # 左侧：最外圆从正上方开始；内侧各圆在固定 X 位置竖直折返。
    left = [(0.0, outer_radius)]
    for index in range(rings):
        radius = outer_radius - index * spacing_d
        upper = 0.0 if index == 0 else math.asin(top_gap / (2 * radius))
        lower = math.pi if index == rings - 1 else math.pi - math.asin(bottom_gap / (2 * radius))
        start_angle, end_angle = (upper, lower) if index % 2 == 0 else (lower, upper)

        def on_circle(angle):
            return (-radius * math.sin(angle), radius * math.cos(angle))

        # 起终点落到精确的公共端点，避免浮点残差造成微小重复线段。
        start = (0.0, outer_radius) if index == 0 else on_circle(start_angle)
        end = (0.0, -inner_radius) if index == rings - 1 else on_circle(end_angle)
        add_line(left, start)
        # 限制角度，粗步长下也保留圆形；弧长约束同时保证弦长 <= step_length。
        steps = max(1, math.ceil(abs(end_angle - start_angle) /
                                  min(step_length / radius, math.pi / 90)))
        for i in range(1, steps):
            angle = start_angle + (end_angle - start_angle) * i / steps
            left.append(on_circle(angle))
        left.append(end)

    right = [(-x, y) for x, y in left]

    def lead(start, end):
        points = [start]
        add_line(points, end)
        return points

    local_paths = [
        lead((0.0, outer_radius + lead_length), left[0]),
        left,
        right,
        lead(left[-1], (0.0, -outer_radius - lead_length)),
    ]
    angle = math.radians(rotation_deg)
    cos_a, sin_a = math.cos(angle), math.sin(angle)
    paths = [[(center_x + x * cos_a - y * sin_a,
               center_y + x * sin_a + y * cos_a) for x, y in points]
             for points in local_paths]
    xs, ys = zip(*(point for points in paths for point in points))
    body_xs, body_ys = zip(*(point for points in paths[1:3] for point in points))
    if (min(body_xs) < x_min - 1e-9 or max(body_xs) > x_max + 1e-9 or
            min(body_ys) < y_min - 1e-9 or max(body_ys) > y_max + 1e-9):
        raise ValueError(
            f"圆环主体超出绘图范围：X[{min(body_xs):.3f}, {max(body_xs):.3f}], "
            f"Y[{min(body_ys):.3f}, {max(body_ys):.3f}]；请调整中心、半径或层数"
        )

    lengths = [sum(math.dist(a, b) for a, b in zip(points, points[1:]))
               for points in paths]
    branch_length = lengths[1]
    # 等线宽、厚度、电阻率的理想一维估算。
    equivalent_length = branch_length / 2 + lengths[0] + lengths[3]
    labels = ["Top lead", "Left branch", "Right branch", "Bottom lead"]
    gcode = [
        "; === Parallel Ring Heater G-code ===",
        "; Topology: two mirrored serpentine branches in parallel, common top/bottom leads",
        f"; Center=({center_x},{center_y}), Rings={rings}, Spacing={spacing_d}mm",
        f"; Inner Radius={inner_radius}mm, Outer Radius={outer_radius}mm, Rotation={rotation_deg}deg",
        f"; Top Gap={top_gap}mm, Bottom Gap={bottom_gap}mm (centerline distances)",
        f"; Body Bounds: X[{min(body_xs):.3f},{max(body_xs):.3f}], Y[{min(body_ys):.3f},{max(body_ys):.3f}]",
        f"; Lead Length={lead_length}mm; leads may extend outside the body drawing area",
        f"; Each Branch Length={branch_length:.3f}mm",
        f"; Ideal Equivalent Length (uniform trace)={equivalent_length:.3f}mm",
        f"; Total Drawing Length={sum(lengths):.3f}mm",
        "G21 ; 毫米单位",
        "G90 ; 绝对坐标",
    ]
    if load_mesh:
        gcode.append("BED_MESH_PROFILE LOAD=default ; 载入曲面网格补偿")
    current_xy = None
    for label, points in zip(labels, paths):
        gcode.append(f"; --- {label} ---")
        if len(points) < 2:
            continue
        # 按实际输出的三位小数比较，XY 未变时不抬笔、不空移、不重复落笔。
        start_xy = tuple(round(value, 3) for value in points[0])
        if current_xy != start_xy:
            if current_xy is not None:
                gcode.append(f"G0 Z{pen_up_z:.3f} F1500")
            gcode.append(f"G0 Z{safe_z:.3f} F1500")
            gcode.append(f"G0 X{start_xy[0]:.3f} Y{start_xy[1]:.3f} F{travel_speed}")
            gcode.append(f"G0 Z{pen_up_z:.3f} F1500")
            gcode.append(f"G1 Z{pen_down_z:.3f} F{plunge_speed} ; 落笔")
            current_xy = start_xy
        for x, y in points[1:]:
            next_xy = (round(x, 3), round(y, 3))
            if next_xy == current_xy:
                continue
            gcode.append(f"G1 X{x:.3f} Y{y:.3f} Z{pen_down_z:.3f} F{draw_speed}")
            current_xy = next_xy
    gcode.extend([
        f"G0 Z{pen_up_z:.3f} F1500",
        f"G0 Z{safe_z:.3f} F1500",
        f"G0 X10 Y170 F{travel_speed} ; 退回停机位",
        "M2",
    ])
    destination = Path(output_file if output_path is None else output_path)
    destination.write_text("\n".join(gcode) + "\n", encoding="utf-8")

    if preview_path is not None:
        # SVG 中翻转 Y 轴，使预览朝向与机器 XY 坐标一致；无需第三方依赖。
        margin = 3.0
        viewbox = f"{min(xs)-margin} {-max(ys)-margin} {max(xs)-min(xs)+2*margin} {max(ys)-min(ys)+2*margin}"
        svg = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{viewbox}">',
               '<g fill="none" stroke="#d99b00" stroke-width="0.8" stroke-linejoin="round" stroke-linecap="round">']
        for label, points in zip(labels, paths):
            coords = " ".join(f"{x:.4f},{-y:.4f}" for x, y in points)
            svg.append(f'<polyline points="{coords}"><title>{label}</title></polyline>')
        svg.extend(["</g>", "</svg>"])
        Path(preview_path).write_text("\n".join(svg) + "\n", encoding="utf-8")

    print("并联圆环折返加热图案生成完毕！")
    print(f"  - 内/外半径: {inner_radius:.1f}/{outer_radius:.1f} mm；层数: {rings}；间距: {spacing_d} mm")
    print(f"  - 圆环主体范围: X[{min(body_xs):.1f}, {max(body_xs):.1f}], Y[{min(body_ys):.1f}, {max(body_ys):.1f}]")
    print(f"  - 含引线总范围: X[{min(xs):.1f}, {max(xs):.1f}], Y[{min(ys):.1f}, {max(ys):.1f}]")
    print(f"  - 每条支路: {branch_length:.1f} mm；两支路并联等效长度: {branch_length/2:.1f} mm")
    print(f"  - 加上公共引线的理想等效长度: {equivalent_length:.1f} mm（等线宽/厚度，忽略接触电阻）")
    print(f"  - 总绘制长度: {sum(lengths):.1f} mm；共 {len(paths)} 段路径，相接处连续绘制")
    print(f"G-code 文件已保存至: {destination}")
    return paths


if __name__ == "__main__":
    generate_parallel_rings_gcode(preview_path="parallel_ring_heater_preview.svg")
