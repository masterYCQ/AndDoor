"""R21 共享设置、独立版本与 0005 迁移回归。"""

import sqlite3
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from app.services import events as events_module


def headers(key: str | None = None) -> dict[str, str]:
    return {"Idempotency-Key": key or str(uuid4())}


def snapshot(client) -> dict:
    response = client.get("settings")
    assert response.status_code == 200
    return response.json()["data"]


def update(client, version: int, values: dict, *, confirm: bool = False, key: str | None = None):
    return client.put(
        "settings",
        json={
            "version": version,
            "settings": values,
            "confirm_shorter_retention": confirm,
        },
        headers=headers(key),
    )


def test_settings_defaults_contract_and_independent_version(client):
    initial = snapshot(client)
    assert initial["version"] == 1
    expected_settings = {
        "name": "任意门",
        "english_name": "AnyDoor",
        "description": "团队内部网站导航",
        "footer": "",
        "popular_limit": 10,
        "visit_interval": 30,
        "inactive_days": 90,
        "retention_days": 7,
    }
    # R21/R04 新增字段属于默认契约；旧字段仍须精确一致。
    if "logo" in initial["settings"]:
        expected_settings.update({"logo": "", "favicon": "", "classification_rules": []})
    assert initial["settings"] == initial["defaults"] == expected_settings
    changed = {**initial["settings"], "name": "团队导航", "footer": "内部使用"}
    saved = update(client, 1, changed)
    assert saved.status_code == 200
    assert saved.json()["data"] == {"version": 2}
    current = snapshot(client)
    assert current["version"] == 2
    assert current["settings"]["name"] == "团队导航"
    assert current["settings"]["footer"] == "内部使用"
    assert current["defaults"]["name"] == "任意门"


def test_settings_idempotency_conflict_and_stale_version(client):
    current = snapshot(client)
    changed = {**current["settings"], "popular_limit": 5}
    key = str(uuid4())
    first = update(client, 1, changed, key=key)
    assert first.status_code == 200 and first.json()["data"]["version"] == 2
    # 同键同内容重放返回原结果，不再推进版本。
    assert update(client, 1, changed, key=key).status_code == 200
    assert snapshot(client)["version"] == 2
    # 同键异内容拒绝。
    conflicting = update(client, 1, {**changed, "popular_limit": 4}, key=key)
    assert conflicting.status_code == 409
    assert conflicting.json()["code"] == "IDEMPOTENCY_CONFLICT"
    # 旧版本提交拒绝且不覆盖最新内容。
    stale = update(client, 1, {**changed, "popular_limit": 6})
    assert stale.status_code == 409
    assert stale.json()["code"] == "VERSION_CONFLICT"
    assert snapshot(client)["settings"]["popular_limit"] == 5


def test_settings_shortening_retention_requires_confirmation(client):
    current = snapshot(client)
    shorter = {**current["settings"], "retention_days": 3}
    blocked = update(client, 1, shorter)
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "RETENTION_CONFIRMATION"
    assert snapshot(client)["settings"]["retention_days"] == 7
    confirmed = update(client, 1, shorter, confirm=True)
    assert confirmed.status_code == 200
    assert snapshot(client)["settings"]["retention_days"] == 3
    # 延长保留期不需要额外确认。
    longer = {**shorter, "retention_days": 10}
    assert update(client, 2, longer).status_code == 200
    assert snapshot(client)["settings"]["retention_days"] == 10


def test_settings_validation_rejects_missing_extra_and_out_of_range(client):
    current = snapshot(client)
    incomplete = {key: value for key, value in current["settings"].items() if key != "footer"}
    assert update(client, 1, incomplete).status_code == 422
    extra = update(client, 1, {**current["settings"], "secret": "x"})
    assert extra.status_code == 422
    for field, value in [
        ("name", ""),
        ("english_name", "   "),
        ("popular_limit", 0),
        ("popular_limit", 51),
        ("visit_interval", 0),
        ("visit_interval", 3601),
        ("retention_days", 0),
        ("retention_days", 3651),
    ]:
        bad = update(client, 1, {**current["settings"], field: value}, confirm=True)
        assert bad.status_code == 422, (field, value, bad.text)
    assert snapshot(client) == current


def test_popular_limit_applies_to_list_and_invalidates_cache(client, monkeypatch):
    from app.services import management

    calls = 0
    original = management.popular_rows

    async def counted(*args):
        nonlocal calls
        calls += 1
        return await original(*args)

    monkeypatch.setattr(management, "popular_rows", counted)
    for index in range(12):
        site = client.post(
            "websites", json={"url": f"p{index}.example.com", "name": f"热门{index}"}, headers=headers()
        ).json()["data"]["id"]
        assert client.post(f"websites/{site}/visit", headers=headers()).status_code == 200

    def popular():
        response = client.get("websites/popular?period=all")
        assert response.status_code == 200
        return response.json()["data"]["items"]

    assert len(popular()) == 10 and calls == 1
    # 缓存命中不重复聚合。
    assert len(popular()) == 10 and calls == 1
    current = snapshot(client)
    assert update(client, 1, {**current["settings"], "popular_limit": 5}).status_code == 200
    assert len(popular()) == 5 and calls == 2


def test_custom_retention_governs_restore_and_cleanup(client, tmp_path):
    from app.services import recycle

    current = snapshot(client)
    assert update(
        client, 1, {**current["settings"], "retention_days": 3}, confirm=True
    ).status_code == 200
    site = client.post(
        "websites", json={"url": "retention.example.com"}, headers=headers()
    ).json()["data"]["id"]
    assert client.delete(f"websites/{site}?version=1", headers=headers()).status_code == 200
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute(
            "UPDATE websites SET deleted_at=? WHERE id=?",
            ((datetime.now(UTC) - timedelta(days=4)).isoformat(), site),
        )
    # 超过自定义 3 天后拒绝恢复。
    rejected = client.post(
        f"recycle-bin/{site}/restore", json={"version": 2}, headers=headers()
    )
    assert rejected.status_code == 409
    assert client.portal.call(recycle.cleanup, datetime.now(UTC)) == 1
    assert client.get("catalog").json()["data"]["total"] == 0
    assert client.get("recycle-bin/expired").json()["data"]["ids"] == [site]


def test_extending_retention_protects_existing_trash(client, tmp_path):
    from app.services import recycle

    site = client.post(
        "websites", json={"url": "keep.example.com"}, headers=headers()
    ).json()["data"]["id"]
    assert client.delete(f"websites/{site}?version=1", headers=headers()).status_code == 200
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute(
            "UPDATE websites SET deleted_at=? WHERE id=?",
            ((datetime.now(UTC) - timedelta(days=4)).isoformat(), site),
        )
    current = snapshot(client)
    assert update(client, 1, {**current["settings"], "retention_days": 10}).status_code == 200
    assert client.portal.call(recycle.cleanup, datetime.now(UTC)) == 0
    assert (
        client.post(
            f"recycle-bin/{site}/restore", json={"version": 2}, headers=headers()
        ).status_code
        == 200
    )


def test_settings_publish_catalog_event_after_commit(client):
    original = events_module.catalog_events.publish
    publishes = 0

    def counted():
        nonlocal publishes
        publishes += 1
        original()

    events_module.catalog_events.publish = counted
    try:
        current = snapshot(client)
        assert (
            update(client, 1, {**current["settings"], "popular_limit": 4}).status_code
            == 200
        )
        assert publishes == 1
        # 版本冲突不推送。
        assert update(client, 1, {**current["settings"], "popular_limit": 4}).status_code == 409
        assert publishes == 1
    finally:
        events_module.catalog_events.publish = original


def test_0005_upgrade_preserves_existing_data(tmp_path, monkeypatch):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import create_async_engine

    db_path = tmp_path / "upgrade.db"
    url = "sqlite+aiosqlite:///" + db_path.as_posix()
    monkeypatch.setenv("ANYDOOR_DATABASE_URL", url)
    from app.core import database

    engine = create_async_engine(url)
    event.listen(engine.sync_engine, "connect", database.enable_foreign_keys)
    monkeypatch.setattr(database, "engine", engine)
    config = Config("alembic.ini")
    command.upgrade(config, "0004")
    with sqlite3.connect(db_path) as db:
        db.execute(
            "INSERT INTO categories(id,name,builtin,position) VALUES(?, '旧分类', 0, 5)",
            (str(uuid4()),),
        )
        db.execute(
            "INSERT INTO websites(id,url,url_key,name,description,owner,contact,"
            "category_id,version,position,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "018f0000-0000-7000-8000-000000000001",
                "https://legacy.example.com/",
                "legacy-key",
                "旧网站",
                "",
                "",
                "",
                "00000000-0000-7000-8000-000000000001",
                1,
                1,
                "2026-12-01T00:00:00+00:00",
            ),
        )
    command.upgrade(config, "head")
    with sqlite3.connect(db_path) as db:
        assert db.execute(
            "SELECT version,payload FROM shared_settings WHERE key='site'"
        ).fetchone() == (1, "{}")
        assert db.execute("SELECT name FROM websites").fetchone() == ("旧网站",)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
