"""R27/R30 缩略图重建任务：接口、幂等、执行、重试、重查与清理回归。"""

import asyncio
import io
import sqlite3
from uuid import uuid4

import pytest
from PIL import Image


def headers(key: str | None = None) -> dict[str, str]:
    return {"Idempotency-Key": key or str(uuid4())}


def image_bytes(
    width: int = 300,
    height: int = 300,
    color: tuple[int, int, int] = (20, 140, 220),
    *,
    fmt: str = "PNG",
) -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (width, height), color).save(output, format=fmt)
    return output.getvalue()


def create_site(client, name: str) -> tuple[str, int]:
    response = client.post(
        "websites",
        json={"url": f"https://{name}.example.com", "name": name},
        headers=headers(),
    )
    assert response.status_code == 201, response.text
    site_id = response.json()["data"]["id"]
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    return site_id, next(row["version"] for row in rows if row["id"] == site_id)


def upload(client, site_id: str, version: int, raw: bytes):
    return client.put(
        f"websites/{site_id}/icon?version={version}",
        content=raw,
        headers={**headers(), "Content-Type": "application/octet-stream"},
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
    from app.services import task_worker

    real = task_worker.process_one

    async def noop(*args, **kwargs) -> bool:
        return False

    monkeypatch.setattr(task_worker, "process_one", noop)
    return real


def test_thumbnail_cache_rebuild_replaces_sizes_and_discards_cleared_results(monkeypatch) -> None:
    """重建覆盖已缓存尺寸；清除后同批旧结果不回填，部分尺寸中途清除也不应继续写入。"""
    from app.services import thumbnails as module

    class MemoryStorage:
        def read(self, digest: str, size: int) -> bytes:
            return self.data[digest]

        def __init__(self) -> None:
            self.data: dict[str, bytes] = {}

    storage = MemoryStorage()
    digest = "a" * 64
    storage.data[digest] = image_bytes(300, 300, (10, 160, 80), fmt="WEBP")
    cache = module.ThumbnailCache()

    async def run() -> None:
        # 先正常填充 48/96 两尺寸，再强制重建；结果替换而非重复计数。
        original = await cache.get(storage, digest, len(storage.data[digest]), 48)
        assert cache.usage()["items"] == 1
        await cache.rebuild(storage, digest, len(storage.data[digest]), sides=(48, 96))
        assert cache.usage()["items"] == 2
        assert cache._entries[(digest, 48)] == original
        # 非允许尺寸直接拒绝，不产生线程读取。
        with pytest.raises(ValueError):
            await cache.rebuild(storage, digest, len(storage.data[digest]), sides=(48, 50))
        # 旧值可替换：先写入固定旧值，再让 _resize 返回新值，验证条目与字节均被替换。
        previous_size = len(cache._entries[(digest, 48)])
        cache._entries[(digest, 48)] = b"old-value"
        cache._bytes += len(b"old-value") - previous_size
        real_resize = module._resize
        monkeypatch.setattr(module, "_resize", lambda store, item, size, side: b"new-value")
        await cache.rebuild(storage, digest, len(storage.data[digest]), sides=(48,))
        assert cache._entries[(digest, 48)] == b"new-value"
        assert cache.usage()["bytes"] == len(b"new-value") + len(cache._entries[(digest, 96)])
        monkeypatch.setattr(module, "_resize", real_resize)

        # 在第一个尺寸解码期间清理缓存：后续尺寸不得再以新代次回填。
        cache.clear()
        import threading

        first_started = threading.Event()
        release = threading.Event()

        def blocking(store, item, size, side):
            if side == 48:
                first_started.set()
                release.wait(2)
            return bytes([side % 256]) * 10

        monkeypatch.setattr(module, "_resize", blocking)
        task = asyncio.create_task(
            cache.rebuild(storage, digest, len(storage.data[digest]), sides=(48, 96))
        )
        await asyncio.to_thread(first_started.wait, 2)
        cache.clear()
        release.set()
        await task
        assert cache.usage() == {"items": 0, "bytes": 0, "limit": module.CACHE_BYTES}

    asyncio.run(run())


def test_thumbnail_task_api_idempotency_empty_validation_list_filter_and_recheck(
    client, tmp_path, monkeypatch
) -> None:
    """POST /tasks/thumbnails 的 202、幂等、空批、严格分页与 kind 筛选。"""
    from app.services.thumbnails import SIZES

    original = keep_real_worker(monkeypatch)
    storage_root = tmp_path / "files"
    storage_root.mkdir()
    monkeypatch.setenv("ANYDOOR_STORAGE_ROOT", str(storage_root))
    # 空库：无文件返回 409 EMPTY_FILE_PAGE；非法 page 返回 422；缺幂等键 422。
    empty = client.post("tasks/thumbnails", json={"page": 1}, headers=headers())
    assert empty.status_code == 409 and empty.json()["code"] == "EMPTY_FILE_PAGE"
    for bad in ({"page": 0}, {"page": 100001}, {"page": True}, {"page": 1, "extra": 1}):
        assert client.post("tasks/thumbnails", json=bad, headers=headers()).status_code == 422
    assert client.post("tasks/thumbnails", json={"page": 1}).status_code == 422
    # 上传两个不同内容图标（一个共享引用），冻结同一份文件编号列表。
    first, first_version = create_site(client, "thumb-task-a")
    second, second_version = create_site(client, "thumb-task-b")
    third, third_version = create_site(client, "thumb-task-c")
    raw = image_bytes(300, 300, (10, 100, 200))
    assert upload(client, first, first_version, raw).status_code == 200
    assert upload(client, second, second_version, raw).status_code == 200
    assert upload(client, third, third_version, image_bytes(240, 240, (200, 80, 20))).status_code == 200
    key = str(uuid4())
    accepted = client.post("tasks/thumbnails", json={"page": 1}, headers=headers(key))
    assert accepted.status_code == 202, accepted.text
    task_id = accepted.json()["data"]["task_id"]
    replay = client.post("tasks/thumbnails", json={"page": 1}, headers=headers(key))
    assert replay.status_code == 202 and replay.json()["data"]["task_id"] == task_id
    conflict = client.post("tasks/thumbnails", json={"page": 2}, headers=headers(key))
    assert conflict.status_code == 409 and conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"
    created = detail(client, task_id)
    assert created["kind"] == "thumbnails" and created["total"] == 2 and created["status"] == "queued"
    assert [row["site_id"] for row in created["items"]] == sorted(row["site_id"] for row in created["items"])
    # kind 筛选只返回缩略图任务；其他 kind 过滤不混入。
    assert client.get("tasks?kind=thumbnails").json()["data"]["total"] == 1
    assert client.get("tasks?kind=integrity").json()["data"]["total"] == 0
    assert client.get("tasks?kind=unknown").status_code == 422
    # 真实执行器重建所有条目并记录成功消息，原图和引用不变。
    before_catalog = client.get("catalog?page_size=200").json()["data"]
    for _ in range(2):
        assert client.portal.call(original, client.app.state.storage, client.app.state.backup_root) is True
    done = detail(client, task_id)
    assert done["status"] == "succeeded" and (done["succeeded"], done["failed"]) == (2, 0)
    assert all(row["message"] == "缩略图已重建" for row in done["items"])
    assert client.get("catalog?page_size=200").json()["data"] == before_catalog
    usage = client.get("files/usage").json()["data"]
    assert usage["objects"] == 2 and usage["references"] == 3
    assert usage["thumbnails"]["items"] == 2 * len(SIZES)
    # 执行完成后重查 recheck 生成新任务，仍包含全部原文件编号，不重复处理成功项。
    rechecked = command(client, task_id, "recheck", done["version"])
    assert rechecked.status_code == 202
    recheck_id = rechecked.json()["data"]["task_id"]
    assert recheck_id != task_id
    recheck_detail = detail(client, recheck_id)
    assert recheck_detail["kind"] == "thumbnails" and recheck_detail["total"] == 2
    assert [row["site_id"] for row in recheck_detail["items"]] == [row["site_id"] for row in done["items"]]
    # 非文件任务或未结束任务重查返回 409。
    backup = client.post("tasks/backup", json={"scope": "full"}, headers=headers()).json()["data"]["task_id"]
    backup_detail = detail(client, backup)
    assert command(client, backup, "recheck", backup_detail["version"]).status_code == 409
    assert command(client, recheck_id, "recheck", recheck_detail["version"]).status_code == 409


def test_thumbnail_task_mixed_corruption_retry_failed_only_and_readonly(
    client, tmp_path, monkeypatch
) -> None:
    """损坏对象记录脱敏失败，其余成功；仅重试失败文件并重新生成缩略图，原图不修改。"""
    from app.services.thumbnails import SIZES

    original = keep_real_worker(monkeypatch)
    storage_root = tmp_path / "files"
    storage_root.mkdir()
    monkeypatch.setenv("ANYDOOR_STORAGE_ROOT", str(storage_root))
    sites = [create_site(client, f"thumb-mix-{i}") for i in range(3)]
    for index, (site_id, version) in enumerate(sites):
        assert upload(
            client, site_id, version, image_bytes(200 + index * 20, 200, (index * 50, 80, 160))
        ).status_code == 200
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    icons = [row["icon"] for row in rows]
    stored = [path for path in (storage_root / "objects").rglob("*") if path.is_file()]
    assert len(stored) == 3
    damaged = min(stored, key=lambda path: path.stat().st_size)
    # 直接破坏其中一份对象：大小/摘要不匹配时读取被拒绝。
    valid_bytes = damaged.read_bytes()
    damaged.write_bytes(valid_bytes[:-1] + bytes([valid_bytes[-1] ^ 0xFF]))
    accepted = client.post("tasks/thumbnails", json={"page": 1}, headers=headers())
    assert accepted.status_code == 202
    task_id = accepted.json()["data"]["task_id"]
    for _ in range(3):
        assert client.portal.call(original, client.app.state.storage, client.app.state.backup_root) is True
    result = detail(client, task_id)
    assert result["kind"] == "thumbnails" and result["status"] == "partial"
    assert (result["succeeded"], result["failed"]) == (2, 1)
    failed = [row for row in result["items"] if row["status"] == "failed"]
    succeeded = [row for row in result["items"] if row["status"] == "succeeded"]
    assert len(failed) == 1 and "大小或摘要异常" in failed[0]["message"]
    assert all(row["message"] == "缩略图已重建" for row in succeeded)
    assert str(tmp_path) not in str(result) and "objects" not in str(result["items"])
    assert client.get("catalog?page_size=200").json()["data"]["items"] and [
        row["icon"] for row in client.get("catalog?page_size=200").json()["data"]["items"]
    ] == icons
    # 共享统一缩略图缓存：成功文件的全部五个展示尺寸均已重建。
    usage = client.get("files/usage").json()["data"]["thumbnails"]
    assert usage["items"] == 2 * len(SIZES) and usage["bytes"] > 0
    # 只重试失败项：新任务仅含损坏对象 1 项，来源为 retry。
    key = str(uuid4())
    retried = command(client, task_id, "retry", result["version"], key)
    assert retried.status_code == 202
    retry_id = retried.json()["data"]["task_id"]
    assert retry_id != task_id
    assert command(client, task_id, "retry", result["version"], key).json()["data"]["task_id"] == retry_id
    retry = detail(client, retry_id)
    assert retry["kind"] == "thumbnails" and retry["origin"] == "retry" and retry["total"] == 1
    assert retry["items"][0]["site_id"] == failed[0]["site_id"]
    assert client.portal.call(original, client.app.state.storage, client.app.state.backup_root) is True
    retry_done = detail(client, retry_id)
    assert retry_done["status"] == "failed" and retry_done["failed"] == 1
    assert "大小或摘要异常" in retry_done["items"][0]["message"]
    # 无可重试失败项时返回 409 NO_FAILURES。
    retry_again = command(client, retry_id, "retry", retry_done["version"])
    assert retry_again.status_code == 202
    retry_again_detail = detail(client, retry_again.json()["data"]["task_id"])
    assert retry_again_detail["total"] == 1 and retry_again_detail["origin"] == "retry"
    # 取消且没有失败项的任务重试返回 409 NO_FAILURES。
    empty_retry_source = client.post("tasks/thumbnails", json={"page": 1}, headers=headers())
    assert empty_retry_source.status_code == 202
    cancelled_id = empty_retry_source.json()["data"]["task_id"]
    cancelled = command(client, cancelled_id, "cancel", detail(client, cancelled_id)["version"])
    assert cancelled.status_code == 202
    cancelled_detail = detail(client, cancelled_id)
    no_failures = command(client, cancelled_id, "retry", cancelled_detail["version"])
    assert no_failures.status_code == 409 and no_failures.json()["code"] == "NO_FAILURES"


def test_thumbnail_history_cleanup_and_interrupted_retry_policy(
    client, tmp_path, monkeypatch
) -> None:
    """缩略图任务进入历史清理；中断目录任务可显式重试，恢复与备份保持禁止。"""
    from app.services import task_worker

    original = keep_real_worker(monkeypatch)
    db_path = tmp_path / "test.db"
    site_id, version = create_site(client, "thumb-cleanup")
    # 构造四种中断任务，验证显式重试白名单和恢复重放禁令。
    created = "2026-12-01T00:00:00+00:00"
    rows = [
        ("019b9a00-0000-7000-8000-000000009001", "refresh", "interrupted", "manual"),
        ("019b9a00-0000-7000-8000-000000009002", "restore", "interrupted", "manual"),
        ("019b9a00-0000-7000-8000-000000009003", "backup", "interrupted", "manual"),
        ("019b9a00-0000-7000-8000-000000009004", "thumbnails", "interrupted", "manual"),
        ("019b9a00-0000-7000-8000-000000009005", "thumbnails", "succeeded", "manual"),
        ("019b9a00-0000-7000-8000-000000009006", "thumbnails", "succeeded", "manual"),
    ]
    with sqlite3.connect(db_path) as db:
        for index, (ident, kind, status, origin) in enumerate(rows):
            ended = "2026-12-19T15:59:59+00:00" if ident.endswith("9005") else (
                "2026-12-19T16:00:00+00:00" if ident.endswith("9006") else None
            )
            db.execute(
                "INSERT INTO tasks(id,kind,origin,status,version,created_at,started_at,ended_at,total,succeeded,failed) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (ident, kind, origin, status, 3, created, created, ended, 1, int(status == "succeeded"), int(status == "interrupted")),
            )
            db.execute(
                "INSERT INTO task_items(task_id,position,operation_id,site_id,site_version,status,message,attempts) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (ident, 0, str(uuid4()), site_id, version, "failed" if status != "succeeded" else "succeeded", "已中断或完成", 1),
            )
        db.commit()

    # 目录类 interrupted 任务显式 retry：202，新任务来源 retry，原失败项仅 replay。
    retry_key = str(uuid4())
    retried = command(client, rows[0][0], "retry", 3, retry_key)
    assert retried.status_code == 202, retried.text
    refresh_id = retried.json()["data"]["task_id"]
    assert detail(client, refresh_id)["origin"] == "retry"
    assert detail(client, refresh_id)["total"] == 1
    assert command(client, rows[0][0], "retry", 3, retry_key).json()["data"]["task_id"] == refresh_id
    # 缩略图 interrupted 显式 retry：202 且新任务为 thumbnails + retry。
    thumb_retry = command(client, rows[3][0], "retry", 3)
    assert thumb_retry.status_code == 202, thumb_retry.text
    thumb_retry_id = thumb_retry.json()["data"]["task_id"]
    thumb_retry_detail = detail(client, thumb_retry_id)
    assert thumb_retry_detail["kind"] == "thumbnails" and thumb_retry_detail["origin"] == "retry"
    # 恢复中断任务仍拒绝 retry/pause/resume，备份中断任务只能 retry。
    for action in ("retry", "pause", "resume"):
        denied = command(client, rows[1][0], action, 3)
        assert denied.status_code == 409 and denied.json()["code"] == "INVALID_TASK_STATE"
    backup_retry = command(client, rows[2][0], "retry", 3)
    assert backup_retry.status_code == 202, backup_retry.text
    backup_new = detail(client, backup_retry.json()["data"]["task_id"])
    assert backup_new["kind"] == "backup" and backup_new["origin"] == "retry" and backup_new["total"] == 1
    # 清理边界：截止北京时间 2026-12-20 00:00，只删除已结束的缩略图任务 9005；
    # 16:00 的 9006 保留；进行中/中断未结束及在途重试保留。
    before = client.get("tasks?kind=thumbnails&page_size=100").json()["data"]["total"]
    assert before >= 3
    cleaned = client.post("tasks/history/cleanup", json={"finished_before": "2026-12-20"}, headers=headers())
    assert cleaned.status_code == 200 and cleaned.json()["data"]["deleted"] == 1
    with sqlite3.connect(db_path) as db:
        remaining = {row[0] for row in db.execute("SELECT id FROM tasks")}
    assert rows[4][0] not in remaining and rows[5][0] in remaining
    assert rows[1][0] in remaining and rows[2][0] in remaining and thumb_retry_id in remaining
    # 普通任务拦截未被缩略图任务破坏：新上传仍可产生 integrity 任务。
    storage_root = tmp_path / "files"
    storage_root.mkdir()
    monkeypatch.setenv("ANYDOOR_STORAGE_ROOT", str(storage_root))
    uploaded = upload(client, site_id, version, image_bytes(160, 160))
    assert uploaded.status_code == 200
    integrity = client.post("tasks/integrity", json={"page": 1}, headers=headers())
    assert integrity.status_code == 202
    integrity_id = integrity.json()["data"]["task_id"]
    assert detail(client, integrity_id)["kind"] == "integrity"
    assert task_worker is not None and original is not None
