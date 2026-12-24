"""服务运行期状态与策略表：日志策略、当前主存储与文件清理配置，不进入共享逻辑备份。"""

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.catalog import relation

service_state = relation("service_state", "key version payload")


async def read(db: AsyncSession, key: str) -> tuple[int, str] | None:
    """读取一条服务状态；缺失返回 None。"""
    row = (await db.execute(select(service_state).where(service_state.c.key == key))).first()
    return (int(row.version), str(row.payload)) if row else None


async def replace(db: AsyncSession, key: str, version: int | None, payload: str) -> bool:
    """按版本条件写入或首次插入，调用方负责持有所需写锁。"""
    if version is None:
        existing = await db.scalar(select(service_state.c.version).where(service_state.c.key == key))
        if existing is not None:
            return False
        await db.execute(
            insert(service_state).values(key=key, version=1, payload=payload)
        )
        return True
    result = await db.scalar(
        update(service_state)
        .where(service_state.c.key == key, service_state.c.version == version)
        .values(version=version + 1, payload=payload)
        .returning(service_state.c.version)
    )
    return result is not None
