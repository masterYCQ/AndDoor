"""基于 Loguru 的运行日志：统一拦截标准库日志、脱敏、轮转压缩与动态等级。"""

import logging
import re
import sys
import threading
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

from loguru import logger
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.schemas.runtime_log import LogCompression, LogLevel, LogRotation, RuntimeLogSettings

LOG_NAME = "runtime"
LOG_FILE = "runtime.log"
MODULES: tuple[str, ...] = (
    "runtime",
    "error",
    "api",
    "tasks",
    "backups",
    "files",
    "database",
    "catalog",
    "statistics",
    "other",
)
LEVELS: tuple[str, ...] = ("debug", "info", "warning", "error", "critical")
MAX_MESSAGE = 500
_UUID_TEXT = re.compile(r"^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$")
_EVENT_NAME = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_ERROR_TYPE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,80}$")
_MESSAGE_PREFIX = re.compile(r"^([a-z][a-z0-9_]{1,39})=")
_REQUEST_ID = re.compile(r"request_id=([a-f0-9-]{36})")
_TASK_ID = re.compile(r"task_id=([a-f0-9-]{36})")
# 兜底脱敏：即使调用方误传文本，也不把邮箱、手机号、敏感参数或内网地址写入日志。
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_SECRET = re.compile(
    r"(?i)(token|password|passwd|pwd|secret|access_key|secret_key|authorization|cookie)=([^&\s]+)"
)
_QUERY = re.compile(r"(https?://[^\s?]+)\?[^\s]+")
_IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
_STDLIB_LEVELS = {
    "DEBUG": "DEBUG",
    "INFO": "INFO",
    "WARNING": "WARNING",
    "ERROR": "ERROR",
    "CRITICAL": "CRITICAL",
}


class RuntimeLogEnv(BaseSettings):
    """部署环境提供日志目录、控制台 JSON 与共享配置尚未保存时的默认策略。"""

    model_config = SettingsConfigDict(env_prefix="ANYDOOR_", hide_input_in_errors=True)
    log_root: Path | None = None
    log_json: bool = False
    log_console: bool = True
    log_level: LogLevel = "INFO"
    log_rotation: LogRotation = "size"
    log_max_size_mb: int = Field(default=20, ge=1, le=1024)
    log_retention_days: int = Field(default=14, ge=1, le=365)
    log_compression: LogCompression = "zip"

    def defaults(self) -> RuntimeLogSettings:
        return RuntimeLogSettings(
            level=self.log_level,
            rotation=self.log_rotation,
            max_size_mb=self.log_max_size_mb,
            retention_days=self.log_retention_days,
            compression=self.log_compression,
        )


def _clean_text(value: str, limit: int = MAX_MESSAGE) -> str:
    text = _EMAIL.sub("[邮箱已脱敏]", value)
    text = _PHONE.sub("[号码已脱敏]", text)
    text = _SECRET.sub(r"\1=[已脱敏]", text)
    text = _QUERY.sub(r"\1?[参数已脱敏]", text)
    text = _IPV4.sub("[地址已脱敏]", text)
    text = "".join(character for character in text if character >= " " or character == "\t")
    return text[:limit]


def _uuid_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) and _UUID_TEXT.fullmatch(value) else None


def _error_or_empty(value: Any) -> str:
    return value if isinstance(value, str) and _ERROR_TYPE.fullmatch(value) else ""


def _duration_or_none(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 86400000:
        return value
    return None


def _module_for_logger(name: str) -> str:
    if name.startswith(("app.services.backup", "app.services.restore")):
        return "backups"
    if name.startswith("app.services.task"):
        return "tasks"
    if name.startswith(
        (
            "app.services.files",
            "app.services.icon_library",
            "app.services.thumbnails",
            "app.services.storage_migration",
            "app.services.file_cleanup",
        )
    ):
        return "files"
    if name.startswith("app.services.statistics"):
        return "statistics"
    if name.startswith(
        ("app.services.catalog", "app.services.recycle", "app.services.discovery")
    ):
        return "catalog"
    if name == "app.main":
        return "api"
    return "runtime"


def _patch(record: dict[str, Any]) -> None:
    """在写入与控制台输出前统一脱敏，并只保留白名单附加字段。"""
    extra = record["extra"]
    module = extra.get("module")
    event = extra.get("event")
    error_type = _error_or_empty(extra.get("error_type"))
    exception = record.get("exception")
    if exception is not None:
        exc_type = exception[0]
        if not error_type and isinstance(exc_type, type) and issubclass(exc_type, BaseException):
            error_type = _error_or_empty(exc_type.__name__)
        # 仅保留异常类型，禁止堆栈、局部变量和内部路径进入日志。
        record["exception"] = None
    message = _clean_text(str(record["message"]))
    if error_type and "error_type=" not in message:
        message = _clean_text(f"{message} error_type={error_type}")
    record["message"] = message
    file_info = record.get("file")
    if isinstance(file_info, (tuple, list)) and len(file_info) == 2:
        record["file"] = (str(file_info[0]), "")
    safe: dict[str, Any] = {
        "module": module if isinstance(module, str) and module in MODULES else "runtime",
        "event": event if isinstance(event, str) and _EVENT_NAME.fullmatch(event) else "runtime",
        "request_id": _uuid_or_none(extra.get("request_id")),
        "task_id": _uuid_or_none(extra.get("task_id")),
        "error_type": error_type,
        "duration_ms": _duration_or_none(extra.get("duration_ms")),
    }
    if extra.get("bridge") == "stdlib":
        safe["bridge"] = "stdlib"
    record["extra"] = safe


class _InterceptHandler(logging.Handler):
    """把应用、Uvicorn 与 SQLAlchemy 的标准库日志转入 Loguru 文件，正文保持脱敏。"""

    def __init__(self, owner: "RuntimeLogManager") -> None:
        super().__init__(level=logging.DEBUG)
        self._owner = owner

    def emit(self, record: logging.LogRecord) -> None:
        if not self._owner.active:
            return
        try:
            self._forward(record)
        except Exception:  # noqa: BLE001 - 日志桥接失败不得影响业务请求
            return

    def _forward(self, record: logging.LogRecord) -> None:
        name = record.name
        level = _STDLIB_LEVELS.get(record.levelname, "INFO").lower()
        exc_type = ""
        if record.exc_info and isinstance(record.exc_info[0], type):
            exc_type = _error_or_empty(record.exc_info[0].__name__)
        if name.startswith("uvicorn"):
            if record.levelno >= logging.ERROR or record.exc_info:
                kind = exc_type or "ServerError"
                self._write(
                    "error",
                    "framework_error",
                    "error",
                    f"framework_error={kind}",
                    error_type=kind,
                    console=False,
                )
            elif not name.startswith("uvicorn.access") and record.levelno in (
                logging.INFO,
                logging.WARNING,
            ):
                self._write(
                    "runtime",
                    "server",
                    "warning" if record.levelno >= logging.WARNING else "info",
                    _clean_text(record.getMessage(), 240),
                    console=False,
                )
            return
        if name.startswith("sqlalchemy"):
            if record.levelno < logging.WARNING:
                return
            kind = exc_type or ("DatabaseWarning" if record.levelno < logging.ERROR else "DatabaseError")
            # 数据库引擎消息可能包含 SQL 与绑定参数，统一改写为固定文案。
            self._write(
                "database",
                "database",
                "error" if record.levelno >= logging.ERROR else "warning",
                f"数据库引擎异常类型 {kind}",
                error_type=kind,
                console=False,
            )
            return
        if not name.startswith("app."):
            return
        text = _clean_text(record.getMessage())
        prefix = _MESSAGE_PREFIX.match(record.getMessage())
        event = prefix.group(1) if prefix and _EVENT_NAME.fullmatch(prefix.group(1)) else "log"
        request_match = _REQUEST_ID.search(record.getMessage())
        task_match = _TASK_ID.search(record.getMessage())
        self._write(
            _module_for_logger(name),
            event,
            level,
            text,
            error_type=exc_type,
            request_id=request_match.group(1) if request_match else None,
            task_id=task_match.group(1) if task_match else None,
        )

    def _write(
        self,
        module: str,
        event: str,
        level: str,
        message: str,
        *,
        error_type: str = "",
        request_id: str | None = None,
        task_id: str | None = None,
        console: bool = True,
    ) -> None:
        if not self._owner.active:
            return
        logger.bind(
            module=module,
            event=event,
            request_id=request_id,
            task_id=task_id,
            error_type=error_type,
            **({} if console else {"bridge": "stdlib"}),
        ).log(level.upper(), message)


class RuntimeLogManager:
    """管理本进程的运行日志 sink，支持运行期调整等级、轮转与保留策略。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sinks: list[int] = []
        self._settings: RuntimeLogSettings | None = None
        self._error = ""
        self._default_removed = False
        self._intercept: _InterceptHandler | None = None

    @property
    def active(self) -> bool:
        return bool(self._sinks) and self._settings is not None

    @property
    def error(self) -> str:
        """仅返回固定状态，不暴露路径或系统异常正文。"""
        return self._error

    def configure(
        self,
        root: Path,
        settings: RuntimeLogSettings,
        *,
        json_console: bool = False,
        console: bool = True,
    ) -> None:
        with self._lock:
            self._remove_sinks()
            self._error = ""
            try:
                root.mkdir(parents=True, exist_ok=True)
            except OSError:
                self._error = "日志目录不可写，仅输出到控制台"
            sink_ids: list[int] = []
            if not self._error:
                rotation: Any = "00:00" if settings.rotation == "date" else f"{settings.max_size_mb} MB"
                compression = None if settings.compression == "none" else settings.compression
                try:
                    sink_ids.append(
                        logger.add(
                            root / LOG_FILE,
                            level=settings.level,
                            format="{message}",
                            serialize=True,
                            encoding="utf-8",
                            rotation=rotation,
                            retention=f"{settings.retention_days} days",
                            compression=compression,
                            backtrace=False,
                            diagnose=False,
                            catch=True,
                        )
                    )
                except (OSError, ValueError):
                    self._error = "日志文件初始化失败，仅输出到控制台"
            if console:
                try:
                    if json_console:
                        sink_ids.append(
                            logger.add(
                                sys.stderr,
                                level=settings.level,
                                format="{message}",
                                serialize=True,
                                colorize=False,
                                backtrace=False,
                                diagnose=False,
                                filter=lambda item: item["extra"].get("bridge") != "stdlib",
                            )
                        )
                    else:
                        sink_ids.append(
                            logger.add(
                                sys.stderr,
                                level=settings.level,
                                format="{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | "
                                "{extra[module]} | {message}",
                                colorize=False,
                                backtrace=False,
                                diagnose=False,
                                filter=lambda item: item["extra"].get("bridge") != "stdlib",
                            )
                        )
                except (OSError, ValueError):
                    pass
            self._sinks = sink_ids
            self._settings = settings
            if not self._default_removed:
                try:
                    logger.remove(0)
                except ValueError:
                    pass
                self._default_removed = True
            logger.configure(patcher=cast(Any, _patch))
            self._install_intercept()

    def _remove_sinks(self) -> None:
        for sink_id in self._sinks:
            try:
                logger.remove(sink_id)
            except ValueError:
                pass
        self._sinks = []

    def _install_intercept(self) -> None:
        if self._intercept is None:
            self._intercept = _InterceptHandler(self)
            root_logger = logging.getLogger()
            root_logger.addHandler(self._intercept)
            if root_logger.level == logging.NOTSET or root_logger.level > logging.INFO:
                root_logger.setLevel(logging.INFO)
        for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "sqlalchemy", "sqlalchemy.engine"):
            target = logging.getLogger(name)
            if self._intercept not in target.handlers:
                target.addHandler(self._intercept)

    def suspend(self) -> None:
        """临时关闭全部 sink 以便归档当前日志文件，拦截器保持安装。"""
        with self._lock:
            self._remove_sinks()
            _complete_safely()

    def shutdown(self) -> None:
        with self._lock:
            self._remove_sinks()
            self._settings = None
            _complete_safely()


manager = RuntimeLogManager()


def configure_runtime_logging(
    root: Path, settings: RuntimeLogSettings, *, json_console: bool = False, console: bool = True
) -> None:
    manager.configure(root, settings, json_console=json_console, console=console)


def shutdown_runtime_logging() -> None:
    manager.shutdown()


def log_event(
    module: str,
    event: str,
    level: Literal["debug", "info", "warning", "error", "critical"] = "info",
    *,
    message: str,
    request_id: str | None = None,
    task_id: str | None = None,
    error_type: str = "",
    duration_ms: int | None = None,
) -> None:
    """写入一条脱敏结构化运行日志；固定短语由调用方提供，不接收任意外部文本。"""
    if not manager.active:
        return
    logger.bind(
        module=module if module in MODULES else "other",
        event=event,
        request_id=_uuid_or_none(request_id),
        task_id=_uuid_or_none(task_id),
        error_type=_error_or_empty(error_type),
        duration_ms=_duration_or_none(duration_ms),
    ).log(level.upper(), _clean_text(message))


def flush_runtime_logging() -> None:
    """等待所有 sink 写入完成，供测试与关闭阶段使用。"""
    _complete_safely()


def _complete_safely() -> None:
    """Loguru 刷新失败不阻断关闭与维护流程。"""
    with suppress(Exception):
        logger.complete()


def utc_iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, UTC).isoformat()
