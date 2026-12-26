"""R19 独立备份位置：S3 兼容桶/前缀存放逻辑备份 ZIP，与业务主存储相互独立。"""

from __future__ import annotations

import io
import shutil
import sqlite3
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from PIL import Image


def headers(key: str | None = None) -> dict[str, str]:
    return {"Idempotency-Key": key or str(uuid4())}


def _png(color: tuple[int, int, int]) -> bytes:
    stream = io.BytesIO()
    Image.new("RGB", (64, 64), color).save(stream, format="PNG")
    return stream.getvalue()


class FakeBackupBucket:
    """本地目录模拟 S3 备份桶：独立前缀、墓碑隐藏与恢复语义。"""

    kind = "s3"

    def __init__(self, root: Path, prefix: str = "backups") -> None:
        self.root = root
        self.prefix = prefix
        self.root.mkdir(parents=True, exist_ok=True)
        self.available = True
        self.writes: list[str] = []
        self.hidden: list[str] = []
        self.discarded: list[str] = []

    def _key(self, name: str) -> str:
        return f"{self.prefix}/{name}" if self.prefix else name

    def _path(self, name: str) -> Path:
        target = (self.root / self._key(name)).resolve()
        assert target.is_relative_to(self.root.resolve())
        return target

    def exists(self, name: str) -> bool:
        path = self._path(name)
        return path.is_file() and path.stat().st_size > 0

    def size(self, name: str) -> int | None:
        return self._path(name).stat().st_size if self.exists(name) else None

    def read_bytes(self, name: str) -> bytes:
        if not self.available:
            raise OSError("bucket unavailable")
        path = self._path(name)
        if not path.is_file():
            raise FileNotFoundError("missing backup")
        return path.read_bytes()

    def write_bytes(self, name: str, content: bytes) -> None:
        if not self.available:
            raise OSError("bucket unavailable")
        path = self._path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        self.writes.append(name)

    def remove(self, name: str) -> None:
        self._path(name).unlink(missing_ok=True)

    def free(self) -> int | None:
        return None

    def hide(self, name: str, tombstone: str) -> None:
        if not self.available:
            raise OSError("bucket unavailable")
        self.hidden.append(tombstone)
        source = self._path(name)
        if source.is_file():
            shutil.copyfile(source, self._path(tombstone))
            source.unlink()

    def unhide(self, tombstone: str, name: str) -> None:
        target = self._path(name)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self._path(tombstone), target)

    def discard_hidden(self, tombstone: str) -> None:
        self.discarded.append(tombstone)
        self._path(tombstone).unlink(missing_ok=True)

    def probe_write(self) -> bool:
        return self.available


def _setup(client, tmp_path: Path, monkeypatch) -> tuple[object, FakeBackupBucket, Path]:
    from app.services.files import LocalStorage

    files = tmp_path / "files"
    backups = tmp_path / "local-backups"
    files.mkdir(exist_ok=True)
    backups.mkdir(exist_ok=True)
    monkeypatch.setenv("ANYDOOR_STORAGE_ROOT", str(files))
    monkeypatch.setenv("ANYDOOR_BACKUP_ROOT", str(backups))
    client.app.state.storage = LocalStorage(files)
    client.app.state.backup_root = backups
    bucket = FakeBackupBucket(tmp_path / "bucket")
    client.app.state.backup_s3_store = bucket
    client.app.state.backup_location = bucket
    return client.app.state.storage, bucket, backups


def _create_site(client, tmp_path: Path, monkeypatch) -> tuple[object, FakeBackupBucket, Path]:
    storage, bucket, backups = _setup(client, tmp_path, monkeypatch)
    default = client.get("catalog").json()["data"]["categories"][0]["id"]
    created = client.post(
        "websites",
        json={
            "url": f"https://bucket-{uuid4().hex[:8]}.example.com",
            "name": "桶站点",
            "category_id": default,
        },
        headers=headers(),
    )
    assert created.status_code == 201, created.text
    site_id = created.json()["data"]["id"]
    version = next(
        row["version"]
        for row in client.get("catalog?page_size=200").json()["data"]["items"]
        if row["id"] == site_id
    )
    uploaded = client.put(
        f"websites/{site_id}/icon?version={version}",
        content=_png((20, 130, 220)),
        headers={**headers(), "Content-Type": "application/octet-stream"},
    )
    assert uploaded.status_code == 200, uploaded.text
    return storage, bucket, backups


def _run(client, task_id: str, real) -> dict:
    for _ in range(20):
        detail = client.get(f"tasks/{task_id}").json()["data"]
        if detail["status"] in ("succeeded", "failed", "partial", "interrupted"):
            return detail
        client.portal.call(real, client.app.state.storage, client.app.state.backup_location)
    raise AssertionError("task not finished")


def test_s3_backup_location_creates_lists_verifies_downloads_and_cleans_up(
    client, tmp_path, monkeypatch
) -> None:
    """备份 ZIP 写入独立 S3 位置，不写本地备份目录；校验、下载、预览与删除均可用。"""
    from app.services import task_worker as worker
    from app.services.backup_store import LocalBackupStore, backup_location, location_kind

    real = worker.process_one
    _storage, bucket, backups = _create_site(client, tmp_path, monkeypatch)
    materialized = tmp_path / "materialized"
    materialized.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(materialized))
    created = client.post("tasks/backup", json={"scope": "full"}, headers=headers())
    assert created.status_code == 202, created.text
    backup_id = created.json()["data"]["task_id"]
    detail = _run(client, backup_id, real)
    assert detail["status"] == "succeeded", detail

    assert len(bucket.writes) == 1 and bucket.writes[0].endswith(".zip")
    stored_name = bucket.writes[0]
    assert list(backups.glob("*.zip")) == []
    assert location_kind(bucket) == "s3"

    listing = client.get("backups?page_size=50").json()["data"]
    row = next(item for item in listing["items"] if item["id"] == backup_id)
    assert row["size"] and row["size"] > 0
    usage = client.get("backups/usage").json()["data"]
    assert usage["available"] >= 1 and usage["unavailable"] == 0
    assert usage["bytes"] >= row["size"]
    assert usage["free"] is None

    checked = client.get(f"backups/{backup_id}/verification")
    assert checked.status_code == 200, checked.text
    payload = checked.json()["data"]
    assert payload["format"] == 1 and payload["websites"] >= 1
    assert payload["storage_type"] == "local"
    assert not list(materialized.glob("anydoor-backup-*"))

    preview = client.get(f"backups/{backup_id}/preview?mode=full")
    assert preview.status_code == 200, preview.text
    assert "items" in preview.json()["data"]
    assert preview.json()["data"]["backup_free"] is None
    assert not list(materialized.glob("anydoor-backup-*"))

    downloaded = client.get(f"backups/{backup_id}/download")
    assert downloaded.status_code == 200 and downloaded.content[:2] == b"PK"
    assert not list(materialized.glob("anydoor-backup-*"))

    assert client.delete(f"backups/{backup_id}?version=0", headers=headers()).status_code == 422
    deleted = client.delete(f"backups/{backup_id}?version=0&confirmed=true", headers=headers())
    assert deleted.status_code == 200, deleted.text
    assert not bucket.exists(stored_name)
    assert bucket.discarded and bucket.hidden
    assert list(backups.glob("*.zip")) == []
    assert backup_location(client.app.state.backup_location) is bucket
    del LocalBackupStore


def test_s3_backup_location_full_restore_and_failure_keeps_source(
    client, tmp_path, monkeypatch
) -> None:
    """S3 备份位置下可完成全量恢复；对象存储失败时删除保留原对象与登记。"""
    from app.services import task_worker as worker

    real = worker.process_one
    _storage, bucket, backups = _create_site(client, tmp_path, monkeypatch)
    created = client.post("tasks/backup", json={"scope": "full"}, headers=headers())
    backup_id = created.json()["data"]["task_id"]
    assert _run(client, backup_id, real)["status"] == "succeeded"

    preview = client.get(f"backups/{backup_id}/preview?mode=full").json()["data"]
    restored = client.post(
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
    assert restored.status_code == 202, restored.text
    restore_id = restored.json()["data"]["task_id"]
    detail = _run(client, restore_id, real)
    assert detail["status"] == "succeeded", detail
    assert client.get(f"backups/{backup_id}/verification").status_code == 200
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    restored_row = next(row for row in rows if row["name"] == "桶站点")
    assert restored_row["icon"].startswith("/api/v1/files/")
    assert client.get(restored_row["icon"].removeprefix("/api/v1/")).status_code == 200

    stored_name = bucket.writes[0]
    beta = client.get("backups?page_size=50").json()["data"]["items"]
    version = next(item["version"] for item in beta if item["id"] == backup_id)
    bucket.available = False
    failed = client.delete(
        f"backups/{backup_id}?version={version}&confirmed=true", headers=headers()
    )
    assert failed.status_code == 409
    bucket.available = True
    assert bucket.exists(stored_name)
    assert any(
        row["id"] == backup_id
        for row in client.get("backups?page_size=50").json()["data"]["items"]
    )
    assert list(backups.glob("*.zip")) == []


def test_s3_self_check_reports_bucket_read_write_cleanup_and_redacts(monkeypatch) -> None:
    """S3 存储检查通过独立探针核对桶可达/可写/可读/清理，不暴露端点或凭据。"""
    from app.services.files import storage_self_check
    from app.services.s3_storage import S3Settings, S3Storage

    class Body:
        def __init__(self, content: bytes) -> None:
            self.content = content

        def read(self, size: int) -> bytes:
            return self.content[:size]

        def close(self) -> None:
            return None

    class Client:
        def __init__(self) -> None:
            self.objects: dict[str, bytes] = {}
            self.fail_write = False

        def head_bucket(self, Bucket: str) -> dict:
            assert Bucket == "bucket"
            return {}

        def put_object(self, Bucket: str, Key: str, Body: bytes) -> dict:
            if self.fail_write:
                raise OSError("write failed")
            self.objects[Key] = Body
            return {}

        def get_object(self, Bucket: str, Key: str) -> dict:
            return {"Body": Body(self.objects[Key])}

        def delete_object(self, Bucket: str, Key: str) -> dict:
            self.objects.pop(Key, None)
            return {}

    storage = S3Storage.__new__(S3Storage)
    storage.bucket = "bucket"
    storage._errors = (OSError,)
    storage.client = Client()
    report = storage_self_check(storage)
    assert report == {
        "storage_type": "s3",
        "root_exists": True,
        "layout_valid": True,
        "readable": True,
        "writable": True,
        "cleanup": True,
        "free": None,
    }
    assert storage.client.objects == {}
    storage.client.fail_write = True
    broken = storage_self_check(storage)
    assert broken["storage_type"] == "s3" and broken["root_exists"] is True
    assert broken["writable"] is False and broken["readable"] is False
    assert storage.client.objects == {}

    settings = S3Settings(
        endpoint="https://s3.example.com",
        bucket="bucket",
        access_key="key",
        secret_key="secret",
    )
    assert str(settings.endpoint) == "https://s3.example.com/"
    del monkeypatch, S3Settings


def test_backup_s3_settings_are_independent_and_validate_client_contract(
    tmp_path: Path, monkeypatch
) -> None:
    """独立备份 S3 配置与业务桶隔离，默认保持本地，前缀与凭据校验后创建受限客户端。"""
    from pydantic import ValidationError

    from app.services.backup_store import LocalBackupStore, build_backup_location
    from app.services.s3_storage import BackupS3Settings, S3BackupStore

    for name in (
        "ANYDOOR_BACKUP_S3_ENDPOINT",
        "ANYDOOR_BACKUP_S3_BUCKET",
        "ANYDOOR_BACKUP_S3_REGION",
        "ANYDOOR_BACKUP_S3_ACCESS_KEY",
        "ANYDOOR_BACKUP_S3_SECRET_KEY",
        "ANYDOOR_BACKUP_S3_PREFIX",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANYDOOR_S3_ENDPOINT", "https://files.example.com")
    monkeypatch.setenv("ANYDOOR_S3_BUCKET", "business-bucket")
    monkeypatch.setenv("ANYDOOR_S3_ACCESS_KEY", "business-key")
    monkeypatch.setenv("ANYDOOR_S3_SECRET_KEY", "business-secret")

    default = BackupS3Settings()
    assert default.enabled() is False
    local = build_backup_location(tmp_path)
    assert isinstance(local, LocalBackupStore)
    assert local.kind == "local" and local.root == tmp_path

    for kwargs in (
        {"endpoint": "http://backup.example.com"},
        {"bucket": "UPPER-BUCKET"},
        {"prefix": "team//backups"},
    ):
        with pytest.raises(ValidationError):
            BackupS3Settings(**kwargs)
    with pytest.raises(ValueError, match="完整配置"):
        BackupS3Settings(bucket="backup-bucket").enabled()

    settings = BackupS3Settings(
        endpoint="https://backup.example.com",
        bucket="backup-bucket",
        region="eu-west-1",
        access_key="backup-key",
        secret_key="backup-secret",
        prefix="/team/backups/",
    )
    assert settings.enabled() is True and settings.prefix == "team/backups"
    store = S3BackupStore(settings)
    try:
        assert store.kind == "s3" and store.bucket == "backup-bucket"
        assert store.prefix == "team/backups"
        assert store._key("package.zip") == "team/backups/package.zip"
        for bad_name in ("", "../package.zip", "nested/package.zip", "package.zip\n"):
            with pytest.raises(ValueError):
                store._key(bad_name)
        meta = store.client.meta
        assert meta.endpoint_url == "https://backup.example.com/"
        assert meta.config.s3 == {"addressing_style": "path"}
        assert meta.config.request_checksum_calculation == "when_required"
        assert meta.config.response_checksum_validation == "when_required"
        assert "backup-key" not in repr(settings)
        assert "backup-secret" not in repr(settings)
    finally:
        store.close()


def test_s3_backup_store_distinguishes_missing_object_from_storage_error() -> None:
    """真实 S3BackupStore 仅将 404/NoSuchKey 视为缺失，其他服务错误向上报告为存储异常。"""
    from botocore.exceptions import BotoCoreError, ClientError

    from app.services.s3_storage import S3BackupStore

    class Client:
        code = "404"

        def head_object(self, **kwargs: object) -> dict:
            raise ClientError(
                {
                    "Error": {
                        "Code": self.code,
                        "Message": "secret endpoint credential",
                    }
                },
                "HeadObject",
            )

    client = Client()
    store = S3BackupStore.__new__(S3BackupStore)
    store.bucket = "backup-bucket"
    store.prefix = "team/backups"
    store._storage = SimpleNamespace(client=client, _errors=(ClientError, BotoCoreError))

    for missing_code in ("404", "NoSuchKey"):
        client.code = missing_code
        assert store.exists("package.zip") is False

    client.code = "InternalError"
    with pytest.raises(OSError) as caught:
        store.exists("package.zip")
    message = str(caught.value)
    for secret in ("secret endpoint", "backup-bucket", "team/backups"):
        assert secret not in message


def test_s3_backup_store_adapter_prefix_crud_and_tombstones() -> None:
    """真实 S3BackupStore 适配器按独立前缀写读、复制墓碑、回滚与清理，并关闭响应流。"""
    from botocore.exceptions import BotoCoreError, ClientError

    from app.services.s3_storage import S3BackupStore

    class Body:
        def __init__(self, content: bytes) -> None:
            self.content = content
            self.closed = False

        def read(self, size: int = -1) -> bytes:
            return self.content if size < 0 else self.content[:size]

        def close(self) -> None:
            self.closed = True

    class Client:
        def __init__(self) -> None:
            self.objects: dict[str, bytes] = {}
            self.calls: list[tuple[str, str, object]] = []
            self.bodies: list[Body] = []
            self.fail_operation: str | None = None

        def _fail(self, operation: str) -> None:
            if self.fail_operation == operation:
                raise ClientError(
                    {"Error": {"Code": "InternalError", "Message": "secret message"}},
                    operation,
                )

        def head_object(self, Bucket: str, Key: str) -> dict:
            self.calls.append(("head", Bucket, Key))
            self._fail("head")
            if Key not in self.objects:
                raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
            return {"ContentLength": len(self.objects[Key])}

        def put_object(
            self, Bucket: str, Key: str, Body: bytes, ContentType: str | None = None
        ) -> dict:
            self.calls.append(("put", Bucket, (Key, ContentType)))
            self._fail("put")
            self.objects[Key] = bytes(Body)
            return {}

        def get_object(self, Bucket: str, Key: str) -> dict:
            self.calls.append(("get", Bucket, Key))
            self._fail("get")
            if Key not in self.objects:
                raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
            body = Body(self.objects[Key])
            self.bodies.append(body)
            return {"Body": body}

        def delete_object(self, Bucket: str, Key: str) -> dict:
            self.calls.append(("delete", Bucket, Key))
            self._fail("delete")
            self.objects.pop(Key, None)
            return {}

        def copy_object(self, Bucket: str, Key: str, CopySource: dict) -> dict:
            self.calls.append(("copy", Bucket, (Key, CopySource)))
            self._fail("copy")
            source = CopySource["Key"]
            if source not in self.objects:
                raise ClientError({"Error": {"Code": "NoSuchKey"}}, "CopyObject")
            self.objects[Key] = self.objects[source]
            return {}

    client = Client()
    store = S3BackupStore.__new__(S3BackupStore)
    store.bucket = "backup-bucket"
    store.prefix = "team/backups"
    store._storage = SimpleNamespace(client=client, _errors=(ClientError, BotoCoreError))

    name = "package.zip"
    key = "team/backups/package.zip"
    payload = b"PK\x03\x04payload"
    assert store.exists(name) is False
    assert store.size(name) is None
    with pytest.raises(FileNotFoundError):
        store.read_bytes(name)
    store.write_bytes(name, payload)
    assert client.objects[key] == payload
    assert client.calls[-1] == (
        "put",
        "backup-bucket",
        (key, "application/zip"),
    )
    assert store.exists(name) is True and store.size(name) == len(payload)
    assert store.read_bytes(name) == payload
    assert client.bodies[-1].closed is True

    tombstone = ".deleting-hidden.zip"
    store.hide(name, tombstone)
    assert key not in client.objects
    assert client.objects["team/backups/.deleting-hidden.zip"] == payload
    store.unhide(tombstone, name)
    assert client.objects[key] == payload
    assert "team/backups/.deleting-hidden.zip" not in client.objects
    store.hide(name, tombstone)
    store.discard_hidden(tombstone)
    assert client.objects == {}
    assert store.probe_write() is True and client.objects == {}

    store.write_bytes(name, b"data")
    client.fail_operation = "get"
    with pytest.raises(OSError) as caught:
        store.read_bytes(name)
    assert "secret message" not in str(caught.value)


def test_s3_backup_location_upload_retry_expiry_and_restart(
    client, tmp_path: Path, monkeypatch
) -> None:
    """S3 备份位置覆盖重启核对、上传幂等、下载与到期清理，全过程不写本地备份目录。"""
    from app.services import task_worker as worker
    from app.services.backup_expiry import expire_backups

    real = worker.process_one
    db_path = tmp_path / "test.db"
    storage, bucket, backups = _create_site(client, tmp_path, monkeypatch)
    created = client.post("tasks/backup", json={"scope": "full"}, headers=headers())
    assert created.status_code == 202, created.text
    seed_id = created.json()["data"]["task_id"]
    seed_detail = _run(client, seed_id, real)
    assert seed_detail["status"] == "succeeded", seed_detail
    file_id = str(seed_detail["items"][0]["site_id"])
    assert len(bucket.writes) == 1
    stored_name = bucket.writes[0]
    package_bytes = bucket.read_bytes(stored_name)
    assert package_bytes[:2] == b"PK" and list(backups.glob("*.zip")) == []

    # 重启核对：已有合法远端对象直接复用；损坏对象拒绝覆盖并返回脱敏失败。
    assert client.portal.call(worker.run_backup, storage, bucket, UUID(file_id)) == ""
    assert len(bucket.writes) == 1
    bucket._path(stored_name).write_bytes(b"corrupt-remote-backup")
    failed_restart = client.portal.call(worker.run_backup, storage, bucket, UUID(file_id))
    assert failed_restart.startswith("备份失败")
    assert bucket.read_bytes(stored_name) == b"corrupt-remote-backup"
    assert len(bucket.writes) == 1
    bucket._path(stored_name).write_bytes(package_bytes)

    # 清理种子记录后将同一合法 ZIP 上传到独立 S3 位置：写入对象、同键重放不重复写。
    seed_row = next(
        row for row in client.get("backups?page_size=50").json()["data"]["items"]
        if row["id"] == seed_id
    )
    removed = client.delete(
        f"backups/{seed_id}?version={seed_row['version']}&confirmed=true", headers=headers()
    )
    assert removed.status_code == 200, removed.text
    bucket.writes.clear()
    upload_key = str(uuid4())
    uploaded = client.post(
        "backups/upload",
        content=package_bytes,
        headers={**headers(upload_key), "Content-Type": "application/zip"},
    )
    assert uploaded.status_code == 201, uploaded.text
    uploaded_id = uploaded.json()["data"]["task_id"]
    assert len(bucket.writes) == 1 and list(backups.glob("*.zip")) == []
    replay = client.post(
        "backups/upload",
        content=package_bytes,
        headers={**headers(upload_key), "Content-Type": "application/zip"},
    )
    assert replay.status_code == 201 and replay.json()["data"]["task_id"] == uploaded_id
    assert len(bucket.writes) == 1
    row = next(
        item for item in client.get("backups?page_size=50").json()["data"]["items"]
        if item["id"] == uploaded_id
    )
    assert row["size"] == len(package_bytes) and row["locked"] is True
    materialized = tmp_path / "materialized"
    materialized.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(materialized))
    downloaded = client.get(f"backups/{uploaded_id}/download")
    assert downloaded.status_code == 200 and downloaded.content == package_bytes
    assert not list(materialized.glob("anydoor-backup-*"))
    assert list(backups.glob("*.zip")) == []

    # 解锁并置为 40 天前：到期清理通过 S3 墓碑完成，登记与对象同步移除。
    unlocked = client.put(
        f"backups/{uploaded_id}",
        json={"version": row["version"], "locked": False, "name": "S3 上传备份", "note": ""},
        headers=headers(),
    )
    assert unlocked.status_code == 200, unlocked.text
    old = (datetime.now(UTC) - timedelta(days=40)).isoformat()
    with sqlite3.connect(db_path, timeout=10) as db:
        db.execute("UPDATE tasks SET ended_at=? WHERE id=?", (old, uploaded_id))
        db.commit()
    uploaded_name = bucket.writes[0]
    assert client.portal.call(expire_backups, bucket) == 1
    assert not bucket.exists(uploaded_name)
    assert not list(bucket.root.rglob(".expiring-*"))
    assert client.get(f"tasks/{uploaded_id}").status_code == 404


def test_s3_backup_delete_unavailable_bucket_preserves_record_and_object(
    client, tmp_path: Path, monkeypatch
) -> None:
    """备份桶不可达时删除返回 409，数据库登记与远端对象均保留；恢复后重试成功。"""
    from app.services import task_worker as worker

    class OutageBucket(FakeBackupBucket):
        def exists(self, name: str) -> bool:
            if not self.available:
                raise OSError("bucket unavailable")
            return super().exists(name)

    real = worker.process_one
    _storage, _bucket, backups = _create_site(client, tmp_path, monkeypatch)
    bucket = OutageBucket(tmp_path / "outage-bucket")
    client.app.state.backup_s3_store = bucket
    client.app.state.backup_location = bucket
    created = client.post("tasks/backup", json={"scope": "full"}, headers=headers())
    assert created.status_code == 202, created.text
    backup_id = created.json()["data"]["task_id"]
    detail = _run(client, backup_id, real)
    assert detail["status"] == "succeeded", detail
    stored_name = bucket.writes[0]
    stored_path = bucket._path(stored_name)
    assert stored_path.is_file() and list(backups.glob("*.zip")) == []

    bucket.available = False
    failed = client.delete(
        f"backups/{backup_id}?version=0&confirmed=true", headers=headers()
    )
    assert failed.status_code == 409, failed.text
    assert failed.json()["code"] == "BACKUP_BUSY"
    assert stored_path.is_file()
    assert client.get(f"tasks/{backup_id}").status_code == 200
    assert any(
        row["id"] == backup_id
        for row in client.get("backups?page_size=50").json()["data"]["items"]
    )

    bucket.available = True
    retried = client.delete(
        f"backups/{backup_id}?version=0&confirmed=true", headers=headers()
    )
    assert retried.status_code == 200, retried.text
    assert not stored_path.exists()
    assert not list(bucket.root.rglob(".deleting-*"))
    assert client.get(f"tasks/{backup_id}").status_code == 404


def test_s3_backup_location_does_not_break_s3_to_local_migration(
    tmp_path: Path, monkeypatch
) -> None:
    """独立 S3 备份位置启用时，真实后台 worker 仍能按数据库目录定位本地目标并回迁。"""
    import time

    from alembic import command
    from alembic.config import Config
    from fastapi.testclient import TestClient
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import create_async_engine

    from app import main
    from app.core import database
    from app.services import s3_storage

    files = tmp_path / "files"
    backups = tmp_path / "backups"
    files.mkdir()
    backups.mkdir()
    url = "sqlite+aiosqlite:///" + (tmp_path / "test.db").as_posix()
    monkeypatch.setenv("ANYDOOR_DATABASE_URL", url)
    monkeypatch.setenv("ANYDOOR_STORAGE", "s3")
    monkeypatch.setenv("ANYDOOR_BACKUP_ROOT", str(backups))
    monkeypatch.delenv("ANYDOOR_STORAGE_ROOT", raising=False)
    monkeypatch.setenv("ANYDOOR_METADATA_HOSTS", "")
    monkeypatch.setenv("ANYDOOR_S3_ENDPOINT", "https://files.example.com")
    monkeypatch.setenv("ANYDOOR_S3_BUCKET", "business-bucket")
    monkeypatch.setenv("ANYDOOR_S3_ACCESS_KEY", "business-key")
    monkeypatch.setenv("ANYDOOR_S3_SECRET_KEY", "business-secret")
    monkeypatch.setenv("ANYDOOR_BACKUP_S3_ENDPOINT", "https://backup.example.com")
    monkeypatch.setenv("ANYDOOR_BACKUP_S3_BUCKET", "backup-bucket")
    monkeypatch.setenv("ANYDOOR_BACKUP_S3_ACCESS_KEY", "backup-key")
    monkeypatch.setenv("ANYDOOR_BACKUP_S3_SECRET_KEY", "backup-secret")
    monkeypatch.setenv("ANYDOOR_BACKUP_S3_PREFIX", "team/backups")

    class FakeS3:
        kind = "s3"

        def __init__(self, settings: object) -> None:
            self.settings = settings
            self.objects: dict[str, bytes] = {}
            self.closed = False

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

        def close(self) -> None:
            self.closed = True

    backup_stores = []

    class FakeBackupStore(FakeBackupBucket):
        def __init__(self, settings: object) -> None:
            super().__init__(tmp_path / "remote-backups", prefix=str(getattr(settings, "prefix", "")))
            self.closed = False
            backup_stores.append(self)

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(s3_storage, "S3Storage", FakeS3)
    monkeypatch.setattr(s3_storage, "S3BackupStore", FakeBackupStore)
    engine = create_async_engine(url)
    event.listen(engine.sync_engine, "connect", database.enable_foreign_keys)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(main, "engine", engine)
    monkeypatch.setitem(database.sessions.kw, "bind", engine)
    command.upgrade(Config("alembic.ini"), "head")

    import asyncio

    try:
        with TestClient(main.app, base_url="http://testserver/api/v1/") as http:
            default = http.get("catalog").json()["data"]["categories"][0]["id"]
            site = http.post(
                "websites",
                json={
                    "url": "https://s3-backup-migrate.example.com",
                    "name": "回迁站",
                    "category_id": default,
                },
                headers=headers(),
            )
            assert site.status_code == 201, site.text
            site_id = site.json()["data"]["id"]
            row = next(
                item for item in http.get("catalog?page_size=200").json()["data"]["items"]
                if item["id"] == site_id
            )
            uploaded = http.put(
                f"websites/{site_id}/icon?version={row['version']}",
                content=_png((120, 60, 20)),
                headers={**headers(), "Content-Type": "application/octet-stream"},
            )
            assert uploaded.status_code == 200, uploaded.text
            assert isinstance(http.app.state.backup_location, FakeBackupStore)
            assert http.get("storage/status").json()["data"]["active"] == "s3"

            started = http.post("storage/migrate", json={"target": "local"}, headers=headers())
            assert started.status_code == 202, started.text
            task_id = started.json()["data"]["task_id"]
            detail: dict = {}
            for _ in range(200):
                detail = http.get(f"tasks/{task_id}").json()["data"]
                if detail["status"] in ("succeeded", "failed", "partial", "interrupted"):
                    break
                time.sleep(0.05)
            assert detail["status"] == "succeeded", detail
            status = http.get("storage/status").json()["data"]
            assert status["active"] == "local" and status["overridden"] is True
            icon = next(
                item["icon"] for item in http.get("catalog?page_size=200").json()["data"]["items"]
                if item["id"] == site_id
            )
            assert icon.startswith("/api/v1/files/")
            assert http.get(icon.removeprefix("/api/v1/")).status_code == 200
            assert list((files / "objects").rglob("*"))
        assert backup_stores and backup_stores[0].closed is True
    finally:
        asyncio.run(engine.dispose())
