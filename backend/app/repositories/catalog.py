from typing import Any

from sqlalchemy import column, select, table, update
from sqlalchemy.ext.asyncio import AsyncSession


def relation(name: str, fields: str) -> Any:
    return table(name, *(column(key) for key in fields.split()))


sites = relation(
    "websites", "id url url_key name description owner contact category_id version deleted_at"
)
categories = relation("categories", "id name builtin")
operations = relation("operations", "key_id fingerprint result_id")
state = relation("catalog_state", "id version")


async def advance(db: AsyncSession) -> None:
    """以目录版本行串行化低并发写入，回滚时版本一起撤销。"""
    await db.execute(update(state).where(state.c.id == 1).values(version=state.c.version + 1))


async def catalog(db: AsyncSession, page: int, size: int) -> dict[str, Any]:
    from sqlalchemy import func

    version = await db.scalar(select(state.c.version))
    groups = await db.execute(select(categories).order_by(categories.c.id))
    total = await db.scalar(select(func.count()).select_from(sites))
    fields = [field for field in sites.c if field.name != "url_key"]
    result = await db.execute(
        select(*fields).order_by(sites.c.id.desc()).offset((page - 1) * size).limit(size)
    )
    return {
        "version": version,
        "categories": [dict(row) for row in groups.mappings()],
        "total": total,
        "page": page,
        "page_size": size,
        "items": [dict(row) for row in result.mappings()],
    }
