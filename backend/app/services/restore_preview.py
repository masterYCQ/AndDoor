"""只读恢复预览。检查共享记录、资源和网址后，按统一网址键匹配目录。"""

import asyncio
import json
from collections.abc import Iterator
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID
from zipfile import BadZipFile, ZipFile
from zlib import error as ZlibError

from app.core.database import sessions
from app.repositories.backup import (
    COVER_BACKUP_REVISIONS,
    PHONETIC_BACKUP_REVISIONS,
    TABLES,
    batches,
    snapshot,
)
from app.repositories.catalog import catalog_state, categories, sites
from app.repositories.files import files
from app.repositories.icon_library import LIBRARY_KEY, library_file_ids, parse_library
from app.repositories.tasks import task
from app.schemas.catalog import Website
from app.schemas.cover import GeneratedCover
from app.services.backup import logical_size, protection_budget, verify_package, volume_free
from app.services.backup_store import LocalBackupStore, backup_location, cleanup_materialized
from app.services.errors import Conflict
from app.services.files import FILE_PREFIX, MAX_ICON
from app.services.phonetics import search_keys

MAX_LINE = 2 * 1024**2
MAX_DIRECTORY = 100000
PAGE_SIZE = 50


def records(archive: ZipFile, table: Any, expected: int) -> Iterator[dict[str, Any]]:
    """逐行限制大小并检查字段白名单及清单计数。"""
    fields = set(table.c.keys())
    revision = json.loads(archive.read("manifest.json"))["revision"] if table is sites else None
    legacy = revision in ("0008", "0009", "0010")
    count = 0
    with archive.open(f"{table.name}.jsonl") as stream:
        while line := stream.readline(MAX_LINE + 1):
            if len(line) > MAX_LINE:
                raise ValueError("记录过大")
            row = json.loads(line)
            if table is sites and isinstance(row, dict):
                if legacy:
                    if "cover" in row:
                        raise ValueError("旧版网站记录含未知字段")
                    row["cover"] = None
                if revision not in COVER_BACKUP_REVISIONS:
                    if "cover_image" in row or "cover_source" in row:
                        raise ValueError("旧版记录含手动封面字段")
                    row.update(cover_image=None, cover_source=None)
                if revision not in PHONETIC_BACKUP_REVISIONS:
                    # 旧包不含写入时检索键，读取时按名称补齐，与迁移回填结果一致。
                    if "pinyin" in row or "initials" in row:
                        raise ValueError("旧版记录含拼音检索键字段")
                    name = row.get("name")
                    keys = search_keys(name) if isinstance(name, str) else ("", "")
                    row["pinyin"], row["initials"] = keys
                if not isinstance(row.get("pinyin"), str) or not isinstance(
                    row.get("initials"), str
                ):
                    raise ValueError("拼音检索键无效")
                image = row.get("cover_image")
                if image is not None:
                    if (
                        not isinstance(image, str)
                        or not image.startswith(FILE_PREFIX)
                        or image != FILE_PREFIX + str(UUID(image.removeprefix(FILE_PREFIX)))
                        or row.get("cover_source") not in ("upload", "screenshot")
                        or row.get("cover") is not None
                    ):
                        raise ValueError("手动封面引用无效")
                elif row.get("cover_source") is not None:
                    raise ValueError("手动封面缺少图片")
                if row.get("cover") is not None:
                    if not isinstance(row["cover"], str) or len(row["cover"]) > 512:
                        raise ValueError("封面配置无效")
                    row["cover"] = GeneratedCover.model_validate_json(
                        row["cover"]
                    ).model_dump_json()
            if not isinstance(row, dict) or set(row) != fields:
                raise ValueError("记录字段不匹配")
            count += 1
            yield row
    if type(expected) is not int or count != expected:
        raise ValueError("记录数不匹配")


def _summary(row: dict[str, Any]) -> dict[str, Any]:
    # 不在预览中回传网址、联系方式和图标正文。版本号只用于并发保护。
    fields = {key: value for key, value in row.items() if key not in {"version", "updated_at"}}
    return {
        "name": row["name"],
        "deleted": row["deleted_at"] is not None,
        "categories": row["category_id"],
        "icons": [
            value.removeprefix(FILE_PREFIX)
            for value in (row["icon"], row["cover_image"])
            if value and value.startswith(FILE_PREFIX)
        ],
        "signature": sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest(),
    }


def _read(path: Path) -> dict[str, Any]:
    manifest = verify_package(path)
    token = sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
    counts = manifest["counts"]
    created = datetime.fromisoformat(manifest["created_at"])
    if created.tzinfo is None or not isinstance(counts, dict):
        raise ValueError("清单无效")
    output: dict[str, Any] = {}
    groups: dict[str, Any] = {}
    assets: dict[str, Any] = {}
    names: set[str] = set()
    ids: set[str] = set()
    icons: set[str] = set()
    with ZipFile(path) as archive:
        logical_bytes = sum(
            archive.getinfo(f"{table.name}.jsonl").file_size for table in (*TABLES, files)
        )
        for table in (*TABLES, files):
            name = table.name
            if name in ("websites", "categories", "stored_files") and counts[name] > MAX_DIRECTORY:
                raise ValueError("目录规模超限")
            for row in records(archive, table, counts[name]):
                if name == "categories":
                    group = str(UUID(row["id"]))
                    if (
                        group in groups
                        or not isinstance(row["name"], str)
                        or not row["name"].strip()
                    ):
                        raise ValueError("分类无效")
                    if row["name"] in names or len(groups) >= MAX_DIRECTORY:
                        raise ValueError("分类重复或超限")
                    names.add(row["name"])
                    groups[group] = row
                elif name == "websites":
                    entry = Website.model_validate({k: row[k] for k in Website.model_fields})
                    key = sha256(entry.url.encode()).hexdigest()
                    site_id = str(UUID(row["id"]))
                    if (
                        key != row["url_key"]
                        or key in output
                        or site_id in ids
                        or str(entry.category_id) not in groups
                        or len(output) >= MAX_DIRECTORY
                    ):
                        raise ValueError("网站引用或网址无效")
                    if row["deleted_at"] is not None:
                        datetime.fromisoformat(row["deleted_at"])
                    ids.add(site_id)
                    output[key] = _summary(row)
                    icons.update(output[key]["icons"])
                elif name == "shared_settings":
                    if row["key"] == LIBRARY_KEY:
                        library = parse_library(int(row["version"]), str(row["payload"]))
                        icons.update(library_file_ids(library))
                elif name == "stored_files":
                    info = archive.getinfo(f"objects/{row['digest']}")
                    if (
                        info.file_size != row["size"]
                        or not 0 < info.file_size <= MAX_ICON
                        or row["media_type"] != "image/webp"
                    ):
                        raise ValueError("资源大小或类型不符")
                    icons.remove(str(UUID(row["id"])))
                    assets[row["id"]] = row
        if icons or "00000000-0000-7000-8000-000000000001" not in groups:
            raise ValueError("资源或内置分类缺失")
    return {
        "created_at": created.isoformat(),
        "logical_bytes": logical_bytes,
        "sites": output,
        "token": token,
        "categories": groups,
        "icons": assets,
    }


def _compare(
    current: dict[str, Any], saved: dict[str, Any], full: bool, page: int
) -> dict[str, Any]:
    totals = dict.fromkeys(("add", "change", "remove", "skip", "trash", "same"), 0)
    items = []
    start = (page - 1) * PAGE_SIZE
    for index, key in enumerate(sorted(current.keys() | saved.keys())):
        old, new = current.get(key), saved.get(key)
        if not full:
            if not new:
                action = "same"
            elif new["deleted"]:
                action = "skip"
            elif not old:
                action = "add"
            else:
                action = "trash" if old["deleted"] else "skip"
        elif not old:
            action = "add"
        elif not new:
            action = "remove"
        else:
            action = "same" if old == new else "change"
        totals[action] += 1
        if start <= index < start + PAGE_SIZE:
            items.append(
                {
                    "key": key,
                    "action": action,
                    "current": old and old["name"],
                    "saved": new and new["name"],
                }
            )
    return {
        "totals": totals,
        "items": items,
        "page": page,
        "size": PAGE_SIZE,
        "current": len(current),
        "saved": len(saved),
    }


def _resource_index(
    rows: dict[str, Any], kind: str, full: bool, needed: set[str]
) -> dict[str, Any]:
    result = {}
    for identifier, row in rows.items():
        # 图标跨环境按内容复用，只有全量分类按编号核对改名与排序。
        label = row["name"] if kind == "categories" else row["digest"]
        identity = identifier if full and kind == "categories" else label
        key = sha256(identity.encode()).hexdigest()
        result[key] = {
            "name": label,
            "deleted": identifier not in needed if not full else False,
            "position": row.get("position"),
            "builtin": row.get("builtin"),
        }
    return result


def _resource_diff(
    current: dict[str, Any],
    data: dict[str, Any],
    resources: dict[str, Any],
    kind: str,
    full: bool,
    page: int,
) -> dict[str, Any]:
    needed = {
        identifier
        for key, row in data["sites"].items()
        if key not in current and not row["deleted"]
        for identifier in (row["icons"] if kind == "icons" else [row[kind]])
    }
    old = _resource_index(resources, kind, full, set(resources))
    saved = _resource_index(data[kind], kind, full, needed)
    return _compare(old, saved, full, page)


def preview_token(digest: str, identifier: UUID, mode: str, state: dict[str, int]) -> str:
    """绑定来源、比较模式和当时目录，避免客户端误用另一份预览。"""
    payload = json.dumps([digest, str(identifier), mode, state], sort_keys=True)
    return sha256(payload.encode()).hexdigest()


async def preview(
    root: Path | object, identifier: UUID, full: bool, page: int, kind: str = "sites"
) -> dict[str, Any]:
    """仅允许核验已登记的成功备份，比较期间不持有写锁。"""
    from app.services.restore import materialize_artifact

    async with sessions() as db:
        job = await task(db, str(identifier))
        if not job or job["kind"] != "backup" or job["status"] != "succeeded":
            raise Conflict("BACKUP_MISSING", "备份记录无效")
    temp: Path | None = None
    try:
        path, temp = await materialize_artifact(backup_location(root), str(identifier))
        data = await asyncio.to_thread(_read, path)
    except (
        BadZipFile,
        ValueError,
        TypeError,
        AttributeError,
        KeyError,
        OSError,
        EOFError,
        RuntimeError,
        OverflowError,
        ZlibError,
    ) as exc:
        raise Conflict("BACKUP_INVALID", "备份校验失败，请核对格式、文件及资源完整性") from exc
    finally:
        cleanup_materialized(temp)
    current: dict[str, Any] = {}
    resources: dict[str, Any] = {}
    logical = objects = entries = 0
    # 只有网站页可提交恢复。其他页不重复读取统计历史，避免长时间占用快照。
    estimating = kind == "sites"
    tables = (
        (*TABLES, files) if estimating else (sites, categories if kind == "categories" else files)
    )
    async with snapshot() as (db, _):
        state = await catalog_state(db)
        for table in tables:
            async for part in batches(db, table):
                if estimating:
                    logical += await asyncio.to_thread(logical_size, part)
                    if table is files:
                        objects += sum(row["size"] for row in part)
                        entries += len(part)
                if table is sites:
                    if len(current) + len(part) > MAX_DIRECTORY:
                        raise Conflict("PREVIEW_LIMIT", "当前目录超过预览规模限制")
                    current.update(await asyncio.to_thread(_summaries, part))
                elif not estimating:
                    if len(resources) + len(part) > MAX_DIRECTORY:
                        raise Conflict("PREVIEW_LIMIT", "资源超过预览规模限制")
                    resources.update({row["id"]: row for row in part})
    if kind == "sites":
        result = await asyncio.to_thread(_compare, current, data["sites"], full, page)
    else:
        result = await asyncio.to_thread(_resource_diff, current, data, resources, kind, full, page)
    mode = "full" if full else "incremental"
    token = preview_token(data["token"], identifier, mode, state)
    icon_bytes = await asyncio.to_thread(_icon_budget, current, data, full)
    return {
        **result,
        "created_at": data["created_at"],
        "state": state,
        "token": token,
        "logical_bytes": data["logical_bytes"],
        "icon_bytes": icon_bytes,
        "protection_bytes": protection_budget(logical, objects, entries) if estimating else None,
        "backup_free": await asyncio.to_thread(_backup_free, root),
    }


def _backup_free(value: object) -> int | None:
    store = backup_location(value)
    if isinstance(store, LocalBackupStore):
        return volume_free(store.root)
    return store.free()


def _icon_budget(current: dict[str, Any], data: dict[str, Any], full: bool) -> int:
    """按内容去重，增量只计可能补入的网站，全量计入目录引用的全部资源。"""
    if full:
        needed = set(data["icons"])
    else:
        needed = {
            identifier
            for key, row in data["sites"].items()
            if key not in current and not row["deleted"]
            for identifier in row["icons"]
        }
    sizes = {
        asset["digest"]: int(asset["size"]) for key, asset in data["icons"].items() if key in needed
    }
    return sum(sizes.values())


def _summaries(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {row["url_key"]: _summary(row) for row in rows}
