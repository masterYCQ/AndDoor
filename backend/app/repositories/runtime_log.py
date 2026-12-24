"""持久化共享运行日志配置，独立于进入逻辑备份的共享业务设置。"""

from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories import service_state
from app.schemas.runtime_log import RuntimeLogConfig, RuntimeLogSettings

RUNTIME_LOG_KEY = "runtime-log"


async def read_config(db: AsyncSession, defaults: RuntimeLogSettings | None = None) -> RuntimeLogConfig:
    """缺失记录时返回版本零默认值，不写迁移回填。"""
    fallback = defaults or RuntimeLogSettings()
    row = await service_state.read(db, RUNTIME_LOG_KEY)
    if row is None:
        return RuntimeLogConfig(version=0, **fallback.model_dump())
    version, payload = row
    document = RuntimeLogConfig.model_validate_json(payload)
    if document.version != version:
        raise ValueError("运行日志配置版本不一致")
    return document


async def store_config(db: AsyncSession, change: RuntimeLogConfig) -> bool:
    """按版本条件替换整份配置，调用方已持有目录写锁。"""
    current = await read_config(db)
    if current.version != change.version:
        return False
    updated = RuntimeLogConfig(version=change.version + 1, **change.model_dump(exclude={"version"}))
    stored_version = None if change.version == 0 else change.version
    return await service_state.replace(db, RUNTIME_LOG_KEY, stored_version, updated.model_dump_json())
