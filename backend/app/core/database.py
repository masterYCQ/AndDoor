from pathlib import Path
from typing import Any

from pydantic_settings import BaseSettings
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.query_timing import after_cursor_execute, before_cursor_execute


class Settings(BaseSettings):
    """数据库连接由部署环境提供。"""

    anydoor_database_url: str = (
        "sqlite+aiosqlite:///" + (Path(__file__).resolve().parents[2] / "catalog.db").as_posix()
    )


engine = create_async_engine(Settings().anydoor_database_url, hide_parameters=True)
sessions = async_sessionmaker(engine, expire_on_commit=False)
event.listen(engine.sync_engine, "before_cursor_execute", before_cursor_execute)
event.listen(engine.sync_engine, "after_cursor_execute", after_cursor_execute)

if engine.dialect.name == "sqlite":

    @event.listens_for(engine.sync_engine, "connect")
    def enable_foreign_keys(connection: Any, record: Any) -> None:
        cursor = connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()
