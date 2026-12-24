import asyncio
import json
import sqlite3
from datetime import datetime, timedelta
from uuid import uuid4

from app.services import events as events_module
from app.services.events import CatalogEvents


def key():
    return {"Idempotency-Key": str(uuid4())}


def test_catalog_events_stream_ready_changed_and_heartbeat():
    """SSE 只在提交后推进序号，空闲时仅发送心跳。"""

    async def check():
        events = CatalogEvents()
        stream = events.stream("gen-1")
        ready = await anext(stream)
        assert ready.startswith("event: ready\n")
        assert "id: gen-1:0\n" in ready
        assert json.loads(ready.split("data: ", 1)[1].strip()) == {
            "schema": 1,
            "resource": "catalog",
            "sequence": 0,
        }

        events.publish()
        changed = await anext(stream)
        assert changed.startswith("event: catalog.changed\n")
        assert "id: gen-1:1\n" in changed
        assert json.loads(changed.split("data: ", 1)[1].strip())["sequence"] == 1

        original = events_module.HEARTBEAT_SECONDS
        try:
            events_module.HEARTBEAT_SECONDS = 0.01
            heartbeat = await anext(stream)
            assert heartbeat == "event: heartbeat\ndata: alive\n\n"
        finally:
            events_module.HEARTBEAT_SECONDS = original
        await stream.aclose()
        assert not events._listeners

    asyncio.run(check())


def test_events_endpoint_headers_and_ready_frame(client):
    with client.stream("GET", "events") as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.headers["cache-control"] == "no-store"
        lines = response.iter_lines()
        assert next(lines) == "event: ready"
        event_id = next(lines)
        data = next(lines)
        assert event_id.startswith("id: ")
        payload = json.loads(data.removeprefix("data: "))
        assert payload["schema"] == 1
        assert payload["resource"] == "catalog"
        assert isinstance(payload["sequence"], int)
        assert payload["sequence"] >= 0
        generation, sequence = event_id.removeprefix("id: ").rsplit(":", 1)
        assert generation
        assert int(sequence) == payload["sequence"]


def test_write_publishes_once_after_commit_and_rolls_back_without_signal(client):
    async def run():
        original_publish = events_module.catalog_events.publish
        publishes = 0

        def counted():
            nonlocal publishes
            publishes += 1
            original_publish()

        events_module.catalog_events.publish = counted
        try:
            headers = key()
            first = client.post(
                "websites", json={"url": "notify.example.com"}, headers=headers
            )
            assert first.status_code == 201
            site_id = first.json()["data"]["id"]
            assert publishes == 1

            # 同键重放复用结果，不再发一次目录通知。
            assert client.post(
                "websites", json={"url": "notify.example.com"}, headers=headers
            ).json()["data"]["id"] == site_id
            assert publishes == 1

            # 版本冲突与非法输入都在提交前失败，不得推送。
            assert client.delete(f"websites/{site_id}?version=99", headers=key()).status_code == 409
            assert publishes == 1
            assert client.post(
                "websites", json={"url": "bad url"}, headers=key()
            ).status_code == 422
            assert publishes == 1
        finally:
            events_module.catalog_events.publish = original_publish

    asyncio.run(run())


def test_single_site_conflict_delete_and_idempotent_replay(client):
    """旧版本编辑不覆盖新内容；删除后拒绝旧草稿；同键编辑只执行一次。"""
    default = client.get("catalog").json()["data"]["categories"][0]["id"]
    created = client.post(
        "websites",
        json={"url": "conflict.example.com", "name": "初稿", "category_id": default},
        headers=key(),
    )
    assert created.status_code == 201
    site_id = created.json()["data"]["id"]

    def item():
        return next(
            row
            for row in client.get("catalog").json()["data"]["items"]
            if row["id"] == site_id
        )

    assert item()["version"] == 1
    edit_headers = key()
    edit = {
        "url": "conflict.example.com",
        "name": "甲的修改",
        "description": "",
        "owner": "甲",
        "contact": "",
        "category_id": default,
        "version": 1,
    }
    assert client.put(f"websites/{site_id}", json=edit, headers=edit_headers).status_code == 200
    assert client.put(f"websites/{site_id}", json=edit, headers=edit_headers).status_code == 200
    assert item()["version"] == 2
    assert item()["name"] == "甲的修改"

    conflicting = client.put(
        f"websites/{site_id}", json={**edit, "name": "不应写入"}, headers=edit_headers
    )
    assert conflicting.json()["code"] == "IDEMPOTENCY_CONFLICT"
    stale = client.put(
        f"websites/{site_id}",
        json={**edit, "name": "乙的旧稿"},
        headers=key(),
    )
    assert stale.status_code == 409
    assert stale.json()["code"] == "VERSION_CONFLICT"
    assert item()["name"] == "甲的修改"
    assert item()["version"] == 2

    assert client.delete(f"websites/{site_id}?version=2", headers=key()).status_code == 200
    blocked = client.put(
        f"websites/{site_id}",
        json={**edit, "name": "删除后的旧稿"},
        headers=key(),
    )
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "VERSION_CONFLICT"
    after_delete = item()
    assert after_delete["deleted_at"] is not None
    assert after_delete["name"] == "甲的修改"


def test_recycle_cleanup_publishes_only_after_committed_batch(client, tmp_path):
    """到期清理提交后才通知；触发器回滚不发送目录变更。"""
    from sqlalchemy.exc import IntegrityError

    from app.services import recycle

    original_publish = events_module.catalog_events.publish
    publishes = 0

    def counted():
        nonlocal publishes
        publishes += 1
        original_publish()

    events_module.catalog_events.publish = counted
    try:
        created = client.post(
            "websites", json={"url": "expire.example.com"}, headers=key()
        )
        site_id = created.json()["data"]["id"]
        assert client.delete(f"websites/{site_id}?version=1", headers=key()).status_code == 200
        row = client.get("catalog").json()["data"]["items"][0]
        end = datetime.fromisoformat(row["deleted_at"]) + timedelta(days=7)
        with sqlite3.connect(tmp_path / "test.db") as db:
            db.execute(
                "CREATE TRIGGER interrupt BEFORE DELETE ON websites "
                "BEGIN SELECT RAISE(ABORT,'test'); END"
            )
        before = publishes
        try:
            client.portal.call(recycle.cleanup, end)
        except IntegrityError:
            pass
        else:
            raise AssertionError("清理应因触发器失败")
        assert publishes == before
        with sqlite3.connect(tmp_path / "test.db") as db:
            db.execute("DROP TRIGGER interrupt")
        assert client.portal.call(recycle.cleanup, end) == 1
        assert publishes == before + 1
    finally:
        events_module.catalog_events.publish = original_publish
