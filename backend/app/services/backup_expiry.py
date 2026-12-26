"""按共享保留期自动清理到期且未锁定的成功备份，锁定、缺失与恢复在途不处理。"""

import asyncio
import logging
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5

from sqlalchemy.exc import SQLAlchemyError

from app.core.database import sessions
from app.core.runtime_logging import log_event
from app.repositories.backup_plan import read_plan
from app.repositories.backups import (
    backup_file_id,
    backup_page,
    backup_record_state,
    delete_backup_rows,
)
from app.repositories.operation_audit import record_operation
from app.repositories.recycle import lock_catalog
from app.repositories.tasks import pending_kinds, remember, task
from app.services.backup_store import LocalBackupStore, backup_location
from app.services.events import catalog_events

logger = logging.getLogger(__name__)
CHECK_SECONDS = 60
BATCH_SIZE = 50


async def _regular_file(path: Path) -> bool:
    """只接受正大小的普通文件，符号链接、目录与缺失文件跳过。"""
    try:
        info = await asyncio.to_thread(path.lstat)
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size > 0


async def _candidates(root: Path | object, cutoff: datetime, limit: int, days: int) -> list[tuple[str, str]]:
    """在事务外读出到期且未锁定的成功备份，交由写锁内逐条复核。"""
    store = backup_location(root)
    result: list[tuple[str, str]] = []
    seen_files: set[str] = set()
    async with sessions() as db:
        rows = await backup_page(db, None, 1000)
    for row in rows:
        if len(result) >= limit:
            break
        identifier = str(row["id"])
        if row["locked"] or row["file_id"] is None:
            continue
        try:
            ended = datetime.fromisoformat(str(row["ended_at"]))
        except (TypeError, ValueError):
            continue
        if ended.tzinfo is None or ended.astimezone(UTC) > cutoff:
            continue
        file_id = str(row["file_id"])
        if file_id in seen_files:
            continue
        if isinstance(store, LocalBackupStore):
            if not await _regular_file(store.path(f"{file_id}.zip")):
                continue
        elif not await asyncio.to_thread(store.exists, f"{file_id}.zip"):
            continue
        seen_files.add(file_id)
        result.append((identifier, file_id))
    return result


async def expire_backups(root: Path | object, now: datetime | None = None) -> int:
    """逐批在写锁内重新核对保留期与锁定状态，失败时恢复已移走的原文件。"""
    deleted = 0
    moment = now or datetime.now(UTC)
    while True:
        async with sessions() as db:
            plan = await read_plan(db)
        async with sessions() as reader:
            if "restore" in await pending_kinds(reader):
                break
        cutoff = moment - timedelta(days=plan.retention_days)
        candidates = await _candidates(root, cutoff, BATCH_SIZE, plan.retention_days)
        if not candidates:
            break
        removed = 0
        for identifier, file_id in candidates:
            if await _expire_one(root, identifier, file_id, cutoff, plan.retention_days):
                removed += 1
                deleted += 1
        if len(candidates) < BATCH_SIZE or not removed:
            break
    if deleted:
        catalog_events.task_progress()
    return deleted


async def _expire_one(
    root: Path | object, identifier: str, file_id: str, cutoff: datetime, days: int
) -> bool:
    """单个备份的到期清理：同事务核对锁、保留期、版本与文件，先移走再删除登记。"""
    store = backup_location(root)
    key = str(uuid5(NAMESPACE_URL, f"backup-expire/{identifier}/{file_id}"))
    fingerprint = f"backup-expire/{identifier}"
    source_name = f"{file_id}.zip"
    tombstone_name = f".expiring-{identifier}-{uuid4().hex}.zip"
    moved = False
    committed = False
    try:
        async with sessions.begin() as db:
            await lock_catalog(db)
            plan = await read_plan(db)
            if plan.retention_days != days:
                return False
            if "restore" in await pending_kinds(db):
                return False
            job = await task(db, identifier)
            if not job or job["kind"] != "backup" or job["status"] != "succeeded":
                return False
            try:
                ended = datetime.fromisoformat(str(job["ended_at"]))
            except (TypeError, ValueError):
                return False
            if ended.tzinfo is None or ended.astimezone(UTC) > cutoff:
                return False
            state = await backup_record_state(db, identifier)
            _current, locked = state if state else (0, False)
            if locked or await backup_file_id(db, identifier) != file_id:
                return False
            if isinstance(store, LocalBackupStore):
                if not await _regular_file(store.path(source_name)):
                    return False
                try:
                    await asyncio.to_thread(store.hide, source_name, tombstone_name)
                except OSError:
                    return False
            else:
                if not await asyncio.to_thread(store.exists, source_name):
                    return False
                try:
                    await asyncio.to_thread(store.hide, source_name, tombstone_name)
                except (OSError, RuntimeError):
                    return False
            moved = True
            await delete_backup_rows(db, identifier)
            await remember(db, key, fingerprint, identifier)
            await record_operation(db, "backup-expire", identifier, request_id=None, task_id=identifier)
        committed = True
    finally:
        if not committed and moved:
            try:
                await asyncio.to_thread(store.unhide, tombstone_name, source_name)
            except (OSError, RuntimeError) as exc:
                logger.error("backup_restore_error=%s", type(exc).__name__)
    if moved:
        try:
            await asyncio.to_thread(store.discard_hidden, tombstone_name)
        except (OSError, RuntimeError) as exc:
            logger.error("backup_cleanup_error=%s", type(exc).__name__)
    log_event("backups", "backup_expired", "info", message="到期备份已按保留期自动清理", task_id=identifier)
    return True


async def monitor_backup_expiry(root: Path | object) -> None:
    """独立检查到期备份；失败只记录异常类型，不向日志暴露文件名或备注。"""
    while True:
        try:
            await expire_backups(root)
        except (SQLAlchemyError, ValueError, RuntimeError, OSError) as exc:
            logger.error("backup_expire_error=%s", type(exc).__name__)
            log_event(
                "backups",
                "backup_expire_error",
                "error",
                message="到期备份自动清理失败",
                error_type=type(exc).__name__,
            )
        await asyncio.sleep(CHECK_SECONDS)
