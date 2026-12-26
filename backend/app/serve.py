"""部署入口。仅显式初始化全新 SQLite，正常启动只核对迁移版本。"""

import argparse
import asyncio
import json
import logging
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any

import uvicorn
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from alembic.util.exc import CommandError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from uvicorn.config import LOGGING_CONFIG

from app.core.database import engine
from app.core.deployment import Deployment
from app.core.migration_check import report as migration_report
from app.core.native_backup import backup_database

ROOT = Path(__file__).resolve().parents[1]


class FrameworkLogFilter(logging.Filter):
    """过滤框架输出中可能包含异常正文和启动配置的内容。"""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name.startswith("uvicorn") and (
            record.levelno >= logging.ERROR or record.exc_info
        ):
            exception_type = record.exc_info[0] if record.exc_info else None
            record.msg = "framework_error=%s"
            record.args = (exception_type.__name__ if exception_type else "ServerError",)
            record.exc_info = None
            record.exc_text = None
            record.stack_info = None
        return True


def server_log_config() -> dict[str, Any]:
    """保留框架启动状态，给默认控制台处理器加脱敏过滤。"""
    config = deepcopy(LOGGING_CONFIG)
    config["filters"] = {"framework_privacy": {"()": FrameworkLogFilter}}
    config["handlers"]["default"]["filters"] = ["framework_privacy"]
    return config


def sqlite_file() -> Path | None:
    """部署时拒绝依赖工作目录或内存的 SQLite 配置。"""
    if engine.dialect.name != "sqlite":
        return None
    path = Path(engine.url.database or "")
    if not path.is_absolute() or engine.url.query:
        raise SystemExit("部署入口要求 SQLite 使用无查询参数的绝对文件路径")
    return path


def prepare_local_root(path: Path | None) -> None:
    """首次部署未显式配置本地存储目录时，为默认位置创建可写的 files 目录。"""
    from pydantic import ValidationError

    from app.services.files import StorageSettings

    try:
        configured = StorageSettings().anydoor_storage_root
    except ValidationError:
        # 显式配置的目录无效时留给启动阶段统一报告，不擅自改写到默认位置。
        return
    if configured is not None:
        return
    root = (ROOT / "data" / "files") if path is None else path.parent / "files"
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise SystemExit("本地文件目录不可用，请检查数据目录权限或配置 ANYDOOR_STORAGE_ROOT") from None


async def check_revision(expected: str | None) -> None:
    """旧库、缺表或迁移中断均停止启动，不进入清理与任务循环。"""
    try:
        async with engine.connect() as connection:
            versions = (
                await connection.scalars(text("SELECT version_num FROM alembic_version"))
            ).all()
            if not expected or list(versions) != [expected]:
                raise SystemExit("数据库版本不匹配，请先检查迁移记录并创建保护性备份")
    except SQLAlchemyError:
        raise SystemExit("无法核对数据库版本，请检查连接和初始化状态") from None
    finally:
        await engine.dispose()


def main() -> None:
    """单进程启动，显式配置可信代理才启用转发头，关闭访问日志。"""
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--init", action="store_true", help="仅初始化全新 SQLite 后退出")
    mode.add_argument("--check", action="store_true", help="只读检查数据库和待执行迁移")
    mode.add_argument("--backup-native", metavar="PATH", help="创建原生数据库备份后退出")
    args = parser.parse_args()
    config = Config(str(ROOT / "alembic.ini"))
    path = sqlite_file()
    if args.init:
        if path is None:
            raise SystemExit("此入口仅初始化全新 SQLite 文件")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb"):
                pass
        except OSError:
            raise SystemExit("数据库已存在或目录不可写，未执行初始化") from None
        try:
            command.upgrade(config, "head")
        except (CommandError, SQLAlchemyError, OSError, RuntimeError, ValueError, ImportError):
            # 保留现场，禁止下一次启动重放部分迁移或输出数据库连接信息。
            raise SystemExit("初始化中断，请检查新库，禁止自动重试") from None
        prepare_local_root(path)
        return
    if path is not None and not path.is_file():
        raise SystemExit("数据库文件不存在，请核对挂载或显式执行 --init")
    if args.backup_native is not None:
        backup_database(engine.url, path, args.backup_native)
        return
    scripts = ScriptDirectory.from_config(config)
    if args.check:
        report = asyncio.run(migration_report(scripts, path))
        sys.stdout.write(json.dumps(report) + "\n")
        return
    if not (ROOT.parent / "frontend/dist/index.html").is_file():
        raise SystemExit("缺少前端构建产物")
    asyncio.run(check_revision(scripts.get_current_head()))
    prepare_local_root(path)
    settings = Deployment()
    uvicorn.run(
        "app.main:app",
        host=str(settings.bind),
        port=settings.port,
        workers=1,
        access_log=False,
        log_config=server_log_config(),
        proxy_headers=bool(settings.trusted_proxies),
        forwarded_allow_ips=settings.trusted_proxies,
    )


if __name__ == "__main__":
    main()
