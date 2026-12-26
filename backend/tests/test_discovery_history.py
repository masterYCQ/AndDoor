"""R04 发现结果历史：0016 迁移、快照校验、执行结果、失败修正重试、任务中心重试与备份兼容。"""

import asyncio
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4
from zipfile import ZipFile

import pytest


def headers(key: str | None = None) -> dict[str, str]:
    return {"Idempotency-Key": key or str(uuid4())}


def keep_real_worker(monkeypatch):
    from app.services import task_worker

    real = task_worker.process_one

    async def noop(*args, **kwargs) -> bool:
        return False

    monkeypatch.setattr(task_worker, "process_one", noop)
    return real


def categories(client) -> list[dict]:
    response = client.get("catalog")
    assert response.status_code == 200, response.text
    return response.json()["data"]["categories"]


def builtin_id(client) -> str:
    return next(group["id"] for group in categories(client) if group["builtin"])


def create_category(client, name: str) -> str:
    response = client.post("categories", json={"name": name}, headers=headers())
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"]


def row_item(
    url: str,
    *,
    name: str = "",
    description: str = "",
    type_: str = "其他网站",
    category_id: str = "",
    category: str = "未分类",
    status: str = "ready",
    reason: str = "依据不足，建议未分类",
    owner: str = "",
    contact: str = "",
    selected: bool = True,
) -> dict:
    return {
        "url": url, "name": name, "description": description, "type": type_,
        "category_id": category_id, "category": category, "status": status,
        "reason": reason, "owner": owner, "contact": contact, "selected": selected,
    }


def submit_import(client, items: list[dict], discovery: dict | None, key: str | None = None):
    body: dict[str, object] = {"items": items}
    if discovery is not None:
        body["discovery"] = discovery
    return client.post("tasks/import", json=body, headers=headers(key))


def batch_list(client, page: int = 1, page_size: int = 20) -> dict:
    response = client.get(f"discovery-history?page={page}&page_size={page_size}")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def batch_detail(client, identifier: str):
    return client.get(f"discovery-history/{identifier}")


def task_detail(client, task_id: str) -> dict:
    response = client.get(f"tasks/{task_id}")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def command(client, task_id: str, action: str, version: int, key: str | None = None):
    return client.post(
        f"tasks/{task_id}/commands",
        json={"action": action, "version": version},
        headers=headers(key),
    )


def clean_snapshot(client, urls: list[str]) -> tuple[list[dict], dict]:
    default = builtin_id(client)
    rows = [
        row_item(
            url, name=f"站点 {index + 1}", description=f"描述 {index + 1}",
            category_id=default, category="未分类", selected=True,
        )
        for index, url in enumerate(urls)
    ]
    items = [
        {
            "url": row["url"], "name": row["name"], "description": row["description"],
            "owner": row["owner"], "contact": row["contact"], "category_id": row["category_id"],
        }
        for row in rows if row["selected"]
    ]
    return items, {"rows": rows}


def test_0016_migration_constraints_backup_revisions_and_downgrade(tmp_path, monkeypatch) -> None:
    """0016 建立发现历史表与约束；备份版本覆盖 0008～0018，历史表不入备份，降级需保护性备份。"""
    from alembic import command as alembic_command
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.core import database
    from app.repositories.backup import BACKUP_REVISIONS, CURRENT_BACKUP_REVISION, TABLES

    assert BACKUP_REVISIONS == tuple(f"{year:04d}" for year in range(8, 19))
    assert CURRENT_BACKUP_REVISION == "0018"
    assert "discovery_batches" not in {table.name for table in TABLES}
    db_path = tmp_path / "discovery-migration.db"
    url = "sqlite+aiosqlite:///" + db_path.as_posix()
    monkeypatch.setenv("ANYDOOR_DATABASE_URL", url)
    engine = create_async_engine(url)
    event.listen(engine.sync_engine, "connect", database.enable_foreign_keys)
    monkeypatch.setattr(database, "engine", engine)
    config = Config("alembic.ini")
    alembic_command.upgrade(config, "0015")
    with sqlite3.connect(db_path) as db:
        assert "discovery_batches" not in {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    alembic_command.upgrade(config, "0016")
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == ("0016",)
        columns = {row[1]: row for row in db.execute("PRAGMA table_info(discovery_batches)")}
        assert set(columns) == {
            "id", "created_at", "task_id", "parent_id", "status",
            "total", "submitted", "succeeded", "failed", "payload",
        }
        indexes = {row[1] for row in db.execute("PRAGMA index_list(discovery_batches)")}
        assert any(row for row in indexes)
        unique_task = db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='discovery_batches'"
        ).fetchone()[0]
        assert "task_id" in unique_task and "UNIQUE" in unique_task.upper()
        valid = (
            str(uuid4()), datetime.now(UTC).isoformat(), str(uuid4()), None,
            "queued", 3, 2, 0, 0, '{"version":1,"rows":[]}',
        )
        db.execute(
            "INSERT INTO discovery_batches(id,created_at,task_id,parent_id,status,total,submitted,succeeded,failed,payload) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)", valid,
        )
        # task_id 唯一。
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO discovery_batches(id,created_at,task_id,parent_id,status,total,submitted,succeeded,failed,payload) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (str(uuid4()), datetime.now(UTC).isoformat(), valid[2], None, "queued", 1, 1, 0, 0, "{}"),
            )
        # total、submitted、succeeded/failed 约束。
        for bad in (
            (0, 0, 0, 0), (101, 0, 0, 0), (3, 4, 0, 0), (3, 2, 3, 0), (3, 2, 0, 3),
        ):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(
                    "INSERT INTO discovery_batches(id,created_at,task_id,parent_id,status,total,submitted,succeeded,failed,payload) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (str(uuid4()), datetime.now(UTC).isoformat(), str(uuid4()), None, "queued", *bad, "{}"),
                )
    script = ScriptDirectory.from_config(config)
    with pytest.raises(RuntimeError, match="发现结果历史"):
        script.get_revision("0016").module.downgrade()
    asyncio.run(engine.dispose())


def test_snapshot_validation_boundaries_and_legacy_compatibility(client, monkeypatch) -> None:
    """发现快照仅接受合法展示字段、无重复网址、至少一项已提交，且与提交 items 精确一致。"""
    from app.schemas.discovery_history import DiscoveryRetry, DiscoverySnapshot
    from app.schemas.tasks import ImportTask

    real = keep_real_worker(monkeypatch)
    default = builtin_id(client)
    items, discovery = clean_snapshot(client, ["https://valid-one.example.com"])

    # 未提供 discovery 的旧客户端导入仍正常受理且不创建历史。
    legacy = submit_import(client, items, None)
    assert legacy.status_code == 202, legacy.text
    assert batch_list(client)["total"] == 0
    legacy_task = legacy.json()["data"]["task_id"]
    assert client.portal.call(real) is True
    assert task_detail(client, legacy_task)["status"] == "succeeded"
    assert batch_list(client)["total"] == 0

    # 合法快照创建任务与历史同一事务；重放同键返回原任务，不重复建批次。
    key = str(uuid4())
    created = submit_import(client, items, discovery, key)
    assert created.status_code == 202, created.text
    task_id = created.json()["data"]["task_id"]
    assert batch_list(client)["total"] == 1
    replay = submit_import(client, items, discovery, key)
    assert replay.status_code == 202 and replay.json()["data"]["task_id"] == task_id
    assert batch_list(client)["total"] == 1
    # 同键异快照冲突。
    changed = {"rows": [dict(discovery["rows"][0], description="不同描述")]}
    conflict = submit_import(
        client, [dict(items[0], description="不同描述")], changed, key,
    )
    assert conflict.status_code == 409 and conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"
    assert batch_list(client)["total"] == 1

    # 快照自身校验边界。
    bad_snapshots: list[dict] = [
        {"rows": []},
        {"rows": [row_item("https://dup.example.com"), row_item("https://dup.example.com")]},
        {"rows": [row_item("https://unselected.example.com", selected=False)]},
        {"rows": [dict(discovery["rows"][0], category_id="not-uuid")]},
        {"rows": [dict(discovery["rows"][0], status="invalid-status")]},
    ]
    for bad in bad_snapshots:
        with pytest.raises(ValueError):
            DiscoverySnapshot.model_validate(bad)
    assert DiscoverySnapshot.model_validate({"rows": [row_item("https://ok.example.com")]}).rows[0].url.startswith("https://")

    # 提交条目与快照勾选行必须逐项一致：网址、顺序、名称/描述/分类/维护人/联系方式与状态。
    valid_row = row_item(
        "https://match.example.com", name="原名", description="原描述",
        category_id=default, category="未分类", owner="甲", contact="13800000000",
    )
    valid_item = {
        "url": valid_row["url"], "name": valid_row["name"], "description": valid_row["description"],
        "owner": valid_row["owner"], "contact": valid_row["contact"], "category_id": valid_row["category_id"],
    }
    assert ImportTask.model_validate({"items": [valid_item], "discovery": {"rows": [valid_row]}}).items[0].name == "原名"
    mismatches = [
        ({**valid_item, "name": "改过"}, valid_row),
        ({**valid_item, "description": "改过"}, valid_row),
        ({**valid_item, "category_id": create_category(client, "其他分类")}, valid_row),
        ({**valid_item, "owner": "乙"}, valid_row),
        ({**valid_item, "contact": "13900000000"}, valid_row),
        (valid_item, {**valid_row, "status": "exists"}),
    ]
    for item, row in mismatches:
        with pytest.raises(ValueError):
            ImportTask.model_validate({"items": [item], "discovery": {"rows": [row]}})
    with pytest.raises(ValueError):
        ImportTask.model_validate({"items": [], "discovery": {"rows": [valid_row]}})
    # 顺序不一致：以第二项网址作为首项提交。
    second = {**valid_item, "url": "https://match-two.example.com"}
    with pytest.raises(ValueError):
        ImportTask.model_validate({"items": [second, valid_item], "discovery": {"rows": [valid_row, {**valid_row, "url": second["url"]}]}})
    # 每个不可提交字段改动均经真实 HTTP 返回 422 且不建批次。
    for item, row in mismatches:
        response = submit_import(client, [item], {"rows": [row]})
        assert response.status_code == 422, (item, row, response.text)
    assert batch_list(client)["total"] == 1
    # 多行快照允许存在未勾选的已收录/回收站行，但只校验已提交行。
    multi_rows = [
        row_item("https://ready.example.com", name="新站", category_id=default, selected=True),
        row_item("https://exists.example.com", name="旧站", status="exists", category_id=default, selected=False),
        row_item("https://trash.example.com", name="回收站", status="trash", category_id=default, selected=False),
    ]
    multi_items = [{
        "url": multi_rows[0]["url"], "name": "新站", "category_id": default,
    }]
    multi = submit_import(client, multi_items, {"rows": multi_rows})
    assert multi.status_code == 202, multi.text
    multi_batch = next(item for item in batch_list(client)["items"] if item["task_id"] == multi.json()["data"]["task_id"])
    assert (multi_batch["total"], multi_batch["submitted"]) == (3, 1)
    # Retry schema：不可空、最多 100、不可重复、字段限制。
    assert DiscoveryRetry.model_validate({"items": [valid_item]}).items[0].url == valid_row["url"] + "/"
    with pytest.raises(ValueError):
        DiscoveryRetry.model_validate({"items": []})
    with pytest.raises(ValueError):
        DiscoveryRetry.model_validate({"items": [valid_item, valid_item]})
    with pytest.raises(ValueError):
        DiscoveryRetry.model_validate({"items": [valid_item] * 101})


def test_execution_writes_results_retry_failures_child_and_original_intact(client, monkeypatch) -> None:
    """真实执行器写入成功/失败结果，修正重试只接受失败项并生成子批次，原快照保持冻结。"""
    real = keep_real_worker(monkeypatch)
    default = builtin_id(client)
    chosen = create_category(client, "发现历史分类")
    ready_urls = ["https://history-ok.example.com", "https://history-fail.example.com"]
    rows = [
        row_item(ready_urls[0], name="成功站", description="原描述", category_id=default,
                 category="未分类", owner="甲", contact="13800000001", selected=True, reason="内置规则"),
        row_item("https://history-skip.example.com", name="已收录站", status="exists",
                 category_id=default, category="未分类", owner="", contact="", selected=False, reason="已收录"),
        row_item(ready_urls[1], name="失败站", description="待修正", category_id=chosen,
                 category="发现历史分类", owner="乙", contact="13800000002", selected=True, reason="手动指定"),
    ]
    items = [
        {"url": rows[0]["url"], "name": rows[0]["name"], "description": rows[0]["description"],
         "owner": rows[0]["owner"], "contact": rows[0]["contact"], "category_id": default},
        {"url": rows[2]["url"], "name": rows[2]["name"], "description": rows[2]["description"],
         "owner": rows[2]["owner"], "contact": rows[2]["contact"], "category_id": chosen},
    ]
    created = submit_import(client, items, {"rows": rows})
    assert created.status_code == 202, created.text
    task_id = created.json()["data"]["task_id"]
    batch = next(item for item in batch_list(client)["items"] if item["task_id"] == task_id)
    assert (batch["status"], batch["total"], batch["submitted"], batch["succeeded"], batch["failed"]) == (
        "queued", 3, 2, 0, 0,
    )
    listed_keys = set(batch)
    assert "payload" not in listed_keys and "rows" not in listed_keys
    detail_before = batch_detail(client, batch["id"]).json()["data"]
    assert len(detail_before["rows"]) == 3
    assert all(row["result"] is None for row in detail_before["rows"])

    # 删除分类使失败项进入确定失败；真实执行器逐项写入结果。
    assert client.delete(f"categories/{chosen}?version={client.get('catalog').json()['data']['version']}",
                         headers=headers()).status_code == 200
    assert client.portal.call(real) is True
    assert client.portal.call(real) is True
    result = task_detail(client, task_id)
    assert result["status"] == "partial" and result["succeeded"] == 1 and result["failed"] == 1
    detail = batch_detail(client, batch["id"]).json()["data"]
    assert (detail["status"], detail["succeeded"], detail["failed"]) == ("partial", 1, 1)
    assert detail["rows"][0]["result"]["status"] == "succeeded"
    assert detail["rows"][0]["result"]["message"] == "导入成功"
    assert detail["rows"][1]["selected"] is False and detail["rows"][1]["result"] is None
    assert detail["rows"][2]["result"]["status"] == "failed"
    assert detail["rows"][2]["result"]["message"] == "分类已失效"
    original_payload_rows = json.dumps(detail["rows"], ensure_ascii=False)

    # 越权网址（未勾选或成功项）409 RETRY_NOT_ALLOWED；无失败项 409 NO_FAILURES；不存在 404。
    def retry_body(rows_to_retry: list[dict]) -> dict:
        return {"items": rows_to_retry}

    failed_row = detail["rows"][2]
    retry_item = {
        "url": failed_row["url"], "name": "修正后的名称", "description": "修正描述",
        "category_id": default, "owner": "丙", "contact": "13900000003",
        "type": failed_row["type"], "reason": "修正后重试", "category": failed_row["category"],
    }
    for wrong in (
        {**retry_item, "url": rows[0]["url"]},
        {**retry_item, "url": rows[1]["url"]},
        {**retry_item, "url": "https://not-in-batch.example.com"},
    ):
        rejected = client.post(
            f"discovery-history/{batch['id']}/retry", json={"items": [wrong]}, headers=headers()
        )
        assert rejected.status_code == 409 and rejected.json()["code"] == "RETRY_NOT_ALLOWED"
    missing = client.post(
        f"discovery-history/{uuid4()}/retry", json={"items": [retry_item]}, headers=headers()
    )
    assert missing.status_code == 409 and missing.json()["code"] == "DISCOVERY_HISTORY_MISSING"
    assert batch_detail(client, str(uuid4())).status_code == 404

    # 修正失败项重试：同键返回原任务，新增子批次且原批次不变。
    retry_key = str(uuid4())
    first = client.post(
        f"discovery-history/{batch['id']}/retry", json=retry_body([retry_item]), headers=headers(retry_key)
    )
    assert first.status_code == 202, first.text
    retry_task = first.json()["data"]["task_id"]
    replay = client.post(
        f"discovery-history/{batch['id']}/retry", json=retry_body([retry_item]), headers=headers(retry_key)
    )
    assert replay.status_code == 202 and replay.json()["data"]["task_id"] == retry_task
    assert batch_list(client)["total"] == 2
    conflict = client.post(
        f"discovery-history/{batch['id']}/retry",
        json=retry_body([{**retry_item, "name": "换名"}]),
        headers=headers(retry_key),
    )
    assert conflict.status_code == 409 and conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"
    child = next(item for item in batch_list(client)["items"] if item["task_id"] == retry_task)
    assert child["parent_id"] == batch["id"] and child["status"] == "queued"
    assert (child["total"], child["submitted"], child["succeeded"], child["failed"]) == (1, 1, 0, 0)
    child_detail = batch_detail(client, child["id"]).json()["data"]
    assert child_detail["rows"][0]["url"] == failed_row["url"]
    assert child_detail["rows"][0]["name"] == "修正后的名称"
    assert child_detail["rows"][0]["description"] == "修正描述"
    assert child_detail["rows"][0]["owner"] == "丙"
    assert child_detail["rows"][0]["contact"] == "13900000003"
    assert child_detail["rows"][0]["category_id"] == default
    assert detail["rows"] == batch_detail(client, batch["id"]).json()["data"]["rows"]
    assert original_payload_rows == json.dumps(batch_detail(client, batch["id"]).json()["data"]["rows"], ensure_ascii=False)
    # 子任务真实执行成功，目录新增修正后的站点；原批次快照仍保持失败。
    assert client.portal.call(real) is True
    assert task_detail(client, retry_task)["status"] == "succeeded"
    child_done = batch_detail(client, child["id"]).json()["data"]
    assert (child_done["status"], child_done["succeeded"], child_done["failed"]) == ("succeeded", 1, 0)
    catalog = client.get("catalog?page_size=200").json()["data"]
    imported = next(site for site in catalog["items"] if site["url"] == failed_row["url"])
    assert (imported["name"], imported["description"], imported["owner"], imported["contact"]) == (
        "修正后的名称", "修正描述", "丙", "13900000003",
    )
    assert batch_detail(client, batch["id"]).json()["data"]["rows"][2]["name"] == "失败站"
    assert batch_detail(client, batch["id"]).json()["data"]["rows"][2]["result"]["status"] == "failed"

    # 成功批次无失败项时重试返回 NO_FAILURES。
    ok_items, ok_discovery = clean_snapshot(client, ["https://no-fail.example.com"])
    ok_created = submit_import(client, ok_items, ok_discovery)
    ok_task = ok_created.json()["data"]["task_id"]
    assert client.portal.call(real) is True
    ok_batch = next(item for item in batch_list(client)["items"] if item["task_id"] == ok_task)
    no_fail = client.post(
        f"discovery-history/{ok_batch['id']}/retry",
        json={"items": [{
            "url": ok_items[0]["url"], "name": ok_items[0]["name"], "category_id": default,
            "type": "", "reason": "", "category": "未分类",
        }]},
        headers=headers(),
    )
    assert no_fail.status_code == 409 and no_fail.json()["code"] == "NO_FAILURES"

    # 任务中心“仅重试失败项”为导入任务建立关联子批次并保持幂等。
    failed_task_detail = task_detail(client, task_id)
    center_key = str(uuid4())
    center = command(client, task_id, "retry", failed_task_detail["version"], center_key)
    assert center.status_code == 202, center.text
    center_task = center.json()["data"]["task_id"]
    again = command(client, task_id, "retry", failed_task_detail["version"], center_key)
    assert again.status_code == 202 and again.json()["data"]["task_id"] == center_task
    assert batch_list(client)["total"] == 4
    linked = next(item for item in batch_list(client)["items"] if item["task_id"] == center_task)
    assert linked["parent_id"] == batch["id"] and linked["total"] == 1 and linked["submitted"] == 1
    assert batch_detail(client, linked["id"]).json()["data"]["rows"][0]["url"] == failed_row["url"]


def test_cancel_marks_unprocessed_skipped_and_cleanup_preserves_history(client, monkeypatch, tmp_path) -> None:
    """取消将未处理已提交行记为 skipped，已完成结果保留；任务历史清理后发现历史仍保留最后状态。"""
    import app.services.tasks as tasks_service
    from app.core.database import sessions
    from app.repositories import discovery_history as repo

    real = keep_real_worker(monkeypatch)
    urls = [f"https://cancel-{index}.example.com" for index in range(3)]
    items, discovery = clean_snapshot(client, urls)
    created = submit_import(client, items, discovery)
    assert created.status_code == 202, created.text
    task_id = created.json()["data"]["task_id"]
    batch = next(item for item in batch_list(client)["items"] if item["task_id"] == task_id)
    # 执行第一项后取消；第二、三项为未处理。
    assert client.portal.call(real) is True
    detail = task_detail(client, task_id)
    cancelled = command(client, task_id, "cancel", detail["version"])
    assert cancelled.status_code == 202, cancelled.text
    after_cancel = task_detail(client, task_id)
    if after_cancel["status"] == "cancelling":
        assert client.portal.call(real) is True
        after_cancel = task_detail(client, task_id)
    assert after_cancel["status"] == "cancelled"
    assert after_cancel["succeeded"] == 1 and after_cancel["failed"] == 0
    batch_after = batch_detail(client, batch["id"]).json()["data"]
    assert batch_after["status"] == "cancelled"
    assert batch_after["succeeded"] == 1 and batch_after["failed"] == 0
    assert [row["result"]["status"] for row in batch_after["rows"]] == ["succeeded", "skipped", "skipped"]
    assert all(row["result"]["message"] == "任务已取消" for row in batch_after["rows"][1:])
    # 取消后不再执行剩余项。
    assert client.portal.call(real) is False or task_detail(client, task_id)["status"] == "cancelled"
    assert task_detail(client, task_id)["succeeded"] == 1

    # 清理早于截止日期的已结束目录任务：发现历史保留并保持最后状态。
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute("UPDATE tasks SET ended_at=? WHERE id=?", ("2026-01-01T00:00:00+00:00", task_id))
    cleaned = client.post(
        "tasks/history/cleanup", json={"finished_before": "2026-12-31"}, headers=headers()
    )
    assert cleaned.status_code == 200, cleaned.text
    assert cleaned.json()["data"]["deleted"] >= 1
    assert client.get(f"tasks/{task_id}").status_code == 404
    retained = batch_detail(client, batch["id"]).json()["data"]
    assert retained["status"] == "cancelled"
    assert [row["result"]["status"] for row in retained["rows"]] == ["succeeded", "skipped", "skipped"]

    # 直接调用仓库层幂等边界：不存在任务/批次或越界位置不产生副作用。
    with sqlite3.connect(tmp_path / "test.db") as db:
        assert db.execute("SELECT count(*) FROM discovery_batches").fetchone() == (1,)
    async def malformed_position() -> None:
        async with sessions.begin() as db:
            with pytest.raises(ValueError):
                await repo.record_item_result(db, task_id, 3, "succeeded", "不应写入", datetime.now(UTC).isoformat(), "partial")
            await repo.record_item_result(db, "missing-task", 0, "succeeded", "忽略", datetime.now(UTC).isoformat(), "succeeded")
            await repo.mark_skipped(db, "missing-task", datetime.now(UTC).isoformat())
    asyncio.run(malformed_position())
    assert batch_detail(client, batch["id"]).json()["data"]["rows"][0]["result"]["message"] == "导入成功"
    assert tasks_service is not None


def test_backup_revision_0016_excludes_discovery_and_verifies_old_0015_package(client, tmp_path, monkeypatch) -> None:
    """新逻辑备份记录 revision 0018 且不含发现历史；保留快照文件可兼容校验旧 0015 包。"""
    from app.services import backup as backup_service
    from app.services.restore_preview import _read

    real = keep_real_worker(monkeypatch)
    items, discovery = clean_snapshot(client, ["https://backup-history.example.com"])
    created = submit_import(client, items, discovery)
    assert created.status_code == 202, created.text
    assert client.portal.call(real) is True
    batch = batch_list(client)["items"][0]
    backup_root: Path = client.app.state.backup_root
    backup_root.mkdir(parents=True, exist_ok=True)
    identifier = uuid4()
    client.portal.call(backup_service.create_package, backup_root, identifier, client.app.state.storage)
    package = backup_root / f"{identifier}.zip"
    manifest = backup_service.verify_package(package)
    assert manifest["revision"] == "0018"
    assert "discovery_batches" not in manifest["counts"]
    data = _read(package)
    assert "discovery_batches" not in data
    # 将一份复制包的 manifest revision 改为 0015（其他内容不变），旧包仍通过校验且可读取。
    old_package = backup_root / "legacy-0015.zip"
    with ZipFile(package) as source, ZipFile(old_package, "w") as target:
        for info in source.infolist():
            payload = source.read(info.filename)
            if info.filename == "manifest.json":
                legacy = json.loads(payload)
                legacy["revision"] = "0015"
                payload = json.dumps(legacy, ensure_ascii=False, separators=(",", ":")).encode()
            target.writestr(info.filename, payload)
    checked = backup_service.verify_package(old_package)
    assert checked["revision"] == "0015"
    assert batch_detail(client, batch["id"]).status_code == 200


def test_discovery_history_module_and_request_log_real_http(client, monkeypatch) -> None:
    """发现历史三条接口归入 catalog 模块，请求日志模块筛选命中且不泄漏正文/凭据。"""
    from app.core.request_log import _module

    keep_real_worker(monkeypatch)
    for path in (
        "/api/v1/discovery-history",
        "/api/v1/discovery-history/{batch_id}",
        "/api/v1/discovery-history/{batch_id}/retry",
    ):
        assert _module(path) == "catalog"
    assert client.get("discovery-history").status_code == 200
    assert client.get(f"discovery-history/{uuid4()}").status_code == 404
    assert client.post(
        f"discovery-history/{uuid4()}/retry", json={"items": []}, headers=headers()
    ).status_code == 422
    logged = client.get("logs/requests?module=catalog").json()["data"]
    routes = {item["route"] for item in logged["items"]}
    assert "/api/v1/discovery-history" in routes
    assert "/api/v1/discovery-history/{batch_id}" in routes
    other = client.get("logs/requests?module=other").json()["data"]
    assert all("discovery-history" not in item["route"] for item in other["items"])
