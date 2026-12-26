"""单进程串行批量刷新执行器。数据库是队列真相，事件只负责唤醒。"""

import asyncio
import logging
from pathlib import Path
from stat import S_ISREG
from typing import Any
from uuid import UUID
from zipfile import BadZipFile
from zlib import error as ZlibError

from sqlalchemy.exc import SQLAlchemyError

from app.core.database import sessions
from app.repositories import discovery_history as discovery_repo
from app.repositories import tasks as repo
from app.repositories.files import file_info
from app.repositories.recycle import lock_catalog
from app.repositories.task_policy import read_policies
from app.schemas.catalog import Website
from app.schemas.tasks import MAX_TASK_CONCURRENCY, POLICY_KINDS, TaskKindPolicy
from app.services.backup import create_package, verify_package
from app.services.backup_store import backup_location
from app.services.catalog import write
from app.services.errors import Conflict
from app.services.events import catalog_events
from app.services.files import Storage
from app.services.restore import restore_item
from app.services.storage_migration import run_migration_item
from app.services.tasks import checkpoint, now, run_scheduled_cleanup
from app.services.thumbnails import ThumbnailCache

logger = logging.getLogger(__name__)
RETRY_SECONDS = 5
IDLE_CHECK_SECONDS = 60
SHUTDOWN_GRACE_SECONDS = 5
TIMEOUT_MESSAGE = "执行超时，已停止本次处理"
# 仅瞬时读取或获取失败可自动重试；缺失、版本变化和校验摘要异常需成员核对。
AUTO_RETRY_ERRORS = {
    TIMEOUT_MESSAGE,
    "获取失败，请检查站点及出网策略",
    "无法读取网站信息",
    "文件读取失败",
}
MAX_TASK_WORKERS = len(POLICY_KINDS) * MAX_TASK_CONCURRENCY + 2


class TaskScheduler:
    """协调按任务类型的并发名额，同一任务仍只允许一个在途条目。"""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.tasks: set[str] = set()
        self.kinds: dict[str, int] = {}
        self.generation = 0
        self.waiters: set[asyncio.Event] = set()

    def notify(self) -> None:
        """同步广播变化，避免多个等待者丢失唤醒。"""
        self.generation += 1
        waiters = list(self.waiters)
        self.waiters.clear()
        for waiter in waiters:
            waiter.set()

    async def wait(self, seen: int) -> None:
        if self.generation != seen:
            return
        waiter = asyncio.Event()
        self.waiters.add(waiter)
        try:
            if self.generation != seen:
                return
            await waiter.wait()
        finally:
            self.waiters.discard(waiter)

    def acquire(self, task_id: str, kind: str) -> None:
        self.tasks.add(task_id)
        self.kinds[kind] = self.kinds.get(kind, 0) + 1

    def release(self, task_id: str, kind: str) -> None:
        self.tasks.discard(task_id)
        remaining = self.kinds.get(kind, 1) - 1
        if remaining > 0:
            self.kinds[kind] = remaining
        else:
            self.kinds.pop(kind, None)


async def concurrency_limits(db: Any) -> dict[str, int]:
    """目录任务读取共享策略，备份与恢复保持单并发。"""
    document = await read_policies(db)
    limits: dict[str, int] = {kind: document.policies[kind].concurrency for kind in POLICY_KINDS}
    for kind in repo.TASK_KINDS:
        limits.setdefault(kind, 1)
    return limits


async def claim(
    stopping: asyncio.Event | None = None,
    scheduler: TaskScheduler | None = None,
) -> tuple[bool, dict[str, Any] | None]:
    """恢复时先查已提交操作，再按类型并发名额决定是否重用原操作键继续刷新。"""
    async with sessions.begin() as db:
        await lock_catalog(db)
        if scheduler is None:
            job = await repo.next_job(db)
        else:
            limits = await concurrency_limits(db)
            allowed = tuple(
                kind for kind, limit in limits.items() if scheduler.kinds.get(kind, 0) < limit
            )
            job = await repo.next_job(db, allowed_kinds=allowed, excluded_tasks=scheduler.tasks)
        if not job:
            return False, None
        task_id = job["id"]
        item = await repo.next_item(db, task_id)
        if stopping is not None and stopping.is_set():
            return False, None
        if not item:
            raise RuntimeError("任务缺少检查点")
        if item["status"] == "running" and await repo.completed(db, item["operation_id"]):
            await checkpoint(db, job, item, "")
            return True, None
        if job["kind"] == "restore" and job["status"] == "running":
            stamp = now()
            await repo.set_item(
                db,
                item["operation_id"],
                status="failed",
                finished_at=stamp,
                message="恢复中断，未发现提交记录，请检查后重新预览",
            )
            await repo.update_task(db, task_id, status="interrupted", failed=1, ended_at=stamp)
            return True, None
        if job["status"] in ("pausing", "cancelling"):
            if item["status"] == "running":
                await repo.set_item(db, item["operation_id"], status="queued")
            if job["status"] == "pausing":
                await repo.update_task(db, task_id, status="paused")
            else:
                stamp = now()
                await repo.skip_pending(db, task_id, stamp)
                await discovery_repo.mark_skipped(db, task_id, stamp)
                await repo.update_task(db, task_id, status="cancelled", ended_at=stamp)
            return True, None
        if job["status"] == "queued":
            await repo.update_task(
                db, task_id, status="running", started_at=job["started_at"] or now()
            )
        await repo.set_item(
            db, item["operation_id"], status="running", attempts=item["attempts"] + 1
        )
        item["attempts"] += 1
        item["kind"] = job["kind"]
        return True, item


async def verify_file(storage: Storage, identifier: str) -> str:
    """释放会话后读取对象，损坏和缺失分别记录，不回显路径。"""
    async with sessions() as db:
        info = await file_info(db, identifier)
    if not info:
        return "文件登记已不存在"
    try:
        await asyncio.to_thread(storage.read, info["digest"], info["size"])
    except FileNotFoundError:
        return "文件缺失"
    except ValueError:
        return "大小或摘要异常"
    except OSError:
        return "文件读取失败"
    return ""


async def rebuild_thumbnails(
    storage: Storage, thumbnails: ThumbnailCache, identifier: str
) -> str:
    """按已登记资源强制重建各展示尺寸缩略图，不改原图、引用和文件登记。"""
    async with sessions() as db:
        info = await file_info(db, identifier)
    if not info:
        return "文件登记已不存在"
    try:
        await thumbnails.rebuild(storage, info["digest"], info["size"])
    except FileNotFoundError:
        return "文件缺失"
    except ValueError:
        return "大小或摘要异常"
    except OSError:
        return "文件读取失败"
    return ""


def verify_existing_backup(target: Path) -> bool:
    """缺失时允许重新生成，目录和链接等异常产物需要人工核对。"""
    try:
        entry = target.lstat()
    except FileNotFoundError:
        return False
    if not S_ISREG(entry.st_mode):
        raise ValueError("备份产物不是普通文件")
    verify_package(target)
    return True


async def _existing_remote_backup(store: object, name: str) -> Path | None:
    """远端备份位置已有对象时下载到临时副本校验，损坏时拒绝覆盖。"""
    from app.services.backup_store import cleanup_materialized, materialize

    try:
        path, temp = await asyncio.to_thread(materialize, store, name)
    except FileNotFoundError:
        return None
    try:
        verify_package(path)
    finally:
        cleanup_materialized(temp)
    return path


async def run_backup(storage: Storage, root: Any, identifier: UUID) -> str:
    """重启时先核对已经发布的同编号产物，不覆盖损坏包。"""
    from app.services.backup_store import LocalBackupStore

    store = backup_location(root)
    name = f"{identifier}.zip"
    try:
        if isinstance(store, LocalBackupStore):
            if await asyncio.to_thread(verify_existing_backup, store.path(name)):
                return ""
        elif await asyncio.to_thread(store.exists, name):
            await _existing_remote_backup(store, name)
            return ""
        await create_package(root, identifier, storage)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        RuntimeError,
        BadZipFile,
        EOFError,
        ZlibError,
        SQLAlchemyError,
    ) as exc:
        logger.error("backup_id=%s backup_error=%s", identifier, type(exc).__name__)
        return "备份失败，请检查数据版本、资源完整性和备份目录空间"
    return ""


async def dispatch_item(
    item: dict[str, Any], storage: Storage | None, backup_root: Path | object | None
) -> str:
    """按任务类型执行单个检查点，恢复和备份不进入自动重试路径。"""
    if item["kind"] == "restore":
        if storage is None or backup_root is None:
            raise RuntimeError("恢复存储未初始化")
        return await restore_item(backup_root, storage, item)
    if item["kind"] == "backup":
        if storage is None or backup_root is None:
            raise RuntimeError("备份存储未初始化")
        return await run_backup(storage, backup_root, UUID(item["site_id"]))
    if item["kind"] == "integrity":
        if storage is None:
            raise RuntimeError("文件存储未初始化")
        return await verify_file(storage, item["site_id"])
    if item["kind"] == "thumbnails":
        if storage is None:
            raise RuntimeError("文件存储未初始化")
        cache = _shared_thumbnails()
        if cache is None:
            raise RuntimeError("缩略图缓存未初始化")
        return await rebuild_thumbnails(storage, cache, item["site_id"])
    if item["kind"] == "cleanup":
        return await run_scheduled_cleanup()
    if item["kind"] == "migrate":
        if storage is None or backup_root is None:
            raise RuntimeError("迁移存储未初始化")
        local_root = getattr(backup_root, "local_root", None)
        if local_root is None and isinstance(backup_root, Path):
            local_root = backup_root
        return await run_migration_item(item, storage, local_root if isinstance(local_root, Path) else None)
    return await process_website(item)


def _shared_thumbnails() -> ThumbnailCache | None:
    """重建任务使用应用级共享缩略图缓存，不另建脱离占用统计的实例。"""
    from app.main import app

    cache = getattr(app.state, "thumbnails", None)
    return cache if isinstance(cache, ThumbnailCache) else None


async def item_policy(kind: str) -> TaskKindPolicy | None:
    """只读取允许限时及自动重试的目录任务类型策略。"""
    if kind not in POLICY_KINDS:
        return None
    async with sessions() as db:
        return (await read_policies(db)).policies[kind]


async def reschedule_failed(item: dict[str, Any], policy: TaskKindPolicy, error: str) -> bool:
    """未超过次数且失败原因可重试时重新排队，保留同一操作标识。"""
    if item["attempts"] > policy.retries or error not in AUTO_RETRY_ERRORS:
        return False
    async with sessions.begin() as db:
        await lock_catalog(db)
        if not await repo.task(db, item["task_id"]):
            raise RuntimeError("任务已不存在")
        await repo.set_item(
            db,
            item["operation_id"],
            status="queued",
            message=f"第 {item['attempts']} 次执行未完成，将自动重试",
            finished_at=None,
        )
    catalog_events.task_progress()
    return True


async def process_one(
    storage: Storage | None = None,
    backup_root: Path | object | None = None,
    *,
    stopping: asyncio.Event | None = None,
    scheduler: TaskScheduler | None = None,
) -> bool:
    """每次只领取一条；关闭或异常后不丢失当前操作键并释放并发名额。"""
    if scheduler is None:
        found, item = await claim(stopping)
    else:
        async with scheduler.lock:
            found, item = await claim(stopping, scheduler)
            if item:
                scheduler.acquire(str(item["task_id"]), str(item["kind"]))
    if not found:
        return False
    try:
        catalog_events.task_progress()
        if not item:
            return True
        policy = await item_policy(item["kind"])
        error = ""
        if policy is None:
            error = await dispatch_item(item, storage, backup_root)
        else:
            try:
                async with asyncio.timeout(policy.timeout_seconds):
                    error = await dispatch_item(item, storage, backup_root)
            except TimeoutError:
                error = TIMEOUT_MESSAGE
            if error and await reschedule_failed(item, policy, error):
                return True
        async with sessions.begin() as db:
            await lock_catalog(db)
            job = await repo.task(db, item["task_id"])
            if not job:
                raise RuntimeError("任务已不存在")
            await checkpoint(db, job, item, error)
        catalog_events.task_progress()
        return True
    finally:
        if item is not None and scheduler is not None:
            async with scheduler.lock:
                scheduler.release(str(item["task_id"]), str(item["kind"]))
            scheduler.notify()


async def process_website(item: dict[str, Any]) -> str:
    """逐项执行导入和刷新，只返回脱敏的错误原因。"""
    error = ""
    importing = item["kind"] == "import"
    try:
        if item["kind"] == "cover":
            await write(
                "generate_cover",
                item["operation_id"],
                {
                    "version": item["site_version"],
                    "seed": UUID(item["operation_id"]).int & 0xFFFFFFFF,
                },
                item["site_id"],
                task_id=item["task_id"],
            )
            return ""
        values = (
            Website.model_validate_json(item["payload"]).model_dump(mode="json")
            if importing
            else {"version": item["site_version"]}
        )
        await write(
            "create" if importing else "refresh",
            item["operation_id"],
            values,
            item["site_id"],
            task_id=item["task_id"],
        )
    except Conflict as exc:
        if importing:
            error = {
                "CATEGORY_MISSING": "分类已失效",
                "WEBSITE_ALREADY_EXISTS": "网站已收录",
                "WEBSITE_IN_RECYCLE_BIN": "网站在回收站中，请先恢复",
            }.get(exc.args[0], "导入冲突")
        else:
            error = (
                "网站内容已变化或已移除"
                if exc.args[0] == "VERSION_CONFLICT"
                else "获取失败，请检查站点及出网策略"
            )
    except (OSError, ValueError) as exc:
        logger.warning("task_id=%s item_error=%s", item["task_id"], type(exc).__name__)
        error = "无法读取网站信息"
    return error


async def _wait_change(
    scheduler: TaskScheduler, seen: int, stopping: asyncio.Event, timeout: float
) -> None:
    """等待队列或并发名额变化；停止与超时都返回给调用方重新核对。"""
    if stopping.is_set() or scheduler.generation != seen:
        return
    change = asyncio.create_task(scheduler.wait(seen))
    stop = asyncio.create_task(stopping.wait())
    try:
        await asyncio.wait({change, stop}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for pending in (change, stop):
            if not pending.done():
                pending.cancel()
        await asyncio.gather(change, stop, return_exceptions=True)


async def _forward_wake(
    scheduler: TaskScheduler, wake: asyncio.Event, stopping: asyncio.Event
) -> None:
    while not stopping.is_set():
        await wake.wait()
        wake.clear()
        scheduler.notify()


async def _worker_loop(
    scheduler: TaskScheduler,
    wake: asyncio.Event,
    storage: Storage | None,
    backup_root: Path | object | None,
    stopping: asyncio.Event,
) -> None:
    """每个执行槽一次只处理一条，空闲时等待广播，不轮询数据库。"""
    seen = scheduler.generation
    while not stopping.is_set():
        current = seen
        try:
            worked = await process_one(storage, backup_root, stopping=stopping, scheduler=scheduler)
        except (SQLAlchemyError, RuntimeError) as exc:
            logger.error("task_worker_error=%s", type(exc).__name__)
            try:
                await asyncio.wait_for(stopping.wait(), RETRY_SECONDS)
            except TimeoutError:
                pass
            seen = scheduler.generation
            continue
        if worked:
            await asyncio.sleep(0)
            seen = scheduler.generation
            continue
        await _wait_change(scheduler, current, stopping, IDLE_CHECK_SECONDS)
        seen = scheduler.generation


async def monitor_tasks(
    wake: asyncio.Event,
    storage: Storage | None = None,
    backup_root: Path | object | None = None,
    *,
    stopping: asyncio.Event | None = None,
) -> None:
    """启动即按类型并发处理持久任务，关闭时在已领取条目的检查点停止。"""
    if stopping is None:
        stopping = asyncio.Event()
    scheduler = TaskScheduler()
    watcher = asyncio.create_task(_forward_wake(scheduler, wake, stopping))
    workers = [
        asyncio.create_task(_worker_loop(scheduler, wake, storage, backup_root, stopping))
        for _ in range(MAX_TASK_WORKERS)
    ]
    try:
        await asyncio.gather(*workers)
    finally:
        pending = [task for task in (watcher, *workers) if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
