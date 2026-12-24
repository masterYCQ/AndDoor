"""在升级或数据库故障处理前创建原生数据库备份，不写入公开静态目录。"""

import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from tempfile import mkstemp
from typing import Any

from sqlalchemy.engine import URL

_COPY_CHUNK = 1024 * 1024
_PG_DUMP_TIMEOUT = 3600
_PG_RESTORE_TIMEOUT = 300
_PG_OPTIONS = {
    "host": "PGHOST",
    "port": "PGPORT",
    "sslmode": "PGSSLMODE",
    "sslrootcert": "PGSSLROOTCERT",
    "sslcert": "PGSSLCERT",
    "sslkey": "PGSSLKEY",
}


def _output_target(raw: str) -> Path:
    """输出必须指向不存在的新文件，避免覆盖已有备份或数据库。"""
    if not raw.strip():
        raise SystemExit("请指定原生备份输出文件")
    target = Path(raw).expanduser().resolve()
    if not target.parent.is_dir():
        raise SystemExit("备份输出目录不存在")
    if target.is_symlink() or target.exists():
        raise SystemExit("备份输出文件已存在，未覆盖")
    return target


def _new_temp(target: Path) -> Path:
    """在目标目录创建私有临时文件，由发布步骤一次性提交。"""
    descriptor, name = mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    os.close(descriptor)
    os.chmod(name, 0o600)
    return Path(name)


def _remove_with_sidecars(path: Path) -> None:
    """失败或发布后清理临时文件及 SQLite 可能的伴随文件。"""
    for item in (path, Path(f"{path}-journal"), Path(f"{path}-wal"), Path(f"{path}-shm")):
        try:
            item.unlink(missing_ok=True)
        except OSError:
            pass


def _publish(temp: Path, target: Path) -> None:
    """优先硬链接发布且不覆盖现有目标；不支持时用独占创建复制。"""
    try:
        os.link(temp, target)
        return
    except FileExistsError:
        raise SystemExit("备份输出文件已存在，未覆盖") from None
    except OSError:
        pass
    try:
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise SystemExit("备份输出文件已存在，未覆盖") from None
    except OSError:
        raise SystemExit("无法写入备份输出文件") from None
    try:
        output = os.fdopen(descriptor, "wb")
    except OSError:
        os.close(descriptor)
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        raise SystemExit("无法写入备份输出文件") from None
    try:
        with output, temp.open("rb") as source:
            shutil.copyfileobj(source, output, _COPY_CHUNK)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(target, 0o600)
    except OSError:
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        raise SystemExit("写入备份输出文件失败") from None


def _verify_sqlite(database: sqlite3.Connection) -> None:
    """在发布前核对副本结构与外键，损坏备份不得冒充成功。"""
    integrity = database.execute("PRAGMA integrity_check").fetchone()
    if integrity != ("ok",):
        raise SystemExit("原生备份完整性检查未通过")
    if database.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise SystemExit("原生备份外键检查未通过")


def _backup_sqlite(source: Path, target: Path) -> None:
    """使用 SQLite Online Backup API 获取一致快照，包含已提交的 WAL 内容。"""
    if target == source.resolve():
        raise SystemExit("备份输出不能覆盖当前数据库")
    if not source.is_file():
        raise SystemExit("数据库文件不存在，无法创建原生备份")
    temp = _new_temp(target)
    try:
        try:
            origin = sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True, timeout=5)
        except sqlite3.Error:
            raise SystemExit("无法只读打开 SQLite 数据库") from None
        try:
            copy = sqlite3.connect(temp, timeout=5)
            try:
                origin.backup(copy, pages=256, sleep=0.05)
                _verify_sqlite(copy)
            finally:
                copy.close()
        except sqlite3.Error:
            raise SystemExit("SQLite 原生备份失败，原始数据库未修改") from None
        finally:
            origin.close()
        _publish(temp, target)
    finally:
        _remove_with_sidecars(temp)


def _postgres_environment(url: URL) -> dict[str, str]:
    """只通过环境变量传递连接信息，避免密码出现在命令行参数或错误输出。"""
    env = os.environ.copy()
    mapping: dict[str, Any] = {
        "PGHOST": url.host,
        "PGPORT": url.port,
        "PGDATABASE": url.database,
        "PGUSER": url.username,
        "PGPASSWORD": url.password,
    }
    for name, value in mapping.items():
        if value is not None:
            env[name] = str(value)
    for key, name in _PG_OPTIONS.items():
        value = url.query.get(key)
        if isinstance(value, tuple):
            value = value[-1] if value else None
        if value:
            env[name] = str(value)
    return env


def _backup_postgres(url: URL, target: Path) -> None:
    """调用 pg_dump 生成自定义格式原生备份，并尽可能用 pg_restore 回读目录。"""
    binary = shutil.which("pg_dump")
    if binary is None:
        raise SystemExit("当前环境缺少 pg_dump，无法创建 PostgreSQL 原生备份")
    temp = _new_temp(target)
    env = _postgres_environment(url)
    try:
        temp.unlink(missing_ok=True)
        try:
            subprocess.run(
                [binary, "--format=custom", "--no-password", "--file", str(temp)],
                check=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                timeout=_PG_DUMP_TIMEOUT,
            )
        except FileNotFoundError:
            raise SystemExit("当前环境缺少 pg_dump，无法创建 PostgreSQL 原生备份") from None
        except subprocess.TimeoutExpired:
            raise SystemExit("PostgreSQL 原生备份超时，请检查数据库状态或数据量") from None
        except (OSError, subprocess.CalledProcessError):
            raise SystemExit("PostgreSQL 原生备份失败，请检查连接与权限") from None
        if not temp.is_file() or temp.stat().st_size == 0:
            raise SystemExit("PostgreSQL 原生备份未生成有效文件")
        os.chmod(temp, 0o600)
        restore = shutil.which("pg_restore")
        if restore is not None:
            try:
                subprocess.run(
                    [restore, "--list", str(temp)],
                    check=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=env,
                    timeout=_PG_RESTORE_TIMEOUT,
                )
            except subprocess.TimeoutExpired:
                raise SystemExit("PostgreSQL 原生备份回读校验超时") from None
            except (OSError, subprocess.CalledProcessError):
                raise SystemExit("PostgreSQL 原生备份回读校验失败") from None
        _publish(temp, target)
    finally:
        _remove_with_sidecars(temp)


def backup_database(url: URL, sqlite_path: Path | None, raw_target: str) -> Path:
    """按当前数据库类型创建原生备份，返回已发布的目标路径。"""
    target = _output_target(raw_target)
    backend = url.get_backend_name()
    if backend == "sqlite":
        if sqlite_path is None:
            raise SystemExit("SQLite 原生备份缺少有效的绝对数据库路径")
        if target == sqlite_path.resolve():
            raise SystemExit("备份输出不能覆盖当前数据库")
        _backup_sqlite(sqlite_path, target)
    elif backend == "postgresql":
        _backup_postgres(url, target)
    else:
        raise SystemExit("此数据库类型不支持原生备份")
    sys.stdout.write('{"native_backup":"created"}\n')
    return target
