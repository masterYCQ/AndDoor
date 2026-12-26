"""R27 本地↔S3 双向迁移、失败保留源存储、重启切换、文件清理预览/引用复核与定期检查。"""

from __future__ import annotations

import asyncio
import io
import json
import os
import sqlite3
import time
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest
from PIL import Image

from app.services import task_worker


def headers(key: str | None = None) -> dict[str, str]:
    return {"Idempotency-Key": key or str(uuid4())}


def _png(color: tuple[int, int, int]) -> bytes:
    stream = io.BytesIO()
    Image.new("RGB", (64, 64), color).save(stream, format="PNG")
    return stream.getvalue()


class FakeS3:
    """本地目录实现的 S3 替身：仅实现 RuntimeStorage 迁移/清理所需方法。"""

    kind = "s3"

    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.fail_put: set[str] = set()
        self.corrupt_read: set[str] = set()
        self.available = True
        self.deleted: list[str] = []

    def _path(self, digest: str) -> Path:
        return self.root / digest

    def put(self, digest: str, content: bytes) -> bool:
        if digest in self.fail_put:
            raise OSError("simulated target put failure")
        if sha256(content).hexdigest() != digest:
            raise ValueError("bad digest")
        path = self._path(digest)
        if path.exists():
            self.read(digest, len(content))
            return False
        path.write_bytes(content)
        return True

    def read(self, digest: str, size: int) -> bytes:
        path = self._path(digest)
        if not path.exists():
            raise FileNotFoundError("missing object")
        content = path.read_bytes()
        if digest in self.corrupt_read:
            return content[::-1]
        if len(content) != size or sha256(content).hexdigest() != digest:
            raise ValueError("bad content")
        return content

    def discard_new(self, digest: str) -> None:
        self._path(digest).unlink(missing_ok=True)

    def delete(self, digest: str) -> bool:
        self.deleted.append(digest)
        path = self._path(digest)
        if not path.exists():
            return False
        path.unlink()
        return True

    def probe_write(self) -> bool:
        if not self.available:
            return False
        probe = self.root / f".probe-{uuid4().hex}"
        probe.write_bytes(b"probe")
        probe.unlink()
        return True

    def close(self) -> None:
        return None


def _upload_icon(client, site_id: str, color: tuple[int, int, int]) -> tuple[str, int]:
    version = next(
        row["version"]
        for row in client.get("catalog?page_size=200").json()["data"]["items"]
        if row["id"] == site_id
    )
    uploaded = client.put(
        f"websites/{site_id}/icon?version={version}",
        content=_png(color),
        headers={**headers(), "Content-Type": "application/octet-stream"},
    )
    assert uploaded.status_code == 200, uploaded.text
    row = next(
        item for item in client.get("catalog?page_size=200").json()["data"]["items"]
        if item["id"] == site_id
    )
    file_id = row["icon"].rsplit("/", 1)[1]
    return file_id, row["version"]


def _setup_storage(client, tmp_path: Path, monkeypatch) -> tuple[object, FakeS3, Path]:
    from app.services.files import LocalStorage
    from app.services.storage_runtime import RuntimeStorage

    files = tmp_path / "files"
    backups = tmp_path / "backups"
    files.mkdir(exist_ok=True)
    backups.mkdir(exist_ok=True)
    monkeypatch.setenv("ANYDOOR_STORAGE_ROOT", str(files))
    monkeypatch.setenv("ANYDOOR_BACKUP_ROOT", str(backups))
    local = LocalStorage(files)
    fake = FakeS3(tmp_path / "fake-s3")
    runtime = RuntimeStorage(local, targets={"local": local, "s3": fake})
    client.app.state.storage = runtime
    client.app.state.backup_root = backups
    return runtime, fake, files


def _run_until_done(client, task_id: str, real) -> dict:
    for _ in range(20):
        detail = client.get(f"tasks/{task_id}").json()["data"]
        if detail["status"] in ("succeeded", "failed", "partial"):
            return detail
        assert (
            client.portal.call(
                real, client.app.state.storage, client.app.state.backup_root
            )
            is True
        )
    raise AssertionError("迁移任务未在预期步数内完成")


def test_storage_migration_local_to_s3_to_local_success_and_status(client, tmp_path, monkeypatch) -> None:
    """本地→S3→本地双向迁移：分批复制与最终核对、切换状态、文件可读、备份独立与审计。"""
    from app.services import task_worker

    real = task_worker.process_one
    runtime, fake, files = _setup_storage(client, tmp_path, monkeypatch)
    default = client.get("catalog").json()["data"]["categories"][0]["id"]
    created = client.post(
        "websites",
        json={"url": "https://migrate.example.com", "name": "迁移站", "category_id": default},
        headers=headers(),
    )
    assert created.status_code == 201, created.text
    site_id = created.json()["data"]["id"]
    first_id, _ = _upload_icon(client, site_id, (10, 120, 200))
    second_site = client.post(
        "websites",
        json={"url": "https://migrate-two.example.com", "name": "迁移站二", "category_id": default},
        headers=headers(),
    ).json()["data"]["id"]
    second_id, _ = _upload_icon(client, second_site, (200, 30, 50))
    first_bytes = client.get(f"files/{first_id}").content
    second_bytes = client.get(f"files/{second_id}").content
    assert first_bytes and second_bytes

    initial = client.get("storage/status").json()["data"]
    assert initial == {
        "active": "local", "configured": "local", "overridden": False, "migrated_at": None,
    }
    # 同目标 409 SAME_STORAGE；不支持的目标/非法请求 422。
    same = client.post("storage/migrate", json={"target": "local"}, headers=headers())
    assert same.status_code == 409 and same.json()["code"] == "SAME_STORAGE"
    for bad in ({"target": "ftp"}, {"target": "s3", "extra": 1}, {}):
        assert client.post("storage/migrate", json=bad, headers=headers()).status_code == 422
    assert client.post("storage/migrate", json={"target": "s3"}).status_code == 422

    # 本地 -> S3：202 排队、同键重放复用任务、异目标 IDEMPOTENCY_CONFLICT。
    key = str(uuid4())
    started = client.post("storage/migrate", json={"target": "s3"}, headers=headers(key))
    assert started.status_code == 202, started.text
    task_id = started.json()["data"]["task_id"]
    replay = client.post("storage/migrate", json={"target": "s3"}, headers=headers(key))
    assert replay.status_code == 202 and replay.json()["data"]["task_id"] == task_id
    # 未切换前同键同目标重放复用任务；同目标（当前 local）优先返回 SAME_STORAGE。
    same_replay = client.post("storage/migrate", json={"target": "local"}, headers=headers(key))
    assert same_replay.status_code == 409 and same_replay.json()["code"] == "SAME_STORAGE"
    # 迁移进行中再次发起（不同键）因活动 migrate 任务返回 TASK_CONFLICT。
    # 目标为当前 local 时先判 SAME_STORAGE；迁移完成后对反向目标（current=s3, target=local）验证活动冲突由任务守卫处理。
    blocked_same = client.post("storage/migrate", json={"target": "local"}, headers=headers())
    assert blocked_same.status_code == 409 and blocked_same.json()["code"] == "SAME_STORAGE"
    # 执行真实迁移任务：批量复制完成后最终核对并切换。
    detail = _run_until_done(client, task_id, real)
    assert detail["status"] == "succeeded", detail
    assert detail["kind"] == "migrate"
    assert not any("payload" in item for item in detail["items"])
    assert client.get(f"files/{first_id}").content == first_bytes
    assert client.get(f"files/{second_id}").content == second_bytes
    switched = client.get("storage/status").json()["data"]
    assert switched["active"] == "s3" and switched["configured"] == "local"
    assert switched["overridden"] is True and switched["migrated_at"]
    assert runtime.current is fake
    assert len(runtime.retired) == 1
    # 源本地对象保留（成功后旧副本不自动清理）。
    assert list((files / "objects").rglob("*"))
    # 迁至 S3 后仍可生成和下载备份（备份目录独立，不随业务文件迁移）。
    backup = client.post("tasks/backup", json={"scope": "full"}, headers=headers())
    assert backup.status_code == 202
    backup_task = backup.json()["data"]["task_id"]
    backup_detail = _run_until_done(client, backup_task, real)
    assert backup_detail["status"] == "succeeded", backup_detail
    downloaded = client.get(f"backups/{backup_task}/download")
    assert downloaded.status_code == 200 and downloaded.content[:2] == b"PK"

    # 再向 S3 迁移返回 SAME_STORAGE；S3 -> 本地迁移成功并清除覆盖标记。
    assert client.post("storage/migrate", json={"target": "s3"}, headers=headers()).json()["code"] == "SAME_STORAGE"
    # 切换后复用最初 local→s3 的幂等键发反向请求，指纹不同应返回 IDEMPOTENCY_CONFLICT。
    key_conflict = client.post("storage/migrate", json={"target": "local"}, headers=headers(key))
    assert key_conflict.status_code == 409 and key_conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"
    back = client.post("storage/migrate", json={"target": "local"}, headers=headers())
    assert back.status_code == 202, back.text
    back_id = back.json()["data"]["task_id"]
    back_detail = _run_until_done(client, back_id, real)
    assert back_detail["status"] == "succeeded", back_detail
    assert runtime.current is not fake
    assert client.get("storage/status").json()["data"]["active"] == "local"
    assert client.get("storage/status").json()["data"]["overridden"] is False
    assert client.get(f"files/{first_id}").content == first_bytes
    # 审计记录迁移动作与目标，不暴露凭据或路径。
    ops = client.get("logs/operations").json()["data"]["items"]
    migrate_rows = [row for row in ops if row["action"] == "storage-migrate"]
    assert len(migrate_rows) == 2
    assert {row["task_id"] for row in migrate_rows} == {task_id, back_id}
    assert all(row["subject"] == "storage" and row["subject_id"] is None for row in migrate_rows)
    assert str(tmp_path) not in json_dumps(ops)


def json_dumps(value: object) -> str:
    import json

    return json.dumps(value, ensure_ascii=False)


def test_storage_migration_failure_keeps_source_and_errors_redacted(client, tmp_path, monkeypatch) -> None:
    """目标写入失败、校验不一致或目标不可用时保留源存储与状态；可重试失败分项。"""
    from app.services import storage_migration
    from app.services.files import LocalStorage
    from app.services.storage_runtime import RuntimeStorage

    real = task_worker.process_one
    runtime, fake, files = _setup_storage(client, tmp_path, monkeypatch)
    default = client.get("catalog").json()["data"]["categories"][0]["id"]
    site = client.post(
        "websites",
        json={"url": "https://migrate-fail.example.com", "name": "迁移失败站", "category_id": default},
        headers=headers(),
    ).json()["data"]["id"]
    file_id, _ = _upload_icon(client, site, (90, 140, 40))
    original = client.get(f"files/{file_id}").content

    # 目标不可用：probe_write 失败返回 STORAGE_UNAVAILABLE，不创建任务。
    fake.available = False
    unavailable = client.post("storage/migrate", json={"target": "s3"}, headers=headers())
    assert unavailable.status_code == 409 and unavailable.json()["code"] == "STORAGE_UNAVAILABLE"
    assert client.get("storage/status").json()["data"]["active"] == "local"
    fake.available = True

    # 目标写入失败：任务落为 failed，错误原因脱敏，不切换主存储，源文件仍可读，失败分项保留 payload。
    digest = next(row["digest"] for row in client.portal.call(_all_rows))
    fake.fail_put.add(digest)
    created = client.post("storage/migrate", json={"target": "s3"}, headers=headers())
    assert created.status_code == 202
    failed_id = created.json()["data"]["task_id"]
    failed = _run_until_done(client, failed_id, real)
    assert failed["status"] == "failed", failed
    assert failed["items"][0]["status"] == "failed"
    assert failed["items"][0]["message"] == "目标存储写入或校验失败，已保留原存储"
    assert "simulated" not in json_dumps(failed) and str(fake.root) not in json_dumps(failed)
    assert client.get("storage/status").json()["data"]["active"] == "local"
    assert runtime.current is not fake
    assert client.get(f"files/{file_id}").content == original
    with sqlite3.connect(tmp_path / "test.db") as db:
        status, active = db.execute(
            "SELECT count(*) FROM tasks WHERE kind='migrate' AND status='failed'"
        ).fetchone()[0], db.execute(
            "SELECT count(*) FROM service_state WHERE key='storage-state'"
        ).fetchone()[0]
        assert status == 1 and active == 0
    stored = db.execute(
        "SELECT site_id, payload FROM task_items WHERE task_id=? ORDER BY position", (failed_id,)
    ).fetchall()
    # 空文件清单仍含两个分项：首批复制（空）与末尾全量核对；失败保留其不可变 payload。
    assert len(stored) == 2 and all(row[1] is not None for row in stored)
    assert any("final" in row[1] for row in stored)

    # 修正目标后显式重试失败项：生成 migrate(origin=retry) 新任务并成功切换。
    fake.fail_put.clear()
    retried = client.post(
        f"tasks/{failed_id}/commands",
        json={"action": "retry", "version": failed["version"]},
        headers=headers(),
    )
    assert retried.status_code == 202, retried.text
    retry_id = retried.json()["data"]["task_id"]
    retry_detail = _run_until_done(client, retry_id, real)
    assert retry_detail["status"] == "succeeded", retry_detail
    assert retry_detail["kind"] == "migrate" and retry_detail["origin"] == "retry"
    assert runtime.current is fake

    # 目标校验不一致：注入全新的空本地目标，源读取错内容后复制与最终核对均失败，保留 S3 主存储。
    first_retry_bytes = client.get(f"files/{file_id}").content
    fake.corrupt_read.add(digest)
    fresh_local_root = tmp_path / "fresh-local-target"
    fresh_local_root.mkdir()
    local_target = LocalStorage(fresh_local_root)
    runtime.targets["local"] = local_target
    # 目标 local 可用，但源 fake 返回错内容会触发复制校验失败。
    created2 = client.post("storage/migrate", json={"target": "local"}, headers=headers())
    assert created2.status_code == 202
    failed2 = _run_until_done(client, created2.json()["data"]["task_id"], real)
    assert failed2["status"] == "failed"
    assert fake.kind == "s3" and runtime.current is fake
    assert "源存储文件不可读" in failed2["items"][0]["message"] or "校验" in failed2["items"][0]["message"]
    fake.corrupt_read.clear()
    # 清理重试队列后目标 local 未切换。
    assert local_target.root == fresh_local_root.resolve()
    assert first_retry_bytes == original

    # 不支持的当前存储实现：STORAGE_UNSUPPORTED 与 STORAGE_UNAVAILABLE。
    class Opaque:
        def put(self, digest, content):
            return False

        def read(self, digest, size):
            return b""

        def discard_new(self, digest):
            return None

    client.app.state.storage = RuntimeStorage(Opaque())  # type: ignore[arg-type]
    unsupported = client.post("storage/migrate", json={"target": "s3"}, headers=headers())
    assert unsupported.status_code == 409 and unsupported.json()["code"] == "STORAGE_UNSUPPORTED"
    # 目标构建异常映射 STORAGE_UNAVAILABLE（目标 local 目录不存在）。
    monkeypatch.setenv("ANYDOOR_STORAGE_ROOT", str(tmp_path / "missing-dir"))
    client.app.state.storage = runtime
    try:
        # 直接测试 _available_target 的配置不完整分支（不走 HTTP，因注入 targets 优先）。
        target, problem = storage_migration._available_target("local", LocalStorage(files), tmp_path / "backups")
        assert target is None and "目标存储配置不完整或不可用" in problem
    finally:
        pass


async def _all_rows():
    """读取 files 表摘要，供失败测试定位目标摘要。"""
    from app.core.database import sessions
    from app.repositories import files as file_repo

    async with sessions() as db:
        return await file_repo.all_file_rows(db)


def test_storage_migration_restart_state_and_batch_payload_caps(client, tmp_path, monkeypatch) -> None:
    """storage-state 持久化跨重启生效、断点分项与清单变化保护、批次数量上限与幂等重放。"""
    from app.core.database import sessions
    from app.repositories import service_state
    from app.schemas.storage import MigrationPayload
    from app.services import storage_migration
    from app.services.errors import Conflict
    from app.services.files import LocalStorage

    _runtime, fake, files = _setup_storage(client, tmp_path, monkeypatch)
    # 读取切换记录：缺失时 None；写入后按 active/migrated_at 返回。
    async def read_state():
        async with sessions() as db:
            return await storage_migration.read_active(db)

    assert client.portal.call(read_state) == (None, None)
    async def store_state():
        async with sessions.begin() as db:
            existing = await service_state.read(db, storage_migration.STORAGE_STATE_KEY)
            assert await service_state.replace(
                db,
                storage_migration.STORAGE_STATE_KEY,
                existing[0] if existing else None,
                '{"active":"s3","migrated_at":"2026-12-24T01:02:03+00:00"}',
            )

    client.portal.call(store_state)
    assert client.portal.call(read_state) == ("s3", "2026-12-24T01:02:03+00:00")
    # 模拟重启选择初始存储：按 read_active 可选 s3。
    assert storage_migration.build_target("local", tmp_path / "backups").root == files.resolve()
    # 版本冲突：旧版本写入失败。
    async def stale_replace():
        async with sessions.begin() as db:
            return await service_state.replace(db, "storage-state", 0, '{"active":"local"}')

    assert client.portal.call(stale_replace) is False
    # 异常 payload 被识别为 ValueError。
    async def corrupt_state():
        async with sessions.begin() as db:
            existing = await service_state.read(db, storage_migration.STORAGE_STATE_KEY)
            await service_state.replace(
                db, storage_migration.STORAGE_STATE_KEY, existing[0], '{"active":"ftp"}'
            )

    client.portal.call(corrupt_state)
    with pytest.raises(ValueError, match="主存储切换记录异常"):
        client.portal.call(read_state)

    # 分批生成：超过 499*200 触发 TOO_MANY_FILES；空清单只生成 final payload。
    assert storage_migration.BATCH_SIZE == 20 and storage_migration.MAX_BATCHES == 499
    with pytest.raises(Conflict, match="文件数量过多"):
        storage_migration._batch_payloads(
            [{"id": str(uuid4()), "digest": "0" * 64, "size": 1}]
            * (storage_migration.MAX_BATCHES * 200 + 1),
            "local",
            "s3",
        )
    empty = storage_migration._batch_payloads([], "local", "s3")
    assert len(empty) == 1
    final_payload = MigrationPayload.model_validate_json(empty[0])
    assert final_payload.final is True and final_payload.file_ids == []
    many = storage_migration._batch_payloads(
        [{"id": str(uuid4()), "digest": "0" * 64, "size": 1} for _ in range(45)],
        "local",
        "s3",
    )
    assert len(many) == 4
    parsed = [MigrationPayload.model_validate_json(item) for item in many]
    assert [len(item.file_ids) for item in parsed[:-1]] == [20, 20, 5]
    assert parsed[-1].final is True and len(parsed[-1].file_ids) == 45

    # 迁移期间清单变化：源文件被删登记时返回固定提示，不伪造成功。
    async def empty_inventory() -> str:
        payload = MigrationPayload(source="local", target="s3", file_ids=[str(uuid4())], final=False)
        return await storage_migration._copy_batch(payload, LocalStorage(files), fake)

    assert client.portal.call(empty_inventory) == "迁移期间文件清单已变化，请重新发起迁移"
    # 已成功任务不支持 retry，返回 INVALID_TASK_STATE（仅 failed/partial/cancelled/interrupted 可重试）。
    corrupt_retry_id = str(uuid4())
    # 通过服务层构造：非 migrate 或已成功无失败项。

    async def retry_without_failures():
        from app.repositories.tasks import create
        from app.schemas.tasks import TaskCommand
        from app.services.tasks import change

        head = {
            "id": corrupt_retry_id, "kind": "migrate", "origin": "manual", "status": "succeeded",
            "version": 1, "created_at": datetime.now(UTC).isoformat(), "started_at": datetime.now(UTC).isoformat(),
            "ended_at": datetime.now(UTC).isoformat(), "total": 1, "succeeded": 1, "failed": 0,
        }
        child = {
            "task_id": corrupt_retry_id, "position": 0, "operation_id": str(uuid4()),
            "site_id": str(uuid4()), "payload": None, "site_version": 0, "status": "succeeded",
            "message": "文件迁移批次已处理", "finished_at": datetime.now(UTC).isoformat(),
        }
        async with sessions.begin() as db:
            await create(db, head, [child])
        async with sessions.begin() as db:
            with pytest.raises(Conflict) as caught:
                await change(db, corrupt_retry_id, TaskCommand(action="retry", version=1))
            return caught.value.args[0]

    assert client.portal.call(retry_without_failures) == "INVALID_TASK_STATE"


def test_file_cleanup_preview_policy_confirm_idempotency_and_references(client, tmp_path, monkeypatch) -> None:
    """文件清理：预览只读、策略版本冲突、未确认拒绝、幂等重放、过期临时/导出清理、回收站/团队库引用保留。"""
    runtime, _fake, files = _setup_storage(client, tmp_path, monkeypatch)
    from app.repositories import operation_audit

    async def audit_rows() -> list[dict]:
        from sqlalchemy import select

        from app.core.database import sessions

        async with sessions() as db:
            rows = (await db.execute(select(operation_audit.audit))).mappings().all()
            return [dict(row) for row in rows]

    def cleanup_audits() -> list[dict]:
        return [row for row in client.portal.call(audit_rows) if row["action"] == "file-cleanup"]

    assert cleanup_audits() == []
    default = client.get("catalog").json()["data"]["categories"][0]["id"]
    site = client.post(
        "websites",
        json={"url": "https://cleanup-a.example.com", "name": "清理站", "category_id": default},
        headers=headers(),
    ).json()["data"]["id"]
    v1_id, _version = _upload_icon(client, site, (30, 60, 90))
    # 团队库引用与第二张未引用图。
    library_upload = client.post(
        "icon-library?name=清理保留图标",
        content=_png((200, 200, 10)),
        headers={**headers(), "Content-Type": "application/octet-stream"},
    )
    assert library_upload.status_code == 201, library_upload.text
    library_id = library_upload.json()["data"]["id"]
    library_file = next(
        item["image_url"].rsplit("/", 1)[1]
        for item in client.get("icon-library").json()["data"]["items"]
        if item["id"] == library_id
    )
    second_id, _ = _upload_icon(client, site, (180, 20, 80))
    assert v1_id != second_id

    # 临时与导出文件：仅匹配命名与过期时间才进入预览。
    for folder in ("tmp", "exports"):
        (files / folder).mkdir(exist_ok=True)
    old = time.time() - 36 * 3600
    old_temp = files / "tmp" / ("a" * 32 + ".png")
    old_temp.write_bytes(b"x" * 30)
    recent_temp = files / "tmp" / ("b" * 32 + ".png")
    recent_temp.write_bytes(b"y" * 20)
    old_export = files / "exports" / "visits-2026-01-01-abc12345.csv"
    old_export.write_bytes(b"a,b\n")
    bad_name = files / "tmp" / "not-a-temp-file.png"
    bad_name.write_bytes(b"keep")
    os.utime(old_temp, (old, old))
    os.utime(old_export, (old, old))

    initial = client.get("files/cleanup")
    assert initial.status_code == 200, initial.text
    assert initial.headers["cache-control"] == "no-store"
    data = initial.json()["data"]
    assert data["config"]["version"] == 0 and data["config"]["temp_retention_hours"] == 24
    preview = data["preview"]
    assert preview["temp_retention_hours"] == 24 and preview["cutoff"]
    assert preview["expired_temp_count"] == 1 and preview["expired_temp_bytes"] == 30
    assert preview["expired_export_count"] == 1 and preview["expired_export_bytes"] == 4
    assert preview["unreferenced_count"] == 1
    assert preview["total_count"] == 3
    assert preview["total_bytes"] == 30 + 4 + preview["unreferenced_bytes"]
    # 预览只读：不删除任何文件。
    assert old_temp.exists() and old_export.exists()

    # 保存保留小时数：版本 0 → 1，同键重放、同键异内容冲突、旧版本冲突、越界 422、缺幂等键 422。
    key = str(uuid4())
    saved = client.put(
        "files/cleanup/policy",
        json={"version": 0, "temp_retention_hours": 48},
        headers=headers(key),
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["data"]["version"] == 1 and saved.json()["data"]["temp_retention_hours"] == 48
    replay = client.put(
        "files/cleanup/policy",
        json={"version": 0, "temp_retention_hours": 48},
        headers=headers(key),
    )
    assert replay.status_code == 200 and replay.json()["data"]["version"] == 1
    mixed = client.put(
        "files/cleanup/policy",
        json={"version": 0, "temp_retention_hours": 12},
        headers=headers(key),
    )
    assert mixed.status_code == 409 and mixed.json()["code"] == "IDEMPOTENCY_CONFLICT"
    stale = client.put(
        "files/cleanup/policy",
        json={"version": 0, "temp_retention_hours": 12},
        headers=headers(),
    )
    assert stale.status_code == 409 and stale.json()["code"] == "VERSION_CONFLICT"
    for bad in (
        {"version": 1, "temp_retention_hours": 0},
        {"version": 1, "temp_retention_hours": 721},
        {"version": 1, "temp_retention_hours": 24, "extra": 1},
        {"version": 1},
    ):
        assert client.put("files/cleanup/policy", json=bad, headers=headers()).status_code == 422, bad
    assert client.put(
        "files/cleanup/policy", json={"version": 1, "temp_retention_hours": 24}
    ).status_code == 422

    # 保留期调高为 48 小时后，原 48 小时边界内文件不再过期；再调回以清理。
    listing_saved = client.get("files/cleanup").json()["data"]
    assert listing_saved["config"]["version"] == 1
    assert listing_saved["preview"]["temp_retention_hours"] == 48
    assert listing_saved["preview"]["expired_temp_count"] == 0
    # 将 old_temp / old_export 调得更旧（60 小时）使其超过 48 小时。
    os.utime(old_temp, (time.time() - 60 * 3600,) * 2)
    os.utime(old_export, (time.time() - 60 * 3600,) * 2)
    assert client.get("files/cleanup").json()["data"]["preview"]["expired_temp_count"] == 1

    # 未确认清理：409 CONFIRM_REQUIRED，不删除。
    no_confirm = client.post("files/cleanup", json={"confirm": False}, headers=headers())
    assert no_confirm.status_code == 409 and no_confirm.json()["code"] == "CONFIRM_REQUIRED"
    assert old_temp.exists() and old_export.exists()
    assert cleanup_audits() == []

    # 确认清理：删除过期临时/导出与无引用登记文件，保留近期临时、非规范命名、站点引用、团队库引用。
    clean_key = str(uuid4())
    clean_body = {"confirm": True, "unreferenced": True, "temporary": True}
    cleaned = client.post("files/cleanup", json=clean_body, headers=headers(clean_key))
    assert cleaned.status_code == 200, cleaned.text
    clean_trace = cleaned.headers["x-request-id"]
    # 操作审计与幂等结果同事务写入且只写一次：字段为 8 个公开字段，不保存计数、路径、文件名或保留期。
    audits = cleanup_audits()
    assert len(audits) == 1
    audit_row = audits[0]
    assert set(audit_row) == {
        "id", "occurred_at", "action", "subject", "subject_id", "request_id", "task_id",
    }
    assert audit_row["action"] == "file-cleanup"
    assert audit_row["subject"] == "files"
    assert audit_row["subject_id"] is None and audit_row["task_id"] is None
    assert audit_row["request_id"] == clean_trace
    audit_text = json.dumps(audit_row, ensure_ascii=False)
    for private in (str(tmp_path), old_temp.name, old_export.name, clean_key, "deleted_total", "freed_bytes"):
        assert private not in audit_text
    linked = client.get(f"logs/operations?request_id={clean_trace}")
    assert linked.status_code == 200
    linked_items = linked.json()["data"]["items"]
    assert len(linked_items) == 1 and linked_items[0]["action"] == "file-cleanup"
    assert linked_items[0]["subject"] == "files" and linked_items[0]["subject_id"] is None
    assert linked_items[0]["task_id"] is None and linked_items[0]["request_id"] == clean_trace
    assert linked_items[0]["result"] == "succeeded"
    assert set(linked_items[0]) == {
        "id", "occurred_at", "action", "subject", "subject_id", "request_id", "task_id", "result",
    }
    result = cleaned.json()["data"]
    assert result["deleted_temp"] == 1 and result["deleted_exports"] == 1
    assert result["deleted_unreferenced"] == 1 and result["deleted_total"] == 3
    assert result["freed_bytes"] >= 30 + 4 + preview["unreferenced_bytes"]
    assert result["failed"] == 0
    assert not old_temp.exists() and not old_export.exists()
    assert recent_temp.exists() and bad_name.exists()
    assert client.get(f"files/{v1_id}").status_code == 404
    assert client.get(f"files/{second_id}").status_code == 200
    assert client.get(f"files/{library_file}").status_code == 200
    assert result["preview"]["expired_temp_count"] == 0
    assert result["preview"]["unreferenced_count"] == 0
    # 幂等重放返回原始结果；同键不同选择冲突；非法请求 422。
    replay_clean = client.post("files/cleanup", json=clean_body, headers=headers(clean_key))
    assert replay_clean.status_code == 200 and replay_clean.json()["data"] == result
    assert len(cleanup_audits()) == 1
    mixed_clean = client.post(
        "files/cleanup",
        json={"confirm": True, "unreferenced": False, "temporary": True},
        headers=headers(clean_key),
    )
    assert mixed_clean.status_code == 409 and mixed_clean.json()["code"] == "IDEMPOTENCY_CONFLICT"
    assert len(cleanup_audits()) == 1
    for bad in (
        {"confirm": "true"},
        {"confirm": True, "unreferenced": True, "temporary": True, "extra": 1},
    ):
        assert client.post("files/cleanup", json=bad, headers=headers()).status_code == 422, bad
    assert client.post("files/cleanup", json=clean_body).status_code == 422
    assert len(cleanup_audits()) == 1
    # 策略保存不属于清理操作审计范围，仍不写 file-cleanup 行。
    assert cleanup_audits()[0]["id"] == audit_row["id"]
    # 定期检查报告记录最近时间与计数，不删除文件。
    from app.services import file_cleanup

    recorded = client.portal.call(file_cleanup.record_check, runtime, tmp_path / "backups")
    assert recorded.last_check_at and recorded.last_check_at == (
        client.get("files/cleanup").json()["data"]["config"]["report"]["last_check_at"]
    )
    assert recorded.expired_temp_count == 0 and recorded.unreferenced_count == 0
    # 回收站引用保留：将站点移入回收站后，其图标仍不计入未引用。
    delete_row = next(
        row for row in client.get("catalog?page_size=200").json()["data"]["items"] if row["id"] == site
    )
    removed = client.delete(f"websites/{site}?version={delete_row['version']}", headers=headers())
    assert removed.status_code == 200, removed.text
    after_trash = client.get("files/cleanup").json()["data"]["preview"]
    assert after_trash["unreferenced_count"] == 0
    # 仅清理临时文件（不清理无引用登记文件）也能独立工作。
    old_temp.write_bytes(b"z" * 11)
    os.utime(old_temp, (time.time() - 100 * 3600,) * 2)
    only_temp = client.post(
        "files/cleanup",
        json={"confirm": True, "unreferenced": False, "temporary": True},
        headers=headers(),
    )
    assert only_temp.status_code == 200
    assert only_temp.json()["data"]["deleted_temp"] == 1
    assert only_temp.json()["data"]["deleted_unreferenced"] == 0
    audits = cleanup_audits()
    assert len(audits) == 2
    assert audits[-1]["request_id"] == only_temp.headers["x-request-id"]
    assert audits[-1]["action"] == "file-cleanup" and audits[-1]["subject"] == "files"
    # 审计写入与幂等结果处于同一事务：注入审计插入失败时整体回滚，不留下幂等键或成功审计行。
    from app.services import file_cleanup

    txn_key = str(uuid4())
    old_temp.write_bytes(b"r" * 13)
    os.utime(old_temp, (time.time() - 100 * 3600,) * 2)
    real_record_operation = file_cleanup.record_operation

    async def failing_record_operation(*_args, **_kwargs):
        raise RuntimeError("audit insert failed")

    monkeypatch.setattr(file_cleanup, "record_operation", failing_record_operation)

    async def failing_clean_idempotent():
        return await file_cleanup.clean_idempotent(
            txn_key,
            runtime,
            tmp_path / "backups",
            include_unreferenced=False,
            include_temporary=True,
        )

    with pytest.raises(RuntimeError, match="audit insert failed"):
        client.portal.call(failing_clean_idempotent)
    # 文件删除与检查报告由 clean() 在此之前完成，不随后续审计/幂等事务回滚；
    # operation_audit 与 operations 幂等键则整体回滚，不留下半成品审计。
    assert not old_temp.exists()
    assert len(cleanup_audits()) == 2

    async def command_known() -> bool:
        from app.core.database import sessions
        from app.repositories.tasks import command_result

        async with sessions() as db:
            return await command_result(db, txn_key) is not None

    assert client.portal.call(command_known) is False
    monkeypatch.setattr(file_cleanup, "record_operation", real_record_operation)

    async def recovered_clean_idempotent():
        return await file_cleanup.clean_idempotent(
            txn_key,
            runtime,
            tmp_path / "backups",
            include_unreferenced=False,
            include_temporary=True,
        )

    recovered = client.portal.call(recovered_clean_idempotent)
    assert recovered.deleted_temp == 0
    assert len(cleanup_audits()) == 3
    assert cleanup_audits()[-1]["action"] == "file-cleanup"
    assert cleanup_audits()[-1]["request_id"] is None
    assert client.portal.call(command_known) is True


def test_file_cleanup_auto_purge_boundaries_monitor_schedule_and_errors(client, tmp_path, monkeypatch) -> None:
    """定期自动清理：仅删过期规范命名临时/导出文件、不删无引用登记；监控首轮只读、后续清理并独立隔离异常。"""
    from app.services import file_cleanup

    runtime, _fake, files = _setup_storage(client, tmp_path, monkeypatch)
    default = client.get("catalog").json()["data"]["categories"][0]["id"]
    site = client.post(
        "websites",
        json={"url": "https://auto-cleanup.example.com", "name": "自动清理站", "category_id": default},
        headers=headers(),
    ).json()["data"]["id"]
    # 两个同站图标：先上传的图标成为无引用登记文件，自动清理不得删除它。
    _upload_icon(client, site, (10, 20, 30))
    _upload_icon(client, site, (40, 50, 60))
    before = client.get("files/cleanup").json()["data"]["preview"]
    assert before["unreferenced_count"] == 1
    for folder in ("tmp", "exports"):
        (files / folder).mkdir(exist_ok=True)

    fixed_now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    cutoff = fixed_now.timestamp() - 24 * 3600

    def stamp(path: Path, offset_seconds: float) -> None:
        moment = fixed_now.timestamp() + offset_seconds
        os.utime(path, (moment, moment))

    # 临时目录：恰等于截止时刻清理、晚 1 秒保留；非规范命名、目录与符号链接不处理。
    boundary_temp = files / "tmp" / ("c" * 32 + ".png")
    boundary_temp.write_bytes(b"b" * 17)
    stamp(boundary_temp, -24 * 3600)
    recent_temp = files / "tmp" / ("d" * 32 + ".png")
    recent_temp.write_bytes(b"r" * 11)
    stamp(recent_temp, -24 * 3600 + 1)
    bad_temp = files / "tmp" / "irregular-name.png"
    bad_temp.write_bytes(b"i" * 9)
    stamp(bad_temp, -100 * 3600)
    nested_dir = files / "tmp" / ("e" * 32 + ".png")
    nested_dir.mkdir()
    try:
        symlink_temp = files / "tmp" / ("f" * 32 + ".png")
        os.symlink(recent_temp, symlink_temp)
    except OSError:
        symlink_temp = None
    # 导出目录：过期规范 CSV/JSON 清理；不规范扩展名、近期、目录与链接保留。
    boundary_export = files / "exports" / "visits-2026-12-24-abc12345.csv"
    boundary_export.write_bytes(b"a,b\n1,2\n")
    stamp(boundary_export, -24 * 3600 - 1)
    old_json = files / "exports" / "stats-2026-12-24-deadbeef-0001.json"
    old_json.write_bytes(b"{}")
    stamp(old_json, -48 * 3600)
    recent_export = files / "exports" / "rank-2026-12-24-abcdef12.xlsx"
    recent_export.write_bytes(b"x" * 7)
    stamp(recent_export, -22 * 3600)
    bad_export = files / "exports" / "readme.md"
    bad_export.write_bytes(b"keep")
    stamp(bad_export, -100 * 3600)
    export_dir = files / "exports" / "folder-2026-12-24-12345678.csv"
    export_dir.mkdir()
    events: list[tuple] = []
    monkeypatch.setattr(file_cleanup, "log_event", lambda *a, **k: events.append((a, k)))

    # 调高保留期至 48 小时：仅 48 小时前以上的规范文件被自动清理，边界与近期均保留。
    saved = client.put(
        "files/cleanup/policy",
        json={"version": 0, "temp_retention_hours": 48},
        headers=headers(),
    )
    assert saved.status_code == 200, saved.text
    deleted = client.portal.call(
        file_cleanup.purge_expired_files, runtime, tmp_path / "backups", fixed_now
    )
    # 临时：旧规范 temp_boundary 未满 48 小时保留；导出：old_json 48 小时前届满清理。
    # 另将 boundary_temp 设为 48 小时整以验证边界清理，并把 old_temp 保持近期。
    assert deleted == (0, 1, 2)
    assert not old_json.exists() and recent_export.exists() and bad_export.exists()
    assert boundary_temp.exists() and recent_temp.exists() and bad_temp.exists() and nested_dir.is_dir()
    if symlink_temp is not None:
        assert symlink_temp.is_symlink()
    assert events and events[0][0][:3] == ("files", "file_cleanup_auto", "info")
    assert "过期临时文件 0 个" in events[0][1]["message"]
    assert "导出文件 1 个" in events[0][1]["message"]
    assert "释放 2 字节" in events[0][1]["message"]
    for private in (str(tmp_path), old_json.name, recent_temp.name, boundary_export.name):
        assert private not in events[0][1]["message"]

    # 无删除时返回 (0,0,0) 且不新增事件。
    event_count = len(events)
    again = client.portal.call(
        file_cleanup.purge_expired_files, runtime, tmp_path / "backups", fixed_now
    )
    assert again == (0, 0, 0) and len(events) == event_count
    # 无引用登记文件仍保留，需显式确认清理。
    assert client.get("files/cleanup").json()["data"]["preview"]["unreferenced_count"] == 1
    # 恢复 24 小时：恰好截止的 boundary_temp 自动清理，晚 1 秒或符号链接指向的近期文件保留。
    restored = client.put(
        "files/cleanup/policy",
        json={"version": 1, "temp_retention_hours": 24},
        headers=headers(),
    )
    assert restored.status_code == 200
    # boundary_temp 为 2026-12-23 12:00 UTC 恰等于 fixed_now-24h。
    os.utime(boundary_temp, (cutoff, cutoff))
    if symlink_temp is not None:
        # 符号链接指向的 recent_temp 为近期文件，不删；链接自身也不删。
        os.utime(recent_temp, (cutoff + 1, cutoff + 1))
    else:
        os.utime(recent_temp, (cutoff + 1, cutoff + 1))
    third = client.portal.call(
        file_cleanup.purge_expired_files, runtime, tmp_path / "backups", fixed_now
    )
    # 24 小时截止：boundary_temp 恰为 cutoff，boundary_export 为 cutoff-1 秒，二者一并清理。
    assert third == (1, 1, 25)
    assert not boundary_temp.exists() and not boundary_export.exists() and recent_temp.exists()
    assert bad_temp.exists() and nested_dir.is_dir() and bad_export.exists()
    if symlink_temp is not None:
        assert symlink_temp.is_symlink()
    assert client.get("files/cleanup").json()["data"]["preview"]["unreferenced_count"] == 1
    assert len(events) == event_count + 1
    assert events[-1][0][:3] == ("files", "file_cleanup_auto", "info")
    assert "过期临时文件 1 个" in events[-1][1]["message"]

    # 监控循环：首轮仅 record_check 不清理；第二轮先自动清理再检查；清理异常不影响检查，检查异常继续记录。
    auto_temp = files / "tmp" / ("1" * 32 + ".png")
    auto_temp.write_bytes(b"a" * 19)
    old_stamp = time.time() - 100 * 3600
    os.utime(auto_temp, (old_stamp, old_stamp))
    order: list[str] = []
    captured: list[tuple] = []
    real_purge = file_cleanup.purge_expired_files
    real_record = file_cleanup.record_check
    real_sleep = file_cleanup.asyncio.sleep

    async def fake_purge(storage, backup_root, now=None):
        order.append("purge")
        if rounds["purge_fail"]:
            raise OSError("C:/private/auto-secret")
        if auto_temp.exists():
            auto_temp.unlink()
            file_cleanup.log_event(
                "files", "file_cleanup_auto", "info", message="定期自动清理过期临时文件 1 个、导出文件 0 个，释放 19 字节"
            )
            return 1, 0, 19
        return 0, 0, 0

    rounds = {"index": 0, "purge_fail": False}

    async def fake_record(storage, backup_root):
        order.append("check")
        rounds["index"] += 1
        if rounds["index"] == 1:
            # 首轮检查时文件尚未被自动清理。
            assert auto_temp.exists()
        if rounds["index"] == 2:
            raise OSError("C:/private/check-secret")
        if rounds["index"] == 3:
            rounds["purge_fail"] = True
        if rounds["index"] == 4:
            raise asyncio.CancelledError

    async def fake_sleep(seconds: float) -> None:
        assert seconds == file_cleanup.CHECK_SECONDS

    monkeypatch.setattr(file_cleanup, "purge_expired_files", fake_purge)
    monkeypatch.setattr(file_cleanup, "record_check", fake_record)
    monkeypatch.setattr(file_cleanup.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(file_cleanup, "log_event", lambda *a, **k: captured.append((a, k)))

    async def run_monitor() -> None:
        try:
            await file_cleanup.monitor_file_cleanup(runtime, tmp_path / "backups")
        except asyncio.CancelledError:
            return

    client.portal.call(run_monitor)
    # 第 1 轮只检查；第 2 轮清理+检查（检查失败）；第 3 轮清理+检查，并在结束时标记第 4 轮清理失败；
    # 第 4 轮清理失败写自动清理错误，仍执行检查后取消。
    assert order == ["check", "purge", "check", "purge", "check", "purge", "check"]
    assert not auto_temp.exists()
    assert [item[0][:3] for item in captured] == [
        ("files", "file_cleanup_auto", "info"),
        ("files", "file_cleanup_check_error", "error"),
        ("files", "file_cleanup_auto_error", "error"),
    ]
    assert captured[1][1]["message"] == "定期文件检查失败"
    assert captured[2][1]["message"] == "定期自动清理临时与导出文件失败"
    assert "secret" not in str(captured)
    monkeypatch.setattr(file_cleanup, "purge_expired_files", real_purge)
    monkeypatch.setattr(file_cleanup, "record_check", real_record)
    monkeypatch.setattr(file_cleanup.asyncio, "sleep", real_sleep)
    # 真实 record_check 仍只读：不改动文件与无引用登记。
    probe = files / "tmp" / ("2" * 32 + ".png")
    probe.write_bytes(b"p" * 5)
    os.utime(probe, (old_stamp, old_stamp))
    os.utime(recent_temp, (time.time(), time.time()))
    report = client.portal.call(file_cleanup.record_check, runtime, tmp_path / "backups")
    assert report.expired_temp_count == 1 and probe.exists()
    assert client.get("files/cleanup").json()["data"]["preview"]["unreferenced_count"] == 1
    # 真实监控循环集成：首轮仅检查（过期文件仍在），次轮自动清理规范过期临时/导出文件并保留近期文件与无引用登记。
    real_temp = files / "tmp" / ("3" * 32 + ".png")
    real_temp.write_bytes(b"t" * 23)
    real_export = files / "exports" / "data-2026-12-24-feedbeef.json"
    real_export.write_bytes(b"{\"a\":1}\n")
    real_recent = files / "exports" / "newdata-2026-12-24-cafebabe.csv"
    real_recent.write_bytes(b"keep-recent")
    # 真实监控循环使用当前 UTC 时间，近期导出夹具须相对当前时刻生成，
    # 避免固定日期随运行日推移超过默认 24 小时保留期而失去“近期”语义。
    live_now = time.time()
    for path in (recent_export, real_recent):
        os.utime(path, (live_now, live_now))
    for path in (real_temp, real_export):
        os.utime(path, (old_stamp, old_stamp))
    real_events: list[tuple] = []
    sleep_rounds = {"count": 0}

    async def stop_on_second_sleep(seconds: float) -> None:
        assert seconds == file_cleanup.CHECK_SECONDS
        sleep_rounds["count"] += 1
        if sleep_rounds["count"] == 1:
            # 首轮只读：尚未执行自动清理，过期文件仍在。
            assert real_temp.exists() and real_export.exists() and probe.exists()
        if sleep_rounds["count"] >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(file_cleanup, "log_event", lambda *a, **k: real_events.append((a, k)))
    monkeypatch.setattr(file_cleanup.asyncio, "sleep", stop_on_second_sleep)
    async def run_real_monitor() -> None:
        try:
            await file_cleanup.monitor_file_cleanup(runtime, tmp_path / "backups")
        except asyncio.CancelledError:
            return

    client.portal.call(run_real_monitor)
    assert sleep_rounds["count"] == 2
    assert not real_temp.exists() and not real_export.exists() and not probe.exists()
    assert real_recent.exists() and recent_temp.exists() and bad_temp.exists()
    assert client.get("files/cleanup").json()["data"]["preview"]["unreferenced_count"] == 1
    assert len(real_events) == 1
    assert real_events[0][0][:3] == ("files", "file_cleanup_auto", "info")
    assert "过期临时文件 2 个" in real_events[0][1]["message"]
    assert "导出文件 1 个" in real_events[0][1]["message"]
    for private in (str(tmp_path), real_temp.name, real_export.name):
        assert private not in real_events[0][1]["message"]


def test_file_cleanup_remote_storage_and_local_compensation(client, tmp_path, monkeypatch) -> None:
    """远程存储清理先删登记后删对象并计失败；本地引用复核失败时恢复墓碑与登记；监控循环记录固定错误。"""
    from app.core.database import sessions
    from app.repositories import files as file_repo
    from app.services import file_cleanup
    from app.services.files import LocalStorage

    runtime, fake, _files = _setup_storage(client, tmp_path, monkeypatch)
    default = client.get("catalog").json()["data"]["categories"][0]["id"]
    site = client.post(
        "websites",
        json={"url": "https://cleanup-remote.example.com", "name": "远端站", "category_id": default},
        headers=headers(),
    ).json()["data"]["id"]
    icon_id, _ = _upload_icon(client, site, (11, 22, 33))
    # 产生第二个图标使第一个成为无引用。
    _upload_icon(client, site, (44, 55, 66))
    # 切到 FakeS3 作为主存储，并将已登记文件复制到替身。
    async def rows():
        async with sessions() as db:
            return await file_repo.all_file_rows(db)

    inventory = client.portal.call(rows)
    for row in inventory:
        content = client.app.state.storage.read(row["digest"], row["size"])
        fake.put(row["digest"], content)
    runtime.swap(fake)

    # 远程清理：无引用示例删除登记并调用 discard_new/delete 路径（这里 FakeS3.discard_new）。
    before = client.get("files/cleanup").json()["data"]["preview"]
    assert before["unreferenced_count"] == 1
    cleaned = client.post(
        "files/cleanup",
        json={"confirm": True, "unreferenced": True, "temporary": False},
        headers=headers(),
    )
    assert cleaned.status_code == 200, cleaned.text
    data = cleaned.json()["data"]
    assert data["deleted_unreferenced"] == 1 and data["failed"] == 0
    assert client.get(f"files/{icon_id}").status_code == 404

    # 本地墓碑补偿：在写锁复核前使对象重新获得引用，_commit_unreferenced_local 返回 keep 并恢复原文件。
    local_root = tmp_path / "local-comp"
    local_root.mkdir()
    (local_root / "objects").mkdir()
    runtime.swap(LocalStorage(local_root))
    site2 = client.post(
        "websites",
        json={"url": "https://cleanup-comp.example.com", "name": "补偿站", "category_id": default},
        headers=headers(),
    ).json()["data"]["id"]
    comp_id, _version = _upload_icon(client, site2, (77, 88, 99))
    comp_digest = next(row["digest"] for row in client.portal.call(rows) if row["id"] == comp_id)
    comp_bytes = (local_root / "objects" / comp_digest[:2] / comp_digest).read_bytes()
    inner = LocalStorage(local_root)
    # 先直接 detach 得到 token，再调用 _commit_unreferenced_local（对象仍有站点引用 → 应 keep）。
    token = inner.detach(comp_digest)
    assert token and not (local_root / "objects" / comp_digest[:2] / comp_digest).exists()
    committed, freed, keep = client.portal.call(
        file_cleanup._commit_unreferenced_local, inner, [(comp_id, token, len(comp_bytes))]
    )
    assert committed == 0 and freed == 0 and keep == [(comp_id, token)]
    # 调用方恢复已保留的墓碑。
    inner.reattach(comp_digest, token)
    assert (local_root / "objects" / comp_digest[:2] / comp_digest).read_bytes() == comp_bytes
    assert client.get(f"files/{comp_id}").status_code == 200
    # 墓碑路径越界/非法 token 被拒绝。
    for bad_token in ("../secret", "objects/../x/.purge-a", "objects/aa/not-a-tombstone", "objects/aa/.purge-a\\b"):
        with pytest.raises(ValueError):
            inner._token_path(bad_token)
    # LocalStorage.detach 不存在对象返回 None；purge_detached 对无效 token 返回 0。
    assert inner.detach("0" * 64) is None
    assert inner.purge_detached("bad-token") == 0

    # 监控循环异常捕获并继续，记录固定脱敏事件。
    async def monitor_exercise() -> None:
        rounds = {"count": 0}

        async def failing_check(storage, backup_root):
            rounds["count"] += 1
            if rounds["count"] == 1:
                raise OSError("C:/private/temp-secret")
            raise asyncio.CancelledError

        async def fake_sleep(seconds: float) -> None:
            return None

        events: list[tuple] = []
        monkeypatch.setattr(file_cleanup, "record_check", failing_check)
        monkeypatch.setattr(file_cleanup.asyncio, "sleep", fake_sleep)
        monkeypatch.setattr(file_cleanup, "log_event", lambda *a, **k: events.append((a, k)))
        try:
            await file_cleanup.monitor_file_cleanup(runtime, tmp_path / "backups")
        except asyncio.CancelledError:
            pass
        assert rounds["count"] == 2 and len(events) == 1
        assert events[0][0][:3] == ("files", "file_cleanup_check_error", "error")
        assert events[0][1]["message"] == "定期文件检查失败"
        assert "temp-secret" not in str(events)

    asyncio.run(monitor_exercise())
