from datetime import UTC, datetime

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.settings import settings
from app.schemas.backup_plan import BackupPlan, StoredBackupPlan

PLAN_KEY = "daily-backup"
SCHEDULE_FIELDS = {
    "daily": ("time",),
    "weekly": ("time", "weekday"),
    "monthly": ("time", "month_day"),
    "interval": ("interval_minutes",),
    "cron": ("cron_expression",),
}


async def read_plan(db: AsyncSession) -> StoredBackupPlan:
    """已有库未设置计划时使用需求约定的每日 03:00。"""
    row = (await db.execute(select(settings).where(settings.c.key == PLAN_KEY))).one_or_none()
    if row is None:
        return StoredBackupPlan(version=0, enabled=True, time="03:00")
    plan = StoredBackupPlan.model_validate_json(row.payload)
    if plan.version != row.version:
        raise ValueError("备份计划版本不一致")
    return plan


async def store_plan(db: AsyncSession, plan: BackupPlan) -> bool:
    """在目录写锁内保存独立版本，不覆盖其他共享设置。"""
    current = await read_plan(db)
    if current.version != plan.version:
        return False
    saved = current.model_dump()
    values = {**saved, **plan.model_dump(exclude_unset=True)}
    now = datetime.now(UTC)
    anchor = current.interval_anchor
    catch_up_since = current.catch_up_since
    if not values["enabled"] or not values["catch_up_minutes"]:
        catch_up_since = None
    elif catch_up_since is None or any(
        values[key] != saved[key]
        for key in ("frequency", "catch_up_minutes", *SCHEDULE_FIELDS[values["frequency"]])
    ):
        catch_up_since = now
    if values["frequency"] != "interval":
        anchor = None
    elif (
        anchor is None
        or current.interval_minutes != values["interval_minutes"]
        or (not current.enabled and values["enabled"])
    ):
        anchor = now.replace(second=0, microsecond=0)
    updated = StoredBackupPlan.model_validate(
        {
            **values,
            "interval_anchor": anchor,
            "catch_up_since": catch_up_since,
            "version": plan.version + 1,
        }
    )
    if plan.version == 0:
        await db.execute(
            insert(settings).values(key=PLAN_KEY, version=1, payload=updated.model_dump_json())
        )
        return True
    result = await db.scalar(
        update(settings)
        .where(settings.c.key == PLAN_KEY, settings.c.version == plan.version)
        .values(version=updated.version, payload=updated.model_dump_json())
        .returning(settings.c.version)
    )
    return result is not None
