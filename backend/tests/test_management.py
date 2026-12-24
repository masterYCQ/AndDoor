import sqlite3
from uuid import uuid4


def key():
    return {"Idempotency-Key": str(uuid4())}


def snapshot(client):
    return client.get("catalog").json()["data"]


def seed(client):
    for name in ("alpha", "beta", "gamma"):
        assert (
            client.post("websites", json={"url": name + ".example.com"}, headers=key()).status_code
            == 201
        )
    return snapshot(client)["items"]


def test_search_candidates(client):
    seed(client)
    assert client.post(
        "websites",
        headers=key(),
        json={"name": "重庆银行", "url": "https://192.0.2.8:8443", "owner": "甲"},
    ).is_success
    site = snapshot(client)["items"][0]
    terms = [
        {"field": "name", "value": "cqyh"},
        {"field": "ip", "value": "192.0"},
        {"field": "port", "value": "8443"},
        {"field": "owner", "value": "甲"},
    ]

    def search():
        result = client.post("catalog/search", json={"terms": terms})
        assert result.status_code == 200
        return result.json()["data"]

    assert search() == {"version": snapshot(client)["version"], "ids": [site["id"]]}
    terms[2]["value"] = "844"
    assert not search()["ids"]
    terms[2]["value"] = "8443"
    assert batch(client, refs(site), "delete").is_success
    assert not search()["ids"]
    assert (
        client.post(
            "catalog/search", json={"terms": [{"field": "fav", "value": "true"}]}
        ).status_code
        == 422
    )


def refs(*sites):
    return [{"id": s["id"], "version": s["version"]} for s in sites]


def batch(client, items, action="update", **changes):
    return client.post(
        "websites/batch", json={"items": items, "action": action, **changes}, headers=key()
    )


def test_shared_order_pin_and_stale_version(client):
    a, b, c = seed(client)
    path = "websites/order"
    data = {
        "category_id": a["category_id"],
        "ids": [c["id"], a["id"], b["id"]],
        "version": snapshot(client)["version"],
    }
    assert client.put(path, json={**data, "ids": data["ids"][:2]}, headers=key()).status_code == 409
    assert client.put(path, json=data, headers=key()).status_code == 200
    assert client.put(path, json=data, headers=key()).status_code == 409
    ordered = sorted(snapshot(client)["items"], key=lambda s: s["position"])
    assert [s["id"] for s in ordered] == data["ids"]
    assert batch(client, refs(ordered[1]), pinned=True).status_code == 200
    pinned = next(s for s in snapshot(client)["items"] if s["pinned"])
    assert pinned["id"] == a["id"]
    assert batch(client, refs(pinned), pinned=False).status_code == 200
    assert not any(s["pinned"] for s in snapshot(client)["items"])


def test_atomic_updates_and_soft_delete(client):
    a, b, c = seed(client)
    group = client.post("categories", json={"name": "共享"}, headers=key()).json()["data"]["id"]
    assert batch(client, refs(a, a), owner="甲").status_code == 422
    assert batch(client, refs(a), action="delete", owner="甲").status_code == 422
    assert (
        batch(client, refs(a, b), owner="甲", contact="team", category_id=group).status_code == 200
    )
    rows = {s["id"]: s for s in snapshot(client)["items"]}
    for s in (a, b):
        changed = rows[s["id"]]
        assert (changed["owner"], changed["contact"], changed["category_id"]) == (
            "甲",
            "team",
            group,
        )
    assert rows[c["id"]] == c
    mixed = {
        "version": snapshot(client)["version"],
        "category_id": group,
        "ids": [a["id"], c["id"]],
    }
    assert client.put("websites/order", json=mixed, headers=key()).status_code == 409
    assert batch(client, refs(a, c), action="delete").status_code == 409
    assert not any(s["deleted_at"] for s in snapshot(client)["items"])
    assert batch(client, refs(*[rows[s["id"]] for s in (a, b)]), action="delete").status_code == 200
    assert sum(bool(s["deleted_at"]) for s in snapshot(client)["items"]) == 2


def test_refresh_protects_manual_content_and_replays_once(client, monkeypatch, tmp_path):
    calls = []

    async def offline(url):
        calls.append(url)
        return {"name": "自动名称", "description": "自动描述"}

    monkeypatch.setattr("app.services.metadata.fetch_metadata", offline)
    created = []
    for i, payload in enumerate([{"name": "保留", "description": "手填"}, {}]):
        item = client.post(
            "websites", json={"url": f"meta{i}.example.com", **payload}, headers=key()
        ).json()["data"]
        created.append(len(calls))
        path = f"websites/{item['id']}/refresh"
        headers = key()
        for _ in range(2):
            assert client.post(path, json={"version": 1}, headers=headers).status_code == 200
        stored = next(s for s in snapshot(client)["items"] if s["id"] == item["id"])
        assert stored["name"] == payload.get("name", "自动名称")
        assert stored["description"] == payload.get("description", "自动描述")
        with sqlite3.connect(tmp_path / "test.db") as db:
            manual = db.execute(
                "SELECT manual_name, manual_description FROM websites WHERE id=?", (item["id"],)
            ).fetchone()
        assert manual == (int(bool(payload.get("name"))), int(bool(payload.get("description"))))
    assert created == [1, 3]
    assert calls == [
        "http://meta0.example.com/",
        "http://meta0.example.com/",
        "http://meta1.example.com/",
        "http://meta1.example.com/",
    ]
    # 创建自动获取各一次；相同幂等键重放刷新不重复抓取。
    headers = key()
    payload = {"url": "https://replay-create.example.com", "description": "手填说明"}
    first = client.post("websites", json=payload, headers=headers)
    assert first.status_code == 201
    after_create = len(calls)
    replay = client.post("websites", json=payload, headers=headers)
    assert replay.status_code == 201 and replay.json()["data"] == first.json()["data"]
    assert len(calls) == after_create
    assert calls.count("https://replay-create.example.com/") == 1


def test_visit_deduplicated_hourly(client, tmp_path):
    site = seed(client)[0]
    headers = key()
    for _ in range(2):
        assert client.post(f"websites/{site['id']}/visit", headers=headers).status_code == 200
    item = snapshot(client)["items"][0]
    assert item["visit_count"] == 1 and item["version"] == site["version"]
    with sqlite3.connect(tmp_path / "test.db") as db:
        assert db.execute("SELECT sum(visits) FROM hourly_visits").fetchone() == (1,)


def test_team_popular_periods_and_ties(client, tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from app.services import management

    now = datetime(2026, 12, 16, 16, 15, tzinfo=UTC)
    monkeypatch.setattr(management, "ranking_now", lambda: now, raising=False)
    a, b, c = seed(client)

    def ranking(period="7d"):
        result = client.get("websites/popular", params={"period": period})
        assert result.status_code == 200
        return [(r["id"], r["visits"]) for r in result.json()["data"]["items"]]

    assert ranking() == []
    start = now.replace(minute=0)
    with sqlite3.connect(tmp_path / "test.db") as db:
        for site, days, count, minute in [
            (a, 10, 5, 0),
            (b, 0, 2, 1),
            (c, 0, 2, 2),
            (a, 30, 9, 0),
            (b, 6, 1, 0),
            (c, 7, 2, 0),
        ]:
            hour = start - timedelta(days=days)
            last = hour + timedelta(minutes=minute)
            db.execute(
                "INSERT INTO hourly_visits(site_id,hour,visits) VALUES(?,?,?)",
                (site["id"], hour.isoformat(), count),
            )
            db.execute(
                "UPDATE websites SET visit_count=visit_count+?,last_visit=max(last_visit,?) WHERE id=?",
                (count, last.isoformat(), site["id"]),
            )
    assert ranking("today") == [(c["id"], 2), (b["id"], 2)]
    assert ranking() == [(b["id"], 3), (c["id"], 2)]
    assert ranking("30d") == [(a["id"], 5), (c["id"], 4), (b["id"], 3)]
    assert ranking("all")[0] == (a["id"], 14)
    assert client.get("websites/popular?period=bad").status_code == 422
    assert batch(client, refs(b), "delete").status_code == 200
    assert ranking() == [(c["id"], 2)]
    assert all(row[0] != b["id"] for row in ranking("all"))


def test_business_cache_reuses_invalidates_and_clears(client, monkeypatch):
    from app.services import management

    calls = 0
    original = management.popular_rows

    async def counted(*args):
        nonlocal calls
        calls += 1
        return await original(*args)

    monkeypatch.setattr(management, "popular_rows", counted)
    site = seed(client)[0]

    def popular():
        return client.get("websites/popular").json()["data"]["items"]

    assert popular() == popular() == []
    assert calls == 1
    assert client.post(f"websites/{site['id']}/visit", headers=key()).is_success
    before = snapshot(client)
    ranking = popular()
    assert ranking[0]["visits"] == 1 and calls == 2
    status = client.get("cache").json()["data"]
    assert status["entries"] == 2 and status["bytes"] > 0
    assert (
        client.delete("cache", headers={"Origin": "https://other.example.com"}).status_code == 403
    )
    assert client.delete("cache").json()["data"]["entries"] == 0
    assert snapshot(client) == before and popular() == ranking and calls == 3


def test_team_popular_limit_and_default(client):
    for i in range(11):
        site = client.post("websites", json={"url": f"item{i}.example.com"}, headers=key()).json()[
            "data"
        ]["id"]
        assert client.post(f"websites/{site}/visit", headers=key()).status_code == 200
    report = client.get("websites/popular").json()["data"]
    assert report["period"] == "7d"
    assert len(report["items"]) == 10
    assert all(set(item) == {"id", "visits", "last_visit"} for item in report["items"])


def test_catalog_pinyin(client):
    for name in ("代码管理", "团队文档", "研发工具", "Git 项目看板"):
        assert (
            client.post(
                "websites",
                json={"url": f"site{len(snapshot(client)['items'])}.example.com", "name": name},
                headers=key(),
            ).status_code
            == 201
        )
    items = snapshot(client)["items"]
    assert {s["name"]: (s["pinyin"], s["initials"]) for s in items} == {
        "代码管理": ("daimaguanli", "dmgl"),
        "团队文档": ("tuanduiwendang", "tdwd"),
        "研发工具": ("yanfagongju", "yfgj"),
        "Git 项目看板": ("gitxiangmukanban", "gitxmkb"),
    }


def test_phrase_search_keys_follow_rename(client):
    site = client.post(
        "websites", json={"url": "bank.example.com", "name": "重庆银行"}, headers=key()
    ).json()["data"]["id"]
    initial = snapshot(client)["items"][0]
    assert (initial["pinyin"], initial["initials"]) == ("chongqingyinhang", "cqyh")
    change = client.put(
        f"websites/{site}",
        json={"url": "bank.example.com", "name": "龘 · API 2", "version": initial["version"]},
        headers=key(),
    )
    assert change.is_success
    edited = snapshot(client)["items"][0]
    assert (edited["pinyin"], edited["initials"]) == ("daapi2", "dapi2")


def test_catalog_state_distinguishes_visits_and_shared_changes(client):
    def status():
        response = client.get("catalog/state")
        assert response.status_code == 200
        return response.json()["data"]

    empty = status()
    assert empty["total"] == empty["visits"] == empty["deleted"] == 0
    site = seed(client)[0]
    before = status()
    assert before["version"] == snapshot(client)["version"] and before["total"] == 3
    headers = key()
    for _ in range(2):
        assert client.post(f"websites/{site['id']}/visit", headers=headers).is_success
    assert status() == {**before, "visits": 1}
    assert batch(client, refs(site), "delete").is_success
    assert status() == {**before, "version": before["version"] + 1, "visits": 1, "deleted": 1}
    assert before["generation"] == empty["generation"]


def test_trash_refresh_excludes_active_sites(client):
    site = seed(client)[0]
    assert batch(client, refs(site), "delete").is_success
    result = client.get("catalog?deleted_only=true").json()["data"]
    assert result["total"] == 1
    assert [row["id"] for row in result["items"]] == [site["id"]]
    assert snapshot(client)["total"] == 3
