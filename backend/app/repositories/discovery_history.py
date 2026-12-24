"""发现结果历史批次与逐条结果的短事务读写。"""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from uuid6 import uuid7

from app.repositories.catalog import relation
from app.schemas.discovery_history import (
    DiscoveryResult,
    DiscoveryRow,
    ResultStatus,
    StoredDiscoveryDocument,
    StoredDiscoveryRow,
)

batches = relation(
    "discovery_batches",
    "id created_at task_id parent_id status total submitted succeeded failed payload",
)
job_rows = relation("tasks", "id status")
LIST_FIELDS = (
    "id",
    "created_at",
    "task_id",
    "parent_id",
    "status",
    "total",
    "submitted",
    "succeeded",
    "failed",
)


async def insert_batch(
    db: AsyncSession, task_id: str, parent_id: str | None, rows: list[DiscoveryRow]
) -> str:
    """与任务入队共用事务，保存提交时冻结的发现结果快照。"""
    identifier = str(uuid7())
    document = StoredDiscoveryDocument(
        rows=[StoredDiscoveryRow(**row.model_dump(), result=None) for row in rows]
    )
    await db.execute(
        insert(batches).values(
            id=identifier,
            created_at=datetime.now(UTC).isoformat(),
            task_id=task_id,
            parent_id=parent_id,
            status="queued",
            total=len(rows),
            submitted=sum(1 for row in rows if row.selected),
            succeeded=0,
            failed=0,
            payload=document.model_dump_json(),
        )
    )
    return identifier


async def get(db: AsyncSession, identifier: str) -> dict[str, Any] | None:
    row = (
        (await db.execute(select(batches).where(batches.c.id == identifier))).mappings().first()
    )
    return dict(row) if row else None


async def get_by_task(db: AsyncSession, task_id: str) -> dict[str, Any] | None:
    row = (
        (await db.execute(select(batches).where(batches.c.task_id == task_id))).mappings().first()
    )
    return dict(row) if row else None


async def page(db: AsyncSession, page_number: int, size: int) -> dict[str, Any]:
    """列表不返回快照正文，结果为最新持久化计数。"""
    total = await db.scalar(select(func.count()).select_from(batches))
    rows = await db.execute(
        select(*(batches.c[name] for name in LIST_FIELDS))
        .order_by(batches.c.id.desc())
        .offset((page_number - 1) * size)
        .limit(size)
    )
    return {"items": [dict(row) for row in rows.mappings()], "total": int(total or 0)}


async def task_statuses(db: AsyncSession, identifiers: list[str]) -> dict[str, str]:
    if not identifiers:
        return {}
    rows = await db.execute(
        select(job_rows.c.id, job_rows.c.status).where(job_rows.c.id.in_(identifiers))
    )
    return {str(identifier): str(status) for identifier, status in rows}


def _result_counts(document: StoredDiscoveryDocument) -> tuple[int, int]:
    states = [row.result.status for row in document.rows if row.selected and row.result]
    return states.count("succeeded"), states.count("failed")


async def record_item_result(
    db: AsyncSession,
    task_id: str,
    position: int,
    status: ResultStatus,
    message: str,
    finished_at: str,
    task_status: str,
) -> None:
    """检查点提交后同步一条导入结果，位置对应快照中已提交行的顺序。"""
    row = await get_by_task(db, task_id)
    if row is None:
        return
    document = StoredDiscoveryDocument.model_validate_json(str(row["payload"]))
    selected = [index for index, item in enumerate(document.rows) if item.selected]
    if not 0 <= position < len(selected):
        raise ValueError("发现历史条目位置异常")
    target = selected[position]
    document.rows[target] = document.rows[target].model_copy(
        update={
            "result": DiscoveryResult(status=status, message=message, finished_at=finished_at)
        }
    )
    succeeded, failed = _result_counts(document)
    await db.execute(
        update(batches)
        .where(batches.c.id == row["id"])
        .values(
            payload=document.model_dump_json(),
            succeeded=succeeded,
            failed=failed,
            status=task_status,
        )
    )


async def mark_skipped(db: AsyncSession, task_id: str, stamp: str) -> None:
    """取消时把尚未处理的已提交行记为已跳过，已完成结果保持不变。"""
    row = await get_by_task(db, task_id)
    if row is None:
        return
    document = StoredDiscoveryDocument.model_validate_json(str(row["payload"]))
    rows = [
        item.model_copy(
            update={
                "result": DiscoveryResult(status="skipped", message="任务已取消", finished_at=stamp)
            }
        )
        if item.selected and item.result is None
        else item
        for item in document.rows
    ]
    updated = StoredDiscoveryDocument(rows=rows)
    await db.execute(
        update(batches)
        .where(batches.c.id == row["id"])
        .values(payload=updated.model_dump_json(), status="cancelled")
    )
