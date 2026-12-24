"""将受限的 SVG 图标绘制成位图，不执行文档或加载引用资源。"""

import re
from itertools import pairwise
from math import atan2, ceil, cos, isfinite, pi, sin, sqrt
from xml.etree import ElementTree

from PIL import Image, ImageChops, ImageColor, ImageDraw

_NAMESPACE = "{http://www.w3.org/2000/svg}"
_MAX_BYTES = 64 * 1024
_MAX_ELEMENTS = 96
_MAX_DEPTH = 8
_MAX_COORDINATE = 16_384
_MAX_POINTS = 256
_MAX_STROKE = 128
_MAX_DASH_ITEMS = 32
_MAX_DASHES = 256
_SUPERSAMPLE = 2
_DECLARATION = re.compile(r"<\?xml\s+[^<>?]{1,240}\?>")
_COLOR = re.compile(r"#[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3})?|[a-zA-Z]{1,24}")
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,2})?")
_PATH_TOKEN = re.compile(rf"[MmLlHhVvCcSsQqTtAaZz]|{_NUMBER.pattern}|[\s,]+")
_PATH_COMMANDS = {"M": 2, "L": 2, "H": 1, "V": 1, "C": 6, "S": 4, "Q": 4, "T": 2, "A": 7, "Z": 0}
_TRANSFORM_ITEM = re.compile(r"\s*(translate|scale|rotate)\(([^()]{1,120})\)")
_PAINT = {
    "fill",
    "fill-rule",
    "fill-opacity",
    "stroke",
    "stroke-width",
    "stroke-linecap",
    "stroke-linejoin",
    "stroke-miterlimit",
    "stroke-opacity",
    "stroke-dasharray",
    "stroke-dashoffset",
}
_ROOT_ATTRIBUTES = {
    "width",
    "height",
    "viewBox",
    "version",
    "role",
    "aria-hidden",
    "aria-label",
    "transform",
} | _PAINT
_SHAPES = {
    "rect": {"x", "y", "width", "height", "rx", "ry"},
    "circle": {"cx", "cy", "r"},
    "ellipse": {"cx", "cy", "rx", "ry"},
    "polygon": {"points"},
    "polyline": {"points"},
    "line": {"x1", "y1", "x2", "y2"},
    "path": {"d"},
}


def _invalid() -> ValueError:
    return ValueError("SVG 图标包含不支持的内容或尺寸")


def _number(value: str) -> float:
    if len(value) > 32 or not _NUMBER.fullmatch(value):
        raise _invalid()
    number = float(value)
    if not isfinite(number) or abs(number) > _MAX_COORDINATE:
        raise _invalid()
    return number


def _numbers(value: str, limit: int) -> list[float]:
    tokens = re.split(r"[\s,]+", value.strip())
    if len(tokens) > limit:
        raise _invalid()
    return [_number(token) for token in tokens]


def _dash_array(value: str) -> list[float]:
    """解析有限长度的虚线序列；奇数项按 SVG 规则复制为偶数项。"""
    text = value.strip()
    if text == "none":
        return []
    tokens = [token for token in re.split(r"[\s,]+", text) if token]
    if not tokens or len(tokens) > _MAX_DASH_ITEMS:
        raise _invalid()
    values = [_number(token) for token in tokens]
    if any(item < 0 for item in values):
        raise _invalid()
    return values * 2 if len(values) % 2 else values


def _fill(value: str) -> tuple[int, int, int, int]:
    if value == "none":
        return (0, 0, 0, 0)
    if not _COLOR.fullmatch(value):
        raise _invalid()
    color = ImageColor.getrgb("black" if value == "currentColor" else value)
    return (*color, 255) if len(color) == 3 else color


def _svg_root(raw: bytes) -> ElementTree.Element:
    if not 0 < len(raw) <= _MAX_BYTES:
        raise _invalid()
    text = raw.decode("utf-8-sig").strip()
    text = _DECLARATION.sub("", text, count=1) if text.startswith("<?xml") else text
    # 拒绝所有声明、实体和处理指令，解析结果也只交给本地位图绘制器。
    if any(token in text for token in ("<!", "<?", "&")):
        raise _invalid()
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError as exc:
        raise _invalid() from exc
    if root.tag not in {"svg", _NAMESPACE + "svg"} or (root.attrib.keys() - _ROOT_ATTRIBUTES):
        raise _invalid()
    return root


def _view_box(root: ElementTree.Element) -> tuple[float, float, float, float]:
    view_box = root.get("viewBox")
    if view_box is None:
        width = _number(root.get("width", "0").removesuffix("px"))
        height = _number(root.get("height", "0").removesuffix("px"))
        values = [0.0, 0.0, width, height]
    else:
        values = _numbers(view_box, 4)
    if len(values) != 4 or min(values[2:]) < 1:
        raise _invalid()
    return values[0], values[1], values[2], values[3]


def _styles(style: dict[str, str], node: ElementTree.Element) -> dict[str, str]:
    result = {**style, **{key: node.get(key, "") for key in _PAINT if key in node.attrib}}
    _fill(result.get("fill", "black"))
    if result.get("fill-rule", "nonzero") not in {"nonzero", "evenodd"}:
        raise _invalid()
    _fill(result.get("stroke", "none"))
    for name in ("fill-opacity", "stroke-opacity"):
        if not 0 <= _number(result.get(name, "1")) <= 1:
            raise _invalid()
    stroke_width = _number(result.get("stroke-width", "1"))
    if not 0 <= stroke_width <= _MAX_STROKE:
        raise _invalid()
    if result.get("stroke-linecap", "butt") not in {"butt", "round", "square"}:
        raise _invalid()
    if result.get("stroke-linejoin", "round") not in {"round", "miter", "bevel"}:
        raise _invalid()
    miter_limit = _number(result.get("stroke-miterlimit", "4"))
    if not 1 <= miter_limit <= 100:
        raise _invalid()
    _dash_array(result.get("stroke-dasharray", "none"))
    _number(result.get("stroke-dashoffset", "0"))
    return result


# 六元组表示 x' = a*x + c*y + e、y' = b*x + d*y + f，只允许平移、等比正缩放和旋转。
Affine = tuple[float, float, float, float, float, float]
Point = tuple[float, float]
_ELLIPSE_STEPS = 96


def _matrix_multiply(left: Affine, right: Affine) -> Affine:
    """返回先应用 right 再应用 left 的组合矩阵。"""
    a1, b1, c1, d1, e1, f1 = left
    a2, b2, c2, d2, e2, f2 = right
    result = (
        a1 * a2 + c1 * b2,
        b1 * a2 + d1 * b2,
        a1 * c2 + c1 * d2,
        b1 * c2 + d1 * d2,
        a1 * e2 + c1 * f2 + e1,
        b1 * e2 + d1 * f2 + f1,
    )
    if not all(isfinite(value) for value in result):
        raise _invalid()
    return result


def _rotation(angle: float, center_x: float, center_y: float) -> Affine:
    radians = angle * pi / 180
    cosine, sine = cos(radians), sin(radians)
    return (
        cosine,
        sine,
        -sine,
        cosine,
        center_x - cosine * center_x + sine * center_y,
        center_y - sine * center_x - cosine * center_y,
    )


def _transform(node: ElementTree.Element) -> Affine:
    """按 SVG 书写顺序组合平移、正等比缩放和旋转，拒绝斜切与非等比变形。"""
    raw = node.get("transform")
    if raw is None:
        return (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    if not raw.strip():
        raise _invalid()
    matrix: Affine = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    position = 0
    while position < len(raw):
        if not raw[position:].strip():
            break
        match = _TRANSFORM_ITEM.match(raw, position)
        if match is None:
            raise _invalid()
        values = _numbers(match.group(2), 3)
        if not values:
            raise _invalid()
        kind = match.group(1)
        if kind == "translate":
            if len(values) > 2:
                raise _invalid()
            step: Affine = (
                1.0,
                0.0,
                0.0,
                1.0,
                values[0],
                values[1] if len(values) == 2 else 0.0,
            )
        elif kind == "rotate":
            if len(values) not in (1, 3):
                raise _invalid()
            center_x, center_y = (values[1], values[2]) if len(values) == 3 else (0.0, 0.0)
            step = _rotation(values[0], center_x, center_y)
        else:
            if len(values) > 2:
                raise _invalid()
            scale = values[0]
            if scale <= 0 or len(values) == 2 and values[1] != scale:
                raise _invalid()
            step = (scale, 0.0, 0.0, scale, 0.0, 0.0)
        matrix = _matrix_multiply(matrix, step)
        position = match.end()
    return matrix


def _factor(transform: Affine) -> float:
    """确认矩阵仍是正等比缩放加旋转，并返回统一缩放比例。"""
    a, b, c, d, e, f = transform
    scale = sqrt(a * a + b * b)
    tolerance = 1e-9 * max(1.0, scale)
    if (
        not isfinite(scale)
        or scale <= 0
        or abs(a - d) > tolerance
        or abs(b + c) > tolerance
        or scale > _MAX_COORDINATE
        or max(abs(e), abs(f)) > _MAX_COORDINATE * 2
    ):
        raise _invalid()
    return scale


def _compose(parent: Affine, child: Affine) -> Affine:
    """父分组变换后应用子变换。"""
    return _matrix_multiply(parent, child)


def _shapes(root: ElementTree.Element) -> list[tuple[ElementTree.Element, dict[str, str], Affine]]:
    pending = [(root, 0, {"fill": "black", "stroke": "none"}, (1.0, 0.0, 0.0, 1.0, 0.0, 0.0))]
    shapes: list[tuple[ElementTree.Element, dict[str, str], Affine]] = []
    checked = 0
    while pending:
        node, depth, inherited, parent_transform = pending.pop()
        checked += 1
        if checked > _MAX_ELEMENTS or depth > _MAX_DEPTH:
            raise _invalid()
        style = _styles(inherited, node)
        transform = _compose(parent_transform, _transform(node))
        _factor(transform)
        tag = node.tag.removeprefix(_NAMESPACE)
        if (node.tail or "").strip():
            raise _invalid()
        if tag in {"title", "desc"} and not node.attrib and not len(node):
            continue
        if (node.text or "").strip():
            raise _invalid()
        if node is root or tag == "g":
            if node is not root and node.attrib.keys() - (_PAINT | {"transform"}):
                raise _invalid()
            if len(node) + checked + len(pending) > _MAX_ELEMENTS:
                raise _invalid()
            pending.extend((child, depth + 1, style, transform) for child in reversed(node))
        elif (
            tag in _SHAPES
            and not len(node)
            and not node.attrib.keys() - (_SHAPES[tag] | _PAINT | {"transform"})
        ):
            shapes.append((node, style, transform))
        else:
            raise _invalid()
    return shapes


def _path_contours(value: str) -> list[tuple[list[tuple[float, float]], bool]]:
    """将直线与二三次贝塞尔轮廓细分到固定点预算，不执行文档表达式。"""
    if len(value) > 4096:
        raise _invalid()
    tokens = _PATH_TOKEN.findall(value)
    if "".join(tokens) != value:
        raise _invalid()
    tokens = [token for token in tokens if token.strip(" ,\t\r\n")]
    if not tokens or tokens[0] not in {"M", "m"}:
        raise _invalid()
    contours: list[tuple[list[tuple[float, float]], bool]] = []
    points: list[tuple[float, float]] = []
    count = 0
    x = y = start_x = start_y = 0.0
    index = 0
    command = ""
    previous = ""
    control: tuple[float, float] | None = None

    def append(point: tuple[float, float]) -> None:
        nonlocal count
        if count >= _MAX_POINTS:
            raise _invalid()
        count += 1
        points.append(point)

    def cubic(
        first: tuple[float, float], second: tuple[float, float], end: tuple[float, float]
    ) -> None:
        for step in range(1, 13):
            t = step / 12
            rest = 1 - t
            append(
                (
                    rest**3 * x
                    + 3 * rest * rest * t * first[0]
                    + 3 * rest * t * t * second[0]
                    + t**3 * end[0],
                    rest**3 * y
                    + 3 * rest * rest * t * first[1]
                    + 3 * rest * t * t * second[1]
                    + t**3 * end[1],
                )
            )

    def quadratic(handle: tuple[float, float], end: tuple[float, float]) -> None:
        for step in range(1, 13):
            t = step / 12
            rest = 1 - t
            append(
                (
                    rest * rest * x + 2 * rest * t * handle[0] + t * t * end[0],
                    rest * rest * y + 2 * rest * t * handle[1] + t * t * end[1],
                )
            )

    def arc(
        rx: float, ry: float, rotation: float, large: bool, sweep: bool, end: tuple[float, float]
    ) -> None:
        """按 SVG 端点参数化求椭圆中心，再细分弧线，避免输出原始路径指令。"""
        if not rx or not ry or (x == end[0] and y == end[1]):
            if not (x == end[0] and y == end[1]):
                append(end)
            return
        phi = (rotation % 360) * pi / 180
        cosine, sine = cos(phi), sin(phi)
        dx, dy = (x - end[0]) / 2, (y - end[1]) / 2
        first_x = cosine * dx + sine * dy
        first_y = -sine * dx + cosine * dy
        ratio = first_x**2 / rx**2 + first_y**2 / ry**2
        if ratio > 1:
            factor = sqrt(ratio)
            rx, ry = rx * factor, ry * factor
        numerator = max(0.0, rx**2 * ry**2 - rx**2 * first_y**2 - ry**2 * first_x**2)
        denominator = rx**2 * first_y**2 + ry**2 * first_x**2
        weight = sqrt(numerator / denominator)
        if large == sweep:
            weight = -weight
        center_x_ = weight * rx * first_y / ry
        center_y_ = -weight * ry * first_x / rx
        center_x = cosine * center_x_ - sine * center_y_ + (x + end[0]) / 2
        center_y = sine * center_x_ + cosine * center_y_ + (y + end[1]) / 2
        ux, uy = (first_x - center_x_) / rx, (first_y - center_y_) / ry
        vx, vy = (-first_x - center_x_) / rx, (-first_y - center_y_) / ry
        start = atan2(uy, ux)
        delta = atan2(ux * vy - uy * vx, ux * vx + uy * vy)
        if not sweep and delta > 0:
            delta -= 2 * pi
        elif sweep and delta < 0:
            delta += 2 * pi
        steps = max(6, min(64, int(abs(delta) * 10) + 4))
        for step in range(1, steps):
            angle = start + delta * step / steps
            offset_x, offset_y = rx * cos(angle), ry * sin(angle)
            append(
                (
                    center_x + cosine * offset_x - sine * offset_y,
                    center_y + sine * offset_x + cosine * offset_y,
                )
            )
        append(end)

    while index < len(tokens):
        token = tokens[index]
        if len(token) == 1 and token.upper() in _PATH_COMMANDS:
            command = token
            index += 1
        if not command:
            raise _invalid()
        kind = command.upper()
        relative = command.islower()
        if kind == "Z":
            if not points:
                raise _invalid()
            contours.append((points, True))
            points = []
            x, y = start_x, start_y
            previous, control = "Z", None
            command = ""
            continue
        if kind == "M":
            if points:
                contours.append((points, False))
                points = []
            values = _path_numbers(tokens, index, 2)
            x = values[0] + (x if relative else 0)
            y = values[1] + (y if relative else 0)
            start_x, start_y = x, y
            append((x, y))
            index += 2
            command = "l" if relative else "L"
            previous, control = "M", None
            continue
        if not points:
            raise _invalid()
        if kind in {"L", "H", "V"}:
            values = _path_numbers(tokens, index, 2 if kind == "L" else 1)
            if kind == "H":
                x = values[0] + (x if relative else 0)
            elif kind == "V":
                y = values[0] + (y if relative else 0)
            else:
                x = values[0] + (x if relative else 0)
                y = values[1] + (y if relative else 0)
            append((x, y))
            index += len(values)
            previous, control = kind, None
            continue
        if kind == "A":
            values = _path_numbers(tokens, index, 7)
            if (
                values[3] not in {0.0, 1.0}
                or values[4] not in {0.0, 1.0}
                or min(values[0], values[1]) < 0
            ):
                raise _invalid()
            end = (
                values[5] + (x if relative else 0),
                values[6] + (y if relative else 0),
            )
            arc(values[0], values[1], values[2], values[3] == 1, values[4] == 1, end)
            x, y = end
            index += 7
            previous, control = "A", None
            continue
        take = _PATH_COMMANDS[kind]
        values = _path_numbers(tokens, index, take)
        pairs = [
            (values[pos] + (x if relative else 0), values[pos + 1] + (y if relative else 0))
            for pos in range(0, take, 2)
        ]
        if kind == "C":
            cubic(pairs[0], pairs[1], pairs[2])
            control = pairs[1]
        elif kind == "S":
            handle = (
                (2 * x - control[0], 2 * y - control[1])
                if previous in {"C", "S"} and control
                else (x, y)
            )
            cubic(handle, pairs[0], pairs[1])
            control = pairs[0]
        elif kind == "Q":
            quadratic(pairs[0], pairs[1])
            control = pairs[0]
        elif kind == "T":
            handle = (
                (2 * x - control[0], 2 * y - control[1])
                if previous in {"Q", "T"} and control
                else (x, y)
            )
            quadratic(handle, pairs[0])
            control = handle
        x, y = pairs[-1]
        index += take
        previous = kind
    if points:
        contours.append((points, False))
    if not contours:
        raise _invalid()
    return contours


def _path_numbers(tokens: list[str], index: int, count: int) -> list[float]:
    """读取一条命令的数值参数，防止把后续命令误当成坐标。"""
    if index + count > len(tokens) or any(
        len(token) == 1 and token.upper() in _PATH_COMMANDS
        for token in tokens[index : index + count]
    ):
        raise _invalid()
    return [_number(token) for token in tokens[index : index + count]]


def _bounds(node: ElementTree.Element, tag: str) -> tuple[float, float, float, float]:
    def number(name: str) -> float:
        return _number(node.get(name, "0"))

    if tag == "rect":
        x, y, width, height = (number(name) for name in ("x", "y", "width", "height"))
        return x, y, x + width, y + height
    x, y = number("cx"), number("cy")
    rx, ry = (number("r"), number("r")) if tag == "circle" else (number("rx"), number("ry"))
    return x - rx, y - ry, x + rx, y + ry


_ROUNDED_CORNER_STEPS = 12


def _rect_points(
    node: ElementTree.Element, left: float, top: float, right: float, bottom: float
) -> list[tuple[float, float]]:
    """生成直角或圆角矩形轮廓；圆角按边长一半截断，缺一侧半径时沿用另一侧。"""
    rx_raw, ry_raw = node.get("rx"), node.get("ry")
    if rx_raw is None and ry_raw is None:
        radius_x = radius_y = 0.0
    elif rx_raw is None:
        radius_x = radius_y = _number(ry_raw if ry_raw is not None else "")
    elif ry_raw is None:
        radius_x = radius_y = _number(rx_raw)
    else:
        radius_x, radius_y = _number(rx_raw), _number(ry_raw)
    if radius_x < 0 or radius_y < 0:
        raise _invalid()
    radius_x = min(radius_x, (right - left) / 2)
    radius_y = min(radius_y, (bottom - top) / 2)
    if not radius_x or not radius_y:
        return [(left, top), (right, top), (right, bottom), (left, bottom)]
    points: list[tuple[float, float]] = []
    corners = (
        (right - radius_x, top + radius_y, -pi / 2),
        (right - radius_x, bottom - radius_y, 0.0),
        (left + radius_x, bottom - radius_y, pi / 2),
        (left + radius_x, top + radius_y, pi),
    )
    for center_x, center_y, start in corners:
        for step in range(_ROUNDED_CORNER_STEPS + 1):
            angle = start + (pi / 2) * step / _ROUNDED_CORNER_STEPS
            points.append(
                (
                    center_x + radius_x * cos(angle),
                    center_y + radius_y * sin(angle),
                )
            )
    return points


def _line_points(
    node: ElementTree.Element, tag: str
) -> list[tuple[list[tuple[float, float]], bool]]:
    if tag == "line":
        return [
            (
                [
                    (_number(node.get("x1", "0")), _number(node.get("y1", "0"))),
                    (_number(node.get("x2", "0")), _number(node.get("y2", "0"))),
                ],
                False,
            )
        ]
    if tag == "path":
        return _path_contours(node.get("d", ""))
    values = _numbers(node.get("points", ""), _MAX_POINTS * 2)
    if len(values) % 2:
        raise _invalid()
    points = list(zip(values[::2], values[1::2], strict=True))
    return [(points, tag == "polygon")]


def _point_at(points: list[Point], lengths: list[float], distance: float) -> Point:
    """沿折线累计长度取点，端点以外由调用方裁剪。"""
    if distance <= 0:
        return points[0]
    if distance >= lengths[-1]:
        return points[-1]
    for index in range(1, len(points)):
        if lengths[index] >= distance:
            span = lengths[index] - lengths[index - 1]
            if span <= 0:
                return points[index]
            ratio = (distance - lengths[index - 1]) / span
            start, end = points[index - 1], points[index]
            return (
                start[0] + (end[0] - start[0]) * ratio,
                start[1] + (end[1] - start[1]) * ratio,
            )
    return points[-1]


def _dash_intervals(total: float, pattern: list[float], offset: float) -> list[tuple[float, float]]:
    """把重复虚线模式换算为路径上已合并的可见区间，并限制分段预算。"""
    period = sum(pattern)
    if period <= 0 or total <= 0:
        return [(0.0, total)]
    shift = offset % period
    ranges: list[tuple[float, float]] = []
    position = 0.0
    visible = True
    for item in pattern:
        if visible and item > 0:
            ranges.append((position, position + item))
        position += item
        visible = not visible
    if not ranges:
        return []
    cycles = ceil((shift + total) / period)
    if cycles * len(ranges) > _MAX_DASHES:
        raise _invalid()
    intervals: list[tuple[float, float]] = []
    for cycle in range(cycles):
        for start, end in ranges:
            left = start + cycle * period - shift
            right = end + cycle * period - shift
            if right <= 0 or left >= total:
                continue
            clipped_left, clipped_right = max(0.0, left), min(total, right)
            if clipped_right <= clipped_left:
                continue
            if intervals and clipped_left <= intervals[-1][1] + 1e-9:
                intervals[-1] = (intervals[-1][0], max(intervals[-1][1], clipped_right))
            else:
                intervals.append((clipped_left, clipped_right))
    return intervals


def _dash_pieces(
    points: list[Point], closed: bool, pattern: list[float], offset: float
) -> list[tuple[list[Point], bool]]:
    """按累计弧长切分虚线，保留落在同一虚线片段内的折线与顶点。"""
    cleaned = [points[0]]
    for point in points[1:]:
        if point != cleaned[-1]:
            cleaned.append(point)
    if closed and len(cleaned) > 1 and cleaned[-1] == cleaned[0]:
        cleaned.pop()
    if len(cleaned) < 2:
        return []
    path = [*cleaned, cleaned[0]] if closed else cleaned
    lengths = [0.0]
    for start, end in pairwise(path):
        lengths.append(lengths[-1] + sqrt((end[0] - start[0]) ** 2 + (end[1] - start[1]) ** 2))
    total = lengths[-1]
    if total <= 1e-9:
        return []
    intervals = _dash_intervals(total, pattern, offset)
    if not intervals:
        return []
    if (
        closed
        and len(intervals) == 1
        and intervals[0][0] <= 1e-9
        and intervals[0][1] >= total - 1e-9
    ):
        return [(cleaned, True)]
    pieces: list[tuple[list[Point], bool]] = []
    for left, right in intervals:
        if right - left <= 1e-9:
            continue
        piece = [_point_at(path, lengths, left)]
        for index in range(1, len(path) - 1):
            distance = lengths[index]
            if distance >= right - 1e-9:
                break
            if distance > left + 1e-9 and path[index] != piece[-1]:
                piece.append(path[index])
        tail = _point_at(path, lengths, right)
        if tail != piece[-1]:
            piece.append(tail)
        if len(piece) >= 2:
            pieces.append((piece, False))
    return pieces


def _direction(start: tuple[float, float], end: tuple[float, float]) -> tuple[float, float] | None:
    dx, dy = end[0] - start[0], end[1] - start[1]
    length = sqrt(dx * dx + dy * dy)
    if length <= 1e-9:
        return None
    return dx / length, dy / length


def _draw_join(
    target: ImageDraw.ImageDraw,
    before: tuple[float, float],
    vertex: tuple[float, float],
    after: tuple[float, float],
    half: float,
    color: tuple[int, int, int, int],
    style: dict[str, str],
) -> None:
    """按斜接或斜切补齐折线外角；超过斜接限制或折返时退回斜切/圆形。"""
    incoming, outgoing = _direction(before, vertex), _direction(vertex, after)
    if incoming is None or outgoing is None:
        return
    cross = incoming[0] * outgoing[1] - incoming[1] * outgoing[0]
    dot = incoming[0] * outgoing[0] + incoming[1] * outgoing[1]
    if abs(cross) <= 1e-9 and dot > 0:
        return
    if dot <= -0.999999:
        target.ellipse(
            (vertex[0] - half, vertex[1] - half, vertex[0] + half, vertex[1] + half), fill=color
        )
        return
    outer = -1.0 if cross > 0 else 1.0
    first = (outer * -incoming[1], outer * incoming[0])
    second = (outer * -outgoing[1], outer * outgoing[0])
    first_point = (vertex[0] + first[0] * half, vertex[1] + first[1] * half)
    second_point = (vertex[0] + second[0] * half, vertex[1] + second[1] * half)
    join = style.get("stroke-linejoin", "round")
    ratio = sqrt(2.0 / (1.0 + dot))
    if join == "bevel" or ratio > _number(style.get("stroke-miterlimit", "4")):
        target.polygon([vertex, first_point, second_point], fill=color)
        return
    divisor = 1.0 + dot
    miter = (
        vertex[0] + half * (first[0] + second[0]) / divisor,
        vertex[1] + half * (first[1] + second[1]) / divisor,
    )
    target.polygon([vertex, first_point, miter, second_point], fill=color)


def _draw_cap(
    target: ImageDraw.ImageDraw,
    endpoint: tuple[float, float],
    outward: tuple[float, float],
    half: float,
    color: tuple[int, int, int, int],
    cap: str,
) -> None:
    """按端点向外方向补齐圆头或方头；平头由调用方省略。"""
    if cap == "round":
        target.ellipse(
            (endpoint[0] - half, endpoint[1] - half, endpoint[0] + half, endpoint[1] + half),
            fill=color,
        )
        return
    if cap != "square":
        return
    normal = (-outward[1] * half, outward[0] * half)
    tip = (endpoint[0] + outward[0] * half, endpoint[1] + outward[1] * half)
    target.polygon(
        [
            (endpoint[0] + normal[0], endpoint[1] + normal[1]),
            (tip[0] + normal[0], tip[1] + normal[1]),
            (tip[0] - normal[0], tip[1] - normal[1]),
            (endpoint[0] - normal[0], endpoint[1] - normal[1]),
        ],
        fill=color,
    )


def _custom_stroke(
    target: ImageDraw.ImageDraw,
    cleaned: list[tuple[float, float]],
    closed: bool,
    width: int,
    color: tuple[int, int, int, int],
    style: dict[str, str],
) -> None:
    """用逐段四边形和显式连接形状绘制斜接/斜切描边。"""
    half = width / 2
    pairs = list(pairwise(cleaned))
    if closed:
        pairs.append((cleaned[-1], cleaned[0]))
    for start, end in pairs:
        direction = _direction(start, end)
        if direction is None:
            continue
        normal = (-direction[1] * half, direction[0] * half)
        target.polygon(
            [
                (start[0] + normal[0], start[1] + normal[1]),
                (end[0] + normal[0], end[1] + normal[1]),
                (end[0] - normal[0], end[1] - normal[1]),
                (start[0] - normal[0], start[1] - normal[1]),
            ],
            fill=color,
        )
    if closed and len(cleaned) >= 3:
        join_vertices = [
            (cleaned[index - 1], cleaned[index], cleaned[(index + 1) % len(cleaned)])
            for index in range(len(cleaned))
        ]
    else:
        join_vertices = [
            (cleaned[index - 1], cleaned[index], cleaned[index + 1])
            for index in range(1, len(cleaned) - 1)
        ]
    for before, vertex, after in join_vertices:
        _draw_join(target, before, vertex, after, half, color, style)
    if not closed:
        cap = style.get("stroke-linecap", "butt")
        if cap in {"round", "square"}:
            start_direction = _direction(cleaned[0], cleaned[1])
            end_direction = _direction(cleaned[-2], cleaned[-1])
            if start_direction is not None:
                _draw_cap(
                    target,
                    cleaned[0],
                    (-start_direction[0], -start_direction[1]),
                    half,
                    color,
                    cap,
                )
            if end_direction is not None:
                _draw_cap(target, cleaned[-1], end_direction, half, color, cap)


def rasterize_svg_icon(raw: bytes, side: int) -> Image.Image:
    """以固定像素预算绘制实色填充和描边，其余特性交由调用方回退。"""
    if not 1 <= side <= 256:
        raise _invalid()
    root = _svg_root(raw)
    x, y, width, height = _view_box(root)
    canvas_side = side * _SUPERSAMPLE
    scale = canvas_side / max(width, height)
    offset_x = (canvas_side - width * scale) / 2
    offset_y = (canvas_side - height * scale) / 2

    def point(px: float, py: float) -> tuple[float, float]:
        draw_x = (px - x) * scale + offset_x
        draw_y = (py - y) * scale + offset_y
        if max(abs(draw_x), abs(draw_y)) > canvas_side * 2:
            raise _invalid()
        return draw_x, draw_y

    def paint(
        color: tuple[int, int, int, int], style: dict[str, str], key: str
    ) -> tuple[int, int, int, int]:
        if not color[3]:
            return color
        opacity = _number(style.get(key, "1"))
        return color[0], color[1], color[2], round(color[3] * opacity)

    def stroke(
        target: ImageDraw.ImageDraw,
        vertices: list[tuple[float, float]],
        closed: bool,
        style: dict[str, str],
    ) -> None:
        color = paint(_fill(style.get("stroke", "none")), style, "stroke-opacity")
        line_width = _number(style.get("stroke-width", "1"))
        if not color[3] or not line_width or len(vertices) < 2:
            return
        pixels = line_width * scale
        if pixels > canvas_side * 2:
            raise _invalid()
        raster_width = max(1, round(pixels))
        raster = [point(px, py) for px, py in vertices]
        join = style.get("stroke-linejoin", "round")
        pattern = [item * scale for item in _dash_array(style.get("stroke-dasharray", "none"))]
        offset = _number(style.get("stroke-dashoffset", "0")) * scale

        def draw_piece(cleaned: list[tuple[float, float]], piece_closed: bool) -> None:
            if len(cleaned) < 2:
                return
            if join in {"miter", "bevel"}:
                _custom_stroke(target, cleaned, piece_closed, raster_width, color, style)
                return
            if piece_closed:
                target.line([*cleaned, cleaned[0]], fill=color, width=raster_width, joint="curve")
                return
            target.line(cleaned, fill=color, width=raster_width, joint="curve")
            cap = style.get("stroke-linecap", "butt")
            if cap not in {"round", "square"}:
                return
            first, last = cleaned[0], cleaned[-1]
            start_direction = _direction(first, cleaned[1])
            end_direction = _direction(cleaned[-2], last)
            if start_direction is not None:
                _draw_cap(
                    target,
                    first,
                    (-start_direction[0], -start_direction[1]),
                    raster_width / 2,
                    color,
                    cap,
                )
            if end_direction is not None:
                _draw_cap(target, last, end_direction, raster_width / 2, color, cap)

        if pattern and sum(pattern) > 0:
            for piece, piece_closed in _dash_pieces(raster, closed, pattern, offset):
                draw_piece(piece, piece_closed)
            return
        cleaned = [raster[0]]
        for raster_point in raster[1:]:
            if raster_point != cleaned[-1]:
                cleaned.append(raster_point)
        if closed and len(cleaned) > 1 and cleaned[-1] == cleaned[0]:
            cleaned.pop()
        draw_piece(cleaned, closed)

    def transparent_layer() -> tuple[Image.Image, ImageDraw.ImageDraw]:
        layer = Image.new("RGBA", (canvas_side, canvas_side))
        return layer, ImageDraw.Draw(layer)

    def nonzero_mask(contours: list[tuple[list[tuple[float, float]], bool]]) -> Image.Image:
        """按非零环绕规则扫描转换多轮廓填充，保留反向子路径形成的镂空。"""
        edges: list[tuple[float, float, float, float, int]] = []
        for vertices, _ in contours:
            if len(vertices) < 3:
                raise _invalid()
            converted = [point(px, py) for px, py in vertices]
            for (x1, y1), (x2, y2) in pairwise([*converted, converted[0]]):
                if y1 != y2:
                    edges.append((x1, y1, x2, y2, 1 if y2 > y1 else -1))
        mask = Image.new("L", canvas.size)
        mask_draw = ImageDraw.Draw(mask)
        for row in range(canvas_side):
            sample_y = row + 0.5
            crossings: list[tuple[float, int]] = []
            for x1, y1, x2, y2, direction in edges:
                if min(y1, y2) <= sample_y < max(y1, y2):
                    crossings.append((x1 + (sample_y - y1) * (x2 - x1) / (y2 - y1), direction))
            if not crossings:
                continue
            crossings.sort(key=lambda item: item[0])
            winding = 0
            previous: float | None = None
            for crossing_x, direction in crossings:
                if previous is not None and winding:
                    start = max(0, ceil(previous - 0.5))
                    end = min(canvas_side, ceil(crossing_x - 0.5))
                    if end > start:
                        mask_draw.line((start, row, end - 1, row), fill=255)
                winding += direction
                previous = crossing_x
        return mask

    def render_contours(
        contours: list[tuple[list[tuple[float, float]], bool]],
        fill: tuple[int, int, int, int],
        outline: tuple[int, int, int, int],
        style: dict[str, str],
        *,
        fillable: bool,
    ) -> None:
        """绘制已换算到画布坐标的轮廓，半透明填充和描边分别合成。"""
        evenodd = style.get("fill-rule", "nonzero") == "evenodd"
        fillable = fillable and bool(fill[3])
        fill_layer: Image.Image | None = None
        fill_draw = draw
        if fillable and (len(contours) > 1 or not evenodd):
            if evenodd:
                # 奇偶规则下逐轮廓异或覆盖，使内部子路径成为真实透明镂空。
                mask = Image.new("L", canvas.size)
                for vertices, _ in contours:
                    if len(vertices) < 3:
                        raise _invalid()
                    outline_mask = Image.new("L", canvas.size)
                    ImageDraw.Draw(outline_mask).polygon(
                        [point(px, py) for px, py in vertices], fill=255
                    )
                    mask = ImageChops.difference(mask, outline_mask)
            else:
                mask = nonzero_mask(contours)
            if fill[3] < 255:
                fill_layer, fill_draw = transparent_layer()
            fill_draw.bitmap((0, 0), mask, fill=fill)
        for vertices, closed in contours:
            if fillable and len(contours) == 1 and evenodd:
                if len(vertices) < 3:
                    raise _invalid()
                if fill[3] < 255:
                    fill_layer, fill_draw = transparent_layer()
                fill_draw.polygon([point(px, py) for px, py in vertices], fill=fill)
        if fill_layer is not None:
            canvas.alpha_composite(fill_layer)
        stroke_layer: Image.Image | None = None
        stroke_draw = draw
        if outline[3] and outline[3] < 255:
            stroke_layer, stroke_draw = transparent_layer()
        for vertices, closed in contours:
            stroke(stroke_draw, vertices, closed, style)
        if stroke_layer is not None:
            canvas.alpha_composite(stroke_layer)

    def mapped(matrix: Affine, px: float, py: float) -> tuple[float, float]:
        """按形状自身变换矩阵换算坐标，旋转后的矩形和椭圆同样逐点绘制。"""
        a, b, c, d, e, f = matrix
        return a * px + c * py + e, b * px + d * py + f

    canvas = Image.new("RGBA", (canvas_side, canvas_side))
    draw = ImageDraw.Draw(canvas)
    for node, raw_style, transform in _shapes(root):
        a, b, c, _, e, f = transform
        factor = _factor(transform)
        # 180 度旋转的 sin 分量接近零但矩阵不是正等比缩放，仍须走轮廓路径。
        rotated = abs(b) > 1e-12 or abs(c) > 1e-12 or a <= 0
        style = raw_style
        if factor != 1:
            stroke_width = _number(raw_style.get("stroke-width", "1")) * factor
            if stroke_width > _MAX_STROKE:
                raise _invalid()
            scaled_style = {"stroke-width": str(stroke_width)}
            dash = _dash_array(raw_style.get("stroke-dasharray", "none"))
            if dash:
                scaled_style["stroke-dasharray"] = " ".join(str(item * factor) for item in dash)
            if "stroke-dashoffset" in raw_style:
                scaled_style["stroke-dashoffset"] = str(
                    _number(raw_style["stroke-dashoffset"]) * factor
                )
            style = {**raw_style, **scaled_style}
        fill = paint(_fill(style.get("fill", "black")), style, "fill-opacity")
        outline = paint(_fill(style.get("stroke", "none")), style, "stroke-opacity")
        dashed_stroke = (
            bool(outline[3]) and sum(_dash_array(style.get("stroke-dasharray", "none"))) > 0
        )
        tag = node.tag.removeprefix(_NAMESPACE)

        if tag in {"line", "polyline", "polygon", "path"}:
            contours = [
                ([mapped(transform, px, py) for px, py in vertices], closed)
                for vertices, closed in _line_points(node, tag)
            ]
            render_contours(contours, fill, outline, style, fillable=tag != "line")
            continue
        if tag == "rect":
            left, top, right, bottom = _bounds(node, tag)
            if right < left or bottom < top:
                raise _invalid()
            if left == right or top == bottom:
                continue
            if rotated or dashed_stroke or node.get("rx") is not None or node.get("ry") is not None:
                vertices = [
                    mapped(transform, px, py)
                    for px, py in _rect_points(node, left, top, right, bottom)
                ]
                render_contours([(vertices, True)], fill, outline, style, fillable=True)
                continue
        if rotated or dashed_stroke:
            center_x = _number(node.get("cx", "0"))
            center_y = _number(node.get("cy", "0"))
            rx = _number(node.get("r", "0")) if tag == "circle" else _number(node.get("rx", "0"))
            ry = _number(node.get("r", "0")) if tag == "circle" else _number(node.get("ry", "0"))
            if rx < 0 or ry < 0:
                raise _invalid()
            if rx == 0 or ry == 0:
                continue
            vertices = [
                mapped(
                    transform,
                    center_x + rx * cos(2 * pi * step / _ELLIPSE_STEPS),
                    center_y + ry * sin(2 * pi * step / _ELLIPSE_STEPS),
                )
                for step in range(_ELLIPSE_STEPS)
            ]
            render_contours([(vertices, True)], fill, outline, style, fillable=True)
            continue
        left, top, right, bottom = _bounds(node, tag)
        left, right = left * factor + e, right * factor + e
        top, bottom = top * factor + f, bottom * factor + f
        if right < left or bottom < top:
            raise _invalid()
        if left == right or top == bottom:
            continue
        box = (point(left, top), point(right, bottom))
        outline_width = _number(style.get("stroke-width", "1"))
        pixels = outline_width * scale
        if outline[3] and pixels > canvas_side * 2:
            raise _invalid()
        outline_width = max(1, round(pixels)) if outline[3] and pixels else 0
        if fill[3]:
            if fill[3] < 255:
                fill_layer, fill_draw = transparent_layer()
                (fill_draw.rectangle if tag == "rect" else fill_draw.ellipse)(box, fill=fill)
                canvas.alpha_composite(fill_layer)
            else:
                (draw.rectangle if tag == "rect" else draw.ellipse)(box, fill=fill)
        if outline_width:
            if outline[3] < 255:
                stroke_layer, stroke_draw = transparent_layer()
                (stroke_draw.rectangle if tag == "rect" else stroke_draw.ellipse)(
                    box, outline=outline, width=outline_width
                )
                canvas.alpha_composite(stroke_layer)
            else:
                (draw.rectangle if tag == "rect" else draw.ellipse)(
                    box, outline=outline, width=outline_width
                )
    if not canvas.getbbox():
        raise _invalid()
    return canvas.resize((side, side), Image.Resampling.LANCZOS)
