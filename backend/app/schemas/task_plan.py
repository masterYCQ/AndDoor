from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

PlanKind = Literal["refresh", "cover", "integrity", "backup", "thumbnails", "cleanup"]
PLAN_KINDS: tuple[PlanKind, ...] = (
    "refresh", "cover", "integrity", "backup", "thumbnails", "cleanup",
)
MAX_PLANS = 20


class TaskPlan(BaseModel):
    """共享任务计划，按北京时间触发，每次触发冻结当时目录目标。"""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    id: str = Field(min_length=36, max_length=36)
    name: str = Field(min_length=1, max_length=60)
    kind: PlanKind
    enabled: bool = True
    time: str = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    frequency: Literal["daily", "weekly", "monthly", "interval", "cron"] = "daily"
    weekday: int = Field(default=1, ge=1, le=7)
    month_day: int = Field(default=1, ge=1, le=31)
    interval_minutes: int = Field(default=1440, ge=1, le=43200)
    cron_expression: str = Field(default="", max_length=120, pattern=r"^[a-zA-Z0-9*/, \-]*$")
    catch_up_minutes: int = Field(default=0, ge=0, le=60)

    @field_validator("id")
    @classmethod
    def lower_identifier(cls, value: str) -> str:
        return value.lower()

    @model_validator(mode="after")
    def canonical(self) -> Self:
        if str(UUID(self.id)) != self.id:
            raise ValueError("任务计划编号格式不正确")
        if self.frequency == "cron" and len(self.cron_expression.split()) != 5:
            raise ValueError("Cron 表达式必须包含五段")
        return self


class TaskPlanDocument(BaseModel):
    """整个计划文档共用一个版本，避免并发覆盖其他成员的计划。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    version: int = Field(ge=0)
    plans: list[TaskPlan] = Field(default_factory=list, max_length=MAX_PLANS)

    @model_validator(mode="after")
    def unique_plans(self) -> Self:
        identifiers = [plan.id.lower() for plan in self.plans]
        names = [plan.name.casefold() for plan in self.plans]
        if len(set(identifiers)) != len(identifiers):
            raise ValueError("任务计划编号不能重复")
        if len(set(names)) != len(names):
            raise ValueError("任务计划名称不能重复")
        return self


class StoredTaskPlan(TaskPlan):
    """间隔起点、补偿生效时间和最近触发任务由服务端维护。"""

    interval_anchor: AwareDatetime | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    catch_up_since: AwareDatetime | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    last_task_id: str | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def validate_runtime(self) -> Self:
        if self.enabled and self.catch_up_minutes and self.catch_up_since is None:
            raise ValueError("补偿策略缺少生效时间")
        if self.frequency == "interval":
            anchor = self.interval_anchor
            if (
                anchor is None
                or anchor.second
                or anchor.microsecond
                or anchor.year < 1970
                or anchor.year > 9998
            ):
                raise ValueError("固定间隔计划缺少有效的整分钟起点")
        elif self.interval_anchor is not None:
            raise ValueError("仅固定间隔计划可以保存起点")
        if self.last_task_id is not None:
            try:
                UUID(self.last_task_id)
            except ValueError as error:
                raise ValueError("最近任务编号格式不正确") from error
        return self


class StoredTaskPlans(BaseModel):
    """持久化文档逐项校验运行字段。"""

    version: int = Field(ge=0)
    plans: list[StoredTaskPlan] = Field(default_factory=list, max_length=MAX_PLANS)

    @model_validator(mode="after")
    def unique_plans(self) -> Self:
        identifiers = [plan.id.lower() for plan in self.plans]
        names = [plan.name.casefold() for plan in self.plans]
        if len(set(identifiers)) != len(identifiers) or len(set(names)) != len(names):
            raise ValueError("任务计划编号或名称重复")
        return self
