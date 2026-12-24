"""部署迁移只读预检，避免启动 Web 服务或执行迁移。"""

import sqlite3
from pathlib import Path
from typing import Any

from alembic.script import ScriptDirectory
from alembic.util.exc import CommandError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.core.database import engine


def _sqlite_state(path: Path) -> str:
    # SQLite 读取一致性快照时保留既有 WAL 的可见性。
    connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=5)
    try:
        connection.execute("BEGIN")
        if connection.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
            raise SystemExit("SQLite 完整性检查未通过，请先检查数据库")
        if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise SystemExit("SQLite 存在无效外键引用，请先检查数据库")
        versions = connection.execute("SELECT version_num FROM alembic_version LIMIT 2").fetchall()
        return _single_revision([value for (value,) in versions])
    finally:
        connection.close()


def _single_revision(versions: list[str]) -> str:
    if len(versions) != 1:
        raise SystemExit("数据库必须有唯一的迁移版本")
    return versions[0]


async def _postgres_state() -> str:
    try:
        async with engine.begin() as connection:
            await connection.execute(text("SET TRANSACTION READ ONLY"))
            versions = (
                await connection.scalars(text("SELECT version_num FROM alembic_version LIMIT 2"))
            ).all()
            return _single_revision(list(versions))
    finally:
        await engine.dispose()


async def report(scripts: ScriptDirectory, path: Path | None) -> dict[str, Any]:
    """确认当前版本可沿本构建的迁移链升级，并返回不含连接配置的报告。"""
    try:
        if path is not None:
            current = _sqlite_state(path)
        elif engine.dialect.name == "postgresql":
            current = await _postgres_state()
        else:
            raise SystemExit("此数据库类型不支持部署预检")
    except (SQLAlchemyError, sqlite3.Error, OSError):
        raise SystemExit("无法只读核对数据库，请检查连接、文件和迁移状态") from None

    try:
        target = scripts.get_current_head()
        installed = scripts.get_revision(current)
        if target is None or installed is None or installed.revision != current:
            raise SystemExit("数据库版本不属于当前构建的迁移链")
        pending = [step.revision for step in scripts.iterate_revisions(target, current)]
    except CommandError:
        raise SystemExit("数据库版本不属于当前构建的迁移链") from None
    return {
        "database_type": engine.dialect.name,
        "current_revision": installed.revision,
        "target_revision": target,
        "pending_revisions": list(reversed(pending)),
        "sqlite_integrity_checked": path is not None,
    }
