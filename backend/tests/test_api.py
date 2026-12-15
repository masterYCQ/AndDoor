from pathlib import Path
from uuid import uuid4


def test_catalog_round_trip(tmp_path: Path, monkeypatch) -> None:
    from alembic import command
    from alembic.config import Config
    from fastapi.testclient import TestClient

    monkeypatch.setenv(
        "ANYDOOR_DATABASE_URL", "sqlite+aiosqlite:///" + (tmp_path / "test.db").as_posix()
    )
    from app.main import app

    command.upgrade(Config("alembic.ini"), "head")
    with TestClient(app, base_url="http://testserver/api/v1/") as client:

        def key():
            return {"Idempotency-Key": str(uuid4())}

        headers = key()
        payload = {"url": "example.com"}
        first = client.post("websites", json=payload, headers=headers)
        assert first.status_code == 201
        site = first.json()["data"]["id"]
        assert client.post("websites", json=payload, headers=headers).json()["data"]["id"] == site
        assert client.post("websites", json=payload, headers=key()).status_code == 409
        assert client.get("catalog").json()["data"]["total"] == 1
        assert client.delete(f"websites/{site}?version=1", headers=key()).status_code == 200
        assert (
            client.post("websites", json=payload, headers=key()).json()["code"]
            == "WEBSITE_IN_RECYCLE_BIN"
        )
        batch = [" example.com ", "a.example.com", "http://A.example.com:80/", "bad url"]
        preview = client.post("websites/preview", json={"urls": batch}).json()["data"]
        assert [row["status"] for row in preview] == ["trash", "ready", "duplicate", "invalid"]
        assert client.get("catalog").json()["data"]["total"] == 1
        path = f"recycle-bin/{site}/restore"
        assert client.post(path, json={"version": 1}, headers=key()).status_code == 409
        assert client.post(path, json={"version": 2}, headers=key()).status_code == 200
        assert client.get("catalog").json()["data"]["items"][0]["deleted_at"] is None
