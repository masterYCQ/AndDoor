from typing import Any

from sqlalchemy import (
    Boolean,
    String,
    case,
    column,
    delete,
    false,
    func,
    insert,
    select,
    table,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.tasks import UNFINISHED_STATUSES, events, items, tasks

records = table(
    "backup_records",
    column("task_id", String),
    column("version"),
    column("locked", Boolean),
    column("name"),
    column("note"),
)


async def backup_summary(db: AsyncSession) -> dict[str, Any]:
    """成功率仅统计已成功或失败的生成任务，上传与取消不计入分母。"""
    generated = (tasks.c.kind == "backup") & tasks.c.origin.in_(
        ("manual", "scheduled", "retry", "protection")
    )
    completed = generated & tasks.c.status.in_(("succeeded", "failed"))
    success = tasks.c.status == "succeeded"
    latest = (
        select(tasks.c.status)
        .where(completed)
        .order_by(tasks.c.ended_at.desc(), tasks.c.id.desc())
        .limit(1)
        .correlate(None)
        .scalar_subquery()
    )
    query = select(
        func.count(case((success, 1))).label("registered"),
        func.count(case((completed, 1))).label("completed"),
        func.count(case((generated & success, 1))).label("succeeded"),
        func.max(case((generated & success, tasks.c.ended_at))).label("last_success"),
        latest.label("latest"),
    ).where(tasks.c.kind == "backup")
    return dict((await db.execute(query)).mappings().one())


async def scheduled_backup_active(db: AsyncSession) -> bool:
    """自动备份只允许一项在途，手动备份沿用任务中心规则。"""
    query = (
        select(tasks.c.id)
        .where(
            tasks.c.kind == "backup",
            tasks.c.origin == "scheduled",
            tasks.c.status.in_(UNFINISHED_STATUSES),
        )
        .limit(1)
    )
    return await db.scalar(query) is not None


async def last_scheduled_backup(db: AsyncSession) -> dict[str, Any] | None:
    """只读取最近结束的自动备份结果，不混入手动备份或上传。"""
    query = (
        select(tasks.c.status, tasks.c.ended_at)
        .where(
            tasks.c.kind == "backup", tasks.c.origin == "scheduled", tasks.c.ended_at.is_not(None)
        )
        .order_by(tasks.c.ended_at.desc(), tasks.c.id.desc())
        .limit(1)
    )
    row = (await db.execute(query)).mappings().first()
    return dict(row) if row is not None else None


async def backup_page(
    db: AsyncSession,
    before: str | None,
    limit: int,
    *,
    origin: str | None = None,
    locked: bool | None = None,
) -> list[dict[str, Any]]:
    """用任务编号游标查询成功记录，未编辑的历史备份同样可见。"""
    query = (
        select(
            tasks.c.id,
            tasks.c.ended_at,
            tasks.c.started_at,
            tasks.c.origin,
            items.c.site_id.label("file_id"),
            records.c.version,
            records.c.locked,
            records.c.name,
            records.c.note,
        )
        .select_from(tasks)
        .join(items, (items.c.task_id == tasks.c.id) & (items.c.position == 0))
        .outerjoin(records, records.c.task_id == tasks.c.id)
        .where(tasks.c.kind == "backup", tasks.c.status == "succeeded")
        .order_by(tasks.c.id.desc())
        .limit(limit)
    )
    if before:
        query = query.where(tasks.c.id < before)
    if origin is not None:
        query = query.where(tasks.c.origin == origin)
    if locked is not None:
        query = query.where(func.coalesce(records.c.locked, false()) == locked)
    return [dict(row) for row in (await db.execute(query)).mappings()]


async def replace_record(db: AsyncSession, task_id: str, values: dict[str, Any]) -> bool:
    """调用方已持有共享写锁，首次编辑在锁内核对记录不存在。"""
    version = values["version"]
    changes = {**values, "version": version + 1}
    if not version:
        if await db.scalar(select(records.c.version).where(records.c.task_id == task_id)):
            return False
        await db.execute(insert(records).values(task_id=task_id, **changes))
        return True
    result = await db.scalar(
        update(records)
        .where(records.c.task_id == task_id, records.c.version == version)
        .values(**changes)
        .returning(records.c.version)
    )
    return result is not None


async def backup_record_state(db: AsyncSession, task_id: str) -> tuple[int, bool] | None:
    """返回备份管理记录的版本与锁定状态，未编辑的历史备份视为版本零未锁定。"""
    row = (
        await db.execute(
            select(records.c.version, records.c.locked).where(records.c.task_id == task_id)
        )
    ).first()
    return (int(row.version), bool(row.locked)) if row else None


async def backup_file_id(db: AsyncSession, task_id: str) -> str | None:
    """读取成功备份任务在首项中保存的资源编号。"""
    value = await db.scalar(
        select(items.c.site_id).where(items.c.task_id == task_id, items.c.position == 0)
    )
    return str(value) if value else None


async def delete_backup_rows(db: AsyncSession, task_id: str) -> None:
    """调用方在共享锁内先移走备份文件，再删除任务记录及日志。"""
    await db.execute(delete(records).where(records.c.task_id == task_id))
    await db.execute(delete(events).where(events.c.task_id == task_id))
    await db.execute(delete(items).where(items.c.task_id == task_id))
    await db.execute(delete(tasks).where(tasks.c.id == task_id))
