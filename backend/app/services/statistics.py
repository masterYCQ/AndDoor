"""R18 统计入口统一使用北京时间自然日，数据库保留 UTC 整点。"""

from contextlib import aclosing
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.catalog import catalog_state, popular_rows
from app.repositories.statistics import (
    category_totals,
    growth_rows,
    hourly_totals,
    totals,
    website_metrics,
)
from app.services import management
from app.services.cache import BusinessCache
from app.services.errors import Conflict

DAILY_RANK_LIMIT = 10
MAX_DAYS = 366
DAY = timedelta(days=1)


def midnight(day: date) -> str:
    """本地自然日零点转换为数据库可比较的 UTC 文本。"""
    return datetime.combine(day, time.min, management.BUSINESS_ZONE).astimezone(UTC).isoformat()


async def day_ranking(
    db: AsyncSession, day: date, category: str | None, website: str | None
) -> list[dict[str, Any]]:
    """日历钻取按北京时间当天 0 至 23 时统计，排名只展示正常网站。"""
    through = datetime.fromisoformat(midnight(day)) + timedelta(hours=23)
    return await popular_rows(
        db, midnight(day), through.isoformat(), DAILY_RANK_LIMIT, category, website
    )


async def overview(
    db: AsyncSession, cache: BusinessCache | None = None
) -> dict[str, Any]:
    """首页和统计中心共用汇总值，昨日不含今日；可按目录版本与访问总数复用。"""
    now = management.ranking_now()
    today = now.astimezone(management.BUSINESS_ZONE).date()

    async def load() -> dict[str, Any]:
        starts = {
            key: midnight(today - offset * DAY)
            for key, offset in (("today", 0), ("two_days", 1), ("week", 6), ("month", 29))
        }
        counts = await totals(db, starts, midnight(today + DAY))
        counts["yesterday"] = counts.pop("two_days") - counts["today"]
        return {"day": today.isoformat(), **counts}

    if cache is None:
        return await load()
    summary = await catalog_state(db)
    signature = (summary["version"], summary["visits"], today.isoformat())
    return await cache.read("overview", signature, load)


def period_days(start: date, end: date) -> int:
    """统一校验趋势及分类分析的北京时间区间。"""
    days = (end - start).days + 1
    today = management.ranking_now().astimezone(management.BUSINESS_ZONE).date()
    if days < 1 or days > MAX_DAYS or start.year < 1970 or end > today:
        raise Conflict("INVALID_PERIOD", "请选择截至今天、最长 366 天的有效日期范围")
    return days


async def category_analysis(db: AsyncSession, start: date, end: date) -> list[dict[str, int | str]]:
    """与趋势使用相同的相邻等长周期。"""
    days = period_days(start, end)
    return await category_totals(
        db, midnight(start - days * DAY), midnight(start), midnight(end + DAY)
    )


async def trend(
    db: AsyncSession,
    start: date,
    end: date,
    category: str | None,
    website: str | None,
    *,
    growth: bool = False,
    hourly: bool = False,
    all_history: bool = False,
) -> dict[str, Any]:
    """全历史由实际首个访问日决定起点，自定义查询仍限制在 366 天内。"""
    days = period_days(end, end) if all_history else period_days(start, end)
    lower = date(1970, 1, 1) if all_history else start - days * DAY
    upper = midnight(end + DAY)
    async with aclosing(hourly_totals(db, midnight(lower), upper, category, website)) as rows:
        first = await anext(rows, None)
        if all_history:
            start = (
                datetime.fromisoformat(first[0]).astimezone(management.BUSINESS_ZONE).date()
                if first is not None
                else end
            )
            days = (end - start).days + 1
            if hourly and days > MAX_DAYS:
                raise Conflict(
                    "INVALID_PERIOD",
                    "超过 366 天的全部历史请按天、周或月汇总，查看小时明细请缩短范围",
                )
        daily = [0] * days
        previous = [0] * days
        heat = [[0] * 24 for _ in range(7)]
        # 与每日汇总共享同一次查询，前半段为上期，后半段为本期。
        series = [0] * (days * 48) if hourly else []
        row = first
        while row is not None:
            stamp, count = row
            local = datetime.fromisoformat(stamp).astimezone(management.BUSINESS_ZONE)
            index = (local.date() - start).days
            if hourly:
                series[(index + days) * 24 + local.hour] += count
            if index < 0:
                previous[index + days] += count
            else:
                daily[index] += count
                heat[local.weekday()][local.hour] += count
            row = await anext(rows, None)
    ranking: dict[str, Any] = {}
    if hourly:
        ranking["previous_hourly"] = series[: days * 24]
        ranking["hourly"] = series[days * 24 :]
    if growth and not website:
        ranking["growth"] = await growth_rows(
            db,
            midnight(start - days * DAY),
            midnight(start),
            midnight(end + DAY),
            category,
            DAILY_RANK_LIMIT,
        )
    return {
        **ranking,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "daily": daily,
        "previous": previous,
        "heat": heat,
    }


async def website_statistics(db: AsyncSession, identifier: str) -> dict[str, Any] | None:
    """一次小时聚合覆盖近 30 天、上一等长周期及完整时段分布。"""
    info = await website_metrics(db, identifier)
    if info is None:
        return None
    today = management.ranking_now().astimezone(management.BUSINESS_ZONE).date()
    report = await trend(db, today - 29 * DAY, today, None, identifier)
    return {"id": identifier, **info, **report}


async def inactive_sites(db: AsyncSession) -> dict[str, Any]:
    """按最后团队访问时间判定，从未访问时使用收录时间。"""
    from app.repositories.settings import site_settings
    from app.repositories.statistics import inactive_ids

    revision, policy = await site_settings(db)
    cutoff = management.ranking_now().astimezone(UTC) - timedelta(days=policy.inactive_days)
    timestamp = f"{int(cutoff.timestamp() * 1000):012x}"
    collection_cutoff = f"{timestamp[:8]}-{timestamp[8:]}"
    identifiers = await inactive_ids(db, cutoff.isoformat(), collection_cutoff)
    return {"version": revision, "days": policy.inactive_days, "ids": identifiers}
