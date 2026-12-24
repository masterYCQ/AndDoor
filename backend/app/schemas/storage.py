"""R27 存储状态、本地与 S3 间迁移及文件清理的请求与响应模型。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

StorageKind = Literal["local", "s3"]


class StorageMigrationCommand(BaseModel):
    """目标存储由服务端按部署配置解析，凭据不接受浏览器输入。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    target: StorageKind


class MigrationPayload(BaseModel):
    """迁移任务分项的不可变计划，保存在任务明细中不对外返回。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    source: StorageKind
    target: StorageKind
    file_ids: list[str] = Field(default_factory=list, max_length=500)
    final: bool = False


class StorageStatus(BaseModel):
    """当前生效存储与部署配置来源。"""

    active: StorageKind
    configured: StorageKind
    overridden: bool
    migrated_at: str | None = None


class FileCleanupReport(BaseModel):
    """最近一次定期检查与预览摘要。"""

    last_check_at: str | None = None
    unreferenced_count: int = 0
    unreferenced_bytes: int = 0
    expired_temp_count: int = 0
    expired_temp_bytes: int = 0
    expired_export_count: int = 0
    expired_export_bytes: int = 0


class FileCleanupConfig(BaseModel):
    """共享临时文件保留期设置及服务端维护的最近检查摘要。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    version: int = Field(ge=0)
    temp_retention_hours: int = Field(default=24, ge=1, le=720)
    report: FileCleanupReport = Field(default_factory=FileCleanupReport)


class FileCleanupUpdate(BaseModel):
    """仅允许调整保留小时数，检查摘要不可由浏览器写入。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    version: int = Field(ge=0)
    temp_retention_hours: int = Field(ge=1, le=720)


class FileCleanupPreview(BaseModel):
    """清理前预览：无引用文件与过期临时/导出文件的数量和预计释放空间。"""

    temp_retention_hours: int
    cutoff: str
    unreferenced_count: int
    unreferenced_bytes: int
    expired_temp_count: int
    expired_temp_bytes: int
    expired_export_count: int
    expired_export_bytes: int
    total_count: int
    total_bytes: int
    last_check_at: str | None = None


class FileCleanupCommand(BaseModel):
    """二次确认后清理预览范围内对象；未确认不执行。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    confirm: bool = False
    unreferenced: bool = True
    temporary: bool = True


class FileCleanupResult(BaseModel):
    """清理结果摘要，逐项计数便于核对。"""

    deleted_unreferenced: int = 0
    deleted_temp: int = 0
    deleted_exports: int = 0
    deleted_total: int = 0
    freed_bytes: int = 0
    failed: int = 0
    preview: FileCleanupPreview
