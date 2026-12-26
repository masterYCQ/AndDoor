"""R27 文件清理：过期临时/导出文件的自动与二次确认清理、无引用登记文件预览与清理。"""

import asyncio
import os
import re
import stat
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import sessions
from app.core.request_log import current_request_id
from app.core.runtime_logging import log_event
from app.repositories import files as file_repo
from app.repositories import service_state
from app.repositories.file_usage import unreferenced_by_ids, unreferenced_files, unreferenced_totals
from app.repositories.icon_library import LIBRARY_KEY, library_file_ids, parse_library
from app.repositories.operation_audit import record_operation
from app.repositories.recycle import lock_catalog
from app.repositories.settings import settings
from app.schemas.storage import (
    FileCleanupConfig,
    FileCleanupPreview,
    FileCleanupReport,
    FileCleanupResult,
)
from app.services.errors import Conflict
from app.services.files import FILE_PREFIX, LocalStorage, Storage
from app.services.storage_runtime import local_root, unwrap

CLEANUP_KEY = "file-cleanup"
REPORT_KEY = "file-cleanup-report"
DEFAULT_TEMP_HOURS = 24
BATCH_SIZE = 200
MAX_ROUNDS = 10000
TEMP_DIRNAME = "tmp"
EXPORT_DIRNAME = "exports"
CHECK_SECONDS = 3600
_TEMP_NAME = re.compile(r"^[a-f0-9]{16,64}(?:\.[a-z0-9]{1,8})?$")
_EXPORT_NAME = re.compile(
    r"^[a-z][a-z0-9-]{1,32}-[a-f0-9-]{8,40}(?:-\d{4})?\.(?:csv|json|xlsx|txt)$"
)


def cleanup_root(storage: Storage, backup_root: Path) -> Path:
    """本地存储使用其根目录；远程存储的临时与导出目录位于本机文件根目录下。"""
    inner = unwrap(storage)
    if isinstance(inner, LocalStorage):
        return inner.root
    return local_root(backup_root)


async def _read_report(db: AsyncSession) -> FileCleanupReport:
    row = await service_state.read(db, REPORT_KEY)
    if row is None:
        return FileCleanupReport()
    _version, payload = row
    return FileCleanupReport.model_validate_json(payload)


async def read_config(db: AsyncSession) -> FileCleanupConfig:
    """读取共享清理保留期与服务端最近一次检查摘要。"""
    row = await service_state.read(db, CLEANUP_KEY)
    report = await _read_report(db)
    if row is None:
        return FileCleanupConfig(
            version=0, temp_retention_hours=DEFAULT_TEMP_HOURS, report=report
        )
    version, payload = row
    document = FileCleanupConfig.model_validate_json(payload)
    if document.version != version:
        raise ValueError("文件清理配置版本不一致")
    return document.model_copy(update={"report": report})


async def store_config(db: AsyncSession, change: FileCleanupConfig) -> FileCleanupConfig:
    """按版本保存保留期；检查摘要单独保存，不干扰策略的乐观锁版本。"""
    current = await read_config(db)
    if current.version != change.version:
        raise Conflict("VERSION_CONFLICT", "文件清理配置已变化，请核对后重新保存")
    updated = FileCleanupConfig(
        version=change.version + 1,
        temp_retention_hours=change.temp_retention_hours,
    )
    stored = None if change.version == 0 else change.version
    if not await service_state.replace(db, CLEANUP_KEY, stored, updated.model_dump_json()):
        raise Conflict("VERSION_CONFLICT", "文件清理配置已变化，请核对后重新保存")
    return updated.model_copy(update={"report": current.report})


async def _library_ids(db: AsyncSession) -> list[str]:
    row = (
        await db.execute(settings.select().where(settings.c.key == LIBRARY_KEY))
    ).mappings().first()
    if row is None:
        return []
    return sorted(library_file_ids(parse_library(int(row["version"]), str(row["payload"]))))


def _scan_directory(
    directory: Path, pattern: re.Pattern[str], cutoff: float
) -> list[tuple[Path, int]]:
    """只列出符合命名规则且早于截止时间的普通文件，不跟随链接。"""
    result: list[tuple[Path, int]] = []
    if not directory.is_dir() or directory.is_symlink():
        return result
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return result
    for entry in entries:
        if not pattern.fullmatch(entry.name):
            continue
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) and info.st_mtime <= cutoff:
            result.append((Path(entry.path), info.st_size))
    return sorted(result, key=lambda item: item[0].name)


def _temporary_preview(
    root: Path, hours: int, now: datetime
) -> tuple[list[tuple[Path, int]], list[tuple[Path, int]]]:
    cutoff = (now - timedelta(hours=hours)).timestamp()
    temporary = _scan_directory(root / TEMP_DIRNAME, _TEMP_NAME, cutoff)
    exports = _scan_directory(root / EXPORT_DIRNAME, _EXPORT_NAME, cutoff)
    return temporary, exports


async def preview(
    db: AsyncSession, storage: Storage, backup_root: Path, now: datetime | None = None
) -> FileCleanupPreview:
    """预览当前可清理对象与预计释放空间，不删除任何内容。"""
    moment = now or datetime.now(UTC)
    config = await read_config(db)
    root = cleanup_root(storage, backup_root)
    temporary, exports = await asyncio.to_thread(
        _temporary_preview, root, config.temp_retention_hours, moment
    )
    library = await _library_ids(db)
    count, size = await unreferenced_totals(db, FILE_PREFIX, library_ids=library)
    temp_count, temp_bytes = len(temporary), sum(item[1] for item in temporary)
    export_count, export_bytes = len(exports), sum(item[1] for item in exports)
    return FileCleanupPreview(
        temp_retention_hours=config.temp_retention_hours,
        cutoff=(moment - timedelta(hours=config.temp_retention_hours)).isoformat(),
        unreferenced_count=count,
        unreferenced_bytes=size,
        expired_temp_count=temp_count,
        expired_temp_bytes=temp_bytes,
        expired_export_count=export_count,
        expired_export_bytes=export_bytes,
        total_count=count + temp_count + export_count,
        total_bytes=size + temp_bytes + export_bytes,
        last_check_at=config.report.last_check_at,
    )


async def _save_report(
    moment: datetime, deleted_temp: int, deleted_exports: int, extra: FileCleanupReport | None = None
) -> None:
    report = extra or FileCleanupReport(
        last_check_at=moment.isoformat(),
        expired_temp_count=deleted_temp,
        expired_export_count=deleted_exports,
    )
    async with sessions.begin() as db:
        await lock_catalog(db)
        existing = await service_state.read(db, REPORT_KEY)
        version = existing[0] if existing else None
        await service_state.replace(db, REPORT_KEY, version, report.model_dump_json())


async def _purge_temporary(root: Path, hours: int, moment: datetime) -> tuple[int, int, int]:
    """删除过期临时与导出文件，返回临时数、导出数与释放字节数。"""
    temporary, exports = await asyncio.to_thread(_temporary_preview, root, hours, moment)
    deleted_temp = deleted_exports = freed = 0
    for path, size in [*temporary, *exports]:
        try:
            await asyncio.to_thread(path.unlink)
        except OSError:
            continue
        freed += size
        if path.parent.name == EXPORT_DIRNAME:
            deleted_exports += 1
        else:
            deleted_temp += 1
    return deleted_temp, deleted_exports, freed


async def _detach_unreferenced_local(inner: LocalStorage) -> tuple[list[tuple[str, str, int]], int, int]:
    """锁外挑选一批无引用登记文件并移走对象，随后在写锁内再次复核引用。"""
    async with sessions() as db:
        library = await _library_ids(db)
        rows = await unreferenced_files(db, FILE_PREFIX, BATCH_SIZE, library_ids=library)
    if not rows:
        return [], 0, 0
    moved: list[tuple[str, str, int]] = []
    failed = 0
    for row in rows:
        try:
            token = await asyncio.to_thread(inner.detach, str(row["digest"]))
        except OSError:
            failed += 1
            continue
        if token is None:
            failed += 1
            continue
        moved.append((str(row["id"]), token, int(row["size"])))
    return moved, len(rows), failed


async def _commit_unreferenced_local(
    inner: LocalStorage, moved: list[tuple[str, str, int]]
) -> tuple[int, int, list[tuple[str, str]]]:
    """写锁内再次确认仍无引用后删除登记；已重新引用的对象恢复原位。"""
    del inner
    identifiers = [identifier for identifier, _, _ in moved]
    sizes = {identifier: size for identifier, _, size in moved}
    tokens = {identifier: token for identifier, token, _ in moved}
    async with sessions.begin() as db:
        await lock_catalog(db)
        library = await _library_ids(db)
        eligible = await unreferenced_by_ids(db, FILE_PREFIX, identifiers, library_ids=library)
        removable = [identifier for identifier in identifiers if identifier in eligible]
        if removable:
            await file_repo.delete_rows(db, removable)
    keep = [(identifier, tokens[identifier]) for identifier, _, _ in moved if identifier not in removable]
    freed = sum(sizes[identifier] for identifier in removable)
    return len(removable), freed, keep


async def _clean_local(inner: LocalStorage, include_unreferenced: bool) -> tuple[int, int, int]:
    deleted = freed = failed = 0
    if not include_unreferenced:
        return deleted, freed, failed
    for _round in range(MAX_ROUNDS):
        moved, seen, move_failed = await _detach_unreferenced_local(inner)
        failed += move_failed
        if not moved:
            break
        committed, chunk_freed, keep = await _commit_unreferenced_local(inner, moved)
        freed += chunk_freed
        deleted += committed
        for digest, token in keep:
            with suppress(OSError, ValueError):
                await asyncio.to_thread(inner.reattach, digest, token)
        for _identifier, token, _size in moved:
            await asyncio.to_thread(inner.purge_detached, token)
        if seen < BATCH_SIZE or committed == 0:
            break
    return deleted, freed, failed


async def _clean_remote(inner: Any, include_unreferenced: bool) -> tuple[int, int, int]:
    """远程对象存储按批先删登记后删对象；删除对象失败仅计数，不回滚已删登记。"""
    deleted = freed = failed = 0
    if not include_unreferenced:
        return deleted, freed, failed
    while True:
        async with sessions.begin() as db:
            await lock_catalog(db)
            library = await _library_ids(db)
            rows = await unreferenced_files(db, FILE_PREFIX, BATCH_SIZE, library_ids=library)
            if not rows:
                break
            await file_repo.delete_rows(db, [str(row["id"]) for row in rows])
        for row in rows:
            try:
                await asyncio.to_thread(inner.discard_new, str(row["digest"]))
            except (OSError, ValueError):
                failed += 1
                continue
            deleted += 1
            freed += int(row["size"])
        if len(rows) < BATCH_SIZE:
            break
    return deleted, freed, failed


async def clean(
    storage: Storage,
    backup_root: Path,
    *,
    include_unreferenced: bool = True,
    include_temporary: bool = True,
    now: datetime | None = None,
) -> FileCleanupResult:
    """清理预览范围内的对象：无引用文件在写锁内复核引用，失败恢复原文件。"""
    moment = now or datetime.now(UTC)
    root = cleanup_root(storage, backup_root)
    inner = unwrap(storage)
    async with sessions() as db:
        hours = (await read_config(db)).temp_retention_hours
    deleted_temp = deleted_exports = freed = 0
    if include_temporary:
        deleted_temp, deleted_exports, temp_freed = await _purge_temporary(root, hours, moment)
        freed += temp_freed
    if include_unreferenced and isinstance(inner, LocalStorage):
        deleted_unref, unref_freed, failed = await _clean_local(inner, True)
    elif include_unreferenced:
        deleted_unref, unref_freed, failed = await _clean_remote(inner, True)
    else:
        deleted_unref, unref_freed, failed = 0, 0, 0
    freed += unref_freed
    await _save_report(moment, deleted_temp, deleted_exports)
    async with sessions() as db:
        current = await preview(db, storage, backup_root, moment)
    log_event(
        "files",
        "file_cleanup",
        "info",
        message=f"文件清理完成：删除 {deleted_unref + deleted_temp + deleted_exports} 个对象",
    )
    return FileCleanupResult(
        deleted_unreferenced=deleted_unref,
        deleted_temp=deleted_temp,
        deleted_exports=deleted_exports,
        deleted_total=deleted_unref + deleted_temp + deleted_exports,
        freed_bytes=freed,
        failed=failed,
        preview=current,
    )


async def record_check(storage: Storage, backup_root: Path) -> FileCleanupReport:
    """定期检查只记录无引用与过期临时文件摘要，不删除任何对象。"""
    moment = datetime.now(UTC)
    async with sessions() as db:
        config = await read_config(db)
        root = cleanup_root(storage, backup_root)
        temporary, exports = await asyncio.to_thread(
            _temporary_preview, root, config.temp_retention_hours, moment
        )
        library = await _library_ids(db)
        count, size = await unreferenced_totals(db, FILE_PREFIX, library_ids=library)
    report = FileCleanupReport(
        last_check_at=moment.isoformat(),
        unreferenced_count=count,
        unreferenced_bytes=size,
        expired_temp_count=len(temporary),
        expired_temp_bytes=sum(item[1] for item in temporary),
        expired_export_count=len(exports),
        expired_export_bytes=sum(item[1] for item in exports),
    )
    await _save_report(moment, 0, 0, report)
    return report


async def purge_expired_files(
    storage: Storage, backup_root: Path, now: datetime | None = None
) -> tuple[int, int, int]:
    """按当前保留期清理过期临时与导出文件，返回临时数、导出数与释放字节数。

    只处理 tmp/exports 目录内命名规范且早于截止时间的普通文件；无引用登记文件
    仍由成员预览并二次确认清理。仅在实际删除文件时记录运行日志事件。
    """
    moment = now or datetime.now(UTC)
    root = cleanup_root(storage, backup_root)
    async with sessions() as db:
        hours = (await read_config(db)).temp_retention_hours
    deleted_temp, deleted_exports, freed = await _purge_temporary(root, hours, moment)
    if deleted_temp or deleted_exports:
        log_event(
            "files",
            "file_cleanup_auto",
            "info",
            message=(
                f"定期自动清理过期临时文件 {deleted_temp} 个、"
                f"导出文件 {deleted_exports} 个，释放 {freed} 字节"
            ),
        )
    return deleted_temp, deleted_exports, freed


async def monitor_file_cleanup(storage: Storage, backup_root: Path) -> None:
    """定期自动清理过期临时/导出文件并记录检查摘要；首轮只检查，失败只记录异常类型。

    首轮不删除文件，避免启动瞬间与正在进行的成员操作竞态；此后每轮先清理再记录摘要，
    两项互不影响，任一项失败均写固定脱敏事件。
    """
    first_round = True
    while True:
        if not first_round:
            try:
                await purge_expired_files(storage, backup_root)
            except (OSError, ValueError, RuntimeError):
                log_event(
                    "files",
                    "file_cleanup_auto_error",
                    "error",
                    message="定期自动清理临时与导出文件失败",
                )
        try:
            await record_check(storage, backup_root)
        except (OSError, ValueError, RuntimeError):
            log_event("files", "file_cleanup_check_error", "error", message="定期文件检查失败")
        first_round = False
        await asyncio.sleep(CHECK_SECONDS)


async def save_policy_command(key: str, version: int, hours: int) -> FileCleanupConfig:
    """幂等保存临时文件保留小时数；同键同内容重放返回当前配置。"""
    import json as json_module
    from hashlib import sha256

    from app.repositories.tasks import command_result, remember

    fingerprint = sha256(
        json_module.dumps(["file-cleanup-policy", hours], sort_keys=True).encode()
    ).hexdigest()
    async with sessions.begin() as db:
        await lock_catalog(db)
        known = await command_result(db, key)
        if known:
            if known[0] != fingerprint:
                raise Conflict("IDEMPOTENCY_CONFLICT", "请求标识已用于不同操作")
            return await read_config(db)
        saved = await store_config(
            db, FileCleanupConfig(version=version, temp_retention_hours=hours)
        )
        await remember(db, key, fingerprint, str(saved.version))
    return saved


async def clean_idempotent(
    key: str,
    storage: Storage,
    backup_root: Path,
    *,
    include_unreferenced: bool,
    include_temporary: bool,
) -> FileCleanupResult:
    """同一幂等键只执行一次清理，响应丢失时重放原结果摘要。"""
    import json as json_module
    from hashlib import sha256

    from app.repositories.tasks import command_result, remember

    fingerprint = sha256(
        json_module.dumps(
            ["file-cleanup", include_unreferenced, include_temporary], sort_keys=True
        ).encode()
    ).hexdigest()
    async with sessions() as db:
        known = await command_result(db, key)
    if known:
        if known[0] != fingerprint:
            raise Conflict("IDEMPOTENCY_CONFLICT", "请求标识已用于不同操作")
        return FileCleanupResult.model_validate_json(known[1])
    result = await clean(
        storage,
        backup_root,
        include_unreferenced=include_unreferenced,
        include_temporary=include_temporary,
    )
    async with sessions.begin() as db:
        known = await command_result(db, key)
        if known:
            if known[0] != fingerprint:
                raise Conflict("IDEMPOTENCY_CONFLICT", "请求标识已用于不同操作")
            return FileCleanupResult.model_validate_json(known[1])
        await remember(db, key, fingerprint, result.model_dump_json())
        await record_operation(
            db, "file-cleanup", "", request_id=current_request_id.get(), task_id=None
        )
    return result
