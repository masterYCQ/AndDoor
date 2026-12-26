"""逻辑备份 ZIP 的存放位置：本地目录或 S3 兼容存储的独立桶/前缀（R19）。

业务文件主存储与备份位置相互独立：备份位置由 ``ANYDOOR_BACKUP_S3_*`` 单独配置，
未配置时保持既有本地 ``ANYDOOR_BACKUP_ROOT`` 目录行为。调用方通过统一存取接口
操作备份包，不直接拼接路径；测试也可继续注入本地目录路径。
"""

import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, cast, runtime_checkable


@runtime_checkable
class BackupStore(Protocol):
    """备份包的最小存取接口，方法应在工作线程中调用。"""

    @property
    def kind(self) -> str: ...

    def exists(self, name: str) -> bool: ...

    def size(self, name: str) -> int | None: ...

    def read_bytes(self, name: str) -> bytes: ...

    def write_bytes(self, name: str, content: bytes) -> None: ...

    def remove(self, name: str) -> None: ...

    def free(self) -> int | None: ...

    def hide(self, name: str, tombstone: str) -> None: ...

    def unhide(self, tombstone: str, name: str) -> None: ...

    def discard_hidden(self, tombstone: str) -> None: ...


@dataclass(frozen=True)
class LocalBackupStore:
    """本机目录，保留既有原子发布、链接校验与容量查询行为。"""

    root: Path
    kind: str = "local"
    local_root: Any = None

    def path(self, name: str) -> Path:
        """仅接受服务端生成的文件名，拒绝路径分隔符和越界名称。"""
        if not name or "/" in name or "\\" in name or name in (".", "..") or name.startswith(".."):
            raise ValueError("备份文件名无效")
        return self.root / name

    def exists(self, name: str) -> bool:
        target = self.path(name)
        try:
            info = target.lstat()
        except OSError:
            return False
        return not target.is_symlink() and target.is_file() and info.st_size > 0

    def size(self, name: str) -> int | None:
        target = self.path(name)
        try:
            info = target.lstat()
        except OSError:
            return None
        if target.is_symlink() or not target.is_file() or info.st_size <= 0:
            return None
        return info.st_size

    def read_bytes(self, name: str) -> bytes:
        return self.path(name).read_bytes()

    def write_bytes(self, name: str, content: bytes) -> None:
        """同目录临时文件落盘后硬链接发布，不覆盖同名产物。"""
        target = self.path(name)
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            with temporary.open("rb+") as stream:
                os.fsync(stream.fileno())
            os.link(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)

    def remove(self, name: str) -> None:
        self.path(name).unlink(missing_ok=True)

    def free(self) -> int | None:
        try:
            return shutil.disk_usage(self.root).free
        except OSError:
            return None

    def hide(self, name: str, tombstone: str) -> None:
        try:
            os.replace(self.path(name), self.path(tombstone))
        except FileNotFoundError:
            return

    def unhide(self, tombstone: str, name: str) -> None:
        os.replace(self.path(tombstone), self.path(name))

    def discard_hidden(self, tombstone: str) -> None:
        self.path(tombstone).unlink(missing_ok=True)


def backup_location(value: object) -> BackupStore:
    """把应用状态或目录路径统一为备份存取接口。"""
    if isinstance(value, BackupStore):
        return value
    if isinstance(value, (str, Path)):
        return LocalBackupStore(Path(value))
    raise TypeError("备份位置配置无效")


def attach_local_root(store: Any, root: Path) -> None:
    """为远端备份位置记录本地备份根目录，供业务存储回迁时推算默认文件目录。"""
    if isinstance(store, LocalBackupStore):
        return
    store.local_root = root


def state_store(state: Any) -> BackupStore:
    """应用状态优先使用显式配置的 S3 备份位置，否则跟随本地目录设置。"""
    remote = getattr(state, "backup_s3_store", None)
    if remote is not None:
        return cast(BackupStore, remote)
    return LocalBackupStore(Path(state.backup_root))


def location_kind(value: object) -> str:
    """返回备份位置类型，用于界面展示，不暴露路径或桶名。"""
    try:
        return str(backup_location(value).kind)
    except TypeError:
        return "local"


def build_backup_location(local_root: Path) -> BackupStore:
    """读取部署配置：配置了备份桶则使用独立 S3 位置，否则保持本地目录。"""
    from app.services.s3_storage import BackupS3Settings, S3BackupStore

    settings = BackupS3Settings()
    if not settings.enabled():
        return LocalBackupStore(local_root)
    return S3BackupStore(settings)


def materialize(value: object, name: str, directory: Path | None = None) -> tuple[Path, Path | None]:
    """把备份包落到本地临时文件供 ZIP 校验使用；本地存储直接返回原路径。

    返回 ``(可读路径, 临时副本或 None)``，调用方用 ``cleanup_materialized`` 清理。
    """
    store = backup_location(value)
    if isinstance(store, LocalBackupStore):
        target = store.path(name)
        if target.is_symlink() or not target.is_file():
            raise FileNotFoundError("备份文件不可用")
        return target, None
    content = store.read_bytes(name)
    folder = directory or Path(tempfile.mkdtemp(prefix="anydoor-backup-"))
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / name
    target.write_bytes(content)
    return target, target


def cleanup_materialized(temp: Path | None) -> None:
    """删除仅由 S3 物化产生的临时副本，不触碰本地原文件。"""
    if temp is None:
        return
    try:
        temp.unlink(missing_ok=True)
        if temp.parent.name.startswith("anydoor-backup-"):
            temp.parent.rmdir()
    except OSError:
        return
