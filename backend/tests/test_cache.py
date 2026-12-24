import asyncio

from app.services import cache


def test_cache_expires_at_deadline(monkeypatch):
    """榜单到期不应提前淘汰分类；达到分类期限后也要重新加载。"""
    clock = 0
    monkeypatch.setattr(cache, "monotonic", lambda: clock)
    store = cache.BusinessCache()
    calls = 0

    async def load():
        nonlocal calls
        calls += 1
        return [{"value": calls}]

    async def check():
        nonlocal clock
        groups = await store.read("categories", (1,), load)
        ranking = await store.read("today", (1,), load)
        clock = cache.POPULAR_SECONDS - 1
        assert await store.read("today", (1,), load) == ranking
        clock += 1
        assert store.status()["entries"] == 1
        assert await store.read("today", (1,), load) != ranking
        assert await store.read("categories", (1,), load) == groups
        clock = cache.CATEGORY_SECONDS
        assert store.status() == {"entries": 0, "bytes": 0}
        assert await store.read("categories", (1,), load) != groups

    asyncio.run(check())


def test_clear_blocks_inflight_refill():
    """清理前开始的旧读取可以返回，但不能覆盖清理后新缓存。"""

    async def check():
        store = cache.BusinessCache()
        started, resume = asyncio.Event(), asyncio.Event()

        async def old():
            started.set()
            await resume.wait()
            return [{"value": "old"}]

        async def new():
            return [{"value": "new"}]

        task = asyncio.create_task(store.read("7d", (1,), old))
        await started.wait()
        store.clear()
        fresh = await store.read("7d", (1,), new)
        resume.set()
        assert await task != fresh
        assert await store.read("7d", (1,), old) == fresh

    asyncio.run(check())


def test_overview_and_settings_cache_hit_expiry_invalidation_clear_and_generic_serialization(
    client, tmp_path, monkeypatch
) -> None:
    """R28 新槽位：统计概览 300 秒、全局设置 1800 秒；版本/访问/跨日失效、幂等不推进版本、清除归零。"""
    from uuid import uuid4

    from app.services import cache

    clock = 1000.0
    monkeypatch.setattr(cache, "monotonic", lambda: clock)
    client.delete("cache")
    assert client.get("cache").json()["data"] == {"entries": 0, "bytes": 0}
    # 先确认初始设置版本为 1 并读取一次（写入 settings 槽）。
    initial = client.get("settings").json()["data"]
    assert initial["version"] == 1 and initial["settings"]["name"]
    status = client.get("cache").json()["data"]
    assert status["entries"] == 1 and status["bytes"] > 0
    # 签名不变时复用：通过缓存对象直接重新读取并计数，不触发 site_settings 解析。
    from app.core.database import sessions
    from app.services.cache import BusinessCache, cached_settings

    class CountingCache(BusinessCache):
        def __init__(self):
            super().__init__()
            self.misses = 0
            self.hits = 0

        async def read(self, slot, signature, load):
            before = self._entries.get(slot)
            if before and before.signature == signature and before.deadline > cache.monotonic():
                self.hits += 1
            else:
                self.misses += 1
            return await super().read(slot, signature, load)

    async def check_settings_cache() -> tuple[CountingCache, int]:
        counting = CountingCache()
        async with sessions() as db:
            version, value = await cached_settings(db, counting)
            assert value.model_dump() == initial["settings"]
            await cached_settings(db, counting)
            return counting, version

    counting, version = client.portal.call(check_settings_cache)
    assert version == 1 and counting.misses == 1 and counting.hits == 1
    # 写入 settings 前清空，验证命中缓存后 PUT 推进 version 并使下一次 GET 返回新值。
    saved = client.put(
        "settings",
        json={
            "version": 1,
            "settings": {**initial["settings"], "footer": "缓存失效测试页脚"},
        },
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert saved.status_code == 200, saved.text
    refreshed = client.get("settings").json()["data"]
    assert refreshed["version"] == 2 and refreshed["settings"]["footer"] == "缓存失效测试页脚"
    assert client.get("settings").json()["data"]["version"] == 2
    # 同键同内容重放不推进设置版本，也不影响缓存内容。
    key = str(uuid4())
    first = client.put(
        "settings",
        json={"version": 2, "settings": {**refreshed["settings"], "footer": "重放校验"}},
        headers={"Idempotency-Key": key},
    )
    assert first.status_code == 200 and first.json()["data"]["version"] == 3
    replay = client.put(
        "settings",
        json={"version": 2, "settings": {**refreshed["settings"], "footer": "重放校验"}},
        headers={"Idempotency-Key": key},
    )
    assert replay.status_code == 200 and replay.json()["data"]["version"] == 3
    assert client.get("settings").json()["data"]["version"] == 3
    # 旧版本冲突不改变缓存/版本。
    stale = client.put(
        "settings",
        json={"version": 1, "settings": {**refreshed["settings"], "footer": "旧版本"}},
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert stale.status_code == 409
    assert client.get("settings").json()["data"]["version"] == 3
    # 开启新缓存：统计概览与设置双槽并存，清除后归零并按需重建。
    client.delete("cache")
    overview = client.get("statistics/overview").json()["data"]
    assert overview["day"] and overview["total"] == 0
    settings_after = client.get("settings").json()["data"]
    assert settings_after["version"] == 3
    both = client.get("cache").json()["data"]
    assert both["entries"] == 2 and both["bytes"] > 0
    # 访问计数改变签名，第二次概览必须刷新今日/近 30 天而不复用旧数据。
    site_id = client.post(
        "websites",
        json={"url": "https://cache-overview.example.com", "name": "缓存概览站点"},
        headers={"Idempotency-Key": str(uuid4())},
    ).json()["data"]["id"]
    assert client.get("statistics/overview").json()["data"]["total"] == 0
    created = client.post(
        f"websites/{site_id}/visit", headers={"Idempotency-Key": str(uuid4())}
    )
    assert created.status_code == 200, created.text
    after_visit = client.get("statistics/overview").json()["data"]
    assert after_visit["today"] == 1 and after_visit["total"] == 1
    assert client.get("statistics/overview").json()["data"]["today"] == 1
    # 将网站软删除（移入回收站）使目录版本变化；全站累计访问仍含回收站与归档，符合 R18 口径。
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    current = next(row for row in rows if row["id"] == site_id)
    assert client.delete(
        f"websites/{site_id}?version={current['version']}",
        headers={"Idempotency-Key": str(uuid4())},
    ).status_code == 200
    # 再次访问已移入回收站的网站被 409 拒绝，全站累计保持，概览签名仍随目录版本更新而重载。
    trashed_visit = client.post(
        f"websites/{site_id}/visit", headers={"Idempotency-Key": str(uuid4())}
    )
    assert trashed_visit.status_code == 409
    after_trash = client.get("statistics/overview").json()["data"]
    assert after_trash["total"] == 1 and after_trash["today"] == 1
    # TTL：概览 300 秒、设置 1800 秒、分类 1800 秒、热门 60 秒。
    assert cache.OVERVIEW_SECONDS == 300
    assert cache.SETTINGS_SECONDS == 1800
    assert cache.CATEGORY_SECONDS == 1800
    assert cache.POPULAR_SECONDS == 60
    assert set(cache._TTL_SECONDS) == {"categories", "settings", "overview", "today", "7d", "30d", "all"}
    # 直接验证签名与到期边界及 BaseModel JSON 字节序列化（不依赖网络/时钟）。
    import asyncio

    async def ttl_check() -> None:
        nonlocal clock
        store = cache.BusinessCache()
        calls = 0

        async def load():
            nonlocal calls
            calls += 1
            return {"calls": calls}

        await store.read("overview", (1, 2, "2026-12-22"), load)
        clock += cache.OVERVIEW_SECONDS - 1
        assert await store.read("overview", (1, 2, "2026-12-22"), load) == {"calls": 1}
        clock += 1
        assert await store.read("overview", (1, 2, "2026-12-22"), load) == {"calls": 2}
        # 签名变化（目录版本/访问总数/跨日任一变化）立即失效。
        clock += 1
        assert await store.read("overview", (1, 3, "2026-12-22"), load) == {"calls": 3}
        assert await store.read("overview", (1, 3, "2026-12-23"), load) == {"calls": 4}
        assert store.status()["entries"] == 1 and store.status()["bytes"] > 0
        store.clear()
        clock += 100000.0
        # settings 槽 TTL 1800，并在 1799 秒内保持命中；BaseModel 参与字节估算。
        model_loads = 0

        async def load_model():
            nonlocal model_loads
            model_loads += 1
            return _model_settings()

        first_model = await store.read("settings", (3,), load_model)
        await store.read("overview", (1, 4, "2026-12-23"), load)
        clock += cache.OVERVIEW_SECONDS - 1
        assert await store.read("settings", (3,), load_model) is first_model
        assert model_loads == 1
        assert store.status()["entries"] == 2 and store.status()["bytes"] > 0
        clock += cache.OVERVIEW_SECONDS
        await store.read("overview", (1, 4, "2026-12-23"), load)
        clock += cache.POPULAR_SECONDS
        await store.read("today", (1, 4, "2026-12-23"), load)
        assert store.status()["entries"] == 3
        # settings 仍命中，只有榜单槽在 60 秒后过期重载。
        clock += cache.POPULAR_SECONDS
        assert store.status()["entries"] == 2
        # 再推进到 settings 的 1800 秒截止点，设置槽才过期。
        clock += cache.SETTINGS_SECONDS - cache.OVERVIEW_SECONDS - cache.POPULAR_SECONDS
        second_model = await store.read("settings", (3,), load_model)
        assert second_model is not first_model and model_loads == 2
        store.clear()
        assert store.status() == {"entries": 0, "bytes": 0}

    def _model_settings():
        from app.schemas.settings import SiteSettings

        return SiteSettings()

    asyncio.run(ttl_check())
    # 业务接口清除后归零且重建：统计概览/设置/分类/热门任意组合都会计入 entries。
    clear = client.delete("cache")
    assert clear.status_code == 200 and clear.json()["data"] == {"entries": 0, "bytes": 0}
    client.get("statistics/overview")
    assert client.get("cache").json()["data"]["entries"] == 1
    client.get("settings")
    assert client.get("cache").json()["data"]["entries"] == 2
    client.get("catalog")
    assert client.get("cache").json()["data"]["entries"] == 3
    client.get("websites/popular?period=7d")
    assert client.get("cache").json()["data"]["entries"] == 4
    assert client.delete("cache").json()["data"]["entries"] == 0
    assert client.delete("cache").json()["data"]["entries"] == 0
    # 绕过写服务直接更新隔离库中的设置行与版本，模拟全量恢复替换 shared_settings：
    # 下一次 GET /settings 按独立版本签名重新加载，不返回缓存中的旧值。
    assert client.get("settings").json()["data"]["version"] == 3
    stale_payload = client.get("settings").json()["data"]["settings"]
    restored_settings = {**stale_payload, "footer": "全量恢复后的新页脚"}
    from app.schemas.settings import SiteSettings

    payload = SiteSettings.model_validate(restored_settings).model_dump_json()
    with __import__("sqlite3").connect(tmp_path / "test.db") as db:
        db.execute(
            "UPDATE shared_settings SET version=9, payload=? WHERE key='site'",
            (payload,),
        )
        db.commit()
    restored = client.get("settings").json()["data"]
    assert restored["version"] == 9 and restored["settings"]["footer"] == "全量恢复后的新页脚"
    # 绕过写服务后，GET /settings 仍按数据库最新版本签名重载并刷新缓存槽。
    assert client.get("cache").json()["data"]["entries"] == 1
    assert client.get("settings").json()["data"]["version"] == 9
    assert client.get("cache").json()["data"]["entries"] == 1
    # 再读一次概览，settings + overview 双槽并存且 bytes 包含模型对象。
    assert client.get("statistics/overview").json()["data"]["day"]
    assert client.get("cache").json()["data"]["entries"] == 2
