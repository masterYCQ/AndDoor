"""上传包隔离校验，确认记录与任务结果共同提交。"""

import asyncio
import base64
import logging
import os
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from uuid import UUID
from zipfile import ZipFile

from PIL import Image
from uuid6 import uuid7

from app.core.database import sessions
from app.repositories import tasks
from app.repositories.backups import replace_record
from app.repositories.recycle import lock_catalog
from app.services.backup_store import LocalBackupStore, backup_location
from app.services.errors import Conflict
from app.services.events import catalog_events
from app.services.files import COVER_SIDE, FILE_PREFIX, ICON_SIDE, MAX_ICON
from app.services.full_restore import MAX_LOGICAL_BYTES, prepare_full
from app.services.restore_preview import _read
from app.services.tasks import enqueue, now

MAX_UPLOAD = 128 * 1024**2
MAX_EXPANDED = 512 * 1024**2
logger = logging.getLogger(__name__)


def _validate_image(content: bytes, fmt: str, limit: int = ICON_SIDE) -> None:
    with Image.open(BytesIO(content), formats=[fmt]) as image:
        if max(image.size) > limit or getattr(image, "is_animated", False):
            raise ValueError("图标尺寸或帧数异常")
        image.load()


def validate_upload(path: Path) -> None:
    """不解压、不访问业务存储，拒绝额外对象与外部资源链接。"""
    with ZipFile(path) as archive:
        entries = archive.infolist()
        if (
            sum(entry.file_size for entry in entries) > MAX_EXPANDED
            or sum(entry.file_size for entry in entries if entry.filename.endswith(".jsonl"))
            > MAX_LOGICAL_BYTES
        ):
            raise ValueError("上传包解压规模超限")
        if any(entry.file_size > max(1, entry.compress_size) * 500 for entry in entries):
            raise ValueError("压缩比异常")
        data = _read(path)
        tables = prepare_full(path, data["token"], None)
        expected = {f"objects/{row['digest']}" for row in tables["stored_files"]}
        if expected != {name for name in archive.namelist() if name.startswith("objects/")}:
            raise ValueError("资源清单不一致")
        icon_refs = {
            row["icon"] for row in tables["websites"] if row["icon"].startswith(FILE_PREFIX)
        }
        for asset in tables["stored_files"]:
            name = f"objects/{asset['digest']}"
            if archive.getinfo(name).file_size > MAX_ICON:
                raise ValueError("图片超限")
            # 同时被图标和封面引用时遵循更严格的图标上限。
            limit = ICON_SIDE if FILE_PREFIX + asset["id"] in icon_refs else COVER_SIDE
            _validate_image(archive.read(name), "WEBP", limit)
    for row in tables["websites"]:
        icon = row["icon"]
        if icon and not icon.startswith(FILE_PREFIX):
            if not icon.startswith("data:image/png;base64,") or len(icon) > MAX_ICON * 2:
                raise ValueError("内嵌图标无效")
            _validate_image(base64.b64decode(icon.split(",", 1)[1], validate=True), "PNG")


async def register_upload(path: Path, root: Path | object, key: UUID, digest: str) -> str:
    """每次上传使用新编号，重试复用相同任务。业务目录不变。"""
    store = backup_location(root)
    fingerprint = sha256(f"backup-upload:{digest}".encode()).hexdigest()
    try:
        await asyncio.to_thread(validate_upload, path)
    except Exception as exc:
        logger.warning("backup_validation_error=%s", type(exc).__name__)
        raise Conflict("BACKUP_INVALID", "备份格式、大小、数据关联或资源校验失败") from exc
    identifier = str(uuid7())
    name = f"{identifier}.zip"
    async with sessions.begin() as db:
        await lock_catalog(db)
        known = await tasks.command_result(db, str(key))
        if known:
            if known[0] != fingerprint:
                raise Conflict("IDEMPOTENCY_CONFLICT", "请求标识已用于不同文件")
            return known[1]
        task_id = await enqueue(db, [(identifier, 0)], kind="backup", origin="upload")
        item = await tasks.next_item(db, task_id)
        if not item:
            raise RuntimeError("上传任务缺少明细")
        stamp = now()
        await tasks.set_item(
            db,
            item["operation_id"],
            status="succeeded",
            finished_at=stamp,
            message="上传包已校验，尚未恢复",
        )
        await tasks.update_task(
            db, task_id, status="succeeded", succeeded=1, started_at=stamp, ended_at=stamp
        )
        await replace_record(
            db, task_id, {"version": 0, "locked": True, "name": "上传备份", "note": ""}
        )
        await tasks.remember(db, str(key), fingerprint, task_id)
        if isinstance(store, LocalBackupStore):
            # 只在提交前发布已经校验的同盘临时文件，链接失败自动回滚登记。
            await asyncio.to_thread(os.link, path, store.path(name))
        else:
            await asyncio.to_thread(store.write_bytes, name, path.read_bytes())
    catalog_events.task_progress()
    return task_id
