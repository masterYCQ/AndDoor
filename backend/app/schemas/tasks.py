from datetime import date
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.catalog import Input, Version, Website
from app.schemas.discovery_history import DiscoverySnapshot
from app.schemas.management import Selected

TaskOrigin = Literal["unknown", "manual", "scheduled", "protection", "upload", "retry"]
TaskStatus = Literal[
    "queued",
    "running",
    "pausing",
    "paused",
    "cancelling",
    "cancelled",
    "succeeded",
    "partial",
    "failed",
    "interrupted",
]


class BackupTask(Input):
    """明确请求共享目录的完整逻辑备份。"""

    scope: Literal["full"]


class IntegrityTask(Input):
    """按文件编号顺序分批核验，不接受客户端文件路径。"""

    page: int = Field(ge=1, le=100000, strict=True)


class ThumbnailTask(Input):
    """按文件编号顺序分批重建缩略图，不接受客户端文件路径。"""

    page: int = Field(ge=1, le=100000, strict=True)


class ImportTask(Input):
    """只接收成员确认的条目，按单站规则规范化后排除批内重复。"""

    items: list[Website] = Field(min_length=1, max_length=100)
    # 发现结果确认收录时附带本次完整快照，仅用于查看追溯与导出，不进入目录。
    discovery: DiscoverySnapshot | None = None

    @model_validator(mode="after")
    def unique_urls(self) -> Self:
        if len({item.url for item in self.items}) != len(self.items):
            raise ValueError("导入网址不能重复")
        return self

    @model_validator(mode="after")
    def match_snapshot(self) -> Self:
        if self.discovery is None:
            return self
        selected = [row for row in self.discovery.rows if row.selected]
        if [row.url for row in selected] != [item.url for item in self.items]:
            raise ValueError("发现快照勾选项与提交条目不一致")
        for row, item in zip(selected, self.items, strict=True):
            expected = item.model_dump(mode="json")
            fields = ("name", "description", "owner", "contact", "category_id")
            if any(getattr(row, field) != expected[field] for field in fields):
                raise ValueError("发现快照字段与提交条目不一致")
            if row.status != "ready":
                raise ValueError("提交条目必须为未收录状态")
        return self


class RefreshTask(Input):
    """新建任务时冻结已选网站和内容版本，不接受任意外部地址。"""

    items: list[Selected] = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def unique_sites(self) -> Self:
        if len({item.id for item in self.items}) != len(self.items):
            raise ValueError("网站不能重复")
        return self


class CoverTask(RefreshTask):
    """明确区分封面生成与元数据刷新请求，避免跨操作复用幂等键。"""

    generate: Literal["cover"]


class TaskCleanup(Input):
    """只清理指定北京时间日期之前已结束的普通目录任务。"""

    finished_before: date


PolicyKind = Literal["refresh", "cover", "import", "integrity"]
POLICY_KINDS: tuple[PolicyKind, ...] = ("refresh", "cover", "import", "integrity")
MAX_TASK_CONCURRENCY = 4


class TaskKindPolicy(BaseModel):
    """单类目录任务的并发上限、执行时限与失败后的自动重试次数。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    concurrency: int = Field(default=1, ge=1, le=MAX_TASK_CONCURRENCY)
    timeout_seconds: int = Field(ge=2, le=600)
    retries: int = Field(ge=0, le=3)


class TaskPolicies(Input):
    """整个执行策略文档共用一个版本，缺项不得被静默补全。"""

    version: int = Field(ge=0)
    policies: dict[PolicyKind, TaskKindPolicy]

    @model_validator(mode="after")
    def complete(self) -> Self:
        if set(self.policies) != set(POLICY_KINDS):
            raise ValueError("必须完整配置每类可重试任务")
        return self


class TaskCommand(Version):
    """状态命令需以成员实际看到的版本为准。"""

    action: Literal["pause", "resume", "cancel", "retry", "recheck"]
