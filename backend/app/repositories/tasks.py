"""任务查询及原子检查点；事务与任务状态规则由服务层控制。"""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, func, insert, literal, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.catalog import operations, relation, sites

UNFINISHED_STATUSES = ("queued", "running", "paused", "pausing", "cancelling")

tasks = relation(
    "tasks", "id kind origin status version created_at started_at ended_at total succeeded failed"
)
items = relation(
    "task_items",
    "task_id position operation_id site_id site_version status message finished_at payload attempts",
)


async def command_result(db: AsyncSession, key: str) -> tuple[str, str] | None:
    row = (
        await db.execute(
            select(operations.c.fingerprint, operations.c.result_id).where(
                operations.c.key_id == key
            )
        )
    ).first()
    return (str(row.fingerprint), str(row.result_id)) if row else None


async def remember(db: AsyncSession, key: str, fingerprint: str, result_id: str) -> None:
    await db.execute(
        insert(operations).values(key_id=key, fingerprint=fingerprint, result_id=result_id)
    )


async def pending_kinds(db: AsyncSession) -> set[str]:
    """调用者持有目录锁，暂停中的写任务也需在恢复前明确处理。"""
    result = await db.scalars(
        select(tasks.c.kind).distinct().where(tasks.c.status.in_(UNFINISHED_STATUSES))
    )
    return set(result)


async def backlog(db: AsyncSession) -> int:
    count = await db.scalar(
        select(func.count()).select_from(tasks).where(tasks.c.status.in_(UNFINISHED_STATUSES))
    )
    return int(count or 0)


async def skip_pending(db: AsyncSession, task_id: str, now: str) -> None:
    await db.execute(
        update(items)
        .where(items.c.task_id == task_id, items.c.status == "queued")
        .values(status="skipped", message="任务已取消", finished_at=now, payload=None)
    )


async def task(db: AsyncSession, task_id: str) -> dict[str, Any] | None:
    row = (await db.execute(select(tasks).where(tasks.c.id == task_id))).mappings().first()
    return dict(row) if row else None


async def task_page(
    db: AsyncSession,
    status: str | None,
    page: int,
    size: int,
    *,
    kind: str | None = None,
    origin: str | None = None,
    created_from: str | None = None,
    created_before: str | None = None,
) -> dict[str, Any]:
    """筛选仅影响分页和命中总数，工具栏始终展示全局活动数。"""
    query = select(tasks)
    if origin:
        query = query.where(tasks.c.origin == origin)
    if created_from:
        query = query.where(tasks.c.created_at >= created_from)
    if created_before:
        query = query.where(tasks.c.created_at < created_before)
    if kind:
        query = query.where(tasks.c.kind == kind)
    if status:
        query = query.where(tasks.c.status == status)
    total = await db.scalar(select(func.count()).select_from(query.subquery()))
    active = await db.scalar(
        select(func.count())
        .select_from(tasks)
        .where(tasks.c.status.in_(("queued", "running", "pausing", "cancelling")))
    )
    rows = await db.execute(query.order_by(tasks.c.id.desc()).offset((page - 1) * size).limit(size))
    return {
        "items": [dict(r) for r in rows.mappings()],
        "total": total,
        "active": active,
        "page": page,
        "page_size": size,
    }


TERMINAL_STATUSES = ("succeeded", "partial", "failed", "cancelled", "interrupted")


async def purge_terminal(db: AsyncSession, before: str, kinds: tuple[str, ...]) -> int:
    """同事务移除已结束任务的条目和日志，调用方保留备份、恢复和审计记录。"""
    rows = (
        await db.scalars(
            select(tasks.c.id).where(
                tasks.c.kind.in_(kinds),
                tasks.c.status.in_(TERMINAL_STATUSES),
                tasks.c.ended_at.is_not(None),
                tasks.c.ended_at < before,
            )
        )
    ).all()
    if not rows:
        return 0
    target = list(rows)
    await db.execute(delete(events).where(events.c.task_id.in_(target)))
    await db.execute(delete(items).where(items.c.task_id.in_(target)))
    await db.execute(delete(tasks).where(tasks.c.id.in_(target)))
    return len(target)


async def details(db: AsyncSession, task_id: str) -> list[dict[str, Any]]:
    rows = await db.execute(
        select(
            items.c.position,
            items.c.site_id,
            items.c.status,
            items.c.message,
            items.c.finished_at,
            items.c.attempts,
        )
        .where(items.c.task_id == task_id)
        .order_by(items.c.position)
    )
    return [dict(r) for r in rows.mappings()]


events = relation("task_events", "task_id version occurred_at status succeeded failed")
EVENT_PAGE_SIZE = 50


async def event_page(db: AsyncSession, task_id: str, before: int | None) -> dict[str, Any]:
    """按版本倒序读取，避免任务继续执行时导致翻页重复。"""
    query = select(
        events.c.version, events.c.occurred_at, events.c.status, events.c.succeeded, events.c.failed
    ).where(events.c.task_id == task_id)
    if before is not None:
        query = query.where(events.c.version < before)
    rows = (
        (await db.execute(query.order_by(events.c.version.desc()).limit(EVENT_PAGE_SIZE + 1)))
        .mappings()
        .all()
    )
    return {
        "items": [dict(row) for row in rows[:EVENT_PAGE_SIZE]],
        "more": len(rows) > EVENT_PAGE_SIZE,
    }


async def _record(db: AsyncSession, task_id: str, stamp: str) -> None:
    # 与检查点共用事务，仅保存结果计数和状态，禁止记录请求正文和目标地址。
    await db.execute(
        insert(events).from_select(
            ["task_id", "version", "occurred_at", "status", "succeeded", "failed"],
            select(
                tasks.c.id,
                tasks.c.version,
                literal(stamp),
                tasks.c.status,
                tasks.c.succeeded,
                tasks.c.failed,
            ).where(tasks.c.id == task_id),
        )
    )


async def create(db: AsyncSession, head: dict[str, Any], children: list[dict[str, Any]]) -> None:
    """任务及首条日志同时持久化。"""
    await db.execute(insert(tasks).values(**head))
    await db.execute(insert(items), children)
    await _record(db, head["id"], head["created_at"])


async def update_task(db: AsyncSession, task_id: str, **changes: Any) -> None:
    """每次任务版本变化都保留一条不可变的执行记录。"""
    await db.execute(
        update(tasks).where(tasks.c.id == task_id).values(**changes, version=tasks.c.version + 1)
    )
    await _record(db, task_id, changes.get("ended_at") or datetime.now(UTC).isoformat())


async def cover_targets(db: AsyncSession, ids: list[str]) -> dict[str, tuple[int, str | None]]:
    """在同一读操作中核对封面配置与网站版本。"""
    rows = await db.execute(
        select(sites.c.id, sites.c.version, sites.c.cover).where(
            sites.c.id.in_(ids), sites.c.deleted_at.is_(None), sites.c.cover_image.is_(None)
        )
    )
    return {row.id: (row.version, row.cover) for row in rows}


TASK_KINDS = ("refresh", "cover", "import", "integrity", "backup", "restore", "thumbnails", "cleanup", "migrate")


async def next_job(
    db: AsyncSession,
    *,
    allowed_kinds: tuple[str, ...] | None = None,
    excluded_tasks: set[str] | None = None,
) -> dict[str, Any] | None:
    """按编号选择可领取任务，跳过未就绪恢复与已有在途条目的任务。"""
    kinds = TASK_KINDS if allowed_kinds is None else allowed_kinds
    if not kinds:
        return None
    query = select(tasks).where(
        tasks.c.kind.in_(kinds),
        tasks.c.status.in_(("queued", "running", "pausing", "cancelling")),
    )
    if excluded_tasks:
        query = query.where(tasks.c.id.not_in(list(excluded_tasks)))
    # 恢复条目依赖前置保护性备份成功；其他工作线程不得抢先领取未就绪的恢复。
    rows = (await db.execute(query.order_by(tasks.c.id))).mappings()
    for row in rows:
        job = dict(row)
        if job["kind"] != "restore":
            return job
        protection = (
            await db.execute(
                select(items.c.site_id)
                .where(items.c.task_id == job["id"], items.c.status.in_(("queued", "running")))
                .order_by(items.c.position)
                .limit(1)
            )
        ).scalar_one_or_none()
        if protection is None:
            return job
        state = await db.scalar(
            select(tasks.c.status).where(tasks.c.id == str(protection))
        )
        if state in (None, "succeeded", "failed", "cancelled", "interrupted"):
            return job
        # 保护性备份仍在排队或执行时继续扫描后续任务，不能阻塞其他类型任务。
    return None


async def next_item(db: AsyncSession, task_id: str) -> dict[str, Any] | None:
    row = (
        (
            await db.execute(
                select(items)
                .where(items.c.task_id == task_id, items.c.status.in_(("queued", "running")))
                .order_by(items.c.position)
                .limit(1)
            )
        )
        .mappings()
        .first()
    )
    return dict(row) if row else None


async def set_item(db: AsyncSession, operation_id: str, **changes: Any) -> None:
    await db.execute(update(items).where(items.c.operation_id == operation_id).values(**changes))


async def completed(db: AsyncSession, operation_id: str) -> bool:
    return (
        await db.scalar(select(operations.c.key_id).where(operations.c.key_id == operation_id))
        is not None
    )


async def file_targets(db: AsyncSession, task_id: str, *, failed_only: bool) -> list[str]:
    """按原顺序复用文件编号，不随当前文件列表分页变化。"""
    query = select(items.c.site_id).where(items.c.task_id == task_id)
    if failed_only:
        query = query.where(items.c.status == "failed")
    rows = await db.scalars(query.order_by(items.c.position))
    return [str(identifier) for identifier in rows]


async def failed_payloads(db: AsyncSession, task_id: str) -> list[str]:
    """按原顺序提取仍可重试的分项计划，不进入公开明细。"""
    rows = await db.scalars(
        select(items.c.payload)
        .where(items.c.task_id == task_id, items.c.status == "failed", items.c.payload.is_not(None))
        .order_by(items.c.position)
    )
    return [str(value) for value in rows]


async def failed_imports(db: AsyncSession, task_id: str) -> list[str]:
    """按原顺序提取仍可重试的导入项，不进入公开明细。"""
    rows = await db.scalars(
        select(items.c.payload)
        .where(items.c.task_id == task_id, items.c.status == "failed")
        .order_by(items.c.position)
    )
    return [str(value) for value in rows]


async def retry_targets(db: AsyncSession, task_id: str) -> list[tuple[str, int]]:
    rows = await db.execute(
        select(items.c.site_id, items.c.site_version, sites.c.version)
        .outerjoin_from(items, sites, items.c.site_id == sites.c.id)
        .where(items.c.task_id == task_id, items.c.status == "failed")
        .order_by(items.c.position)
    )
    return [(str(site), int(current or original)) for site, original, current in rows]
