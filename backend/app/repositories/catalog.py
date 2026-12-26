from typing import Any

from sqlalchemy import column, select, table, true, update
from sqlalchemy.ext.asyncio import AsyncSession


def relation(name: str, fields: str) -> Any:
    return table(name, *(column(key) for key in fields.split()))


sites = relation(
    "websites",
    "id url url_key name description owner contact category_id version deleted_at "
    "position pinned updated_at icon cover cover_image cover_source visit_count last_visit "
    "manual_name manual_description pinyin initials",
)
hours = relation("hourly_visits", "site_id hour visits")
categories = relation("categories", "id name builtin position")
operations = relation("operations", "key_id fingerprint result_id")
state = relation("catalog_state", "id version")


async def search_rows(db: AsyncSession, limit: int) -> tuple[int, list[dict[str, str]]]:
    """仅投影正常网站的检索字段，不读取图标和回收站。"""
    version = await db.scalar(select(state.c.version))
    rows = await db.execute(
        select(
            sites.c.id,
            sites.c.name,
            sites.c.url,
            sites.c.description,
            sites.c.owner,
            sites.c.contact,
            sites.c.pinyin,
            sites.c.initials,
            categories.c.name.label("category"),
        )
        .join_from(sites, categories, sites.c.category_id == categories.c.id)
        .where(sites.c.deleted_at.is_(None))
        .limit(limit)
    )
    if version is None:
        raise RuntimeError('目录版本缺失')
    return int(version), [dict(row) for row in rows.mappings()]


async def advance(db: AsyncSession) -> None:
    """以目录版本行串行化低并发写入，回滚时版本一起撤销。"""
    await db.execute(update(state).where(state.c.id == 1).values(version=state.c.version + 1))


async def directory_version(db: AsyncSession) -> int:
    """读取唯一的目录版本。"""
    return int((await db.execute(select(state.c.version))).scalar_one())


async def category_rows(db: AsyncSession) -> list[dict[str, Any]]:
    """按共享顺序读取分类。"""
    groups = await db.execute(
        select(categories.c.id, categories.c.name, categories.c.builtin).order_by(
            categories.c.position, categories.c.id
        )
    )
    return [dict(row) for row in groups.mappings()]


async def catalog(
    db: AsyncSession, page: int, size: int, deleted_only: bool = False
) -> dict[str, Any]:
    from sqlalchemy import func

    condition = sites.c.deleted_at.is_not(None) if deleted_only else true()
    total = await db.scalar(select(func.count()).select_from(sites).where(condition))
    fields = [
        field
        for field in sites.c
        if field.name not in {"url_key", "manual_name", "manual_description", "last_visit"}
    ]
    result = await db.execute(
        select(*fields)
        .where(condition)
        .order_by(sites.c.id.desc())
        .offset((page - 1) * size)
        .limit(size)
    )
    return {
        "total": total,
        "page": page,
        "page_size": size,
        "items": [dict(row) for row in result.mappings()],
    }


async def popular_rows(
    db: AsyncSession, start: str | None, through: str, limit: int,
    category: str | None = None, website: str | None = None,
) -> list[dict[str, Any]]:
    """按 UTC 小时范围聚合，全部历史直接读取累计值。"""
    from sqlalchemy import func

    visits = sites.c.visit_count
    if start is not None:
        period = (
            select(hours.c.site_id, func.sum(hours.c.visits).label("total"))
            .where(hours.c.hour.between(start, through))
            .group_by(hours.c.site_id)
            .subquery()
        )
        visits = period.c.total
    query = select(sites.c.id, visits.label("visits"), sites.c.last_visit).select_from(sites)
    if start is not None:
        query = query.join(period, period.c.site_id == sites.c.id)
    if category:
        query = query.where(sites.c.category_id == category)
    if website:
        query = query.where(sites.c.id == website)
    rows = await db.execute(
        query.where(sites.c.deleted_at.is_(None), visits > 0)
        .order_by(visits.desc(), sites.c.last_visit.desc(), sites.c.id)
        .limit(limit)
    )
    return [{"id": row.id, "visits": int(row.visits), "last_visit": row.last_visit} for row in rows]


async def catalog_state(db: AsyncSession) -> dict[str, int]:
    """单条查询同时核对结构版本和不会推进该版本的访问计数。"""
    from sqlalchemy import func

    version = select(state.c.version).where(state.c.id == 1).scalar_subquery()
    result = await db.execute(
        select(
            version.label("version"),
            func.count(sites.c.id).label("total"),
            func.count(sites.c.deleted_at).label("deleted"),
            func.coalesce(func.sum(sites.c.visit_count), 0).label("visits"),
        )
    )
    return {key: int(value) for key, value in result.mappings().one().items()}
