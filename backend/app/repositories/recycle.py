"""回收站清理与到期记录查询。"""

from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.catalog import hours, relation, sites, state

expired = relation("expired_sites", "id")
archive = relation("archived_visits", "site_id hour visits")
runs = relation("cleanup_state", "schedule scheduled_at status processed")


async def lock_catalog(db: AsyncSession) -> None:
    """与恢复、编辑使用相同的目录写锁，不提前递增版本。"""
    await db.execute(update(state).where(state.c.id == 1).values(version=state.c.version))


async def candidates(db: AsyncSession, cutoff: str, limit: int) -> list[tuple[str, str]]:
    """通过删除时间索引限制每批的读取范围。"""
    rows = await db.execute(
        select(sites.c.id, sites.c.deleted_at)
        .where(sites.c.deleted_at <= cutoff)
        .order_by(sites.c.deleted_at, sites.c.id)
        .limit(limit)
    )
    return [(row.id, row.deleted_at) for row in rows]


async def expire(db: AsyncSession, ids: list[str], cutoff: str) -> None:
    """归档小时计数后解除外键，任意一步失败由调用方回滚。"""
    await db.execute(insert(expired), [{"id": site} for site in ids])
    match = hours.c.site_id.in_(ids)
    await db.execute(
        insert(archive).from_select(["site_id", "hour", "visits"], select(hours).where(match))
    )
    await db.execute(delete(hours).where(match))
    removed = await db.scalars(
        delete(sites).where(sites.c.id.in_(ids), sites.c.deleted_at <= cutoff).returning(sites.c.id)
    )
    if set(removed) != set(ids):
        raise RuntimeError("到期范围变化，已中止清理")


async def expired_ids(db: AsyncSession, after: str, limit: int) -> list[str]:
    """按稳定游标分页返回已清理标识，不收集浏览器的个人列表。"""
    return list(
        await db.scalars(
            select(expired.c.id).where(expired.c.id > after).order_by(expired.c.id).limit(limit)
        )
    )
