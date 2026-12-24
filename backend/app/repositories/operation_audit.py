"""持久化允许公开的操作字段，与业务写入共用同一事务。"""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession
from uuid6 import uuid7

from app.repositories.catalog import relation

PAGE_SIZE = 40
AUDITED_ACTIONS = {
    "create": "website",
    "edit": "website",
    "delete": "website",
    "restore": "website",
    "refresh": "website",
    "icon": "website",
    "cover": "website",
    "cover_image": "website",
    "generate_cover": "website",
    "category": "category",
    "category_rename": "category",
    "category_delete": "category",
    "category_order": "directory",
    "order": "directory",
    "batch": "directory",
    "settings": "settings",
    "backup-plan": "backup_plan",
    "backup-record": "backup",
    "backup-delete": "backup",
    "backup-expire": "backup",
    "task-policies": "task_policy",
    "task-plans": "task_plan",
    "task-plan-run": "task_plan",
    "icon-library-add": "icon_library",
    "icon-library-delete": "icon_library",
    "runtime-log": "runtime_log",
    "storage-migrate": "storage",
    "file-cleanup": "files",
}
audit = relation("operation_audit", "id occurred_at action subject subject_id request_id task_id")


async def record_operation(
    db: AsyncSession,
    action: str,
    target: str,
    *,
    request_id: str | None,
    task_id: str | None,
) -> None:
    """仅记录受支持的共享变更，访问计数和幂等键不进入操作记录。"""
    subject = AUDITED_ACTIONS.get(action)
    if subject is None:
        return
    await db.execute(
        insert(audit).values(
            id=str(uuid7()),
            occurred_at=datetime.now(UTC).isoformat(),
            action=action,
            subject=subject,
            subject_id=target if subject in ("website", "category", "backup") else None,
            request_id=request_id,
            task_id=task_id,
        )
    )


async def page(
    db: AsyncSession,
    *,
    before: str | None,
    request_id: str | None,
    task_id: str | None,
    since: str | None,
    until: str | None,
) -> dict[str, Any]:
    """按游标读取已提交记录，不查询原始对象或原始写入载荷。"""
    query = select(audit).order_by(audit.c.id.desc()).limit(PAGE_SIZE + 1)
    if before is not None:
        query = query.where(audit.c.id < before)
    if request_id is not None:
        query = query.where(audit.c.request_id == request_id)
    if task_id is not None:
        query = query.where(audit.c.task_id == task_id)
    if since is not None:
        query = query.where(audit.c.occurred_at >= since)
    if until is not None:
        query = query.where(audit.c.occurred_at < until)
    rows = (await db.execute(query)).mappings().all()
    return {
        "items": [{**row, "result": "succeeded"} for row in rows[:PAGE_SIZE]],
        "more": len(rows) > PAGE_SIZE,
    }
