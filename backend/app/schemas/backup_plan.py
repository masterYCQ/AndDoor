from typing import Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator


class BackupPlan(BaseModel):
    """备份计划按北京时间执行，版本零代表尚未保存的默认计划。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    version: int = Field(ge=0)
    enabled: bool
    retention_days: int = Field(default=30, ge=1, le=3650)
    time: str = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    frequency: Literal["daily", "weekly", "monthly", "interval", "cron"] = "daily"
    weekday: int = Field(default=1, ge=1, le=7)
    month_day: int = Field(default=1, ge=1, le=31)
    interval_minutes: int = Field(default=1440, ge=1, le=43200)
    cron_expression: str = Field(default="", max_length=120, pattern=r"^[a-zA-Z0-9*/, \-]*$")
    catch_up_minutes: int = Field(default=0, ge=0, le=60)

    @model_validator(mode="after")
    def validate_expression(self) -> Self:
        if self.frequency == "cron" and len(self.cron_expression.split()) != 5:
            raise ValueError("Cron 表达式必须包含五段")
        return self


class StoredBackupPlan(BackupPlan):
    """间隔起点由服务端持久化，服务重启后继续沿用本次周期。"""

    interval_anchor: AwareDatetime | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    catch_up_since: AwareDatetime | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def validate_anchor(self) -> Self:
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
        return self


class BackupRecord(BaseModel):
    """备份标注不修改 ZIP 内容。"""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    version: int = Field(ge=0)
    locked: bool
    name: str = Field(max_length=100)
    note: str = Field(max_length=500)
