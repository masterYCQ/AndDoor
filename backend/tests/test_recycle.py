import sqlite3
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest


def post(client, path, body=None):
    return client.post(path, json=body, headers={"Idempotency-Key": str(uuid4())})


def deleted(client):
    site = post(client, "websites", {"url": "recycle.example.com"}).json()["data"]["id"]
    assert post(client, f"websites/{site}/visit").is_success
    assert client.delete(
        f"websites/{site}?version=1", headers={"Idempotency-Key": str(uuid4())}
    ).is_success
    row = client.get("catalog").json()["data"]["items"][0]
    return site, datetime.fromisoformat(row["deleted_at"]) + timedelta(days=7)


def test_expired_restore_is_rejected_before_timer(client, tmp_path):
    site, _ = deleted(client)
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute(
            "update websites set deleted_at=?",
            ((datetime.now(UTC) - timedelta(days=7)).isoformat(),),
        )
    assert post(client, f"recycle-bin/{site}/restore", {"version": 2}).status_code == 409


def test_expiry_boundary_and_rollback(client, tmp_path):
    from app.services.recycle import cleanup

    site, end = deleted(client)
    before = client.get("catalog").json()["data"]["version"]
    assert client.portal.call(cleanup, end - timedelta(microseconds=1)) == 0
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute(
            "CREATE TRIGGER interrupt BEFORE DELETE ON websites BEGIN SELECT RAISE(ABORT,'test'); END"
        )
    from sqlalchemy.exc import IntegrityError

    with pytest.raises(IntegrityError):
        client.portal.call(cleanup, end)
    with sqlite3.connect(tmp_path / "test.db") as db:
        assert db.execute("select sum(visits) from hourly_visits").fetchone() == (1,)
        assert db.execute("select count(*) from expired_sites").fetchone() == (0,)
        db.execute("DROP TRIGGER interrupt")
    assert client.portal.call(cleanup, end) == 1
    assert client.portal.call(cleanup, end) == 0
    catalog = client.get("catalog").json()["data"]
    assert catalog["items"] == [] and catalog["version"] == before + 1
    assert client.get("recycle-bin/expired").json()["data"]["ids"] == [site]
    with sqlite3.connect(tmp_path / "test.db") as db:
        assert db.execute("select sum(visits) from archived_visits").fetchone() == (1,)
        assert not db.execute("pragma foreign_key_check").fetchall()
    assert post(client, "websites", {"url": "recycle.example.com"}).status_code == 201


def test_restored_site_survives_original_deadline(client):
    from app.services.recycle import cleanup

    site, end = deleted(client)
    assert post(client, f"recycle-bin/{site}/restore", {"version": 2}).is_success
    assert client.portal.call(cleanup, end) == 0
    assert client.get("catalog").json()["data"]["items"][0]["id"] == site


def test_clock_rollback_cannot_expire_early(client, tmp_path):
    from app.services.recycle import cleanup

    _, end = deleted(client)
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute(
            "insert into cleanup_state values ('recycle-expiry',?,'pending',0)", (end.isoformat(),)
        )
    assert client.portal.call(cleanup, end - timedelta(seconds=1)) == 0
    assert client.get("catalog").json()["data"]["total"] == 1
    assert client.portal.call(cleanup, end) == 1


def test_concurrent_cleanup_only_archives_once(client):
    import asyncio

    from app.services.recycle import cleanup

    _, end = deleted(client)

    async def run():
        return await asyncio.gather(cleanup(end), cleanup(end))

    assert sorted(client.portal.call(run)) == [0, 1]
