"""R30 定期清理任务类型：周期计划、真实执行、保留期边界与失败重试的隔离验证。"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy.exc import OperationalError

from app.core.recurrence import BUSINESS_ZONE


def headers(key: str | None = None) -> dict[str, str]:
    return {"Idempotency-Key": key or str(uuid4())}


def _plan(**overrides: object) -> dict[str, object]:
    plan: dict[str, object] = {
        "id": str(uuid4()),
        "name": "每日定期清理",
        "kind": "cleanup",
        "enabled": True,
        "time": "04:30",
        "frequency": "daily",
        "weekday": 1,
        "month_day": 1,
        "interval_minutes": 1440,
        "cron_expression": "",
        "catch_up_minutes": 0,
    }
    plan.update(overrides)
    return plan


def _insert_task(
    db_path,
    *,
    kind: str,
    status: str,
    ended_at: str | None,
    created_at: str | None = None,
    origin: str = "manual",
    ident: str | None = None,
) -> str:
    """直接写入隔离 SQLite 以固定任务时间，不依赖后台循环与网络。"""
    task_id = ident or str(uuid4())
    created = created_at or (ended_at or datetime.now(UTC).isoformat())
    succeeded = int(status == "succeeded")
    failed = int(status in ("failed", "partial"))
    with sqlite3.connect(db_path) as db:
        db.execute(
            "INSERT INTO tasks(id,kind,origin,status,version,created_at,ended_at,total,succeeded,failed) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (task_id, kind, origin, status, 1, created, ended_at, 1, succeeded, failed),
        )
        db.execute(
            "INSERT INTO task_items(task_id,position,operation_id,site_id,site_version,status,message) "
            "VALUES(?,0,?,?,0,?,?)",
            (
                task_id,
                str(uuid4()),
                str(uuid4()),
                "succeeded" if status == "succeeded" else "failed",
                "现有结果",
            ),
        )
        db.execute(
            "INSERT INTO task_events(task_id,version,occurred_at,status,succeeded,failed) "
            "VALUES(?,1,?,?,?,?)",
            (task_id, ended_at or created, status, succeeded, failed),
        )
    return task_id


def _remaining(db_path) -> set[str]:
    with sqlite3.connect(db_path) as db:
        return {row[0] for row in db.execute("SELECT id FROM tasks")}


def _detail(client, task_id: str) -> dict:
    response = client.get(f"tasks/{task_id}")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_cleanup_plan_save_run_due_dedup_filters_and_conflicts(client, tmp_path, monkeypatch) -> None:
    """清理计划可保存/立即执行/到期同槽去重；恢复冲突阻断，在途备份不误阻断。"""
    from app.services import task_plans as plan_service
    from app.services import task_worker

    async def noop(*args: object, **kwargs: object) -> bool:
        return False

    monkeypatch.setattr(task_worker, "process_one", noop)
    plan = _plan()
    saved = client.put("task-plans", json={"version": 0, "plans": [plan]}, headers=headers())
    assert saved.status_code == 200, saved.text
    view = saved.json()["data"]["items"][0]
    assert view["kind"] == "cleanup" and view["name"] == "每日定期清理"
    assert view["next_run"].endswith("+08:00") and view["last_run"] is None
    assert not {"interval_anchor", "catch_up_since", "last_task_id"} & set(view)

    # 立即执行：无需任何目录目标即可入队，manual 来源、total=1；同键重放复用任务。
    run_key = str(uuid4())
    started = client.post(f"task-plans/{plan['id']}/run", headers=headers(run_key))
    assert started.status_code == 202, started.text
    task_id = started.json()["data"]["task_id"]
    replay = client.post(f"task-plans/{plan['id']}/run", headers=headers(run_key))
    assert replay.status_code == 202 and replay.json()["data"]["task_id"] == task_id
    detail = _detail(client, task_id)
    assert detail["kind"] == "cleanup" and detail["origin"] == "manual"
    assert detail["status"] == "queued" and detail["total"] == 1 and len(detail["items"]) == 1

    # 同一计划上一次任务未结束时到期不重叠；完成后同一槽位以 scheduled 入队且只触发一次。
    slot = datetime(2030, 1, 2, 4, 30, 30, tzinfo=BUSINESS_ZONE)
    assert client.portal.call(plan_service.trigger_due, slot) is False
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute(
            "UPDATE tasks SET status='succeeded', succeeded=1, failed=0, ended_at=? WHERE id=?",
            (datetime.now(UTC).isoformat(), task_id),
        )
    assert client.portal.call(plan_service.trigger_due, slot) is True
    assert client.portal.call(plan_service.trigger_due, slot) is False
    scheduled = client.get("tasks?kind=cleanup&origin=scheduled").json()["data"]
    assert scheduled["total"] == 1
    assert scheduled["items"][0]["status"] == "queued" and scheduled["items"][0]["total"] == 1
    assert client.get("task-plans").json()["data"]["items"][0]["last_run"]["id"] == scheduled["items"][0]["id"]

    # 加第二个清理计划并验证同键异计划 409；立即执行写审计。
    other_plan = _plan(name="另一个清理计划")
    current = client.get("task-plans").json()["data"]
    assert client.put(
        "task-plans",
        json={"version": current["version"], "plans": [plan, other_plan]},
        headers=headers(),
    ).status_code == 200
    conflict = client.post(f"task-plans/{other_plan['id']}/run", headers=headers(run_key))
    assert conflict.status_code == 409 and conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"
    audits = client.get("logs/operations").json()["data"]["items"]
    assert any(row["action"] == "task-plan-run" and row["task_id"] == task_id for row in audits)

    # 存在在途恢复任务时立即执行 409 TASK_CONFLICT，到期不触发且不占用槽位；在途备份不阻止 cleanup。
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute(
            "INSERT INTO tasks(id,kind,origin,status,version,created_at,total,succeeded,failed) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (str(uuid4()), "restore", "manual", "running", 1, datetime.now(UTC).isoformat(), 1, 0, 0),
        )
    blocked = client.post(f"task-plans/{other_plan['id']}/run", headers=headers())
    assert blocked.status_code == 409 and blocked.json()["code"] == "TASK_CONFLICT"
    next_slot = datetime(2030, 1, 3, 4, 30, 30, tzinfo=BUSINESS_ZONE)
    assert client.portal.call(plan_service.trigger_due, next_slot) is False
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute("DELETE FROM tasks WHERE kind='restore'")
        db.execute(
            "INSERT INTO tasks(id,kind,origin,status,version,created_at,total,succeeded,failed) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (str(uuid4()), "backup", "manual", "running", 1, datetime.now(UTC).isoformat(), 1, 0, 0),
        )
    assert client.portal.call(plan_service.trigger_due, next_slot) is True
    with sqlite3.connect(tmp_path / "test.db") as db:
        assert db.execute("SELECT count(*) FROM tasks WHERE kind='cleanup' AND status='queued'").fetchone()[0] == 2

    # 类型与来源筛选支持 cleanup；非法 kind 返回 422。
    listed = client.get("tasks?kind=cleanup&page_size=100").json()["data"]
    assert listed["total"] >= 3 and all(row["kind"] == "cleanup" for row in listed["items"])
    scheduled_only = client.get("tasks?kind=cleanup&origin=scheduled").json()["data"]
    assert scheduled_only["total"] == 2 and all(row["origin"] == "scheduled" for row in scheduled_only["items"])
    assert client.get("tasks?kind=bad").status_code == 422


def test_scheduled_cleanup_retention_boundaries_scope_and_retry(client, tmp_path) -> None:
    """真实执行器只删超过保留期已结束普通任务；保留近期/备份/恢复/在途/审计并支持失败重试。"""
    from app.core.database import sessions
    from app.services import task_worker
    from app.services import tasks as task_service

    async def limits() -> dict[str, int]:
        async with sessions() as db:
            return await task_worker.concurrency_limits(db)

    assert task_service.CLEANUP_RETENTION_DAYS == 30
    assert task_service.PURGE_KINDS == ("refresh", "cover", "import", "integrity", "thumbnails", "cleanup")
    assert "cleanup" in task_worker.repo.TASK_KINDS
    assert client.portal.call(limits)["cleanup"] == 1

    plan = _plan()
    assert client.put("task-plans", json={"version": 0, "plans": [plan]}, headers=headers()).status_code == 200
    started = client.post(f"task-plans/{plan['id']}/run", headers=headers())
    assert started.status_code == 202, started.text
    cleanup_id = started.json()["data"]["task_id"]

    now = datetime.now(UTC)
    old = (now - timedelta(days=40)).isoformat()
    old_31 = (now - timedelta(days=31)).isoformat()
    recent_29 = (now - timedelta(days=29)).isoformat()
    seeds = {
        "old_refresh": _insert_task(tmp_path / "test.db", kind="refresh", status="succeeded", ended_at=old),
        "old_thumb": _insert_task(tmp_path / "test.db", kind="thumbnails", status="failed", ended_at=old),
        "old_cover": _insert_task(tmp_path / "test.db", kind="cover", status="partial", ended_at=old),
        "old_import": _insert_task(tmp_path / "test.db", kind="import", status="cancelled", ended_at=old_31),
        "old_integrity": _insert_task(tmp_path / "test.db", kind="integrity", status="succeeded", ended_at=old),
        "old_cleanup": _insert_task(tmp_path / "test.db", kind="cleanup", status="succeeded", ended_at=old),
        "recent_refresh": _insert_task(tmp_path / "test.db", kind="refresh", status="succeeded", ended_at=recent_29),
        "old_backup": _insert_task(tmp_path / "test.db", kind="backup", status="succeeded", ended_at=old),
        "old_restore": _insert_task(tmp_path / "test.db", kind="restore", status="succeeded", ended_at=old),
        "old_running": _insert_task(tmp_path / "test.db", kind="refresh", status="running", ended_at=None, created_at=old),
        "old_paused": _insert_task(tmp_path / "test.db", kind="refresh", status="paused", ended_at=None, created_at=old),
        "old_queued": _insert_task(
            tmp_path / "test.db",
            kind="refresh",
            status="queued",
            ended_at=None,
            created_at=old,
            ident="ffffffff-ffff-7fff-8000-000000000001",
        ),
    }
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute(
            "INSERT INTO backup_records(task_id,version,locked,name,note) VALUES(?,1,1,'保留','备注')",
            (seeds["old_backup"],),
        )
        db.execute(
            "INSERT INTO operation_audit(id,occurred_at,action,subject,subject_id) VALUES(?,?,?,?,?)",
            (str(uuid4()), old, "backup-record", "backup", seeds["old_backup"]),
        )
        db.execute(
            "INSERT INTO discovery_batches(id,created_at,task_id,parent_id,status,total,submitted,succeeded,failed,payload) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                str(uuid4()),
                old,
                seeds["old_import"],
                None,
                "cancelled",
                1,
                1,
                0,
                0,
                '{"version":1,"rows":[]}',
            ),
        )

    # 真实执行器执行 cleanup：仅清理任务本身与超过 30 天的普通已结束任务。
    assert client.portal.call(task_worker.process_one) is True
    finished = _detail(client, cleanup_id)
    assert finished["status"] == "succeeded", finished
    assert finished["succeeded"] == 1 and finished["failed"] == 0
    item = finished["items"][0]
    assert item["status"] == "succeeded" and item["message"] == "过期任务历史已清理"
    remaining = _remaining(tmp_path / "test.db")
    deleted = ("old_refresh", "old_thumb", "old_cover", "old_import", "old_integrity", "old_cleanup")
    for key in deleted:
        assert seeds[key] not in remaining, key
    for key in ("recent_refresh", "old_backup", "old_restore", "old_running", "old_paused", "old_queued"):
        assert seeds[key] in remaining, key
    assert cleanup_id in remaining
    with sqlite3.connect(tmp_path / "test.db") as db:
        for key in deleted:
            ident = seeds[key]
            assert db.execute("SELECT count(*) FROM task_items WHERE task_id=?", (ident,)).fetchone()[0] == 0
            assert db.execute("SELECT count(*) FROM task_events WHERE task_id=?", (ident,)).fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM backup_records").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM operation_audit WHERE action='backup-record'").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM discovery_batches").fetchone()[0] == 1

    # 再次执行成功且不重复计数；刚完成的清理任务保留，不清理近期记录。
    again = client.post(f"task-plans/{plan['id']}/run", headers=headers())
    assert again.status_code == 202
    second_id = again.json()["data"]["task_id"]
    assert client.portal.call(task_worker.process_one) is True
    second = _detail(client, second_id)
    assert second["status"] == "succeeded" and second["succeeded"] == 1
    assert cleanup_id in _remaining(tmp_path / "test.db")

    # 失败、中断、取消、部分成功的 cleanup 任务均可显式重试生成新 cleanup（origin=retry）。
    for index, status in enumerate(("failed", "interrupted", "cancelled", "partial")):
        ident = _insert_task(
            tmp_path / "test.db",
            kind="cleanup",
            status=status,
            ended_at=(now - timedelta(hours=1 + index)).isoformat(),
        )
        with sqlite3.connect(tmp_path / "test.db") as db:
            db.execute("UPDATE tasks SET version=2 WHERE id=?", (ident,))
        response = client.post(
            f"tasks/{ident}/commands", json={"action": "retry", "version": 2}, headers=headers()
        )
        assert response.status_code == 202, (status, response.text)
        retry_detail = _detail(client, response.json()["data"]["task_id"])
        assert retry_detail["kind"] == "cleanup" and retry_detail["origin"] == "retry"
        assert retry_detail["total"] == 1 and retry_detail["status"] == "queued"

    # 手动历史清理接口接受 cleanup 类型并删除截止日期前已结束的 cleanup 任务。
    target = _insert_task(
        tmp_path / "test.db", kind="cleanup", status="succeeded", ended_at="2026-12-01T00:00:00+00:00"
    )
    cleaned = client.post(
        "tasks/history/cleanup", json={"finished_before": "2026-12-20"}, headers=headers()
    )
    assert cleaned.status_code == 200, cleaned.text
    assert cleaned.json()["data"]["deleted"] >= 1
    assert target not in _remaining(tmp_path / "test.db")


def test_scheduled_cleanup_failure_message_redaction_and_rollback(client, tmp_path, monkeypatch) -> None:
    """清理遇数据库/运行/值错误均不抛出，返回固定脱敏提示并回滚，不产生部分删除。"""
    from app.services import task_worker
    from app.services import tasks as task_service

    old = "2026-01-01T00:00:00+00:00"
    for _ in range(2):
        _insert_task(tmp_path / "test.db", kind="refresh", status="succeeded", ended_at=old)
    plan = _plan()
    client.put("task-plans", json={"version": 0, "plans": [plan]}, headers=headers())
    failures = (
        OperationalError("DELETE FROM tasks", {}, Exception("secret database path")),
        ValueError("secret internal value"),
        RuntimeError("secret filesystem path"),
    )
    for error in failures:
        started = client.post(f"task-plans/{plan['id']}/run", headers=headers())
        assert started.status_code == 202, started.text
        task_id = started.json()["data"]["task_id"]

        async def fail_purge(*args: object, _error: Exception = error, **kwargs: object) -> int:
            raise _error

        monkeypatch.setattr(task_service.repo, "purge_terminal", fail_purge)
        assert client.portal.call(task_worker.process_one) is True
        failed = _detail(client, task_id)
        assert failed["status"] == "failed", (type(error).__name__, failed)
        assert failed["failed"] == 1 and failed["succeeded"] == 0
        message = failed["items"][0]["message"]
        assert message == "过期任务历史清理失败，请稍后在任务历史清理中核对"
        assert "secret" not in message and "DELETE" not in message
        remaining = _remaining(tmp_path / "test.db")
        assert len(remaining) >= 3 and task_id in remaining


def test_scheduled_cleanup_publishes_progress_only_after_deletion(client, tmp_path, monkeypatch) -> None:
    """仅实际删除过期任务后发送任务进度通知；无删除或重复执行不重复通知。"""
    from app.services import tasks as task_service

    calls: list[str] = []

    def record_progress() -> None:
        calls.append("task.progress")

    monkeypatch.setattr(task_service.catalog_events, "task_progress", record_progress)
    assert client.portal.call(task_service.run_scheduled_cleanup) == ""
    assert calls == []

    old = (datetime.now(UTC) - timedelta(days=40)).isoformat()
    target = _insert_task(tmp_path / "test.db", kind="refresh", status="succeeded", ended_at=old)
    assert client.portal.call(task_service.run_scheduled_cleanup) == ""
    assert calls == ["task.progress"]
    assert target not in _remaining(tmp_path / "test.db")

    assert client.portal.call(task_service.run_scheduled_cleanup) == ""
    assert calls == ["task.progress"]


def test_scheduled_cleanup_cancel_and_openapi_contract(client, tmp_path) -> None:
    """排队中取消清理任务标记 skipped；OpenAPI 契约接受 cleanup 且路径数维持 65。"""
    from app.main import app
    from app.services import task_worker

    plan = _plan(enabled=False)
    assert client.put("task-plans", json={"version": 0, "plans": [plan]}, headers=headers()).status_code == 200
    started = client.post(f"task-plans/{plan['id']}/run", headers=headers())
    assert started.status_code == 202, started.text
    task_id = started.json()["data"]["task_id"]
    queued = _detail(client, task_id)
    cancelled = client.post(
        f"tasks/{task_id}/commands",
        json={"action": "cancel", "version": queued["version"]},
        headers=headers(),
    )
    assert cancelled.status_code == 202, cancelled.text
    after = _detail(client, task_id)
    assert after["status"] == "cancelled" and after["ended_at"] is not None
    assert after["items"][0]["status"] == "skipped" and after["items"][0]["message"] == "任务已取消"

    # 已领取的清理任务执行一次真实检查点后成功，不遗留 running 状态。
    running_plan = _plan(name="执行中清理", enabled=False)
    current = client.get("task-plans").json()["data"]
    assert client.put(
        "task-plans",
        json={"version": current["version"], "plans": [plan, running_plan]},
        headers=headers(),
    ).status_code == 200
    second = client.post(f"task-plans/{running_plan['id']}/run", headers=headers())
    second_id = second.json()["data"]["task_id"]
    assert client.portal.call(task_worker.claim)[0] is True
    assert _detail(client, second_id)["status"] == "running"
    assert client.portal.call(task_worker.process_one) is True
    ended = _detail(client, second_id)
    assert ended["status"] == "succeeded" and ended["items"][0]["status"] == "succeeded"

    # OpenAPI：路径总数保持 65；任务筛选与计划类型包含 cleanup。
    spec = app.openapi()
    assert len(spec["paths"]) == 65
    task_kind = next(
        item["schema"] for item in spec["paths"]["/api/v1/tasks"]["get"]["parameters"] if item["name"] == "kind"
    )
    assert "cleanup" in str(task_kind)
    plan_kind = spec["components"]["schemas"]["TaskPlan"]["properties"]["kind"]
    assert "cleanup" in plan_kind["enum"] and "restore" not in plan_kind["enum"]

    # 备份与恢复任务即使早已结束也不随历史清理删除。
    old = "2026-01-01T00:00:00+00:00"
    backup_id = _insert_task(tmp_path / "test.db", kind="backup", status="succeeded", ended_at=old)
    restore_id = _insert_task(tmp_path / "test.db", kind="restore", status="failed", ended_at=old)
    cleaned = client.post(
        "tasks/history/cleanup", json={"finished_before": "2026-02-01"}, headers=headers()
    )
    assert cleaned.status_code == 200, cleaned.text
    remaining = _remaining(tmp_path / "test.db")
    assert backup_id in remaining and restore_id in remaining
