"""增量恢复使用现有网址唯一键及分类同名复用规则，所有写入共享同一事务。"""

from typing import Any

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession
from uuid6 import uuid7

from app.repositories.catalog import categories, sites
from app.repositories.files import files


async def known_urls(db: AsyncSession) -> set[str]:
    """包含回收站网址，不能绕过恢复期限重新创建。"""
    return set(await db.scalars(select(sites.c.url_key)))


async def insert_missing(
    db: AsyncSession,
    entries: list[dict[str, Any]],
    groups: dict[str, str],
    icons: dict[str, dict[str, Any]],
    prefix: str,
) -> None:
    """为跨库新增对象分配新编号，避免碰撞现存历史和浏览器个人引用。"""
    names = {
        row.name: row.id for row in await db.execute(select(categories.c.name, categories.c.id))
    }
    digests = {row.digest: row.id for row in await db.execute(select(files.c.digest, files.c.id))}
    new_groups = []
    new_files = []
    for row in entries:
        name = groups[row["category_id"]]
        if name not in names:
            names[name] = str(uuid7())
            new_groups.append({"id": names[name], "name": name, "builtin": 0, "position": 0})
        row["category_id"] = names[name]
        row["id"] = str(uuid7())
        row["version"] = 1
        # 补录不会导入历史统计，以免与本机已归档的访问重复累计。
        row.update(visit_count=0, last_visit="")
        for field in ("icon", "cover_image"):
            if not (row[field] or "").startswith(prefix):
                continue
            icon = icons[row[field].removeprefix(prefix)]
            digest = icon["digest"]
            if digest not in digests:
                digests[digest] = str(uuid7())
                new_files.append({**icon, "id": digests[digest]})
            row[field] = prefix + digests[digest]
    for table, rows in ((categories, new_groups), (files, new_files), (sites, entries)):
        for start in range(0, len(rows), 100):
            await db.execute(insert(table), rows[start : start + 100])
