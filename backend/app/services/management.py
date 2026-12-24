from datetime import UTC, datetime, timedelta, timezone
from typing import Any, Literal

from sqlalchemy import bindparam, case, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.catalog import catalog_state, categories, hours, popular_rows, sites, state
from app.repositories.settings import site_settings
from app.services.cache import BusinessCache
from app.services.errors import Conflict


async def reorder(db: AsyncSession, values: dict[str, Any]) -> None:
    """仅接收同一分类下的完整排列，不能通过拖拽改变置顶分组。"""
    if await db.scalar(select(state.c.version)) != values["version"] + 1:
        raise Conflict("VERSION_CONFLICT", "目录已变化，请刷新后重新排序")
    ids = values["ids"]
    rows = await db.execute(
        select(sites.c.id, sites.c.pinned)
        .where(sites.c.category_id == values["category_id"], sites.c.deleted_at.is_(None))
        .order_by(sites.c.position, sites.c.id.desc())
    )
    pins = dict(rows.tuples().all())
    if (
        len(pins) != len(ids)
        or set(ids) != pins.keys()
        or list(pins.values()) != [pins[k] for k in ids]
    ):
        raise Conflict("INVALID_ORDER", "只可在当前分类同一置顶分组内调整顺序")
    await db.execute(
        update(sites)
        .where(sites.c.id == bindparam("target_id"))
        .values(position=bindparam("rank_value")),
        [{"target_id": site, "rank_value": i + 1} for i, site in enumerate(ids)],
    )


async def batch_update(db: AsyncSession, values: dict[str, Any]) -> None:
    """持有共享写锁时一次校验选中行，任意一条失效则整批回滚。"""
    versions = {item["id"]: item["version"] for item in values["items"]}
    match = sites.c.id.in_(list(versions)) & sites.c.deleted_at.is_(None)
    rows = await db.execute(select(sites.c.id, sites.c.version).where(match))
    if dict(rows.tuples().all()) != versions:
        raise Conflict("VERSION_CONFLICT", "所选网站已变化，未写入任何修改，请刷新后重选")
    changes: dict[str, Any] = {
        k: values[k] for k in ("category_id", "contact", "owner") if k in values
    }
    if "category_id" in changes:
        if not await db.scalar(
            select(categories.c.id).where(categories.c.id == changes["category_id"])
        ):
            raise Conflict("CATEGORY_MISSING", "目标分类已失效")
        changes["position"] = case(
            (sites.c.category_id == changes["category_id"], sites.c.position), else_=0
        )
    if "pinned" in values:
        changes["pinned"] = int(values["pinned"])
    now = datetime.now(UTC).isoformat()
    if values["action"] == "delete":
        changes["deleted_at"] = now
    await db.execute(
        update(sites).where(match).values(**changes, version=sites.c.version + 1, updated_at=now)
    )


async def record_visit(db: AsyncSession, target: str) -> None:
    """访问只更新聚合，不使正在编辑的草稿失效。"""
    now = datetime.now(UTC)
    hour = now.replace(minute=0, second=0, microsecond=0).isoformat()
    changed = await db.scalar(
        update(sites)
        .where(sites.c.id == target, sites.c.deleted_at.is_(None))
        .values(visit_count=sites.c.visit_count + 1, last_visit=now.isoformat())
        .returning(sites.c.id)
    )
    if not changed:
        raise Conflict("WEBSITE_MISSING", "网站已不在目录中")
    row = await db.scalar(
        update(hours)
        .where(hours.c.site_id == target, hours.c.hour == hour)
        .values(visits=hours.c.visits + 1)
        .returning(hours.c.visits)
    )
    if row is None:
        await db.execute(insert(hours).values(site_id=target, hour=hour, visits=1))


RankingPeriod = Literal["today", "7d", "30d", "all"]
BUSINESS_ZONE = timezone(timedelta(hours=8))


def ranking_now() -> datetime:
    """统一使用服务端当前时刻计算榜单边界。"""
    return datetime.now(UTC)


async def popular_sites(
    db: AsyncSession, period: RankingPeriod, cache: BusinessCache
) -> dict[str, Any]:
    """含今日的自然日范围转为 UTC 整点，与访问写入格式一致。"""
    now = ranking_now()
    through = now.replace(minute=0, second=0, microsecond=0)
    start = None
    if period != "all":
        days = {"today": 1, "7d": 7, "30d": 30}[period]
        midnight = through.astimezone(BUSINESS_ZONE).replace(hour=0)
        start = (midnight - timedelta(days=days - 1)).astimezone(UTC).isoformat()
    summary = await catalog_state(db)
    _, policy = await site_settings(db)
    signature = (summary["version"], summary["visits"], through, policy.popular_limit)
    rows = await cache.read(
        period, signature, lambda: popular_rows(db, start, through.isoformat(), policy.popular_limit)
    )
    return {"period": period, "items": rows}
