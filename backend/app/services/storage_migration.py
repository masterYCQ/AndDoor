"""R27 本地与 S3 之间的双向文件迁移：复制校验、切换前复核与失败保留源存储。"""

import asyncio
import json
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import sessions
from app.core.request_log import current_request_id
from app.core.runtime_logging import log_event
from app.repositories import files as file_repo
from app.repositories import service_state
from app.repositories.operation_audit import record_operation
from app.repositories.recycle import lock_catalog
from app.repositories.tasks import command_result, pending_kinds, remember
from app.schemas.storage import MigrationPayload, StorageKind, StorageStatus
from app.schemas.tasks import TaskOrigin
from app.services.errors import Conflict
from app.services.events import catalog_events
from app.services.files import Storage, StorageSettings, storage_self_check
from app.services.storage_runtime import RuntimeStorage, storage_kind

STORAGE_STATE_KEY = "storage-state"
BATCH_SIZE = 20
MAX_BATCHES = 499


def configured_kind() -> str:
    value = StorageSettings().anydoor_storage
    return value if value in ("local", "s3") else "local"


async def read_active(db: AsyncSession) -> tuple[str | None, str | None]:
    """读取持久化的主存储切换记录；缺失返回 None。"""
    row = await service_state.read(db, STORAGE_STATE_KEY)
    if row is None:
        return None, None
    _version, payload = row
    document: Any = json.loads(payload)
    if not isinstance(document, dict) or document.get("active") not in ("local", "s3"):
        raise ValueError("主存储切换记录异常")
    migrated = document.get("migrated_at")
    return str(document["active"]), str(migrated) if migrated else None


async def status(db: AsyncSession, storage: Storage) -> StorageStatus:
    """当前生效存储、部署配置与是否由迁移覆盖。"""
    active = storage_kind(storage)
    _stored, migrated_at = await read_active(db)
    configured = configured_kind()
    return StorageStatus(
        active=active if active in ("local", "s3") else "local",
        configured=configured,
        overridden=active != configured,
        migrated_at=migrated_at,
    )


def build_target(kind: str, backup_root: Path | None) -> Storage:
    """按部署配置构造目标存储；凭据仅来自环境，不接受浏览器参数。"""
    settings = StorageSettings()
    if kind == "local":
        from app.services.files import LocalStorage

        root = settings.anydoor_storage_root
        if root is None:
            base = backup_root.parent if backup_root is not None else Path(__file__).resolve().parents[2] / "data"
            root = base / "files"
        root = Path(root)
        if not root.is_dir():
            raise OSError("本地目标存储目录不可用")
        return LocalStorage(root)
    if kind == "s3":
        from app.services.s3_storage import S3Settings, S3Storage

        return S3Storage(S3Settings())
    raise ValueError("不支持的目标存储")


def resolve_target(kind: str, storage: Storage, backup_root: Path | None) -> Storage:
    """优先使用应用注入的目标（测试/替换实现），否则按部署配置创建。"""
    targets: Any = getattr(storage, "targets", None)
    if isinstance(targets, dict) and kind in targets:
        return cast(Storage, targets[kind])
    return build_target(kind, backup_root)


def _probe_target(target: Storage) -> bool:
    check = storage_self_check(target)
    if check["storage_type"] == "local":
        return bool(
            check["root_exists"]
            and check["layout_valid"]
            and check["readable"]
            and check["writable"]
            and check["cleanup"]
        )
    probe = getattr(target, "probe_write", None)
    if callable(probe):
        try:
            return bool(probe())
        except (OSError, ValueError, RuntimeError):
            return False
    return False


def _available_target(kind: str, storage: Storage, backup_root: Path | None) -> tuple[Storage | None, str]:
    try:
        target = resolve_target(kind, storage, backup_root)
    except (OSError, RuntimeError, ValueError):
        return None, "目标存储配置不完整或不可用"
    if not _probe_target(target):
        return None, "目标存储不可读写或目录结构异常"
    return target, ""


def _kind(value: str) -> StorageKind:
    if value not in ("local", "s3"):
        raise ValueError("存储类型无效")
    return cast(StorageKind, value)


def _batch_payloads(rows: list[dict[str, Any]], source: str, target: str) -> list[str]:
    """把冻结的文件清单切成复制批次，末尾追加一次切换前全量核对。"""
    identifiers = [str(row["id"]) for row in rows]
    if len(identifiers) > MAX_BATCHES * 200:
        raise Conflict("TOO_MANY_FILES", "文件数量过多，请分批迁移")
    size = max(
        BATCH_SIZE,
        (len(identifiers) + MAX_BATCHES - 1) // MAX_BATCHES,
    )
    payloads: list[str] = []
    for offset in range(0, len(identifiers), size):
        payload = MigrationPayload(
            source=_kind(source), target=_kind(target), file_ids=identifiers[offset : offset + size]
        )
        payloads.append(payload.model_dump_json())
    final = MigrationPayload(source=_kind(source), target=_kind(target), file_ids=identifiers, final=True)
    payloads.append(final.model_dump_json())
    return payloads


async def enqueue_migration(
    key: str | None,
    target: str,
    storage: Storage,
    backup_root: Path | None,
    *,
    origin: TaskOrigin = "manual",
) -> str:
    """校验目标后可恢复地排队迁移；同一次提交复用结果与任务编号。"""
    active = storage_kind(storage)
    if active not in ("local", "s3"):
        raise Conflict("STORAGE_UNSUPPORTED", "当前存储实现不支持迁移")
    if target == active:
        raise Conflict("SAME_STORAGE", "目标存储与当前主存储相同")
    _target, problem = await asyncio.to_thread(_available_target, target, storage, backup_root)
    if problem:
        raise Conflict("STORAGE_UNAVAILABLE", problem)
    fingerprint = sha256(json.dumps(["storage-migrate", active, target]).encode()).hexdigest()
    async with sessions.begin() as db:
        await lock_catalog(db)
        if key:
            known = await command_result(db, key)
            if known:
                if known[0] != fingerprint:
                    raise Conflict("IDEMPOTENCY_CONFLICT", "请求标识已用于不同操作")
                return known[1]
        pending = await pending_kinds(db)
        if pending & {"migrate", "restore", "backup"}:
            raise Conflict("TASK_CONFLICT", "备份、恢复或迁移任务正在进行，请完成后再切换存储")
        rows = await file_repo.all_file_rows(db)
        payloads = _batch_payloads(rows, active, target)
        from app.services.tasks import enqueue

        targets = [(str(uuid4()), 0) for _ in payloads]
        task_id = await enqueue(db, targets, payloads, kind="migrate", origin=origin)
        if key:
            await remember(db, key, fingerprint, task_id)
        await record_operation(
            db, "storage-migrate", target, request_id=current_request_id.get(), task_id=task_id
        )
    catalog_events.task_progress()
    return task_id


def _parse(payload: str | None) -> MigrationPayload:
    if not payload:
        raise ValueError("迁移分项缺少计划")
    return MigrationPayload.model_validate_json(payload)


def _summarize(bad: list[str]) -> str:
    shown = "、".join(bad[:3])
    suffix = f" 等 {len(bad)} 个" if len(bad) > 3 else ""
    return f"目标存储缺少文件或校验值不一致：{shown}{suffix}"


async def _copy_batch(payload: MigrationPayload, storage: Storage, target: Storage) -> str:
    for identifier in payload.file_ids:
        async with sessions() as db:
            rows = await file_repo.file_rows(db, [identifier])
        if not rows:
            return "迁移期间文件清单已变化，请重新发起迁移"
        row = rows[0]
        digest, size = str(row["digest"]), int(row["size"])
        try:
            content = await asyncio.to_thread(storage.read, digest, size)
        except (OSError, ValueError):
            return "源存储文件不可读，已保留原存储"
        try:
            await asyncio.to_thread(target.put, digest, content)
            verified = await asyncio.to_thread(target.read, digest, size)
        except (OSError, ValueError):
            return "目标存储写入或校验失败，已保留原存储"
        if sha256(verified).hexdigest() != digest or len(verified) != size:
            return "目标存储校验值不一致，已保留原存储"
    return ""


async def _verify_target(target: Storage, rows: list[dict[str, Any]]) -> list[str]:
    bad: list[str] = []
    for row in rows:
        digest, size = str(row["digest"]), int(row["size"])
        try:
            content = await asyncio.to_thread(target.read, digest, size)
        except (OSError, ValueError):
            bad.append(str(row["id"]))
            continue
        if sha256(content).hexdigest() != digest or len(content) != size:
            bad.append(str(row["id"]))
    return bad


async def _finalize(
    payload: MigrationPayload, storage: Storage, target: Storage, backup_root: Path | None
) -> str:
    del backup_root
    async with sessions() as db:
        rows = await file_repo.all_file_rows(db)
    manifest = {str(row["id"]): (str(row["digest"]), int(row["size"])) for row in rows}
    if set(manifest) != set(payload.file_ids):
        return "迁移期间文件清单已变化，请重新发起迁移"
    bad = await _verify_target(target, rows)
    if bad:
        return _summarize(bad)
    async with sessions.begin() as db:
        await lock_catalog(db)
        current = await file_repo.all_file_rows(db)
        if {
            str(row["id"]): (str(row["digest"]), int(row["size"])) for row in current
        } != manifest:
            return "迁移期间文件清单已变化，请重新发起迁移"
        pending = await pending_kinds(db)
        if pending & {"restore", "backup"}:
            return "备份或恢复任务正在进行，暂不能切换存储"
        existing = await service_state.read(db, STORAGE_STATE_KEY)
        version = existing[0] if existing else None
        if not await service_state.replace(
            db, STORAGE_STATE_KEY, version, _state_payload(payload.target)
        ):
            return "主存储切换记录已变化，请重新发起迁移"
    _switch_runtime(storage, target)
    log_event(
        "files",
        "storage_switched",
        "info",
        message=f"主存储已从 {payload.source} 切换到 {payload.target}，{len(rows)} 个文件核对一致",
    )
    return ""


def _state_payload(active: str) -> str:
    return json.dumps({"active": active, "migrated_at": datetime.now(UTC).isoformat()})


def _switch_runtime(storage: Storage, target: Storage) -> None:
    """在进程内切换主存储；旧实现交由 lifespan 关闭阶段释放连接。"""
    if isinstance(storage, RuntimeStorage):
        storage.swap(target)
        return
    try:
        from app.main import app
    except ImportError:
        return
    if getattr(app.state, "storage", None) is storage:
        app.state.storage = target


async def run_migration_item(
    item: dict[str, Any], storage: Storage, backup_root: Path | None
) -> str:
    """执行一个迁移分项：复制批次或最终核对并切换；任何异常不切换原存储。"""
    try:
        payload = _parse(item.get("payload"))
    except ValueError:
        return "迁移分项计划无效"
    active = storage_kind(storage)
    if active != payload.source:
        return "当前主存储已变化，请重新发起迁移"
    try:
        target = await asyncio.to_thread(resolve_target, payload.target, storage, backup_root)
    except (OSError, RuntimeError, ValueError):
        return "目标存储配置不完整或不可用"
    if payload.final:
        return await _finalize(payload, storage, target, backup_root)
    return await _copy_batch(payload, storage, target)
