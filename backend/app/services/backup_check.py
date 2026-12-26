"""手动核对登记备份，仅返回清单中的非敏感摘要。"""

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID
from zipfile import BadZipFile
from zlib import error as ZlibError

from app.services.backup import verify_package
from app.services.backup_store import backup_location, cleanup_materialized
from app.services.errors import Conflict
from app.services.restore import materialize_artifact


def _inspect(path: Path) -> dict[str, str | int | None]:
    before = path.stat(follow_symlinks=False)
    manifest = verify_package(path)
    after = path.stat(follow_symlinks=False)
    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
        after.st_dev,
        after.st_ino,
        after.st_size,
        after.st_mtime_ns,
    ):
        raise ValueError("校验期间文件发生变化")
    counts = manifest["counts"]
    return {
        "format": manifest["format"],
        "revision": manifest["revision"],
        "database_type": manifest.get("database_type"),
        "storage_type": manifest.get("storage_type"),
        "websites": counts["websites"],
        "categories": counts["categories"],
        "files": counts["stored_files"],
        "checked_at": datetime.now(UTC).isoformat(),
    }


async def inspect_backup(root: Path | object, task_id: UUID) -> dict[str, str | int | None]:
    """请求取消时仍等待读取线程退出，避免提前释放并发名额。"""
    temp: Path | None = None
    try:
        path, temp = await materialize_artifact(backup_location(root), str(task_id))
        worker = asyncio.create_task(asyncio.to_thread(_inspect, path))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            await asyncio.gather(worker, return_exceptions=True)
            raise
    except (
        BadZipFile,
        ZlibError,
        EOFError,
        OSError,
        RuntimeError,
        ValueError,
        LookupError,
        TypeError,
    ) as exc:
        raise Conflict("BACKUP_INVALID", "无法通过校验，请核对备份文件、格式版本和清单") from exc
    finally:
        cleanup_materialized(temp)
