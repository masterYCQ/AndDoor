"""R08 受限 SVG 位图转换的隔离验证，不访问网络。"""

from __future__ import annotations

import pytest
from PIL import Image

from app.services.svg_icon import rasterize_svg_icon


def _rgba(raw: bytes, side: int = 32) -> Image.Image:
    return rasterize_svg_icon(raw, side)


def test_svg_rect_circle_ellipse_polygon_group_colors_and_transparency() -> None:
    """画布尺寸、实色矩形/圆/椭圆/多边形、分组继承、色值和透明背景。"""
    rect = _rgba(b'<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32"><rect x="8" y="8" width="16" height="16" fill="#f00"/></svg>')
    assert rect.size == (32, 32) and rect.mode == "RGBA"
    assert rect.getpixel((0, 0))[3] == 0 and rect.getpixel((16, 16))[:3] == (255, 0, 0)
    # 圆/椭圆、默认黑色、命名色、rgb 和短 hex。
    circle = _rgba(b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><circle cx="16" cy="16" r="8"/></svg>')
    assert circle.getpixel((16, 16))[:3] == (0, 0, 0) and circle.getpixel((1, 1))[3] == 0
    ellipse = _rgba(b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><ellipse cx="16" cy="16" rx="10" ry="5" fill="red"/></svg>')
    assert ellipse.getpixel((16, 16))[:3] == (255, 0, 0)
    polygon = _rgba(b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><polygon points="2,2 30,2 16,30" fill="#0080ff"/></svg>')
    assert polygon.getpixel((16, 10)) == (0, 128, 255, 255)
    group = _rgba(b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><g fill="#0f0"><rect x="2" y="2" width="8" height="8"/><circle cx="24" cy="24" r="5"/></g></svg>')
    assert group.getpixel((6, 6)) == (0, 255, 0, 255) and group.getpixel((24, 24)) == (0, 255, 0, 255)
    svg_ns = _rgba(b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="8" height="8" fill="#0f0"/></svg>')
    assert svg_ns.getbbox() is not None
    # 半透明和 fill-opacity 保留 alpha 且底色透明；输出尺寸一致。
    alpha = _rgba(b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" fill="#ff0000" fill-opacity="0.5"/></svg>', 16)
    assert alpha.size == (16, 16) and 90 <= alpha.getpixel((8, 8))[3] <= 140
    # 宽高比居中：宽矩形在方形画布中有透明上下边。
    wide = _rgba(b'<svg xmlns="http://www.w3.org/2000/svg" width="32" height="16"><rect width="32" height="16" fill="#00f"/></svg>', 32)
    assert wide.getpixel((16, 16))[:3] == (0, 0, 255) and wide.getpixel((16, 2))[3] == 0


@pytest.mark.parametrize(
    "svg",
    [
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" fill="url(#grad)"/></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" filter="blur(2)"/></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><image href="https://example.invalid/i.png"/></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><script>alert(1)</script></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><foreignObject/></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><text>Hello</text></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" style="fill:red"/></svg>',
        b'<!DOCTYPE svg [<!ENTITY x "boom">]><svg xmlns="http://www.w3.org/2000/svg"><rect width="8" height="8"/></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg"><rect width="8" height="8" fill="none"/></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" stroke="#f00" stroke-width="200"/></svg>',
    ],
)
def test_svg_rejects_unsupported_or_invisible_content(svg: bytes) -> None:
    """脚本/实体/外部资源/变换/渐变/曲线/多轮廓 nonzero/不可见输出回退。"""
    with pytest.raises(ValueError):
        rasterize_svg_icon(svg, 32)


def test_svg_limits_and_simple_lines_fill_stroke() -> None:
    """元素/字节/坐标/点预算及 M/L/H/V/Z、fill=none、描边线帽和线连接。"""
    # 实色直线、折线和 polygon 描边。
    line = _rgba(b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><line x1="2" y1="16" x2="30" y2="16" stroke="#f00" stroke-width="4" stroke-linecap="round"/></svg>')
    assert line.getpixel((16, 16))[:3] == (255, 0, 0) and line.getpixel((16, 2))[3] == 0
    outline = _rgba(b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><polygon points="4,4 28,4 28,28 4,28" fill="none" stroke="#0f0" stroke-width="3"/></svg>')
    assert outline.getpixel((4, 16))[:3] == (0, 255, 0) and outline.getpixel((16, 16))[3] == 0
    polyline = _rgba(b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><polyline points="3,20 16,4 29,20" fill="none" stroke="#00f" stroke-width="3" stroke-linecap="round"/></svg>')
    assert polyline.getpixel((16, 5))[:3] == (0, 0, 255)
    # M/L/H/V/Z 与相对命令、隐式重复参数、二三次曲线和圆弧渲染。
    path = _rgba(b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><path d="M4 4 L28 4 28 28 H4 V4 Z" fill="#123456"/></svg>')
    assert path.getpixel((16, 16)) == (18, 52, 86, 255)
    relative = _rgba(b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><path d="m4 4 l24 0 l0 24 l-24 0 z" fill="#abcdef"/></svg>')
    assert relative.getpixel((16, 16))[:3] == (171, 205, 239)
    curve = _rgba(b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><path d="M3 16 C 8 2 24 2 29 16 S 24 30 16 16 Z" fill="#f80"/></svg>')
    assert curve.getbbox() is not None
    arc = _rgba(b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><path d="M4 16 A 12 12 0 1 0 28 16 A 12 12 0 1 0 4 16 Z" fill="#369"/></svg>')
    assert arc.getpixel((16, 16))[:3] == (51, 102, 153)
    # evenodd 多轮廓镂空：外矩形内孔透明，描边仍有效。
    hole = _rgba(b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><path fill-rule="evenodd" d="M2 2 H30 V30 H2 Z M10 10 V22 H22 V10 Z" fill="#f00"/></svg>')
    assert hole.getpixel((16, 16))[3] == 0 and hole.getpixel((5, 16))[:3] == (255, 0, 0)
    # 继承 fill-rule 到子路径；nonzero 多轮廓默认回退。
    inherited = _rgba(b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><g fill-rule="evenodd" fill="#0f0"><path d="M2 2 H30 V30 H2 Z M10 10 V22 H22 V10 Z"/></g></svg>')
    assert inherited.getpixel((16, 16))[3] == 0
    # 资源预算：超过96元素、超过8192字节、不支持的非法标志。
    too_many = b'<svg xmlns="http://www.w3.org/2000/svg">' + b"<rect/>" * 97 + b"</svg>"
    with pytest.raises(ValueError):
        rasterize_svg_icon(too_many, 32)
    with pytest.raises(ValueError):
        rasterize_svg_icon(b" " * (64 * 1024 + 1), 32)
    with pytest.raises(ValueError):
        rasterize_svg_icon(b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><path d="M4 16 A 12 12 0 2 0 28 16"/></svg>', 32)
    # 纯文本 title/desc 被忽略而不影响绘制。
    titled = _rgba(b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><title>icon</title><desc>offline</desc><rect width="32" height="32" fill="#777"/></svg>')
    assert titled.getpixel((16, 16))[:3] == (119, 119, 119)


def test_svg_nonzero_winding_evenodd_group_polygon_and_line_budget() -> None:
    """nonzero ?????????????evenodd ???/???????/????"""
    # ????? nonzero ????????????
    same_dir = _rgba(b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><path d="M2 2 H30 V30 H2 Z M10 10 H22 V22 H10 Z"/></svg>')
    lifted = _rgba(b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><path d="M2 2 H30 V30 H2 Z M10 10 V22 H22 V10 Z"/></svg>')
    assert same_dir.getpixel((16, 16))[3] > 0 and lifted.getpixel((16, 16))[3] == 0
    # ???? nonzero ? evenodd?
    group_nz = _rgba(b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><g fill-rule="nonzero" fill="#0f0"><path d="M2 2 H30 V30 H2 Z M10 10 V22 H22 V10 Z"/></g></svg>')
    assert group_nz.getpixel((16, 16))[3] == 0
    # polygon + path ?? evenodd????????????
    # evenodd ???? path ?????????????????????????????
    mixed = _rgba(b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><g fill-rule="evenodd" fill="#f00"><polygon points="2,2 30,2 30,30 2,30"/><path d="M10 10 V22 H22 V10 Z"/></g></svg>')
    assert mixed.getpixel((16, 16))[:3] == (255, 0, 0) and mixed.getpixel((5, 16))[:3] == (255, 0, 0)
    single_rule = _rgba(b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><g fill-rule="evenodd" fill="#00f"><path d="M2 2 H30 V30 H2 Z M10 10 V22 H22 V10 Z"/></g></svg>')
    assert single_rule.getpixel((16, 16))[3] == 0
    # ?? evenodd ??????????
    three = _rgba(b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><path fill-rule="evenodd" d="M1 1 H31 V31 H1 Z M6 6 V26 H26 V6 Z M11 11 H21 V21 H11 Z" fill="#00f"/></svg>')
    assert three.getpixel((16, 16))[:3] == (0, 0, 255) and three.getpixel((3, 16))[:3] == (0, 0, 255) and three.getpixel((8, 16))[3] > 0
    # ????????stroke-opacity ???? alpha?fill=none ??????
    edge = _rgba(b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><path d="M4 16 H28" fill="none" stroke="#ffffff" stroke-opacity="0.5" stroke-width="2"/></svg>')
    assert 100 <= edge.getpixel((16, 16))[3] <= 155
    # scale/translate ?????????????/????????
    moved = _rgba(b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><g transform="translate(8 0)"><rect transform="scale(0.5)" width="16" height="16" fill="#f00"/></g></svg>')
    assert moved.getbbox() is not None
    for bad in (
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="8" height="8" transform="skewX(10)"/></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="8" height="8" transform="scale(-1)"/></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><g transform="matrix(1 0 0 1 0 0)"><rect x="8" y="8" width="8" height="8"/></g></svg>',
    ):
        with pytest.raises(ValueError):
            rasterize_svg_icon(bad, 32)
    # ????200 ? C ??? 12 ??? 256 ????
    too_many = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><path d="M0 16 ' + b'C 4 0 28 32 30 16 ' * 23 + b'"/></svg>'
    with pytest.raises(ValueError):
        rasterize_svg_icon(too_many, 32)


def _alpha(image: Image.Image, x: int, y: int) -> int:
    return image.getpixel((x, y))[3]


def _bbox(image: Image.Image) -> tuple[int, int, int, int] | None:
    return image.getchannel("A").getbbox()


def test_svg_transform_order_nesting_rotate_and_invalid_forms() -> None:
    """translate/scale/rotate：SVG 书写顺序、父后子、中心点、轴对齐与旋转矩形及非法回退。"""
    # 同级函数按书写顺序先应用后写的函数：translate(8,0) scale(0.5) 与嵌套 group 等价。
    nested = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<g transform="translate(8 0)"><g transform="scale(0.5)">'
        b'<rect x="4" y="8" width="16" height="16" fill="#f00"/></g></g></svg>',
        256,
    )
    combined = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<rect x="4" y="8" width="16" height="16" fill="#f00" '
        b'transform="translate(8 0) scale(0.5)"/></svg>',
        256,
    )
    assert _bbox(combined) == _bbox(nested) == (77, 29, 147, 99)
    # 调换顺序结果不同：scale(0.5) translate(8 0) 的位移不随之缩放。
    swapped = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<rect x="4" y="8" width="16" height="16" fill="#f00" '
        b'transform="scale(0.5) translate(8 0)"/></svg>',
        256,
    )
    assert _bbox(swapped) == (45, 29, 115, 99)
    assert _bbox(swapped) != _bbox(combined)
    # 省略 y 的 translate(8) 等价 translate(8 0)；逗号分隔参数同样接受。
    omitted = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<rect x="4" y="8" width="16" height="16" fill="#f00" '
        b'transform="translate(8) scale(0.5)"/></svg>',
        256,
    )
    assert _bbox(omitted) == _bbox(combined)
    # 双层分组 + 图形自身平移累加。
    triple = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<g transform="translate(4 0)"><g transform="translate(0 4)">'
        b'<rect transform="translate(2 2)" x="4" y="4" width="8" height="8" fill="#f00"/>'
        b'</g></g></svg>',
        32,
    )
    assert _bbox(triple) == (7, 7, 21, 21)
    # 缩放同步放大描边宽度：scale(2) 使 stroke-width=1 => 2。
    scaled_stroke = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<rect x="4" y="4" width="8" height="8" stroke="#f00" stroke-width="1" '
        b'fill="none" transform="scale(2)"/></svg>',
        32,
    )
    assert _bbox(scaled_stroke) == (5, 5, 27, 27)
    # rotate 90/-90/180：矩形、圆、椭圆、折线、直线、路径方向变化。
    for transform, expected in (
        ("rotate(90 16 16)", (25, 13, 39, 51)),
        ("rotate(-90 16 16)", (25, 13, 39, 51)),
        ("rotate(180 16 16)", (13, 25, 51, 39)),
    ):
        rotated = _rgba(
            (
                f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
                f'<rect x="8" y="14" width="16" height="4" fill="#f00" transform="{transform}"/>'
                f"</svg>"
            ).encode(),
            64,
        )
        assert _bbox(rotated) == expected, (transform, _bbox(rotated))
    circle = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<circle cx="24" cy="16" r="4" fill="#f00" transform="rotate(90 16 16)"/></svg>',
        64,
    )
    assert _bbox(circle) == (21, 37, 43, 59)
    ellipse = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<ellipse cx="24" cy="16" rx="6" ry="3" fill="#f00" transform="rotate(90 16 16)"/></svg>',
        64,
    )
    assert _bbox(ellipse) == (23, 33, 41, 63)
    line = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<line x1="8" y1="16" x2="24" y2="16" stroke="#f00" stroke-width="4" '
        b'transform="rotate(90 16 16)"/></svg>',
        64,
    )
    assert _bbox(line) == (26, 13, 39, 51)
    polyline = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<polyline points="8,16 24,16 24,24" fill="none" stroke="#f00" stroke-width="3" '
        b'transform="rotate(90 16 16)"/></svg>',
        64,
    )
    path = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<path d="M8 16 H24 V24" fill="none" stroke="#f00" stroke-width="3" '
        b'transform="rotate(90 16 16)"/></svg>',
        64,
    )
    assert _bbox(polyline) == _bbox(path) == (13, 13, 38, 54)
    # 180 度旋转不得误走轴对齐快路径：矩形由左上变为右下。
    rect180 = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<rect x="4" y="6" width="8" height="4" fill="#f00" transform="rotate(180 16 16)"/></svg>',
        32,
    )
    assert _bbox(rect180) != (1, 3, 15, 13)
    assert _bbox(rect180)[0] >= 15 and _bbox(rect180)[1] >= 18
    # 360 度结果与无旋转一致；45 度落入对角范围。
    plain = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<rect x="8" y="14" width="16" height="4" fill="#f00"/></svg>',
        64,
    )
    full = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<rect x="8" y="14" width="16" height="4" fill="#f00" transform="rotate(360 16 16)"/></svg>',
        64,
    )
    assert _bbox(full) == _bbox(plain) == (13, 25, 51, 39)
    diagonal = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<rect x="8" y="14" width="16" height="4" fill="#f00" transform="rotate(45 16 16)"/></svg>',
        64,
    )
    assert _bbox(diagonal) == (15, 15, 49, 49)
    # 旋转 + 等比缩放 + 平移，路径曲线与圆弧保持可绘制；
    # 半透明填充与 evenodd 镂空在变换后仍正确。
    combo = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<g transform="translate(4 0)"><g transform="scale(0.5)">'
        b'<path d="M4 16 A 12 12 0 1 0 28 16 A 12 12 0 1 0 4 16 Z" fill="#369"/></g></g></svg>',
        64,
    )
    assert _bbox(combo) is not None
    holes = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<g transform="translate(2 0) rotate(20 16 16) scale(0.8)">'
        b'<path fill-rule="evenodd" fill="#f00" fill-opacity="0.5" '
        b'd="M2 2 H30 V30 H2 Z M10 10 V22 H22 V10 Z"/></g></svg>',
        64,
    )
    assert holes.getbbox() is not None and min(pixel[3] for pixel in holes.getdata()) == 0
    # 非法形式、参数数量、matrix/skew、负缩放、非等比 scale、旋转+非等比、超界值、逗号分隔函数均拒绝。
    for transform in (
        "rotate()",
        "rotate(90 1)",
        "rotate(90 1 2 3)",
        "matrix(1 0 0 1 0 0)",
        "skewX(10)",
        "scale(-1)",
        "scale(1 2)",
        "rotate(90) scale(1 2)",
        "translate(1,2,3)",
        "",
        "translate(1 2),scale(1)",
        "translate(999999 0)",
        "scale(999999)",
        "rotate(999999)",
        "translate(1 2) skewY(2)",
        "scale(0)",
    ):
        bad = (
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
            f'<rect x="8" y="8" width="8" height="8" fill="#f00" transform="{transform}"/></svg>'
        ).encode()
        with pytest.raises(ValueError):
            rasterize_svg_icon(bad, 32)
    # 多层嵌套累计缩放超过上限必须回退。
    deep = (
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<g transform="scale(100)"><g transform="scale(100)"><g transform="scale(100)">'
        b'<rect width="1" height="1" fill="#f00"/></g></g></g></svg>'
    )
    with pytest.raises(ValueError):
        rasterize_svg_icon(deep, 32)


def test_svg_rounded_rect_rx_ry_clamp_and_style_inheritance() -> None:
    """rect rx/ry 缺省、截断、零值、负值拒绝；分组继承、变换与半透明合成。"""
    for attrs in ('rx="4"', 'ry="4"', 'rx="4" ry="4"'):
        image = _rgba(
            (
                f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
                f'<rect x="4" y="8" width="24" height="16" {attrs} fill="#f00"/></svg>'
            ).encode(),
            64,
        )
        assert _bbox(image) == (5, 13, 59, 51)
        # 圆角外角透明，内部与靠近边的中间不透明。
        assert _alpha(image, 6, 16) == 0
        assert _alpha(image, 32, 32) == 255
        assert image.getpixel((32, 32))[:3] == (255, 0, 0)
    # 仅 rx/仅 ry 都设置同一半径（另一轴沿用）；rx="0" 时退化为直角，即使 ry>4。
    sharp = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<rect x="4" y="8" width="24" height="16" rx="0" ry="4" fill="#f00"/></svg>',
        64,
    )
    assert _alpha(sharp, 8, 16) > 200
    # 超过边长一半按边半截断：rx=100 on 24x16 宽 -> 最多 12；ry 最多 8。
    clamped = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<rect x="4" y="8" width="24" height="16" rx="100" ry="8" fill="#f00"/></svg>',
        64,
    )
    assert _bbox(clamped) == (5, 13, 59, 51)
    assert _alpha(clamped, 8, 16) == 0 and _alpha(clamped, 10, 16) == 0
    assert _alpha(clamped, 32, 32) == 255
    # 负半径拒绝。
    for attrs in ('rx="-1"', 'ry="-2"'):
        with pytest.raises(ValueError):
            _rgba(
                (
                    f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
                    f'<rect x="4" y="8" width="24" height="16" {attrs} fill="#f00"/></svg>'
                ).encode(),
                32,
            )
    # 组继承填充/描边/透明度，旋转后仍为圆角；半透明描边走独立图层。
    styled = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<g fill="#00ff00" fill-opacity="0.5" stroke="#ff0000" stroke-opacity="0.5" stroke-width="2">'
        b'<rect x="4" y="8" width="24" height="16" rx="4" transform="rotate(90 16 16)"/></g></svg>',
        64,
    )
    assert _bbox(styled) is not None
    center = styled.getpixel((32, 32))
    assert center[1] > 200 and 100 <= center[3] <= 160
    # 圆角与直角默认输出不同，且 0 宽描边不绘制。
    rounded_zero = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<rect x="4" y="8" width="24" height="16" rx="4" fill="#f00" stroke="#0f0" stroke-width="0"/></svg>',
        64,
    )
    assert all(pixel[:3] in ((255, 0, 0), (0, 0, 0)) for pixel in rounded_zero.getdata() if pixel[3])


def test_svg_linecaps_square_round_butt_and_closed_paths() -> None:
    """默认/自定义描边的 square/round/butt 线帽、闭合路径忽略线帽及缩放换算。"""
    for cap in ("butt", "round", "square"):
        image = _rgba(
            (
                f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
                f'<line x1="10" y1="16" x2="22" y2="16" stroke="#f00" stroke-width="4" '
                f'stroke-linecap="{cap}"/></svg>'
            ).encode(),
            64,
        )
        if cap == "butt":
            assert _bbox(image) == (17, 26, 47, 39)
            assert _alpha(image, 16, 32) == 0
        else:
            assert _bbox(image) == (13, 25, 51, 39)
            assert _alpha(image, 16, 32) > 200
    # square 帽在端点外延伸半个线宽并保持方形矩角；round 帽在端点形成圆弧，
    # 因当前像素栅格化，采样半线宽高度与端点外半线宽交界的角点区分形状。
    unusual = {
        cap: _rgba(
            (
                f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
                f'<line x1="10" y1="16" x2="22" y2="16" stroke="#f00" stroke-width="4" '
                f'stroke-linecap="{cap}"/></svg>'
            ).encode(),
            64,
        )
        for cap in ("round", "square")
    }
    # x=16 位于左端点外侧 1/32 像素处（方帽外伸半线宽内），y=29 位于半线宽内；
    # 方帽中心保持不透明，圆帽在 45 度圆角边界外接近透明。
    assert _alpha(unusual["square"], 16, 29) > 180
    assert _alpha(unusual["round"], 16, 29) < 50
    # 两端对称性：右端点为方帽延伸。
    assert _alpha(unusual["square"], 48, 29) > 100
    assert _alpha(unusual["round"], 48, 29) < 50
    # miter/bevel 自定义描边路径同样支持两种帽子。
    for cap in ("butt", "square"):
        custom = _rgba(
            (
                f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
                f'<path d="M10 16 H22" fill="none" stroke="#f00" stroke-width="4" '
                f'stroke-linejoin="miter" stroke-linecap="{cap}"/></svg>'
            ).encode(),
            64,
        )
        if cap == "butt":
            assert _bbox(custom) == (17, 25, 47, 39)
            assert _alpha(custom, 16, 32) == 0
        else:
            assert _bbox(custom) == (13, 25, 51, 39)
            assert _alpha(custom, 16, 32) > 200
    # 闭合多边形忽略线帽：三种帽 bbox 相同。
    closed = [
        _bbox(
            _rgba(
                (
                    f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
                    f'<polygon points="8,8 24,8 24,24 8,24" fill="none" stroke="#f00" '
                    f'stroke-width="4" stroke-linecap="{cap}"/></svg>'
                ).encode(),
                32,
            )
        )
        for cap in ("butt", "round", "square")
    ]
    assert closed[0] == closed[1] == closed[2]
    # 分组继承线帽，缩放后线帽随宽度放大；非法线帽拒绝。
    inherited = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<g stroke="#f00" stroke-width="2" stroke-linecap="square">'
        b'<line x1="8" y1="16" x2="16" y2="16"/></g></svg>',
        64,
    )
    scaled = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<g transform="scale(2)"><g stroke="#f00" stroke-width="2" stroke-linecap="square">'
        b'<line x1="8" y1="16" x2="16" y2="16"/></g></g></svg>',
        64,
    )
    assert _bbox(scaled) is not None and _bbox(scaled) != _bbox(inherited)
    with pytest.raises(ValueError):
        _rgba(
            b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
            b'<line x1="4" y1="16" x2="28" y2="16" stroke="#f00" stroke-linecap="triangle"/></svg>',
            32,
        )


def test_svg_linejoin_miter_bevel_round_miterlimit_and_foldback() -> None:
    """miter/bevel/round 外角差异、miterlimit 回退、折返、闭合/继承与变换后连接。"""
    shapes = {
        join: _rgba(
            (
                f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
                f'<polyline points="8,16 16,8 24,16" fill="none" stroke="#f00" '
                f'stroke-width="6" stroke-linejoin="{join}"/></svg>'
            ).encode(),
            64,
        )
        for join in ("miter", "bevel", "round")
    }
    # 尖角顶部：miter 向上突出，bevel 被斜切，round 介于并呈圆弧。
    assert _alpha(shapes["miter"], 32, 9) > 240
    assert _alpha(shapes["bevel"], 32, 9) < 20
    assert _alpha(shapes["bevel"], 32, 12) > 240
    assert _bbox(shapes["miter"])[1] < _bbox(shapes["bevel"])[1]
    assert _bbox(shapes["round"])[1] < _bbox(shapes["bevel"])[1]
    # miterlimit：锐角超过限制时 miter 退化为 bevel；高限制保留长尖角。
    def sharp(limit: int) -> Image.Image:
        return _rgba(
            (
                f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
                f'<polyline points="4,16 28,16 12,17" fill="none" stroke="#f00" '
                f'stroke-width="2" stroke-linejoin="miter" stroke-miterlimit="{limit}"/></svg>'
            ).encode(),
            64,
        )

    default_limit = sharp(4)
    high_limit = sharp(100)
    bevel_equivalent = sharp(1)
    assert _bbox(default_limit) == _bbox(bevel_equivalent)
    assert _bbox(high_limit)[2] > _bbox(default_limit)[2]
    assert _alpha(high_limit, 61, 32) == 255
    assert _alpha(default_limit, 61, 32) == 0
    # 折返尖点（dot<=-0.999999）画圆补齐；共线继续直线。
    folded = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<polyline points="4,16 24,16 4,16" fill="none" stroke="#0f0" stroke-width="4" '
        b'stroke-linejoin="miter"/></svg>',
        64,
    )
    assert _bbox(folded) is not None and _alpha(folded, 8, 32) in range(100, 256)
    # 闭合路径所有顶点都绘制连接；开放路径只内部顶点。
    closed = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<polygon points="8,8 24,8 24,24 8,24" fill="none" stroke="#f00" stroke-width="4" '
        b'stroke-linejoin="miter"/></svg>',
        64,
    )
    assert _alpha(closed, 16, 16) == 255  # 左上外角 miter
    # round 默认路径在变换后保持连接与半透明；重复点清理不报错。
    rotated = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<g transform="rotate(90 16 16)"><polyline points="8,16 8,16 16,8 24,16 24,16" '
        b'fill="none" stroke="#f00" stroke-width="4" stroke-linejoin="bevel" stroke-opacity="0.5"/>'
        b'</g></svg>',
        64,
    )
    assert _bbox(rotated) is not None and 100 <= max(p[3] for p in rotated.getdata()) <= 150
    # 非法 linejoin / miterlimit 越界或类型错误拒绝。
    for attrs in ('stroke-linejoin="arcs"', 'stroke-linejoin="miter" stroke-miterlimit="0.5"',
                  'stroke-linejoin="miter" stroke-miterlimit="101"', 'stroke-linejoin="bevel" stroke-miterlimit="abc"'):
        with pytest.raises(ValueError):
            _rgba(
                (
                    f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
                    f'<polyline points="4,16 16,4 28,16" fill="none" stroke="#f00" {attrs}/></svg>'
                ).encode(),
                32,
            )


def test_svg_dasharray_dashoffset_odd_zero_and_limits() -> None:
    """虚线奇偶序列、零间隔/全零实线、正负偏移、形状/变换/半透明与非法值拒绝。"""
    def dash(shape: str, value: str, offset: str = "0", side: int = 64, extra: str = "") -> Image.Image:
        return _rgba(
            (
                f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">{extra}'
                f'{shape[:-2]} stroke-dasharray="{value}" stroke-dashoffset="{offset}"/></svg>'
            ).encode(),
            side,
        )

    line = '<line x1="2" y1="16" x2="30" y2="16" stroke="#f00" stroke-width="4"/>'
    solid = dash(line, "none")
    odd = dash(line, "4")
    even = dash(line, "4 4")
    # 4 与 4 4 的实线片段位置一致：bbox 相同（64 像素归一化后的栅格范围）。
    assert _bbox(odd) == _bbox(even) == (1, 26, 63, 39)
    assert _bbox(solid) == (1, 26, 63, 39)
    # 4 单位虚线：x=13~18 为第一段间隔，x=20~26 为下一可见段（64 像素缩放）。
    assert _alpha(even, 13, 32) == 0 and _alpha(even, 16, 32) < 20
    assert _alpha(even, 20, 32) > 200 and _alpha(even, 24, 32) > 200
    assert _alpha(even, 30, 32) < 20
    # 全零或无效间隔组合视为实线；4 0（奇数项复制成 4 0 4 0）实际无缝覆盖接近实线。
    all_zero = dash(line, "0 0 0 0")
    assert _bbox(all_zero) == _bbox(solid) == (1, 26, 63, 39)
    # 4 4 中间间隙：4 4 0 复制后 4 4 0 4 4 0；0 间隔不切断可见段。
    mixed = dash(line, "6 2 2 2")
    assert _bbox(mixed) == (1, 26, 63, 39)
    assert _alpha(mixed, 18, 32) < 10 and _alpha(mixed, 10, 32) > 200
    assert _alpha(mixed, 29, 32) > 200  # 6 实 + 2 空 + 2 实 + 2 空 -> 周期 12；x=29 落在周期起始实段
    # 正负与超过周期的偏移均生效且保持画布裁剪。
    base = dash(line, "4 4", "0")
    positive = dash(line, "4 4", "2")
    negative = dash(line, "4 4", "-2")
    periodic = dash(line, "4 4", "8")
    assert _bbox(base) != _bbox(positive) and _bbox(base) != _bbox(negative)
    assert _bbox(periodic) == _bbox(base)
    # 形状：rect（含圆角）与 circle 在有虚线描边时改走轮廓绘制，bbox 完整且存在间隙。
    rect = dash(
        '<rect x="4" y="4" width="24" height="24" rx="2" fill="none" stroke="#f00" stroke-width="3"/>',
        "4 4",
    )
    assert _bbox(rect) == (2, 3, 62, 62)
    top_alpha = [_alpha(rect, x, 8) for x in range(8, 26)]
    assert max(top_alpha) > 200 and min(top_alpha) == 0
    circle = dash(
        '<circle cx="16" cy="16" r="10" fill="none" stroke="#00f" stroke-width="3"/>',
        "5 5",
    )
    assert _bbox(circle) == (6, 7, 58, 57)
    # 圆环右侧 y=32：外圈右半部可见（x=49~53 不透明），周长虚线在弧段间留出间隙。
    assert _alpha(circle, 51, 32) > 200
    assert _bbox(circle) == (6, 7, 58, 57)
    # 缩放/旋转/分组继承会同步换算虚线长度与偏移；半透明虚线保持 alpha。
    translated = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<g transform="translate(0 2)"><line x1="2" y1="14" x2="30" y2="14" '
        b'stroke="#f00" stroke-width="4" stroke-dasharray="4 4"/></g></svg>',
        64,
    )
    # 平移 2 单位后虚线沿路径保留相同周期，但 y 中心下移 4 像素。
    assert _bbox(translated) is not None
    assert translated.getpixel((10, 34))[3] > 200
    assert _alpha(translated, 10, 24) == 0
    # 平移后实线片段落在 x=10,y=30..36；未平移时中心 y=32。
    assert even.getpixel((10, 32))[3] > 200 and _alpha(even, 10, 24) == 0
    rotated = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<g transform="rotate(20 16 16)"><line x1="4" y1="16" x2="28" y2="16" '
        b'stroke="#f00" stroke-width="4" stroke-linecap="round" stroke-dasharray="4 4"/></g></svg>',
        64,
    )
    assert _bbox(rotated) is not None
    scaled = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<g transform="scale(0.5)" stroke-linecap="square"><line x1="4" y1="16" x2="28" y2="16" '
        b'stroke="#f00" stroke-width="4" stroke-dasharray="4 4"/></g></svg>',
        64,
    )
    assert _bbox(scaled) is not None and _bbox(scaled) != _bbox(even)
    semi = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<line x1="2" y1="16" x2="30" y2="16" stroke="#f00" stroke-width="4" '
        b'stroke-opacity="0.5" stroke-dasharray="4 4"/></svg>',
        64,
    )
    assert 100 <= max(pixel[3] for pixel in semi.getdata()) <= 150
    # miter 连接在虚线片段内部保留；各形状 fill 与虚线 stroke 可同时存在。
    miter = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<polyline points="4,24 16,4 28,24" fill="#0f0" stroke="#f00" stroke-width="3" '
        b'stroke-linejoin="miter" stroke-dasharray="6 3"/></svg>',
        64,
    )
    assert miter.getpixel((32, 48))[:3] == (0, 255, 0) and _bbox(miter) is not None
    # 非法值：负数、非数字、超过 32 项、空串拒绝；全零、奇数与 32 项允许。
    for value in ("-1 4", "1 2 3 x", "", "nan 2", " ".join(["1"] * 33)):
        with pytest.raises(ValueError):
            dash(line, value)
    with pytest.raises(ValueError):
        _rgba(
            b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
            b'<line x1="2" y1="16" x2="30" y2="16" stroke="#f00" stroke-dashoffset="abc"/></svg>',
            32,
        )
    # 细分段超 256 段拒绝：长矩形轮廓配合很小的虚线间隔。
    with pytest.raises(ValueError):
        _rgba(
            b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
            b'<rect x="1" y="1" width="30" height="30" fill="none" stroke="#f00" '
            b'stroke-width="1" stroke-dasharray="0.1 0.1"/></svg>',
            64,
        )


def test_svg_opacity_alpha_composite_evenodd_and_stroke_zero() -> None:
    """fill-opacity/stroke-opacity：独立 RGBA 图层混合、零值省略、半透明镂空与组级拒绝。"""
    # 半透明红覆盖不透明蓝：应为 alpha_composite 混合而不是替换。
    over = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<rect width="32" height="32" fill="#00f"/>'
        b'<rect x="8" y="8" width="16" height="16" fill="#f00" fill-opacity="0.5"/></svg>',
        64,
    )
    red, green, blue, alpha = over.getpixel((32, 32))
    assert alpha == 255 and 120 <= red <= 135 and green == 0 and 120 <= blue <= 135
    # 半透明绿填充 + 半透明红描边同时存在；边界混合红绿，内部仍绿。
    both = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<rect x="4" y="4" width="24" height="24" fill="#00ff00" fill-opacity="0.5" '
        b'stroke="#ff0000" stroke-width="4" stroke-opacity="0.5"/></svg>',
        64,
    )
    assert both.getpixel((32, 32)) == (0, 255, 0, 128)
    border = both.getpixel((8, 32))
    assert border[0] > 140 and border[1] > 70 and 150 <= border[3] <= 220
    # fill-opacity=0 不绘制填充（只剩描边）；stroke-opacity=0 不绘制描边（只剩填充）。
    fill_zero = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<rect x="4" y="4" width="24" height="24" fill="#f00" fill-opacity="0" '
        b'stroke="#0f0" stroke-width="4"/></svg>',
        64,
    )
    assert _alpha(fill_zero, 32, 32) == 0
    assert fill_zero.getpixel((8, 32))[:3] == (0, 255, 0)
    stroke_zero = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<rect x="4" y="4" width="24" height="24" fill="#00f" stroke="#0f0" '
        b'stroke-width="8" stroke-opacity="0"/></svg>',
        64,
    )
    assert stroke_zero.getpixel((32, 32)) == (0, 0, 255, 255)
    # 在填充边缘内侧取样（边缘像素本身带抗锯齿透明度），且不为绿色描边。
    edge = stroke_zero.getpixel((8, 32))
    assert edge[:3] == (0, 0, 255) and edge[3] >= 240
    assert stroke_zero.getpixel((12, 32))[:3] == (0, 0, 255)
    # evenodd 半透明多轮廓：内孔真正透明，环区 alpha 半透明且颜色保留。
    hole = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<path fill-rule="evenodd" fill="#f00" fill-opacity="0.5" '
        b'd="M2 2 H30 V30 H2 Z M10 10 V22 H22 V10 Z"/></svg>',
        64,
    )
    assert hole.getpixel((32, 32)) == (0, 0, 0, 0)
    assert hole.getpixel((10, 32)) == (255, 0, 0, 128)
    # 半透明描边的 miter/bevel 与自定义 square linecap 保持 alpha。
    custom = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<path d="M10 16 H22" fill="none" stroke="#f00" stroke-width="4" '
        b'stroke-linejoin="miter" stroke-linecap="square" stroke-opacity="0.5"/></svg>',
        64,
    )
    # 半透明红色通过独立 RGBA 图层绘制：中心 alpha≈128，方帽外延端点(17)仍半透明。
    assert 95 <= _alpha(custom, 17, 32) <= 150 and 95 <= _alpha(custom, 32, 32) <= 150
    # 变换组合下透明度仍混合；非法透明度值与组级 opacity 拒绝。
    combined = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<g transform="translate(4 0) scale(0.5)"><rect x="4" y="4" width="24" height="24" '
        b'fill="#f00" fill-opacity="0.5"/></g></svg>',
        64,
    )
    assert combined.getpixel((24, 24)) == (255, 0, 0, 128)
    assert 100 <= _alpha(combined, 24, 24) <= 150
    for bad in (
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" fill="#f00" fill-opacity="1.1"/></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" stroke="#f00" stroke-opacity="-0.2"/></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" fill="#f00" fill-opacity="abc"/></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><g opacity="0.5"><rect width="32" height="32" fill="#f00"/></g></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" fill="#f00" fill-opacity="0" stroke="#0f0" stroke-opacity="0" stroke-width="4"/></svg>',
    ):
        with pytest.raises(ValueError):
            rasterize_svg_icon(bad, 32)


def test_svg_nonzero_multiple_contours_overlaps_single_star_and_open_paths() -> None:
    """nonzero：自相交星形、同向/反向轮廓、重叠并集、开放子路径隐式闭合、evenodd 回归。"""
    star = "M16 2 L29 27 L2 11 L30 11 L3 27 Z"
    nonzero_star = _rgba(
        (
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
            f'<path d="{star}" fill="#f00" fill-rule="nonzero"/></svg>'
        ).encode(),
        64,
    )
    evenodd_star = _rgba(
        (
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
            f'<path d="{star}" fill="#f00" fill-rule="evenodd"/></svg>'
        ).encode(),
        64,
    )
    # 五角星中心 winding=2：nonzero 填充，evenodd 镂空；尖端两者都填充。
    assert _alpha(nonzero_star, 32, 32) == 255
    assert _alpha(evenodd_star, 32, 32) == 0
    assert _alpha(nonzero_star, 32, 8) > 200 and _alpha(evenodd_star, 32, 8) > 200
    # 同向重叠轮廓 winding=2 填充；反向内轮廓 winding=0 镂空。
    same = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<path d="M2 2 H30 V30 H2 Z M10 10 H22 V22 H10 Z" fill="#00f"/></svg>',
        64,
    )
    opposite = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<path d="M2 2 H30 V30 H2 Z M10 10 V22 H22 V10 Z" fill="#00f"/></svg>',
        64,
    )
    assert _alpha(same, 32, 32) == 255 and _alpha(opposite, 32, 32) == 0
    assert _alpha(opposite, 10, 32) == 255
    # 两个反向重叠轮廓：重叠区镂空，各自非重叠区保留。
    overlap = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<path d="M2 12 H20 V20 H2 Z M12 6 V14 H22 V6 Z" fill-rule="nonzero" fill="#0f0"/></svg>',
        64,
    )
    assert _alpha(overlap, 30, 26) == 0  # 重叠区域：两个相反方向轮廓环绕数抵消
    assert _alpha(overlap, 8, 28) == 255 and _alpha(overlap, 40, 18) == 255
    # 同向重叠轮廓并集不产生错误镂空。
    union = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<path d="M2 12 H20 V20 H2 Z M12 6 H22 V14 H12 Z" fill="#0f0"/></svg>',
        64,
    )
    assert _alpha(union, 34, 28) == 255 and _alpha(union, 8, 28) == 255 and _alpha(union, 40, 18) == 255
    # 开放子路径按填充规则隐式闭合；仅描边多轮廓不填充内部。
    open_path = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<path d="M4 4 H28 V28 H4" fill="#f00"/></svg>',
        64,
    )
    assert _alpha(open_path, 32, 32) == 255
    stroke_only = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<path d="M2 2 H30 V30 H2 Z M10 10 V22 H22 V10 Z" fill="none" stroke="#f00" stroke-width="2"/></svg>',
        64,
    )
    assert _alpha(stroke_only, 32, 32) == 0 and _alpha(stroke_only, 4, 32) == 255
    # 单轮廓半透明 nonzero/evenodd 回归；大点数路径在预算内完成。
    triangle = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<path d="M2 28 L16 4 L30 28 Z" fill="#f00" fill-opacity="0.5"/></svg>',
        64,
    )
    assert triangle.getpixel((32, 44)) == (255, 0, 0, 128)
    # evenodd 三轮廓三层交替：外填充、中孔、内填充。
    three = _rgba(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        b'<path fill-rule="evenodd" d="M1 1 H31 V31 H1 Z M6 6 V26 H26 V6 Z M11 11 H21 V21 H11 Z" fill="#00f"/></svg>',
        64,
    )
    assert _alpha(three, 32, 32) == 255 and _alpha(three, 16, 32) == 0 and _alpha(three, 6, 32) == 255
