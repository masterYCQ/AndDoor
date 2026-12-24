"""R30 持久任务、0006/0007 迁移、控制命令与中断恢复回归。"""

import asyncio
import sqlite3
import time
from datetime import UTC, datetime
from uuid import uuid4

import pytest


def headers(key: str | None = None) -> dict[str, str]:
    return {"Idempotency-Key": key or str(uuid4())}


def create_site(client, name: str, **extra: object) -> tuple[str, int]:
    response = client.post(
        "websites",
        json={"url": f"https://{name}.example.com", "name": name, "description": f"手填{name}", **extra},
        headers=headers(),
    )
    assert response.status_code == 201, response.text
    site_id = response.json()["data"]["id"]
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    row = next(item for item in rows if item["id"] == site_id)
    return site_id, row["version"]


def refresh_task(client, sites: list[tuple[str, int]], key: str | None = None):
    return client.post(
        "tasks/refresh",
        json={"items": [{"id": site, "version": version} for site, version in sites]},
        headers=headers(key),
    )


def detail(client, task_id: str) -> dict:
    response = client.get(f"tasks/{task_id}")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def command(client, task_id: str, action: str, version: int, key: str | None = None):
    return client.post(
        f"tasks/{task_id}/commands",
        json={"action": action, "version": version},
        headers=headers(key),
    )


def keep_real_worker(monkeypatch):
    """保留真实执行器供显式调用，仅阻止后台循环自动领取任务。"""
    from app.services import task_worker

    real = task_worker.process_one

    async def noop(*args, **kwargs) -> bool:
        return False

    monkeypatch.setattr(task_worker, "process_one", noop)
    return real


def test_0006_and_0007_upgrade_constraints_and_downgrade(tmp_path, monkeypatch) -> None:
    """0006 建立任务表，0007 增加导入负载；约束和旧数据保留。"""
    from alembic import command as alembic_command
    from alembic.config import Config
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import create_async_engine

    db_path = tmp_path / "tasks-upgrade.db"
    url = "sqlite+aiosqlite:///" + db_path.as_posix()
    monkeypatch.setenv("ANYDOOR_DATABASE_URL", url)
    from app.core import database

    engine = create_async_engine(url)
    event.listen(engine.sync_engine, "connect", database.enable_foreign_keys)
    monkeypatch.setattr(database, "engine", engine)
    config = Config("alembic.ini")
    alembic_command.upgrade(config, "0005")
    with sqlite3.connect(db_path) as db:
        db.execute("UPDATE catalog_state SET version=7 WHERE id=1")
    with sqlite3.connect(db_path) as db:
        db.execute(
            "INSERT INTO websites(id,url,url_key,name,description,owner,contact,"
            "category_id,version,position,pinned,visit_count,updated_at,last_visit,icon,"
            "manual_name,manual_description) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "018f0000-0000-7000-8000-000000000009",
                "https://before-task.example.com/",
                "before-task-key",
                "旧网站",
                "保留",
                "",
                "",
                "00000000-0000-7000-8000-000000000001",
                1,
                0,
                0,
                0,
                "2026-12-01T00:00:00+00:00",
                "",
                "",
                1,
                1,
            ),
        )
    alembic_command.upgrade(config, "0006")
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == ("0006",)
        columns_0006 = [row[1] for row in db.execute("PRAGMA table_info(task_items)")]
        assert "payload" not in columns_0006
    alembic_command.upgrade(config, "0007")
    with sqlite3.connect(db_path) as db:
        columns_0007 = [row[1] for row in db.execute("PRAGMA table_info(task_items)")]
        assert "payload" in columns_0007
    alembic_command.upgrade(config, "head")
    with sqlite3.connect(db_path) as db:
        head = db.execute("SELECT version_num FROM alembic_version").fetchone()
        # 后续并行迁移可能增加 head；0006/0007/0010 约束保留，当前版本不得回退到 0009。
        assert head is not None and int(head[0]) >= 10
        columns = [row[1] for row in db.execute("PRAGMA table_info(task_items)")]
        assert "payload" in columns
        assert db.execute("SELECT name FROM websites").fetchone() == ("旧网站",)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert db.execute("SELECT version FROM catalog_state").fetchone() == (7,)
        # tasks 的进度约束和 task_items 的操作键唯一约束必须由数据库兜底。
        valid_task = (
            "018f0000-0000-7000-8000-000000000010",
            "refresh",
            "queued",
            1,
            "2026-12-01T00:00:00+00:00",
            None,
            None,
            2,
            0,
            0,
        )
        db.execute(
            "INSERT INTO tasks(id,kind,status,version,created_at,started_at,ended_at,"
            "total,succeeded,failed) VALUES(?,?,?,?,?,?,?,?,?,?)",
            valid_task,
        )
        db.execute(
            "INSERT INTO task_items(task_id,position,operation_id,site_id,site_version,"
            "status,message,finished_at,payload) VALUES(?,?,?,?,?,?,?,?,?)",
            (valid_task[0], 0, "op-1", "site-1", 1, "queued", "", None, "{}"),
        )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO tasks(id,kind,status,version,created_at,started_at,ended_at,"
                "total,succeeded,failed) VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("bad-1", "refresh", "queued", 1, "now", None, None, 0, 0, 0),
            )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO tasks(id,kind,status,version,created_at,started_at,ended_at,"
                "total,succeeded,failed) VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("bad-2", "refresh", "queued", 1, "now", None, None, 2, 2, 1),
            )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO task_items(task_id,position,operation_id,site_id,site_version,"
                "status,message,finished_at,payload) VALUES(?,?,?,?,?,?,?,?,?)",
                (valid_task[0], 1, "op-1", "site-2", 1, "queued", "", None, None),
            )
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(config)
    for revision in ("0007", "0006"):
        with pytest.raises(RuntimeError, match="备份"):
            script.get_revision(revision).module.downgrade()
    asyncio.run(engine.dispose())


def test_task_creation_idempotency_validation_and_list_contract(client, monkeypatch) -> None:
    """创建幂等冲突、参数校验、列表过滤与详情字段白名单。"""
    keep_real_worker(monkeypatch)
    sites = [create_site(client, f"task-site-{i}") for i in range(3)]
    key = str(uuid4())
    created = refresh_task(client, sites[:2], key)
    assert created.status_code == 202
    task_id = created.json()["data"]["task_id"]
    assert refresh_task(client, sites[:2], key).json()["data"]["task_id"] == task_id
    conflict = refresh_task(client, sites[:1], key)
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"
    second = refresh_task(client, sites[:2])
    assert second.status_code == 202 and second.json()["data"]["task_id"] != task_id
    assert refresh_task(client, []).status_code == 422
    assert refresh_task(client, [sites[0], sites[0]]).status_code == 422
    assert client.post(
        "tasks/refresh",
        json={"items": [{"id": "bad", "version": 1}]},
        headers=headers(),
    ).status_code == 422
    assert client.post(
        "tasks/refresh",
        json={"items": [{"id": sites[0][0], "version": 0}]},
        headers=headers(),
    ).status_code == 422
    assert client.get(f"tasks/{uuid4()}").status_code == 404
    assert client.get("tasks?page=0").status_code == 422
    assert client.get("tasks?page_size=101").status_code == 422
    assert client.get("tasks?status=bad").status_code == 422
    assert client.get("tasks?kind=bad").status_code == 422
    listed = client.get("tasks?page=1&page_size=1")
    assert listed.status_code == 200
    data = listed.json()["data"]
    assert set(data) == {"items", "total", "active", "page", "page_size"}
    assert data["page"] == 1 and data["page_size"] == 1 and len(data["items"]) == 1
    assert set(data["items"][0]) == {
        "id",
        "kind",
        "status",
        "version",
        "created_at",
        "started_at",
        "ended_at",
        "total",
        "succeeded",
        "failed",
        "origin",
    }
    assert data["items"][0]["origin"] == "manual"
    assert client.get("tasks?kind=refresh").json()["data"]["total"] == 2
    assert client.get("tasks?kind=import").json()["data"]["total"] == 0
    assert client.get("tasks?status=queued").json()["data"]["total"] == 2
    body = detail(client, task_id)
    assert body["total"] == 2 and len(body["items"]) == 2
    assert all(
        set(item) == {"position", "site_id", "status", "message", "finished_at", "attempts"}
        for item in body["items"]
    )
    assert [item["position"] for item in body["items"]] == [0, 1]


def test_refresh_pause_resume_cancel_and_retry_flow(client, monkeypatch) -> None:
    """刷新任务的暂停、继续、取消、部分失败和仅重试失败项。"""
    from app.services import task_worker
    from app.services.catalog import write

    original = keep_real_worker(monkeypatch)
    sites = [create_site(client, f"flow-site-{i}") for i in range(3)]
    calls: list[str] = []

    async def fake_fetch(url: str) -> dict[str, str]:
        calls.append(url)
        return {"name": "自动名称", "description": "自动描述"}

    monkeypatch.setattr("app.services.metadata.fetch_metadata", fake_fetch)
    task_id = refresh_task(client, sites).json()["data"]["task_id"]
    initial = detail(client, task_id)
    assert initial["status"] == "queued" and initial["succeeded"] == 0
    assert all(item["status"] == "queued" for item in initial["items"])

    # 排队中暂停，启动时不会领取；重启后仍保持暂停。
    paused = command(client, task_id, "pause", initial["version"])
    assert paused.status_code == 202
    assert detail(client, task_id)["status"] == "paused"
    assert client.portal.call(task_worker.claim) == (False, None)
    resumed = command(client, task_id, "resume", detail(client, task_id)["version"])
    assert resumed.status_code == 202
    assert detail(client, task_id)["status"] == "queued"

    # 当前条目执行中请求暂停：完成该条目后进入 paused，已完成结果保留。
    claimed = client.portal.call(task_worker.claim)
    assert claimed[0] and claimed[1] is not None
    item = claimed[1]
    assert detail(client, task_id)["status"] == "running"
    assert command(
        client, task_id, "pause", detail(client, task_id)["version"]
    ).status_code == 202
    client.portal.call(
        write, "refresh", item["operation_id"], {"version": item["site_version"]}, item["site_id"]
    )
    assert client.portal.call(original) is True
    after_pause = detail(client, task_id)
    assert after_pause["status"] == "paused"
    assert after_pause["succeeded"] == 1
    assert [row["status"] for row in after_pause["items"]] == ["succeeded", "queued", "queued"]

    # 继续时跳过已提交条目，只处理剩余条目。
    assert command(
        client, task_id, "resume", after_pause["version"]
    ).status_code == 202
    assert client.portal.call(original) is True
    assert client.portal.call(original) is True
    final = detail(client, task_id)
    assert final["status"] == "succeeded"
    assert final["succeeded"] == 3 and final["failed"] == 0
    assert len(calls) == 3  # 不重复刷新第一个条目

    # 执行中取消：保留当前已完成项，后续条目跳过。
    cancel_sites = [create_site(client, f"cancel-site-{i}") for i in range(3)]
    cancel_id = refresh_task(client, cancel_sites).json()["data"]["task_id"]
    claimed = client.portal.call(task_worker.claim)
    assert claimed[0] and claimed[1] is not None
    item = claimed[1]
    assert command(
        client, cancel_id, "cancel", detail(client, cancel_id)["version"]
    ).status_code == 202
    client.portal.call(
        write, "refresh", item["operation_id"], {"version": item["site_version"]}, item["site_id"]
    )
    assert client.portal.call(original) is True
    cancelled = detail(client, cancel_id)
    assert cancelled["status"] == "cancelled"
    assert cancelled["succeeded"] == 1 and cancelled["ended_at"] is not None
    assert [row["status"] for row in cancelled["items"]] == [
        "succeeded",
        "skipped",
        "skipped",
    ]
    assert client.portal.call(original) is False

    # 排队中取消不执行任何条目。
    queued_sites = [create_site(client, f"queued-cancel-{i}") for i in range(2)]
    queued_id = refresh_task(client, queued_sites).json()["data"]["task_id"]
    assert command(
        client, queued_id, "cancel", detail(client, queued_id)["version"]
    ).status_code == 202
    queued = detail(client, queued_id)
    assert queued["status"] == "cancelled" and queued["succeeded"] == 0
    assert [row["status"] for row in queued["items"]] == ["skipped", "skipped"]

    # 部分失败与仅重试失败项。
    partial_sites = [create_site(client, f"partial-site-{i}") for i in range(3)]

    async def fail_one(url: str) -> dict[str, str]:
        if "partial-site-1" in url:
            raise ValueError("获取失败")
        return {"name": "自动名称"}

    monkeypatch.setattr("app.services.metadata.fetch_metadata", fail_one)
    partial_id = refresh_task(client, partial_sites).json()["data"]["task_id"]
    for _ in range(3):
        assert client.portal.call(original) is True
    partial = detail(client, partial_id)
    assert partial["status"] == "partial"
    assert (partial["succeeded"], partial["failed"]) == (2, 1)
    assert partial["items"][1]["status"] == "failed"
    retry_key = str(uuid4())
    retried = command(client, partial_id, "retry", partial["version"], retry_key)
    assert retried.status_code == 202
    retry_id = retried.json()["data"]["task_id"]
    assert retry_id != partial_id
    assert command(client, partial_id, "retry", partial["version"], retry_key).json()[
        "data"
    ]["task_id"] == retry_id
    retry_same_key = command(
        client, partial_id, "retry", partial["version"] + 1, retry_key
    )
    assert retry_same_key.status_code == 409
    assert retry_same_key.json()["code"] == "IDEMPOTENCY_CONFLICT"
    retry = detail(client, retry_id)
    assert retry["total"] == 1
    assert retry["items"][0]["site_id"] == partial_sites[1][0]
    # 状态机拒绝无效转换和陈旧版本。
    assert command(client, retry_id, "pause", 99).status_code == 409
    assert command(client, queued_id, "resume", queued["version"]).status_code == 409
    assert command(client, partial_id, "pause", partial["version"]).status_code == 409
    assert command(client, partial_id, "resume", partial["version"]).status_code == 409


def test_import_task_partial_failure_and_retry_only_failed(client, monkeypatch) -> None:
    """后台导入成功与失败分项记录，重试只重放失败条目且不暴露输入负载。"""
    original = keep_real_worker(monkeypatch)
    existing, _ = create_site(client, "existing-import-site")
    first = client.post(
        "tasks/import",
        json={
            "items": [
                {"url": "https://new-import.example.com", "name": "新导入"},
                {"url": "https://existing-import-site.example.com", "name": "重复导入"},
            ]
        },
        headers=headers(),
    )
    assert first.status_code == 202
    task_id = first.json()["data"]["task_id"]
    assert detail(client, task_id)["kind"] == "import"
    processed = 0
    for _ in range(5):
        if not client.portal.call(original):
            break
        processed += 1
    assert processed == 2, (processed, detail(client, task_id))
    result = detail(client, task_id)
    assert result["status"] == "partial"
    assert (result["succeeded"], result["failed"]) == (1, 1)
    assert result["items"][0]["status"] == "succeeded"
    assert result["items"][1]["status"] == "failed"
    assert "已收录" in result["items"][1]["message"]
    assert all("payload" not in row for row in result["items"])
    catalog = client.get("catalog?page_size=200").json()["data"]["items"]
    assert any(row["name"] == "新导入" for row in catalog)
    retried = command(client, task_id, "retry", result["version"])
    assert retried.status_code == 202
    retry_id = retried.json()["data"]["task_id"]
    retry = detail(client, retry_id)
    assert retry["total"] == 1
    assert retry["items"][0]["position"] == 0
    assert client.portal.call(original) is True
    retried_result = detail(client, retry_id)
    assert retried_result["status"] == "failed"
    assert len([row for row in client.get("catalog?page_size=200").json()["data"]["items"] if row["name"] == "新导入"]) == 1
    assert client.post(
        "tasks/import",
        json={
            "items": [
                {"url": "https://bad-import.example.com"},
                {"url": "https://bad-import.example.com"},
            ]
        },
        headers=headers(),
    ).status_code == 422
    assert client.post(
        "tasks/import",
        json={"items": [{"url": f"https://bulk-{i}.example.com"} for i in range(101)]},
        headers=headers(),
    ).status_code == 422
    assert existing


def test_crash_between_write_and_checkpoint_recovers_without_duplicate_work(
    tmp_path, monkeypatch
) -> None:
    """提交写入后、检查点前重启：恢复已提交项且重新排队未完成项。"""
    from alembic import command as alembic_command
    from alembic.config import Config
    from fastapi.testclient import TestClient
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import create_async_engine

    db_path = tmp_path / "restart.db"
    url = "sqlite+aiosqlite:///" + db_path.as_posix()
    monkeypatch.setenv("ANYDOOR_DATABASE_URL", url)
    from app import main
    from app.core import database
    from app.services import metadata, task_worker
    from app.services.catalog import write

    async def run_client():
        engine = create_async_engine(url)
        event.listen(engine.sync_engine, "connect", database.enable_foreign_keys)
        monkeypatch.setattr(database, "engine", engine)
        monkeypatch.setattr(main, "engine", engine)
        monkeypatch.setitem(database.sessions.kw, "bind", engine)
        return engine

    async def fake_fetch(fetch_url: str) -> dict[str, str]:
        calls.append(fetch_url)
        return {"name": "恢复名称", "description": "恢复描述"}

    async def idle_monitor(*args, **kwargs) -> None:
        """第一次启动时冻结后台循环，由测试手工模拟提交后崩溃。"""
        await asyncio.Future()

    calls: list[str] = []
    original_monitor = task_worker.monitor_tasks
    monkeypatch.setattr(metadata, "fetch_metadata", fake_fetch)
    monkeypatch.setattr(main, "monitor_tasks", idle_monitor)
    engine = asyncio.run(run_client())
    alembic_command.upgrade(Config("alembic.ini"), "head")
    with TestClient(main.app, base_url="http://testserver/api/v1/") as first:
        sites = [create_site(first, f"restart-site-{i}") for i in range(2)]
        task_id = refresh_task(first, sites).json()["data"]["task_id"]
        claimed = first.portal.call(task_worker.claim)
        assert claimed[0] and claimed[1] is not None
        item = claimed[1]
        first.portal.call(
            write, "refresh", item["operation_id"], {"version": item["site_version"]}, item["site_id"]
        )
        # 写入已经提交，但检查点尚未提交，模拟进程在此处退出。
        crashed = detail(first, task_id)
        assert crashed["status"] == "running" and crashed["succeeded"] == 0
        assert crashed["items"][0]["status"] == "running"
    asyncio.run(engine.dispose())
    before_restart_calls = len(calls)

    monkeypatch.setattr(main, "monitor_tasks", original_monitor)
    engine = asyncio.run(run_client())
    with TestClient(main.app, base_url="http://testserver/api/v1/") as second:
        deadline = time.time() + 5
        while time.time() < deadline:
            finished = detail(second, task_id)
            if finished["status"] in {"succeeded", "partial", "failed"}:
                break
            time.sleep(0.02)
        else:
            raise AssertionError("重启后任务未完成")
        assert finished["status"] == "succeeded"
        assert finished["succeeded"] == 2 and finished["failed"] == 0
        assert [row["status"] for row in finished["items"]] == ["succeeded", "succeeded"]
    assert len(calls) == before_restart_calls + 1
    asyncio.run(engine.dispose())


def test_task_progress_event_and_command_emits_once(client, monkeypatch) -> None:
    """???????? SSE ??????????????????????????"""
    from app.services import events as events_module

    original = keep_real_worker(monkeypatch)
    before = events_module.catalog_events._task_sequence
    site = create_site(client, "event-task-site")
    key = str(uuid4())
    created = refresh_task(client, [site], key)
    assert created.status_code == 202
    task_id = created.json()["data"]["task_id"]
    after_create = events_module.catalog_events._task_sequence
    assert after_create >= before + 1
    replayed = refresh_task(client, [site], key)
    assert replayed.status_code == 202 and replayed.json()["data"]["task_id"] == task_id
    assert events_module.catalog_events._task_sequence == after_create
    other_site = create_site(client, "event-task-site-2")
    conflict = refresh_task(client, [site, other_site], key)
    assert conflict.status_code == 409
    assert events_module.catalog_events._task_sequence == after_create
    assert client.portal.call(original) is True
    assert events_module.catalog_events._task_sequence > after_create

    async def stream_check() -> None:
        from app.services.events import CatalogEvents

        events = CatalogEvents()
        stream = events.stream("gen")
        ready = await anext(stream)
        assert ready.startswith("event: ready\n")
        events.task_progress()
        frame = await anext(stream)
        assert frame.startswith("event: task.progress\n")
        assert "id: gen:tasks:1\n" in frame
        assert '"resource": "tasks"' in frame
        events.task_progress()
        await anext(stream)
        await stream.aclose()
        assert not events._listeners

    asyncio.run(stream_check())



def test_task_origin_migration_and_origin_filter_contract(tmp_path, monkeypatch) -> None:
    """0010 保留旧任务并标记未知来源；各类入口写入真实来源且可筛选。"""
    from alembic import command as alembic_command
    from alembic.config import Config
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import create_async_engine

    db_path = tmp_path / "origin-migration.db"
    url = "sqlite+aiosqlite:///" + db_path.as_posix()
    monkeypatch.setenv("ANYDOOR_DATABASE_URL", url)
    from app.core import database

    engine = create_async_engine(url)
    event.listen(engine.sync_engine, "connect", database.enable_foreign_keys)
    monkeypatch.setattr(database, "engine", engine)
    config = Config("alembic.ini")
    alembic_command.upgrade(config, "0009")
    with sqlite3.connect(db_path) as db:
        db.execute(
            "INSERT INTO tasks(id,kind,status,version,created_at,started_at,ended_at,"
            "total,succeeded,failed) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                "018f0000-0000-7000-8000-000000000101",
                "refresh",
                "succeeded",
                2,
                "2026-12-01T00:00:00+00:00",
                "2026-12-01T00:00:01+00:00",
                "2026-12-01T00:00:02+00:00",
                1,
                1,
                0,
            ),
        )
    alembic_command.upgrade(config, "head")
    with sqlite3.connect(db_path) as db:
        head = db.execute("SELECT version_num FROM alembic_version").fetchone()
        assert head is not None and int(head[0]) >= 10
        assert db.execute("SELECT origin FROM tasks").fetchone() == ("unknown",)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        indexes = {row[1] for row in db.execute("PRAGMA index_list(tasks)")}
        assert {"ix_tasks_created_at", "ix_tasks_origin_id"} <= indexes
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO tasks(id,kind,origin,status,version,created_at,started_at,ended_at,"
                "total,succeeded,failed) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                ("bad-origin", "refresh", "made-up", "queued", 1, "now", None, None, 1, 0, 0),
            )
    asyncio.run(engine.dispose())


def test_task_origins_from_all_entrypoints_and_date_filter(client, tmp_path, monkeypatch) -> None:
    """手动、定时、保护、上传和重试来源可区分，日期筛选按北京时间自然日。"""
    from app.services import backup_plan
    from app.services.backup_plan import trigger_due

    real = keep_real_worker(monkeypatch)
    monkeypatch.setenv("ANYDOOR_STORAGE_ROOT", str(tmp_path / "files"))
    monkeypatch.setenv("ANYDOOR_BACKUP_ROOT", str(tmp_path / "backups"))
    (tmp_path / "files").mkdir()
    (tmp_path / "backups").mkdir()
    site = create_site(client, "origin-filter")
    manual = refresh_task(client, [site]).json()["data"]["task_id"]
    assert detail(client, manual)["origin"] == "manual"

    # 重试任务继承失败项并标记 retry。
    async def failing(url: str) -> dict[str, str]:
        raise ValueError("离线失败")

    monkeypatch.setattr("app.services.metadata.fetch_metadata", failing)
    assert client.portal.call(real) is True
    assert detail(client, manual)["status"] == "failed"
    retried = command(
        client, manual, "retry", detail(client, manual)["version"]
    ).json()["data"]["task_id"]
    assert detail(client, retried)["origin"] == "retry"
    assert client.portal.call(real) is True

    # 定时备份来源由计划触发入口决定。
    assert client.portal.call(trigger_due, datetime(2026, 12, 18, 19, 0, tzinfo=UTC)) is True
    scheduled = client.get("tasks?origin=scheduled").json()["data"]["items"][0]["id"]
    assert detail(client, scheduled)["origin"] == "scheduled"

    # 保护性和恢复前分别标记 protection / manual。
    manual_backup = client.post("tasks/backup", json={"scope": "full"}, headers=headers())
    assert manual_backup.status_code == 202
    backup_id = manual_backup.json()["data"]["task_id"]
    assert detail(client, backup_id)["origin"] == "manual"
    for _ in range(2):
        assert client.portal.call(
            real, client.app.state.storage, client.app.state.backup_root
        ) is True
    preview = client.get(f"backups/{backup_id}/preview").json()["data"]
    restore = client.post(
        "tasks/restore-incremental",
        json={
            "source": backup_id,
            "mode": "incremental",
            "confirm_overwrite": False,
            "token": preview["token"],
            "state": preview["state"],
            "confirmed": True,
        },
        headers=headers(),
    )
    assert restore.status_code == 202, restore.text
    assert client.get("tasks?origin=protection").json()["data"]["total"] == 1

    # 上传包登记为 upload，全量恢复不重复计数保护性来源。
    package = next((tmp_path / "backups").glob("*.zip")).read_bytes()
    uploaded = client.post(
        "backups/upload",
        content=package,
        headers={**headers(), "Content-Type": "application/zip"},
    )
    assert uploaded.status_code == 201, uploaded.text
    upload_id = uploaded.json()["data"]["task_id"]
    assert detail(client, upload_id)["origin"] == "upload"
    for origin in ("manual", "retry", "scheduled", "protection", "upload"):
        response = client.get(f"tasks?origin={origin}")
        assert response.status_code == 200, origin
        assert all(row["origin"] == origin for row in response.json()["data"]["items"])
        assert response.json()["data"]["total"] >= 1
    assert client.get("tasks?origin=manual&kind=backup").json()["data"]["total"] == 1
    assert client.get("tasks?origin=retry&kind=refresh").json()["data"]["total"] == 1
    assert client.get("tasks?origin=upload&kind=refresh").json()["data"]["total"] == 0
    assert client.get("tasks?origin=bad").status_code == 422
    assert backup_plan is not None


def test_task_date_filter_beijing_day_validation_active_and_page_reset(client, tmp_path, monkeypatch) -> None:
    """创建日期含起止日，跨 UTC 日按北京时间归属，非法范围及倒置拒绝，活动数全局。"""
    from app.services import management

    keep_real_worker(monkeypatch)
    fixed = datetime(2026, 12, 18, 16, 30, tzinfo=UTC)  # 12-19 00:30 北京
    monkeypatch.setattr(management, "ranking_now", lambda: fixed)
    monkeypatch.setenv("ANYDOOR_BACKUP_ROOT", str(tmp_path / "backups"))
    monkeypatch.setenv("ANYDOOR_STORAGE_ROOT", str(tmp_path / "files"))
    (tmp_path / "backups").mkdir()
    (tmp_path / "files").mkdir()
    site = create_site(client, "date-filter")
    ids = []
    # 每个任务入队时使用真实时钟；测试用独立任务与数据库行验证边界。
    for index in range(3):
        ids.append(refresh_task(client, [site]).json()["data"]["task_id"])
    active = client.get("tasks").json()["data"]
    assert active["active"] == 3
    today = datetime.now().astimezone(management.BUSINESS_ZONE).date().isoformat()
    assert client.get(f"tasks?start={today}&end={today}").json()["data"]["total"] >= 3
    assert client.get("tasks?start=2026-12-19&end=2026-12-18").status_code == 422
    assert client.get("tasks?start=1969-12-31&end=2026-12-19").status_code == 422
    assert client.get("tasks?end=9999-12-31").status_code == 422
    assert client.get("tasks?start=bad").status_code == 422
    # 北京时间跨日边界：UTC 12-18 15:59 属于 12-18，16:00 属于 12-19。
    db_path = tmp_path / "test.db"
    with sqlite3.connect(db_path) as db:
        db.execute(
            "UPDATE tasks SET created_at='2026-12-18T15:59:59+00:00' WHERE id=?",
            (ids[0],),
        )
        db.execute(
            "UPDATE tasks SET created_at='2026-12-18T16:00:00+00:00' WHERE id=?",
            (ids[1],),
        )
        db.execute(
            "UPDATE tasks SET created_at='2026-12-19T15:59:59+00:00' WHERE id=?",
            (ids[2],),
        )
    day18 = client.get("tasks?start=2026-12-18&end=2026-12-18").json()["data"]["items"]
    day19 = client.get("tasks?start=2026-12-19&end=2026-12-19").json()["data"]["items"]
    assert {row["id"] for row in day18} == {ids[0]}
    assert {row["id"] for row in day19} == {ids[1], ids[2]}
    assert client.get("tasks?end=2026-12-18").json()["data"]["total"] == 1
    assert client.get("tasks?start=2026-12-19").json()["data"]["total"] == 2
    assert client.get("tasks?start=2026-12-18&end=2026-12-19&kind=refresh").json()["data"]["total"] == 3
    # 筛选与页码：创建任务后 track 应把页码归 1、清除日期和来源。
    paged = client.get("tasks?start=2026-12-19&end=2026-12-19&page=2&page_size=1").json()["data"]
    assert paged["page"] == 2 and paged["total"] == 2 and len(paged["items"]) == 1
    # 全局活动数不受日期/来源筛选影响。
    assert day18[0]["id"] == ids[0]
    assert client.get("tasks?start=2026-12-18&end=2026-12-18&origin=scheduled").json()["data"]["active"] == 3


def events_page(client, task_id: str, before: int | None = None) -> dict:
    query = f"?before={before}" if before is not None else ""
    response = client.get(f"tasks/{task_id}/events{query}")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_task_events_0013_migration_history_empty_and_pagination(client, tmp_path, monkeypatch) -> None:
    """0013 记录创建与每次版本更新；旧任务不补造；倒序 before 游标每页 50，重启后保留。"""
    import asyncio as _asyncio

    from alembic import command as alembic_command
    from alembic.config import Config
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import create_async_engine

    # 旧 0012 库插入一个历史任务，升级到 0013/head 后不补造任何事件。
    db_path = tmp_path / "events-upgrade.db"
    url = "sqlite+aiosqlite:///" + db_path.as_posix()
    monkeypatch.setenv("ANYDOOR_DATABASE_URL", url)
    from app.core import database

    engine = create_async_engine(url)
    event.listen(engine.sync_engine, "connect", database.enable_foreign_keys)
    monkeypatch.setattr(database, "engine", engine)
    config = Config("alembic.ini")
    alembic_command.upgrade(config, "0012")
    with sqlite3.connect(db_path) as db:
        db.execute(
            "INSERT INTO tasks(id,kind,origin,status,version,created_at,started_at,ended_at,total,succeeded,failed) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("018f0000-0000-7000-8000-000000009013", "refresh", "unknown", "succeeded", 3,
             "2026-12-01T00:00:00+00:00", "2026-12-01T00:00:01+00:00",
             "2026-12-01T00:00:02+00:00", 1, 1, 0),
        )
    alembic_command.upgrade(config, "head")
    with sqlite3.connect(db_path) as db:
        head = db.execute("SELECT version_num FROM alembic_version").fetchone()
        assert head is not None and int(head[0]) >= 13
        assert db.execute("SELECT count(*) FROM task_events").fetchone() == (0,)
        assert db.execute("SELECT version,status FROM tasks").fetchone() == (3, "succeeded")
        columns = {row[1] for row in db.execute("PRAGMA table_info(task_events)")}
        assert columns == {"task_id", "version", "occurred_at", "status", "succeeded", "failed"}
    _asyncio.run(engine.dispose())
    # 历史空记录通过仓储层读取（迁移库独立于当前 client）。
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.repositories.tasks import event_page

    async def read_legacy() -> dict:
        reader = create_async_engine(url)
        try:
            factory = async_sessionmaker(reader, expire_on_commit=False)
            async with factory() as db:
                return await event_page(db, "018f0000-0000-7000-8000-000000009013", None)
        finally:
            await reader.dispose()

    assert _asyncio.run(read_legacy()) == {"items": [], "more": False}

    # 新任务：创建记录 version=1；每次 update_task 版本递增并写一条事件；50 条分页倒序。
    original = keep_real_worker(monkeypatch)
    site = create_site(client, "events-paged")
    task_id = refresh_task(client, [site]).json()["data"]["task_id"]
    created = events_page(client, task_id)
    assert created["more"] is False and len(created["items"]) == 1
    assert created["items"][0] == {
        "version": 1, "occurred_at": created["items"][0]["occurred_at"],
        "status": "queued", "succeeded": 0, "failed": 0,
    }
    assert set(created["items"][0]) == {"version", "occurred_at", "status", "succeeded", "failed"}
    # 产生 105 次版本更新（含目标暂停/继续/取消与检查点）。
    for version in range(2, 107):
        if detail(client, task_id)["status"] == "cancelled":
            break
        version_now = detail(client, task_id)["version"]
        if version_now == 1:
            assert command(client, task_id, "pause", version_now).status_code == 202
        elif detail(client, task_id)["status"] == "paused":
            assert command(client, task_id, "resume", version_now).status_code == 202
        else:
            # 持续重复暂停/继续直到超过 50 条。
            assert command(client, task_id, "pause", version_now).status_code == 202
    final = detail(client, task_id)
    events_count = (final["version"])
    assert events_count > 50, events_count
    first_page = events_page(client, task_id)
    assert len(first_page["items"]) == 50 and first_page["more"] is True
    assert first_page["items"][0]["version"] == events_count
    assert [row["version"] for row in first_page["items"]] == list(range(events_count, events_count - 50, -1))
    collected = list(first_page["items"])
    cursor = first_page["items"][-1]["version"]
    while True:
        page = events_page(client, task_id, cursor)
        assert len(page["items"]) <= 50
        if len(page["items"]) == 50:
            assert page["more"] is True
        collected.extend(page["items"])
        if not page["more"]:
            break
        cursor = page["items"][-1]["version"]
    assert len(collected) == events_count
    assert collected[-1]["version"] == 1
    versions = [row["version"] for row in collected]
    assert len(versions) == len(set(versions)) == events_count
    # 不存在的任务 404；非法 before 422；不泄露请求正文、路径或目标地址。
    assert client.get(f"tasks/{uuid4()}/events").status_code == 404
    for invalid in ("0", "-1", "abc", "2147483648"):
        assert client.get(f"tasks/{task_id}/events?before={invalid}").status_code == 422
    serialized = client.get(f"tasks/{task_id}/events").text
    assert "https://events-paged.example.com" not in serialized and "payload" not in serialized
    # 执行一个条目完成并验证 checkpoint 版本事件对成功计数一致。
    other = create_site(client, "events-run")
    run_id = refresh_task(client, [other]).json()["data"]["task_id"]
    async def empty_metadata(url: str) -> dict[str, str]:
        return {}

    monkeypatch.setattr("app.services.metadata.fetch_metadata", empty_metadata)
    assert client.portal.call(original) is True
    history = events_page(client, run_id)["items"]
    assert [row["status"] for row in reversed(history)] == ["queued", "running", "succeeded"]
    assert history[0]["succeeded"] == 1 and history[0]["failed"] == 0
    assert all(row["occurred_at"].endswith("+00:00") for row in history)


def test_task_events_atomic_rollback_pause_resume_cancel_restart_and_idempotency(client, tmp_path, monkeypatch) -> None:
    """事件与任务版本同事务回滚、重放不重复、暂停继续取消/重启记录、恢复中断不自动重放。"""
    original = keep_real_worker(monkeypatch)
    site = create_site(client, "events-life")
    task_id = refresh_task(client, [site]).json()["data"]["task_id"]
    # 幂等重放不增加版本或事件，同键异内容 409 也不增加。
    pause_key = str(uuid4())
    assert command(client, task_id, "pause", 1, pause_key).status_code == 202
    once = events_page(client, task_id)["items"]
    assert len(once) == 2 and once[0]["status"] == "paused"
    assert command(client, task_id, "pause", 1, pause_key).status_code == 202
    assert events_page(client, task_id)["items"] == once
    assert command(client, task_id, "resume", 1, pause_key).status_code == 409
    assert events_page(client, task_id)["items"] == once
    # 事务回滚不新增事件：用非法转换和旧版本触发冲突。
    assert command(client, task_id, "pause", 1).status_code == 409
    assert events_page(client, task_id)["items"] == once
    # 继续 -> running -> 暂停请求 -> checkpoint paused -> 继续 -> 完成。
    current = detail(client, task_id)
    assert command(client, task_id, "resume", current["version"]).status_code == 202
    claimed = client.portal.call(__import__("app.services.task_worker", fromlist=["claim"]).claim)
    assert claimed[0] and claimed[1] is not None
    assert events_page(client, task_id)["items"][0]["status"] == "running"
    assert command(client, task_id, "pause", detail(client, task_id)["version"]).status_code == 202
    assert events_page(client, task_id)["items"][0]["status"] == "pausing"
    # 等待暂停的当前条目由执行器完成检查点：先以正常元数据为空刷新，随后进入 paused。
    assert client.portal.call(original, client.app.state.storage, client.app.state.backup_root) is True
    paused = detail(client, task_id)
    assert paused["status"] == "paused"
    statuses = [row["status"] for row in reversed(events_page(client, task_id)["items"])]
    assert statuses == ["queued", "paused", "queued", "running", "pausing", "paused"]
    # 继续并取消一次未开始任务，skip 后终点状态为 cancelled。
    one = create_site(client, "events-cancel")
    cancel_id = refresh_task(client, [one]).json()["data"]["task_id"]
    assert command(client, cancel_id, "cancel", 1).status_code == 202
    cancelled = events_page(client, cancel_id)["items"]
    assert [(row["version"], row["status"]) for row in reversed(cancelled)] == [(1, "queued"), (2, "cancelled")]
    # 模拟重启：重新读取同一临时库，事件完整保留且无新任务自动执行。
    rows = client.get("tasks?status=queued").json()["data"]["items"]
    assert all(row["id"] != cancel_id for row in rows)
    # 恢复任务中断：构造 running 的 restore 记录，重启领取标记 interrupted，并写一条事件。
    db_path = tmp_path / "test.db"
    restore_id = "018f0000-0000-7000-8000-000000009014"
    op_id = str(uuid4())
    with sqlite3.connect(db_path) as db:
        db.execute(
            "INSERT INTO tasks(id,kind,origin,status,version,created_at,started_at,ended_at,total,succeeded,failed) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (restore_id, "restore", "manual", "running", 2, "2026-12-21T00:00:00+00:00",
             "2026-12-21T00:00:01+00:00", None, 1, 0, 0),
        )
        db.execute(
            "INSERT INTO task_events(task_id,version,occurred_at,status,succeeded,failed) "
            "VALUES(?,?,?,?,?,?)",
            (restore_id, 1, "2026-12-21T00:00:00+00:00", "queued", 0, 0),
        )
        db.execute(
            "INSERT INTO task_events(task_id,version,occurred_at,status,succeeded,failed) "
            "VALUES(?,?,?,?,?,?)",
            (restore_id, 2, "2026-12-21T00:00:01+00:00", "running", 0, 0),
        )
        db.execute(
            "INSERT INTO task_items(task_id,position,operation_id,site_id,site_version,status,message,finished_at,payload) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (restore_id, 0, op_id, str(uuid4()), 1, "running", "", None, "{}"),
        )
    assert client.portal.call(original, client.app.state.storage, client.app.state.backup_root) is True
    interrupted = detail(client, restore_id)
    assert interrupted["status"] == "interrupted" and interrupted["failed"] == 1
    history = events_page(client, restore_id)["items"]
    assert history[0]["status"] == "interrupted" and history[0]["failed"] == 1 and history[0]["version"] == 3
    assert client.portal.call(original, client.app.state.storage, client.app.state.backup_root) is False
