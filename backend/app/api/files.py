"""静态图标与封面上传及条件读取。"""

import asyncio
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Header, Query, Request, Response
from fastapi.responses import JSONResponse

from app.core.database import sessions
from app.repositories.file_usage import icon_usage, unused_images
from app.repositories.files import file_info
from app.repositories.icon_library import read_library
from app.schemas.icon import IconCrop
from app.schemas.storage import FileCleanupCommand, FileCleanupUpdate, StorageMigrationCommand
from app.services import file_cleanup, storage_migration
from app.services.catalog import write
from app.services.errors import Conflict
from app.services.files import (
    FILE_PREFIX,
    MAX_INPUT,
    available_bytes,
    save_icon,
    storage_self_check,
)
from app.services.icon_library import catalog_entries, save_team_icon
from app.services.thumbnails import SIZES

router = APIRouter(prefix="/api/v1")


def reply(
    request: Request, status: int, code: str, message: str, site: str | None = None
) -> JSONResponse:
    """文件操作的 JSON 响应不进入浏览器缓存。"""
    request.state.log_code = code
    return JSONResponse(
        {
            "request_id": request.state.trace,
            "code": code,
            "message": message,
            "data": {"id": site} if site else None,
        },
        status_code=status,
        headers={"Cache-Control": "no-store"},
    )


@router.put("/websites/{site_id}/icon")
async def upload_icon(
    request: Request,
    site_id: UUID,
    version: Annotated[int, Query(ge=1)],
    key: Annotated[UUID, Header(alias="Idempotency-Key")],
    x: Annotated[int, Query(ge=0, le=100)] = 50,
    y: Annotated[int, Query(ge=0, le=100)] = 50,
    zoom: Annotated[int, Query(ge=100, le=400)] = 100,
) -> JSONResponse:
    """保存网站图标。"""
    return await _upload(request, site_id, version, key, crop=IconCrop(x=x, y=y, zoom=zoom))


@router.put("/websites/{site_id}/cover-image")
async def upload_cover(
    request: Request,
    site_id: UUID,
    version: Annotated[int, Query(ge=1)],
    key: Annotated[UUID, Header(alias="Idempotency-Key")],
    source: Literal["upload", "screenshot"],
    confirmed: bool,
) -> JSONResponse:
    """共享前必须明确确认，不接受远程截图地址。"""
    if not confirmed:
        return reply(request, 422, "CONFIRM_REQUIRED", "请确认封面可与全员共享")
    return await _upload(request, site_id, version, key, source=source)


async def _upload(
    request: Request,
    site_id: UUID,
    version: int,
    key: UUID,
    *,
    crop: IconCrop | None = None,
    source: Literal["upload", "screenshot"] | None = None,
) -> JSONResponse:
    """按块限制上传字节数，等待并发名额及上传均受超时保护。"""
    try:
        async with asyncio.timeout(20):
            async with request.app.state.file_slots:
                raw = bytearray()
                async for chunk in request.stream():
                    if len(raw) + len(chunk) > MAX_INPUT:
                        return reply(request, 413, "ICON_TOO_LARGE", "图片不能超过 4 MiB")
                    raw.extend(chunk)
                identifier = await save_icon(
                    request.app.state.storage,
                    bytes(raw),
                    str(site_id),
                    version,
                    str(key),
                    request.app.state.file_publish_lock,
                    crop=crop,
                    cover_source=source,
                )
    except TimeoutError:
        return reply(request, 408, "UPLOAD_TIMEOUT", "上传超时，请核对网站后重试")
    except (OSError, ValueError):
        return reply(request, 503, "STORAGE_ERROR", "图片存储不可用")
    return reply(request, 200, "SUCCESS", "封面已更新" if source else "图标已更新", identifier)


@router.get("/icon-library")
async def team_icon_library(request: Request) -> JSONResponse:
    """返回共享团队自定义图标目录，不包含文件摘要或存储路径。"""
    return JSONResponse(
        {
            "request_id": request.state.trace,
            "code": "SUCCESS",
            "message": "操作成功",
            "data": {"items": await catalog_entries()},
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post("/icon-library", status_code=201)
async def add_team_icon(
    request: Request,
    key: Annotated[UUID, Header(alias="Idempotency-Key")],
    name: Annotated[str, Query(min_length=1, max_length=40)],
) -> JSONResponse:
    """原始图标流受字节上限与并发名额保护，成功后才登记共享目录。"""
    try:
        async with asyncio.timeout(20):
            async with request.app.state.file_slots:
                raw = bytearray()
                async for chunk in request.stream():
                    if len(raw) + len(chunk) > MAX_INPUT:
                        return reply(request, 413, "ICON_TOO_LARGE", "图标不能超过 4 MiB")
                    raw.extend(chunk)
                identifier = await save_team_icon(
                    request.app.state.storage,
                    bytes(raw),
                    name,
                    str(key),
                    request.app.state.file_publish_lock,
                )
    except TimeoutError:
        return reply(request, 408, "UPLOAD_TIMEOUT", "上传超时，请核对后重试")
    except (OSError, ValueError):
        return reply(request, 503, "STORAGE_ERROR", "图片存储不可用")
    return JSONResponse(
        {
            "request_id": request.state.trace,
            "code": "SUCCESS",
            "message": "已保存到团队图标库",
            "data": {"id": identifier},
        },
        status_code=201,
        headers={"Cache-Control": "no-store"},
    )


@router.delete("/icon-library/{library_id}")
async def remove_team_icon(
    request: Request,
    library_id: UUID,
    key: Annotated[UUID, Header(alias="Idempotency-Key")],
) -> JSONResponse:
    """只移除目录条目，文件本体保留给站点引用或未引用占用预览。"""
    await write("icon-library-delete", str(key), {}, str(library_id))
    return reply(
        request,
        200,
        "SUCCESS",
        "已从团队图标库移除，原文件保留供引用核对",
        str(library_id),
    )


@router.get("/files/usage")
async def usage(request: Request) -> JSONResponse:
    """仅返回登记图片的逻辑占用，不暴露存储路径和连接信息。"""
    async with sessions() as db:
        library_ids = [item.file_id for item in (await read_library(db)).entries]
        report = await icon_usage(db, FILE_PREFIX, limit=10, library_ids=library_ids)
    free = await asyncio.to_thread(available_bytes, request.app.state.storage)
    return JSONResponse(
        {
            "request_id": request.state.trace,
            "code": "SUCCESS",
            "message": "操作成功",
            "data": {
                **report,
                "available_bytes": free,
                "thumbnails": request.app.state.thumbnails.usage(),
            },
        },
        headers={"Cache-Control": "no-store"},
    )


@router.delete("/cache/thumbnails")
async def clear_thumbnails(request: Request) -> JSONResponse:
    """幂等清除可重建的内存副本，保留原图与引用。"""
    request.app.state.thumbnails.clear()
    return reply(request, 200, "SUCCESS", "缩略图缓存已清除，后续请求将按需重建")


@router.get("/files/unused")
async def unused(request: Request, after: UUID | None = None) -> JSONResponse:
    """只读预览未引用图片，翻页时重新核对目录和回收站。"""
    async with sessions() as db:
        library_ids = [item.file_id for item in (await read_library(db)).entries]
        page = await unused_images(
            db, FILE_PREFIX, str(after) if after else None, limit=20, library_ids=library_ids
        )
    return JSONResponse(
        {
            "request_id": request.state.trace,
            "code": "SUCCESS",
            "message": "操作成功",
            "data": page,
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/files/storage-check")
async def check_storage(request: Request) -> JSONResponse:
    """显式检查当前本地存储目录和读写探针，不读取或改动业务对象。"""
    report = await asyncio.to_thread(storage_self_check, request.app.state.storage)
    return JSONResponse(
        {
            "request_id": request.state.trace,
            "code": "SUCCESS",
            "message": "存储检查完成",
            "data": report,
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/storage/status")
async def storage_status_view(request: Request) -> JSONResponse:
    """当前主存储、部署配置及是否由迁移覆盖。"""
    async with sessions() as db:
        data = await storage_migration.status(db, request.app.state.storage)
    return JSONResponse(
        {
            "request_id": request.state.trace,
            "code": "SUCCESS",
            "message": "操作成功",
            "data": data.model_dump(),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post("/storage/migrate", status_code=202)
async def start_storage_migration(
    request: Request,
    command: StorageMigrationCommand,
    key: Annotated[UUID, Header(alias="Idempotency-Key")],
) -> JSONResponse:
    """排队本地与 S3 之间的双向迁移；校验通过后才切换主存储。"""
    task_id = await storage_migration.enqueue_migration(
        str(key),
        command.target,
        request.app.state.storage,
        request.app.state.backup_root,
    )
    request.app.state.task_wake.set()
    return JSONResponse(
        {
            "request_id": request.state.trace,
            "code": "SUCCESS",
            "message": "迁移任务已排队",
            "data": {"task_id": task_id},
        },
        status_code=202,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/files/cleanup")
async def file_cleanup_view(request: Request) -> JSONResponse:
    """读取临时文件保留期、最近检查摘要与当前清理预览；不改动任何对象。"""
    async with sessions() as db:
        config = await file_cleanup.read_config(db)
        report = await file_cleanup.preview(
            db, request.app.state.storage, request.app.state.backup_root
        )
    return JSONResponse(
        {
            "request_id": request.state.trace,
            "code": "SUCCESS",
            "message": "操作成功",
            "data": {"config": config.model_dump(), "preview": report.model_dump()},
        },
        headers={"Cache-Control": "no-store"},
    )


@router.put("/files/cleanup/policy")
async def update_file_cleanup_policy(
    request: Request,
    change: FileCleanupUpdate,
    key: Annotated[UUID, Header(alias="Idempotency-Key")],
) -> JSONResponse:
    """按版本调整临时与导出文件保留小时数，立即影响后续预览与清理。"""
    saved = await file_cleanup.save_policy_command(str(key), change.version, change.temp_retention_hours)
    return JSONResponse(
        {
            "request_id": request.state.trace,
            "code": "SUCCESS",
            "message": "保留期已保存",
            "data": saved.model_dump(),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post("/files/cleanup")
async def clean_files(
    request: Request,
    command: FileCleanupCommand,
    key: Annotated[UUID, Header(alias="Idempotency-Key")],
) -> JSONResponse:
    """二次确认后清理预览范围内的过期临时/导出文件与无引用文件。"""
    if not command.confirm:
        raise Conflict("CONFIRM_REQUIRED", "请先预览并二次确认后再清理")
    result = await file_cleanup.clean_idempotent(
        str(key),
        request.app.state.storage,
        request.app.state.backup_root,
        include_unreferenced=command.unreferenced,
        include_temporary=command.temporary,
    )
    return JSONResponse(
        {
            "request_id": request.state.trace,
            "code": "SUCCESS",
            "message": "文件清理完成",
            "data": result.model_dump(),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/files/{identifier}")
async def image(request: Request, identifier: UUID, side: int | None = None) -> Response:
    """原图和不同尺寸的缩略图使用独立缓存标识。"""
    if side is not None and side not in SIZES:
        return reply(request, 422, "INVALID_SIZE", "不支持此缩略图尺寸")
    async with sessions() as db:
        info = await file_info(db, str(identifier))
    if not info or info["media_type"] != "image/webp":
        return reply(request, 404, "FILE_MISSING", "资源不存在")
    suffix = f"-thumb-v1-{side}" if side else ""
    etag = f'"{info["digest"]}{suffix}"'
    headers = {"ETag": etag, "Cache-Control": "private, max-age=86400, immutable"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    try:
        async with request.app.state.file_slots:
            if side is None:
                content = await asyncio.to_thread(
                    request.app.state.storage.read, info["digest"], info["size"]
                )
            else:
                content = await request.app.state.thumbnails.get(
                    request.app.state.storage, info["digest"], info["size"], side
                )
    except (OSError, ValueError):
        return reply(request, 503, "FILE_UNAVAILABLE", "资源不可用或校验失败")
    return Response(content, media_type="image/webp", headers=headers)
