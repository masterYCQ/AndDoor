from uuid import uuid4


def test_catalog_round_trip(client) -> None:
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
    assert_categories(client, key)


def assert_categories(client, key):
    def catalog():
        return client.get("catalog").json()["data"]

    def change(path, **data):
        return client.put(
            "categories/" + path, headers=key(), json={"version": catalog()["version"], **data}
        )

    default = catalog()["categories"][0]["id"]
    group = client.post("categories", json={"name": "研发"}, headers=key()).json()["data"]["id"]
    assert change("order", ids=[group, default]).status_code == 200
    assert catalog()["categories"][0]["id"] == group
    assert change("order", ids=[group, group]).status_code == 409
    assert change(default, name="其他").status_code == 409
    assert change(group, name="未分类").status_code == 409
    assert change(group, name="开发").status_code == 200
    version = catalog()["version"]
    assert (
        client.delete(f"categories/{default}?version={version}", headers=key()).status_code == 409
    )
    for i in range(4):
        result = client.post(
            "websites",
            headers=key(),
            json={"url": f"{i}.example.com", "category_id": group, "owner": "甲"},
        )
        assert result.status_code == 201
    last = result.json()["data"]["id"]
    assert client.delete(f"websites/{last}?version=1", headers=key()).status_code == 200
    assert client.delete(f"categories/{group}?version={version}", headers=key()).status_code == 409
    current = catalog()["version"]
    assert client.delete(f"categories/{group}?version={current}", headers=key()).status_code == 200
    moved = [s for s in catalog()["items"] if s["owner"] == "甲"]
    assert len(moved) == 4 and all(s["category_id"] == default for s in moved)
    assert sum(bool(s["deleted_at"]) for s in moved) == 1
    assert (
        client.post(f"recycle-bin/{last}/restore", json={"version": 3}, headers=key()).status_code
        == 200
    )


def test_category_order_conflict_when_new_category_added(client):
    """新增分类后旧排序版本失效；完整最新排序可保存。"""
    def snapshot():
        return client.get("catalog").json()["data"]

    def headers():
        return {"Idempotency-Key": str(uuid4())}

    default = snapshot()["categories"][0]["id"]
    before = snapshot()["version"]
    group = client.post("categories", json={"name": "研发"}, headers=headers()).json()["data"]["id"]
    # 旧版本排序不包含新增分类，必须拒绝。
    stale = client.put(
        "categories/order",
        json={"version": before, "ids": [group, default]},
        headers=headers(),
    )
    assert stale.status_code == 409
    current = snapshot()["version"]
    assert client.put(
        "categories/order",
        json={"version": current, "ids": [group, default]},
        headers=headers(),
    ).status_code == 200
    assert [item["id"] for item in snapshot()["categories"]] == [group, default]


def test_category_create_reuse_idempotency_conflicts_and_validation(client):
    """发现流程复用 POST categories：重放同一分类，冲突不新增，校验直接拒绝。"""
    def headers(value: str | None = None):
        return {"Idempotency-Key": value or str(uuid4())}

    def snapshot():
        return client.get("catalog?page_size=200").json()["data"]

    before = snapshot()
    request_key = str(uuid4())
    created = client.post("categories", json={"name": "运维内网"}, headers=headers(request_key))
    assert created.status_code == 201, created.text
    group_id = created.json()["data"]["id"]
    after_create = snapshot()
    assert after_create["version"] == before["version"] + 1
    matching = [row for row in after_create["categories"] if row["name"] == "运维内网"]
    assert len(matching) == 1 and matching[0]["id"] == group_id and matching[0]["builtin"] == 0

    # 同键同内容：复用同一分类编号，不新增分类，不推进目录版本。
    replay = client.post("categories", json={"name": "运维内网"}, headers=headers(request_key))
    assert replay.status_code == 201
    assert replay.json()["data"]["id"] == group_id
    assert snapshot() == after_create

    # 同键异内容：409 IDEMPOTENCY_CONFLICT，不创建第二个分类也不推进版本。
    conflict = client.post("categories", json={"name": "另一分类"}, headers=headers(request_key))
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"
    assert snapshot() == after_create

    # 不同键提交重名分类：409 CATEGORY_EXISTS，目录保持不变。
    duplicate = client.post("categories", json={"name": "运维内网"}, headers=headers())
    assert duplicate.status_code == 409
    assert duplicate.json()["code"] == "CATEGORY_EXISTS"
    assert snapshot() == after_create

    # 空名、超长、多余字段、缺少或非法幂等键均返回 422 且不写库。
    for payload in ({"name": ""}, {"name": "   "}, {"name": "类" * 61}, {"name": "带多余字段", "extra": 1}):
        invalid = client.post("categories", json=payload, headers=headers())
        assert invalid.status_code == 422, (payload, invalid.text)
    assert client.post("categories", json={"name": "缺少幂等键"}).status_code == 422
    assert (
        client.post("categories", json={"name": "非法幂等键"}, headers={"Idempotency-Key": "not-a-uuid"})
        .status_code
        == 422
    )
    assert snapshot() == after_create
