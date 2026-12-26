"""独立逻辑备份包。先暂存一致性快照，再在数据库事务外复制不可变资源。"""

import asyncio
import json
import os
import shutil
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import UUID
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from app.repositories.backup import BACKUP_REVISIONS, TABLES, batches, snapshot
from app.repositories.catalog import catalog_state
from app.repositories.files import files
from app.repositories.icon_library import LIBRARY_KEY, library_file_ids, parse_library
from app.services.backup_store import BackupStore, LocalBackupStore, backup_location
from app.services.files import FILE_PREFIX, Storage
from app.services.storage_runtime import storage_kind

FORMAT = 1
CHUNK = 256 * 1024
MAX_BYTES = 4 * 1024**3
MAX_ENTRIES = 50000
MAX_MANIFEST = 16 * 1024**2


def _json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def logical_size(rows: list[dict[str, Any]]) -> int:
    """与快照写入使用相同编码，每条记录另计一个换行字节。"""
    return sum(len(_json(row)) + 1 for row in rows)


def protection_budget(logical: int, objects: int, entries: int) -> int:
    """暂存 JSONL 与 ZIP 同时存在，预估不扣压缩收益，另留压缩开销和条目元数据。"""
    entry_allowance = 512
    return logical * 2 + logical // 100 + objects + entries * entry_allowance + 1024**2


def volume_free(root: Path) -> int | None:
    """查询指定卷，容量不可读时仍允许查看预览。"""
    try:
        return shutil.disk_usage(root).free
    except OSError:
        return None


def _append(path: Path, rows: list[dict[str, Any]], budget: int) -> int:
    with path.open("ab") as output:
        for row in rows:
            line = _json(row) + b"\n"
            budget -= len(line)
            if budget < 0:
                raise ValueError("备份数据超过大小限制")
            output.write(line)
    return budget


async def _snapshot(folder: Path) -> dict[str, Any]:
    remaining = MAX_BYTES - MAX_MANIFEST
    counts: dict[str, int] = {}
    async with snapshot() as (db, revision):
        created = datetime.now(UTC).isoformat()
        database_type = db.get_bind().dialect.name
        state = await catalog_state(db)
        for table in (*TABLES, files):
            path = folder / f"{table.name}.jsonl"
            await asyncio.to_thread(path.touch)
            counts[table.name] = 0
            async for rows in batches(db, table):
                remaining = await asyncio.to_thread(_append, path, rows, remaining)
                counts[table.name] += len(rows)
    return {
        "state": state,
        "format": FORMAT,
        "revision": revision,
        "created_at": created,
        "database_type": database_type,
        "counts": counts,
    }


def _pack(folder: Path, storage: Storage, manifest: dict[str, Any]) -> None:
    checks: dict[str, str] = {}
    refs: set[str] = set()
    with (folder / "websites.jsonl").open("rb") as source:
        for line in source:
            row = json.loads(line)
            for icon in (row["icon"], row["cover_image"]):
                if not icon or not icon.startswith(FILE_PREFIX):
                    continue
                refs.add(str(UUID(icon.removeprefix(FILE_PREFIX))))
                if len(refs) > MAX_ENTRIES - len(TABLES) - 2:
                    raise ValueError("备份资源数量超限")
    with (folder / "shared_settings.jsonl").open("rb") as source:
        for line in source:
            row = json.loads(line)
            if row["key"] == LIBRARY_KEY:
                library_document = parse_library(int(row["version"]), str(row["payload"]))
                refs.update(library_file_ids(library_document))
                if len(refs) > MAX_ENTRIES - len(TABLES) - 2:
                    raise ValueError("备份资源数量超限")
    remaining = MAX_BYTES - MAX_MANIFEST
    with ZipFile(folder / "backup.zip", "x", ZIP_DEFLATED) as archive:
        for path in sorted(folder.glob("*.jsonl")):
            digest = sha256()
            with (
                path.open("rb") as source,
                archive.open(path.name, "w", force_zip64=True) as output,
            ):
                while chunk := source.read(CHUNK):
                    remaining -= len(chunk)
                    digest.update(chunk)
                    output.write(chunk)
            checks[path.name] = digest.hexdigest()
        with (folder / "stored_files.jsonl").open("rb") as source:
            for line in source:
                row = json.loads(line)
                refs.remove(row["id"])
                remaining -= row["size"]
                if remaining < 0:
                    raise ValueError("备份资源大小超限")
                content = storage.read(row["digest"], row["size"])
                name = f"objects/{row['digest']}"
                if sha256(content).hexdigest() != row["digest"] or len(content) != row["size"]:
                    raise ValueError("备份资源校验失败")
                archive.writestr(name, content, compress_type=ZIP_STORED)
                checks[name] = row["digest"]
        if refs:
            raise ValueError("网站引用的资源缺少登记记录")
        document = _json({**manifest, "sha256": checks})
        if len(document) > MAX_MANIFEST:
            raise ValueError("备份清单过大")
        archive.writestr("manifest.json", document)


def verify_package(path: Path) -> dict[str, Any]:
    """流式校验包结构与逐项摘要，不解压到磁盘，不写业务库。"""
    with ZipFile(path) as archive:
        entries = archive.infolist()
        names = {entry.filename for entry in entries}
        if len(entries) > MAX_ENTRIES or len(names) != len(entries) or "manifest.json" not in names:
            raise ValueError("备份条目异常")
        for entry in entries:
            if (
                entry.orig_filename != entry.filename
                or entry.flag_bits & 1
                or entry.compress_type not in (ZIP_DEFLATED, ZIP_STORED)
                or (entry.external_attr >> 16) & 0o170000 not in (0, 0o100000)
            ):
                raise ValueError("不支持加密、链接或特殊压缩条目")
        if sum(entry.file_size for entry in entries) > MAX_BYTES:
            raise ValueError("备份解压大小超限")
        if archive.getinfo("manifest.json").file_size > MAX_MANIFEST:
            raise ValueError("备份清单过大")
        manifest = json.loads(archive.read("manifest.json"))
        if (
            not isinstance(manifest, dict)
            or manifest.get("format") != FORMAT
            or manifest.get("revision") not in BACKUP_REVISIONS
        ):
            raise ValueError("备份版本不兼容")
        if manifest.get("database_type") not in (None, "sqlite", "postgresql") or manifest.get(
            "storage_type"
        ) not in (None, "local", "s3"):
            raise ValueError("备份来源类型无效")
        checks = manifest.get("sha256")
        required = {f"{table.name}.jsonl" for table in (*TABLES, files)}
        if (
            not isinstance(checks, dict)
            or set(checks) != names - {"manifest.json"}
            or not required <= names
        ):
            raise ValueError("备份缺少数据或摘要")
        counts = manifest.get("counts")
        if not isinstance(counts, dict) or set(counts) != {
            table.name for table in (*TABLES, files)
        }:
            raise ValueError("备份缺少记录数量")
        remaining = MAX_BYTES - archive.getinfo("manifest.json").file_size
        for name, expected in checks.items():
            if (
                not isinstance(expected, str)
                or len(expected) != 64
                or any(char not in "0123456789abcdef" for char in expected)
                or (name not in required and name != f"objects/{expected}")
            ):
                raise ValueError("条目路径或摘要不合法")
            digest = sha256()
            lines = 0
            trailing_line = False
            with archive.open(name) as source:
                while chunk := source.read(CHUNK):
                    if name in required:
                        lines += chunk.count(b"\n")
                        trailing_line = not chunk.endswith(b"\n")
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise ValueError("实际解压大小超限")
                    digest.update(chunk)
            if name in required:
                count = counts[name.removesuffix(".jsonl")]
                if type(count) is not int or count != lines + int(trailing_line):
                    raise ValueError("备份记录数量与清单不符")
            if digest.hexdigest() != expected:
                raise ValueError("备份内容或路径校验失败")
    return manifest


def _finish(folder: Path, storage: Storage, manifest: dict[str, Any], target: Path) -> None:
    _pack(folder, storage, manifest)
    archive = folder / "backup.zip"
    verify_package(archive)
    with archive.open("rb+") as stream:
        os.fsync(stream.fileno())
    os.link(archive, target)


def _finish_archive(folder: Path, storage: Storage, manifest: dict[str, Any]) -> Path:
    """打包、校验并落盘，返回可读取的 ZIP 路径（S3 备份位置由此上传）。"""
    _pack(folder, storage, manifest)
    archive = folder / "backup.zip"
    verify_package(archive)
    with archive.open("rb+") as stream:
        os.fsync(stream.fileno())
    return archive


async def _archive_worker(folder: Path, storage: Storage, manifest: dict[str, Any]) -> Path:
    """在线程池打包并返回 ZIP 路径，保留为独立协程以满足任务类型标注。"""
    return await asyncio.to_thread(_finish_archive, folder, storage, manifest)


async def create_package(
    root: Path | BackupStore, identifier: UUID, storage: Storage
) -> Path | None:
    """校验完成后原子发布，不覆盖同编号的已有备份；S3 位置直接上传独立对象。"""
    store = backup_location(root)
    name = f"{identifier}.zip"
    if isinstance(store, LocalBackupStore):
        target = store.path(name)
        await asyncio.to_thread(store.root.mkdir, parents=True, exist_ok=True)
        with TemporaryDirectory(dir=store.root) as folder_name:
            folder = Path(folder_name)
            manifest = await _snapshot(folder)
            kind = storage_kind(storage)
            if kind in ("local", "s3"):
                manifest["storage_type"] = kind
            worker = asyncio.create_task(
                asyncio.to_thread(_finish, folder, storage, manifest, target)
            )
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                await worker
                raise
        return target
    with TemporaryDirectory() as folder_name:
        folder = Path(folder_name)
        manifest = await _snapshot(folder)
        kind = storage_kind(storage)
        if kind in ("local", "s3"):
            manifest["storage_type"] = kind
        archive_task = asyncio.create_task(_archive_worker(folder, storage, manifest))
        try:
            archive = await asyncio.shield(archive_task)
        except asyncio.CancelledError:
            await archive_task
            raise
        content = await asyncio.to_thread(archive.read_bytes)
        await asyncio.to_thread(store.write_bytes, name, content)
    return None
