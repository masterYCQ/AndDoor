"""持久任务控制：领取和写入检查点均使用短事务，网络调用在事务外。"""

import json
import logging
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any
from uuid import uuid4

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from uuid6 import uuid7

from app.core.database import sessions
from app.repositories import discovery_history as discovery_repo
from app.repositories import tasks as repo
from app.repositories.catalog import catalog_state
from app.repositories.files import verification_ids
from app.repositories.recycle import lock_catalog
from app.repositories.task_policy import read_policies
from app.schemas.cover import GeneratedCover
from app.schemas.restore import RestoreCommand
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
    ThumbnailTask,
)
from app.services import discovery_history as discovery_service
from app.services.errors import Conflict
from app.services.events import catalog_events
from app.services.statistics import midnight

logger = logging.getLogger(__name__)
MAX_BACKLOG = 100
PURGE_KINDS = ("refresh", "cover", "import", "integrity", "thumbnails", "cleanup")
# 定期清理任务沿用普通任务历史的保留天数，只清理已结束记录，人工清理仍可指定截止日期。
CLEANUP_RETENTION_DAYS = 30
TRANSITIONS = {
    "pause": {"queued": "paused", "running": "pausing"},
    "resume": {"paused": "queued"},
    "cancel": {
        "queued": "cancelled",
        "paused": "cancelled",
        "running": "cancelling",
        "pausing": "cancelling",
    },
}


def now() -> str:
    return datetime.now(UTC).isoformat()


async def enqueue(
    db: AsyncSession,
    targets: list[tuple[str, int]],
    payloads: list[str] | None = None,
    *,
    kind: str = "refresh",
    origin: TaskOrigin = "manual",
) -> str:
    """一批提交一份不可变的目标清单；操作标识与检查点一起持久化。"""
    if not targets:
        raise Conflict("NO_FAILURES", "没有可重试的失败项")
    if await repo.backlog(db) >= MAX_BACKLOG:
        raise Conflict("TASK_QUEUE_FULL", "等待中的任务过多，请稍后再试")
    task_id = str(uuid7())
    head = {
        "id": task_id,
        "kind": kind,
        "origin": origin,
        "status": "queued",
        "version": 1,
        "created_at": now(),
        "total": len(targets),
        "succeeded": 0,
        "failed": 0,
    }
    children = [
        {
            "task_id": task_id,
            "position": i,
            "operation_id": str(uuid4()),
            "site_id": site,
            "payload": payloads[i] if payloads is not None else None,
            "site_version": version,
            "status": "queued",
            "message": "",
        }
        for i, (site, version) in enumerate(targets)
    ]
    await repo.create(db, head, children)
    return task_id


async def enqueue_import(
    db: AsyncSession, payloads: list[str], *, origin: TaskOrigin = "manual"
) -> str:
    """预留新站 ID，业务提交与检查点之间重启仍能关联同一网站。"""
    return await enqueue(
        db, [(str(uuid7()), 1) for _ in payloads], payloads, kind="import", origin=origin
    )


async def enqueue_covers(
    db: AsyncSession, targets: list[tuple[str, int]], origin: TaskOrigin
) -> str:
    """锁内批量检查，旧版本或已移除网站要求重新选择，锁定封面不入队。"""
    current = await repo.cover_targets(db, [identifier for identifier, _ in targets])
    eligible = []
    for identifier, version in targets:
        if identifier not in current:
            # 不为已删除、手动上传和已确认截图的条目排队。
            continue
        if current[identifier][0] != version:
            raise Conflict("VERSION_CONFLICT", "所选网站已变化，请刷新后重选")
        raw = current[identifier][1]
        if raw is None or not GeneratedCover.model_validate_json(raw).locked:
            eligible.append((identifier, version))
    if not eligible:
        raise Conflict("NO_COVER_TARGETS", "没有可重新生成的未锁定封面")
    return await enqueue(db, eligible, kind="cover", origin=origin)


async def change(db: AsyncSession, task_id: str, command: TaskCommand) -> str:
    job = await repo.task(db, task_id)
    if not job or job["version"] != command.version:
        raise Conflict("VERSION_CONFLICT", "任务状态已变化，请核对后再操作")
    if command.action == "recheck":
        if job["kind"] not in ("integrity", "thumbnails") or not job["ended_at"]:
            raise Conflict("INVALID_TASK_STATE", "只能重新检查或重建已结束的文件任务")
        targets = await repo.file_targets(db, task_id, failed_only=False)
        return await enqueue(db, [(identifier, 0) for identifier in targets], kind=job["kind"])
    if job["kind"] == "restore" and (command.action != "cancel" or job["status"] != "queued"):
        raise Conflict("INVALID_TASK_STATE", "恢复开始后不能暂停或重放，请重新预览")
    if job["kind"] == "backup":
        if command.action == "retry" and job["status"] in ("failed", "interrupted"):
            return await enqueue(db, [(str(uuid7()), 0)], kind="backup", origin="retry")
        if command.action != "cancel" or job["status"] != "queued":
            raise Conflict("INVALID_TASK_STATE", "备份开始后不能暂停或取消")
    # 中断任务仅在成员核对后显式重试失败项；恢复任务已在上方单独禁止重放。
    if command.action == "retry" and job["status"] in ("partial", "failed", "cancelled", "interrupted"):
        if job["kind"] == "cover":
            return await enqueue_covers(db, await repo.retry_targets(db, task_id), "retry")
        if job["kind"] in ("integrity", "thumbnails"):
            files = await repo.file_targets(db, task_id, failed_only=True)
            return await enqueue(
                db,
                [(identifier, 0) for identifier in files],
                kind=job["kind"],
                origin="retry",
            )
        if job["kind"] == "import":
            payloads = await repo.failed_imports(db, task_id)
            retried = await enqueue_import(db, payloads, origin="retry")
            await discovery_service.link_retry_batch(db, task_id, retried, payloads)
            return retried
        if job["kind"] == "cleanup":
            return await enqueue(db, [(str(uuid7()), 0)], kind="cleanup", origin="retry")
        if job["kind"] == "migrate":
            payloads = await repo.failed_payloads(db, task_id)
            if not payloads:
                raise Conflict("NO_FAILURES", "没有可重试的迁移分项，请重新发起迁移")
            return await enqueue(
                db, [(str(uuid7()), 0) for _ in payloads], payloads, kind="migrate", origin="retry"
            )
        return await enqueue(db, await repo.retry_targets(db, task_id), origin="retry")
    target = TRANSITIONS.get(command.action, {}).get(job["status"])
    if not target:
        raise Conflict("INVALID_TASK_STATE", "当前任务状态不支持此操作")
    if target == "cancelled":
        stamp = now()
        await repo.skip_pending(db, task_id, stamp)
        await discovery_repo.mark_skipped(db, task_id, stamp)
        await repo.update_task(db, task_id, status=target, ended_at=stamp)
    else:
        await repo.update_task(db, task_id, status=target)
    return task_id


async def execution_policies() -> TaskPolicies:
    """读取当前共享执行策略；缺失时返回安全的默认文档。"""
    async with sessions() as db:
        return await read_policies(db)


async def run_scheduled_cleanup() -> str:
    """定期清理任务只删除超过保留期且已结束的普通任务，保留备份、恢复与审计。"""
    before = datetime.now(UTC) - timedelta(days=CLEANUP_RETENTION_DAYS)
    try:
        async with sessions.begin() as db:
            await lock_catalog(db)
            deleted = await repo.purge_terminal(db, before.isoformat(), PURGE_KINDS)
        if deleted:
            catalog_events.task_progress()
        return ""
    except (SQLAlchemyError, ValueError, RuntimeError) as exc:
        logger.error("cleanup_task_error=%s", type(exc).__name__)
        return "过期任务历史清理失败，请稍后在任务历史清理中核对"


async def purge_history(request: TaskCleanup) -> int:
    """显式清理结束较早的普通目录任务，保留备份保护状态和审计关联。"""
    if request.finished_before.year < 1970 or request.finished_before.year >= 9999:
        raise Conflict("INVALID_PERIOD", "请选择有效的清理截止日期")
    async with sessions.begin() as db:
        await lock_catalog(db)
        deleted = await repo.purge_terminal(db, midnight(request.finished_before), PURGE_KINDS)
    if deleted:
        catalog_events.task_progress()
    return deleted


async def submit(
    key: str,
    command: (
        RestoreCommand
        | BackupTask
        | ImportTask
        | IntegrityTask
        | ThumbnailTask
        | RefreshTask
        | TaskCommand
    ),
    task_id: str = "",
) -> str:
    """状态命令串行核验，幂等重放不得重复入队或二次取消。"""
    payload = (
        command.model_dump(mode="json", exclude={"discovery"})
        if isinstance(command, ImportTask) and command.discovery is None
        else command.model_dump(mode="json")
    )
    fingerprint = sha256(
        json.dumps(["task", task_id, payload], sort_keys=True).encode()
    ).hexdigest()
    async with sessions.begin() as db:
        await lock_catalog(db)
        known = await repo.command_result(db, key)
        if known:
            if known[0] != fingerprint:
                raise Conflict("IDEMPOTENCY_CONFLICT", "请求标识已被其他操作使用")
            return known[1]
        if isinstance(command, (RestoreCommand, ImportTask, RefreshTask)) or (
            isinstance(command, TaskCommand) and command.action in ("resume", "retry")
        ):
            pending = await repo.pending_kinds(db)
            if "restore" in pending or (
                isinstance(command, RestoreCommand) and pending & {"import", "refresh", "cover"}
            ):
                raise Conflict("TASK_CONFLICT", "请先完成或取消冲突的目录任务，再重新核对")
        if isinstance(command, RestoreCommand):
            source = await repo.task(db, str(command.source))
            if not source or source["kind"] != "backup" or source["status"] != "succeeded":
                raise Conflict("BACKUP_MISSING", "备份不存在")
            if await catalog_state(db) != command.state.model_dump():
                raise Conflict("VERSION_CONFLICT", "目录已变化，请重新预览")
            protection = await enqueue(db, [(str(uuid7()), 0)], kind="backup", origin="protection")
            result = await enqueue(
                db, [(protection, 0)], [command.model_dump_json()], kind="restore"
            )
        elif isinstance(command, BackupTask):
            result = await enqueue(db, [(str(uuid7()), 0)], kind="backup")
        elif isinstance(command, IntegrityTask):
            files = await verification_ids(db, command.page, 500)
            if not files:
                raise Conflict("EMPTY_FILE_PAGE", "该批次没有可核验的图标，请刷新占用")
            result = await enqueue(db, [(identifier, 0) for identifier in files], kind="integrity")
        elif isinstance(command, ThumbnailTask):
            files = await verification_ids(db, command.page, 500)
            if not files:
                raise Conflict("EMPTY_FILE_PAGE", "该批次没有可重建缩略图的图标，请刷新占用")
            result = await enqueue(db, [(identifier, 0) for identifier in files], kind="thumbnails")
        elif isinstance(command, ImportTask):
            result = await enqueue_import(db, [item.model_dump_json() for item in command.items])
            if command.discovery is not None:
                await discovery_service.register_batch(db, result, command.discovery)
        elif isinstance(command, CoverTask):
            result = await enqueue_covers(
                db, [(str(item.id), item.version) for item in command.items], "manual"
            )
        elif isinstance(command, RefreshTask):
            result = await enqueue(db, [(str(item.id), item.version) for item in command.items])
        else:
            result = await change(db, task_id, command)
        await repo.remember(db, key, fingerprint, result)
    catalog_events.task_progress()
    return result


async def checkpoint(
    db: AsyncSession, job: dict[str, Any], item: dict[str, Any], error: str
) -> None:
    """消费当前项后再响应暂停或取消，已成功的写入绝不标记为取消。"""
    success = job["succeeded"] + int(not error)
    failed = job["failed"] + int(bool(error))
    stamp = now()
    message = error or {
        "restore": "恢复已提交，已保留保护性备份",
        "backup": "备份已生成并校验",
        "import": "导入成功",
        "refresh": "刷新成功",
        "cover": "已重新生成艺术封面",
        "integrity": "大小与摘要一致",
        "thumbnails": "缩略图已重建",
        "cleanup": "过期任务历史已清理",
        "migrate": "文件迁移批次已处理",
    }[job["kind"]]
    await repo.set_item(
        db,
        item["operation_id"],
        status="failed" if error else "succeeded",
        message=message,
        payload=item.get("payload") if error else None,
        finished_at=stamp,
    )
    status = job["status"]
    ended = None
    if success + failed == job["total"]:
        status = "succeeded" if not failed else ("partial" if success else "failed")
        ended = stamp
    elif status == "pausing":
        status = "paused"
    elif status == "cancelling":
        status = "cancelled"
        await repo.skip_pending(db, job["id"], stamp)
        await discovery_repo.mark_skipped(db, job["id"], stamp)
        ended = stamp
    await repo.update_task(
        db, job["id"], status=status, succeeded=success, failed=failed, ended_at=ended
    )
    if job["kind"] == "import":
        await discovery_repo.record_item_result(
            db,
            job["id"],
            int(item["position"]),
            "failed" if error else "succeeded",
            message,
            stamp,
            status,
        )
