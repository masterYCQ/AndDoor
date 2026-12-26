"""R03 拼音检索键：0018 回填、写入持久化、持久化检索与旧备份兼容恢复。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from hashlib import sha256
from pathlib import Path
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from alembic import command as alembic_command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import event
from sqlalchemy.ext.asyncio import create_async_engine

from app.core import database
from app.repositories.backup import (
    BACKUP_REVISIONS,
    CURRENT_BACKUP_REVISION,
    PHONETIC_BACKUP_REVISIONS,
    TABLES,
)
from app.services import backup as backup_service
from app.services import restore as restore_service
from app.services import task_worker
from app.services.files import LocalStorage
from app.services.full_restore import prepare_full
from app.services.restore_preview import _read


def headers() -> dict[str, str]:
    return {"Idempotency-Key": str(uuid4())}


def legacy_package(package: Path, target: Path, *, remove_phonetics: bool = True) -> Path:
    """将 0018 备份包改写成 0017 或异常旧包，并重写清单摘要。"""
    with ZipFile(package) as source:
        entries = {info.filename: source.read(info.filename) for info in source.infolist()}
    rows = []
    for line in entries["websites.jsonl"].splitlines():
        row = json.loads(line)
        if remove_phonetics:
            row.pop("pinyin", None)
            row.pop("initials", None)
        rows.append(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode())
    entries["websites.jsonl"] = b"\n".join(rows) + b"\n"
    manifest = json.loads(entries["manifest.json"])
    manifest["revision"] = "0017"
    manifest["sha256"]["websites.jsonl"] = sha256(entries["websites.jsonl"]).hexdigest()
    entries["manifest.json"] = json.dumps(
        manifest, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode()
    with ZipFile(target, "w", ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return target


def _sites_rows(entries: dict[str, bytes]) -> list[dict[str, object]]:
    return [json.loads(line) for line in entries["websites.jsonl"].splitlines()]


def _set_sites_rows(entries: dict[str, bytes], rows: list[dict[str, object]]) -> None:
    entries["websites.jsonl"] = (
        "\n".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) for row in rows)
        + "\n"
    ).encode()
    manifest = json.loads(entries["manifest.json"])
    manifest["sha256"]["websites.jsonl"] = sha256(entries["websites.jsonl"]).hexdigest()
    entries["manifest.json"] = json.dumps(
        manifest, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode()


def _rewrite(package: Path, target: Path, mutate) -> Path:
    with ZipFile(package) as source:
        entries = {info.filename: source.read(info.filename) for info in source.infolist()}
    mutate(entries)
    with ZipFile(target, "w", ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return target


def test_0018_migration_backfill_constraints_and_downgrade(tmp_path, monkeypatch) -> None:
    """0017→0018 回填历史网站（含回收站、多音词、英文、数字与空名称），降级阻断且不进入备份表清单。"""
    assert BACKUP_REVISIONS == tuple(f"{year:04d}" for year in range(8, 19))
    assert CURRENT_BACKUP_REVISION == "0018"
    assert PHONETIC_BACKUP_REVISIONS == ("0018",)
    assert "service_state" not in {table.name for table in TABLES}
    db_path = tmp_path / "phonetics-migration.db"
    url = "sqlite+aiosqlite:///" + db_path.as_posix()
    monkeypatch.setenv("ANYDOOR_DATABASE_URL", url)
    engine = create_async_engine(url)
    event.listen(engine.sync_engine, "connect", database.enable_foreign_keys)
    monkeypatch.setattr(database, "engine", engine)
    config = Config("alembic.ini")
    alembic_command.upgrade(config, "0017")
    default = "00000000-0000-7000-8000-000000000001"
    rows = [
        ("018f0000-0000-7000-8000-000000000901", "重庆银行", None),
        ("018f0000-0000-7000-8000-000000000902", "Git 研发看板 2", None),
        ("018f0000-0000-7000-8000-000000000903", "   ", None),
        ("018f0000-0000-7000-8000-000000000904", "回收站站点", "2026-12-01T00:00:00+00:00"),
    ]
    with sqlite3.connect(db_path) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(websites)")}
        assert "pinyin" not in columns and "initials" not in columns
        for index, (identifier, name, deleted_at) in enumerate(rows):
            site_url = f"https://legacy-{index}.example.com/"
            db.execute(
                "INSERT INTO websites(id,url,url_key,name,description,owner,contact,category_id,"
                "version,deleted_at,position,pinned,visit_count,updated_at,last_visit,icon,"
                "manual_name,manual_description) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    identifier,
                    site_url,
                    sha256(site_url.encode()).hexdigest(),
                    name,
                    "",
                    "",
                    "",
                    default,
                    1,
                    deleted_at,
                    0,
                    0,
                    0,
                    "2026-12-01T00:00:00+00:00",
                    "",
                    "",
                    1,
                    1,
                ),
            )
        db.commit()
    alembic_command.upgrade(config, "0018")
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == ("0018",)
        columns = {row[1]: row for row in db.execute("PRAGMA table_info(websites)")}
        assert columns["pinyin"][3] == 1 and columns["initials"][3] == 1
        assert columns["pinyin"][4] == "''" and columns["initials"][4] == "''"
        stored = {
            identifier: (pinyin, initials)
            for identifier, pinyin, initials in db.execute(
                "SELECT id,pinyin,initials FROM websites"
            ).fetchall()
        }
        assert stored[rows[0][0]] == ("chongqingyinhang", "cqyh")
        assert stored[rows[1][0]] == ("gityanfakanban2", "gityfkb2")
        assert stored[rows[2][0]] == ("", "")
        assert stored[rows[3][0]] == ("huishouzhanzhandian", "hszzd")
        # NOT NULL 约束由迁移列声明落实。
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "UPDATE websites SET pinyin=NULL WHERE id=?",
                (rows[0][0],),
            )
    script = ScriptDirectory.from_config(config)
    with pytest.raises(RuntimeError, match="拼音检索键"):
        script.get_revision("0018").module.downgrade()
    asyncio.run(engine.dispose())


def test_0018_batches_backfill_more_than_500_rows(tmp_path, monkeypatch) -> None:
    """回填按 500 条分批仍覆盖全部网站；跨批名称均得到持久化键。"""
    db_path = tmp_path / "phonetics-batches.db"
    url = "sqlite+aiosqlite:///" + db_path.as_posix()
    monkeypatch.setenv("ANYDOOR_DATABASE_URL", url)
    engine = create_async_engine(url)
    event.listen(engine.sync_engine, "connect", database.enable_foreign_keys)
    monkeypatch.setattr(database, "engine", engine)
    config = Config("alembic.ini")
    alembic_command.upgrade(config, "0017")
    default = "00000000-0000-7000-8000-000000000001"
    with sqlite3.connect(db_path) as db:
        db.executemany(
            "INSERT INTO websites(id,url,url_key,name,description,owner,contact,category_id,"
            "version,position,pinned,visit_count,updated_at,last_visit,icon,manual_name,"
            "manual_description) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    f"018f0000-0000-7000-8000-{index:012d}",
                    f"https://batch-{index}.example.com/",
                    sha256(f"https://batch-{index}.example.com/".encode()).hexdigest(),
                    f"第{index}站" if index != 505 else "最终批次站",
                    "",
                    "",
                    "",
                    default,
                    1,
                    0,
                    0,
                    0,
                    "2026-12-01T00:00:00+00:00",
                    "",
                    "",
                    1,
                    1,
                )
                for index in range(1, 508)
            ],
        )
        db.commit()
    alembic_command.upgrade(config, "0018")
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT count(*) FROM websites").fetchone() == (507,)
        assert db.execute("SELECT count(*) FROM websites WHERE pinyin='' OR initials=''").fetchone() == (0,)
        assert db.execute(
            "SELECT pinyin,initials FROM websites WHERE name='最终批次站'"
        ).fetchone() == ("zuizhongpicizhan", "zzpcz")
    asyncio.run(engine.dispose())


def test_write_paths_persist_phonetics_and_catalog_search_uses_columns(
    client, tmp_path, monkeypatch
) -> None:
    """新增、改名、刷新与后台导入写入正确键；目录与候选搜索直接使用数据库持久化值。"""
    default = client.get("catalog").json()["data"]["categories"][0]["id"]
    response = client.post(
        "websites",
        json={"url": "https://code.example.com/", "name": "代码管理", "category_id": default},
        headers=headers(),
    )
    assert response.status_code == 201, response.text
    site_id = response.json()["data"]["id"]
    with sqlite3.connect(tmp_path / "test.db") as db:
        assert db.execute(
            "SELECT pinyin,initials FROM websites WHERE id=?", (site_id,)
        ).fetchone() == ("daimaguanli", "dmgl")

    item = next(
        row for row in client.get("catalog?page_size=200").json()["data"]["items"]
        if row["id"] == site_id
    )
    changed = client.put(
        f"websites/{site_id}",
        json={
            "url": "https://code.example.com/",
            "name": "研发文档",
            "description": "",
            "owner": "",
            "contact": "",
            "category_id": default,
            "version": item["version"],
        },
        headers=headers(),
    )
    assert changed.status_code == 200, changed.text
    with sqlite3.connect(tmp_path / "test.db") as db:
        assert db.execute(
            "SELECT name,pinyin,initials FROM websites WHERE id=?", (site_id,)
        ).fetchone() == ("研发文档", "yanfawendang", "yfwd")

    # 篡改数据库中的检索键后，目录与候选扫描都应直接读取持久化列（而非按名称重算）。
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute(
            "UPDATE websites SET pinyin='persisted-key', initials='pkey' WHERE id=?",
            (site_id,),
        )
        db.commit()
    current = next(
        row for row in client.get("catalog?page_size=200").json()["data"]["items"]
        if row["id"] == site_id
    )
    assert (current["pinyin"], current["initials"]) == ("persisted-key", "pkey")
    persisted = client.post(
        "catalog/search", json={"terms": [{"field": "name", "value": "pkey"}]}
    )
    assert persisted.status_code == 200
    assert persisted.json()["data"]["ids"] == [site_id]
    missing_old = client.post(
        "catalog/search", json={"terms": [{"field": "name", "value": "yfwd"}]}
    )
    assert missing_old.status_code == 200 and missing_old.json()["data"]["ids"] == []

    # 恢复正确键后，真实后台导入与自动刷新路径分别写入持久化键。
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute(
            "UPDATE websites SET pinyin='yanfawendang', initials='yfwd' WHERE id=?",
            (site_id,),
        )
        db.commit()

    async def run_import() -> str:
        from app.repositories import tasks as repo
        from app.services.tasks import enqueue_import

        async with database.sessions.begin() as db:
            payload = json.dumps(
                {
                    "url": "https://team.example.com/",
                    "name": "团队文档",
                    "description": "",
                    "owner": "",
                    "contact": "",
                    "category_id": default,
                }
            )
            task_id = await enqueue_import(db, [payload], origin="manual")
            job_item = await repo.next_item(db, task_id)
            assert job_item is not None
            job_item["kind"] = "import"
            await repo.update_task(db, task_id, status="running")
        error = await task_worker.process_website(job_item)
        assert error == "", error
        return task_id

    client.portal.call(run_import)
    imported = next(
        row for row in client.get("catalog?page_size=200").json()["data"]["items"]
        if row["name"] == "团队文档"
    )
    assert (imported["pinyin"], imported["initials"]) == ("tuanduiwendang", "tdwd")

    async def fake_metadata(url: str) -> dict[str, str]:
        return {"name": "新自动名", "description": "", "icon": ""}

    monkeypatch.setattr("app.services.metadata.fetch_metadata", fake_metadata)
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute(
            "UPDATE websites SET name=?, pinyin=?, initials=?, manual_name=0 WHERE id=?",
            ("旧自动名", "jiuzidongming", "jzdm", imported["id"]),
        )
        db.commit()
    refreshed = client.post(
        f"websites/{imported['id']}/refresh",
        json={"version": imported["version"]},
        headers=headers(),
    )
    assert refreshed.status_code == 200, refreshed.text
    with sqlite3.connect(tmp_path / "test.db") as db:
        assert db.execute(
            "SELECT name,pinyin,initials FROM websites WHERE id=?", (imported["id"],)
        ).fetchone() == ("新自动名", "xinzidongming", "xzdm")


def test_0018_backup_and_legacy_package_validation(client, tmp_path, monkeypatch) -> None:
    """0018 包含拼音列；0017 无列旧包按名称补齐；0017 含拼音或 0018 非法拼音均拒绝。"""
    from app import main

    real = task_worker.process_one

    async def noop(*args: object, **kwargs: object) -> bool:
        return False

    monkeypatch.setattr(task_worker, "process_one", noop)
    monkeypatch.setattr(main, "monitor_tasks", noop)
    storage_root, backup_root = tmp_path / "files", tmp_path / "backups"
    storage_root.mkdir()
    backup_root.mkdir()
    client.app.state.storage = LocalStorage(storage_root)
    client.app.state.backup_root = backup_root
    created = client.post(
        "websites",
        json={"url": "https://backup-key.example.com/", "name": "重庆银行"},
        headers=headers(),
    )
    assert created.status_code == 201, created.text
    identifier = uuid4()
    client.portal.call(
        backup_service.create_package, backup_root, identifier, client.app.state.storage
    )
    package = backup_root / f"{identifier}.zip"
    manifest = backup_service.verify_package(package)
    assert manifest["revision"] == "0018"
    with ZipFile(package) as archive:
        rows = _sites_rows({info.filename: archive.read(info.filename) for info in archive.infolist()})
    assert rows and (rows[0]["pinyin"], rows[0]["initials"]) == ("chongqingyinhang", "cqyh")

    # 0017 旧包去掉 pinyin/initials 列后仍可校验与读取，并可按名称补齐；即使包内键值被篡改，
    # 预览与读取均按名称重建键值。
    old_package = legacy_package(package, tmp_path / "legacy-0017.zip")
    assert backup_service.verify_package(old_package)["revision"] == "0017"
    assert len(_read(old_package)["sites"]) == 1

    legacy_with_keys = legacy_package(
        package, tmp_path / "legacy-0017-with-keys.zip", remove_phonetics=False
    )
    with pytest.raises(ValueError, match="拼音检索键字段"):
        _read(legacy_with_keys)

    def break_current(entries: dict[str, bytes]) -> None:
        rows = _sites_rows(entries)
        rows[0]["pinyin"] = 123
        _set_sites_rows(entries, rows)

    bad_current = _rewrite(package, tmp_path / "bad-current.zip", break_current)
    with pytest.raises(ValueError, match="拼音检索键无效"):
        _read(bad_current)

    def missing_current(entries: dict[str, bytes]) -> None:
        rows = _sites_rows(entries)
        rows[0].pop("initials")
        _set_sites_rows(entries, rows)

    missing = _rewrite(package, tmp_path / "missing-current.zip", missing_current)
    with pytest.raises(ValueError, match="拼音检索键无效"):
        _read(missing)
    assert real is task_worker.process_one or callable(real)


def test_restore_refreshes_and_persists_phonetics_for_old_and_new_packages(
    client, tmp_path, monkeypatch
) -> None:
    """旧 0017 包读取补齐、新包篡改键值在恢复时按名称重算，全量与增量均写回正确键。"""
    from app import main

    async def idle(*args: object, **kwargs: object) -> None:
        stopping = kwargs.get("stopping")
        if stopping is not None:
            await stopping.wait()

    real = task_worker.process_one
    monkeypatch.setattr(task_worker, "process_one", idle)
    monkeypatch.setattr(main, "monitor_tasks", idle)
    storage_root, backup_root = tmp_path / "files", tmp_path / "backups"
    storage_root.mkdir()
    backup_root.mkdir()
    client.app.state.storage = LocalStorage(storage_root)
    client.app.state.backup_root = backup_root
    default = client.get("catalog").json()["data"]["categories"][0]["id"]
    created = client.post(
        "websites",
        json={"url": "https://restore-key.example.com/", "name": "重庆银行"},
        headers=headers(),
    )
    assert created.status_code == 201, created.text
    site_id = created.json()["data"]["id"]
    default_id = default
    assert default_id
    identifier = uuid4()
    client.portal.call(
        backup_service.create_package, backup_root, identifier, client.app.state.storage
    )
    package = backup_root / f"{identifier}.zip"

    # 1) 新 0018 包内键值被篡改，prepare_full 读取后仍保留包值，refresh_phonetics 恢复为按名称计算。
    def tamper(entries: dict[str, bytes]) -> None:
        rows = _sites_rows(entries)
        rows[0]["pinyin"] = "tampered-pinyin"
        rows[0]["initials"] = "tampered-initials"
        _set_sites_rows(entries, rows)

    tampered = _rewrite(package, tmp_path / "tampered-0018.zip", tamper)
    manifest = backup_service.verify_package(tampered)
    token = sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
    tables = prepare_full(tampered, token, LocalStorage(storage_root))
    assert tables["websites"][0]["pinyin"] == "tampered-pinyin"
    restore_service.refresh_phonetics(tables["websites"])
    assert (tables["websites"][0]["pinyin"], tables["websites"][0]["initials"]) == (
        "chongqingyinhang",
        "cqyh",
    )

    # 2) 0017 旧包无拼音列，读取时补齐；prepare 增量准备返回按名称重算后的条目。
    old_package = legacy_package(package, tmp_path / "legacy-0017.zip")
    old_manifest = backup_service.verify_package(old_package)
    old_token = sha256(json.dumps(old_manifest, sort_keys=True).encode()).hexdigest()
    entries, groups, icons = restore_service.prepare(
        old_package,
        old_token,
        set(),
        LocalStorage(storage_root),
    )
    assert len(entries) == 1
    assert (entries[0]["pinyin"], entries[0]["initials"]) == ("chongqingyinhang", "cqyh")

    # 3) 实际写入路径：以真实仓储插入新站，核对写库列与按名称重建的键值一致。
    from app.repositories.restore import insert_missing

    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute("DELETE FROM websites WHERE id=?", (site_id,))
        db.commit()
    for row in entries:
        row["pinyin"] = "tampered-pinyin"
        row["initials"] = "tampered-initials"
    restore_service.refresh_phonetics(entries)

    async def insert() -> None:
        async with database.sessions.begin() as db:
            await insert_missing(db, entries, groups, icons, "/api/v1/files/")

    client.portal.call(insert)
    with sqlite3.connect(tmp_path / "test.db") as db:
        assert db.execute("SELECT count(*) FROM websites").fetchone() == (1,)
        assert db.execute(
            "SELECT pinyin,initials FROM websites WHERE pinyin='chongqingyinhang'"
        ).fetchone() == ("chongqingyinhang", "cqyh")
        assert db.execute(
            "SELECT count(*) FROM websites WHERE pinyin LIKE 'tampered%'"
        ).fetchone() == (0,)

    # 4) 全量恢复真实任务入口：上传一份 0017 旧包，预览、提交并运行执行器，最终数据库列按名称写入。
    upload_package = tmp_path / "legacy-0017-upload.zip"
    upload_package.write_bytes(old_package.read_bytes())
    uploaded = client.post(
        "backups/upload",
        content=upload_package.read_bytes(),
        headers={**headers(), "Content-Type": "application/zip"},
    )
    assert uploaded.status_code == 201, uploaded.text
    legacy_id = uploaded.json()["data"]["task_id"]
    preview = client.get(f"backups/{legacy_id}/preview?mode=full").json()["data"]
    command = {
        "mode": "full",
        "source": legacy_id,
        "token": preview["token"],
        "state": preview["state"],
        "confirmed": True,
        "confirm_overwrite": True,
    }
    accepted = client.post("tasks/restore-full", json=command, headers=headers())
    assert accepted.status_code == 202, accepted.text
    restore_id = accepted.json()["data"]["task_id"]
    detail = client.get(f"tasks/{restore_id}").json()["data"]
    for _ in range(6):
        if detail["status"] in {"succeeded", "partial", "failed"}:
            break
        client.portal.call(real, client.app.state.storage, client.app.state.backup_root)
        detail = client.get(f"tasks/{restore_id}").json()["data"]
    assert detail["status"] == "succeeded", detail
    with sqlite3.connect(tmp_path / "test.db") as db:
        assert db.execute(
            "SELECT name,pinyin,initials FROM websites WHERE url=?",
            ("https://restore-key.example.com/",),
        ).fetchone() == ("重庆银行", "chongqingyinhang", "cqyh")
        assert db.execute("SELECT count(*) FROM websites").fetchone() == (1,)
