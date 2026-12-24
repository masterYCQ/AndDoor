"""按北京时间调度备份，并按共享计划处理漏跑。"""

import asyncio
import logging
from datetime import datetime
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy.exc import SQLAlchemyError
from uuid6 import uuid7

from app.core.database import sessions
from app.core.recurrence import due_slot as schedule_due
from app.core.recurrence import next_run as schedule_next
from app.repositories.backup_plan import PLAN_KEY, read_plan
from app.repositories.backups import scheduled_backup_active
from app.repositories.recycle import lock_catalog
from app.repositories.tasks import command_result, pending_kinds, remember
from app.schemas.backup_plan import BackupPlan, StoredBackupPlan
from app.services.errors import Conflict
from app.services.events import catalog_events
from app.services.management import BUSINESS_ZONE
from app.services.tasks import enqueue

logger = logging.getLogger(__name__)
CHECK_SECONDS = 15


def next_run(plan: BackupPlan, now: datetime) -> datetime | None:
    """返回下一个北京时间计划时刻，短月份使用该月最后一天。"""
    return schedule_next(
        enabled=plan.enabled,
        frequency=plan.frequency,
        clock_time=plan.time,
        weekday=plan.weekday,
        month_day=plan.month_day,
        interval_minutes=plan.interval_minutes,
        cron_expression=plan.cron_expression,
        anchor=plan.interval_anchor if isinstance(plan, StoredBackupPlan) else None,
        now=now,
    )


def due_slot(plan: StoredBackupPlan, now: datetime) -> datetime | None:
    """只补最近一个漏跑时刻，且不得早于当前补偿策略的生效时间。"""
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


async def trigger_due(now: datetime) -> bool:
    """计划变更与入队串行，任务及计划时刻的去重记录同事务提交。"""
    async with sessions() as reader:
        current = await read_plan(reader)
    slot = due_slot(current, now)
    if slot is None:
        return False
    marker = f"{PLAN_KEY}/{slot.isoformat()}"
    key = str(uuid5(NAMESPACE_URL, marker))
    async with sessions.begin() as db:
        await lock_catalog(db)
        if (
            await read_plan(db) != current
            or await command_result(db, key)
            or await scheduled_backup_active(db)
            or "restore" in await pending_kinds(db)
        ):
            return False
        try:
            task_id = await enqueue(db, [(str(uuid7()), 0)], kind="backup", origin="scheduled")
        except Conflict as error:
            if error.args[0] == "TASK_QUEUE_FULL":
                return False
            raise
        await remember(db, key, marker, task_id)
    catalog_events.task_progress()
    return True


async def monitor_backups(wake: asyncio.Event) -> None:
    """独立于浏览器运行，不在调度协程中生成压缩包。"""
    while True:
        try:
            if await trigger_due(datetime.now(BUSINESS_ZONE)):
                wake.set()
        except (SQLAlchemyError, ValueError, Conflict) as exc:
            logger.error("backup_schedule_error=%s", type(exc).__name__)
        await asyncio.sleep(CHECK_SECONDS)
