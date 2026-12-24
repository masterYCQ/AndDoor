"""读写共享任务计划文档并查询触发时冻结的目标。"""

from typing import Any

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.catalog import sites
from app.repositories.files import files
from app.repositories.settings import settings
from app.repositories.tasks import tasks
from app.schemas.task_plan import StoredTaskPlan, StoredTaskPlans

PLANS_KEY = "task-plans"
# 与手动任务接口的单批目标上限一致，避免计划任务生成超出任务明细协议与界面校验的条目。
MAX_TARGETS = 500


async def read_document(db: AsyncSession) -> StoredTaskPlans:
    row = (await db.execute(select(settings).where(settings.c.key == PLANS_KEY))).one_or_none()
    if row is None:
        return StoredTaskPlans(version=0, plans=[])
    document = StoredTaskPlans.model_validate_json(row.payload)
    if document.version != row.version:
        raise ValueError("任务计划版本不一致")
    return document


async def write_document(db: AsyncSession, version: int, plans: list[StoredTaskPlan]) -> bool:
    """仅在版本匹配时替换整个文档，由服务层在目录写锁内调用。"""
    document = StoredTaskPlans(version=version + 1, plans=plans)
    if version == 0:
        await db.execute(
            insert(settings).values(
                key=PLANS_KEY, version=document.version, payload=document.model_dump_json()
            )
        )
        return True
    result = await db.scalar(
        update(settings)
        .where(settings.c.key == PLANS_KEY, settings.c.version == version)
        .values(version=document.version, payload=document.model_dump_json())
        .returning(settings.c.version)
    )
    return result is not None


async def active_site_targets(db: AsyncSession) -> list[tuple[str, int]]:
    rows = await db.execute(
        select(sites.c.id, sites.c.version)
        .where(sites.c.deleted_at.is_(None))
        .order_by(sites.c.id)
        .limit(MAX_TARGETS)
    )
    return [(str(identifier), int(version)) for identifier, version in rows]


async def cover_site_targets(db: AsyncSession) -> list[tuple[str, int]]:
    rows = await db.execute(
        select(sites.c.id, sites.c.version)
        .where(sites.c.deleted_at.is_(None), sites.c.cover_image.is_(None))
        .order_by(sites.c.id)
        .limit(MAX_TARGETS)
    )
    return [(str(identifier), int(version)) for identifier, version in rows]


async def image_file_ids(db: AsyncSession) -> list[str]:
    rows = await db.scalars(
        select(files.c.id)
        .where(files.c.media_type == "image/webp")
        .order_by(files.c.id)
        .limit(MAX_TARGETS)
    )
    return [str(identifier) for identifier in rows]


async def tasks_by_ids(db: AsyncSession, identifiers: list[str]) -> dict[str, dict[str, Any]]:
    if not identifiers:
        return {}
    rows = await db.execute(select(tasks).where(tasks.c.id.in_(identifiers)))
    return {str(row["id"]): dict(row) for row in rows.mappings()}
