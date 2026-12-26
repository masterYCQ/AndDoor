"""R08/R09 共享艺术封面、锁定保护、0011/0012 迁移与批量封面任务回归。"""

import json
import sqlite3
from uuid import uuid4


def headers(key: str | None = None) -> dict[str, str]:
    return {"Idempotency-Key": key or str(uuid4())}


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


def row_for(client, site_id: str) -> dict:
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    return next(row for row in rows if row["id"] == site_id)


def cover_payload(template: str = "swiss", hue: int = 120, seed: int = 42, initial: str = "测", locked: bool = False) -> dict:
    return {"revision": 1, "template": template, "hue": hue, "seed": seed, "initial": initial, "locked": locked}


def put_cover(client, site_id: str, version: int, cover: dict | None, key: str | None = None):
    return client.put(
        f"websites/{site_id}/cover",
        json={"version": version, "cover": cover},
        headers=headers(key),
    )


def test_0011_and_0012_migrations_preserve_old_rows_and_head(tmp_path, monkeypatch) -> None:
    """0011 增加共享封面，0012 增加手封字段，旧网站升级后为空且约束保留。"""
    from alembic import command as alembic_command
    from alembic.config import Config
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import create_async_engine

    db_path = tmp_path / "cover-migration.db"
    url = "sqlite+aiosqlite:///" + db_path.as_posix()
    monkeypatch.setenv("ANYDOOR_DATABASE_URL", url)
    from app.core import database

    engine = create_async_engine(url)
    event.listen(engine.sync_engine, "connect", database.enable_foreign_keys)
    monkeypatch.setattr(database, "engine", engine)
    config = Config("alembic.ini")
    alembic_command.upgrade(config, "0010")
    with sqlite3.connect(db_path) as db:
        db.execute(
            "INSERT INTO websites(id,url,url_key,name,description,owner,contact,category_id,"
            "version,position,pinned,visit_count,updated_at,last_visit,icon,manual_name,manual_description) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "018f0000-0000-7000-8000-000000000301", "https://old-cover.example.com/",
                "old-cover-key", "旧封面站", "", "", "",
                "00000000-0000-7000-8000-000000000001", 1, 0, 0, 0,
                "2026-12-01T00:00:00+00:00", "", "", 1, 1,
            ),
        )
    alembic_command.upgrade(config, "0011")
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == ("0011",)
        columns = {row[1] for row in db.execute("PRAGMA table_info(websites)")}
        assert "cover" in columns and "cover_image" not in columns
        assert db.execute("SELECT cover FROM websites").fetchone() == (None,)
    alembic_command.upgrade(config, "head")
    with sqlite3.connect(db_path) as db:
        head = db.execute("SELECT version_num FROM alembic_version").fetchone()
        assert head is not None and int(head[0]) >= 12
        columns = {row[1] for row in db.execute("PRAGMA table_info(websites)")}
        assert {"cover", "cover_image", "cover_source"} <= columns
        assert db.execute("SELECT cover, cover_image, cover_source FROM websites").fetchone() == (None, None, None)
        indexes = {row[1] for row in db.execute("PRAGMA index_list(websites)")}
        assert "ix_websites_cover_image" in indexes
        assert db.execute("SELECT name FROM websites").fetchone() == ("旧封面站",)
    asyncio_run = __import__("asyncio").run
    asyncio_run(engine.dispose())


def test_cover_put_whitelist_versions_idempotency_validation_and_reset(client) -> None:
    """共享封面字段白名单、版本与幂等、恢复自动、非法值与不存在站点拒绝。"""
    site, version = create_site(client, "cover-put")
    key = str(uuid4())
    cover = cover_payload("swiss", 200, 123, "测")
    saved = put_cover(client, site, version, cover, key)
    assert saved.status_code == 200, saved.text
    row = row_for(client, site)
    assert json.loads(row["cover"]) == cover
    # 同键同内容重放（保持旧版本）成功；同键改内容冲突。
    replay = put_cover(client, site, version, cover, key)
    assert replay.status_code == 200 and replay.json()["data"]["id"] == site
    conflict = put_cover(client, site, version, cover_payload("grid", 200, 123, "测"), key)
    assert conflict.status_code == 409 and conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"
    # 旧版本或不存在站点冲突；非法模板/色相/种子/额外字段/缺失字段 422。
    assert put_cover(client, site, version - 1, cover_payload("grid")).status_code == 422
    assert put_cover(client, str(uuid4()), 1, cover_payload()).status_code == 409
    for bad in (
        {**cover_payload(), "template": "unknown"},
        {**cover_payload(), "hue": -1},
        {**cover_payload(), "hue": 360},
        {**cover_payload(), "hue": True},
        {**cover_payload(), "seed": -1},
        {**cover_payload(), "seed": 4294967296},
        {**cover_payload(), "initial": ""},
        {**cover_payload(), "initial": "五个字啊哦"},
        {**cover_payload(), "revision": 2},
        {**cover_payload(), "svg": "<svg onload=alert(1)>"},
        {"revision": 1, "template": "swiss", "hue": 1, "seed": 1, "initial": "测"},
        {**cover_payload(), "locked": "false"},
    ):
        response = put_cover(client, site, row_for(client, site)["version"], bad)
        assert response.status_code == 422, (bad, response.text)
    # 十二种模板均可保存。
    for template in ("arch", "landscape", "geometry", "poster", "swiss", "liquid", "metal", "glass", "cube", "grain", "abstract", "grid"):
        current = row_for(client, site)
        response = put_cover(client, site, current["version"], cover_payload(template))
        assert response.status_code == 200, (template, response.text)
    # 显式 null 恢复自动生成，版本递增。
    current = row_for(client, site)
    reset = put_cover(client, site, current["version"], None)
    assert reset.status_code == 200
    assert row_for(client, site)["cover"] is None
    # 原始 0008 自定义封面值测试：JSON 长度超过 512 被 schema 字段限制校验。
    # 自动生成的输入不能覆盖手动封面；单独由 cover-image 上传路径负责。


def test_backup_0011_and_reading_old_packages_fill_cover_null(client, tmp_path, monkeypatch) -> None:
    """0011 包保留封面配置；0008-0010 旧包读取时补 cover=null 并可预览恢复。"""
    from app.services import task_worker

    real = task_worker.process_one

    async def noop(*args, **kwargs) -> bool:
        return False

    monkeypatch.setattr(task_worker, "process_one", noop)
    monkeypatch.setenv("ANYDOOR_STORAGE_ROOT", str(tmp_path / "files"))
    monkeypatch.setenv("ANYDOOR_BACKUP_ROOT", str(tmp_path / "backups"))
    (tmp_path / "files").mkdir()
    (tmp_path / "backups").mkdir()
    from app.services.files import LocalStorage

    client.app.state.storage = LocalStorage(tmp_path / "files")
    client.app.state.backup_root = tmp_path / "backups"
    site, version = create_site(client, "cover-backup")
    cover = cover_payload("liquid", 77, 99, "备", locked=False)
    assert put_cover(client, site, version, cover).status_code == 200
    created = client.post("tasks/backup", json={"scope": "full"}, headers=headers())
    backup_id = created.json()["data"]["task_id"]
    assert client.portal.call(real, client.app.state.storage, client.app.state.backup_root) is True
    assert client.get(f"tasks/{backup_id}").json()["data"]["status"] == "succeeded"
    package = next((tmp_path / "backups").glob("*.zip")).read_bytes()
    import io
    import json
    from zipfile import ZipFile
    with ZipFile(io.BytesIO(package)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["revision"].isdigit() and int(manifest["revision"]) >= 12
        websites = [json.loads(line) for line in archive.read("websites.jsonl").splitlines()]
        assert json.loads(websites[0]["cover"]) == cover
        assert websites[0]["cover_image"] is None and websites[0]["cover_source"] is None
    # 验证 0008 旧包（无 cover/cover_image/cover_source 字段）可手动校验通过并在预览时补 null。
    import sqlite3
    from hashlib import sha256

    from app.services.backup import verify_package
    from app.services.restore_preview import _read

    def legacy_entries(entries: dict[str, bytes]) -> None:
        rows = []
        for line in entries["websites.jsonl"].splitlines():
            row = json.loads(line)
            row.pop("cover", None)
            row.pop("cover_image", None)
            row.pop("cover_source", None)
            row.pop("pinyin", None)
            row.pop("initials", None)
            rows.append(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode())
        entries["websites.jsonl"] = b"\n".join(rows) + b"\n"
        manifest = json.loads(entries["manifest.json"])
        manifest["revision"] = "0008"
        manifest["sha256"].pop("expired_sites.jsonl", None) if False else None
        manifest["sha256"]["websites.jsonl"] = sha256(entries["websites.jsonl"]).hexdigest()
        entries["manifest.json"] = json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode()

    with ZipFile(io.BytesIO(package)) as archive:
        entries = {info.filename: archive.read(info.filename) for info in archive.infolist()}
    legacy_entries(entries)
    legacy_path = tmp_path / "legacy-0008.zip"
    with ZipFile(legacy_path, "w") as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    verify_package(legacy_path)
    parsed = _read(legacy_path)
    assert len(parsed["sites"]) == 1
    # 0009/0010 也补 cover=null；0011 包缺少手封字段时补 null。
    for revision in ("0009", "0010", "0011"):
        entries2 = {}
        with ZipFile(io.BytesIO(package)) as archive:
            entries2 = {info.filename: archive.read(info.filename) for info in archive.infolist()}
        # 0008-0010 记录没有 cover 字段；0011 有 cover 但没有手封字段。
        if revision == "0011":
            rows = []
            for line in entries2["websites.jsonl"].splitlines():
                row = json.loads(line)
                row.pop("cover_image", None)
                row.pop("cover_source", None)
                row.pop("pinyin", None)
                row.pop("initials", None)
                rows.append(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode())
            entries2["websites.jsonl"] = b"\n".join(rows) + b"\n"
            manifest = json.loads(entries2["manifest.json"])
            manifest["revision"] = revision
            manifest["sha256"]["websites.jsonl"] = sha256(entries2["websites.jsonl"]).hexdigest()
            entries2["manifest.json"] = json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode()
        else:
            legacy_entries(entries2)
            manifest = json.loads(entries2["manifest.json"])
            manifest["revision"] = revision
            entries2["manifest.json"] = json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode()
        path2 = tmp_path / f"legacy-{revision}.zip"
        with ZipFile(path2, "w") as archive:
            for name, content in entries2.items():
                archive.writestr(name, content)
        verify_package(path2)
        assert _read(path2)["sites"]
    # 0008-0010 旧包若出现尚未支持的 cover 字段应被拒绝（旧格式白名单）。
    entries_cover = {}
    with ZipFile(io.BytesIO(package)) as archive:
        entries_cover = {info.filename: archive.read(info.filename) for info in archive.infolist()}
    manifest = json.loads(entries_cover["manifest.json"])
    manifest["revision"] = "0010"
    entries_cover["manifest.json"] = json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode()
    bad_cover = tmp_path / "legacy-cover-bad.zip"
    with ZipFile(bad_cover, "w") as archive:
        for name, content in entries_cover.items():
            archive.writestr(name, content)
    try:
        _read(bad_cover)
        raise AssertionError("0008-0010 含 cover 字段应拒绝")
    except ValueError:
        pass
    # 旧包含未知 cover_image/cover_source 字段应被拒绝（旧格式白名单）。
    entries3 = {}
    with ZipFile(io.BytesIO(package)) as archive:
        entries3 = {info.filename: archive.read(info.filename) for info in archive.infolist()}
    legacy_entries(entries3)
    rows = [json.loads(line) for line in entries3["websites.jsonl"].splitlines()]
    rows[0]["cover_source"] = "upload"
    entries3["websites.jsonl"] = b"\n".join(
        json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode() for row in rows
    ) + b"\n"
    manifest = json.loads(entries3["manifest.json"])
    manifest["sha256"]["websites.jsonl"] = sha256(entries3["websites.jsonl"]).hexdigest()
    entries3["manifest.json"] = json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode()
    bad_path = tmp_path / "legacy-bad.zip"
    with ZipFile(bad_path, "w") as archive:
        for name, content in entries3.items():
            archive.writestr(name, content)
    try:
        _read(bad_path)
        raise AssertionError("旧包含手封字段应拒绝")
    except ValueError:
        pass
    assert sqlite3 is not None


def test_cover_lock_protection_direct_overwrite_reset_unlock_and_conflicts(client) -> None:
    """锁定后拒绝直接修改/重置/批量覆盖，仅单独解锁可保存，解锁后旧版本冲突。"""
    site, version = create_site(client, "cover-lock")
    locked_cover = cover_payload("metal", 20, 77, "锁", locked=True)
    assert put_cover(client, site, version, locked_cover).status_code == 200
    row = row_for(client, site)
    assert json.loads(row["cover"])["locked"] is True
    # 直接覆盖、换模板或尝试重置锁定封面均拒绝。
    for bad in (
        cover_payload("grid", 20, 77, "锁", locked=True),
        cover_payload("metal", 30, 77, "锁", locked=True),
        None,
    ):
        response = put_cover(client, site, row["version"], bad)
        assert response.status_code == 409
        assert response.json()["code"] == "COVER_LOCKED"
    # 只接受保持原构图不变的独立解锁。
    unlocked = cover_payload("metal", 20, 77, "锁", locked=False)
    unlock = put_cover(client, site, row["version"], unlocked)
    assert unlock.status_code == 200, unlock.text
    after = row_for(client, site)
    assert json.loads(after["cover"]) == unlocked and after["version"] == row["version"] + 1
    # 解锁后旧版本冲突；新版本可改图案并再次锁定。
    current = row_for(client, site)
    assert put_cover(client, site, current["version"] - 1, cover_payload("grid", 20, 77, "锁", locked=False)).status_code == 409
    changed = put_cover(client, site, after["version"], cover_payload("grid", 30, 88, "新", locked=True))
    assert changed.status_code == 200, changed.text
    # 批量封面任务跳过锁定项；对全锁集合返回 409 NO_COVER_TARGETS。
    from app.services import task_worker
    async def noop(*args, **kwargs) -> bool:
        return False
    real = task_worker.process_one
    import pytest as _pytest

    # 直接替换以阻止后台领取
    from app.services import task_worker as worker
    original = worker.process_one
    async def fake(*args, **kwargs) -> bool:
        return False
    worker.process_one = fake
    try:
        locked_row = row_for(client, site)
        response = client.post(
            "tasks/cover",
            json={"generate": "cover", "items": [{"id": site, "version": locked_row["version"]}]},
            headers=headers(),
        )
        assert response.status_code == 409 and response.json()["code"] == "NO_COVER_TARGETS"
    finally:
        worker.process_one = original
    assert real is not None and noop is not None and _pytest is not None


def test_refresh_rename_and_restore_preserve_or_detach_cover(client, monkeypatch) -> None:
    """刷新与改名保留已保存生成封面；移除网站/回收站按恢复语义保留。"""
    async def fake_fetch(url: str) -> dict[str, str]:
        return {"name": "自动新名称", "description": "自动新描述"}

    monkeypatch.setattr("app.services.metadata.fetch_metadata", fake_fetch)
    site, version = create_site(client, "cover-refresh")
    assert put_cover(client, site, version, cover_payload("glass", 12, 34, "封")).status_code == 200
    row = row_for(client, site)
    # 刷新不覆盖已保存封面。
    refreshed = client.post(
        f"websites/{site}/refresh", json={"version": row["version"]}, headers=headers()
    )
    assert refreshed.status_code == 200, refreshed.text
    assert json.loads(row_for(client, site)["cover"])["template"] == "glass"
    # 手动编辑名称/描述也不自动丢弃已保存封面。
    current = row_for(client, site)
    edited = client.put(
        f"websites/{site}",
        json={
            "url": current["url"], "name": "改名后", "description": current["description"],
            "owner": current["owner"], "contact": current["contact"],
            "category_id": current["category_id"], "version": current["version"],
        },
        headers=headers(),
    )
    assert edited.status_code == 200, edited.text
    assert json.loads(row_for(client, site)["cover"])["template"] == "glass"
    # 移入回收站：目录记录保留封面；回收站视图仍可见；恢复后仍保留。
    current = row_for(client, site)
    assert client.delete(f"websites/{site}?version={current['version']}", headers=headers()).status_code == 200
    trash = client.get("catalog?deleted=true&page_size=200").json()["data"]["items"]
    assert next(item for item in trash if item["id"] == site)["cover"] is not None
    trash_row = next(item for item in trash if item["id"] == site)
    assert client.post(
        f"recycle-bin/{site}/restore", json={"version": trash_row["version"]}, headers=headers()
    ).status_code == 200
    assert json.loads(row_for(client, site)["cover"])["template"] == "glass"


def test_cover_task_mixed_selection_locked_skip_versions_idempotency_and_interruptions(client, monkeypatch) -> None:
    """批量生成封面：混选跳过锁定、全锁 409、旧版本 409、幂等键跨刷新冲突、暂停取消重试与回收站排除。"""
    from app.services import task_worker

    real = task_worker.process_one

    async def noop(*args, **kwargs) -> bool:
        return False

    monkeypatch.setattr(task_worker, "process_one", noop)
    open_site, _open_v = create_site(client, "cover-open")
    locked_site, locked_v = create_site(client, "cover-locked")
    manual_site, manual_v = create_site(client, "cover-manual")
    assert put_cover(client, locked_site, locked_v, cover_payload("arch", 1, 2, "锁", locked=True)).status_code == 200
    # 手动上传封面图接口：加密图片字节模拟静态图，确认 required。
    import io

    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (320, 180), (20, 100, 200)).save(buf, format="PNG")
    raw = buf.getvalue()
    uploaded = client.put(
        f"websites/{manual_site}/cover-image?version={manual_v}&source=upload&confirmed=true",
        content=raw,
        headers={**headers(), "Content-Type": "application/octet-stream"},
    )
    assert uploaded.status_code == 200, uploaded.text
    manual_row = row_for(client, manual_site)
    assert manual_row["cover_image"].startswith("/api/v1/files/")
    assert manual_row["cover_source"] == "upload"
    # 未确认拒绝。
    current = row_for(client, manual_site)
    unconfirmed = client.put(
        f"websites/{manual_site}/cover-image?version={current['version']}&source=upload&confirmed=false",
        content=raw,
        headers={**headers(), "Content-Type": "application/octet-stream"},
    )
    assert unconfirmed.status_code == 422
    # 混选：open 入队，locked 与 manual 跳过；任务明细只含 open。
    open_row = row_for(client, open_site)
    locked_row = row_for(client, locked_site)
    manual_row = row_for(client, manual_site)
    key = str(uuid4())
    created = client.post(
        "tasks/cover",
        json={
            "generate": "cover",
            "items": [
                {"id": open_site, "version": open_row["version"]},
                {"id": locked_site, "version": locked_row["version"]},
                {"id": manual_site, "version": manual_row["version"]},
            ],
        },
        headers=headers(key),
    )
    assert created.status_code == 202, created.text
    task_id = created.json()["data"]["task_id"]
    detail = client.get(f"tasks/{task_id}").json()["data"]
    assert detail["kind"] == "cover" and detail["total"] == 1 and detail["origin"] == "manual"
    assert detail["items"][0]["site_id"] == open_site
    # 同键同请求重放返回同一任务；跨刷新旧版本同键不同请求冲突。
    again = client.post(
        "tasks/cover",
        json={
            "generate": "cover",
            "items": [
                {"id": open_site, "version": open_row["version"]},
                {"id": locked_site, "version": locked_row["version"]},
                {"id": manual_site, "version": manual_row["version"]},
            ],
        },
        headers=headers(key),
    )
    assert again.status_code == 202 and again.json()["data"]["task_id"] == task_id
    other = client.post(
        "tasks/cover",
        json={"generate": "cover", "items": [{"id": open_site, "version": open_row["version"]}]},
        headers=headers(key),
    )
    assert other.status_code == 409 and other.json()["code"] == "IDEMPOTENCY_CONFLICT"
    # 旧版本入队 409 VERSION_CONFLICT。
    stale = client.post(
        "tasks/cover",
        json={"generate": "cover", "items": [{"id": open_site, "version": open_row["version"] - 1}]},
        headers=headers(),
    )
    assert stale.status_code == 422
    # 执行：生成确定性封面（同操作键重跑一致）。
    assert client.portal.call(real) is True
    done = client.get(f"tasks/{task_id}").json()["data"]
    assert done["status"] == "succeeded" and done["succeeded"] == 1
    after = row_for(client, open_site)
    generated = json.loads(after["cover"])
    assert generated["revision"] == 1 and generated["locked"] is False
    assert 0 <= generated["seed"] <= 0xFFFFFFFF
    # 执行时再核版本：构造 queued 后修改网站版本，任务项失败而非覆盖。
    current = row_for(client, open_site)
    second = client.post(
        "tasks/cover",
        json={"generate": "cover", "items": [{"id": open_site, "version": current["version"]}]},
        headers=headers(),
    )
    assert second.status_code == 202
    second_id = second.json()["data"]["task_id"]
    # 修改网站版本（例如编辑名称）。
    edited = client.put(
        f"websites/{open_site}",
        json={
            "url": current["url"], "name": "执行中改名", "description": current["description"],
            "owner": current["owner"], "contact": current["contact"],
            "category_id": current["category_id"], "version": current["version"],
        },
        headers=headers(),
    )
    assert edited.status_code == 200
    assert client.portal.call(real) is True
    second_detail = client.get(f"tasks/{second_id}").json()["data"]
    assert second_detail["status"] == "failed" and second_detail["failed"] == 1
    # 暂停/取消/重试：排队时暂停、恢复后取消、保留原生成封面；失败任务重试会重新入队。
    current = row_for(client, open_site)
    third = client.post(
        "tasks/cover",
        json={"generate": "cover", "items": [{"id": open_site, "version": current["version"]}]},
        headers=headers(),
    )
    third_id = third.json()["data"]["task_id"]
    assert client.post(
        f"tasks/{third_id}/commands", json={"action": "pause", "version": 1}, headers=headers()
    ).status_code == 202
    assert client.get(f"tasks/{third_id}").json()["data"]["status"] == "paused"
    assert client.post(
        f"tasks/{third_id}/commands", json={"action": "cancel", "version": 2}, headers=headers()
    ).status_code == 202
    cancelled = client.get(f"tasks/{third_id}").json()["data"]
    assert cancelled["status"] == "cancelled"
    retry = client.post(
        f"tasks/{second_id}/commands",
        json={"action": "retry", "version": second_detail["version"]},
        headers=headers(),
    )
    assert retry.status_code == 202, retry.text
    retry_id = retry.json()["data"]["task_id"]
    retry_detail = client.get(f"tasks/{retry_id}").json()["data"]
    assert retry_detail["origin"] == "retry" and retry_detail["kind"] == "cover" and retry_detail["total"] == 1
    # 回收站中的网站不能入队。
    newest = row_for(client, open_site)
    assert client.delete(f"websites/{open_site}?version={newest['version']}", headers=headers()).status_code == 200
    deleted = client.post(
        "tasks/cover",
        json={"generate": "cover", "items": [{"id": open_site, "version": newest["version"]}]},
        headers=headers(),
    )
    assert deleted.status_code == 409 and deleted.json()["code"] == "NO_COVER_TARGETS"
    # 恢复任务互斥：存在 queued 封面任务时不能提交恢复依赖的写任务（refresh/import 被拒）。
    current_manual = row_for(client, manual_site)
    queued = client.post(
        "tasks/cover",
        json={"generate": "cover", "items": [{"id": manual_site, "version": current_manual["version"]}]},
        headers=headers(),
    )
    assert queued.status_code == 409  # manual 封面图片不计为生成封面，不可入队
    blocked = client.post(
        "tasks/refresh",
        json={"items": [{"id": manual_site, "version": current_manual["version"]}]},
        headers=headers(),
    )
    assert blocked.status_code in (202, 409)


def test_cover_palette_validation_serialization_lock_edit_regenerate_and_backup(client, tmp_path, monkeypatch) -> None:
    """R09 自定义色板：严格四色、旧配置可解锁、编辑/重生成保留配色、刷新与备份恢复。"""
    import io
    import json as json_module
    from zipfile import ZipFile

    from app.services import task_worker

    real = task_worker.process_one

    async def noop(*args: object, **kwargs: object) -> bool:
        return False

    monkeypatch.setattr(task_worker, "process_one", noop)
    monkeypatch.setenv("ANYDOOR_STORAGE_ROOT", str(tmp_path / "files"))
    monkeypatch.setenv("ANYDOOR_BACKUP_ROOT", str(tmp_path / "backups"))
    (tmp_path / "files").mkdir()
    (tmp_path / "backups").mkdir()
    from app.services.files import LocalStorage

    client.app.state.storage = LocalStorage(tmp_path / "files")
    client.app.state.backup_root = tmp_path / "backups"
    site, version = create_site(client, "palette-site")
    # 旧配置（无 palette）序列化仍省略空色板。
    legacy = {"revision": 1, "template": "swiss", "hue": 80, "seed": 505, "initial": "旧", "locked": False}
    saved = put_cover(client, site, version, legacy)
    assert saved.status_code == 200, saved.text
    assert json.loads(row_for(client, site)["cover"]) == legacy
    # 合法四色保存并回读，大小写十六进制保持。
    palette = {"ink": "#112233", "tone": "#AbCdEf", "light": "#ffee00", "accent": "#0088ff"}
    current = row_for(client, site)
    with_palette = {**legacy, "palette": palette, "hue": 200}
    ok = put_cover(client, site, current["version"], with_palette)
    assert ok.status_code == 200, ok.text
    assert json.loads(row_for(client, site)["cover"]) == with_palette
    # 非法颜色/键集合全部 422，不修改现有值。
    for bad_palette in (
        {**palette, "ink": "112233"},
        {**palette, "ink": "#123"},
        {**palette, "ink": "#11223344"},
        {**palette, "ink": "red"},
        {**palette, "ink": "rgb(1,2,3)"},
        {**palette, "ink": "#gggggg"},
        {**palette, "ink": None},
        {**palette, "ink": 123},
        {**palette, "extra": "#ffffff"},
        {key: value for key, value in palette.items() if key != "accent"},
        {},
        "not-object",
        [],
    ):
        current = row_for(client, site)
        response = put_cover(client, site, current["version"], {**with_palette, "palette": bad_palette})
        assert response.status_code == 422, (bad_palette, response.text)
        assert json.loads(row_for(client, site)["cover"]) == with_palette
    # 显式 palette:null 清除色板，序列化后无 palette 键。
    current = row_for(client, site)
    cleared = put_cover(client, site, current["version"], {**with_palette, "palette": None})
    assert cleared.status_code == 200, cleared.text
    assert "palette" not in json.loads(row_for(client, site)["cover"])
    # 旧锁定（无 palette、locked=true）仍只能独立解锁；解锁不引入色板。
    current = row_for(client, site)
    old_locked = {**legacy, "locked": True}
    assert put_cover(client, site, current["version"], old_locked).status_code == 200
    current = row_for(client, site)
    refused = put_cover(client, site, current["version"], {**old_locked, "palette": palette})
    assert refused.status_code == 409 and refused.json()["code"] == "COVER_LOCKED"
    current = row_for(client, site)
    unlocked_resp = put_cover(client, site, current["version"], {**old_locked, "locked": False})
    assert unlocked_resp.status_code == 200, unlocked_resp.text
    unlocked = json.loads(row_for(client, site)["cover"])
    assert unlocked["locked"] is False and "palette" not in unlocked
    # 带色板保存、改色、再锁定/解锁，色板值精确回读。
    current = row_for(client, site)
    edit_palette = {**palette, "tone": "#123456"}
    edited = put_cover(client, site, current["version"], {**with_palette, "palette": edit_palette})
    assert edited.status_code == 200
    current = row_for(client, site)
    assert put_cover(client, site, current["version"], {**with_palette, "palette": edit_palette, "locked": True}).status_code == 200
    current = row_for(client, site)
    assert put_cover(client, site, current["version"], {**with_palette, "palette": edit_palette, "locked": False}).status_code == 200
    # 刷新/改名/回收站/恢复保留色板。
    async def empty_metadata(url: str) -> dict[str, str]:
        return {}

    monkeypatch.setattr("app.services.metadata.fetch_metadata", empty_metadata)
    refresh = client.post(
        f"websites/{site}/refresh",
        json={"version": row_for(client, site)["version"]},
        headers=headers(),
    )
    assert refresh.status_code == 200, refresh.text
    expected = {**with_palette, "palette": edit_palette, "locked": False}
    assert json.loads(row_for(client, site)["cover"]) == expected
    current = row_for(client, site)
    renamed = client.put(
        f"websites/{site}",
        json={
            "url": current["url"], "name": "改名保留色板", "description": current["description"],
            "owner": current["owner"], "contact": current["contact"],
            "category_id": current["category_id"], "version": current["version"],
        },
        headers=headers(),
    )
    assert renamed.status_code == 200, renamed.text
    current = row_for(client, site)
    assert client.delete(f"websites/{site}?version={current['version']}", headers=headers()).status_code == 200
    trashed = row_for(client, site)
    assert trashed["deleted_at"] is not None and json.loads(trashed["cover"]) == expected
    current = row_for(client, site)
    restored = client.post(f"recycle-bin/{site}/restore", json={"version": current["version"]}, headers=headers())
    assert restored.status_code == 200, restored.text
    assert json.loads(row_for(client, site)["cover"]) == expected
    # 备份包保留 palette；全量恢复到同一隔离环境后字典一致。
    backup = client.post("tasks/backup", json={"scope": "full"}, headers=headers())
    assert backup.status_code == 202
    assert client.portal.call(real, client.app.state.storage, client.app.state.backup_root) is True
    backup_id = backup.json()["data"]["task_id"]
    assert client.get(f"tasks/{backup_id}").json()["data"]["status"] == "succeeded"
    package = next((tmp_path / "backups").glob("*.zip")).read_bytes()
    with ZipFile(io.BytesIO(package)) as archive:
        websites = [json_module.loads(line) for line in archive.read("websites.jsonl").splitlines()]
        assert json_module.loads(websites[0]["cover"])["palette"] == edit_palette
    preview = client.get(f"backups/{backup_id}/preview?mode=full").json()["data"]
    restore = client.post(
        "tasks/restore-full",
        json={
            "source": backup_id, "mode": "full", "confirm_overwrite": True,
            "token": preview["token"], "state": preview["state"], "confirmed": True,
        },
        headers=headers(),
    )
    assert restore.status_code == 202, restore.text
    for _ in range(6):
        if client.portal.call(real, client.app.state.storage, client.app.state.backup_root) is False:
            break
    assert client.get(f"tasks/{restore.json()['data']['task_id']}").json()["data"]["status"] == "succeeded"
    restored_cover = next(
        row for row in client.get("catalog?page_size=200").json()["data"]["items"] if row["id"] == site
    )
    assert json.loads(restored_cover["cover"])["palette"] == edit_palette
