"""运行日志查询、错误聚合、空间占用与维护操作，页面和导出共用同一份脱敏结果。"""

import asyncio
import gzip
import json
import os
import shutil
import stat
import zipfile
from collections import OrderedDict
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.core.database import sessions
from app.core.request_log import BUSINESS_ZONE
from app.core.runtime_logging import (
    LOG_FILE,
    MAX_MESSAGE,
    MODULES,
    RuntimeLogEnv,
    _clean_text,
    _error_or_empty,
    _uuid_or_none,
    configure_runtime_logging,
    flush_runtime_logging,
    log_event,
    manager,
)
from app.repositories import runtime_log as config_repo
from app.schemas.runtime_log import (
    RuntimeLogConfig,
    RuntimeLogDefaults,
    RuntimeLogEntry,
    RuntimeLogGroup,
    RuntimeLogMaintenanceResult,
    RuntimeLogPage,
    RuntimeLogPolicy,
    RuntimeLogSettings,
    RuntimeLogStorage,
    RuntimeLogView,
)

PAGE_SIZE = 50
MAX_PAGE_SIZE = 100
MAX_SCAN_LINES = 50_000
MAX_SCAN_BYTES = 32 * 1024 * 1024
_LEVELS = ("debug", "info", "warning", "error", "critical")


class RuntimeLogFilter(BaseModel):
    """运行日志筛选参数，不写入日志。"""

    model_config = ConfigDict(extra="forbid")
    start: date | None = None
    end: date | None = None
    level: str | None = Field(default=None, pattern="^(debug|info|warning|error|critical)$")
    module: str | None = Field(default=None, pattern="^[a-z]{1,20}$")
    keyword: str = Field(default="", max_length=100)
    request_id: UUID | None = None
    task_id: UUID | None = None
    page: int = Field(default=1, ge=1, le=100000)
    page_size: int = Field(default=PAGE_SIZE, ge=20, le=MAX_PAGE_SIZE)


def log_root(backup_root: Path, env: RuntimeLogEnv | None = None) -> Path:
    """日志目录默认与数据库、备份并列存放，可由部署另指定。"""
    settings = env or RuntimeLogEnv()
    return settings.log_root or backup_root.parent / "logs"


def _archive_paths(root: Path) -> list[Path]:
    """只列出本应用生成的普通归档，不跟随链接或读取任意文件。"""
    result: list[tuple[int, str, Path]] = []
    try:
        entries = list(os.scandir(root))
    except OSError:
        return []
    for entry in entries:
        name = entry.name
        if not name.startswith("runtime.") or name == LOG_FILE:
            continue
        if not name.endswith((".log", ".log.zip", ".log.gz")):
            continue
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            result.append((info.st_mtime_ns, name, Path(entry.path)))
    result.sort(reverse=True)
    return [path for _, _, path in result]


def _read_limited(stream: Any) -> list[str]:
    text: str = stream.read(MAX_SCAN_BYTES + 1).decode("utf-8", "replace")
    return text.splitlines()


def _iter_lines(path: Path) -> list[str]:
    """读取单个日志文件中最多允许的正文行，支持明文与 zip/gzip 归档。"""
    name = path.name
    try:
        if name.endswith(".zip"):
            with zipfile.ZipFile(path) as archive:
                members = [item for item in archive.namelist() if item.endswith(".log")]
                if not members:
                    return []
                with archive.open(members[0]) as stream:
                    return _read_limited(stream)
        if name.endswith(".gz"):
            with gzip.open(path, "rt", encoding="utf-8", errors="replace") as text_stream:
                return text_stream.read(MAX_SCAN_BYTES + 1).splitlines()
        with path.open("r", encoding="utf-8", errors="replace") as text_stream:
            return text_stream.read(MAX_SCAN_BYTES + 1).splitlines()
    except (OSError, KeyError, zipfile.BadZipFile, EOFError, ValueError):
        return []


def _parse_line(line: str) -> dict[str, Any] | None:
    if not line or line[0] != "{":
        return None
    try:
        payload: Any = json.loads(line)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    record: Any = payload.get("record")
    if not isinstance(record, dict):
        return None
    moment: Any = record.get("time")
    timestamp: Any = moment.get("timestamp") if isinstance(moment, dict) else None
    if not isinstance(timestamp, (int, float)) or isinstance(timestamp, bool):
        return None
    level_info: Any = record.get("level")
    level = str(level_info.get("name", "")).lower() if isinstance(level_info, dict) else ""
    if level not in _LEVELS:
        return None
    raw_extra: Any = record.get("extra")
    extra: dict[str, Any] = raw_extra if isinstance(raw_extra, dict) else {}
    module = extra.get("module") if extra.get("module") in MODULES else "runtime"
    raw_event = extra.get("event")
    event: str = raw_event[:40] if isinstance(raw_event, str) else "runtime"
    message = _clean_text(str(record.get("message", "")), MAX_MESSAGE)
    duration = extra.get("duration_ms")
    return {
        "time": datetime.fromtimestamp(timestamp, UTC).isoformat(),
        "day": datetime.fromtimestamp(timestamp, BUSINESS_ZONE).date(),
        "level": level,
        "module": str(module),
        "event": event,
        "message": message,
        "request_id": _uuid_or_none(extra.get("request_id")),
        "task_id": _uuid_or_none(extra.get("task_id")),
        "error_type": _error_or_empty(extra.get("error_type")),
        "duration_ms": duration if isinstance(duration, int) and not isinstance(duration, bool) else None,
    }


def _matches(item: dict[str, Any], filters: RuntimeLogFilter, keyword: str) -> bool:
    day = item["day"]
    if filters.level and item["level"] != filters.level:
        return False
    if filters.module and item["module"] != filters.module:
        return False
    if (filters.start and day < filters.start) or (filters.end and day > filters.end):
        return False
    if filters.request_id and item["request_id"] != str(filters.request_id):
        return False
    if filters.task_id and item["task_id"] != str(filters.task_id):
        return False
    if keyword:
        haystack = " ".join(
            str(item.get(key) or "")
            for key in ("message", "event", "error_type", "request_id", "task_id")
        ).casefold()
        if keyword not in haystack:
            return False
    return True


def storage_summary(root: Path) -> RuntimeLogStorage:
    """统计日志目录只读占用，不返回路径或内容。"""
    active_bytes = archives = archive_bytes = files = 0
    oldest: str | None = None
    message = manager.error
    try:
        active = root / LOG_FILE
        if active.is_file() and not active.is_symlink():
            active_bytes = active.stat().st_size
            files += 1
        for path in _archive_paths(root):
            try:
                info = path.stat()
            except OSError:
                continue
            archive_bytes += info.st_size
            archives += 1
            files += 1
            stamp = datetime.fromtimestamp(info.st_mtime, UTC).isoformat()
            if oldest is None or stamp < oldest:
                oldest = stamp
    except OSError:
        message = message or "日志目录不可读"
    return RuntimeLogStorage(
        total_bytes=active_bytes + archive_bytes,
        files=files,
        active_bytes=active_bytes,
        archive_bytes=archive_bytes,
        archives=archives,
        oldest_archive=oldest,
        state="degraded" if message else "ok",
        message=message,
    )


def _scan(root: Path, filters: RuntimeLogFilter) -> RuntimeLogPage:
    """从最新日志向旧归档扫描，限制总行数和字节数，保证页面查询有界。"""
    keyword = filters.keyword.strip().casefold()
    active = root / LOG_FILE
    ordered: list[Path] = ([active] if active.is_file() and not active.is_symlink() else []) + _archive_paths(root)
    matches: list[dict[str, Any]] = []
    groups: OrderedDict[str, dict[str, Any]] = OrderedDict()
    total = 0
    scanned_lines = 0
    scanned_bytes = 0
    truncated = False
    start_index = (filters.page - 1) * filters.page_size
    end_index = start_index + filters.page_size
    for path in ordered:
        if truncated:
            break
        try:
            size = path.stat().st_size
        except OSError:
            continue
        scanned_bytes += size
        lines = _iter_lines(path)
        for line in reversed(lines):
            scanned_lines += 1
            scanned_bytes += len(line)
            if scanned_lines > MAX_SCAN_LINES or scanned_bytes > MAX_SCAN_BYTES:
                truncated = True
                break
            item = _parse_line(line)
            if item is None or not _matches(item, filters, keyword):
                continue
            total += 1
            error_type = item["error_type"] or (
                "未分类错误" if item["level"] in ("error", "critical") else ""
            )
            if error_type:
                group = groups.get(error_type)
                if group is None:
                    groups[error_type] = {"error_type": error_type, "count": 1, "last_at": item["time"]}
                else:
                    group["count"] += 1
            if start_index <= total - 1 < end_index:
                matches.append(item)
    return RuntimeLogPage(
        items=[RuntimeLogEntry.model_validate(item) for item in matches],
        total=total,
        page=filters.page,
        page_size=filters.page_size,
        more=total > end_index,
        truncated=truncated,
        storage=storage_summary(root),
        policy=RuntimeLogPolicy(version=0),
        error_groups=[
            RuntimeLogGroup.model_validate(row)
            for row in sorted(groups.values(), key=lambda row: (-row["count"], row["error_type"]))[:10]
        ],
    )


def _policy(config: RuntimeLogConfig, version: int | None = None) -> RuntimeLogPolicy:
    data = RuntimeLogSettings.model_validate(config.model_dump(exclude={"version"})).model_dump()
    return RuntimeLogPolicy(version=config.version if version is None else version, **data)


async def policy_view(root: Path) -> RuntimeLogView:
    env = RuntimeLogEnv()
    async with sessions() as db:
        config = await config_repo.read_config(db, env.defaults())
    storage = storage_summary(root)
    return RuntimeLogView(
        policy=_policy(config),
        defaults=RuntimeLogDefaults.model_validate(env.defaults().model_dump()),
        state=storage.state,
        message=storage.message,
    )


async def query(root: Path, filters: RuntimeLogFilter) -> RuntimeLogPage:
    env = RuntimeLogEnv()
    async with sessions() as db:
        config = await config_repo.read_config(db, env.defaults())
    page = _scan(root, filters)
    page.policy = _policy(config)
    return page


def apply_settings(root: Path, config: RuntimeLogConfig) -> None:
    """按共享策略重建当前进程 sink，调高等级仍沿用同一脱敏过滤器。"""
    env = RuntimeLogEnv()
    settings = RuntimeLogSettings.model_validate(config.model_dump(exclude={"version"}))
    configure_runtime_logging(root, settings, json_console=env.log_json, console=env.log_console)


async def load_policy(db: Any, env: RuntimeLogEnv | None = None) -> RuntimeLogConfig:
    """读取共享运行日志策略；缺失记录时使用部署默认值。"""
    settings = env or RuntimeLogEnv()
    return await config_repo.read_config(db, settings.defaults())


async def monitor_runtime_logs(root: Path) -> None:
    """按保留期定期清理过期归档；按日期轮转由文件 sink 在零点自动完成。"""
    while True:
        try:
            env = RuntimeLogEnv()
            async with sessions() as db:
                config = await config_repo.read_config(db, env.defaults())
            settings = RuntimeLogSettings.model_validate(config.model_dump(exclude={"version"}))
            deleted, freed = await asyncio.to_thread(
                _purge_archives, root, settings.retention_days, datetime.now(BUSINESS_ZONE)
            )
            if deleted:
                log_event(
                    "runtime",
                    "log_cleanup",
                    "info",
                    message=f"已按保留期清理 {deleted} 个过期日志归档，释放 {freed} 字节",
                )
        except (OSError, ValueError, RuntimeError):
            log_event("runtime", "log_cleanup_error", "error", message="过期日志归档清理失败")
        await asyncio.sleep(CLEANUP_CHECK_SECONDS)


CLEANUP_CHECK_SECONDS = 3600


async def save_policy(key: str, change: RuntimeLogConfig, root: Path) -> RuntimeLogConfig:
    """保存配置并热更新本进程；版本冲突或幂等冲突不修改当前策略。"""
    from app.services.catalog import write

    await write("runtime-log", key, change.model_dump(mode="json"))
    env = RuntimeLogEnv()
    async with sessions() as db:
        saved = await config_repo.read_config(db, env.defaults())
    apply_settings(root, saved)
    log_event("runtime", "policy_saved", "info", message=f"运行日志策略已保存：等级 {saved.level}")
    return saved


def _compress_file(path: Path, compression: str) -> Path:
    if compression == "none":
        return path
    if compression == "gz":
        target = path.with_name(path.name + ".gz")
        with path.open("rb") as source, gzip.open(target, "wb") as output:
            shutil.copyfileobj(source, output)
        path.unlink(missing_ok=True)
        return target
    target = path.with_name(path.name + ".zip")
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.write(path, arcname=path.name)
    path.unlink(missing_ok=True)
    return target


def _purge_archives(root: Path, retention_days: int, now: datetime) -> tuple[int, int]:
    """仅删除超过保留期的归档文件，绝不删除当前运行日志。"""
    cutoff = now.timestamp() - retention_days * 86400
    deleted = freed = 0
    for path in _archive_paths(root):
        try:
            info = path.stat()
            if info.st_mtime > cutoff:
                continue
            path.unlink()
            deleted += 1
            freed += info.st_size
        except OSError:
            continue
    return deleted, freed


def _rotate_active(root: Path, compression: str) -> bool:
    active = root / LOG_FILE
    try:
        if not active.is_file() or active.stat().st_size == 0:
            return False
        stamp = datetime.fromtimestamp(active.stat().st_mtime, BUSINESS_ZONE)
        archive = root / f"runtime.{stamp.strftime('%Y-%m-%d_%H-%M-%S_%f')}.log"
        os.replace(active, archive)
        _compress_file(archive, compression)
        return True
    except OSError:
        return False


async def maintain(root: Path, action: str) -> RuntimeLogMaintenanceResult:
    """手动轮转或清理归档，复用当前共享策略；不作为页面下载入口。"""
    env = RuntimeLogEnv()
    async with sessions() as db:
        config = await config_repo.read_config(db, env.defaults())
    settings = RuntimeLogSettings.model_validate(config.model_dump(exclude={"version"}))
    now = datetime.now(BUSINESS_ZONE)
    rotated = False
    deleted = freed = 0
    if action == "rotate":
        # 短暂关闭 sink 释放文件句柄，再归档当前文件并重新打开新文件。
        manager.suspend()
        try:
            rotated = await asyncio.to_thread(_rotate_active, root, settings.compression)
        finally:
            apply_settings(root, config)
    if action in ("rotate", "cleanup"):
        deleted, freed = await asyncio.to_thread(_purge_archives, root, settings.retention_days, now)
    log_event(
        "runtime",
        "log_maintenance",
        "info",
        message=f"运行日志维护：{'手动轮转' if action == 'rotate' else '清理过期归档'}，删除 {deleted} 个归档",
    )
    flush_runtime_logging()
    return RuntimeLogMaintenanceResult(
        action="rotate" if action == "rotate" else "cleanup",
        rotated=rotated,
        deleted=deleted,
        freed_bytes=freed,
        storage=storage_summary(root),
    )


async def maintain_idempotent(key: str, action: str, root: Path) -> RuntimeLogMaintenanceResult:
    """同一幂等键重复提交维护命令时复用原结果，避免重复轮转或重复统计清理量。"""
    from app.repositories.tasks import command_result, remember
    from app.services.errors import Conflict

    fingerprint = sha256(json.dumps(["runtime-log-maintenance", action], sort_keys=True).encode()).hexdigest()
    async with sessions() as db:
        known = await command_result(db, key)
    if known:
        if known[0] != fingerprint:
            raise Conflict("IDEMPOTENCY_CONFLICT", "请求标识已用于其他操作")
        return RuntimeLogMaintenanceResult.model_validate_json(known[1])
    result = await maintain(root, action)
    async with sessions.begin() as db:
        known = await command_result(db, key)
        if known:
            if known[0] != fingerprint:
                raise Conflict("IDEMPOTENCY_CONFLICT", "请求标识已用于其他操作")
            return RuntimeLogMaintenanceResult.model_validate_json(known[1])
        await remember(db, key, fingerprint, result.model_dump_json())
    return result


def cleanup_expired(root: Path, retention_days: int, now: datetime | None = None) -> tuple[int, int]:
    """供定时调度调用的归档清理，不触碰当前运行日志。"""
    return _purge_archives(root, retention_days, now or datetime.now(BUSINESS_ZONE))


def date_bounds(day: date) -> tuple[datetime, datetime]:
    start = datetime(day.year, day.month, day.day, tzinfo=BUSINESS_ZONE)
    return start, start + timedelta(days=1)
