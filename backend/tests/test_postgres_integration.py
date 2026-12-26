"""PostgreSQL 实库与跨库恢复自动化测试。

真实数据库用例默认跳过；设置 ``ANYDOOR_TEST_POSTGRES_URL`` 为
``postgresql+asyncpg://...`` 并指向允许创建临时 schema 的测试库后运行。
测试自行创建和删除唯一 schema，不依赖或清理目标库的既有表。
"""

from __future__ import annotations

import asyncio
import io
import os
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self
from uuid import uuid4

import pytest
from PIL import Image
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

BACKEND = Path(__file__).resolve().parents[1]
ALEMBIC_INI = BACKEND / "alembic.ini"
POSTGRES_URL_ENV = "ANYDOOR_TEST_POSTGRES_URL"


def headers(key: str | None = None) -> dict[str, str]:
    return {"Idempotency-Key": key or str(uuid4())}


def png(color: tuple[int, int, int]) -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (72, 72), color).save(output, format="PNG")
    return output.getvalue()


async def idle_task_monitor(*args: object, **kwargs: object) -> None:
    stopping = kwargs.get("stopping")
    if stopping is not None:
        await stopping.wait()


async def _execute_sql(engine: Any, statement: str) -> None:
    async with engine.begin() as connection:
        await connection.execute(text(statement))


def _prepare_environment(
    monkeypatch: pytest.MonkeyPatch, database_url: str, root: Path
) -> tuple[Path, Path, Path]:
    files = root / "files"
    backups = root / "backups"
    logs = root / "logs"
    for directory in (files, backups, logs):
        directory.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ANYDOOR_DATABASE_URL", database_url)
    monkeypatch.setenv("ANYDOOR_STORAGE", "local")
    monkeypatch.setenv("ANYDOOR_STORAGE_ROOT", str(files))
    monkeypatch.setenv("ANYDOOR_BACKUP_ROOT", str(backups))
    monkeypatch.setenv("ANYDOOR_LOG_ROOT", str(logs))
    monkeypatch.setenv("ANYDOOR_METADATA_HOSTS", "")
    for prefix in ("ANYDOOR_S3_", "ANYDOOR_BACKUP_S3_"):
        for name in list(os.environ):
            if name.startswith(prefix):
                monkeypatch.delenv(name, raising=False)
    return files, backups, logs


@contextmanager
def sqlite_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Any]:
    from alembic import command
    from alembic.config import Config
    from fastapi.testclient import TestClient

    url = "sqlite+aiosqlite:///" + (tmp_path / "source.db").as_posix()
    _prepare_environment(monkeypatch, url, tmp_path)
    from app import main
    from app.core import database

    engine = create_async_engine(url)
    event.listen(engine.sync_engine, "connect", database.enable_foreign_keys)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(main, "engine", engine)
    monkeypatch.setitem(database.sessions.kw, "bind", engine)
    command.upgrade(Config(str(ALEMBIC_INI)), "head")
    monkeypatch.setattr(main, "monitor_tasks", idle_task_monitor)
    with TestClient(main.app, base_url="http://testserver/api/v1/") as client:
        yield client


@contextmanager
def postgres_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Any]:
    base_url = os.getenv(POSTGRES_URL_ENV, "").strip()
    if not base_url:
        pytest.skip(
            f"未设置 {POSTGRES_URL_ENV}，跳过 PostgreSQL 实库与跨库恢复集成测试"
        )
    if not base_url.startswith("postgresql+asyncpg://"):
        raise AssertionError(f"{POSTGRES_URL_ENV} 必须使用 postgresql+asyncpg://")
    schema = f"anydoor_pytest_{uuid4().hex[:12]}"
    admin_engine = create_async_engine(base_url, poolclass=NullPool)
    created = False
    try:
        asyncio.run(_execute_sql(admin_engine, f'CREATE SCHEMA "{schema}"'))
        created = True
        app_engine = create_async_engine(
            base_url,
            connect_args={"server_settings": {"search_path": schema}},
            poolclass=NullPool,
        )
        _prepare_environment(monkeypatch, base_url, tmp_path)
        from alembic import command
        from alembic.config import Config
        from fastapi.testclient import TestClient

        from app import main
        from app.core import database

        monkeypatch.setattr(database, "engine", app_engine)
        monkeypatch.setattr(main, "engine", app_engine)
        monkeypatch.setitem(database.sessions.kw, "bind", app_engine)
        command.upgrade(Config(str(ALEMBIC_INI)), "head")
        monkeypatch.setattr(main, "monitor_tasks", idle_task_monitor)
        with TestClient(main.app, base_url="http://testserver/api/v1/") as client:
            yield client
    finally:
        if created:
            try:
                asyncio.run(
                    _execute_sql(admin_engine, f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
                )
            finally:
                asyncio.run(admin_engine.dispose())
        else:
            asyncio.run(admin_engine.dispose())


def finish_task(client: Any, task_id: str, real: Any) -> dict[str, Any]:
    terminal = {"succeeded", "failed", "cancelled", "interrupted", "partial"}
    for _ in range(40):
        detail = client.get(f"tasks/{task_id}").json()["data"]
        if detail["status"] in terminal:
            return detail
        client.portal.call(
            real,
            client.app.state.storage,
            client.app.state.backup_location,
        )
        time.sleep(0.02)
    raise AssertionError(f"任务未结束：{task_id}")


def test_postgres_snapshot_uses_repeatable_read_read_only(monkeypatch) -> None:
    """PostgreSQL 逻辑备份快照显式开启 REPEATABLE READ READ ONLY 并核对迁移版本。"""
    from app.repositories import backup as backup_repo

    statements: list[str] = []

    class FakeSession:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        def get_bind(self) -> Any:
            return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        async def execute(self, statement: Any) -> Any:
            sql = str(statement)
            statements.append(sql.strip())
            if "alembic_version" in sql:
                return SimpleNamespace(
                    scalar_one=lambda: backup_repo.CURRENT_BACKUP_REVISION
                )
            return SimpleNamespace()

    @asynccontextmanager
    async def fake_sessions() -> Any:
        yield FakeSession()

    monkeypatch.setattr(backup_repo, "sessions", fake_sessions)

    async def run() -> tuple[str, FakeSession]:
        async with backup_repo.snapshot() as (session, revision):
            return revision, session

    revision, session = asyncio.run(run())
    assert isinstance(session, FakeSession)
    assert revision == backup_repo.CURRENT_BACKUP_REVISION
    assert statements == [
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY",
        "SELECT version_num FROM alembic_version",
    ]


def test_postgres_real_catalog_search_statistics_backup_and_full_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PostgreSQL 实库覆盖迁移、目录、拼音搜索、图标、统计、逻辑备份、全量恢复与日志。"""
    from app.services import task_worker

    real = task_worker.process_one
    with postgres_client(tmp_path / "pg-core", monkeypatch) as client:
        async def database_probe() -> tuple[str, str]:
            from app.core.database import engine as current_engine

            async with current_engine.connect() as connection:
                version = (
                    await connection.execute(text("SELECT version_num FROM alembic_version"))
                ).scalar_one()
            return current_engine.dialect.name, str(version)

        from app.repositories.backup import CURRENT_BACKUP_REVISION

        assert client.portal.call(database_probe) == (
            "postgresql",
            CURRENT_BACKUP_REVISION,
        )
        catalog = client.get("catalog").json()["data"]
        default_category = catalog["categories"][0]["id"]
        created = client.post(
            "websites",
            json={
                "url": "https://pg-core.example.com",
                "name": "测试站点",
                "description": "PostgreSQL 实库验证",
                "category_id": default_category,
            },
            headers=headers(),
        )
        assert created.status_code == 201, created.text
        site_id = created.json()["data"]["id"]
        row = next(
            item
            for item in client.get("catalog?page_size=200").json()["data"]["items"]
            if item["id"] == site_id
        )
        assert row["pinyin"] == "ceshizhandian" and row["initials"] == "cszd"
        uploaded = client.put(
            f"websites/{site_id}/icon?version={row['version']}",
            content=png((10, 140, 220)),
            headers={**headers(), "Content-Type": "image/png"},
        )
        assert uploaded.status_code == 200, uploaded.text
        row = next(
            item
            for item in client.get("catalog?page_size=200").json()["data"]["items"]
            if item["id"] == site_id
        )
        icon_id = row["icon"].rsplit("/", 1)[-1]
        icon_bytes = client.get(f"files/{icon_id}").content
        assert icon_bytes[:4] == b"RIFF" and len(icon_bytes) > 0

        for term in ("cszd", "ceshizhandian"):
            searched = client.post(
                "catalog/search",
                json={"terms": [{"field": "name", "value": term}]},
            )
            assert searched.status_code == 200, searched.text
            assert site_id in searched.json()["data"]["ids"]
        visited = client.post(
            f"websites/{site_id}/visit", json={}, headers=headers()
        )
        assert visited.status_code == 200, visited.text
        overview = client.get("statistics/overview").json()["data"]
        assert overview["total"] >= 1
        inactive = client.get("statistics/inactive")
        assert inactive.status_code == 200 and "ids" in inactive.json()["data"]

        backup_request = client.post(
            "tasks/backup", json={"scope": "full"}, headers=headers()
        )
        assert backup_request.status_code == 202, backup_request.text
        backup_id = backup_request.json()["data"]["task_id"]
        backup = finish_task(client, backup_id, real)
        assert backup["status"] == "succeeded", backup
        verification = client.get(f"backups/{backup_id}/verification")
        assert verification.status_code == 200, verification.text
        assert verification.json()["data"]["database_type"] == "postgresql"
        assert verification.json()["data"]["websites"] == 1
        preview = client.get(f"backups/{backup_id}/preview?mode=full")
        assert preview.status_code == 200, preview.text

        renamed = client.put(
            f"websites/{site_id}",
            json={
                "url": row["url"],
                "name": "测试站点已改名",
                "description": row["description"],
                "owner": row["owner"],
                "contact": row["contact"],
                "category_id": row["category_id"],
                "version": row["version"],
            },
            headers=headers(),
        )
        assert renamed.status_code == 200, renamed.text
        preview = client.get(f"backups/{backup_id}/preview?mode=full").json()["data"]
        restore_request = client.post(
            "tasks/restore-full",
            json={
                "source": backup_id,
                "mode": "full",
                "confirm_overwrite": True,
                "token": preview["token"],
                "state": preview["state"],
                "confirmed": True,
            },
            headers=headers(),
        )
        assert restore_request.status_code == 202, restore_request.text
        restored = finish_task(client, restore_request.json()["data"]["task_id"], real)
        assert restored["status"] == "succeeded", restored
        rows = client.get("catalog?page_size=200").json()["data"]["items"]
        restored_row = next(item for item in rows if item["id"] == site_id)
        assert restored_row["name"] == "测试站点"
        restored_icon = client.get(restored_row["icon"].removeprefix("/api/v1/"))
        assert restored_icon.status_code == 200 and restored_icon.content == icon_bytes
        assert len(client.get("logs/operations").json()["data"]["items"]) >= 1
        assert len(client.get("logs/requests?page_size=20").json()["data"]["items"]) >= 1


def test_postgres_cross_database_restore_from_sqlite_s3_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SQLite+模拟 S3 主存储生成的完整包可在 PostgreSQL+本地存储恢复目录与资源。"""
    if not os.getenv(POSTGRES_URL_ENV, "").strip():
        pytest.skip(
            f"未设置 {POSTGRES_URL_ENV}，跳过 PostgreSQL 实库与跨库恢复集成测试"
        )
    from app.services import task_worker
    from app.services.storage_runtime import RuntimeStorage

    real = task_worker.process_one

    class FakeS3:
        kind = "s3"

        def __init__(self) -> None:
            self.objects: dict[str, bytes] = {}

        def put(self, digest: str, content: bytes) -> bool:
            if digest in self.objects:
                return False
            self.objects[digest] = content
            return True

        def read(self, digest: str, size: int) -> bytes:
            content = self.objects[digest]
            assert len(content) == size
            return content

        def discard_new(self, digest: str) -> None:
            self.objects.pop(digest, None)

    source_names: list[str] = []
    source_icons: dict[str, bytes] = {}
    with sqlite_client(tmp_path / "sqlite-source", monkeypatch) as source:
        storage = source.app.state.storage
        assert isinstance(storage, RuntimeStorage)
        storage.swap(FakeS3())
        default_category = source.get("catalog").json()["data"]["categories"][0]["id"]
        for index, color in enumerate(((220, 60, 40), (30, 160, 90))):
            name = f"跨库站点{index + 1}"
            created = source.post(
                "websites",
                json={
                    "url": f"https://cross-db-{index + 1}.example.com",
                    "name": name,
                    "category_id": default_category,
                },
                headers=headers(),
            )
            assert created.status_code == 201, created.text
            site_id = created.json()["data"]["id"]
            row = next(
                item
                for item in source.get("catalog?page_size=200").json()["data"]["items"]
                if item["id"] == site_id
            )
            uploaded = source.put(
                f"websites/{site_id}/icon?version={row['version']}",
                content=png(color),
                headers={**headers(), "Content-Type": "image/png"},
            )
            assert uploaded.status_code == 200, uploaded.text
            row = next(
                item
                for item in source.get("catalog?page_size=200").json()["data"]["items"]
                if item["id"] == site_id
            )
            source_names.append(name)
            source_icons[name] = source.get(
                row["icon"].removeprefix("/api/v1/")
            ).content
            assert source_icons[name]

        backup_request = source.post(
            "tasks/backup", json={"scope": "full"}, headers=headers()
        )
        backup_id = backup_request.json()["data"]["task_id"]
        assert finish_task(source, backup_id, real)["status"] == "succeeded"
        verification = source.get(f"backups/{backup_id}/verification").json()["data"]
        assert verification["database_type"] == "sqlite"
        assert verification["storage_type"] == "s3"
        package = source.get(f"backups/{backup_id}/download").content
        assert package[:2] == b"PK"

    with postgres_client(tmp_path / "postgres-target", monkeypatch) as target:
        uploaded = target.post(
            "backups/upload",
            content=package,
            headers={**headers(), "Content-Type": "application/zip"},
        )
        assert uploaded.status_code == 201, uploaded.text
        upload_id = uploaded.json()["data"]["task_id"]
        assert target.get(f"tasks/{upload_id}").json()["data"]["status"] == "succeeded"
        preview = target.get(f"backups/{upload_id}/preview?mode=full")
        assert preview.status_code == 200, preview.text
        preview_data = preview.json()["data"]
        assert preview_data["current"] == 0
        assert preview_data["saved"] == len(source_names)
        restored = target.post(
            "tasks/restore-full",
            json={
                "source": upload_id,
                "mode": "full",
                "confirm_overwrite": True,
                "token": preview_data["token"],
                "state": preview_data["state"],
                "confirmed": True,
            },
            headers=headers(),
        )
        assert restored.status_code == 202, restored.text
        detail = finish_task(target, restored.json()["data"]["task_id"], real)
        assert detail["status"] == "succeeded", detail
        rows = target.get("catalog?page_size=200").json()["data"]["items"]
        assert sorted(item["name"] for item in rows) == sorted(source_names)
        for row in rows:
            icon = row["icon"]
            assert icon.startswith("/api/v1/files/")
            assert target.get(icon.removeprefix("/api/v1/")).content == source_icons[row["name"]]
        verification = target.get(f"backups/{upload_id}/verification").json()["data"]
        assert verification["database_type"] == "sqlite"
        assert verification["storage_type"] == "s3"
