from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.services.address import normalize_url


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Preview(Input):
    urls: list[Annotated[str, Field(max_length=4096)]] = Field(min_length=1, max_length=100)


class Category(Input):
    name: str = Field(min_length=1, max_length=60)


class Version(Input):
    version: int = Field(ge=1, strict=True)


class CatalogVersion(Input):
    version: int = Field(ge=0, strict=True)


class CategoryRename(Category, CatalogVersion):
    """重命名时核对读到的共享目录版本。"""


class CategoryOrder(CatalogVersion):
    ids: list[UUID] = Field(min_length=1, max_length=10000)


class AddressInput(Input):
    """录入和预览共用的网址校验入口。"""

    url: Annotated[str, Field(max_length=4096)]

    @field_validator("url")
    @classmethod
    def validate_address(cls, value: str) -> str:
        return normalize_url(value)


class Inspect(AddressInput):
    """只读获取待录入网址的公开信息，不写入目录。"""


class Website(AddressInput):
    name: str = Field(default="", max_length=160)
    description: str = Field(default="", max_length=2000)
    owner: str = Field(default="", max_length=100)
    contact: str = Field(default="", max_length=200)
    category_id: UUID = UUID("00000000-0000-7000-8000-000000000001")


class Replacement(Website, Version):
    """编辑表单完整替换可编辑字段。"""
