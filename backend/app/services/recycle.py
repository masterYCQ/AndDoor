"""R07 到期判定和可中断的批量清理。"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import insert, select, update
from sqlalchemy.exc import SQLAlchemyError

from app.core.database import sessions
from app.repositories.catalog import advance
from app.repositories.recycle import candidates, expire, lock_catalog, runs
from app.repositories.settings import site_settings
from app.services.events import catalog_events

DEFAULT_RETENTION_DAYS = 7
BATCH_SIZE = 100
CHECK_SECONDS = 60
SCHEDULE = "recycle-expiry"
logger = logging.getLogger(__name__)


def cutoff(now: datetime, days: int = DEFAULT_RETENTION_DAYS) -> str:
    """统一使用 UTC，和删除时写入的 ISO 时间保持一致。"""
    return (now.astimezone(UTC) - timedelta(days=days)).isoformat()


async def cleanup(now: datetime) -> int:
    """先登记计划，再在每批写锁内重新判定。重启后从剩余记录续跑。"""
    moment = now.isoformat()
    plan = runs.c.schedule == SCHEDULE
    async with sessions.begin() as db:
        _, policy = await site_settings(db)
        if not await candidates(db, cutoff(now, policy.retention_days), 1) and not await db.scalar(
            select(runs.c.schedule).where(plan, runs.c.status == "pending")
        ):
            return 0
    async with sessions.begin() as db:
        await lock_catalog(db)
        existing = (await db.execute(select(runs).where(plan))).first()
        if not existing:
            await db.execute(
                insert(runs).values(
                    schedule=SCHEDULE, scheduled_at=moment, status="pending", processed=0
                )
            )
        elif existing.status == "pending":
            moment = existing.scheduled_at
            # 系统时间回拨后，旧检查点不能扩大当前允许清理的范围。
            now = min(now, datetime.fromisoformat(moment))
        else:
            await db.execute(
                update(runs).where(plan).values(scheduled_at=moment, status="pending", processed=0)
            )
    total = 0
    while True:
        async with sessions.begin() as db:
            await lock_catalog(db)
            current = plan & (runs.c.scheduled_at == moment) & (runs.c.status == "pending")
            if not await db.scalar(select(runs.c.schedule).where(current)):
                return total
            # 与设置保存共用目录锁，逐批核对最新期限，避免延长后仍按旧值清理。
            _, policy = await site_settings(db)
            threshold = cutoff(now, policy.retention_days)
            rows = await candidates(db, threshold, BATCH_SIZE)
            # 拒绝异常或非标准时间，不能依赖字符串次序直接永久删除。
            for _, stamp in rows:
                parsed = datetime.fromisoformat(stamp)
                if (
                    parsed.tzinfo is None
                    or parsed.astimezone(UTC).isoformat() != stamp
                    or parsed + timedelta(days=policy.retention_days) > now
                ):
                    raise ValueError("删除时间异常，停止清理")
            if rows:
                await expire(db, [site for site, _ in rows], threshold)
                await advance(db)
            done = len(rows) < BATCH_SIZE
            await db.execute(
                update(runs)
                .where(current)
                .values(
                    processed=runs.c.processed + len(rows),
                    status="completed" if done else "pending",
                )
            )
            total += len(rows)
        if rows:
            catalog_events.publish()
        if done:
            return total
        await asyncio.sleep(0)


async def check_expiry() -> None:
    """失败时保留检查点，避免向日志泄露业务字段。"""
    try:
        await cleanup(datetime.now(UTC))
    except (SQLAlchemyError, ValueError, RuntimeError, OverflowError) as error:
        logger.error("回收站清理未完成，异常类型 %s", type(error).__name__)


async def monitor() -> None:
    """单进程定期检查，取消时由会话回滚。"""
    while True:
        await asyncio.sleep(CHECK_SECONDS)
        await check_expiry()
