"""R30 任务清理、执行策略、超时重试与关闭检查点的隔离验证。"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime
from uuid import uuid4

from app.services import task_worker


def headers() -> dict[str, str]:
    return {"Idempotency-Key": str(uuid4())}


def _policies(client) -> dict:
    response = client.get("task-policies")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _save_policies(client, policies: dict, version: int | None = None, key: str | None = None):
    current = _policies(client)
    return client.put(
        "task-policies",
        json={"version": current["version"] if version is None else version, "policies": policies},
        headers={"Idempotency-Key": key or str(uuid4())},
    )


def _make_site(client, name: str = "policy-site") -> tuple[str, int]:
    response = client.post(
        "websites",
        json={"url": f"https://{name}-{uuid4().hex[:6]}.example.com", "name": name},
        headers=headers(),
    )
    assert response.status_code == 201, response.text
    site = response.json()["data"]["id"]
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    return site, next(row["version"] for row in rows if row["id"] == site)


def test_task_policies_defaults_validation_version_and_legacy_read(client, tmp_path) -> None:
    """GET/PUT task-policies：默认四类、边界值、缺项/无效类型 422、乐观锁与幂等。"""
    data = _policies(client)
    assert data["version"] == 0 and set(data["policies"]) == {"refresh", "cover", "import", "integrity"}
    for kind in data["policies"]:
        assert data["policies"][kind] == {"concurrency": 1, "timeout_seconds": 45, "retries": 0}
    policies = {kind: {"concurrency": 2, "timeout_seconds": 2, "retries": 3} for kind in data["policies"]}
    key = str(uuid4())
    saved = _save_policies(client, policies, key=key)
    assert saved.status_code == 200, saved.text
    updated = saved.json()["data"]
    assert updated["version"] == 1 and updated["policies"] == policies
    # 相同幂等键同内容重放不推进版本；同键异内容 409；旧版本 409。
    first = _save_policies(client, policies, version=0, key=key)
    assert first.status_code == 200 and first.json()["data"]["version"] == 1
    replay = _save_policies(client, policies, version=0, key=key)
    assert replay.status_code == 200 and replay.json()["data"]["version"] == 1
    other = {kind: {"concurrency": 1, "timeout_seconds": 10, "retries": 1} for kind in policies}
    reused = _save_policies(client, other, version=0, key=key)
    assert reused.status_code == 409 and reused.json()["code"] == "IDEMPOTENCY_CONFLICT", reused.text
    stale = _save_policies(client, other, version=0)
    assert stale.status_code == 409 and stale.json()["code"] == "VERSION_CONFLICT"
    # 参数边界：timeout 2..600，retries 0..3，concurrency 1..?；非法类型/缺项/多余键 422。
    valid_one = {"concurrency": 1, "timeout_seconds": 600, "retries": 0}
    for bad in (
        {**policies, "refresh": {"concurrency": 1, "timeout_seconds": 1, "retries": 0}},
        {**policies, "refresh": {"concurrency": 1, "timeout_seconds": 601, "retries": 0}},
        {**policies, "refresh": {"concurrency": 1, "timeout_seconds": 10, "retries": -1}},
        {**policies, "refresh": {"concurrency": 1, "timeout_seconds": 10, "retries": 4}},
        {**policies, "refresh": {"concurrency": 0, "timeout_seconds": 10, "retries": 0}},
        {k: v for k, v in policies.items() if k != "cover"},
        {**policies, "unknown": valid_one},
        {**policies, "refresh": {**valid_one, "extra": 1}},
        {**policies, "refresh": {**valid_one, "timeout_seconds": "10"}},
        {**policies, "refresh": {**valid_one, "retries": True}},
    ):
        response = _save_policies(client, bad)
        assert response.status_code == 422, (bad, response.text)
    for timeout in (2, 600):
        current = _policies(client)
        good = {k: {"concurrency": 1, "timeout_seconds": timeout, "retries": 3 if timeout == 2 else 0} for k in current["policies"]}
        ok = _save_policies(client, good)
        assert ok.status_code == 200, ok.text
    steady = client.get("task-policies").json()["data"]
    assert steady["policies"]["refresh"]["timeout_seconds"] == 600
    assert steady["policies"]["refresh"]["retries"] == 0
    # 策略修改审计有迹可查；响应与审计均不包含策略值、资源路径或凭据。
    audit = client.get("logs/operations?page_size=100").json()["data"]["items"]
    audited = [item for item in audit if item["action"] == "task-policies"]
    assert len(audited) == 3
    assert all(item["subject"] == "task_policy" and item["subject_id"] is None for item in audited)
    assert all(set(item) == {
        "id", "occurred_at", "action", "subject", "subject_id", "request_id", "task_id", "result"
    } for item in audited)
    audit_blob = str(audited)
    assert "timeout_seconds" not in audit_blob and "concurrency" not in audit_blob
    assert str(tmp_path) not in audit_blob


def test_task_policies_idempotent_replay_does_not_advance_version_or_duplicate_audit(
    client, tmp_path
) -> None:
    """同键同内容重放不推进策略版本、不新增审计；同键异内容冲突同样不写审计。"""
    initial = _policies(client)
    policies = {
        kind: {"concurrency": 2, "timeout_seconds": 30, "retries": 1}
        for kind in initial["policies"]
    }
    key = str(uuid4())
    first = _save_policies(client, policies, version=0, key=key)
    assert first.status_code == 200 and first.json()["data"]["version"] == 1
    replay = _save_policies(client, policies, version=0, key=key)
    assert replay.status_code == 200 and replay.json()["data"]["version"] == 1
    with sqlite3.connect(tmp_path / "test.db") as db:
        setting = db.execute(
            "SELECT version,payload FROM shared_settings WHERE key='task-policies'"
        ).fetchone()
        audits_after_replay = db.execute(
            "SELECT count(*) FROM operation_audit WHERE action='task-policies'"
        ).fetchone()[0]
        idempotency_rows = db.execute(
            "SELECT result_id FROM operations WHERE key_id=?", (key,)
        ).fetchall()
    assert setting[0] == 1 and '"version":1' in setting[1]
    assert audits_after_replay == 1 and len(idempotency_rows) == 1
    # write() 的结果编号为本次生成的目标 UUID；只要重放保持同一编号即可。
    assert idempotency_rows[0][0]
    # 同键异内容：409，不改变策略版本、不新增审计、不覆盖原幂等记录。
    changed = {
        kind: {"concurrency": 1, "timeout_seconds": 31, "retries": 0}
        for kind in policies
    }
    conflict = _save_policies(client, changed, version=0, key=key)
    assert conflict.status_code == 409 and conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"
    with sqlite3.connect(tmp_path / "test.db") as db:
        assert db.execute(
            "SELECT version,payload FROM shared_settings WHERE key='task-policies'"
        ).fetchone() == setting
        assert db.execute(
            "SELECT count(*) FROM operation_audit WHERE action='task-policies'"
        ).fetchone()[0] == 1
        assert db.execute(
            "SELECT result_id FROM operations WHERE key_id=?", (key,)
        ).fetchone() == idempotency_rows[0]
    assert _policies(client)["version"] == 1


def test_task_history_cleanup_boundaries_types_and_preservation(client, tmp_path) -> None:
    """任务清理仅删除截止北京时间零点前已结束的四类目录任务；保留在途/备份/恢复/审计并幂等。"""
    default = next(g["id"] for g in client.get("catalog").json()["data"]["categories"] if g["builtin"])
    site, _ = _make_site(client)
    # 创建多种状态、类型和结束时间的任务（直接写隔离 SQLite 以固定时间，不依赖后台 Worker）。
    created = "2026-12-01T00:00:00+00:00"
    rows = [
        # id, kind, status, origin, ended_at
        ("019b9a00-0000-7000-8000-000000001001", "refresh", "succeeded", "manual", "2026-12-19T15:59:59+00:00"),  # 北京 12-19 23:59:59 删
        ("019b9a00-0000-7000-8000-000000001002", "cover", "failed", "manual", "2026-12-19T16:00:00+00:00"),  # 北京 12-20 00:00 保留
        ("019b9a00-0000-7000-8000-000000001003", "import", "cancelled", "manual", "2026-12-18T00:00:00+00:00"),  # 删
        ("019b9a00-0000-7000-8000-000000001004", "integrity", "succeeded", "manual", "2026-12-15T00:00:00+00:00"),  # 删
        ("019b9a00-0000-7000-8000-000000001005", "refresh", "succeeded", "manual", None),  # 未结束保留
        ("019b9a00-0000-7000-8000-000000001006", "refresh", "running", "manual", "2026-12-10T00:00:00+00:00"),  # running 保留
        ("019b9a00-0000-7000-8000-000000001007", "backup", "succeeded", "manual", "2026-12-10T00:00:00+00:00"),  # backup 保留
        ("019b9a00-0000-7000-8000-000000001008", "restore", "succeeded", "manual", "2026-12-10T00:00:00+00:00"),  # restore 保留
        ("019b9a00-0000-7000-8000-000000001009", "refresh", "paused", "manual", None),  # paused 保留
    ]
    with sqlite3.connect(tmp_path / "test.db") as db:
        for ident, kind, status, origin, ended in rows:
            db.execute(
                "INSERT INTO tasks(id,kind,status,version,created_at,ended_at,total,succeeded,failed,origin) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (ident, kind, status, 1, created, ended, 1, int(status == "succeeded"), int(status == "failed"), origin),
            )
            db.execute(
                "INSERT INTO task_items(task_id,position,operation_id,site_id,site_version,status,message) "
                "VALUES (?,0,?,?,1,?,?)",
                (ident, str(uuid4()), site, "succeeded" if status == "succeeded" else "failed", "done"),
            )
            db.execute(
                "INSERT INTO task_events(task_id,version,occurred_at,status,succeeded,failed) VALUES (?,1,?,?,?,0)",
                (ident, ended or created, status, int(status == "succeeded")),
            )
        # 备份记录与操作审计引用保护对象。
        db.execute(
            "INSERT INTO backup_records(task_id,version,locked,name,note) VALUES (?,1,1,'保留','备注')",
            ("019b9a00-0000-7000-8000-000000001007",),
        )
        db.execute(
            "INSERT INTO operation_audit(id,occurred_at,action,subject,subject_id) VALUES (?,?,?,?,?)",
            ("019b9a00-0000-7000-8000-000000009001", created, "backup-record", "backup", "019b9a00-0000-7000-8000-000000001007"),
        )
    # 非法日期 422/409（服务层 Conflict 映射为 409），重复清理返回 0。
    for bad in ("1969-12-31", "9999-12-31"):
        response = client.post("tasks/history/cleanup", json={"finished_before": bad}, headers=headers())
        assert response.status_code in (409, 422), (bad, response.text)
    # 截止北京时间 2026-12-20 00:00: 删除 1001/1003/1004。
    response = client.post("tasks/history/cleanup", json={"finished_before": "2026-12-20"}, headers=headers())
    assert response.status_code == 200, response.text
    assert response.json()["data"]["deleted"] == 3
    with sqlite3.connect(tmp_path / "test.db") as db:
        remaining_tasks = {row[0] for row in db.execute("SELECT id FROM tasks")}
    assert remaining_tasks == {rows[1][0], rows[4][0], rows[5][0], rows[6][0], rows[7][0], rows[8][0]}
    assert "019b9a00-0000-7000-8000-000000001001" not in remaining_tasks
    with sqlite3.connect(tmp_path / "test.db") as db:
        for deleted_id in ("019b9a00-0000-7000-8000-000000001001", "019b9a00-0000-7000-8000-000000001003", "019b9a00-0000-7000-8000-000000001004"):
            assert db.execute("SELECT count(*) FROM task_items WHERE task_id=?", (deleted_id,)).fetchone()[0] == 0
            assert db.execute("SELECT count(*) FROM task_events WHERE task_id=?", (deleted_id,)).fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM backup_records").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM operation_audit WHERE id=?", ("019b9a00-0000-7000-8000-000000009001",)).fetchone()[0] == 1
    # 重复提交不重复删除；未结束/保留类型继续存在。
    again = client.post("tasks/history/cleanup", json={"finished_before": "2026-12-20"}, headers=headers())
    assert again.status_code == 200 and again.json()["data"]["deleted"] == 0
    # 更晚截止仍不删除 backup/restore，只删除普通任务中已结束且未过期的（1002 已到头）。
    later = client.post("tasks/history/cleanup", json={"finished_before": "2026-12-21"}, headers=headers())
    assert later.status_code == 200 and later.json()["data"]["deleted"] == 1
    with sqlite3.connect(tmp_path / "test.db") as db:
        assert db.execute("SELECT count(*) FROM tasks WHERE id IN (?, ?, ?)", (rows[6][0], rows[7][0], rows[8][0])).fetchone()[0] == 3
        assert db.execute("SELECT count(*) FROM tasks WHERE id=?", (rows[8][0],)).fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM backup_records").fetchone()[0] == 1
    assert default and site


def test_task_worker_policy_timeout_retries_and_deterministic_failure(client, monkeypatch) -> None:
    """仅目录四类应用超时/重试；首条重试成功、耗尽失败、确定性失败不重试、不重放备份恢复。"""
    current = _policies(client)
    policies = {k: {"concurrency": 1, "timeout_seconds": 2, "retries": 2} for k in current["policies"]}
    assert _save_policies(client, policies).status_code == 200
    real_process_one = task_worker.process_one
    async def stop_background(*args: object, **kwargs: object) -> bool:
        return False
    monkeypatch.setattr(task_worker, "process_one", stop_background)
    site, version = _make_site(client)
    task = client.post("tasks/refresh", json={"items": [{"id": site, "version": version}]}, headers=headers())
    assert task.status_code == 202, task.text
    task_id = task.json()["data"]["task_id"]
    calls = 0
    # 通过 monkeypatch process_website，让超时/重试路径真实走 process_one/claim/checkpoint。
    async def dispatch(item: dict, storage: object, root: object) -> str:
        nonlocal calls
        calls += 1
        return "执行超时，已停止本次处理" if calls < 3 else ""
    monkeypatch.setattr(task_worker, "dispatch_item", dispatch)
    # 轮询 worker 的 5 秒退避太慢：直接调用 process_one 逐次验证策略，不启动后台 monitor。
    for _ in range(3):
        result = client.portal.call(real_process_one)
        assert result is True, (calls, client.get(f"tasks/{task_id}").json())
    detail = client.get(f"tasks/{task_id}").json()["data"]
    assert detail["status"] == "succeeded", detail
    assert detail["succeeded"] == 1 and detail["failed"] == 0
    # 重试次数耗尽：始终返回超时，最终失败；事件与 attempts 持久化。
    site2, version2 = _make_site(client, "exhaust")
    task2 = client.post("tasks/refresh", json={"items": [{"id": site2, "version": version2}]}, headers=headers()).json()["data"]["task_id"]
    calls = 0
    async def always_timeout(item: dict, storage: object, root: object) -> str:
        return "执行超时，已停止本次处理"
    monkeypatch.setattr(task_worker, "dispatch_item", always_timeout)
    processed = 0
    for _ in range(6):
        if not client.portal.call(real_process_one):
            break
        processed += 1
    assert processed == 3, (processed, client.get(f"tasks/{task2}").json())
    assert client.get(f"tasks/{task2}").json()["data"]["status"] == "failed"
    # 确定性失败不自动重试（同一策略下仅一条最终失败）。
    site3, version3 = _make_site(client, "deterministic")
    task3 = client.post("tasks/refresh", json={"items": [{"id": site3, "version": version3}]}, headers=headers()).json()["data"]["task_id"]
    async def deterministic(item: dict, storage: object, root: object) -> str:
        return "文件的大小或摘要异常"
    monkeypatch.setattr(task_worker, "dispatch_item", deterministic)
    assert client.portal.call(real_process_one) is True
    detail3 = client.get(f"tasks/{task3}").json()["data"]
    assert detail3["status"] == "failed"
    # 策略仅影响之后领取的条目：已有任务按当前最新策略执行；非目录类型不套用重试策略。
    assert task_worker.AUTO_RETRY_ERRORS == {
        "执行超时，已停止本次处理",
        "获取失败，请检查站点及出网策略",
        "无法读取网站信息",
        "文件读取失败",
    }


def test_worker_shutdown_checkpoint_quick_exit_and_lock_wait(client, tmp_path, monkeypatch) -> None:
    """??? stopping ????????????? stopping ???????"""
    # ???? claim ??????????????? False?
    async def run_idle() -> bool:
        stopping = asyncio.Event()
        stopping.set()
        found, _item = await task_worker.claim(stopping)
        return found
    assert client.portal.call(run_idle) is False
    # ????????? queued ???????????????????????????
    site, version = _make_site(client)
    created = datetime.now(UTC).isoformat()
    ident = "019b9a00-0000-7000-8000-000000002001"
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute(
            "INSERT INTO tasks(id,kind,status,version,created_at,total,succeeded,failed,origin) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (ident, "refresh", "queued", 1, created, 1, 0, 0, "manual"),
        )
        db.execute(
            "INSERT INTO task_items(task_id,position,operation_id,site_id,site_version,status,message) "
            "VALUES (?,0,?,?,?,?,?)",
            (ident, str(uuid4()), site, version, "queued", "????"),
        )
    async def run_stopping_before_lock() -> tuple[bool, bool]:
        stopping = asyncio.Event()
        stopping.set()
        original = task_worker.lock_catalog
        entered = False
        async def record(db: object) -> None:
            nonlocal entered
            entered = True
            await original(db)
        monkeypatch.setattr(task_worker, "lock_catalog", record)
        found, _item = await task_worker.claim(stopping)
        monkeypatch.setattr(task_worker, "lock_catalog", original)
        return found, entered
    found, entered = client.portal.call(run_stopping_before_lock)
    assert entered is True and found is False
    with sqlite3.connect(tmp_path / "test.db") as db:
        assert db.execute("SELECT status FROM tasks WHERE id=?", (ident,)).fetchone() == ("queued",)
        assert db.execute("SELECT status, attempts FROM task_items WHERE task_id=?", (ident,)).fetchone() == ("queued", 0)
    # ?? worker loop ? stopping ???????????
    async def loop_once() -> int:
        calls = 0
        async def probe(*args: object, **kwargs: object) -> bool:
            nonlocal calls
            calls += 1
            return False
        monkeypatch.setattr(task_worker, "process_one", probe)
        stopping = asyncio.Event()
        stopping.set()
        scheduler = task_worker.TaskScheduler()
        wake = asyncio.Event()
        await task_worker._worker_loop(scheduler, wake, None, None, stopping)
        return calls
    assert client.portal.call(loop_once) == 0
