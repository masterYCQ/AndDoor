"""运行日志等级、轮转、压缩与保留期配置，以及页面/导出共用的脱敏响应模型。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
LogRotation = Literal["size", "date"]
LogCompression = Literal["zip", "gz", "none"]
LogLevelValue = Literal["debug", "info", "warning", "error", "critical"]


class RuntimeLogSettings(BaseModel):
    """可由管理中心调整的运行日志策略，默认值安全且范围明确。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    level: LogLevel = "INFO"
    rotation: LogRotation = "size"
    max_size_mb: int = Field(default=20, ge=1, le=1024)
    retention_days: int = Field(default=14, ge=1, le=365)
    compression: LogCompression = "zip"


class RuntimeLogConfig(RuntimeLogSettings):
    """共享配置文档以版本号保护并发保存，版本零代表尚未保存。"""

    version: int = Field(ge=0)


class RuntimeLogEntry(BaseModel):
    """页面与导出使用的单条脱敏运行日志。"""

    time: str
    level: LogLevelValue
    module: str
    event: str
    message: str
    request_id: str | None = None
    task_id: str | None = None
    error_type: str = ""
    duration_ms: int | None = None


class RuntimeLogGroup(BaseModel):
    """按错误类型聚合的重复异常。"""

    error_type: str
    count: int
    last_at: str


class RuntimeLogStorage(BaseModel):
    """日志目录空间占用摘要，不返回路径或文件内容。"""

    total_bytes: int
    files: int
    active_bytes: int
    archive_bytes: int
    archives: int
    oldest_archive: str | None = None
    state: Literal["ok", "degraded"]
    message: str = ""


class RuntimeLogPolicy(RuntimeLogSettings):
    """当前生效策略。"""

    version: int


class RuntimeLogDefaults(RuntimeLogSettings):
    """部署环境提供的默认策略。"""


class RuntimeLogView(BaseModel):
    """当前共享策略及部署默认值。"""

    policy: RuntimeLogPolicy
    defaults: RuntimeLogDefaults
    state: Literal["ok", "degraded"]
    message: str = ""


class RuntimeLogPage(BaseModel):
    """分页日志与空间、错误聚合、当前策略。"""

    items: list[RuntimeLogEntry]
    total: int
    page: int
    page_size: int
    more: bool
    truncated: bool
    storage: RuntimeLogStorage
    policy: RuntimeLogPolicy
    error_groups: list[RuntimeLogGroup]


class RuntimeLogMaintenance(BaseModel):
    """手动轮转或清理，不提供任何原始文件下载。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["rotate", "cleanup"]


class RuntimeLogMaintenanceResult(BaseModel):
    """维护操作结果摘要。"""

    action: Literal["rotate", "cleanup"]
    rotated: bool = False
    deleted: int = 0
    freed_bytes: int = 0
    storage: RuntimeLogStorage
