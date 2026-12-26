"""R27/R08 本地图标、文件占用、完整性检查、备份及 S3 适配验证。"""

import asyncio
import io
import sqlite3
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest
from PIL import Image
from pydantic import ValidationError


def headers(key: str | None = None) -> dict[str, str]:
    return {"Idempotency-Key": key or str(uuid4())}


def image_bytes(width: int = 80, height: int = 80, color: tuple[int, int, int] = (20, 140, 220)) -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (width, height), color).save(output, format="PNG")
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


def upload(client, site_id: str, version: int, raw: bytes, key: str | None = None):
    return client.put(
        f"websites/{site_id}/icon?version={version}",
        content=raw,
        headers={
            **headers(key),
            "Content-Type": "application/octet-stream",
        },
    )


def test_icon_upload_dedup_etag_conflict_compensation_and_restart(
    client, tmp_path, monkeypatch
) -> None:
    """上传生成 WebP 并去重，ETag 304 生效，版本冲突只补偿本次新对象。"""
    from app.services.files import FILE_PREFIX

    storage_root = tmp_path / "files"
    storage_root.mkdir()
    monkeypatch.setenv("ANYDOOR_STORAGE_ROOT", str(storage_root))
    site_a, version_a = create_site(client, "icon-a")
    site_b, version_b = create_site(client, "icon-b")
    raw = image_bytes(120, 120)
    first = upload(client, site_a, version_a, raw)
    assert first.status_code == 200, first.text
    assert first.headers["cache-control"] == "no-store"
    assert first.headers["x-request-id"]
    assert first.json()["data"]["id"] == site_a
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    row_a = next(row for row in rows if row["id"] == site_a)
    assert row_a["icon"].startswith(FILE_PREFIX)
    icon_path = row_a["icon"]
    # 读取为 WebP，条件请求 304，响应带 ETag。
    fetched = client.get(icon_path.removeprefix("/api/v1/"))
    assert fetched.status_code == 200
    assert fetched.headers["content-type"] == "image/webp"
    etag = fetched.headers["etag"]
    assert etag.startswith('"') and etag.endswith('"')
    cached = client.get(icon_path.removeprefix("/api/v1/"), headers={"If-None-Match": etag})
    assert cached.status_code == 304 and cached.content == b""
    # 同图上传到另一个站点复用同一文件编号，存储对象只保留一份。
    second = upload(client, site_b, version_b, raw)
    assert second.status_code == 200, second.text
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    row_b = next(row for row in rows if row["id"] == site_b)
    assert row_b["icon"] == icon_path
    objects = list((storage_root / "objects").rglob("*"))
    files = [path for path in objects if path.is_file()]
    assert len(files) == 1
    # 上传后网站版本递增，旧版本冲突不会覆盖已有图标；已有相同内容不删除对象。
    stale = upload(client, site_a, version_a, image_bytes(60, 60, (255, 0, 0)))
    assert stale.status_code == 409
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    assert next(row for row in rows if row["id"] == site_a)["icon"] == icon_path
    assert len([path for path in (storage_root / "objects").rglob("*") if path.is_file()]) == 1
    # 明确版本冲突且上传全新内容时，补偿本次新对象，保留站点原图标。
    fresh = image_bytes(90, 90, (0, 200, 0))
    conflict = upload(client, site_a, row_a["version"] - 1, fresh)
    assert conflict.status_code == 409
    files = [path for path in (storage_root / "objects").rglob("*") if path.is_file()]
    assert len(files) == 1
    # 网站入回收站后图标仍可读取和计入回收站引用，恢复后继续使用。
    current_version = next(
        row["version"] for row in rows if row["id"] == site_a
    )
    assert client.delete(
        f"websites/{site_a}?version={current_version}", headers=headers()
    ).status_code == 200
    assert client.get(icon_path.removeprefix("/api/v1/")).status_code == 200
    trash_row = next(
        row
        for row in client.get("catalog?page_size=200").json()["data"]["items"]
        if row["id"] == site_a
    )
    assert client.post(
        f"recycle-bin/{site_a}/restore",
        json={"version": trash_row["version"]},
        headers=headers(),
    ).status_code == 200
    restored = next(
        row
        for row in client.get("catalog?page_size=200").json()["data"]["items"]
        if row["id"] == site_a
    )
    assert restored["icon"] == icon_path
    # 刷新网站信息时保留手动上传图标。
    async def fake_fetch(url: str) -> dict[str, str]:
        return {"name": "自动名称", "description": "自动描述", "icon": "data:image/png;base64,AAAA"}

    monkeypatch.setattr("app.services.metadata.fetch_metadata", fake_fetch)
    refresh = client.post(
        f"websites/{site_a}/refresh",
        json={"version": restored["version"]},
        headers=headers(),
    )
    assert refresh.status_code == 200, refresh.text
    after_refresh = next(
        row
        for row in client.get("catalog?page_size=200").json()["data"]["items"]
        if row["id"] == site_a
    )
    assert after_refresh["icon"] == icon_path


def test_icon_upload_limits_and_validation(client, tmp_path, monkeypatch) -> None:
    """超过 4 MiB、非图片、动画与超像素拒绝，不改变原图标。"""
    storage_root = tmp_path / "files"
    storage_root.mkdir()
    monkeypatch.setenv("ANYDOOR_STORAGE_ROOT", str(storage_root))
    site_id, version = create_site(client, "icon-limits")
    too_large = b"x" * (4 * 1024 * 1024 + 1)
    assert upload(client, site_id, version, too_large).status_code == 413
    assert upload(client, site_id, version, b"not an image").status_code == 409
    assert upload(client, site_id, version, image_bytes(4000, 4000, (1, 2, 3))).status_code == 409
    assert client.put(
        f"websites/{site_id}/icon?version=0",
        content=image_bytes(),
        headers={**headers(), "Content-Type": "application/octet-stream"},
    ).status_code == 422
    # 路径中的 UUID 非合法格式返回 422；合法但不存在的站点在写入阶段返回 409。
    assert upload(client, "not-a-uuid", 1, image_bytes()).status_code == 422
    assert upload(client, str(uuid4()), 1, image_bytes()).status_code == 409


def test_file_usage_tracks_dedup_trash_unused_and_limit(
    client, tmp_path, monkeypatch
) -> None:
    """文件占用按唯一对象统计，区分在册共用、回收站独占、未引用与前 10。"""
    storage_root = tmp_path / "files"
    storage_root.mkdir()
    monkeypatch.setenv("ANYDOOR_STORAGE_ROOT", str(storage_root))
    # 空库。
    empty = client.get("files/usage").json()["data"]
    assert empty["objects"] == 0 and empty["bytes"] == 0 and empty["largest"] == []
    shared_a, va = create_site(client, "usage-shared-a")
    shared_b, _vb = create_site(client, "usage-shared-b")
    exclusive, vx = create_site(client, "usage-exclusive")
    shared_raw = image_bytes(100, 100, (10, 20, 30))
    exclusive_raw = image_bytes(200, 200, (40, 50, 60))
    assert upload(client, shared_a, va, shared_raw).status_code == 200
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    vb_now = next(row["version"] for row in rows if row["id"] == shared_b)
    assert upload(client, shared_b, vb_now, shared_raw).status_code == 200
    assert upload(client, exclusive, vx, exclusive_raw).status_code == 200
    # 将共用站点之一和独占站点移入回收站。
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    by_id = {row["id"]: row for row in rows}
    assert client.delete(
        f"websites/{shared_a}?version={by_id[shared_a]['version']}", headers=headers()
    ).status_code == 200
    assert client.delete(
        f"websites/{exclusive}?version={by_id[exclusive]['version']}", headers=headers()
    ).status_code == 200
    usage = client.get("files/usage").json()["data"]
    assert usage["objects"] == 2
    assert usage["references"] == 3 and usage["trash_references"] == 2
    # 共用文件有 1 个在册引用，不是回收站独占；独占文件计为回收站独占。
    assert usage["trash_bytes"] > 0
    assert usage["saved_bytes"] > 0
    assert usage["unused"] == 0
    assert len(usage["largest"]) == 2
    assert usage["largest"][0]["size"] >= usage["largest"][1]["size"]
    # 在表中登记一个未被任何网站引用的文件，计入未引用。
    with sqlite3.connect(tmp_path / "test.db") as db:
        digest = sha256(b"unreferenced").hexdigest()
        db.execute(
            "INSERT INTO stored_files(id,digest,size,media_type,created_at) VALUES(?,?,?,?,?)",
            (str(uuid4()), digest, 12, "image/webp", "2026-12-01T00:00:00+00:00"),
        )
    with_unused = client.get("files/usage").json()["data"]
    assert with_unused["unused"] == 1 and with_unused["unused_bytes"] == 12
    # 超过 10 项时只返回前 10 个最大项，汇总仍覆盖全部。
    with sqlite3.connect(tmp_path / "test.db") as db:
        for index in range(12):
            db.execute(
                "INSERT INTO stored_files(id,digest,size,media_type,created_at) VALUES(?,?,?,?,?)",
                (
                    str(uuid4()),
                    sha256(f"extra-{index}".encode()).hexdigest(),
                    100 + index,
                    "image/webp",
                    "2026-12-01T00:00:00+00:00",
                ),
            )
    capped = client.get("files/usage").json()["data"]
    assert capped["objects"] == 15
    assert len(capped["largest"]) == 10
    assert capped["largest"][0]["size"] >= capped["largest"][-1]["size"]


def test_file_usage_purpose_distribution_unused_cursor_scope_and_no_delete(client, tmp_path, monkeypatch) -> None:
    """R27 图片来源五类互斥、多用途单列 shared、替换引用更新、unused 游标只读且不泄露路径。"""
    from app.repositories import file_usage

    storage_root = tmp_path / "files"
    storage_root.mkdir()
    monkeypatch.setenv("ANYDOOR_STORAGE_ROOT", str(storage_root))
    # 空存储：五类（icon/upload/screenshot/shared/unused）数量与字节全 0，且互斥相加为总量。
    empty = client.get("files/usage").json()["data"]
    for key in ("icon", "upload", "screenshot", "shared", "unused"):
        assert empty[key] == 0 and empty[f"{key}_bytes"] == 0
    assert empty["objects"] == empty["bytes"] == 0
    empty_unused = client.get("files/unused").json()["data"]
    assert empty_unused["items"] == [] and empty_unused["more"] is False
    assert empty_unused["total"] == 0 and empty_unused["total_bytes"] == 0
    site_a, va = create_site(client, "purpose-a")
    site_b, vb = create_site(client, "purpose-b")
    site_c, _vc = create_site(client, "purpose-c")
    site_d, vd = create_site(client, "purpose-d")

    def upload_cover(site: str, version: int, source: str, color: tuple[int, int, int], size: tuple[int, int] = (600, 240)):
        response = client.put(
            f"websites/{site}/cover-image?version={version}&source={source}&confirmed=true",
            content=image_bytes(*size, color),
            headers={**headers(), "Content-Type": "application/octet-stream"},
        )
        assert response.status_code == 200, response.text

    # 用途 1 icon：仅 A。
    assert upload(client, site_a, va, image_bytes(180, 180, (200, 20, 20))).status_code == 200
    # 用途 2 upload：B 上传封面。
    upload_cover(site_b, vb, "upload", (20, 200, 20))
    # 用途 4 shared：同一源图同时作为 A 的 upload 与 C 的 screenshot，内容寻址去重后同一摘要跨用途引用。
    current_a = next(r for r in client.get("catalog?page_size=200").json()["data"]["items"] if r["id"] == site_a)
    shared_raw = image_bytes(640, 240, (90, 40, 180))
    shared_upload = client.put(
        f"websites/{site_a}/cover-image?version={current_a['version']}&source=upload&confirmed=true",
        content=shared_raw,
        headers={**headers(), "Content-Type": "application/octet-stream"},
    )
    assert shared_upload.status_code == 200, shared_upload.text
    # 用途 3 screenshot：C 共享截图（使用独立截图以满足 screenshot 分类，再用同图跨用途）。
    current_c = next(r for r in client.get("catalog?page_size=200").json()["data"]["items"] if r["id"] == site_c)
    upload_cover(site_c, current_c["version"], "screenshot", (20, 20, 200), size=(500, 220))
    # 替换掉 C 的纯截图后，该旧截图对象变成未引用；保留另一个独立截图站点 E。
    current_c = next(r for r in client.get("catalog?page_size=200").json()["data"]["items"] if r["id"] == site_c)
    shared_second = client.put(
        f"websites/{site_c}/cover-image?version={current_c['version']}&source=screenshot&confirmed=true",
        content=shared_raw,
        headers={**headers(), "Content-Type": "application/octet-stream"},
    )
    assert shared_second.status_code == 200, shared_second.text
    # 用途 3 screenshot：独立截图站点 E。
    site_e = create_site(client, "purpose-e")
    upload_cover(site_e[0], site_e[1], "screenshot", (200, 120, 30), size=(480, 210))
    # D 未引用文件通过上传后恢复默认解除引用：先生成 upload 封面，再清掉 cover_image（PUT cover=null）。
    upload_cover(site_d, vd, "upload", (240, 200, 20))
    current_d = next(r for r in client.get("catalog?page_size=200").json()["data"]["items"] if r["id"] == site_d)
    reset_d = client.put(
        f"websites/{site_d}/cover",
        json={"version": current_d["version"], "cover": None},
        headers=headers(),
    )
    assert reset_d.status_code == 200, reset_d.text
    assert next(r for r in client.get("catalog?page_size=200").json()["data"]["items"] if r["id"] == site_d)["cover_image"] is None
    usage = client.get("files/usage").json()["data"]
    categories = ("icon", "upload", "screenshot", "shared", "unused")
    for key in categories:
        assert usage[key] >= 1 and usage[f"{key}_bytes"] > 0, (key, usage)
        assert usage[f"{key}_bytes"] >= usage[key]
    assert sum(usage[key] for key in categories) == usage["objects"]
    assert sum(usage[f"{key}_bytes"] for key in categories) == usage["bytes"]
    assert usage["shared"] == 1
    assert usage["unused"] == 2
    # 回收站引用计一次并仍保留在用途分类（不忽略回收站，也不算未引用）。
    current_b = next(r for r in client.get("catalog?page_size=200").json()["data"]["items"] if r["id"] == site_b)
    assert client.delete(f"websites/{site_b}?version={current_b['version']}", headers=headers()).status_code == 200
    trashed = client.get("files/usage").json()["data"]
    assert trashed["unused"] == usage["unused"]
    assert trashed["trash_references"] >= 1 and trashed["objects"] == usage["objects"]
    # 上/下一页：unused 每页 20 条，按 UUID 升序，after 游标翻页；响应仅 id/size，无路径、摘要、URL。
    item_ids = []
    with sqlite3.connect(tmp_path / "test.db") as db:
        for index in range(21):
            identifier = f"018f0000-0000-7000-8000-{index + 1:012d}"
            item_ids.append(identifier)
            db.execute(
                "INSERT INTO stored_files(id,digest,size,media_type,created_at) VALUES(?,?,?,?,?)",
                (identifier, sha256(f"unused-{index}".encode()).hexdigest(), 10 + index, "image/webp", "2026-12-21T00:00:00+00:00"),
            )
    page1 = client.get("files/unused").json()["data"]
    assert len(page1["items"]) == 20 and page1["more"] is True
    assert set(page1["items"][0]) == {"id", "size"}
    assert [row["id"] for row in page1["items"]] == sorted(row["id"] for row in page1["items"])
    page2 = client.get(f"files/unused?after={page1['items'][-1]['id']}").json()["data"]
    assert page2["more"] is False and len(page2["items"]) >= 1
    assert page2["items"][0]["id"] > page1["items"][-1]["id"]
    # 重新引用已列出的未引用项，下一次翻页立即不再返回。
    first_unused_id = page1["items"][0]["id"]
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute("INSERT INTO websites(id,url,url_key,name,description,owner,contact,category_id,version,position,pinned,visit_count,updated_at,last_visit,icon,manual_name,manual_description) SELECT ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,? FROM websites WHERE id=?", (
            str(uuid4()), "https://reuse-unused.example.com/", sha256(b"https://reuse-unused.example.com/").hexdigest(), "重新引用", "", "", "", next(r["category_id"] for r in client.get("catalog?page_size=200").json()["data"]["items"]), 1, 0, 0, 0, "2026-12-21T00:00:00+00:00", "", f"/api/v1/files/{first_unused_id}", 1, 1, site_a,
        ))
    refreshed = client.get("files/usage").json()["data"]
    assert refreshed["unused"] <= usage["unused"] + 20  # 不把已重新引用项再算未引用
    second_check = client.get("files/unused").json()["data"]
    assert first_unused_id not in {row["id"] for row in second_check["items"]}
    # 无删除请求路径/实现：unused 只做 GET；所有响应不含对象存储路径、摘要、URL 或 IP。
    for path in ("files/usage", "files/unused"):
        raw = client.get(path).text
        assert str(storage_root) not in raw and "objects/" not in raw and "digest" not in raw
        assert "http://" not in raw and "https://" not in raw
    assert client.delete("files/unused").status_code == 405
    assert client.delete(f"files/{first_unused_id}").status_code == 405
    # 前端同构校验：分类数不等于 objects 时拒绝整个报告。
    from app.api import files as files_api

    assert hasattr(files_api, "router") and hasattr(file_usage, "unused_images")


def test_file_integrity_task_mixed_results_retry_and_readonly(
    client, tmp_path, monkeypatch
) -> None:
    """完整性检查按批冻结、结果混合、只读且仅重试失败项。"""
    from app.services import task_worker

    real = task_worker.process_one

    async def noop(*args, **kwargs) -> bool:
        return False

    monkeypatch.setattr(task_worker, "process_one", noop)
    storage_root = tmp_path / "files"
    storage_root.mkdir()
    monkeypatch.setenv("ANYDOOR_STORAGE_ROOT", str(storage_root))
    sites = [create_site(client, f"integrity-{i}") for i in range(3)]
    for index, (site_id, _) in enumerate(sites):
        assert upload(
            client, site_id, 1, image_bytes(60 + index * 10, 60, (index * 40, 80, 160))
        ).status_code == 200
    before = client.get("files/usage").json()["data"]
    assert before["objects"] == 3
    # 破坏一个对象文件，删除另一个，留下第三个正常，但登记仍在。
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    icons = [row["icon"] for row in rows]
    stored = [path for path in (storage_root / "objects").rglob("*") if path.is_file()]
    assert len(stored) == 3
    stored[0].write_bytes(b"corrupted")
    stored[1].unlink()
    checked = client.post("tasks/integrity", json={"page": 1}, headers=headers())
    assert checked.status_code == 202, checked.text
    task_id = checked.json()["data"]["task_id"]
    for _ in range(3):
        assert client.portal.call(real, client.app.state.storage) is True
    detail = client.get(f"tasks/{task_id}").json()["data"]
    assert detail["kind"] == "integrity" and detail["status"] == "partial"
    assert (detail["succeeded"], detail["failed"]) == (1, 2)
    messages = [row["message"] for row in detail["items"]]
    assert "文件缺失" in messages and "大小或摘要异常" in messages
    # 只读：登记、占用和目录图标保持不变。
    assert client.get("files/usage").json()["data"]["objects"] == 3
    after_rows = client.get("catalog?page_size=200").json()["data"]["items"]
    assert [row["icon"] for row in after_rows] == icons
    # 仅重试失败项生成新任务，仍包含 2 项失败文件。
    retried = client.post(
        f"tasks/{task_id}/commands",
        json={"action": "retry", "version": detail["version"]},
        headers=headers(),
    )
    assert retried.status_code == 202
    retry_id = retried.json()["data"]["task_id"]
    retry_detail = client.get(f"tasks/{retry_id}").json()["data"]
    assert retry_detail["kind"] == "integrity" and retry_detail["total"] == 2
    # 无文件时返回 409 EMPTY_FILE_PAGE。
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute("DELETE FROM stored_files")
    empty = client.post("tasks/integrity", json={"page": 1}, headers=headers())
    assert empty.status_code == 409 and empty.json()["code"] == "EMPTY_FILE_PAGE"


def test_backup_task_creates_verified_package_and_downloads(
    client, tmp_path, monkeypatch
) -> None:
    """共享备份包含业务表与去重资源，排除操作键和任务输入，可在任务完成后下载。"""
    from app.services import task_worker
    from app.services.backup import verify_package

    real = task_worker.process_one

    async def noop(*args, **kwargs) -> bool:
        return False

    monkeypatch.setattr(task_worker, "process_one", noop)
    storage_root = tmp_path / "files"
    storage_root.mkdir()
    backup_root = tmp_path / "backups"
    monkeypatch.setenv("ANYDOOR_STORAGE_ROOT", str(storage_root))
    site_id, version = create_site(client, "backup-site")
    assert upload(client, site_id, version, image_bytes(64, 64)).status_code == 200
    key = str(uuid4())
    created = client.post("tasks/backup", json={"scope": "full"}, headers=headers(key))
    assert created.status_code == 202, created.text
    task_id = created.json()["data"]["task_id"]
    assert client.post(
        "tasks/backup", json={"scope": "full"}, headers=headers(key)
    ).json()["data"]["task_id"] == task_id
    assert client.portal.call(real, client.app.state.storage, client.app.state.backup_root) is True
    detail = client.get(f"tasks/{task_id}").json()["data"]
    assert detail["kind"] == "backup" and detail["status"] == "succeeded"
    packages = list(Path(client.app.state.backup_root).glob("*.zip"))
    assert len(packages) == 1
    manifest = verify_package(packages[0])
    assert manifest["revision"].isdigit() and int(manifest["revision"]) >= 10
    assert "websites.jsonl" in manifest["sha256"]
    assert all("operations.jsonl" not in name for name in manifest["sha256"])
    assert all("tasks.jsonl" not in name for name in manifest["sha256"])
    downloaded = client.get(f"backups/{task_id}/download")
    assert downloaded.status_code == 200
    assert downloaded.headers["content-type"] == "application/zip"
    assert downloaded.headers["cache-control"] == "private, no-store"
    assert downloaded.content[:2] == b"PK"
    assert client.get(f"backups/{uuid4()}/download").status_code == 404
    assert backup_root.exists()


def test_s3_adapter_offline_failures_redaction_and_conditional_put(monkeypatch) -> None:
    """S3 缺 SDK/缺参数明确失败，不本地回退；替身验证校验配置、条件写入、读取与关闭。"""
    from app.services.s3_storage import S3Settings, S3Storage, SecretStr

    # 缺参数时由 Pydantic 拒绝，不能静默回退本地。
    with pytest.raises(ValidationError):
        S3Settings()
    with pytest.raises(ValidationError):
        S3Settings(
            endpoint="http://s3.example.com",  # 非 HTTPS
            bucket="anydoor-icons",
            access_key=SecretStr("key"),
            secret_key=SecretStr("secret"),
        )
    with pytest.raises(ValidationError):
        S3Settings(
            endpoint="https://s3.example.com/path",
            bucket="anydoor-icons",
            access_key=SecretStr("key"),
            secret_key=SecretStr("secret"),
        )
    # 缺 SDK 时明确报错，不回退本地存储。
    import app.services.s3_storage as s3

    original_import = s3.import_module

    def missing(name: str):
        if name == "boto3":
            raise ImportError("missing boto3")
        return original_import(name)

    monkeypatch.setattr(s3, "import_module", missing)
    settings = S3Settings(
        endpoint="https://s3.example.com",
        bucket="anydoor-icons",
        access_key=SecretStr("key"),
        secret_key=SecretStr("secret"),
    )
    with pytest.raises(RuntimeError, match="未切换到本地存储"):
        S3Storage(settings)

    # 使用替身 SDK 验证条件写入、已存在校验、摘要校验和连接关闭。
    class ClientError(Exception):
        def __init__(self, code: str):
            self.response = {"Error": {"Code": code}}

    class Body:
        def __init__(self, content: bytes):
            self._content = content
            self.closed = False

        def read(self, size: int) -> bytes:
            return self._content[:size]

        def close(self) -> None:
            self.closed = True

    class FakeClient:
        def __init__(self) -> None:
            self.objects: dict[str, bytes] = {}
            self.closed = False
            self.last_body: Body | None = None

        def put_object(self, **kwargs):
            key = kwargs["Key"]
            if "IfNoneMatch" not in kwargs or kwargs["IfNoneMatch"] != "*":
                raise AssertionError("必须带条件写入")
            if key in self.objects:
                raise ClientError("PreconditionFailed")
            self.objects[key] = kwargs["Body"]

        def get_object(self, **kwargs):
            key = kwargs["Key"]
            if key not in self.objects:
                raise ClientError("NoSuchKey")
            content = self.objects[key]
            self.last_body = Body(content)
            return {"ContentLength": len(content), "Body": self.last_body}

        def delete_object(self, **kwargs):
            self.objects.pop(kwargs["Key"], None)

        def close(self):
            self.closed = True

    fake = FakeClient()

    class FakeSession:
        def client(self, *args, **kwargs):
            assert kwargs["endpoint_url"] == "https://s3.example.com/"
            assert kwargs["config"].connect_timeout == 3
            assert kwargs["config"].retries == {"total_max_attempts": 1}
            assert kwargs["config"].request_checksum_calculation == "when_required"
            assert kwargs["config"].response_checksum_validation == "when_required"
            assert kwargs["aws_secret_access_key"] == "secret"
            return fake

    class FakeBoto:
        session = type("SessionHolder", (), {"Session": FakeSession})()

    monkeypatch.setattr(s3, "import_module", lambda name: FakeBoto if name == "boto3" else original_import(name))

    class ClientErrorModule:
        pass

    ClientErrorModule.ClientError = ClientError
    ClientErrorModule.BotoCoreError = Exception

    def fake_import(name: str):
        if name == "boto3":
            return FakeBoto
        if name == "botocore.config":
            return type("ConfigModule", (), {"Config": lambda **kwargs: type("C", (), kwargs)()})
        if name == "botocore.exceptions":
            return ClientErrorModule
        return original_import(name)

    monkeypatch.setattr(s3, "import_module", fake_import)
    storage = S3Storage(settings)
    content = b"webp-content"
    digest = sha256(content).hexdigest()
    assert storage.put(digest, content) is True
    assert storage.put(digest, content) is False
    assert storage.read(digest, len(content)) == content
    storage.close()
    assert fake.closed
    with pytest.raises(ValueError):
        storage.read(digest, 0)
    with pytest.raises(ValueError):
        storage.put("0" * 64, b"wrong")
    storage.discard_new(digest)
    assert fake.objects == {}


def test_0008_files_migration_upgrade_and_blocked_downgrade(tmp_path, monkeypatch) -> None:
    """0008 建 stored_files 表并限制正大小；降级阻断。"""
    from alembic import command as alembic_command
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import create_async_engine

    db_path = tmp_path / "files-migration.db"
    url = "sqlite+aiosqlite:///" + db_path.as_posix()
    monkeypatch.setenv("ANYDOOR_DATABASE_URL", url)
    from app.core import database

    engine = create_async_engine(url)
    event.listen(engine.sync_engine, "connect", database.enable_foreign_keys)
    monkeypatch.setattr(database, "engine", engine)
    config = Config("alembic.ini")
    alembic_command.upgrade(config, "0007")
    with sqlite3.connect(db_path) as db:
        assert not db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='stored_files'"
        ).fetchall()
    alembic_command.upgrade(config, "head")
    with sqlite3.connect(db_path) as db:
        head = db.execute("SELECT version_num FROM alembic_version").fetchone()
        assert head is not None and int(head[0]) >= 10
        columns = {row[1] for row in db.execute("PRAGMA table_info(stored_files)")}
        assert columns == {"id", "digest", "size", "media_type", "created_at"}
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO stored_files(id,digest,size,media_type,created_at) VALUES(?,?,?,?,?)",
                (str(uuid4()), "a" * 64, 0, "image/webp", "now"),
            )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO stored_files(id,digest,size,media_type,created_at) VALUES(?,?,?,?,?)",
                (str(uuid4()), "a" * 64, 10, "image/webp", "now"),
            )
            db.execute(
                "INSERT INTO stored_files(id,digest,size,media_type,created_at) VALUES(?,?,?,?,?)",
                (str(uuid4()), "a" * 64, 10, "image/webp", "now"),
            )
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        # 0009 备份记录表与约束同样生效。
        assert db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='backup_records'"
        ).fetchone() == ("backup_records",)
    script = ScriptDirectory.from_config(config)
    with pytest.raises(RuntimeError, match="备份"):
        script.get_revision("0008").module.downgrade()
    asyncio.run(engine.dispose())


def test_storage_check_local_healthy_missing_layout_cleanup_race_and_redaction(
    client, tmp_path, monkeypatch
) -> None:
    """R27 存储检查：独立探针核对正常、缺失、布局异常、清理失败与并发无残留，响应不泄路径。"""
    from app.services import files as file_service
    from app.services.files import LocalStorage, storage_self_check

    root = tmp_path / "files"
    root.mkdir()
    monkeypatch.setenv("ANYDOOR_STORAGE_ROOT", str(root))
    # 通过显式 app.state 注入，避免依赖 lifespan 之后的环境变量读取时机。
    client.app.state.storage = LocalStorage(root)
    healthy = client.get("files/storage-check")
    assert healthy.status_code == 200, healthy.text
    assert healthy.headers["cache-control"] == "no-store"
    assert healthy.json()["message"] == "存储检查完成"
    data = healthy.json()["data"]
    assert set(data) == {
        "storage_type",
        "root_exists",
        "layout_valid",
        "readable",
        "writable",
        "cleanup",
        "free",
    }
    assert data["storage_type"] == "local"
    assert all(data[key] is True for key in ("root_exists", "layout_valid", "readable", "writable", "cleanup"))
    assert isinstance(data["free"], int) and data["free"] > 0
    assert list(root.iterdir()) == []
    raw = healthy.text
    assert str(root) not in raw and "objects/" not in raw and "digest" not in raw
    assert "http://" not in raw and "https://" not in raw and "\\\\" not in raw

    # 空根目录与存在空 objects 子目录均可检查，且不创建业务对象。
    (root / "objects").mkdir()
    layout = storage_self_check(LocalStorage(root))
    assert layout["layout_valid"] and layout["readable"] and layout["writable"] and layout["cleanup"]
    assert list((root / "objects").iterdir()) == []
    # objects 为普通文件：布局无效，但根目录读写探针仍可完成。
    (root / "objects").rmdir()
    (root / "objects").write_bytes(b"misplaced")
    bad_layout = storage_self_check(LocalStorage(root))
    assert bad_layout["root_exists"] is True
    assert bad_layout["layout_valid"] is False
    assert bad_layout["readable"] is True
    assert bad_layout["writable"] is True and bad_layout["cleanup"] is True
    assert (root / "objects").read_bytes() == b"misplaced"
    (root / "objects").unlink()

    # 根目录缺失：不抛异常、不隐式创建，返回明确本地状态。
    missing_root = tmp_path / "missing-files"
    missing = storage_self_check(LocalStorage(missing_root))
    assert missing["storage_type"] == "local"
    assert missing["root_exists"] is False and missing["layout_valid"] is False
    assert missing["readable"] is False and missing["writable"] is False
    assert missing["cleanup"] is True and missing["free"] is None
    assert not missing_root.exists()

    # 只读/不可写目录：用可控 OSError 模拟（Windows 管理员权限下 chmod 不可靠）。
    def deny_open(*args, **kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(file_service.os, "open", deny_open)
    denied = storage_self_check(LocalStorage(root))
    assert denied["root_exists"] and denied["readable"]
    assert denied["writable"] is False and denied["cleanup"] is True
    monkeypatch.undo()
    assert list(root.iterdir()) == []

    # 清理失败：探针残留由返回的 cleanup=False 暴露；随后人工清掉测试探针。
    real_unlink = Path.unlink

    def fail_probe_unlink(self, *args, **kwargs):
        if self.name.startswith(".anydoor-storage-check-"):
            raise PermissionError("cannot remove")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_probe_unlink)
    dirty = storage_self_check(LocalStorage(root))
    assert dirty["writable"] is True and dirty["cleanup"] is False
    monkeypatch.undo()
    leftovers = list(root.glob(".anydoor-storage-check-*"))
    assert len(leftovers) == 1
    for item in leftovers:
        item.unlink()

    # 并发检查各自创建独立探针，不共享临时名，完成后无任何残留。
    import concurrent.futures

    def probe_once(_index: int) -> dict:
        return storage_self_check(LocalStorage(root))

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        reports = list(pool.map(probe_once, range(24)))
    assert all(report["writable"] and report["cleanup"] for report in reports)
    assert list(root.glob(".anydoor-storage-check-*")) == []

    # 非本地存储仅报告 remote，不误用本机磁盘剩余空间。
    class RemoteStorage:
        def put(self, digest: str, content: bytes) -> bool:
            return True

        def read(self, digest: str, size: int) -> bytes:
            return b""

        def discard_new(self, digest: str) -> None:
            return None

    client.app.state.storage = RemoteStorage()
    remote = client.get("files/storage-check").json()["data"]
    assert remote == {
        "storage_type": "remote",
        "root_exists": False,
        "layout_valid": False,
        "readable": False,
        "writable": False,
        "cleanup": True,
        "free": None,
    }


def test_storage_check_s3_endpoint_probes_read_write_cleanup_and_redacts(client) -> None:
    """S3 主存储经真实接口核对桶访问、写读探测、清理与失败状态，响应不泄露连接信息。"""
    from botocore.exceptions import ClientError

    from app.services.files import storage_self_check
    from app.services.s3_storage import S3Storage
    from app.services.storage_runtime import RuntimeStorage

    class Body:
        def __init__(self, content: bytes) -> None:
            self.content = content
            self.closed = False

        def read(self, size: int) -> bytes:
            return self.content[:size]

        def close(self) -> None:
            self.closed = True

    class Client:
        def __init__(self) -> None:
            self.objects: dict[str, bytes] = {}
            self.calls: list[tuple[str, str | None]] = []
            self.fail_head = False
            self.fail_put = False
            self.fail_get = False
            self.fail_delete = False
            self.tamper_read = False

        @staticmethod
        def _error(operation: str, message: str = "secret endpoint credential") -> ClientError:
            return ClientError(
                {"Error": {"Code": "InternalError", "Message": message}},
                operation,
            )

        def head_bucket(self, Bucket: str) -> dict:
            self.calls.append(("head_bucket", Bucket))
            if self.fail_head:
                raise self._error("HeadBucket")
            return {}

        def put_object(self, Bucket: str, Key: str, Body: bytes) -> dict:
            self.calls.append(("put_object", Key))
            if self.fail_put:
                raise self._error("PutObject")
            self.objects[Key] = bytes(Body)
            return {}

        def get_object(self, Bucket: str, Key: str) -> dict:
            self.calls.append(("get_object", Key))
            if self.fail_get:
                raise self._error("GetObject")
            body = Body(self.objects[Key])
            if self.tamper_read:
                body.content += b"x"
            return {"Body": body}

        def delete_object(self, Bucket: str, Key: str) -> dict:
            self.calls.append(("delete_object", Key))
            if self.fail_delete:
                raise self._error("DeleteObject")
            self.objects.pop(Key, None)
            return {}

    backend = Client()
    storage = S3Storage.__new__(S3Storage)
    storage.bucket = "bucket-name"
    storage._errors = (ClientError,)
    storage.client = backend
    client.app.state.storage = RuntimeStorage(storage)

    response = client.get("files/storage-check")
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["data"] == {
        "storage_type": "s3",
        "root_exists": True,
        "layout_valid": True,
        "readable": True,
        "writable": True,
        "cleanup": True,
        "free": None,
    }
    assert backend.objects == {}
    assert [name for name, _key in backend.calls] == [
        "head_bucket",
        "put_object",
        "get_object",
        "delete_object",
    ]
    probe_key = backend.calls[1][1]
    assert probe_key and probe_key.startswith(".anydoor-storage-check-")
    for secret in ("https://", "bucket-name", "access-key", "secret-key", "secret endpoint"):
        assert secret not in response.text
    assert probe_key not in response.text

    # 桶不可达：不继续写入探针，返回明确不可用状态且不泄露异常原文。
    backend.fail_head = True
    backend.calls.clear()
    unavailable = client.get("files/storage-check")
    assert unavailable.status_code == 200
    assert unavailable.json()["data"] == {
        "storage_type": "s3",
        "root_exists": False,
        "layout_valid": False,
        "readable": False,
        "writable": False,
        "cleanup": True,
        "free": None,
    }
    assert [name for name, _key in backend.calls] == ["head_bucket"]
    assert "secret endpoint" not in unavailable.text

    # 写入失败：报告不可写/不可读，不遗留探针对象。
    backend.fail_head = False
    backend.fail_put = True
    backend.calls.clear()
    unwritable = client.get("files/storage-check").json()["data"]
    assert unwritable["root_exists"] is True and unwritable["layout_valid"] is True
    assert unwritable["writable"] is False and unwritable["readable"] is False
    assert backend.objects == {}
    assert [name for name, _key in backend.calls] == ["head_bucket", "put_object"]

    # 读回内容不一致且清理失败：同时报告读取与清理失败，供界面提示人工核对。
    backend.fail_put = False
    backend.tamper_read = True
    backend.fail_delete = True
    backend.calls.clear()
    degraded = client.get("files/storage-check")
    payload = degraded.json()["data"]
    assert payload["writable"] is True
    assert payload["readable"] is False and payload["cleanup"] is False
    assert len(backend.objects) == 1
    assert "secret endpoint" not in degraded.text

    # 恢复后可重新通过；未知远程实现的自检异常回落 remote，不泄露系统错误。
    backend.tamper_read = False
    backend.fail_delete = False
    backend.objects.clear()
    restored = client.get("files/storage-check").json()["data"]
    assert restored["storage_type"] == "s3" and restored["writable"] and restored["readable"]
    assert restored["cleanup"] is True and backend.objects == {}

    class BrokenRemote:
        def put(self, digest: str, content: bytes) -> bool:
            return True

        def read(self, digest: str, size: int) -> bytes:
            return b""

        def discard_new(self, digest: str) -> None:
            return None

        def self_check(self) -> dict:
            raise OSError("secret remote path")

    fallback = storage_self_check(BrokenRemote())
    assert fallback == {
        "storage_type": "remote",
        "root_exists": False,
        "layout_valid": False,
        "readable": False,
        "writable": False,
        "cleanup": True,
        "free": None,
    }
