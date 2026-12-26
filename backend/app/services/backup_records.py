"""备份文件只读盘点及带版本的管理记录。"""

import asyncio
import json
import logging
import shutil
import stat
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID

from app.core.database import sessions
from app.core.request_log import current_request_id
from app.repositories.backup_plan import read_plan
from app.repositories.backups import (
    backup_file_id,
    backup_page,
    backup_record_state,
    backup_summary,
    delete_backup_rows,
    replace_record,
)
from app.repositories.operation_audit import record_operation
from app.repositories.recycle import lock_catalog
from app.repositories.tasks import command_result, pending_kinds, remember, task
from app.schemas.backup_plan import BackupRecord
from app.services.backup_store import LocalBackupStore, backup_location
from app.services.errors import Conflict
from app.services.events import catalog_events

logger = logging.getLogger(__name__)
PAGE_SIZE = 20


def _describe(root: object, rows: list[dict[str, Any]], days: int | None) -> None:
    cutoff = datetime.now(UTC) - timedelta(days=days) if days is not None else None
    store = backup_location(root)
    for row in rows:
        identifier = UUID(row.pop("file_id"))
        try:
            size = store.size(f"{identifier}.zip")
        except OSError:
            size = None
        row.update(
            version=row["version"] or 0,
            locked=bool(row["locked"]),
            name=row["name"] or "",
            note=row["note"] or "",
            size=size,
        )
        row["eligible"] = bool(
            cutoff
            and size
            and not row["locked"]
            and datetime.fromisoformat(row["ended_at"]) <= cutoff
        )


async def storage_usage(root: Path | object) -> dict[str, int | None]:
    """分批盘点成功备份，访问磁盘前释放会话，缺失文件单独计数。"""
    cursor = None
    size = available = missing = 0
    batch_size = 128
    while True:
        async with sessions() as db:
            rows = await backup_page(db, cursor, batch_size)
        if not rows:
            break
        await asyncio.to_thread(_describe, root, rows, None)
        for row in rows:
            if row["size"] is None:
                missing += 1
            else:
                available += 1
                size += row["size"]
        if len(rows) < batch_size:
            break
        cursor = rows[-1]["id"]
    store = backup_location(root)
    free = await asyncio.to_thread(store.free) if not isinstance(store, LocalBackupStore) else None
    if isinstance(store, LocalBackupStore):
        try:
            free = (await asyncio.to_thread(shutil.disk_usage, store.root)).free
        except OSError:
            free = None
    return {"bytes": size, "available": available, "unavailable": missing, "free": free}


async def inventory(
    root: Path | object, before: UUID | None, *, origin: str | None = None, locked: bool | None = None
) -> dict[str, Any]:
    """只检查本页登记文件，不读取包内数据或跟随文件链接。"""
    async with sessions() as db:
        plan = await read_plan(db)
        summary = await backup_summary(db)
        rows = await backup_page(
            db, str(before) if before else None, PAGE_SIZE + 1, origin=origin, locked=locked
        )
    page = rows[:PAGE_SIZE]
    await asyncio.to_thread(_describe, root, page, plan.retention_days)
    return {
        "items": page,
        "summary": summary,
        "before": page[-1]["id"] if len(rows) > PAGE_SIZE else None,
        "retention_days": plan.retention_days,
    }


async def manage(identifier: UUID, change: BackupRecord, key: UUID) -> str:
    """备份锁定独立于网站版本，重复写入只重放原有结果。"""
    target = str(identifier)
    values = change.model_dump()
    fingerprint = sha256(
        json.dumps(["backup-record", target, values], sort_keys=True).encode()
    ).hexdigest()
    async with sessions.begin() as db:
        await lock_catalog(db)
        known = await command_result(db, str(key))
        if known:
            if known[0] != fingerprint:
                raise Conflict("IDEMPOTENCY_CONFLICT", "请求标识已用于其他操作")
            return known[1]
        job = await task(db, target)
        if not job or job["kind"] != "backup" or job["status"] != "succeeded":
            raise Conflict("BACKUP_MISSING", "备份记录不可用")
        if not await replace_record(db, target, values):
            raise Conflict("VERSION_CONFLICT", "备份信息已变化，请核对最新锁定状态")
        await remember(db, str(key), fingerprint, target)
        await record_operation(
            db, "backup-record", target, request_id=current_request_id.get(), task_id=target
        )
    return target


async def delete_backup(identifier: UUID, version: int, key: UUID, root: Path | object) -> str:
    """二次确认后删除单个未锁定备份；先移走文件再提交登记删除，失败时恢复原文件。"""
    from app.services.backup_store import backup_location

    store = backup_location(root)
    target = str(identifier)
    fingerprint = sha256(
        json.dumps(["backup-delete", target, version], sort_keys=True).encode()
    ).hexdigest()
    moved: tuple[str, str] | None = None
    committed = False
    try:
        async with sessions.begin() as db:
            await lock_catalog(db)
            known = await command_result(db, str(key))
            if known:
                if known[0] != fingerprint:
                    raise Conflict("IDEMPOTENCY_CONFLICT", "请求标识已用于其他操作")
                return known[1]
            job = await task(db, target)
            if not job or job["kind"] != "backup" or job["status"] != "succeeded":
                raise Conflict("BACKUP_MISSING", "备份记录不可用")
            state = await backup_record_state(db, target)
            current, locked = state if state else (0, False)
            if current != version:
                raise Conflict("VERSION_CONFLICT", "备份信息已变化，请重新核对后再删除")
            if locked:
                raise Conflict("BACKUP_LOCKED", "备份已锁定，请先解锁后再删除")
            if "restore" in await pending_kinds(db):
                raise Conflict("TASK_CONFLICT", "恢复任务正在进行，暂不能删除备份")
            file_id = await backup_file_id(db, target)
            if not file_id:
                raise RuntimeError("备份任务缺少资源标识")
            source_name = f"{UUID(file_id)}.zip"
            tombstone_name = f".deleting-{target}-{key}.zip"
            if isinstance(store, LocalBackupStore):
                source = store.path(source_name)
                try:
                    info = await asyncio.to_thread(source.lstat)
                except FileNotFoundError:
                    info = None
                if info is not None:
                    if not stat.S_ISREG(info.st_mode):
                        raise Conflict("BACKUP_INVALID", "备份文件状态异常，请人工核对")
                    try:
                        await asyncio.to_thread(store.hide, source_name, tombstone_name)
                    except OSError as exc:
                        raise Conflict(
                            "BACKUP_BUSY", "备份文件正在使用或暂不可删除，请稍后重试"
                        ) from exc
                    moved = (tombstone_name, source_name)
            else:
                try:
                    present = await asyncio.to_thread(store.exists, source_name)
                    if present:
                        await asyncio.to_thread(store.hide, source_name, tombstone_name)
                        moved = (tombstone_name, source_name)
                except OSError as exc:
                    raise Conflict(
                        "BACKUP_BUSY", "备份文件正在使用或暂不可删除，请稍后重试"
                    ) from exc
            await delete_backup_rows(db, target)
            await remember(db, str(key), fingerprint, target)
            await record_operation(
                db,
                "backup-delete",
                target,
                request_id=current_request_id.get(),
                task_id=target,
            )
        committed = True
    finally:
        if not committed and moved is not None:
            try:
                await asyncio.to_thread(store.unhide, moved[0], moved[1])
            except (OSError, RuntimeError) as exc:
                logger.error("backup_restore_error=%s", type(exc).__name__)
    if moved is not None:
        try:
            await asyncio.to_thread(store.discard_hidden, moved[0])
        except (OSError, RuntimeError) as exc:
            logger.error("backup_cleanup_error=%s", type(exc).__name__)
    catalog_events.task_progress()
    return target
