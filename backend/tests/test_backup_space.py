"""R19/R20 备份统计、只读校验、按需盘点与恢复空间预估回归。"""

import io
import json
import sqlite3
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from PIL import Image


def headers(key: str | None = None) -> dict[str, str]:
    return {"Idempotency-Key": key or str(uuid4())}


def image_bytes(color: tuple[int, int, int]) -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (48, 48), color).save(output, format="PNG")
    return output.getvalue()


def create_site(client, name: str, **extra: object) -> tuple[str, int]:
    response = client.post(
        "websites",
        json={"url": f"https://{name}.example.com", "name": name, **extra},
        headers=headers(),
    )
    assert response.status_code == 201, response.text
    site_id = response.json()["data"]["id"]
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    return site_id, next(row["version"] for row in rows if row["id"] == site_id)


def upload_icon(client, site_id: str, version: int, raw: bytes) -> None:
    response = client.put(
        f"websites/{site_id}/icon?version={version}",
        content=raw,
        headers={**headers(), "Content-Type": "application/octet-stream"},
    )
    assert response.status_code == 200, response.text


def make_backup(client, real_process_one) -> str:
    created = client.post("tasks/backup", json={"scope": "full"}, headers=headers())
    assert created.status_code == 202, created.text
    task_id = created.json()["data"]["task_id"]
    assert client.portal.call(
        real_process_one, client.app.state.storage, client.app.state.backup_root
    ) is True
    detail = client.get(f"tasks/{task_id}").json()["data"]
    assert detail["status"] == "succeeded", detail
    return task_id


def disable_background_worker(monkeypatch):
    from app.services import task_worker

    real = task_worker.process_one

    async def noop(*args, **kwargs) -> bool:
        return False

    monkeypatch.setattr(task_worker, "process_one", noop)
    return real


def use_isolated_roots(client, tmp_path: Path) -> tuple[Path, Path]:
    from app.services.files import LocalStorage

    storage_root = tmp_path / "files"
    storage_root.mkdir(exist_ok=True)
    backup_root = tmp_path / "backups"
    backup_root.mkdir(exist_ok=True)
    client.app.state.storage = LocalStorage(storage_root)
    client.app.state.backup_root = backup_root
    return storage_root, backup_root


def _rewrite_package(package: bytes, *, mutate) -> bytes:
    with ZipFile(io.BytesIO(package)) as source:
        entries = {info.filename: source.read(info.filename) for info in source.infolist()}
    mutate(entries)
    output = io.BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as target:
        for name, content in entries.items():
            target.writestr(name, content)
    return output.getvalue()


def test_backup_summary_and_rows_count_only_explicit_generation_sources(
    client, tmp_path, monkeypatch
) -> None:
    """备份中心统计仅计来源明确的生成任务并排除取消、上传与历史未知。"""
    real = disable_background_worker(monkeypatch)
    _storage, backup_root = use_isolated_roots(client, tmp_path)
    create_site(client, "summary-source")
    generated_ok = make_backup(client, real)
    package = next(backup_root.glob("*.zip")).read_bytes()
    uploaded = client.post(
        "backups/upload",
        content=package,
        headers={**headers(), "Content-Type": "application/zip"},
    )
    assert uploaded.status_code == 201, uploaded.text
    upload_id = uploaded.json()["data"]["task_id"]
    failed_id = client.post("tasks/backup", json={"scope": "full"}, headers=headers()).json()["data"]["task_id"]
    cancelled_id = client.post("tasks/backup", json={"scope": "full"}, headers=headers()).json()["data"]["task_id"]
    assert client.post(
        f"tasks/{cancelled_id}/commands",
        json={"action": "cancel", "version": 1},
        headers=headers(),
    ).status_code == 202
    unknown_zip = backup_root / f"{uuid4()}.zip"
    unknown_zip.write_bytes(package)
    unknown_id = str(uuid4())
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute(
            "UPDATE tasks SET status='failed', origin='manual', started_at=?, ended_at=?, "
            "succeeded=0, failed=1 WHERE id=?",
            ("2026-12-01T00:00:00+00:00", "2026-12-01T00:00:05+00:00", failed_id),
        )
        db.execute(
            "UPDATE tasks SET status='cancelled', origin='manual', ended_at=? WHERE id=?",
            ("2026-12-01T00:00:06+00:00", cancelled_id),
        )
        db.execute(
            "INSERT INTO tasks(id,kind,origin,status,version,created_at,started_at,ended_at,"
            "total,succeeded,failed) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                unknown_id,
                "backup",
                "unknown",
                "succeeded",
                2,
                "2026-11-01T00:00:00+00:00",
                "2026-11-01T00:00:00+00:00",
                "2026-11-01T00:00:01+00:00",
                1,
                1,
                0,
            ),
        )
        db.execute(
            "INSERT INTO task_items(task_id,position,operation_id,site_id,site_version,"
            "status,message,finished_at,payload) VALUES(?,?,?,?,?,?,?,?,?)",
            (unknown_id, 0, str(uuid4()), str(uuid4()), 0, "succeeded", "", "2026-11-01T00:00:01+00:00", None),
        )
        db.execute(
            "UPDATE tasks SET ended_at='2026-12-02T00:00:00+00:00', started_at='2026-12-02T00:00:00+00:00' WHERE id=?",
            (generated_ok,),
        )
    listing = client.get("backups").json()["data"]
    summary = listing["summary"]
    assert summary["registered"] == 3  # generated_ok + upload + unknown
    assert summary["completed"] == 2  # generated_ok + failed
    assert summary["succeeded"] == 1
    assert summary["last_success"] == "2026-12-02T00:00:00+00:00"
    # 最新完成时间：12-02 成功晚于 12-01 失败，因此 latest 为 succeeded。
    assert summary["latest"] == "succeeded"
    rows = {row["id"]: row for row in listing["items"]}
    assert rows[generated_ok]["origin"] == "manual"
    assert rows[upload_id]["origin"] == "upload"
    assert rows[upload_id]["started_at"] is not None
    assert rows[upload_id]["started_at"] == rows[upload_id]["ended_at"]
    assert rows[unknown_id]["origin"] == "unknown"
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute("DELETE FROM task_items")
        db.execute("DELETE FROM tasks")
    empty = client.get("backups").json()["data"]["summary"]
    assert empty == {
        "registered": 0,
        "completed": 0,
        "succeeded": 0,
        "last_success": None,
        "latest": None,
    }


def test_backup_manual_verification_valid_tampered_missing_and_busy(
    client, tmp_path, monkeypatch
) -> None:
    """手动校验只读返回计数摘要，篡改 counts、跨块行、缺文件及并发忙均明确。"""
    real = disable_background_worker(monkeypatch)
    _storage, backup_root = use_isolated_roots(client, tmp_path)
    create_site(client, "verify-source")
    backup_id = make_backup(client, real)
    zip_path = next(backup_root.glob("*.zip"))
    before = zip_path.read_bytes()
    before_tasks = client.get("tasks?kind=backup").json()["data"]["total"]
    response = client.get(f"backups/{backup_id}/verification")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert set(data) == {
        "format", "revision", "database_type", "storage_type",
        "websites", "categories", "files", "checked_at",
    }
    assert data["format"] == 1 and data["revision"].isdigit() and int(data["revision"]) >= 10
    assert data["websites"] == 1 and data["files"] == 0
    assert data["categories"] >= 1
    assert zip_path.read_bytes() == before
    assert client.get("tasks?kind=backup").json()["data"]["total"] == before_tasks
    assert client.get(f"backups/{uuid4()}/verification").status_code == 409
    assert client.get("backups/not-a-uuid/verification").status_code == 422

    def bad_counts(entries: dict[str, bytes]) -> None:
        manifest = json.loads(entries["manifest.json"])
        manifest["counts"]["websites"] = 99
        entries["manifest.json"] = json.dumps(manifest, ensure_ascii=False).encode()

    zip_path.write_bytes(_rewrite_package(before, mutate=bad_counts))
    invalid = client.get(f"backups/{backup_id}/verification")
    assert invalid.status_code == 409 and invalid.json()["code"] == "BACKUP_INVALID"

    # 构造行数跨越 256 KiB 读取块、但每行均合法的两次网站记录。
    def cross_block(entries: dict[str, bytes]) -> None:
        lines = entries["websites.jsonl"].splitlines()
        first = json.loads(lines[0])
        rows = []
        # 两条各约 60 KiB 的记录，第三条跨越 256 KiB 读取块边界；全部在 2 MiB 单行上限内。
        for index, filler in enumerate((60_000, 60_000, 150_000)):
            row = dict(first)
            row["id"] = str(uuid4())
            row["url"] = f"https://cross-block-{index}.example.com/"
            row["url_key"] = sha256(row["url"].encode()).hexdigest()
            row["description"] = "行" * filler
            rows.append(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode())
        content = b"\n".join(rows) + b"\n"
        assert len(content) > 512 * 1024
        entries["websites.jsonl"] = content
        manifest = json.loads(entries["manifest.json"])
        manifest["sha256"]["websites.jsonl"] = sha256(content).hexdigest()
        manifest["counts"]["websites"] = len(rows)
        entries["manifest.json"] = json.dumps(manifest, ensure_ascii=False).encode()

    zip_path.write_bytes(_rewrite_package(before, mutate=cross_block))
    # 行分布跨 256 KiB 读取块：摘要校验按实际换行统计，确认 3 条而非仅首块计数。
    verified = client.get(f"backups/{backup_id}/verification")
    assert verified.status_code == 200, verified.text
    assert verified.json()["data"]["websites"] == 3
    # 预览仍按业务规则解析记录（含重复网站 ID 应拒绝）。
    assert client.get(f"backups/{backup_id}/preview").status_code == 409

    zip_path.unlink()
    missing = client.get(f"backups/{backup_id}/verification")
    assert missing.status_code == 409
    assert "zip" not in missing.json()["message"].lower()
    assert str(tmp_path) not in missing.text

    zip_path.write_bytes(before)
    slots = client.app.state.preview_slots
    client.portal.call(slots.acquire)
    try:
        busy = client.get(f"backups/{backup_id}/verification")
        assert busy.status_code == 429 and busy.json()["code"] == "BACKUP_BUSY"
        usage_busy = client.get("backups/usage")
        assert usage_busy.status_code == 429
    finally:
        slots.release()
    assert client.get(f"backups/{backup_id}/verification").status_code == 200


def test_backup_storage_usage_pagination_empty_symlink_missing_and_free(
    client, tmp_path, monkeypatch
) -> None:
    """按需盘点全部成功备份：统计登记 ZIP、缺失单列、符号链接不计、跨页完整。"""
    from app.services.backup_records import storage_usage

    real = disable_background_worker(monkeypatch)
    _storage, backup_root = use_isolated_roots(client, tmp_path)
    empty = client.get("backups/usage").json()["data"]
    assert empty == {"bytes": 0, "available": 0, "unavailable": 0, "free": empty["free"]}
    assert isinstance(empty["free"], int) and empty["free"] > 0
    create_site(client, "usage-source")
    ids = [make_backup(client, real) for _ in range(3)]
    files = {}
    for task_id in ids:
        detail = client.get(f"tasks/{task_id}").json()["data"]
        file_id = detail["items"][0]["site_id"]
        files[task_id] = backup_root / f"{file_id}.zip"
    files[ids[0]].unlink()
    files[ids[1]].unlink()
    outside = tmp_path / "outside.zip"
    outside.write_bytes(b"external")
    try:
        files[ids[1]].symlink_to(outside)
    except OSError:
        pytest.skip("当前平台无法创建符号链接")
    stray = backup_root / f"{uuid4()}.zip"
    stray.write_bytes(b"unregistered")
    report = client.get("backups/usage").json()["data"]
    assert report["available"] == 1
    assert report["unavailable"] == 2
    assert report["bytes"] == files[ids[2]].stat().st_size
    assert report["free"] is None or report["free"] > 0
    assert "path" not in json.dumps(report).lower()
    with sqlite3.connect(tmp_path / "test.db") as db:
        for index in range(130):
            task_id = f"018f0000-0000-7000-8000-{index:012d}"
            file_id = str(uuid4())
            db.execute(
                "INSERT INTO tasks(id,kind,origin,status,version,created_at,started_at,ended_at,"
                "total,succeeded,failed) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    task_id,
                    "backup",
                    "manual",
                    "succeeded",
                    2,
                    "2026-12-01T00:00:00+00:00",
                    "2026-12-01T00:00:00+00:00",
                    "2026-12-01T00:00:01+00:00",
                    1,
                    1,
                    0,
                ),
            )
            db.execute(
                "INSERT INTO task_items(task_id,position,operation_id,site_id,site_version,"
                "status,message,finished_at,payload) VALUES(?,?,?,?,?,?,?,?,?)",
                (task_id, 0, str(uuid4()), file_id, 0, "succeeded", "", "2026-12-01T00:00:01+00:00", None),
            )
            (backup_root / f"{file_id}.zip").write_bytes(b"x" * 10)
    batch = client.portal.call(storage_usage, backup_root)
    assert batch["available"] == 131
    assert batch["unavailable"] == 2
    assert batch["bytes"] == files[ids[2]].stat().st_size + 130 * 10


def test_restore_preview_space_estimates_dedup_modes_and_other_pages(
    client, tmp_path, monkeypatch
) -> None:
    """恢复预览逻辑体积、按模式去重图标、保护性备份峰值和双卷剩余空间。"""
    from app.services.recycle import cleanup
    from app.services.restore_preview import _read

    real = disable_background_worker(monkeypatch)
    _storage, backup_root = use_isolated_roots(client, tmp_path)
    default = client.get("catalog").json()["data"]["categories"][0]["id"]
    first, v1 = create_site(client, "space-first", category_id=default)
    second, v2 = create_site(client, "space-second", category_id=default)
    third, v3 = create_site(client, "space-third", category_id=default)
    same_icon = image_bytes((100, 120, 140))
    upload_icon(client, first, v1, same_icon)
    upload_icon(client, second, v2, same_icon)
    upload_icon(client, third, v3, image_bytes((140, 120, 100)))
    current = {
        row["id"]: row
        for row in client.get("catalog?page_size=200").json()["data"]["items"]
    }
    assert client.delete(
        f"websites/{third}?version={current[third]['version']}", headers=headers()
    ).status_code == 200
    # 到期清理移除已删除网站并保留归档与文件登记，用于验证回收站/全量与增量差异。
    assert client.portal.call(cleanup, datetime(2030, 1, 1, tzinfo=UTC)) == 1
    backup_id = make_backup(client, real)
    package = next(backup_root.glob("*.zip"))
    raw = _read(package)
    icon_total = sum(int(row["size"]) for row in raw["icons"].values())
    with ZipFile(package) as archive:
        files_rows = [json.loads(line) for line in archive.read("stored_files.jsonl").splitlines()]
    # 清理移除回收站网站后，其独占图标不再被任何网站引用，清理后的备份仅保留在用图标。
    assert len(files_rows) == 1
    assert icon_total > 0

    incremental = client.get(f"backups/{backup_id}/preview?mode=incremental").json()["data"]
    assert incremental["current"] == 2
    assert incremental["totals"]["skip"] == 2 and incremental["totals"]["add"] == 0
    assert incremental["logical_bytes"] > 0
    assert incremental["icon_bytes"] == 0
    assert incremental["protection_bytes"] is not None and incremental["protection_bytes"] > 0
    assert incremental["backup_free"] is not None and incremental["backup_free"] > 0
    assert incremental["available_bytes"] is not None and incremental["available_bytes"] > 0
    full = client.get(f"backups/{backup_id}/preview?mode=full").json()["data"]
    assert full["icon_bytes"] > 0 and full["icon_bytes"] <= icon_total
    assert full["protection_bytes"] is not None
    for kind in ("categories", "icons"):
        page = client.get(f"backups/{backup_id}/preview?kind={kind}").json()["data"]
        assert page["protection_bytes"] is None
        assert page["logical_bytes"] == full["logical_bytes"]
        assert page["backup_free"] == full["backup_free"]
        assert page["available_bytes"] == full["available_bytes"]
    # 增加一个新站并修改包中一个既有网站 URL：仅新增记录应计入图标预算，且按摘要去重。
    create_site(client, "space-new-a", category_id=default)

    def duplicated_site(entries: dict[str, bytes]) -> None:
        sites = [json.loads(line) for line in entries["websites.jsonl"].splitlines()]
        source_row = next(row for row in sites if row["id"] == first)
        copy = dict(source_row)
        copy["id"] = str(uuid4())
        copy["url"] = "https://space-copy.example.com/"
        copy["url_key"] = sha256(copy["url"].encode()).hexdigest()
        sites.append(copy)
        entries["websites.jsonl"] = (
            "\n".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) for row in sites) + "\n"
        ).encode()
        manifest = json.loads(entries["manifest.json"])
        manifest["sha256"]["websites.jsonl"] = sha256(entries["websites.jsonl"]).hexdigest()
        manifest["counts"]["websites"] = len(sites)
        entries["manifest.json"] = json.dumps(manifest, ensure_ascii=False).encode()

    package.write_bytes(_rewrite_package(package.read_bytes(), mutate=duplicated_site))
    after = client.get(f"backups/{backup_id}/preview?mode=incremental").json()["data"]
    # 当前新增了一个与包内记录同 URL 的在册站点，因此新增的是新 URL 的复制记录 1 条。
    assert after["totals"]["add"] == 1
    # 新记录复用包内共用摘要，预算按摘要去重一次，不重复累计其他站点。
    assert after["icon_bytes"] == sum(int(row["size"]) for row in files_rows)
    assert after["logical_bytes"] > 0


def test_protection_backup_failure_keeps_catalog_and_volume_free_unknown(
    client, tmp_path, monkeypatch
) -> None:
    """备份卷不可读时返回 null；保护性备份失败时恢复停止且原目录不变。"""
    from app.services import backup as backup_service
    from app.services import restore_preview as preview_service

    real = disable_background_worker(monkeypatch)
    _storage, _backup_root = use_isolated_roots(client, tmp_path)
    create_site(client, "protect-source")
    backup_id = make_backup(client, real)
    preview = client.get(f"backups/{backup_id}/preview").json()["data"]
    assert preview["protection_bytes"] is not None
    original_volume_free = preview_service.volume_free
    monkeypatch.setattr(preview_service, "volume_free", lambda root: None)
    unavailable = client.get(f"backups/{backup_id}/preview").json()["data"]
    assert unavailable["backup_free"] is None
    assert unavailable["protection_bytes"] == preview["protection_bytes"]
    monkeypatch.setattr(preview_service, "volume_free", original_volume_free)
    create_site(client, "protect-extra")
    change = client.get("catalog?page_size=200").json()["data"]
    preview2 = client.get(f"backups/{backup_id}/preview").json()["data"]
    submitted = client.post(
        "tasks/restore-incremental",
        json={
            "source": backup_id,
            "mode": "incremental",
            "confirm_overwrite": False,
            "token": preview2["token"],
            "state": preview2["state"],
            "confirmed": True,
        },
        headers=headers(),
    )
    assert submitted.status_code == 202, submitted.text
    restore_id = submitted.json()["data"]["task_id"]

    async def broken_snapshot(folder):
        raise OSError("磁盘满")

    monkeypatch.setattr(backup_service, "_snapshot", broken_snapshot)
    assert client.portal.call(real, client.app.state.storage, client.app.state.backup_root) is True
    assert client.portal.call(real, client.app.state.storage, client.app.state.backup_root) is True
    job = client.get(f"tasks/{restore_id}").json()["data"]
    assert job["kind"] == "restore" and job["status"] == "failed"
    assert client.get("catalog?page_size=200").json()["data"] == change
    assert "磁盘满" not in json.dumps(job)
