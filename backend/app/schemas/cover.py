"""共享艺术封面配置。仅保存受限参数，禁止传入外部图片、样式或 SVG。"""

from typing import Annotated, Literal, get_args

from pydantic import Field, StrictBool

from app.schemas.catalog import Input, Version

CoverTemplate = Literal[
    "arch",
    "landscape",
    "geometry",
    "poster",
    "swiss",
    "liquid",
    "metal",
    "glass",
    "cube",
    "grain",
    "abstract",
    "grid",
]
TEMPLATES: tuple[CoverTemplate, ...] = get_args(CoverTemplate)


HexColor = Annotated[str, Field(pattern=r"^#[0-9a-fA-F]{6}$", max_length=7)]


class CoverPalette(Input):
    """仅允许不透明的 RGB 色值，避免把任意样式写入 SVG。"""

    ink: HexColor
    tone: HexColor
    light: HexColor
    accent: HexColor


class GeneratedCover(Input):
    """固定构图所需的所有输入，刷新网站信息时不改变已指定的图案。"""

    revision: Literal[1]
    template: CoverTemplate
    hue: int = Field(ge=0, le=359, strict=True)
    seed: int = Field(ge=0, le=4294967295, strict=True)
    initial: str = Field(min_length=1, max_length=4)
    locked: StrictBool
    palette: CoverPalette | None = Field(default=None, exclude_if=lambda value: value is None)


class CoverUpdate(Version):
    """显式传入空值恢复自动生成，提交时核对网站版本。"""

    cover: GeneratedCover | None
