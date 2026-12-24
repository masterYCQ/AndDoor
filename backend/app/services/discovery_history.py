"""发现结果历史批次的登记、查询、结果视图与修正失败项重试。"""

import json
from hashlib import sha256
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import sessions
from app.repositories import discovery_history as repo
from app.repositories import tasks as task_repo
from app.repositories.catalog import categories
from app.repositories.recycle import lock_catalog
from app.schemas.catalog import Website
from app.schemas.discovery_history import (
    DiscoveryRetry,
    DiscoveryRow,
    DiscoverySnapshot,
    StoredDiscoveryDocument,
    StoredDiscoveryRow,
)
from app.services.errors import Conflict
from app.services.events import catalog_events


def _editable(item: Website) -> dict[str, Any]:
    return {
        "name": item.name,
        "description": item.description,
        "owner": item.owner,
        "contact": item.contact,
        "category_id": str(item.category_id),
    }


async def _category_names(db: AsyncSession, identifiers: set[str]) -> dict[str, str]:
    if not identifiers:
        return {}
    rows = await db.execute(
        select(categories.c.id, categories.c.name).where(categories.c.id.in_(identifiers))
    )
    return {str(identifier): str(name) for identifier, name in rows}


def _child_row(
    original: StoredDiscoveryRow, item: Website, category: str, *, type_name: str = "", reason: str = ""
) -> DiscoveryRow:
    values = original.model_dump(exclude={"result"})
    values.update(_editable(item))
    values.update(
        category=category, selected=True, type=type_name or original.type, reason=reason or original.reason
    )
    return DiscoveryRow.model_validate(values)


async def link_retry_batch(
    db: AsyncSession, parent_task_id: str, new_task_id: str, payloads: list[str]
) -> None:
    """任务中心仅重试失败项时，为新导入任务建立沿用原快照展示字段的子批次。"""
    row = await repo.get_by_task(db, parent_task_id)
    if row is None:
        return
    document = StoredDiscoveryDocument.model_validate_json(str(row["payload"]))
    failed = [
        item
        for item in document.rows
        if item.selected and item.result is not None and item.result.status == "failed"
    ]
    if len(failed) != len(payloads):
        raise ValueError("发现历史与任务失败条目不一致")
    updates = [Website.model_validate_json(text) for text in payloads]
    names = await _category_names(db, {str(item.category_id) for item in updates})
    rows = [
        _child_row(original, item, names.get(str(item.category_id), ""))
        for original, item in zip(failed, updates, strict=True)
    ]
    if rows:
        await repo.insert_batch(db, new_task_id, str(row["id"]), rows)


async def register_batch(db: AsyncSession, task_id: str, snapshot: DiscoverySnapshot) -> str:
    """在提交导入任务的同一事务内登记历史快照。"""
    return await repo.insert_batch(db, task_id, None, snapshot.rows)


async def list_batches(page: int, page_size: int) -> dict[str, Any]:
    """按批次倒序返回摘要，任务仍在时使用任务当前状态覆盖快照状态。"""
    async with sessions() as db:
        data = await repo.page(db, page, page_size)
        statuses = await repo.task_statuses(db, [item["task_id"] for item in data["items"]])
    items = [
        {**item, "status": statuses.get(item["task_id"], item["status"])}
        for item in data["items"]
    ]
    return {"items": items, "total": data["total"], "page": page, "page_size": page_size}


async def batch_detail(identifier: str) -> dict[str, Any] | None:
    """返回完整快照行及逐条结果；任务历史清理后仍保留最后一次已提交状态。"""
    async with sessions() as db:
        row = await repo.get(db, identifier)
        if row is None:
            return None
        statuses = await repo.task_statuses(db, [str(row["task_id"])])
    document = StoredDiscoveryDocument.model_validate_json(str(row["payload"]))
    rows = [
        {
            **item.model_dump(exclude={"result"}),
            "result": item.result.model_dump() if item.result else None,
        }
        for item in document.rows
    ]
    return {
        **{key: row[key] for key in repo.LIST_FIELDS},
        "status": statuses.get(str(row["task_id"]), row["status"]),
        "rows": rows,
    }


async def retry_batch(key: str, identifier: str, retry: DiscoveryRetry) -> str:
    """仅重试该批次中失败的条目；修正后的字段写入新子批次快照，幂等键重放返回原任务。"""
    from app.services.tasks import enqueue_import

    fingerprint = sha256(
        json.dumps(
            ["discovery-retry", identifier, retry.model_dump(mode="json")], sort_keys=True
        ).encode()
    ).hexdigest()
    async with sessions.begin() as db:
        await lock_catalog(db)
        known = await task_repo.command_result(db, key)
        if known:
            if known[0] != fingerprint:
                raise Conflict("IDEMPOTENCY_CONFLICT", "请求标识已被其他操作使用")
            return known[1]
        row = await repo.get(db, identifier)
        if row is None:
            raise Conflict("DISCOVERY_HISTORY_MISSING", "发现历史不存在或已清理")
        document = StoredDiscoveryDocument.model_validate_json(str(row["payload"]))
        failed = {
            item.url: item
            for item in document.rows
            if item.selected and item.result is not None and item.result.status == "failed"
        }
        if not failed:
            raise Conflict("NO_FAILURES", "没有可重试的失败项")
        submitted = {item.url: item for item in retry.items}
        if not set(submitted) <= set(failed):
            raise Conflict("RETRY_NOT_ALLOWED", "仅可重试该批次中处理失败的条目")
        if "restore" in await task_repo.pending_kinds(db):
            raise Conflict("TASK_CONFLICT", "请先完成或取消冲突的目录任务，再重新核对")
        names = await _category_names(db, {str(item.category_id) for item in retry.items})
        rows: list[DiscoveryRow] = []
        payloads: list[str] = []
        for original in document.rows:
            item = submitted.get(original.url)
            if not original.selected or item is None:
                continue
            payload = Website.model_validate(item.model_dump(include=set(Website.model_fields)))
            category = names.get(str(item.category_id)) or item.category
            rows.append(_child_row(original, payload, category, type_name=item.type, reason=item.reason))
            payloads.append(payload.model_dump_json())
        task_id = await enqueue_import(db, payloads)
        await repo.insert_batch(db, task_id, identifier, rows)
        await task_repo.remember(db, key, fingerprint, task_id)
    catalog_events.task_progress()
    return task_id
