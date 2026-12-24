"""R21 站点标识与 R04 离线分类规则：校验、保留、冲突、备份恢复与分类删除联动。"""

import base64
import json
import sqlite3
from uuid import uuid4

import pytest


def headers(key: str | None = None) -> dict[str, str]:
    return {"Idempotency-Key": key or str(uuid4())}


def brand(side: int, *, transparent: bool = False, alpha: int = 255) -> str:
    pixels = bytearray(side * side * 4)
    for i in range(0, len(pixels), 4):
        pixels[i], pixels[i + 1], pixels[i + 2] = 20, 80, 160
        pixels[i + 3] = 0 if transparent else ((i // 4) % 253 + 1 if alpha == 255 else alpha)
    if transparent:
        pixels[3] = alpha
    return base64.b64encode(bytes(pixels)).decode()


def snapshot(client) -> dict:
    response = client.get("settings")
    assert response.status_code == 200
    return response.json()["data"]


def update(client, current: dict, changes: dict, *, key: str | None = None, **extra: object):
    return client.put(
        "settings",
        json={"version": current["version"], "settings": {**current["settings"], **changes}, **extra},
        headers=headers(key),
    )


def rule(
    category: str,
    *,
    name: str = "研发平台",
    enabled: bool = True,
    match: str = "all",
    conditions: list[dict] | None = None,
) -> dict:
    return {
        "name": name,
        "enabled": enabled,
        "category_id": category,
        "match": match,
        "conditions": conditions or [{"field": "name", "mode": "keyword", "text": "GitLab"}],
    }


def test_brand_logo_favicon_strict_validation_omitted_preserve_and_reset(client) -> None:
    """R21 空或精确 96/48 RGBA 像素；非法像素/编码/超限拒绝；旧客户端省略保留；可重置默认。"""
    initial = snapshot(client)
    assert initial["settings"]["logo"] == "" and initial["settings"]["favicon"] == ""
    assert initial["defaults"]["logo"] == "" and initial["defaults"]["favicon"] == ""
    assert initial["defaults"]["classification_rules"] == []
    logo, favicon = brand(96), brand(48)
    # 协议层不接受 data:image URL 或任意 PNG 字节，只接受 RGBA 像素标准 base64 块。
    for field, value in (
        ("logo", logo), ("favicon", favicon),
        ("logo", ""), ("favicon", ""),
        ("logo", logo), ("favicon", favicon),
    ):
        before = snapshot(client)
        changed = update(client, before, {field: value})
        assert changed.status_code == 200, changed.text
        after = snapshot(client)
        assert after["settings"][field] == value
        assert after["version"] == before["version"] + 1
    # 解码验证保留透明像素：全透明/透明且非零透明通道混合规则的边界。
    assert base64.b64decode(snapshot(client)["settings"]["logo"], validate=True)[3::4] != b"\x00" * (96 * 96)
    current = snapshot(client)
    invalid_values = {
        "logo": [
            logo[:-1], logo + "=", logo.replace("A", "!"), "data:image/png;base64," + logo,
            base64.b64encode(b"\x00" * (96 * 96 * 4)).decode(),  # 全透明
            base64.b64encode(b"\x00" * (96 * 96 * 3)).decode(),  # RGB 非 RGBA 长度
            brand(48),  # 尺寸错配
            "!" * 49148 + "AAAA",  # 正确长度但非合法 base64 字符
            logo + "AAAA",
        ],
        "favicon": [
            favicon[:-1], "data:image/svg+xml;base64," + favicon,
            base64.b64encode(b"\x00" * (48 * 48 * 4)).decode(),
            base64.b64encode(b"\xff" * (48 * 48 * 3)).decode(),
            brand(96),
            "!" * 12284 + "AAAA",
            favicon + "AAAA",
        ],
    }
    for field, values in invalid_values.items():
        for index, bad in enumerate(values):
            response = update(client, current, {field: bad})
            assert response.status_code == 422, (field, index, len(bad), bad[:8], bad[100:112], response.text)
            assert snapshot(client)["version"] == current["version"]
            assert snapshot(client)["settings"][field] == current["settings"][field]
    # 额外字段、缺失逻辑要求（SettingsUpdate 不接受非白名单字段）拒绝。
    too_big = update(client, current, {"unexpected": "x"})
    assert too_big.status_code == 422
    # 同键重放成功不推进版本；同键异内容冲突；旧版本冲突。
    new_logo = brand(96, alpha=64)
    key = str(uuid4())
    first = update(client, current, {"logo": new_logo, "popular_limit": 8}, key=key)
    assert first.status_code == 200, first.text
    after_first = snapshot(client)
    assert after_first["settings"]["logo"] == new_logo
    replay = update(client, current, {"logo": new_logo, "popular_limit": 8}, key=key)
    assert replay.status_code == 200 and replay.json()["data"]["version"] == current["version"] + 1
    assert snapshot(client)["version"] == current["version"] + 1
    conflict = update(client, current, {"logo": new_logo, "popular_limit": 7}, key=key)
    assert conflict.status_code == 409 and conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"
    stale = update(client, current, {"favicon": favicon})
    assert stale.status_code == 409 and stale.json()["code"] == "VERSION_CONFLICT"
    # 旧客户端省略 logo/favicon/classification_rules：保留服务器现值（用原始 JSON，不含可选键）。
    old_payload = {
        "version": snapshot(client)["version"],
        "settings": {
            "name": "旧客户端名", "english_name": "OldClient", "description": "旧",
            "footer": "", "popular_limit": 9, "visit_interval": 30,
            "inactive_days": 90, "retention_days": 7,
        },
    }
    old = client.put("settings", json=old_payload, headers=headers())
    assert old.status_code == 200, old.text
    merged = snapshot(client)["settings"]
    assert merged["name"] == "旧客户端名", merged["name"]
    assert len(merged["logo"]) == len(new_logo), (len(merged["logo"]), merged["logo"][:16], new_logo[:16])
    assert merged["logo"] == new_logo
    assert merged["favicon"] == favicon
    assert merged["classification_rules"] == []
    # 显式空字符串才恢复系统默认标识。
    reset_logo = update(client, snapshot(client), {"logo": ""})
    assert reset_logo.status_code == 200 and snapshot(client)["settings"]["logo"] == ""
    assert snapshot(client)["settings"]["favicon"] == favicon
    assert snapshot(client)["defaults"]["logo"] == ""


def test_classification_rules_validation_matching_server_contract_and_conflicts(client) -> None:
    """R04 规则字段/数量/正则/分类引用校验；并发版本、幂等和旧客户端省略保留。"""
    dev = client.post("categories", json={"name": "研发"}, headers=headers()).json()["data"]["id"]
    current = snapshot(client)
    valid = [rule(str(dev), conditions=[
        {"field": "url", "mode": "regex", "text": "^https://[a-z][a-z]\\.example\\.com/$"},
        {"field": "description", "mode": "keyword", "text": "代码托管"},
        {"field": "name", "mode": "keyword", "text": "GitLab"},
    ], match="any")]
    response = update(client, current, {"classification_rules": valid})
    assert response.status_code == 200, response.text
    current = snapshot(client)
    assert current["settings"]["classification_rules"] == valid
    # 旧客户端缺省保留规则。
    old_payload = {
        "version": current["version"],
        "settings": {k: v for k, v in current["settings"].items() if k != "classification_rules"},
    }
    omitted = client.put("settings", json=old_payload, headers=headers())
    assert omitted.status_code == 200, omitted.text
    assert snapshot(client)["settings"]["classification_rules"] == valid
    current = snapshot(client)
    # 允许的受限正则语法：固定字符串、锚点、点号和字符类（+不可用）。
    allowed = [rule(str(dev), conditions=[{"field": "url", "mode": "regex", "text": "^https://[a-z][a-z]\\.example\\.com/$"}])]
    assert update(client, current, {"classification_rules": allowed}).status_code == 200
    current = snapshot(client)
    assert current["settings"]["classification_rules"] == allowed
    assert update(client, current, {"classification_rules": []}).status_code == 200
    current = snapshot(client)
    # 非法字段/范围/未知键/缺失键/空条件/超 5 条件/超 80 字/非法正则/超 30 条。
    base = rule(str(dev))
    invalid_rules = [
        [base, {**base, "name": ""}],
        [{**base, "name": "x" * 61}],
        [{**base, "enabled": "true"}],
        [{**base, "match": "none"}],
        [{**base, "category_id": "not-a-uuid"}],
        [{**base, "conditions": []}],
        [{**base, "conditions": [{**base["conditions"][0], "text": "x" * 81}]}],
        [{**base, "conditions": [{**base["conditions"][0], "field": "port"}]}],
        [{**base, "conditions": [{**base["conditions"][0], "mode": "glob"}]}],
        [{**base, "conditions": [{**base["conditions"][0], "extra": "x"}]}],
        [{**base, "conditions": [{**base["conditions"][0], "text": ""}]}],
        [{**base, "conditions": [{**base["conditions"][0], "mode": "regex", "text": "a*"}]}],
        [{**base, "conditions": [{**base["conditions"][0], "mode": "regex", "text": "a+b"}]}],
        [{**base, "conditions": [{**base["conditions"][0], "mode": "regex", "text": "a?b"}]}],
        [{**base, "conditions": [{**base["conditions"][0], "mode": "regex", "text": "a{2}"}]}],
        [{**base, "conditions": [{**base["conditions"][0], "mode": "regex", "text": "a|b"}]}],
        [{**base, "conditions": [{**base["conditions"][0], "mode": "regex", "text": "a|b"}]}],
        [{**base, "conditions": [{**base["conditions"][0], "mode": "regex", "text": "(?:a)"}]}],
        [{**base, "conditions": [{**base["conditions"][0], "mode": "regex", "text": "\\1"}]}],
        [{**base, "conditions": [{**base["conditions"][0], "mode": "regex", "text": ".*"}]}],
        [{**base, "extra": 1}],
        [{**base, "conditions": [{**base["conditions"][0], "extra": "x"}]}],
        {**base},
    ]
    # 缺字段与类型错误。
    missing_enabled = dict(base)
    missing_enabled.pop("enabled")
    invalid_rules.append([missing_enabled])
    for index, bad in enumerate(invalid_rules):
        response = update(client, current, {"classification_rules": bad})
        assert response.status_code == 422, (index, bad, response.text)
    missing_category = update(client, current, {"classification_rules": [{**base, "category_id": str(uuid4())}]})
    assert missing_category.status_code == 409
    assert missing_category.json()["code"] == "CATEGORY_MISSING"
    assert snapshot(client)["settings"]["classification_rules"] == []
    too_many_conditions = [{**base["conditions"][0], "text": f"x{i}"} for i in range(6)]
    assert update(client, current, {"classification_rules": [{**base, "conditions": too_many_conditions}]}).status_code == 422
    too_many_rules = [rule(str(dev), name=f"规则{i}") for i in range(31)]
    assert update(client, current, {"classification_rules": too_many_rules}).status_code == 422
    # 30 条上限可保存（性能可接受），且 all/any/disabled 组合保持。
    thirty = [rule(str(dev), name=f"规则{i}", match="all" if i % 2 else "any", enabled=i != 0) for i in range(30)]
    ok = update(client, current, {"classification_rules": thirty})
    assert ok.status_code == 200, ok.text
    current = snapshot(client)
    assert len(current["settings"]["classification_rules"]) == 30
    # 同键同内容幂等；同键异内容 409；旧版本 409。
    key = str(uuid4())
    replay_change = update(client, current, {"footer": "规则联动"}, key=key)
    assert replay_change.status_code == 200
    after = snapshot(client)
    assert update(client, current, {"footer": "规则联动"}, key=key).status_code == 200
    assert update(client, current, {"footer": "别的"}, key=key).status_code == 409
    assert update(client, current, {"footer": "旧版本"}).status_code == 409
    assert len(snapshot(client)["settings"]["classification_rules"]) == 30
    assert after["settings"]["footer"] == "规则联动"


def test_classification_rule_delete_category_disables_and_full_restore_validates(client, tmp_path, monkeypatch) -> None:
    """删除目标分类后规则停用并转移未分类；全量备份恢复保留规则并拒绝失效目标。"""
    import io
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
    groups = client.get("catalog").json()["data"]["categories"]
    default = next(g["id"] for g in groups if g["builtin"])
    first = client.post("categories", json={"name": "研发"}, headers=headers()).json()["data"]["id"]
    second = client.post("categories", json={"name": "运维"}, headers=headers()).json()["data"]["id"]
    current = snapshot(client)
    rules = [
        rule(str(first), name="研发规则"),
        rule(str(second), name="运维规则", match="any", conditions=[
            {"field": "name", "mode": "regex", "text": "^Grafana"},
            {"field": "description", "mode": "keyword", "text": "监控"},
        ]),
    ]
    assert update(client, current, {"classification_rules": rules}).status_code == 200
    # 删除分类：受影响规则保留名称/条件但停用并改指向内置未分类；其它规则不变。
    catalog_version = client.get("catalog/state").json()["data"]["version"]
    deleted = client.delete(f"categories/{first}?version={catalog_version}", headers=headers())
    assert deleted.status_code == 200, deleted.text
    after_delete = snapshot(client)["settings"]["classification_rules"]
    assert after_delete[0]["name"] == "研发规则" and after_delete[0]["enabled"] is False
    assert after_delete[0]["category_id"] == default
    assert after_delete[1] == rules[1]
    # 备份包含规则；全量恢复恢复分类和规则。
    backup = client.post("tasks/backup", json={"scope": "full"}, headers=headers())
    assert backup.status_code == 202
    assert client.portal.call(real, client.app.state.storage, client.app.state.backup_root) is True
    backup_id = backup.json()["data"]["task_id"]
    assert client.get(f"tasks/{backup_id}").json()["data"]["status"] == "succeeded"
    package = next((tmp_path / "backups").glob("*.zip")).read_bytes()
    with ZipFile(io.BytesIO(package)) as archive:
        settings_rows = [json.loads(line) for line in archive.read("shared_settings.jsonl").splitlines()]
        site_payload = json.loads(next(row for row in settings_rows if row["key"] == "site")["payload"])
        assert site_payload["classification_rules"] == after_delete
    preview = client.get(f"backups/{backup_id}/preview?mode=full").json()["data"]
    restored = client.post(
        "tasks/restore-full",
        json={
            "source": backup_id, "mode": "full", "confirm_overwrite": True,
            "token": preview["token"], "state": preview["state"], "confirmed": True,
        },
        headers=headers(),
    )
    assert restored.status_code == 202, restored.text
    for _ in range(6):
        if client.portal.call(real, client.app.state.storage, client.app.state.backup_root) is False:
            break
    assert client.get(f"tasks/{restored.json()['data']['task_id']}").json()["data"]["status"] == "succeeded"
    assert snapshot(client)["settings"]["classification_rules"] == after_delete
    # 备份恢复校验：规则指向不存在的分类时拒绝（full_restore.validate_tables）。
    from app.services.full_restore import validate_tables
    from app.services.restore_preview import _read

    path = next((tmp_path / "backups").glob("*.zip"))
    data = _read(path)
    # 构造含失效规则目标的表集合：只调用校验器确保 ValueError。
    categories = []
    for category_id, name in ((default, "未分类"),):
        categories.append({
            "id": category_id, "name": name, "builtin": 1, "position": 1,
        })
    tables = {
        "categories": categories, "websites": [], "hourly_visits": [], "archived_visits": [],
        "expired_sites": [], "stored_files": [],
        "shared_settings": [{
            "key": "site", "version": 1,
            "payload": json.dumps({
                **snapshot(client)["settings"],
                "classification_rules": [rule(str(uuid4()), name="失效目标")],
            }),
        }],
    }
    with pytest.raises(ValueError, match="分类规则目标不存在"):
        validate_tables(tables)
    assert data is not None
    # 旧客户端 PUT 时显式空 classification_rules 会清空（属于显式修改），省略则保留。
    now = snapshot(client)
    assert update(client, now, {"classification_rules": []}).status_code == 200
    assert snapshot(client)["settings"]["classification_rules"] == []


def test_0005_upgrade_and_legacy_payload_reads_new_settings_defaults(tmp_path, monkeypatch) -> None:
    """已有旧 shared_settings='{}' 在升级后读取时自动得到 logo/favicon/规则默认，不写迁移回填。"""
    from alembic import command as alembic_command
    from alembic.config import Config
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.schemas.settings import SiteSettings

    assert SiteSettings.model_validate_json("{}").logo == ""
    assert SiteSettings.model_validate_json("{}").favicon == ""
    assert SiteSettings.model_validate_json("{}").classification_rules == []
    db_path = tmp_path / "legacy-settings.db"
    url = "sqlite+aiosqlite:///" + db_path.as_posix()
    monkeypatch.setenv("ANYDOOR_DATABASE_URL", url)
    from app.core import database

    engine = create_async_engine(url)
    event.listen(engine.sync_engine, "connect", database.enable_foreign_keys)
    monkeypatch.setattr(database, "engine", engine)
    config = Config("alembic.ini")
    alembic_command.upgrade(config, "head")
    with sqlite3.connect(db_path) as db:
        db.execute("UPDATE shared_settings SET payload='{}' WHERE key='site'")
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.repositories.settings import site_settings

    async def read() -> tuple[int, SiteSettings]:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as db:
            return await site_settings(db)

    version, value = asyncio.run(read())
    assert version == 1 and value.logo == "" and value.classification_rules == []
    asyncio.run(engine.dispose())
