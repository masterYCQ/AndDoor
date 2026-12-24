"""R08 单个添加、批量预览与后台导入的自动获取名称、描述和图标。"""

import hashlib
import sqlite3
from uuid import uuid4


def key(value: str | None = None) -> dict[str, str]:
    return {"Idempotency-Key": value or str(uuid4())}


def snapshot(client) -> dict:
    return client.get("catalog?page_size=200").json()["data"]


def row_for(client, site_id: str) -> dict:
    return next(row for row in snapshot(client)["items"] if row["id"] == site_id)


def flags(tmp_path, site_id: str) -> tuple[int, int]:
    with sqlite3.connect(tmp_path / "test.db") as db:
        row = db.execute(
            "SELECT manual_name, manual_description FROM websites WHERE id=?", (site_id,)
        ).fetchone()
    assert row is not None
    return int(row[0]), int(row[1])


def fake_metadata(monkeypatch, results: dict[str, dict[str, str]], calls: list[str]):
    async def fetch(url: str) -> dict[str, str]:
        calls.append(url)
        if url not in results:
            raise ValueError("无法安全获取网站信息，请手动补充。")
        return dict(results[url])

    monkeypatch.setattr("app.services.metadata.fetch_metadata", fetch)


def test_inspect_is_read_only_validates_and_reports_unavailable(client, monkeypatch):
    calls: list[str] = []
    fake_metadata(
        monkeypatch,
        {
            "https://portal.example/": {
                "name": "Portal One",
                "description": "Portal Desc",
                "icon": "data:image/png;base64,AAAA",
            },
            "https://onlyname.example/": {"name": "Only Name"},
        },
        calls,
    )
    before = snapshot(client)
    ok = client.post("websites/inspect", json={"url": "HTTPS://PORTAL.EXAMPLE:443"})
    assert ok.status_code == 200, ok.text
    assert ok.json()["data"] == {
        "url": "https://portal.example/",
        "available": True,
        "name": "Portal One",
        "description": "Portal Desc",
        "icon": "data:image/png;base64,AAAA",
    }
    partial = client.post("websites/inspect", json={"url": "https://onlyname.example"})
    assert partial.status_code == 200
    assert partial.json()["data"] == {
        "url": "https://onlyname.example/",
        "available": True,
        "name": "Only Name",
        "description": "",
        "icon": "",
    }
    unavailable = client.post("websites/inspect", json={"url": "https://blocked.example/x"})
    assert unavailable.status_code == 200
    assert unavailable.json()["data"] == {
        "url": "https://blocked.example/x",
        "available": False,
        "name": "",
        "description": "",
        "icon": "",
    }
    assert client.post("websites/inspect", json={"url": "file:///etc/passwd"}).status_code == 422
    assert client.post("websites/inspect", json={"url": ""}).status_code == 422
    assert client.post("websites/inspect", json={"url": "https://ok.example", "extra": 1}).status_code == 422
    # inspect 是只读的：不需要幂等键，不写目录也不推进版本。
    assert snapshot(client) == before
    assert calls == [
        "https://portal.example/",
        "https://onlyname.example/",
        "https://blocked.example/x",
    ]


def test_create_auto_fills_manual_flags_and_icon(client, monkeypatch, tmp_path):
    calls: list[str] = []
    icon = "data:image/png;base64,iVBORw0KGgo="
    fake_metadata(
        monkeypatch,
        {
            "https://portal.example/": {
                "name": "Portal One",
                "description": "Portal Desc",
                "icon": icon,
            },
            "https://nameonly.example/": {"name": "Name Only"},
            "https://descriptiononly.example/": {"description": "Only Desc"},
            "https://same.example/": {"name": "Same Name", "description": "Same Desc"},
        },
        calls,
    )

    # 空名称与描述：全部自动填充并标记为自动来源，图标随创建保存。
    empty = client.post("websites", json={"url": "https://portal.example"}, headers=key())
    assert empty.status_code == 201
    auto = row_for(client, empty.json()["data"]["id"])
    assert auto["name"] == "Portal One"
    assert auto["description"] == "Portal Desc"
    assert auto["icon"] == icon
    assert "manual_name" not in auto and "manual_description" not in auto
    assert flags(tmp_path, auto["id"]) == (0, 0)

    # 手填名称和描述：保留提交值并标记手动来源。
    manual_resp = client.post(
        "websites",
        json={
            "url": "https://custom.example",
            "name": "自定义名称",
            "description": "自定义描述",
        },
        headers=key(),
    )
    assert manual_resp.status_code == 201
    manual = row_for(client, manual_resp.json()["data"]["id"])
    assert manual["name"] == "自定义名称"
    assert manual["description"] == "自定义描述"
    assert flags(tmp_path, manual["id"]) == (1, 1)

    # 服务端未获取到信息时，成员手填的任意非回退名称与描述均视为手动来源。
    same = client.post(
        "websites",
        json={
            "url": "https://portal.example/mirror",
            "name": "Portal One",
            "description": "Portal Desc",
        },
        headers=key(),
    )
    same_row = row_for(client, same.json()["data"]["id"])
    assert same_row["name"] == "Portal One"
    assert same_row["description"] == "Portal Desc"
    assert flags(tmp_path, same_row["id"]) == (1, 1)

    # 提交值与自动获取结果一致（前端自动填充后回传）：仍视为自动来源。
    matched = client.post(
        "websites",
        json={"url": "https://same.example", "name": "Same Name", "description": "Same Desc"},
        headers=key(),
    )
    matched_row = row_for(client, matched.json()["data"]["id"])
    assert flags(tmp_path, matched_row["id"]) == (0, 0)

    # 获取失败且未填写：名称回退为规范化 URL 的主机名与端口，标记自动以便刷新补全。
    offline = client.post(
        "websites",
        json={"url": "http://192.0.2.8:8443/health"},
        headers=key(),
    )
    assert offline.status_code == 201
    fallback = row_for(client, offline.json()["data"]["id"])
    assert fallback["name"] == "192.0.2.8:8443"
    assert fallback["description"] == ""
    assert flags(tmp_path, fallback["id"]) == (0, 0)
    assert fallback["icon"] == ""

    # 访问异常时前端回退相同的主机名与端口：仍视为自动来源。
    same_fallback = client.post(
        "websites",
        json={"url": "http://offline.example:8080/dead", "name": "offline.example:8080"},
        headers=key(),
    )
    fallback_row = row_for(client, same_fallback.json()["data"]["id"])
    assert fallback_row["name"] == "offline.example:8080"
    assert flags(tmp_path, fallback_row["id"]) == (0, 0)

    # 获取失败但成员手填名称/描述：保留并标记手动。
    manual_failed = client.post(
        "websites",
        json={
            "url": "https://unreachable.example",
            "name": "手填失败名称",
            "description": "手填失败描述",
        },
        headers=key(),
    )
    manual_failed_row = row_for(client, manual_failed.json()["data"]["id"])
    assert manual_failed_row["name"] == "手填失败名称"
    assert manual_failed_row["description"] == "手填失败描述"
    assert flags(tmp_path, manual_failed_row["id"]) == (1, 1)

    # 仅获取到名称时，空描述保持为空且标记自动；仅获取到描述时，名称回退主机且描述自动。
    name_only = client.post("websites", json={"url": "https://nameonly.example"}, headers=key())
    name_only_row = row_for(client, name_only.json()["data"]["id"])
    assert name_only_row["name"] == "Name Only"
    assert name_only_row["description"] == ""
    assert flags(tmp_path, name_only_row["id"]) == (0, 0)
    desc_only = client.post(
        "websites", json={"url": "https://descriptiononly.example"}, headers=key()
    )
    desc_only_row = row_for(client, desc_only.json()["data"]["id"])
    assert desc_only_row["name"] == "descriptiononly.example"
    assert desc_only_row["description"] == "Only Desc"
    assert flags(tmp_path, desc_only_row["id"]) == (0, 0)


def test_create_idempotency_replay_and_conflict_do_not_refetch(client, monkeypatch, tmp_path):
    calls: list[str] = []
    fake_metadata(
        monkeypatch,
        {"https://replay.example/": {"name": "Replay Name", "description": "Replay Desc"}},
        calls,
    )
    headers = key()
    payload = {"url": "https://replay.example"}
    first = client.post("websites", json=payload, headers=headers)
    assert first.status_code == 201
    site_id = first.json()["data"]["id"]
    assert calls == ["https://replay.example/"]
    # 相同幂等键相同内容：复用结果，不重复调用元数据获取。
    second = client.post("websites", json=payload, headers=headers)
    assert second.status_code == 201
    assert second.json()["data"]["id"] == site_id
    assert calls == ["https://replay.example/"]
    row = row_for(client, site_id)
    assert row["name"] == "Replay Name" and row["description"] == "Replay Desc"
    assert flags(tmp_path, site_id) == (0, 0)
    # 相同幂等键不同内容：409，且不触发新的元数据请求。
    conflict = client.post(
        "websites", json={"url": "https://replay.example", "name": "其他"}, headers=headers
    )
    assert conflict.status_code == 409
    assert calls == ["https://replay.example/"]
    # 不同幂等键重复网址：409，原有内容不变。
    before_duplicate = snapshot(client)
    duplicate = client.post("websites", json=payload, headers=key())
    assert duplicate.status_code == 409
    assert duplicate.json()["code"] == "WEBSITE_ALREADY_EXISTS"
    assert calls == ["https://replay.example/"]
    assert snapshot(client) == before_duplicate
    assert row_for(client, site_id) == row


def test_edit_does_not_fetch_metadata_and_refresh_updates_auto_fields(
    client, monkeypatch, tmp_path
):
    calls: list[str] = []
    fake_metadata(
        monkeypatch,
        {
            "https://edit.example/": {
                "name": "自动名称",
                "description": "自动描述",
                "icon": "data:image/png;base64,AAAA",
            }
        },
        calls,
    )
    created = client.post("websites", json={"url": "https://edit.example"}, headers=key())
    assert created.status_code == 201
    site_id = created.json()["data"]["id"]
    assert len(calls) == 1
    row = row_for(client, site_id)
    # 编辑仅改描述：不抓取元数据。名称未变保留自动标记，描述因被改而标记手动。
    edited = client.put(
        f"websites/{site_id}",
        json={
            "url": row["url"],
            "name": row["name"],
            "description": "成员修改描述",
            "owner": "甲",
            "contact": "",
            "category_id": row["category_id"],
            "version": row["version"],
        },
        headers=key(),
    )
    assert edited.status_code == 200
    assert len(calls) == 1
    after_edit = row_for(client, site_id)
    assert after_edit["description"] == "成员修改描述"
    assert flags(tmp_path, site_id) == (0, 1)
    # 手动描述在刷新后保留，自动名称仍可更新。
    assert client.post(f"websites/{site_id}/refresh", json={"version": 2}, headers=key()).status_code == 200
    assert len(calls) == 2
    refreshed = row_for(client, site_id)
    assert refreshed["name"] == "自动名称"
    assert refreshed["description"] == "成员修改描述"
    assert flags(tmp_path, site_id) == (0, 1)
    # 只改名称：不抓取元数据，名称转为手动、描述保持自动。
    changed_name = client.put(
        f"websites/{site_id}",
        json={
            "url": refreshed["url"],
            "name": "成员改名",
            "description": refreshed["description"],
            "owner": refreshed["owner"],
            "contact": refreshed["contact"],
            "category_id": refreshed["category_id"],
            "version": refreshed["version"],
        },
        headers=key(),
    )
    assert changed_name.status_code == 200
    assert len(calls) == 2
    assert flags(tmp_path, site_id) == (1, 1)


def test_background_import_uses_server_auto_fill(client, monkeypatch, tmp_path):
    from app.services import task_worker

    real = task_worker.process_one

    async def noop(*args, **kwargs) -> bool:
        return False

    monkeypatch.setattr(task_worker, "process_one", noop)
    calls: list[str] = []
    fake_metadata(
        monkeypatch,
        {
            "https://wiki.example/": {
                "name": "Wiki Home",
                "description": "Wiki Desc",
                "icon": "data:image/png;base64,AAAA",
            },
            "https://manual-bg.example/": {"name": "服务端名称", "description": "服务端描述"},
        },
        calls,
    )
    response = client.post(
        "tasks/import",
        json={
            "items": [
                {"url": "https://wiki.example"},
                {"url": "https://manual-bg.example", "name": "成员手填", "description": ""},
            ]
        },
        headers=key(),
    )
    assert response.status_code == 202
    task_id = response.json()["data"]["task_id"]
    # 受理阶段不抓取；执行阶段由服务端统一 auto_fill。
    assert calls == []
    processed = 0
    for _ in range(5):
        if not client.portal.call(real):
            break
        processed += 1
    assert processed == 2
    detail = client.get(f"tasks/{task_id}").json()["data"]
    assert detail["status"] == "succeeded" and detail["succeeded"] == 2
    rows = {row["url"]: row for row in snapshot(client)["items"]}
    wiki = rows["https://wiki.example/"]
    assert wiki["name"] == "Wiki Home" and wiki["description"] == "Wiki Desc"
    assert flags(tmp_path, wiki["id"]) == (0, 0)
    assert wiki["icon"] == "data:image/png;base64,AAAA"
    manual = rows["https://manual-bg.example/"]
    assert manual["name"] == "成员手填"
    assert manual["description"] == "服务端描述"
    assert flags(tmp_path, manual["id"]) == (1, 0)
    assert len(calls) == 2


def test_create_precheck_skips_metadata_for_conflicts_and_impossible_categories(
    client, monkeypatch, tmp_path
):
    calls: list[str] = []
    fake_metadata(
        monkeypatch,
        {
            "https://base.example/": {"name": "Base Name", "description": "Base Desc"},
            "https://fresh.example/": {
                "name": "Fresh Name",
                "description": "Fresh Desc",
                "icon": "data:image/png;base64,AAAA",
            },
        },
        calls,
    )
    created = client.post("websites", json={"url": "https://base.example"}, headers=key())
    assert created.status_code == 201
    site_id = created.json()["data"]["id"]
    assert calls == ["https://base.example/"]

    # 不同幂等键提交重复网址（含等价写法）：预检拒绝，不新增抓取且目录完全不变。
    before = snapshot(client)
    for raw in ("https://base.example", "HTTPS://BASE.EXAMPLE:443/"):
        duplicate = client.post("websites", json={"url": raw}, headers=key())
        assert duplicate.status_code == 409
        assert duplicate.json()["code"] == "WEBSITE_ALREADY_EXISTS"
        assert calls == ["https://base.example/"]
        assert snapshot(client) == before

    # 失效分类先于网址判定；即使网址已收录也不再发起元数据获取。
    missing_category = str(uuid4())
    bad_category = client.post(
        "websites",
        json={"url": "https://never-fetched.example", "category_id": missing_category},
        headers=key(),
    )
    assert bad_category.status_code == 409
    assert bad_category.json()["code"] == "CATEGORY_MISSING"
    priority = client.post(
        "websites",
        json={"url": "https://base.example", "category_id": missing_category},
        headers=key(),
    )
    assert priority.status_code == 409
    assert priority.json()["code"] == "CATEGORY_MISSING"
    assert calls == ["https://base.example/"]
    assert snapshot(client) == before

    # 回收站中的网址：预检拒绝且不抓取，不改变回收站条目或目录版本。
    removed = client.delete(f"websites/{site_id}?version=1", headers=key())
    assert removed.status_code == 200
    in_trash = snapshot(client)
    rejected = client.post("websites", json={"url": "https://base.example"}, headers=key())
    assert rejected.status_code == 409
    assert rejected.json()["code"] == "WEBSITE_IN_RECYCLE_BIN"
    assert calls == ["https://base.example/"]
    assert snapshot(client) == in_trash

    # 预检只拦截必然失败的提交，合法新网址仍正常抓取一次并创建。
    fresh = client.post("websites", json={"url": "https://fresh.example"}, headers=key())
    assert fresh.status_code == 201
    assert calls == ["https://base.example/", "https://fresh.example/"]
    fresh_row = row_for(client, fresh.json()["data"]["id"])
    assert fresh_row["name"] == "Fresh Name" and fresh_row["description"] == "Fresh Desc"
    assert fresh_row["icon"] == "data:image/png;base64,AAAA"

    # 模拟地址摘要冲突：预检与事务内复用同一分支，不触发抓取。
    collision_url = "https://collision.example/"
    collision_key = hashlib.sha256(collision_url.encode()).hexdigest()
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute(
            "UPDATE websites SET url_key=? WHERE id=?",
            (collision_key, fresh_row["id"]),
        )
    before_collision = snapshot(client)
    collision = client.post(
        "websites", json={"url": collision_url}, headers=key()
    )
    assert collision.status_code == 409
    assert collision.json()["code"] == "HASH_COLLISION"
    assert calls == ["https://base.example/", "https://fresh.example/"]
    assert snapshot(client) == before_collision


def test_create_rechecks_conflicts_if_state_changes_between_precheck_and_persist(
    client, monkeypatch, tmp_path
):
    calls: list[str] = []
    existing_category = client.post("categories", json={"name": "并发分类"}, headers=key())
    assert existing_category.status_code == 201
    category_id = existing_category.json()["data"]["id"]
    existing = client.post(
        "websites",
        json={"url": "https://existing.example", "category_id": category_id},
        headers=key(),
    )
    assert existing.status_code == 201
    existing_id = existing.json()["data"]["id"]
    calls.clear()

    async def racing_fetch(url: str) -> dict[str, str]:
        calls.append(url)
        with sqlite3.connect(tmp_path / "test.db") as db:
            if url == "https://category-race.example/":
                # 预检通过后分类被其他成员删除，最终事务必须回滚。
                db.execute("DELETE FROM categories WHERE id=?", (category_id,))
            elif url == "https://url-race.example/":
                # 预检通过后目标网址被并发写入，最终事务必须拒绝重复。
                db.execute(
                    "UPDATE websites SET url=?, url_key=?, version=version+1 WHERE id=?",
                    (
                        url,
                        hashlib.sha256(url.encode()).hexdigest(),
                        existing_id,
                    ),
                )
        return {"name": "竞态名称", "description": "竞态描述"}

    monkeypatch.setattr("app.services.metadata.fetch_metadata", racing_fetch)
    version_before = snapshot(client)["version"]
    ids_before = {row["id"] for row in snapshot(client)["items"]}

    category_race = client.post(
        "websites",
        json={"url": "https://category-race.example", "category_id": category_id},
        headers=key(),
    )
    assert category_race.status_code == 409
    assert category_race.json()["code"] == "CATEGORY_MISSING"
    assert calls == ["https://category-race.example/"]
    assert snapshot(client)["version"] == version_before
    assert {row["id"] for row in snapshot(client)["items"]} == ids_before

    # 重新建立分类后验证网址并发写入的窄窗口。
    replacement = client.post("categories", json={"name": "并发分类2"}, headers=key())
    assert replacement.status_code == 201
    replacement_id = replacement.json()["data"]["id"]
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute(
            "UPDATE websites SET category_id=? WHERE id=?",
            (replacement_id, existing_id),
        )
    version_before_url_race = snapshot(client)["version"]
    url_race = client.post(
        "websites",
        json={"url": "https://url-race.example", "category_id": replacement_id},
        headers=key(),
    )
    assert url_race.status_code == 409
    assert url_race.json()["code"] == "WEBSITE_ALREADY_EXISTS"
    assert calls == ["https://category-race.example/", "https://url-race.example/"]
    assert snapshot(client)["version"] == version_before_url_race
    matching = [
        row for row in snapshot(client)["items"] if row["url"] == "https://url-race.example/"
    ]
    assert len(matching) == 1 and matching[0]["id"] == existing_id


def test_background_import_precheck_skips_metadata_for_conflicting_items(
    client, monkeypatch, tmp_path
):
    from app.services import task_worker

    real = task_worker.process_one

    async def noop(*args, **kwargs) -> bool:
        return False

    monkeypatch.setattr(task_worker, "process_one", noop)
    calls: list[str] = []
    fake_metadata(
        monkeypatch,
        {
            "https://fresh-import.example/": {
                "name": "导入新站",
                "description": "导入描述",
                "icon": "data:image/png;base64,AAAA",
            }
        },
        calls,
    )
    existing = client.post("websites", json={"url": "https://existing.example"}, headers=key())
    assert existing.status_code == 201
    trashed = client.post("websites", json={"url": "https://trashed.example"}, headers=key())
    assert trashed.status_code == 201
    trashed_id = trashed.json()["data"]["id"]
    assert (
        client.delete(f"websites/{trashed_id}?version=1", headers=key()).status_code == 200
    )
    calls.clear()
    before_accept = snapshot(client)

    response = client.post(
        "tasks/import",
        json={
            "items": [
                {"url": "https://fresh-import.example"},
                {"url": "https://existing.example"},
                {"url": "https://trashed.example"},
                {"url": "https://invalid-category.example", "category_id": str(uuid4())},
            ]
        },
        headers=key(),
    )
    assert response.status_code == 202
    task_id = response.json()["data"]["task_id"]
    assert calls == []
    assert snapshot(client) == before_accept

    processed = 0
    for _ in range(8):
        if not client.portal.call(real):
            break
        processed += 1
    assert processed == 4
    detail = client.get(f"tasks/{task_id}").json()["data"]
    assert detail["status"] == "partial"
    assert (detail["total"], detail["succeeded"], detail["failed"]) == (4, 1, 3)
    assert [item["status"] for item in detail["items"]] == [
        "succeeded",
        "failed",
        "failed",
        "failed",
    ]
    assert [item["message"] for item in detail["items"]] == [
        "导入成功",
        "网站已收录",
        "网站在回收站中，请先恢复",
        "分类已失效",
    ]
    assert calls == ["https://fresh-import.example/"]
    rows = {row["url"]: row for row in snapshot(client)["items"]}
    fresh = rows["https://fresh-import.example/"]
    assert fresh["name"] == "导入新站" and fresh["description"] == "导入描述"
    assert fresh["icon"] == "data:image/png;base64,AAAA"
    assert flags(tmp_path, fresh["id"]) == (0, 0)
    recycled_row = rows["https://trashed.example/"]
    assert recycled_row["id"] == trashed_id and recycled_row["deleted_at"] is not None
    assert "https://invalid-category.example/" not in rows

    # 仅重试失败项时仍由预检拒绝重复、回收站与失效分类，不新增元数据请求。
    retry_key = key()
    retried = client.post(
        f"tasks/{task_id}/commands",
        json={"action": "retry", "version": detail["version"]},
        headers=retry_key,
    )
    assert retried.status_code == 202
    retry_id = retried.json()["data"]["task_id"]
    retried_count = 0
    for _ in range(8):
        if not client.portal.call(real):
            break
        retried_count += 1
    assert retried_count == 3
    retry_detail = client.get(f"tasks/{retry_id}").json()["data"]
    assert retry_detail["status"] == "failed" and retry_detail["failed"] == 3
    assert calls == ["https://fresh-import.example/"]
