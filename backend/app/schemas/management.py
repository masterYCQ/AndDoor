from typing import Literal, Self
from uuid import UUID

from pydantic import Field, StrictBool, model_validator

from app.schemas.catalog import CatalogVersion, Input, Version


class WebsiteOrder(CatalogVersion):
    category_id: UUID
    ids: list[UUID] = Field(min_length=1, max_length=10000)


class Selected(Version):
    id: UUID


class Batch(Input):
    items: list[Selected] = Field(min_length=1, max_length=500)
    action: Literal["update", "delete"]
    category_id: UUID | None = None
    pinned: StrictBool | None = None
    owner: str | None = Field(None, max_length=100)
    contact: str | None = Field(None, max_length=200)

    @model_validator(mode="after")
    def validate_changes(self) -> Self:
        if len({item.id for item in self.items}) != len(self.items):
            raise ValueError("不能重复选择同一网站")
        changes = self.model_fields_set - {"items", "action"}
        if bool(changes) != (self.action == "update") or any(
            getattr(self, k) is None for k in changes
        ):
            raise ValueError("请明确选择要修改的字段")
        return self
