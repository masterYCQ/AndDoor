import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from time import monotonic_ns
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.background import BackgroundTask
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.api.backup_upload import router as upload_router
from app.api.files import router as files_router
from app.core.cron import cron_available
from app.core.database import engine, sessions
from app.core.deployment import Deployment
from app.core.frontend_assets import FrontendAssets
from app.core.query_timing import QueryTimings, active_queries
from app.core.request_limits import RequestLimits
from app.core.request_log import LogFilter, RequestLog, current_request_id
from app.core.runtime_logging import (
    RuntimeLogEnv,
    configure_runtime_logging,
    log_event,
    shutdown_runtime_logging,
)
from app.core.security import SECURITY_HEADERS, trusted_write
from app.repositories.backup_plan import read_plan
from app.repositories.backups import last_scheduled_backup
from app.repositories.catalog import catalog_state, search_rows
from app.repositories.operation_audit import page as audit_page
from app.repositories.recycle import expired_ids
from app.repositories.tasks import details, event_page, task, task_page
from app.schemas.backup_plan import BackupPlan, BackupRecord
from app.schemas.catalog import (
    Category,
    CategoryOrder,
    CategoryRename,
    Inspect,
    Preview,
    Replacement,
    Version,
    Website,
)
from app.schemas.cover import CoverUpdate
from app.schemas.discovery_history import DiscoveryRetry
from app.schemas.management import Batch, WebsiteOrder
from app.schemas.restore import RestoreCommand
from app.schemas.runtime_log import RuntimeLogConfig, RuntimeLogMaintenance
from app.schemas.search import SearchQuery
from app.schemas.settings import SettingsUpdate, SiteSettings
from app.schemas.task_plan import TaskPlanDocument
from app.schemas.tasks import (
    BackupTask,
    CoverTask,
    ImportTask,
    IntegrityTask,
    RefreshTask,
    TaskCleanup,
    TaskCommand,
    TaskOrigin,
    TaskPolicies,
    TaskStatus,
    ThumbnailTask,
)
from app.services import runtime_logs as runtime_log_service
from app.services import storage_migration as storage_migration_service
from app.services.backup_check import inspect_backup
from app.services.backup_expiry import expire_backups as expire_due_backups
from app.services.backup_expiry import monitor_backup_expiry
from app.services.backup_plan import monitor_backups, next_run
from app.services.backup_records import delete_backup, inventory, manage, storage_usage
from app.services.cache import BusinessCache, cached_settings, directory_page
from app.services.catalog import inspect_url, preview, write
from app.services.discovery_history import batch_detail, list_batches, retry_batch
from app.services.errors import Conflict
from app.services.events import catalog_events
from app.services.file_cleanup import monitor_file_cleanup
from app.services.files import LocalStorage, StorageSettings, available_bytes
from app.services.management import RankingPeriod, popular_sites
from app.services.recycle import check_expiry, monitor
from app.services.restore_preview import preview as preview_restore
from app.services.runtime_logs import RuntimeLogFilter
from app.services.search import MAX_SEARCH_ROWS, candidates
from app.services.statistics import (
    category_analysis,
    day_ranking,
    midnight,
    overview,
    trend,
    website_statistics,
)
from app.services.storage_runtime import RuntimeStorage
from app.services.task_plans import document_view as task_plan_document
from app.services.task_plans import monitor_task_plans
from app.services.task_plans import run_plan as run_task_plan
from app.services.task_plans import save_plans as save_task_plans
from app.services.task_worker import SHUTDOWN_GRACE_SECONDS, monitor_tasks
from app.services.tasks import execution_policies, purge_history, submit
from app.services.thumbnails import ThumbnailCache


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    # 重启或切换库后，即使目录版本碰巧相同，也不能复用旧实例的快照。
    application.state.generation = str(uuid4())
    application.state.cache = BusinessCache()
    application.state.request_log = RequestLog()
    storage_config = StorageSettings()
    if engine.dialect.name != "sqlite" or engine.url.database in (None, ":memory:"):
        root = Path(__file__).resolve().parents[1] / "data" / "files"
    else:
        root = Path(engine.url.database or "").resolve().parent / "files"
    application.state.backup_root = storage_config.anydoor_backup_root or root.parent / "backups"
    application.state.backup_s3_store = None
    application.state.backup_location = None
    log_env = RuntimeLogEnv()
    log_root = runtime_log_service.log_root(application.state.backup_root, log_env)
    application.state.log_root = log_root
    root = storage_config.anydoor_storage_root or root
    application.state.preview_slots = asyncio.Semaphore(1)
    application.state.file_slots = asyncio.Semaphore(2)
    application.state.thumbnails = ThumbnailCache()
    application.state.file_publish_lock = asyncio.Lock()
    remote = None
    runtime_storage: RuntimeStorage | None = None
    try:
        async with sessions() as db:
            log_config = await runtime_log_service.load_policy(db, log_env)
            switched, _migrated_at = await storage_migration_service.read_active(db)
        configure_runtime_logging(
            log_root,
            log_config,
            json_console=log_env.log_json,
            console=log_env.log_console,
        )
        active_kind = switched or storage_config.anydoor_storage
        if active_kind == "s3":
            from app.services.s3_storage import S3Settings, S3Storage

            remote = await asyncio.to_thread(S3Storage, S3Settings())
            initial: Any = remote
        else:
            initial = LocalStorage(root)
        runtime_storage = RuntimeStorage(initial)
        application.state.storage = runtime_storage
        from app.services.backup_store import attach_local_root, build_backup_location

        backup_s3 = await asyncio.to_thread(build_backup_location, application.state.backup_root)
        if getattr(backup_s3, "kind", "local") == "s3":
            application.state.backup_s3_store = backup_s3
            # 业务存储迁移仍以数据库同目录的本地备份目录推算默认本地文件根目录。
            attach_local_root(backup_s3, application.state.backup_root)
        application.state.backup_location = backup_s3
        await check_expiry()
        async with asyncio.TaskGroup() as tasks:
            application.state.task_wake = asyncio.Event()
            stopping = asyncio.Event()
            task_worker = tasks.create_task(
                monitor_tasks(
                    application.state.task_wake,
                    application.state.storage,
                    application.state.backup_location,
                    stopping=stopping,
                )
            )
            scheduler = tasks.create_task(monitor_backups(application.state.task_wake))
            plan_scheduler = tasks.create_task(monitor_task_plans(application.state.task_wake))
            log_cleaner = tasks.create_task(runtime_log_service.monitor_runtime_logs(log_root))
            backup_expiry = tasks.create_task(
                monitor_backup_expiry(application.state.backup_location)
            )
            file_checker = tasks.create_task(
                monitor_file_cleanup(application.state.storage, application.state.backup_root)
            )
            worker = tasks.create_task(monitor())
            try:
                yield
            finally:
                stopping.set()
                application.state.task_wake.set()
                scheduler.cancel()
                plan_scheduler.cancel()
                log_cleaner.cancel()
                backup_expiry.cancel()
                file_checker.cancel()
                worker.cancel()
                # 超时后保留最近一次持久化检查点，由重启策略处理未完成的条目。
                _, pending = await asyncio.wait({task_worker}, timeout=SHUTDOWN_GRACE_SECONDS)
                for pending_task in pending:
                    pending_task.cancel()
    finally:
        try:
            closing: list[Any] = []
            remote_backup = getattr(application.state, "backup_location", None)
            if remote_backup is not None and getattr(remote_backup, "kind", "local") == "s3":
                closing.append(remote_backup)
            if runtime_storage is not None:
                closing.extend(runtime_storage.retired)
                closing.append(runtime_storage.current)
            elif remote is not None:
                closing.append(remote)
            seen: set[int] = set()
            for item in closing:
                if id(item) in seen:
                    continue
                seen.add(id(item))
                close = getattr(item, "close", None)
                if callable(close):
                    await asyncio.to_thread(close)
        finally:
            shutdown_runtime_logging()
            await engine.dispose()


app = FastAPI(
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    title="AnyDoor API",
    version="1.0.0",
    description="任意门共享网站目录接口；统一 /api/v1 前缀与 {code, message, data, request_id} 响应信封。",
)
app.include_router(files_router)
app.include_router(upload_router)
deployment = Deployment()
app.add_middleware(RequestLimits, settings=deployment)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=deployment.allowed_hosts.split(","))
Key = Annotated[UUID, Header(alias="Idempotency-Key")]


def backup_state(state: Any) -> Any:
    """当前生效的备份位置：显式 S3 备份位置优先，否则使用本地备份目录。"""
    from app.services.backup_store import state_store

    return state_store(state)


def response(
    request: Request,
    data: Any = None,
    status: int = 200,
    code: str = "SUCCESS",
    message: str = "操作成功",
) -> JSONResponse:
    # 仅记录稳定错误码供接口日志按错误类型汇总，不记录提示正文或请求内容。
    request.state.log_code = code
    return JSONResponse(
        {"code": code, "message": message, "data": data, "request_id": request.state.trace},
        status_code=status,
        headers={
            **SECURITY_HEADERS,
            "Cache-Control": "no-store",
            "X-Request-ID": request.state.trace,
        },
    )


@app.middleware("http")
async def protect(request: Request, call_next: Any) -> Any:
    request.state.trace = str(uuid4())
    started = monotonic_ns()
    status = 500
    queries: QueryTimings = {}
    timing_token = active_queries.set(queries)
    request_token = current_request_id.set(request.state.trace)
    try:
        if request.method not in ("GET", "HEAD") and not trusted_write(
            request.headers, request.scope["scheme"]
        ):
            result = response(request, None, 403, "ORIGIN_DENIED", "来源不受信任")
        else:
            result = await call_next(request)
        status = result.status_code
    except asyncio.CancelledError:
        status = 499
        raise
    finally:
        current_request_id.reset(request_token)
        active_queries.reset(timing_token)
        # 路由未匹配时绝不回退到原始 URL，避免记录凭据和搜索内容。
        template = getattr(request.scope.get("route"), "path", "")
        if not template and request.scope["path"].startswith("/api/v1/"):
            template = "/api/v1/{unmatched}"
        log = getattr(request.app.state, "request_log", None)
        if log is not None:
            elapsed = (monotonic_ns() - started) // 1_000_000
            code = getattr(request.state, "log_code", "") if status >= 400 else ""
            log.append(request.state.trace, request.method, template, status, elapsed, queries, code)
            if template.startswith("/api/v1/") and not template.startswith("/api/v1/logs/"):
                log_event(
                    "api",
                    "request",
                    "error" if status >= 500 else "warning" if status >= 400 else "info",
                    message=f"{request.method} {template} {status} {code or '-'} {elapsed}ms",
                    request_id=request.state.trace,
                    duration_ms=elapsed,
                    error_type=code if status >= 400 and code else ("HTTP_ERROR" if status >= 400 else ""),
                )
    result.headers.update(SECURITY_HEADERS)
    result.headers["X-Request-ID"] = request.state.trace
    return result


@app.exception_handler(Exception)
async def unexpected(request: Request, exc: Exception) -> JSONResponse:
    """全局异常边界只记录追踪号和异常类型。"""
    log_event(
        "error",
        "unhandled_exception",
        "error",
        message=f"request_id={request.state.trace} error={type(exc).__name__}",
        request_id=request.state.trace,
        error_type=type(exc).__name__,
    )
    return response(request, None, 500, "INTERNAL_ERROR", "服务异常，请检查数据库及迁移状态")


@app.exception_handler(Conflict)
async def conflict(request: Request, error: Conflict) -> JSONResponse:
    return response(request, None, 409, *error.args)


@app.exception_handler(RequestValidationError)
async def invalid(request: Request, _error: RequestValidationError) -> JSONResponse:
    # 校验路径可能来自请求中的自定义字段名，响应不回显未经验证的内容。
    return response(request, None, 422, "INVALID_INPUT", "请检查请求参数或内容格式")


@app.get("/api/v1/task-policies")
async def task_policies(request: Request) -> JSONResponse:
    """公开可安全自动重试的目录任务执行时限与重试次数。"""
    return response(request, (await execution_policies()).model_dump())


@app.put("/api/v1/task-policies")
async def update_task_policies(request: Request, change: TaskPolicies, key: Key) -> JSONResponse:
    """幂等保存完整策略；新策略只影响之后领取的任务条目。"""
    await write("task-policies", str(key), change.model_dump())
    return response(request, (await execution_policies()).model_dump())


@app.get("/api/v1/task-plans")
async def read_task_plans(request: Request) -> JSONResponse:
    """列出共享周期任务计划、下一次时刻及最近一次任务结果。"""
    return response(request, await task_plan_document())


@app.put("/api/v1/task-plans")
async def change_task_plans(
    request: Request, change: TaskPlanDocument, key: Key
) -> JSONResponse:
    """整份计划文档以版本和幂等键保护，保存后对全员生效。"""
    return response(request, await save_task_plans(change, str(key)))


@app.post("/api/v1/task-plans/{plan_id}/run", status_code=202)
async def trigger_task_plan(request: Request, plan_id: UUID, key: Key) -> JSONResponse:
    """立即按当前计划冻结目标入队，同一幂等键重放返回原任务。"""
    task_id = await run_task_plan(str(plan_id), str(key))
    request.app.state.task_wake.set()
    return response(request, {"task_id": task_id}, 202)


@app.get("/api/v1/discovery-history")
async def discovery_history(
    request: Request,
    page: int = Query(1, ge=1, le=100000),
    page_size: int = Query(20, ge=1, le=100),
) -> JSONResponse:
    """分页查看发现结果确认收录的历史批次及处理结果摘要。"""
    return response(request, await list_batches(page, page_size))


@app.get("/api/v1/discovery-history/{batch_id}")
async def discovery_history_detail(request: Request, batch_id: UUID) -> JSONResponse:
    """查看单个历史批次的完整快照、收录状态、分类依据与逐条处理结果。"""
    data = await batch_detail(str(batch_id))
    if data is None:
        return response(request, None, 404, "DISCOVERY_HISTORY_MISSING", "发现历史不存在或已清理")
    return response(request, data)


@app.post("/api/v1/discovery-history/{batch_id}/retry", status_code=202)
async def retry_discovery_history(
    request: Request, batch_id: UUID, change: DiscoveryRetry, key: Key
) -> JSONResponse:
    """仅重试该批次中失败的条目，修正后的条目随新任务留存为新批次。"""
    task_id = await retry_batch(str(key), str(batch_id), change)
    request.app.state.task_wake.set()
    return response(request, {"task_id": task_id}, 202)


@app.get("/api/v1/tasks")
async def list_tasks(
    request: Request,
    status: TaskStatus | None = None,
    origin: TaskOrigin | None = None,
    kind: Literal[
        "refresh", "cover", "import", "integrity", "backup", "restore", "thumbnails", "cleanup", "migrate"
    ]
    | None = None,
    page: int = Query(1, ge=1, le=100000),
    page_size: int = Query(20, ge=1, le=100),
    start: date | None = None,
    end: date | None = None,
) -> JSONResponse:
    """按北京时间创建日期筛选，截止日期包含当天的全部任务。"""
    if (start and end and start > end) or any(
        day and (day.year < 1970 or day == date.max) for day in (start, end)
    ):
        return response(request, None, 422, "INVALID_PERIOD", "请选择有效的任务创建日期范围")
    async with sessions() as db:
        data = await task_page(
            db,
            status,
            page,
            page_size,
            kind=kind,
            origin=origin,
            created_from=midnight(start) if start else None,
            created_before=midnight(end + timedelta(days=1)) if end else None,
        )
        return response(request, data)


@app.post("/api/v1/tasks/history/cleanup")
async def clean_task_history(request: Request, item: TaskCleanup) -> JSONResponse:
    """只接受成员确认的截止日期，未结束及受保护任务不随历史清理删除。"""
    deleted = await purge_history(item)
    return response(request, {"deleted": deleted})


@app.get("/api/v1/tasks/{task_id}")
async def task_detail(request: Request, task_id: UUID) -> JSONResponse:
    """返回任务进度及最多 500 项脱敏结果。"""
    async with sessions() as db:
        job = await task(db, str(task_id))
        if not job:
            return response(request, None, 404, "TASK_NOT_FOUND", "任务不存在")
        return response(request, {**job, "items": await details(db, str(task_id))})


@app.get("/api/v1/tasks/{task_id}/events")
async def task_events(
    request: Request,
    task_id: UUID,
    before: Annotated[int | None, Query(ge=1, le=2147483647)] = None,
) -> JSONResponse:
    """按任务版本分页查看执行日志，不补造旧任务的历史记录。"""
    async with sessions() as db:
        if not await task(db, str(task_id)):
            return response(request, None, 404, "TASK_NOT_FOUND", "任务不存在")
        return response(request, await event_page(db, str(task_id), before))


@app.get("/api/v1/backups")
async def backups(
    request: Request,
    before: UUID | None = None,
    origin: TaskOrigin | None = None,
    locked: bool | None = None,
) -> JSONResponse:
    """按来源和锁定状态分页，备份中心汇总仍统计全局。"""
    return response(
        request,
        await inventory(backup_state(request.app.state), before, origin=origin, locked=locked),
    )


@app.get("/api/v1/backups/usage")
async def backup_usage(request: Request) -> JSONResponse:
    """按需盘点独立备份卷，避免翻页时重复读取全部文件属性。"""
    if request.app.state.preview_slots.locked():
        return response(request, None, 429, "BACKUP_BUSY", "正在处理其他备份，请稍后重试")
    async with request.app.state.preview_slots:
        report = await storage_usage(backup_state(request.app.state))
    return response(request, report)


@app.put("/api/v1/backups/{task_id}")
async def edit_backup(
    request: Request, task_id: UUID, change: BackupRecord, key: Key
) -> JSONResponse:
    """设置名称、备注与锁定状态。"""
    return response(request, {"id": await manage(task_id, change, key)})


@app.delete("/api/v1/backups/{task_id}")
async def remove_backup(
    request: Request,
    task_id: UUID,
    key: Key,
    version: Annotated[int, Query(ge=0)],
    confirmed: bool = False,
) -> JSONResponse:
    """二次确认后删除单个未锁定备份，锁定备份须先解锁。"""
    if not confirmed:
        return response(request, None, 422, "CONFIRM_REQUIRED", "请二次确认后再删除备份")
    return response(
        request,
        {"id": await delete_backup(task_id, version, key, backup_state(request.app.state))},
    )


@app.post("/api/v1/backups/expire")
async def expire_backups_now(request: Request) -> JSONResponse:
    """立即执行一次到期备份清理，与后台自动清理共用同一规则。"""
    if request.app.state.preview_slots.locked():
        return response(request, None, 429, "BACKUP_BUSY", "正在处理其他备份，请稍后重试")
    async with request.app.state.preview_slots:
        deleted = await expire_due_backups(backup_state(request.app.state))
    return response(request, {"deleted": deleted})


@app.get("/api/v1/backups/{task_id}/verification")
async def verify_backup(request: Request, task_id: UUID) -> JSONResponse:
    """只读校验与预览、上传共用并发上限，不生成恢复凭据。"""
    if request.app.state.preview_slots.locked():
        return response(request, None, 429, "BACKUP_BUSY", "正在校验其他备份，请稍后重试")
    async with request.app.state.preview_slots:
        result = await inspect_backup(backup_state(request.app.state), task_id)
    return response(request, result)


@app.get("/api/v1/backups/{task_id}/preview")
async def restore_preview(
    request: Request,
    task_id: UUID,
    mode: Literal["incremental", "full"] = "incremental",
    page: int = Query(default=1, ge=1, le=4000),
    kind: Literal["sites", "categories", "icons"] = "sites",
) -> JSONResponse:
    """只读备份校验及网站、分类和图标差异清单，不启动写入任务。"""
    async with request.app.state.preview_slots:
        report = await preview_restore(
            backup_state(request.app.state), task_id, mode == "full", page, kind
        )
        report["available_bytes"] = await asyncio.to_thread(
            available_bytes, request.app.state.storage
        )
    return response(request, report)


@app.get("/api/v1/backups/{task_id}/download", response_model=None)
async def download_backup(request: Request, task_id: UUID) -> FileResponse | JSONResponse:
    """只允许下载已成功任务的对应产物，不接受用户文件名。"""
    async with sessions() as db:
        job = await task(db, str(task_id))
        if not job or job["kind"] != "backup" or job["status"] != "succeeded":
            return response(request, None, 404, "BACKUP_MISSING", "备份不可用")
        rows = await details(db, str(task_id))
    identifier = UUID(rows[0]["site_id"])
    from app.services.backup_store import (
        LocalBackupStore,
        backup_location,
        cleanup_materialized,
        materialize,
    )

    store = backup_location(backup_state(request.app.state))
    temp: Path | None = None
    try:
        path, temp = await asyncio.to_thread(materialize, store, f"{identifier}.zip")
    except (FileNotFoundError, OSError, ValueError):
        return response(request, None, 404, "BACKUP_MISSING", "备份文件不可用")
    background = BackgroundTask(cleanup_materialized, temp) if not isinstance(store, LocalBackupStore) else None
    return FileResponse(
        path,
        media_type="application/zip",
        filename=f"backup-{identifier}.zip",
        headers={"Cache-Control": "private, no-store"},
        background=background,
    )


@app.post("/api/v1/tasks/restore-incremental", status_code=202)
async def restore_incremental(request: Request, command: RestoreCommand, key: Key) -> JSONResponse:
    """在同一事务内排队保护性备份和已确认的增量恢复。"""
    if command.mode != "incremental":
        return response(request, None, 422, "INVALID_MODE", "请使用全量恢复专用入口")
    task_id = await submit(str(key), command)
    request.app.state.task_wake.set()
    return response(request, {"task_id": task_id}, 202)


@app.post("/api/v1/tasks/restore-full", status_code=202)
async def restore_full(request: Request, command: RestoreCommand, key: Key) -> JSONResponse:
    """仅接收已二次确认的全量覆盖。"""
    if command.mode != "full" or not command.confirm_overwrite:
        return response(request, None, 422, "INVALID_MODE", "全量覆盖需要二次确认")
    task_id = await submit(str(key), command)
    request.app.state.task_wake.set()
    return response(request, {"task_id": task_id}, 202)


@app.post("/api/v1/tasks/backup", status_code=202)
async def backup_task(request: Request, batch: BackupTask, key: Key) -> JSONResponse:
    """手动生成当前共享数据的逻辑备份。"""
    task_id = await submit(str(key), batch)
    request.app.state.task_wake.set()
    return response(request, {"task_id": task_id}, 202)


@app.post("/api/v1/tasks/integrity", status_code=202)
async def check_files(request: Request, batch: IntegrityTask, key: Key) -> JSONResponse:
    """冻结待检查的文件清单并排队。"""
    task_id = await submit(str(key), batch)
    request.app.state.task_wake.set()
    return response(request, {"task_id": task_id}, 202)


@app.post("/api/v1/tasks/thumbnails", status_code=202)
async def rebuild_thumbnail_batch(request: Request, batch: ThumbnailTask, key: Key) -> JSONResponse:
    """冻结待重建缩略图的文件清单并排队，后台逐项强制重建。"""
    task_id = await submit(str(key), batch)
    request.app.state.task_wake.set()
    return response(request, {"task_id": task_id}, 202)


@app.post("/api/v1/tasks/import", status_code=202)
async def new_import_task(request: Request, batch: ImportTask, key: Key) -> JSONResponse:
    """在确认导入后持久化整批选择。"""
    task_id = await submit(str(key), batch)
    request.app.state.task_wake.set()
    return response(request, {"task_id": task_id}, 202)


@app.post("/api/v1/tasks/cover", status_code=202)
async def new_cover_task(request: Request, batch: CoverTask, key: Key) -> JSONResponse:
    """仅为当前未锁定的生成封面排队。"""
    task_id = await submit(str(key), batch)
    request.app.state.task_wake.set()
    return response(request, {"task_id": task_id}, 202)


@app.post("/api/v1/tasks/refresh", status_code=202)
async def new_refresh_task(request: Request, batch: RefreshTask, key: Key) -> JSONResponse:
    """持久化已收录网站刷新任务后再唤醒执行器。"""
    task_id = await submit(str(key), batch)
    request.app.state.task_wake.set()
    return response(request, {"task_id": task_id}, 202)


@app.post("/api/v1/tasks/{task_id}/commands", status_code=202)
async def control_task(
    request: Request, task_id: UUID, command: TaskCommand, key: Key
) -> JSONResponse:
    """在下一个安全检查点执行控制命令，重试返回新任务标识。"""
    result = await submit(str(key), command, str(task_id))
    request.app.state.task_wake.set()
    return response(request, {"task_id": result}, 202)


@app.get("/api/v1/statistics/overview")
async def statistics_overview(request: Request) -> JSONResponse:
    """返回北京时间今天与常用时间窗口访问量。"""
    async with sessions() as db:
        return response(request, await overview(db, request.app.state.cache))


@app.get("/api/v1/statistics/day-ranking")
async def daily_ranking(
    request: Request, day: date, category: UUID | None = None, website: UUID | None = None
) -> JSONResponse:
    """日历中所选自然日的正常网站前十。"""
    if day.year < 1970:
        return response(request, None, 422, "INVALID_PERIOD", "日期超出支持范围")
    async with sessions() as db:
        rows = await day_ranking(
            db, day, str(category) if category else None, str(website) if website else None
        )
    return response(request, {"day": day.isoformat(), "items": rows})


@app.get("/api/v1/statistics/inactive")
async def inactive_report(request: Request) -> JSONResponse:
    """返回达到共享未访问期限的在册网站编号。"""
    from app.services.statistics import inactive_sites

    async with sessions() as db:
        return response(request, await inactive_sites(db))


@app.get("/api/v1/statistics/categories")
async def category_report(request: Request, start: date, end: date) -> JSONResponse:
    """分类分析只按在册网站的当前归属统计。"""
    async with sessions() as db:
        try:
            rows = await category_analysis(db, start, end)
        except Conflict as error:
            return response(request, None, 422, *error.args)
    return response(request, {"start": start.isoformat(), "end": end.isoformat(), "items": rows})


@app.get("/api/v1/statistics/websites/{site_id}")
async def single_site_statistics(request: Request, site_id: UUID) -> JSONResponse:
    """返回正常网站团队统计，不包含个人访问记录。"""
    async with sessions() as db:
        report = await website_statistics(db, str(site_id))
    if report is None:
        return response(request, None, 404, "WEBSITE_MISSING", "网站已移除或不存在")
    return response(request, report)


@app.get("/api/v1/statistics/trend")
async def statistics_trend(
    request: Request,
    start: date,
    end: date,
    category: UUID | None = None,
    website: UUID | None = None,
    growth: bool = False,
    hourly: bool = False,
    all_history: bool = False,
) -> JSONResponse:
    """按日对比，全部历史以首个访问日为起点，按需附带逐小时序列和增长排行。"""
    async with sessions() as db:
        try:
            data = await trend(
                db,
                start,
                end,
                str(category) if category else None,
                str(website) if website else None,
                growth=growth,
                hourly=hourly,
                all_history=all_history,
            )
        except Conflict as error:
            return response(request, None, 422, *error.args)
    return response(request, data)


@app.get("/api/v1/backup-plan")
async def backup_plan(request: Request) -> JSONResponse:
    """与任务中心共用唯一的自动备份计划。"""
    async with sessions() as db:
        plan = await read_plan(db)
        last_run = await last_scheduled_backup(db)
    due = next_run(plan, datetime.now(UTC))
    return response(
        request,
        {
            **plan.model_dump(exclude={"interval_anchor", "catch_up_since"}),
            "next_run": due.isoformat() if due else None,
            "cron_available": cron_available(),
            "last_run": last_run,
        },
    )


@app.put("/api/v1/backup-plan")
async def change_backup_plan(request: Request, plan: BackupPlan, key: Key) -> JSONResponse:
    """变更计划不影响正在执行的备份。"""
    if plan.frequency == "cron" and plan.enabled:
        if not cron_available():
            return response(request, None, 503, "CRON_UNAVAILABLE", "Cron 调度组件不可用")
        if next_run(plan, datetime.now(UTC)) is None:
            return response(
                request, None, 422, "INVALID_CRON", "请输入有有效执行时间的五段 Cron 表达式"
            )
    optional = {
        "frequency",
        "weekday",
        "month_day",
        "interval_minutes",
        "cron_expression",
        "catch_up_minutes",
    }
    values = plan.model_dump(exclude=optional - plan.model_fields_set)
    identifier = await write("backup-plan", str(key), values)
    return response(request, {"id": identifier})


@app.get("/api/v1/settings")
async def settings_view(request: Request) -> JSONResponse:
    """返回全员共享的站点设置与恢复默认值预览。"""
    async with sessions() as db:
        version, value = await cached_settings(db, request.app.state.cache)
    return response(
        request,
        {
            "version": version,
            "settings": value.model_dump(),
            "defaults": SiteSettings().model_dump(),
        },
    )


@app.put("/api/v1/settings")
async def update_settings(request: Request, change: SettingsUpdate, key: Key) -> JSONResponse:
    """校验设置独立版本，提交后通知在线目录。"""
    await write(
        "settings",
        str(key),
        {**change.model_dump(), "settings": change.settings.model_dump(exclude_unset=True)},
    )
    return response(request, {"version": change.version + 1})


@app.get("/api/v1/logs/runtime")
async def runtime_logs_view(
    request: Request, filters: Annotated[RuntimeLogFilter, Query()]
) -> JSONResponse:
    """分页读取脱敏运行日志、错误类型聚合、空间占用与当前策略。"""
    if (filters.start and filters.end and filters.start > filters.end) or any(
        value is not None and (value.year < 1970 or value == date.max) for value in (filters.start, filters.end)
    ):
        return response(request, None, 422, "INVALID_PERIOD", "请选择有效的起止日期")
    if filters.module and filters.module not in {
        "runtime", "error", "api", "tasks", "backups", "files", "database", "catalog", "statistics", "other",
    }:
        return response(request, None, 422, "INVALID_MODULE", "请选择有效的日志模块")
    data = await runtime_log_service.query(Path(request.app.state.log_root), filters)
    return response(request, data.model_dump())


@app.get("/api/v1/logs/runtime/policy")
async def runtime_log_policy(request: Request) -> JSONResponse:
    """读取当前共享策略与部署默认值。"""
    view = await runtime_log_service.policy_view(Path(request.app.state.log_root))
    return response(request, view.model_dump())


@app.put("/api/v1/logs/runtime/policy")
async def save_runtime_log_policy(
    request: Request, change: RuntimeLogConfig, key: Key
) -> JSONResponse:
    """按版本保存日志等级、轮转方式、压缩与保留期，并立即作用于当前进程。"""
    saved = await runtime_log_service.save_policy(
        str(key), change, Path(request.app.state.log_root)
    )
    return response(request, {"version": saved.version})


@app.post("/api/v1/logs/runtime/maintenance")
async def runtime_log_maintenance(
    request: Request, command: RuntimeLogMaintenance, key: Key
) -> JSONResponse:
    """手动轮转当前日志或清理超过保留期的归档；不提供原始日志文件下载。"""
    result = await runtime_log_service.maintain_idempotent(
        str(key), command.action, Path(request.app.state.log_root)
    )
    return response(request, result.model_dump())


@app.get("/api/v1/logs/requests")
async def request_logs(request: Request, filters: Annotated[LogFilter, Query()]) -> JSONResponse:
    """读取近期接口摘要和错误分组，查询本身不产生新摘要。"""
    if filters.start and filters.end and filters.start > filters.end:
        return response(request, None, 422, "INVALID_PERIOD", "开始时间不能晚于结束时间")
    return response(request, request.app.state.request_log.page(filters))


@app.get("/api/v1/logs/operations")
async def operation_logs(
    request: Request,
    before: UUID | None = None,
    request_id: UUID | None = None,
    task_id: UUID | None = None,
    start: date | None = None,
    end: date | None = None,
) -> JSONResponse:
    """读取持久化的共享目录变更记录，按北京时间过滤。"""
    if (start and end and start > end) or any(
        value is not None and (value.year < 1970 or value == date.max) for value in (start, end)
    ):
        return response(request, None, 422, "INVALID_PERIOD", "请选择有效的起止日期")
    async with sessions() as db:
        data = await audit_page(
            db,
            before=str(before) if before else None,
            request_id=str(request_id) if request_id else None,
            task_id=str(task_id) if task_id else None,
            since=midnight(start) if start else None,
            until=midnight(end + timedelta(days=1)) if end else None,
        )
    return response(request, data)


@app.get("/api/v1/cache")
async def cache_status(request: Request) -> JSONResponse:
    """查看当前进程的业务缓存。"""
    return response(request, request.app.state.cache.status())


@app.delete("/api/v1/cache")
async def clear_cache(request: Request) -> JSONResponse:
    """幂等释放业务缓存，不涉及任何持久化数据。"""
    request.app.state.cache.clear()
    return await cache_status(request)


@app.get("/api/v1/websites/popular")
async def popular(request: Request, period: RankingPeriod = "7d") -> JSONResponse:
    """返回按全局展示数量限制的正常网站热门榜单。"""
    async with sessions() as db:
        return response(request, await popular_sites(db, period, request.app.state.cache))


@app.get("/api/v1/recycle-bin/expired")
async def expired_page(request: Request, after: UUID | None = None) -> JSONResponse:
    """分页同步已到期的网站标识，避免误删暂时不可见的个人记录。"""
    limit = 200
    async with sessions() as db:
        ids = await expired_ids(db, str(after) if after else "", limit + 1)
        return response(
            request, {"ids": ids[:limit], "next": ids[limit - 1] if len(ids) > limit else None}
        )


@app.post("/api/v1/catalog/search")
async def search_directory(request: Request, query: SearchQuery) -> JSONResponse:
    """只读检索使用请求体，避免查询内容出现在访问路径。"""
    async with sessions() as db:
        version, rows = await search_rows(db, MAX_SEARCH_ROWS + 1)
    ids = await asyncio.to_thread(candidates, rows, query)
    return response(request, {"version": version, "ids": ids})


@app.get(
    "/api/v1/events",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}}},
)
async def events(request: Request) -> StreamingResponse:
    """订阅共享目录变更，不在长连接上持有数据库会话。"""
    return StreamingResponse(
        catalog_events.stream(request.app.state.generation),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
            "X-Request-ID": request.state.trace,
        },
    )


@app.get("/api/v1/catalog/state")
async def directory_state(request: Request) -> JSONResponse:
    """返回目录校验所需的最小汇总，不下发网站内容。"""
    async with sessions() as db:
        summary = await catalog_state(db)
    return response(request, {"generation": request.app.state.generation, **summary})


@app.get("/api/v1/catalog")
async def directory(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(200, ge=1, le=200),
    deleted_only: bool = False,
) -> JSONResponse:
    async with sessions() as db:
        result = await directory_page(db, request.app.state.cache, page, page_size, deleted_only)
    return response(request, result)


@app.put("/api/v1/websites/{site_id}/cover")
async def update_cover(
    request: Request, site_id: UUID, change: CoverUpdate, key: Key
) -> JSONResponse:
    """显式修改共享封面，沿用网站编辑的版本检查和幂等语义。"""
    values = {
        "version": change.version,
        "cover": change.cover.model_dump_json() if change.cover else None,
    }
    return response(request, {"id": await write("cover", str(key), values, str(site_id))})


@app.post("/api/v1/websites/preview")
async def preview_import(request: Request, batch: Preview) -> JSONResponse:
    return response(request, await preview(batch.urls))


@app.post("/api/v1/websites/inspect")
async def inspect_website(request: Request, item: Inspect) -> JSONResponse:
    """只读获取待录入网址的公开信息；失败时返回空字段供成员手动补充。"""
    return response(request, await inspect_url(item.url))


@app.post("/api/v1/categories")
async def category(request: Request, item: Category, key: Key) -> JSONResponse:
    return response(request, {"id": await write("category", str(key), item.model_dump())}, 201)


@app.put("/api/v1/categories/order")
async def order_categories(request: Request, item: CategoryOrder, key: Key) -> JSONResponse:
    await write("category_order", str(key), item.model_dump(mode="json"))
    return response(request)


@app.put("/api/v1/categories/{category_id}")
async def rename_category(
    request: Request, category_id: UUID, item: CategoryRename, key: Key
) -> JSONResponse:
    await write("category_rename", str(key), item.model_dump(), str(category_id))
    return response(request, {"id": str(category_id)})


@app.delete("/api/v1/categories/{category_id}")
async def delete_category(
    request: Request, category_id: UUID, key: Key, version: int = Query(ge=0)
) -> JSONResponse:
    await write("category_delete", str(key), {"version": version}, str(category_id))
    return response(request, {"id": str(category_id)})


@app.put("/api/v1/websites/order")
async def site_order(request: Request, item: WebsiteOrder, key: Key) -> JSONResponse:
    await write("order", str(key), item.model_dump(mode="json"))
    return response(request)


@app.post("/api/v1/websites/batch")
async def site_batch(request: Request, item: Batch, key: Key) -> JSONResponse:
    await write("batch", str(key), item.model_dump(mode="json", exclude_none=True))
    results = [{"id": str(site.id), "status": "success"} for site in item.items]
    return response(
        request,
        {
            "total": len(results),
            "success": len(results),
            "failed": 0,
            "skipped": 0,
            "items": results,
        },
    )


@app.post("/api/v1/websites/{site_id}/visit")
async def visit(request: Request, site_id: UUID, key: Key) -> JSONResponse:
    await write("visit", str(key), {}, str(site_id))
    return response(request)


@app.post("/api/v1/websites/{site_id}/refresh")
async def refresh(request: Request, site_id: UUID, item: Version, key: Key) -> JSONResponse:
    await write("refresh", str(key), item.model_dump(), str(site_id))
    return response(request, {"id": str(site_id)})


@app.post("/api/v1/websites")
async def create(request: Request, item: Website, key: Key) -> JSONResponse:
    return response(
        request, {"id": await write("create", str(key), item.model_dump(mode="json"))}, 201
    )


@app.put("/api/v1/websites/{site_id}")
async def edit(request: Request, site_id: UUID, item: Replacement, key: Key) -> JSONResponse:
    return response(
        request, {"id": await write("edit", str(key), item.model_dump(mode="json"), str(site_id))}
    )


@app.delete("/api/v1/websites/{site_id}")
async def remove(
    request: Request, site_id: UUID, key: Key, version: int = Query(ge=1)
) -> JSONResponse:
    return response(
        request, {"id": await write("delete", str(key), {"version": version}, str(site_id))}
    )


@app.post("/api/v1/recycle-bin/{site_id}/restore")
async def restore(request: Request, site_id: UUID, item: Version, key: Key) -> JSONResponse:
    return response(
        request, {"id": await write("restore", str(key), item.model_dump(), str(site_id))}
    )


dist = Path(__file__).resolve().parents[2] / "frontend" / "dist"
if dist.is_dir():
    app.mount("/", FrontendAssets(directory=dist, html=True))
