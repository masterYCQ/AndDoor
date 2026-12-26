"""按 UTC 小时汇总团队访问。范围查询不加载网站正文和图标。"""

from collections.abc import AsyncGenerator

from sqlalchemy import case, func, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.catalog import hours, sites
from app.repositories.recycle import archive


async def totals(db: AsyncSession, boundaries: dict[str, str], end: str) -> dict[str, int]:
    """同一查询统计在册及已归档访问，归档事务前后均只计一次。"""
    combined = union_all(
        select(hours.c.hour, hours.c.visits), select(archive.c.hour, archive.c.visits)
    ).subquery()
    result = await db.execute(
        select(
            func.coalesce(func.sum(combined.c.visits), 0).label("total"),
            *[
                func.coalesce(
                    func.sum(case((combined.c.hour >= start, combined.c.visits), else_=0)), 0
                ).label(label)
                for label, start in boundaries.items()
            ],
        ).where(combined.c.hour < end)
    )
    return {key: int(value) for key, value in result.mappings().one().items()}


async def hourly_totals(
    db: AsyncSession, start: str, end: str, category: str | None, website: str | None
) -> AsyncGenerator[tuple[str, int]]:
    """按小时顺序分批读取，分类及单站只计当前正常目录。"""
    current = select(hours.c.hour, hours.c.visits).where(hours.c.hour >= start, hours.c.hour < end)
    if category or website:
        current = current.join_from(hours, sites, sites.c.id == hours.c.site_id).where(
            sites.c.deleted_at.is_(None)
        )
        if category:
            current = current.where(sites.c.category_id == category)
        if website:
            current = current.where(sites.c.id == website)
        source = current.subquery()
    else:
        historical = select(archive.c.hour, archive.c.visits).where(
            archive.c.hour >= start, archive.c.hour < end
        )
        source = union_all(current, historical).subquery()
    query = (
        select(source.c.hour, func.sum(source.c.visits))
        .group_by(source.c.hour)
        .order_by(source.c.hour)
        .execution_options(yield_per=512)
    )
    rows = await db.stream(query)
    try:
        async for hour, count in rows:
            yield str(hour), int(count)
    finally:
        await rows.close()


async def growth_rows(
    db: AsyncSession, since: str, split: str, until: str, category: str | None, limit: int
) -> list[dict[str, str | int]]:
    """一次分组比较相邻周期，只列仍在目录中的正增长网站。"""
    current = func.sum(case((hours.c.hour >= split, hours.c.visits), else_=0))
    previous = func.sum(case((hours.c.hour < split, hours.c.visits), else_=0))
    increase = current - previous
    query = (
        select(sites.c.id, current, previous)
        .join_from(sites, hours, hours.c.site_id == sites.c.id)
        .where(sites.c.deleted_at.is_(None), hours.c.hour >= since, hours.c.hour < until)
        .group_by(sites.c.id)
        .having(increase > 0)
        .order_by(increase.desc(), current.desc(), sites.c.id)
        .limit(limit)
    )
    if category:
        query = query.where(sites.c.category_id == category)
    return [
        {"id": str(site), "current": int(count), "previous": int(before)}
        for site, count, before in await db.execute(query)
    ]


async def website_metrics(db: AsyncSession, identifier: str) -> dict[str, int | str | None] | None:
    """对全部在册网站排名后再取目标站，累计零访问不参与排名。"""
    ranked = (
        select(
            sites.c.id,
            sites.c.visit_count,
            sites.c.last_visit,
            func.row_number()
            .over(order_by=(sites.c.visit_count.desc(), sites.c.last_visit.desc(), sites.c.id))
            .label("ranking"),
        )
        .where(sites.c.deleted_at.is_(None))
        .subquery()
    )
    row = (await db.execute(select(ranked).where(ranked.c.id == identifier))).first()
    if not row:
        return None
    return {
        "total": int(row.visit_count),
        "last": row.last_visit or None,
        "rank": int(row.ranking) if row.visit_count else None,
    }


async def category_totals(
    db: AsyncSession, since: str, split: str, until: str
) -> list[dict[str, int | str]]:
    """先按网站聚合，再一次窗口查询取分类总数和区间冠军，零流量由目录补齐。"""
    current = func.sum(case((hours.c.hour >= split, hours.c.visits), else_=0))
    previous = func.sum(case((hours.c.hour < split, hours.c.visits), else_=0))
    grouped = (
        select(
            sites.c.category_id,
            sites.c.id,
            sites.c.last_visit,
            current.label("current_count"),
            previous.label("previous_count"),
        )
        .join_from(sites, hours, hours.c.site_id == sites.c.id)
        .where(sites.c.deleted_at.is_(None), hours.c.hour >= since, hours.c.hour < until)
        .group_by(sites.c.category_id, sites.c.id, sites.c.last_visit)
        .subquery()
    )
    c = grouped.c
    ranked = select(
        c.category_id,
        c.id,
        c.current_count,
        func.sum(c.current_count).over(partition_by=c.category_id).label("visits"),
        func.sum(c.previous_count).over(partition_by=c.category_id).label("prior"),
        func.row_number()
        .over(
            partition_by=c.category_id, order_by=(c.current_count.desc(), c.last_visit.desc(), c.id)
        )
        .label("ranking"),
    ).subquery()
    rows = await db.execute(select(ranked).where(ranked.c.ranking == 1))
    return [
        {
            "id": str(row.category_id),
            "visits": int(row.visits),
            "previous": int(row.prior),
            "leader": str(row.id) if row.current_count else "",
            "top": int(row.current_count),
        }
        for row in rows
    ]


async def inactive_ids(db: AsyncSession, cutoff: str, collection_cutoff: str) -> list[str]:
    """查询达到未访问阈值的在册网站。UUID v7 的前 48 位保存收录毫秒时间。"""
    last_visit = sites.c.last_visit
    identifier = sites.c.id
    rows = await db.scalars(
        select(identifier)
        .where(
            sites.c.deleted_at.is_(None),
            ((sites.c.visit_count > 0) & (last_visit != "") & (last_visit <= cutoff))
            | (
                (sites.c.visit_count == 0)
                & (func.substr(identifier, 15, 1) == "7")
                & (func.substr(identifier, 1, 13) <= collection_cutoff)
            ),
        )
        .order_by(sites.c.last_visit, sites.c.id)
    )
    return [str(identifier) for identifier in rows]
