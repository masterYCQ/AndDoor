"""流式接收逻辑备份，客户端文件名不参与任何路径计算。"""

import asyncio
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse
from starlette.requests import ClientDisconnect

from app.services.backup_store import LocalBackupStore, state_store
from app.services.backup_upload import MAX_UPLOAD, register_upload

router = APIRouter(prefix="/api/v1")
RESERVE = 64 * 1024**2


def _reply(
    request: Request, status: int, code: str, message: str, identifier: str = ""
) -> JSONResponse:
    request.state.log_code = code
    return JSONResponse(
        {
            "code": code,
            "message": message,
            "request_id": request.state.trace,
            "data": {"task_id": identifier} if identifier else None,
        },
        status_code=status,
        headers={"Cache-Control": "no-store"},
    )


@router.post("/backups/upload", status_code=201)
async def upload(
    request: Request, key: Annotated[UUID, Header(alias="Idempotency-Key")]
) -> JSONResponse:
    """上传完成才登记，断连或超限仅清除该请求的暂存文件。"""
    store = state_store(request.app.state)
    if request.headers.get("content-type") != "application/zip":
        return _reply(request, 415, "INVALID_MEDIA", "请上传 ZIP 文件")
    if request.app.state.preview_slots.locked():
        return _reply(request, 429, "BACKUP_BUSY", "正在校验其他备份，请稍后重试")
    staging = store.root if isinstance(store, LocalBackupStore) else None
    async with request.app.state.preview_slots:
        temporary = None
        try:
            if staging is not None:
                await asyncio.to_thread(staging.mkdir, parents=True, exist_ok=True)
            space = await asyncio.to_thread(store.free)
            digest = sha256()
            size = 0
            with NamedTemporaryFile(dir=staging, delete=False) as stream:
                temporary = Path(stream.name)
                async with asyncio.timeout(120):
                    async for chunk in request.stream():
                        size += len(chunk)
                        if size > MAX_UPLOAD:
                            return _reply(request, 413, "BACKUP_TOO_LARGE", "备份不能超过 128 MiB")
                        # 本地备份位置才用本机可用空间预检；S3 位置不误用本机磁盘。
                        if space is not None and size + RESERVE > space:
                            return _reply(request, 507, "SPACE_LOW", "备份目录可用空间不足")
                        digest.update(chunk)
                        await asyncio.to_thread(stream.write, chunk)
            identifier = await register_upload(temporary, store, key, digest.hexdigest())
            return _reply(request, 201, "SUCCESS", "备份已上传并校验", identifier)
        except (TimeoutError, ClientDisconnect):
            return _reply(request, 408, "UPLOAD_INTERRUPTED", "上传超时或中断")
        except OSError:
            return _reply(request, 503, "BACKUP_STORAGE_ERROR", "备份存储不可用")
        finally:
            if temporary is not None:
                await asyncio.to_thread(temporary.unlink, missing_ok=True)
