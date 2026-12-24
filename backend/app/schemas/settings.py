from base64 import b64decode
from binascii import Error as Base64Error

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

from app.schemas.classification import ClassificationRule

BRAND_SIDES = {"logo": 96, "favicon": 48}
OPTIONAL_SETTINGS = {"inactive_days", "classification_rules", *BRAND_SIDES}


class SiteSettings(BaseModel):
    """可通过共享页面调整的业务参数，禁止混入部署凭据。"""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    name: str = Field(default="任意门", min_length=1, max_length=60)
    english_name: str = Field(default="AnyDoor", min_length=1, max_length=60)
    description: str = Field(default="团队内部网站导航", max_length=240)
    footer: str = Field(default="", max_length=240)
    classification_rules: list[ClassificationRule] = Field(default_factory=list, max_length=30)
    logo: str = Field(default="", max_length=49152)
    favicon: str = Field(default="", max_length=12288)

    @field_validator("logo", "favicon")
    @classmethod
    def validate_brand(cls, value: str, info: ValidationInfo) -> str:
        """固定尺寸的 RGBA 像素无需解码外部图片，拒绝额外载荷和完全透明的标识。"""
        if not value:
            return value
        side = BRAND_SIDES[info.field_name or ""]
        if len(value) != side * side * 16 // 3:
            raise ValueError("站点标识尺寸不符")
        try:
            pixels = b64decode(value, validate=True)
        except (Base64Error, ValueError) as exc:
            raise ValueError("站点标识编码错误") from exc
        if len(pixels) != side * side * 4 or not any(pixels[3::4]):
            raise ValueError("站点标识像素无效")
        return value

    popular_limit: int = Field(default=10, ge=1, le=50)
    visit_interval: int = Field(default=30, ge=1, le=3600)
    inactive_days: int = Field(default=90, ge=1, le=3650)
    retention_days: int = Field(default=7, ge=1, le=3650)


class SettingsUpdate(BaseModel):
    """以完整表单覆盖当前版本；缩短保留期需要额外确认。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    version: int = Field(ge=1)
    settings: SiteSettings
    confirm_shorter_retention: bool = False

    @field_validator("settings")
    @classmethod
    def complete(cls, value: SiteSettings) -> SiteSettings:
        """拒绝缺字段的写入，避免默认值意外覆盖原设置。"""
        if set(SiteSettings.model_fields) - value.model_fields_set - OPTIONAL_SETTINGS:
            raise ValueError("请提交完整设置")
        return value
