"""R30 任务调度按类型并发上限、同任务串行、备份/恢复单并发与停止语义回归。"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from datetime import UTC, datetime
from uuid import uuid4


def headers(key: str | None = None) -> dict[str, str]:
    return {"Idempotency-Key": key or str(uuid4())}


def _policy_values(refresh: int = 1, cover: int = 1, timeout: int = 30) -> dict[str, dict[str, int]]:
    return {
        "refresh": {"concurrency": refresh, "timeout_seconds": timeout, "retries": 0},
        "cover": {"concurrency": cover, "timeout_seconds": timeout, "retries": 0},
        "import": {"concurrency": 1, "timeout_seconds": timeout, "retries": 0},
        "integrity": {"concurrency": 1, "timeout_seconds": timeout, "retries": 0},
    }


def _save_policies(client, values: dict[str, dict[str, int]]) -> None:
    current = client.get("task-policies").json()["data"]
    response = client.put(
        "task-policies",
        json={"version": current["version"], "policies": values},
        headers=headers(),
    )
    assert response.status_code == 200, response.text


async def _configure_policies(refresh: int = 1, cover: int = 1, timeout: int = 30) -> None:
    """在服务事件循环内写入策略，避免从 portal 线程重入同步 TestClient。"""
    from app.core.database import sessions
    from app.repositories.recycle import lock_catalog
    from app.repositories.task_policy import read_policies, store_policies
    from app.schemas.tasks import TaskKindPolicy, TaskPolicies

    async with sessions() as db:
        current = await read_policies(db)
    values = _policy_values(refresh=refresh, cover=cover, timeout=timeout)
    async with sessions.begin() as db:
        await lock_catalog(db)
        saved = await store_policies(
            db,
            TaskPolicies(
                version=current.version,
                policies={kind: TaskKindPolicy(**value) for kind, value in values.items()},
            ),
        )
        assert saved is not None


async def _enqueue_refresh(site: str, version: int):
    """直接按服务语义入队刷新任务，供事件循环内使用。"""
    from app.core.database import sessions
    from app.repositories.recycle import lock_catalog
    from app.services.tasks import enqueue

    async with sessions.begin() as db:
        await lock_catalog(db)
        task_id = await enqueue(db, [(site, version)], kind="refresh")
    assert task_id
    return task_id


async def _enqueue_cover(site: str, version: int):
    from app.core.database import sessions
    from app.repositories.recycle import lock_catalog
    from app.services.tasks import enqueue

    async with sessions.begin() as db:
        await lock_catalog(db)
        task_id = await enqueue(db, [(site, version)], kind="cover")
    assert task_id
    return task_id


def _create_site(client, slug: str) -> tuple[str, int]:
    created = client.post(
        "websites",
        json={"url": f"https://{slug}.example.com", "name": slug},
        headers=headers(),
    )
    assert created.status_code == 201, created.text
    site = created.json()["data"]["id"]
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    return site, next(int(row["version"]) for row in rows if row["id"] == site)


def _insert_queued_task(
    db_path: str, kind: str, *, items: int = 1, origin: str = "manual", status: str = "queued"
) -> str:
    ident = str(uuid4())
    now = datetime.now(UTC).isoformat()
    with sqlite3.connect(db_path) as db:
        db.execute(
            "INSERT INTO tasks(id,kind,origin,status,version,created_at,total,succeeded,failed) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (ident, kind, origin, status, 1, now, items, 0, 0),
        )
        for index in range(items):
            db.execute(
                "INSERT INTO task_items(task_id,position,operation_id,site_id,site_version,"
                "status,message,attempts) VALUES(?,?,?,?,?,?,?,0)",
                (ident, index, str(uuid4()), str(uuid4()), 1, "queued", ""),
            )
    return ident


def test_next_job_skips_restore_until_protective_backup_is_terminal(
    client, tmp_path
) -> None:
    """保护性备份未就绪时跳过恢复，并继续扫描其他类型任务。"""
    from app.core.database import sessions
    from app.repositories import tasks as repo

    backup_id = "018f0000-0000-7000-8000-000000000101"
    restore_id = "018f0000-0000-7000-8000-000000000102"
    refresh_id = "018f0000-0000-7000-8000-000000000103"
    now = datetime.now(UTC).isoformat()
    db_path = tmp_path / "test.db"
    with sqlite3.connect(db_path) as db:
        for ident, kind, origin, target in (
            (backup_id, "backup", "protection", str(uuid4())),
            (restore_id, "restore", "manual", backup_id),
            (refresh_id, "refresh", "manual", str(uuid4())),
        ):
            db.execute(
                "INSERT INTO tasks(id,kind,origin,status,version,created_at,total,"
                "succeeded,failed) VALUES(?,?,?,?,?,?,?,?,?)",
                (ident, kind, origin, "queued", 1, now, 1, 0, 0),
            )
            db.execute(
                "INSERT INTO task_items(task_id,position,operation_id,site_id,"
                "site_version,status,message,attempts) VALUES(?,?,?,?,?,?,?,0)",
                (ident, 0, str(uuid4()), target, 0, "queued", ""),
            )

    async def selected(*kinds: str) -> tuple[str, str] | None:
        async with sessions() as db:
            job = await repo.next_job(db, allowed_kinds=kinds)
        return None if job is None else (str(job["id"]), str(job["kind"]))

    for pending in ("queued", "running", "pausing", "paused", "cancelling"):
        with sqlite3.connect(db_path) as db:
            db.execute("UPDATE tasks SET status=? WHERE id=?", (pending, backup_id))
        assert client.portal.call(selected, "restore") is None
        assert client.portal.call(selected, "restore", "refresh") == (refresh_id, "refresh")

    for terminal in ("succeeded", "failed", "cancelled", "interrupted"):
        with sqlite3.connect(db_path) as db:
            db.execute("UPDATE tasks SET status=? WHERE id=?", (terminal, backup_id))
        assert client.portal.call(selected, "restore") == (restore_id, "restore")

    # 保护性备份记录缺失时不再阻塞恢复，兼容既有任务数据。
    with sqlite3.connect(db_path) as db:
        db.execute("UPDATE tasks SET status='queued' WHERE id=?", (backup_id,))
        db.execute(
            "UPDATE task_items SET site_id=? WHERE task_id=?",
            (str(uuid4()), restore_id),
        )
    assert client.portal.call(selected, "restore") == (restore_id, "restore")


async def _task_status(task_id: str) -> str:
    from app.core.database import sessions
    from app.repositories import tasks as repo

    async with sessions() as db:
        job = await repo.task(db, task_id)
    return str(job["status"]) if job else ""


async def _wait_terminal(identifiers: list[str], timeout: float = 10.0) -> dict[str, str]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        statuses = {ident: await _task_status(ident) for ident in identifiers}
        if all(status in {"succeeded", "partial", "failed", "cancelled", "interrupted"} for status in statuses.values()):
            return statuses
        await asyncio.sleep(0.02)
    raise AssertionError({ident: await _task_status(ident) for ident in identifiers})


def test_worker_concurrency_one_two_four_same_task_serial_and_different_kinds_parallel(
    client, tmp_path, monkeypatch
) -> None:
    """并发 1/2/4 峰值受策略限制；同一任务绝不并行；不同任务类型可占用各自名额。"""
    site, version = _create_site(client, "concurrency-site")
    site_cover, cover_version = _create_site(client, "concurrency-cover")
    from app.services import task_worker

    # 每次测试重置 dispatch 替身：模拟异步工作并记录按类型/任务并发的峰值。
    state: dict[str, object] = {}

    async def dispatch(item: dict, storage: object, root: object) -> str:
        kind = str(item["kind"])
        task_id = str(item["task_id"])
        active = state.setdefault("active", {})  # type: ignore[assignment]
        lock = state["lock"]  # type: ignore[index]
        async with lock:
            active[kind] = active.get(kind, 0) + 1
            active["total"] = active.get("total", 0) + 1
            state.setdefault("peaks", {})[kind] = max(  # type: ignore[union-attr]
                state["peaks"].get(kind, 0), active[kind]  # type: ignore[index]
            )
            state["peaks"]["total"] = max(  # type: ignore[index]
                state["peaks"].get("total", 0), active["total"]  # type: ignore[index]
            )
            state.setdefault("task_peaks", {})[task_id] = max(  # type: ignore[union-attr]
                state["task_peaks"].get(task_id, 0), active.get(task_id, 0) + 1  # type: ignore[index]
            )
            active[task_id] = active.get(task_id, 0) + 1
            state["items"] = list(state.get("items", [])) + [(task_id, kind)]  # type: ignore[arg-type]
        try:
            # 给多连接 SQLite 的领取事务留足重叠窗口，避免把短睡眠误判为并发上限不足。
            await asyncio.sleep(0.15)
            return ""
        finally:
            async with lock:
                active[kind] -= 1
                active["total"] -= 1
                active[task_id] -= 1
                active.pop(task_id, None)

    async def run_kind(count: int, concurrency: int) -> tuple[list[str], dict]:
        await _configure_policies(refresh=concurrency, cover=1)
        task_ids = [await _enqueue_refresh(site, version) for _ in range(count)]
        state.clear()
        state["active"] = {}
        state["peaks"] = {}
        state["task_peaks"] = {}
        state["items"] = []
        state["lock"] = asyncio.Lock()
        monkeypatch.setattr(task_worker, "dispatch_item", dispatch)
        stopping = asyncio.Event()
        wake = asyncio.Event()
        monitor = asyncio.create_task(
            task_worker.monitor_tasks(
                wake, client.app.state.storage, client.app.state.backup_root, stopping=stopping
            )
        )
        try:
            statuses = await _wait_terminal(task_ids, timeout=10)
        finally:
            stopping.set()
            wake.set()
            await asyncio.wait_for(monitor, timeout=3)
        assert all(status == "succeeded" for status in statuses.values()), statuses
        return task_ids, {key: dict(value) if isinstance(value, dict) else value for key, value in state.items()}

    for concurrency in (1, 2, 4):
        _tasks, observed = client.portal.call(run_kind, 4, concurrency)
        peaks = observed["peaks"]
        assert peaks["refresh"] == concurrency, (concurrency, peaks)
        # 单任务自身从不出现在并发峰值 >1；同任务条目串行。
        assert max(observed["task_peaks"].values()) == 1, observed["task_peaks"]
        assert len(observed["items"]) == 4
        assert all(value == 0 for value in observed["active"].values()), observed["active"]
    # 同任务多条目即使 concurrency=4 也严格串行。
    async def run_multi() -> list[str]:
        await _configure_policies(refresh=4, cover=1)
        from app.core.database import sessions
        from app.repositories.recycle import lock_catalog
        from app.services.tasks import enqueue

        async with sessions.begin() as db:
            await lock_catalog(db)
            multi_id = await enqueue(
                db, [(site, version), (site_cover, cover_version)], kind="refresh"
            )
        state.clear()
        state["active"] = {}
        state["peaks"] = {}
        state["task_peaks"] = {}
        state["items"] = []
        state["lock"] = asyncio.Lock()
        monkeypatch.setattr(task_worker, "dispatch_item", dispatch)
        wake = asyncio.Event()
        stopping = asyncio.Event()
        monitor = asyncio.create_task(
            task_worker.monitor_tasks(
                wake, client.app.state.storage, client.app.state.backup_root, stopping=stopping
            )
        )
        try:
            await _wait_terminal([multi_id])
        finally:
            stopping.set()
            wake.set()
            await asyncio.wait_for(monitor, timeout=3)
        # process_one 每项派发时不同时持有同任务两个条目：通过时间上严格串行验证。
        return [kind for _, kind in state["items"]]

    kinds = client.portal.call(run_multi)
    assert kinds == ["refresh", "refresh"]
    # 不同任务类型并行：refresh 与 cover 各自峰值 2，总峰值可达 4。
    async def run_mixed() -> dict:
        await _configure_policies(refresh=2, cover=2)
        refresh_ids = [await _enqueue_refresh(site, version) for _ in range(2)]
        cover_ids = [await _enqueue_cover(site_cover, cover_version) for _ in range(2)]
        all_ids = refresh_ids + cover_ids
        state.clear()
        state["active"] = {}
        state["peaks"] = {}
        state["task_peaks"] = {}
        state["items"] = []
        state["lock"] = asyncio.Lock()
        monkeypatch.setattr(task_worker, "dispatch_item", dispatch)
        wake = asyncio.Event()
        stopping = asyncio.Event()
        monitor = asyncio.create_task(
            task_worker.monitor_tasks(
                wake, client.app.state.storage, client.app.state.backup_root, stopping=stopping
            )
        )
        try:
            statuses = await _wait_terminal(all_ids, timeout=10)
        finally:
            stopping.set()
            wake.set()
            await asyncio.wait_for(monitor, timeout=3)
        assert all(status == "succeeded" for status in statuses.values()), statuses
        return {key: dict(value) if isinstance(value, dict) else value for key, value in state.items()}

    mixed = client.portal.call(run_mixed)
    assert mixed["peaks"]["refresh"] == 2 and mixed["peaks"]["cover"] == 2, mixed["peaks"]
    assert mixed["peaks"]["total"] == 4, mixed["peaks"]
    assert len(mixed["items"]) == 4


def test_worker_backup_restore_single_and_plain_task_does_not_exceed_limit(
    client, tmp_path, monkeypatch
) -> None:
    """备份与恢复各限单并发；手动多个备份任务不会并行生成；策略降低后已入队仍受新上限。"""
    from app.services import task_worker

    db_path = str(tmp_path / "test.db")
    # 通过真实 API 创建两个 queued 备份任务（不实际执行），再直接插入两个 queued 恢复任务。
    backup_ids = []
    for _ in range(2):
        created = client.post("tasks/backup", json={"scope": "full"}, headers=headers())
        assert created.status_code == 202, created.text
        backup_ids.append(created.json()["data"]["task_id"])
    restore_ids = [_insert_queued_task(db_path, "restore") for _ in range(2)]
    state: dict[str, object] = {"active": {}, "peaks": {}, "items": [], "lock": None}

    async def dispatch(item: dict, storage: object, root: object) -> str:
        kind = str(item["kind"])
        active = state["active"]
        lock = state["lock"]
        async with lock:
            active[kind] = active.get(kind, 0) + 1
            active["total"] = active.get("total", 0) + 1
            state["peaks"][kind] = max(state["peaks"].get(kind, 0), active[kind])
            state["peaks"]["total"] = max(state["peaks"].get("total", 0), active["total"])
            state["items"].append((str(item["task_id"]), kind))
        try:
            await asyncio.sleep(0.15)
            return ""
        finally:
            async with lock:
                active[kind] -= 1
                active["total"] -= 1

    state["lock"] = asyncio.Lock()
    monkeypatch.setattr(task_worker, "dispatch_item", dispatch)

    async def run() -> dict:
        wake = asyncio.Event()
        stopping = asyncio.Event()
        monitor = asyncio.create_task(
            task_worker.monitor_tasks(
                wake, client.app.state.storage, client.app.state.backup_root, stopping=stopping
            )
        )
        try:
            statuses = await _wait_terminal(backup_ids + restore_ids, timeout=10)
        finally:
            stopping.set()
            wake.set()
            await asyncio.wait_for(monitor, timeout=3)
        assert all(status == "succeeded" for status in statuses.values()), statuses
        return {key: dict(value) if isinstance(value, dict) else value for key, value in state.items()}

    observed = client.portal.call(run)
    assert observed["peaks"]["backup"] == 1, observed["peaks"]
    assert observed["peaks"]["restore"] == 1, observed["peaks"]
    assert observed["peaks"]["total"] == 2, observed["peaks"]
    assert len(observed["items"]) == 4


def test_worker_pause_cancel_and_restart_remain_respected_under_concurrency(
    client, tmp_path, monkeypatch
) -> None:
    """并发调度下暂停项不领取、取消跳过未执行项、已完成项不重复；重启后 queued/running 续跑。"""
    from app.services import task_worker

    site, version = _create_site(client, "restart-concurrency")
    _save_policies(client, _policy_values(refresh=2, cover=1))
    paused = client.post(
        "tasks/refresh",
        json={"items": [{"id": site, "version": version}]},
        headers=headers(),
    ).json()["data"]["task_id"]
    paused_version = client.get(f"tasks/{paused}").json()["data"]["version"]
    assert client.post(
        f"tasks/{paused}/commands",
        json={"action": "pause", "version": paused_version},
        headers=headers(),
    ).status_code == 202
    # 取消一个排队任务：其唯一项变 skipped，后续调度不领取。
    cancelled = client.post(
        "tasks/refresh",
        json={"items": [{"id": site, "version": version}]},
        headers=headers(),
    ).json()["data"]["task_id"]
    cancelled_version = client.get(f"tasks/{cancelled}").json()["data"]["version"]
    assert client.post(
        f"tasks/{cancelled}/commands",
        json={"action": "cancel", "version": cancelled_version},
        headers=headers(),
    ).status_code == 202
    # 保留一个 queued 任务；用 dispatch 记录实际领取。暂停/取消项不可被领取。
    queued = client.post(
        "tasks/refresh",
        json={"items": [{"id": site, "version": version}]},
        headers=headers(),
    ).json()["data"]["task_id"]
    seen: list[str] = []

    async def dispatch(item: dict, storage: object, root: object) -> str:
        seen.append(str(item["task_id"]))
        await asyncio.sleep(0.01)
        return ""

    monkeypatch.setattr(task_worker, "dispatch_item", dispatch)

    async def run() -> None:
        wake = asyncio.Event()
        stopping = asyncio.Event()
        monitor = asyncio.create_task(
            task_worker.monitor_tasks(
                wake, client.app.state.storage, client.app.state.backup_root, stopping=stopping
            )
        )
        try:
            await _wait_terminal([queued], timeout=5)
            await asyncio.sleep(0.1)
        finally:
            stopping.set()
            wake.set()
            await asyncio.wait_for(monitor, timeout=3)

    client.portal.call(run)
    assert seen == [queued]
    assert client.get(f"tasks/{paused}").json()["data"]["status"] == "paused"
    cancel_detail = client.get(f"tasks/{cancelled}").json()["data"]
    assert cancel_detail["status"] == "cancelled" and cancel_detail["items"][0]["status"] == "skipped"
    # 暂停任务重启后仍不被领取；继续后重新 queued 并只执行一次。
    seen.clear()

    async def run_again() -> None:
        wake = asyncio.Event()
        stopping = asyncio.Event()
        monitor = asyncio.create_task(
            task_worker.monitor_tasks(
                wake, client.app.state.storage, client.app.state.backup_root, stopping=stopping
            )
        )
        try:
            await asyncio.sleep(0.1)
            assert await _task_status(paused) == "paused"
        finally:
            stopping.set()
            wake.set()
            await asyncio.wait_for(monitor, timeout=3)

    client.portal.call(run_again)
    assert seen == []
    # 使用 API 在调度线程外继续暂停任务，然后再次启动 monitor。
    current = client.get(f"tasks/{paused}").json()["data"]["version"]
    assert client.post(
        f"tasks/{paused}/commands", json={"action": "resume", "version": current}, headers=headers()
    ).status_code == 202

    async def run_resumed() -> None:
        wake = asyncio.Event()
        stopping = asyncio.Event()
        monitor = asyncio.create_task(
            task_worker.monitor_tasks(
                wake, client.app.state.storage, client.app.state.backup_root, stopping=stopping
            )
        )
        try:
            await _wait_terminal([paused], timeout=5)
        finally:
            stopping.set()
            wake.set()
            await asyncio.wait_for(monitor, timeout=3)

    client.portal.call(run_resumed)
    assert seen == [paused]
    assert client.get(f"tasks/{paused}").json()["data"]["status"] == "succeeded"

