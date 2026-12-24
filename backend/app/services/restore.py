"""增量恢复只补充缺失网站，在单次事务内写入分类、图标引用和网站。"""

import asyncio
import json
import logging
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID
from zipfile import BadZipFile, ZipFile
from zlib import error as ZlibError

from sqlalchemy.exc import SQLAlchemyError

from app.core.database import sessions
from app.repositories import tasks
from app.repositories.catalog import advance, catalog_state, sites
from app.repositories.full_restore import replace_shared
from app.repositories.recycle import lock_catalog
from app.repositories.restore import insert_missing, known_urls
from app.schemas.restore import RestoreCommand
from app.services.backup import CHUNK, verify_package
from app.services.events import catalog_events
from app.services.files import FILE_PREFIX, Storage
from app.services.full_restore import prepare_full
from app.services.restore_preview import _read, preview_token, records

logger = logging.getLogger(__name__)
MAX_RESTORE_BYTES = 128 * 1024**2


async def artifact(root: Path, task_id: str) -> Path:
    """仅接受已成功的服务端备份任务。"""
    async with sessions() as db:
        job = await tasks.task(db, task_id)
        if not job or job["kind"] != "backup" or job["status"] != "succeeded":
            raise ValueError("保护性备份或目标备份不可用")
        rows = await tasks.details(db, task_id)
    path = root / f"{UUID(rows[0]['site_id'])}.zip"
    if path.is_symlink() or not path.is_file():
        raise ValueError("备份文件不可用")
    return path


def prepare(
    path: Path, expected: str, known: set[str], storage: Storage
) -> tuple[list[dict[str, Any]], dict[str, str], dict[str, Any]]:
    """先验证内容并准备不可变对象，写库时不再访问存储。"""
    data = _read(path)
    if data["token"] != expected:
        raise ValueError("目标备份已变化")
    groups = {key: row["name"] for key, row in data["categories"].items()}
    entries = []
    copied: set[str] = set()
    with ZipFile(path) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        if sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest() != expected:
            raise ValueError("清单已变化")
        if archive.getinfo("websites.jsonl").file_size > MAX_RESTORE_BYTES:
            raise ValueError("恢复数据超限")
        with archive.open("websites.jsonl") as stream:
            checksum = sha256()
            while block := stream.read(CHUNK):
                checksum.update(block)
            if checksum.hexdigest() != manifest["sha256"]["websites.jsonl"]:
                raise ValueError("网站数据已变化")
        for row in records(archive, sites, manifest["counts"]["websites"]):
            if row["deleted_at"] is not None or row["url_key"] in known:
                continue
            for icon in (row["icon"], row["cover_image"]):
                if not icon or not icon.startswith(FILE_PREFIX) or icon in copied:
                    continue
                entry = data["icons"][icon.removeprefix(FILE_PREFIX)]
                digest = entry["digest"]
                with archive.open(f"objects/{digest}") as source:
                    content = source.read(entry["size"] + 1)
                if len(content) != entry["size"] or sha256(content).hexdigest() != digest:
                    raise ValueError("图标已变化")
                storage.put(digest, content)
                copied.add(icon)
            entries.append(row)
    return entries, groups, data["icons"]


async def restore_item(root: Path, storage: Storage, item: dict[str, Any]) -> str:
    """保护包失败、过期预览或冲突均不得修改共享数据。"""
    try:
        command = RestoreCommand.model_validate_json(item["payload"])
        state = command.state.model_dump()
        protection = await artifact(root, item["site_id"])
        manifest = await asyncio.to_thread(verify_package, protection)
        if manifest.get("state") != state:
            return "保护性备份与预览版本不一致，请重新预览"
        path = await artifact(root, str(command.source))
        source_manifest = await asyncio.to_thread(verify_package, path)
        digest = sha256(json.dumps(source_manifest, sort_keys=True).encode()).hexdigest()
        if preview_token(digest, command.source, command.mode, state) != command.token:
            return "目标备份或恢复方式已变化，请重新预览"
        async with sessions() as reader:
            if await catalog_state(reader) != state:
                return "目录或访问统计已变化，请重新预览"
            known = await known_urls(reader)
        tables = None
        if command.mode == "full":
            tables = await asyncio.to_thread(prepare_full, path, digest, storage)
        else:
            entries, groups, icons = await asyncio.to_thread(prepare, path, digest, known, storage)
            if not entries:
                return "没有可补充的网站"
        async with sessions.begin() as db:
            await lock_catalog(db)
            if await catalog_state(db) != state:
                return "目录已发生变化，已停止恢复"
            if tables is not None:
                await replace_shared(db, tables, state["version"], FILE_PREFIX)
            else:
                await insert_missing(db, entries, groups, icons, FILE_PREFIX)
            await advance(db)
            await tasks.remember(db, item["operation_id"], command.token, item["task_id"])
    except (
        BadZipFile,
        ZlibError,
        EOFError,
        OSError,
        SQLAlchemyError,
        RuntimeError,
        ValueError,
        LookupError,
        TypeError,
        OverflowError,
    ) as exc:
        # 后台任务边界只记录类型，不暴露备份正文、文件路径或 SQL 参数。
        logger.error("task_id=%s restore_error=%s", item["task_id"], type(exc).__name__)
        return "恢复失败，请核对保护性备份、文件完整性及目录版本"
    catalog_events.publish()
    return ""
