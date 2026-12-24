"""R04 发现结果历史快照的请求与持久化模型。"""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.catalog import Input, Website
from app.services.address import normalize_url

MAX_DISCOVERY_ROWS = 100
DiscoveryStatus = Literal["ready", "exists", "trash"]
ResultStatus = Literal["queued", "running", "succeeded", "failed", "skipped"]


class DiscoveryRow(Input):
    """提交时冻结的发现结果行，只保存页面已核对的展示字段。"""

    url: Annotated[str, Field(max_length=4096)]
    name: str = Field(default="", max_length=160)
    description: str = Field(default="", max_length=2000)
    type: str = Field(default="", max_length=60)
    category_id: str = Field(default="", max_length=36)
    category: str = Field(default="", max_length=60)
    status: DiscoveryStatus
    reason: str = Field(default="", max_length=240)
    owner: str = Field(default="", max_length=100)
    contact: str = Field(default="", max_length=200)
    selected: bool = False

    @field_validator("url")
    @classmethod
    def validate_address(cls, value: str) -> str:
        return normalize_url(value)

    @field_validator("category_id")
    @classmethod
    def canonical_category(cls, value: str) -> str:
        if not value:
            return ""
        try:
            return str(UUID(value)).lower()
        except ValueError as error:
            raise ValueError("分类编号格式不正确") from error


class DiscoverySnapshot(Input):
    """一次确认收录的发现结果快照；勾选行与提交条目必须一一对应。"""

    rows: list[DiscoveryRow] = Field(min_length=1, max_length=MAX_DISCOVERY_ROWS)

    @model_validator(mode="after")
    def selected_rows(self) -> Self:
        urls = [row.url for row in self.rows]
        if len(set(urls)) != len(urls):
            raise ValueError("发现历史网址不能重复")
        if not any(row.selected for row in self.rows):
            raise ValueError("发现历史至少需要一个已提交条目")
        return self


class DiscoveryRetryItem(Website):
    """修正后的失败项；展示字段用于更新新批次快照。"""

    type: str = Field(default="", max_length=60)
    reason: str = Field(default="", max_length=240)
    category: str = Field(default="", max_length=60)


class DiscoveryRetry(Input):
    """仅允许修正失败项后重试原失败条目，不接受新增网址。"""

    items: list[DiscoveryRetryItem] = Field(min_length=1, max_length=MAX_DISCOVERY_ROWS)

    @model_validator(mode="after")
    def unique_urls(self) -> Self:
        if len({item.url for item in self.items}) != len(self.items):
            raise ValueError("重试网址不能重复")
        return self


class DiscoveryResult(BaseModel):
    """由任务检查点写入的逐条处理结果。"""

    model_config = ConfigDict(extra="forbid")
    status: ResultStatus
    message: str = Field(default="", max_length=240)
    finished_at: str | None = None


class StoredDiscoveryRow(DiscoveryRow):
    """持久化行在快照字段之外只附带处理结果。"""

    result: DiscoveryResult | None = None


class StoredDiscoveryDocument(BaseModel):
    """单个历史批次的持久化文档，读取时严格校验。"""

    model_config = ConfigDict(extra="forbid")
    version: Literal[1] = 1
    rows: list[StoredDiscoveryRow] = Field(min_length=1, max_length=MAX_DISCOVERY_ROWS)
