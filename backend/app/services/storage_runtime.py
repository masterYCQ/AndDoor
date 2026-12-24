"""可在运行期切换底层主存储的代理，供上传、读取与迁移共用同一入口。"""

from pathlib import Path
from typing import Any

from app.services.files import LocalStorage, Storage
from app.services.s3_storage import S3Storage


def unwrap(storage: Storage) -> Any:
    """返回真实存储实现；测试直接注入的实现原样返回。"""
    return getattr(storage, "current", storage)


def storage_kind(storage: Storage) -> str:
    """识别底层存储类型，用于备份清单标记、存储管理与清理策略。"""
    inner = unwrap(storage)
    if isinstance(inner, LocalStorage):
        return "local"
    if isinstance(inner, S3Storage):
        return "s3"
    declared = getattr(inner, "kind", None)
    if declared in ("local", "s3"):
        return str(declared)
    return "remote"


class RuntimeStorage:
    """单进程内原子切换主存储；所有调用方在调用时读取当前实现。"""

    def __init__(self, initial: Storage, *, targets: dict[str, Storage] | None = None) -> None:
        self._current: Storage = initial
        self.targets: dict[str, Storage] = targets or {}

    @property
    def current(self) -> Storage:
        return self._current

    @property
    def retired(self) -> list[Storage]:
        """已切换下线的旧实现，由 lifespan 关闭时统一释放连接。"""
        return list(getattr(self, "_retired", []))

    def swap(self, replacement: Storage) -> Storage:
        """替换当前实现并记录旧实现，调用方负责在关闭阶段释放连接。"""
        previous = self._current
        self._current = replacement
        if previous is not replacement:
            self._retire(previous)
        return previous

    def _retire(self, storage: Storage) -> None:
        retired: list[Storage] = getattr(self, "_retired", [])
        retired.append(storage)
        self._retired = retired

    def put(self, digest: str, content: bytes) -> bool:
        return self._current.put(digest, content)

    def read(self, digest: str, size: int) -> bytes:
        return self._current.read(digest, size)

    def discard_new(self, digest: str) -> None:
        self._current.discard_new(digest)


def retire(storage: Storage) -> None:
    """关闭已下线的网络存储连接；本地存储无需释放。"""
    close = getattr(storage, "close", None)
    if callable(close):
        try:
            close()
        except Exception:  # noqa: BLE001 - 关闭旧连接失败不影响新存储使用
            return


def local_root(backup_root: Path) -> Path:
    """本地存储缺省根目录与数据库、备份目录并列，部署显式配置优先。"""
    from app.services.files import StorageSettings

    configured = StorageSettings().anydoor_storage_root
    return Path(configured) if configured else backup_root.parent / "files"
