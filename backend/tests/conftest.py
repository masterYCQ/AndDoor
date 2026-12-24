from pathlib import Path

import pytest


@pytest.fixture
def client(tmp_path: Path, monkeypatch):
    """每个集成测试使用独立数据库，避免应用单例复用前一测试的连接。"""
    from alembic import command
    from alembic.config import Config
    from fastapi.testclient import TestClient
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import create_async_engine

    url = "sqlite+aiosqlite:///" + (tmp_path / "test.db").as_posix()
    monkeypatch.setenv("ANYDOOR_DATABASE_URL", url)
    from app import main
    from app.core import database
    from app.core.query_timing import after_cursor_execute, before_cursor_execute

    engine = create_async_engine(url)
    event.listen(engine.sync_engine, "connect", database.enable_foreign_keys)
    # 与生产入口一致：为每个隔离引擎挂载慢查询计时监听，避免测试遗漏 ContextVar 链路。
    event.listen(engine.sync_engine, "before_cursor_execute", before_cursor_execute)
    event.listen(engine.sync_engine, "after_cursor_execute", after_cursor_execute)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(main, "engine", engine)
    monkeypatch.setitem(database.sessions.kw, "bind", engine)
    command.upgrade(Config("alembic.ini"), "head")

    async def idle_task_monitor(*args: object, **kwargs: object) -> None:
        """通用集成测试不启动自动领取任务的后台循环，由用例显式调用真实执行器。"""
        stopping = kwargs.get("stopping")
        if stopping is None:
            return
        await stopping.wait()

    # 必须在 TestClient 进入 lifespan 前替换，避免已启动的后台 worker 抢先领取测试任务。
    monkeypatch.setattr(main, "monitor_tasks", idle_task_monitor)
    with TestClient(main.app, base_url="http://testserver/api/v1/") as http:
        yield http
