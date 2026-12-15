import json
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from uuid6 import uuid7

from app.core.database import sessions
from app.repositories.catalog import advance, categories, operations, sites


async def preview(urls: list[str]) -> list[dict[str, str]]:
    """只读预览，最终收录仍由写入事务重新判重。"""
    from app.services.address import normalize_url

    rows: list[dict[str, str]] = []
    pending: dict[str, dict[str, str]] = {}
    for raw in urls:
        try:
            url = normalize_url(raw)
        except ValueError:
            rows.append({"url": raw, "status": "invalid"})
            continue
        key = sha256(url.encode()).hexdigest()
        row = {"url": url, "status": "duplicate" if key in pending else "ready"}
        rows.append(row)
        pending.setdefault(key, row)
    async with sessions() as db:
        result = await db.execute(select(sites).where(sites.c.url_key.in_(list(pending))))
        for item in result.mappings():
            row = pending[item["url_key"]]
            row["status"] = "trash" if item["deleted_at"] else "exists"
    return rows


class Conflict(Exception):
    """仅包含允许向客户端返回的业务信息。"""


async def persist(db: AsyncSession, action: str, target: str, values: dict[str, Any]) -> None:
    if action == "category":
        if await db.scalar(select(categories.c.id).where(categories.c.name == values["name"])):
            raise Conflict("CATEGORY_EXISTS", "分类名称已存在")
        await db.execute(insert(categories).values(id=target, **values))
        return
    if action in ("create", "edit"):
        url = values["url"]
        values["url_key"] = sha256(url.encode()).hexdigest()
        values["name"] = values["name"] or urlsplit(url).netloc
        if not await db.scalar(
            select(categories.c.id).where(categories.c.id == values["category_id"])
        ):
            raise Conflict("CATEGORY_MISSING", "分类已失效，请重新选择")
        same = (
            (
                await db.execute(
                    select(sites).where(sites.c.url_key == values["url_key"], sites.c.id != target)
                )
            )
            .mappings()
            .first()
        )
        if same:
            if same["url"] != url:
                raise Conflict("HASH_COLLISION", "地址摘要冲突")
            if same["deleted_at"]:
                raise Conflict("WEBSITE_IN_RECYCLE_BIN", "网址在回收站中，请先恢复")
            raise Conflict("WEBSITE_ALREADY_EXISTS", "该网站已收录")
        if action == "create":
            await db.execute(insert(sites).values(id=target, **values))
            return
    version = values.pop("version")
    active = sites.c.deleted_at.is_(None)
    if action == "delete":
        values["deleted_at"] = datetime.now(UTC).isoformat()
    elif action == "restore":
        active = sites.c.deleted_at.is_not(None)
        values["deleted_at"] = None
    statement = update(sites).where(sites.c.id == target, sites.c.version == version, active)
    result = await db.scalar(statement.values(**values, version=version + 1).returning(sites.c.id))
    if not result:
        raise Conflict("VERSION_CONFLICT", "记录已变化或不存在，请刷新后核对")


async def write(action: str, key: str, values: dict[str, Any], target: str = "") -> str:
    """同一次提交复用业务结果，失败时版本与数据同时回滚。"""
    fingerprint = sha256(json.dumps([action, target, values], sort_keys=True).encode()).hexdigest()
    async with sessions.begin() as db:
        await advance(db)
        previous = (
            (await db.execute(select(operations).where(operations.c.key_id == key)))
            .mappings()
            .first()
        )
        if previous:
            if previous["fingerprint"] != fingerprint:
                raise Conflict("IDEMPOTENCY_CONFLICT", "同一请求标识对应了不同内容")
            await db.rollback()
            return str(previous["result_id"])
        target = target or str(uuid7())
        await persist(db, action, target, values)
        await db.execute(
            insert(operations).values(key_id=key, fingerprint=fingerprint, result_id=target)
        )
        return target
