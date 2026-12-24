"""维护共享周期任务计划，并按计划时刻去重入队与补偿漏跑。"""

import asyncio
import json
import logging
from datetime import UTC, datetime
from hashlib import sha256
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from uuid6 import uuid7

from app.core.cron import cron_available
from app.core.database import sessions
from app.core.recurrence import BUSINESS_ZONE
from app.core.recurrence import due_slot as schedule_due
from app.core.recurrence import next_run as schedule_next
from app.core.request_log import current_request_id
from app.repositories import task_plans as repo
from app.repositories import tasks as task_repo
from app.repositories.catalog import advance
from app.repositories.operation_audit import record_operation
from app.repositories.recycle import lock_catalog
from app.schemas.task_plan import (
    StoredTaskPlan,
    StoredTaskPlans,
    TaskPlan,
    TaskPlanDocument,
)
from app.schemas.tasks import TaskOrigin
from app.services.errors import Conflict
from app.services.events import catalog_events
from app.services.tasks import enqueue, enqueue_covers

logger = logging.getLogger(__name__)
CHECK_SECONDS = 15
TERMINAL = ("succeeded", "partial", "failed", "cancelled", "interrupted")
SCHEDULE_FIELDS = {
    "daily": ("time",),
    "weekly": ("time", "weekday"),
    "monthly": ("time", "month_day"),
    "interval": ("interval_minutes",),
    "cron": ("cron_expression",),
}


def due_for(plan: StoredTaskPlan, now: datetime) -> datetime | None:
    return schedule_due(
        enabled=plan.enabled,
        frequency=plan.frequency,
        clock_time=plan.time,
        weekday=plan.weekday,
        month_day=plan.month_day,
        interval_minutes=plan.interval_minutes,
        cron_expression=plan.cron_expression,
        anchor=plan.interval_anchor,
        catch_up_minutes=plan.catch_up_minutes,
        catch_up_since=plan.catch_up_since,
        now=now,
    )


def next_for(plan: StoredTaskPlan, now: datetime) -> datetime | None:
    return schedule_next(
        enabled=plan.enabled,
        frequency=plan.frequency,
        clock_time=plan.time,
        weekday=plan.weekday,
        month_day=plan.month_day,
        interval_minutes=plan.interval_minutes,
        cron_expression=plan.cron_expression,
        anchor=plan.interval_anchor,
        now=now,
    )


def _merge(current: list[StoredTaskPlan], incoming: list[TaskPlan], now: datetime) -> list[StoredTaskPlan]:
    """保留同一计划的运行锚点与最近任务，只对触发时间的真正变化重置补偿窗口。"""
    previous = {plan.id: plan for plan in current}
    merged: list[StoredTaskPlan] = []
    for plan in incoming:
        old = previous.get(plan.id)
        saved = plan.model_dump()
        anchor = None
        if plan.frequency == "interval":
            if (
                old is not None
                and old.frequency == "interval"
                and old.interval_minutes == plan.interval_minutes
                and (old.enabled or not plan.enabled)
            ):
                anchor = old.interval_anchor
            else:
                anchor = now.replace(second=0, microsecond=0)
        catch_up_since = old.catch_up_since if old is not None else None
        if not plan.enabled or not plan.catch_up_minutes:
            catch_up_since = None
        elif catch_up_since is None or old is None or any(
            getattr(old, key) != getattr(plan, key)
            for key in ("frequency", "catch_up_minutes", *SCHEDULE_FIELDS[plan.frequency])
        ):
            catch_up_since = now
        stored = StoredTaskPlan.model_validate(
            {
                **saved,
                "interval_anchor": anchor,
                "catch_up_since": catch_up_since,
                "last_task_id": old.last_task_id if old else None,
            }
        )
        merged.append(stored)
    return merged


def _view(plan: StoredTaskPlan, last: dict[str, object] | None, now: datetime) -> dict[str, object]:
    return {
        **plan.model_dump(
            exclude={"interval_anchor", "catch_up_since", "last_task_id"}
        ),
        "next_run": (due.isoformat() if (due := next_for(plan, now)) else None),
        "last_run": (
            {
                key: last[key]
                for key in (
                    "id",
                    "status",
                    "total",
                    "succeeded",
                    "failed",
                    "created_at",
                    "started_at",
                    "ended_at",
                )
            }
            if last
            else None
        ),
    }


async def document_view() -> dict[str, object]:
    async with sessions() as db:
        document = await repo.read_document(db)
        last_ids = [plan.last_task_id for plan in document.plans if plan.last_task_id]
        last = await repo.tasks_by_ids(db, last_ids)
    now = datetime.now(BUSINESS_ZONE)
    return {
        "version": document.version,
        "cron_available": cron_available(),
        "items": [_view(plan, last.get(plan.last_task_id or ""), now) for plan in document.plans],
    }


async def save_plans(incoming: TaskPlanDocument, key: str) -> dict[str, object]:
    """版本匹配后保存整份文档，幂等重放不重复推进版本。"""
    fingerprint = sha256(
        json.dumps(["task-plans", incoming.model_dump(mode="json")], sort_keys=True).encode()
    ).hexdigest()
    now = datetime.now(UTC)
    replayed = False
    async with sessions.begin() as db:
        await lock_catalog(db)
        known = await task_repo.command_result(db, key)
        if known:
            if known[0] != fingerprint:
                raise Conflict("IDEMPOTENCY_CONFLICT", "请求标识已被其他操作使用")
            replayed = True
        else:
            current = await repo.read_document(db)
            if current.version != incoming.version:
                raise Conflict("VERSION_CONFLICT", "任务计划已变化，请核对后重新保存")
            merged = _merge(current.plans, incoming.plans, now)
            for plan in merged:
                if plan.enabled and plan.frequency == "cron":
                    if not cron_available():
                        raise Conflict("CRON_UNAVAILABLE", "Cron 调度组件不可用")
                    if next_for(plan, now) is None:
                        raise Conflict("INVALID_CRON", "请输入有有效执行时间的五段 Cron 表达式")
            await advance(db)
            if not await repo.write_document(db, current.version, merged):
                raise Conflict("VERSION_CONFLICT", "任务计划已变化，请核对后重新保存")
            await task_repo.remember(db, key, fingerprint, str(incoming.version + 1))
            await record_operation(
                db, "task-plans", "", request_id=current_request_id.get(), task_id=None
            )
    if not replayed:
        catalog_events.publish()
    return await document_view()


async def _enqueue_for(db: AsyncSession, plan: TaskPlan, origin: TaskOrigin) -> str | None:
    if plan.kind == "backup":
        return await enqueue(db, [(str(uuid7()), 0)], kind="backup", origin=origin)
    if plan.kind == "cleanup":
        return await enqueue(db, [(str(uuid7()), 0)], kind="cleanup", origin=origin)
    if plan.kind == "refresh":
        targets = await repo.active_site_targets(db)
        if not targets:
            return None
        return await enqueue(db, targets, kind="refresh", origin=origin)
    if plan.kind == "cover":
        targets = await repo.cover_site_targets(db)
        if not targets:
            return None
        return await enqueue_covers(db, targets, origin)
    identifiers = await repo.image_file_ids(db)
    if not identifiers:
        return None
    plan_kind = "thumbnails" if plan.kind == "thumbnails" else "integrity"
    return await enqueue(
        db, [(identifier, 0) for identifier in identifiers], kind=plan_kind, origin=origin
    )


async def _replace_last_task(
    db: AsyncSession, doc: StoredTaskPlans, plan_id: str, task_id: str
) -> None:
    plans = [
        plan.model_copy(update={"last_task_id": task_id}) if plan.id == plan_id else plan
        for plan in doc.plans
    ]
    if not await repo.write_document(db, doc.version, plans):
        raise RuntimeError("任务计划版本在写锁内发生意外变化")


async def run_plan(plan_id: str, key: str) -> str:
    """立即执行当前计划并冻结目标；同一幂等键重放返回原任务。"""
    fingerprint = sha256(json.dumps(["task-plan-run", plan_id]).encode()).hexdigest()
    async with sessions.begin() as db:
        await lock_catalog(db)
        known = await task_repo.command_result(db, key)
        if known:
            if known[0] != fingerprint:
                raise Conflict("IDEMPOTENCY_CONFLICT", "请求标识已被其他操作使用")
            return known[1]
        doc = await repo.read_document(db)
        plan = next((item for item in doc.plans if item.id == plan_id), None)
        if plan is None:
            raise Conflict("PLAN_MISSING", "任务计划不存在或已删除")
        pending = await task_repo.pending_kinds(db)
        if "restore" in pending or (plan.kind == "backup" and "backup" in pending):
            raise Conflict("TASK_CONFLICT", "请先完成或取消冲突的共享任务，再执行计划")
        task_id = await _enqueue_for(db, plan, "manual")
        if task_id is None:
            raise Conflict("NO_PLAN_TARGETS", "当前没有可执行的目录目标")
        await _replace_last_task(db, doc, plan_id, task_id)
        await task_repo.remember(db, key, fingerprint, task_id)
        await record_operation(
            db, "task-plan-run", plan_id, request_id=current_request_id.get(), task_id=task_id
        )
    catalog_events.task_progress()
    return task_id


async def _trigger_slot(plan_id: str, slot: datetime, now: datetime) -> bool:
    marker = f"{plan_id}/{slot.isoformat()}"
    key = str(uuid5(NAMESPACE_URL, f"task-plan/{marker}"))
    fingerprint = sha256(json.dumps(["task-plan-slot", plan_id, slot.isoformat()]).encode()).hexdigest()
    async with sessions.begin() as db:
        await lock_catalog(db)
        if await task_repo.command_result(db, key):
            return False
        doc = await repo.read_document(db)
        plan = next((item for item in doc.plans if item.id == plan_id), None)
        if plan is None or not plan.enabled or due_for(plan, now) != slot:
            return False
        pending = await task_repo.pending_kinds(db)
        if "restore" in pending or (plan.kind == "backup" and "backup" in pending):
            return False
        if plan.last_task_id:
            last = await task_repo.task(db, plan.last_task_id)
            if last and last["status"] not in TERMINAL:
                return False
        try:
            task_id = await _enqueue_for(db, plan, "scheduled")
        except Conflict as error:
            if error.args[0] in {"NO_FAILURES", "NO_COVER_TARGETS", "TASK_QUEUE_FULL"}:
                return False
            raise
        if task_id is None:
            return False
        await _replace_last_task(db, doc, plan_id, task_id)
        await task_repo.remember(db, key, fingerprint, task_id)
    catalog_events.task_progress()
    return True


async def trigger_due(now: datetime) -> bool:
    """逐个核对到期计划；文档版本与计划时刻共同防止重复触发。"""
    async with sessions() as reader:
        doc = await repo.read_document(reader)
    triggered = False
    for plan in doc.plans:
        slot = due_for(plan, now)
        if slot is not None and await _trigger_slot(plan.id, slot, now):
            triggered = True
    return triggered


async def monitor_task_plans(wake: asyncio.Event) -> None:
    """独立于浏览器运行，不在调度协程中执行目录任务。"""
    while True:
        try:
            if await trigger_due(datetime.now(BUSINESS_ZONE)):
                wake.set()
        except (SQLAlchemyError, RuntimeError, ValueError, Conflict) as exc:
            logger.error("task_schedule_error=%s", type(exc).__name__)
        await asyncio.sleep(CHECK_SECONDS)
