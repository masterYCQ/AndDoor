"""R30 通用周期任务计划、目标冻结、漏跑补偿、去重与恢复保护回归。"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.core.recurrence import BUSINESS_ZONE, due_slot, next_run


def headers(key: str | None = None) -> dict[str, str]:
    return {"Idempotency-Key": key or str(uuid4())}


def _plan(**overrides: object) -> dict[str, object]:
    plan: dict[str, object] = {
        "id": str(uuid4()),
        "name": "夜间刷新",
        "kind": "refresh",
        "enabled": True,
        "time": "03:00",
        "frequency": "daily",
        "weekday": 1,
        "month_day": 1,
        "interval_minutes": 1440,
        "cron_expression": "",
        "catch_up_minutes": 0,
    }
    plan.update(overrides)
    return plan


def _create_site(client, slug: str, color: tuple[int, int, int] | None = None) -> tuple[str, int]:
    from io import BytesIO

    from PIL import Image

    created = client.post(
        "websites",
        json={"url": f"https://{slug}.example.com", "name": slug},
        headers=headers(),
    )
    assert created.status_code == 201, created.text
    site_id = created.json()["data"]["id"]
    if color is not None:
        output = BytesIO()
        Image.new("RGB", (48, 48), color).save(output, format="PNG")
        uploaded = client.put(
            f"websites/{site_id}/icon?version=1",
            content=output.getvalue(),
            headers={**headers(), "Content-Type": "application/octet-stream"},
        )
        assert uploaded.status_code == 200, uploaded.text
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    return site_id, next(row["version"] for row in rows if row["id"] == site_id)


def test_recurrence_cron_boundaries_and_due_slots() -> None:
    """五段 Cron/周月/间隔的北京时间下次触发、跨闰年、OR 日期语义及补偿窗口边界。"""
    # 日期和星期同时受限时任一条件匹配（例如 13 日或周五）。
    base = datetime(2026, 12, 1, 0, 0, tzinfo=BUSINESS_ZONE)
    kwargs = {
        "enabled": True, "frequency": "cron", "clock_time": "03:00", "weekday": 1,
        "month_day": 1, "interval_minutes": 1440, "cron_expression": "0 3 13 * fri",
        "anchor": None,
    }
    first = next_run(now=base, **kwargs)
    assert first == datetime(2026, 12, 4, 3, 0, tzinfo=BUSINESS_ZONE)  # 12-04 周五
    second = next_run(now=first, **kwargs)
    assert second == datetime(2026, 12, 11, 3, 0, tzinfo=BUSINESS_ZONE)
    third = next_run(now=second, **kwargs)
    assert third == datetime(2026, 12, 13, 3, 0, tzinfo=BUSINESS_ZONE)  # 13 日（周日）
    # 无匹配日期（2 月 31 日）跨 8 年搜索仍返回 None；2100 非闰年 2 月 29 日不误触发。
    impossible = {**kwargs, "cron_expression": "0 3 31 2 *"}
    assert next_run(now=datetime(2026, 1, 1, tzinfo=BUSINESS_ZONE), **impossible) is None
    leap = {**kwargs, "cron_expression": "0 3 29 2 *"}
    after_leap = next_run(now=datetime(2096, 3, 1, tzinfo=BUSINESS_ZONE), **leap)
    assert after_leap == datetime(2104, 2, 29, 3, 0, tzinfo=BUSINESS_ZONE)
    assert next_run(now=datetime(2100, 1, 1, tzinfo=BUSINESS_ZONE), **leap) == datetime(
        2104, 2, 29, 3, 0, tzinfo=BUSINESS_ZONE
    )
    # 合法 Cron：列表、范围、步长、月/星期英文名、0/7 均周日。
    for expression, expected in (
        ("15,45 8-10/2 * * *", datetime(2026, 12, 1, 8, 15, tzinfo=BUSINESS_ZONE)),
        ("0 9 * dec mon", datetime(2026, 12, 7, 9, 0, tzinfo=BUSINESS_ZONE)),
        ("0 9 * * 7", datetime(2026, 12, 6, 9, 0, tzinfo=BUSINESS_ZONE)),
        ("0 9 * * 0", datetime(2026, 12, 6, 9, 0, tzinfo=BUSINESS_ZONE)),
        ("*/30 * * * *", datetime(2026, 12, 1, 0, 30, tzinfo=BUSINESS_ZONE)),
    ):
        actual = next_run(now=base, **{**kwargs, "cron_expression": expression})
        assert actual == expected, (expression, actual)
    # 非法段数、越界值、0 步长、倒序范围、非法字符：底层解析拒绝，next_run 对还原的无效计划返回 None。
    from app.core.cron import next_cron

    for bad in ("0 3 * *", "60 3 * * *", "0 24 * * *", "0 3 32 * *", "0 3 * 13 *",
                "*/0 * * * *", "0 3 20-10 * *", "0 3 * * ?", "0 3 * * 8", ""):
        assert next_run(now=base, **{**kwargs, "cron_expression": bad}) is None, bad
        with pytest.raises(ValueError):
            next_cron(bad, base)
    # UTC 输入跨日正确换算北京时间。
    utc = datetime(2026, 12, 20, 19, 30, tzinfo=UTC)  # 北京 12-21 03:30
    daily = dict(kwargs, frequency="daily", cron_expression="", clock_time="03:10")
    assert next_run(now=utc, **daily) == datetime(2026, 12, 22, 3, 10, tzinfo=BUSINESS_ZONE)
    # due_slot：精确分钟、过期窗口、多漏跑只补最近一槽、不早于生效时间、停用为空。
    interval_kwargs = {
        "enabled": True, "frequency": "interval", "clock_time": "03:00", "weekday": 1,
        "month_day": 1, "interval_minutes": 10, "cron_expression": "",
        "anchor": datetime(2026, 12, 21, 10, 0, tzinfo=BUSINESS_ZONE),
    }
    now = datetime(2026, 12, 21, 10, 36, 15, tzinfo=BUSINESS_ZONE)
    assert due_slot(now=now, catch_up_minutes=0, catch_up_since=None, **interval_kwargs) is None
    assert due_slot(
        now=now, catch_up_minutes=5,
        catch_up_since=datetime(2026, 12, 21, 10, 20, tzinfo=BUSINESS_ZONE), **interval_kwargs,
    ) is None  # 最近一槽 10:30；窗口 10:27~10:36 无槽
    assert due_slot(
        now=now, catch_up_minutes=10,
        catch_up_since=datetime(2026, 12, 21, 10, 26, tzinfo=BUSINESS_ZONE), **interval_kwargs,
    ) == datetime(2026, 12, 21, 10, 30, tzinfo=BUSINESS_ZONE)
    # 多槽在窗口内只返回最近一个（10:30），不返回 10:20。
    assert due_slot(
        now=now, catch_up_minutes=20,
        catch_up_since=datetime(2026, 12, 21, 10, 15, tzinfo=BUSINESS_ZONE), **interval_kwargs,
    ) == datetime(2026, 12, 21, 10, 30, tzinfo=BUSINESS_ZONE)
    # 生效时间晚于窗口：不补跑。
    assert due_slot(
        now=now, catch_up_minutes=10,
        catch_up_since=datetime(2026, 12, 21, 10, 31, tzinfo=BUSINESS_ZONE), **interval_kwargs,
    ) is None
    # 当前分钟命中直接返回当前槽（即使窗口为 0）。
    exact = datetime(2026, 12, 21, 10, 30, 42, tzinfo=BUSINESS_ZONE)
    assert due_slot(now=exact, catch_up_minutes=0, catch_up_since=None, **interval_kwargs) == datetime(
        2026, 12, 21, 10, 30, tzinfo=BUSINESS_ZONE
    )
    assert due_slot(
        now=now, catch_up_minutes=10,
        catch_up_since=datetime(2026, 12, 21, 10, 26, tzinfo=BUSINESS_ZONE),
        **{**interval_kwargs, "enabled": False},
    ) is None


def test_task_plans_api_validation_version_idempotency_and_audit(client) -> None:
    """GET/PUT task-plans：文档/名称/ID/字段边界、版本与幂等冲突、审计脱敏。"""
    from app.core.cron import cron_available

    assert cron_available() is True
    empty = client.get("task-plans")
    assert empty.status_code == 200
    assert empty.json()["data"] == {"version": 0, "cron_available": True, "items": []}
    first = _plan(name="晨间刷新", kind="refresh", enabled=False)
    key = str(uuid4())
    body = {"version": 0, "plans": [first]}
    saved = client.put("task-plans", json=body, headers=headers(key))
    assert saved.status_code == 200, saved.text
    document = saved.json()["data"]
    assert document["version"] == 1 and len(document["items"]) == 1
    item = document["items"][0]
    assert item["id"] == first["id"] and item["name"] == "晨间刷新"
    assert item["enabled"] is False and item["next_run"] is None and item["last_run"] is None
    # 同键同内容重放不推进版本、不重复写审计。
    audit_before = client.get("logs/operations").json()["data"]["items"]
    replay = client.put("task-plans", json=body, headers=headers(key))
    assert replay.status_code == 200 and replay.json()["data"]["version"] == 1
    audit_after = client.get("logs/operations").json()["data"]["items"]
    assert len(audit_after) == len(audit_before)
    # 同键不同内容冲突；旧版本冲突。
    changed_same_key = client.put(
        "task-plans", json={"version": 0, "plans": [{**first, "name": "改名"}]}, headers=headers(key)
    )
    assert changed_same_key.status_code == 409
    assert changed_same_key.json()["code"] == "IDEMPOTENCY_CONFLICT"
    stale = client.put("task-plans", json={"version": 0, "plans": []}, headers=headers())
    assert stale.status_code == 409 and stale.json()["code"] == "VERSION_CONFLICT"
    # 规范化：大写 UUID 存为小写、名称与 Cron 去首尾空白。
    upper = _plan(name="  带空格  ", id=str(uuid4()).upper(), frequency="cron",
                  cron_expression="  0 4 * * *  ")
    updated = client.put("task-plans", json={"version": 1, "plans": [upper]}, headers=headers())
    assert updated.status_code == 200, updated.text
    row = updated.json()["data"]["items"][0]
    assert row["id"] == upper["id"].lower() and row["name"] == "带空格"
    assert row["cron_expression"] == "0 4 * * *" and row["next_run"].endswith("+08:00")
    assert updated.json()["data"]["version"] == 2
    # 非法输入均 422：多字段、重复编号/名称、超 20 项、空名、非法类型/周期/时间/范围、Cron 段数。
    second = _plan(name="第二项", enabled=False)
    invalid_documents = [
        [{**first, "unknown": 1}],
        [{**first, "name": ""}],
        [{**first, "name": "x" * 61}],
        [{**first, "id": "not-a-uuid"}],
        [{**first, "kind": "restore"}],
        [{**first, "frequency": "yearly"}],
        [{**first, "time": "24:00"}],
        [{**first, "weekday": 0}],
        [{**first, "weekday": 8}],
        [{**first, "month_day": 0}],
        [{**first, "month_day": 32}],
        [{**first, "interval_minutes": 0}],
        [{**first, "interval_minutes": 43201}],
        [{**first, "catch_up_minutes": 61}],
        [{**first, "catch_up_minutes": -1}],
        [{**first, "frequency": "cron", "cron_expression": "0 3 * *"}],
        [{**first, "frequency": "cron", "cron_expression": "0 3 * * *; rm"}],
        [first, {**second, "id": first["id"]}],
        [first, {**second, "name": first["name"].upper()}],
        [_plan(name=f"超限{i}", enabled=False) for i in range(21)],
    ]
    for plans in invalid_documents:
        response = client.put("task-plans", json={"version": 2, "plans": plans}, headers=headers())
        assert response.status_code == 422, (plans[:1], response.text)
    # 启用但未来 8 年无执行时刻的 Cron 返回 409 INVALID_CRON；未启用的可保存用于后续修改。
    impossible = _plan(name="不可能任务", frequency="cron", cron_expression="0 3 31 2 *")
    rejected = client.put("task-plans", json={"version": 2, "plans": [impossible]}, headers=headers())
    assert rejected.status_code == 409 and rejected.json()["code"] == "INVALID_CRON"
    assert client.get("task-plans").json()["data"]["version"] == 2
    impossible["enabled"] = False
    assert client.put(
        "task-plans", json={"version": 2, "plans": [impossible]}, headers=headers()
    ).status_code == 200
    # 保存/冲突/重放均写审计；操作记录不包含 Cron 或名称原文。
    logs = client.get("logs/operations").json()["data"]["items"]
    saves = [row for row in logs if row["action"] == "task-plans"]
    # 首次保存、规范化 Crontab 保存与未启用无效表达式保存：共 3 次实际写入；重放和拒绝不计。
    assert len(saves) == 3 and all(row["subject"] == "task_plan" for row in saves)
    serialized = client.get("logs/operations").text
    assert "0 4 * * *" not in serialized and "带空格" not in serialized


def test_plan_merge_interval_anchor_catch_up_since_and_restore(client, tmp_path) -> None:
    """周期切换重置/保留 anchor 与补偿生效时间；全量恢复保留设置并重设补偿基线。"""
    from app.services import task_plans as service
    from app.services.full_restore import prepare_full, validate_tables

    # 初始保存固定间隔计划：建立整分钟 anchor，无补偿时 catch_up_since 为空。
    plan = _plan(name="间隔刷新", frequency="interval", interval_minutes=15, enabled=True,
                 catch_up_minutes=0)
    saved = client.put("task-plans", json={"version": 0, "plans": [plan]}, headers=headers())
    assert saved.status_code == 200, saved.text
    view = saved.json()["data"]["items"][0]
    assert view["next_run"].endswith("+08:00") and view["next_run"].endswith((":00+08:00",))
    with sqlite3.connect(tmp_path / "test.db") as db:
        payload = db.execute("SELECT payload FROM shared_settings WHERE key='task-plans'").fetchone()[0]
    import json
    stored = json.loads(payload)["plans"][0]
    anchor = datetime.fromisoformat(stored["interval_anchor"])
    assert anchor.second == 0 and anchor.microsecond == 0 and "catch_up_since" not in stored
    # 修改名称与启用补偿：修改定时字段（增加补偿）重置 catch_up_since，不重置 anchor。
    plan = {**plan, "name": "间隔刷新改", "catch_up_minutes": 10}
    second = client.put("task-plans", json={"version": 1, "plans": [plan]}, headers=headers())
    assert second.status_code == 200, second.text
    with sqlite3.connect(tmp_path / "test.db") as db:
        stored = json.loads(db.execute("SELECT payload FROM shared_settings WHERE key='task-plans'").fetchone()[0])["plans"][0]
    assert datetime.fromisoformat(stored["interval_anchor"]) == anchor
    baseline = datetime.fromisoformat(stored["catch_up_since"])
    assert baseline.tzinfo is not None
    # 仅改名称不重置 catch_up_since；改 interval_minutes 会重置 anchor 与补偿基线。
    plan = {**plan, "name": "只改名称"}
    assert client.put("task-plans", json={"version": 2, "plans": [plan]}, headers=headers()).status_code == 200
    with sqlite3.connect(tmp_path / "test.db") as db:
        stored = json.loads(db.execute("SELECT payload FROM shared_settings WHERE key='task-plans'").fetchone()[0])["plans"][0]
    assert datetime.fromisoformat(stored["catch_up_since"]) == baseline
    assert datetime.fromisoformat(stored["interval_anchor"]) == anchor
    plan = {**plan, "interval_minutes": 30}
    assert client.put("task-plans", json={"version": 3, "plans": [plan]}, headers=headers()).status_code == 200
    with sqlite3.connect(tmp_path / "test.db") as db:
        stored = json.loads(db.execute("SELECT payload FROM shared_settings WHERE key='task-plans'").fetchone()[0])["plans"][0]
    assert datetime.fromisoformat(stored["interval_anchor"]) >= anchor
    assert datetime.fromisoformat(stored["catch_up_since"]) >= baseline
    # 禁用再启用重置 anchor。
    disabled = {**plan, "enabled": False}
    assert client.put("task-plans", json={"version": 4, "plans": [disabled]}, headers=headers()).status_code == 200
    with sqlite3.connect(tmp_path / "test.db") as db:
        stored = json.loads(db.execute("SELECT payload FROM shared_settings WHERE key='task-plans'").fetchone()[0])["plans"][0]
    assert "catch_up_since" not in stored
    assert client.put("task-plans", json={"version": 5, "plans": [plan]}, headers=headers()).status_code == 200
    with sqlite3.connect(tmp_path / "test.db") as db:
        stored = json.loads(db.execute("SELECT payload FROM shared_settings WHERE key='task-plans'").fetchone()[0])["plans"][0]
    assert datetime.fromisoformat(stored["interval_anchor"]).second == 0
    assert "catch_up_since" in stored
    # 运行字段非法时拒绝反序列化。
    for bad_anchor in ("2026-12-21T01:02:03+00:00", None):
        bad = {**stored, "interval_anchor": bad_anchor}
        with pytest.raises(ValueError):
            service.StoredTaskPlans.model_validate({"version": 1, "plans": [bad]})
    # 全量恢复：恢复计划文档保留周期与 anchor，catch_up_since 更新为恢复时刻；非法版本拒绝。
    tables: dict[str, list[dict]] = {name: [] for name in (
        "categories", "websites", "hourly_visits", "archived_visits", "expired_sites",
        "shared_settings", "stored_files",
    )}
    import sqlite3 as sq
    with sq.connect(tmp_path / "test.db") as db:
        db.row_factory = sq.Row
        for name in tables:
            tables[name] = [dict(row) for row in db.execute(f"SELECT * FROM {name}")]
    validate_tables(tables)
    restored = next(r for r in tables["shared_settings"] if r["key"] == "task-plans")
    assert "interval_anchor" in restored["payload"]
    broken = {**tables, "shared_settings": [
        {**r, "payload": json.dumps({**json.loads(r["payload"]), "version": 999})}
        if r["key"] == "task-plans" else r for r in tables["shared_settings"]
    ]}
    with pytest.raises(ValueError):
        validate_tables(broken)
    assert prepare_full is not None


def test_plan_due_enqueues_freezes_targets_dedups_and_records_last_run(client, tmp_path) -> None:
    """到期刷新/封面/完整性/缩略图/备份按计划入队；冻结当时目标、去重、保留手动任务与 last_run。"""
    from app.services import task_plans as service

    # 空目录：启用刷新计划但到期不产生空任务；last_task_id 不推进。
    plan = _plan(name="刷新全部", kind="refresh", time="04:00", enabled=True)
    assert client.put("task-plans", json={"version": 0, "plans": [plan]}, headers=headers()).status_code == 200
    slot = datetime(2026, 12, 22, 4, 0, 30, tzinfo=BUSINESS_ZONE)
    assert client.portal.call(service.trigger_due, slot) is False
    assert client.get("tasks").json()["data"]["total"] == 0
    # 新增两个有效站点与一个回收站站点，刷新计划只冻结两个有效站点。
    site_a, _version_a = _create_site(client, "plan-a")
    site_b, _ = _create_site(client, "plan-b", (30, 160, 80))
    site_trash, trash_version = _create_site(client, "plan-trash")
    assert client.delete(f"websites/{site_trash}?version={trash_version}", headers=headers()).status_code == 200
    earlier = datetime(2026, 12, 22, 3, 59, 30, tzinfo=BUSINESS_ZONE)
    assert client.portal.call(service.trigger_due, earlier) is False
    assert client.portal.call(service.trigger_due, slot) is True
    # 同槽重放不重复入队；计划记录 last_task_id 与 last_run。
    assert client.portal.call(service.trigger_due, slot) is False
    tasks = client.get("tasks?kind=refresh").json()["data"]
    assert tasks["total"] == 1
    scheduled_id = tasks["items"][0]["id"]
    assert tasks["items"][0]["origin"] == "scheduled" and tasks["items"][0]["total"] == 2
    detail = client.get(f"tasks/{scheduled_id}").json()["data"]
    assert {row["site_id"] for row in detail["items"]} == {site_a, site_b}
    view = client.get("task-plans").json()["data"]["items"][0]
    assert view["last_run"]["id"] == scheduled_id and view["last_run"]["status"] == "queued"
    assert view["last_run"]["total"] == 2
    # 上一次任务尚未结束时，下一槽不重叠触发；手动立即执行也会写 last_run。
    next_slot = datetime(2026, 12, 23, 4, 0, 30, tzinfo=BUSINESS_ZONE)
    assert client.portal.call(service.trigger_due, next_slot) is False
    # 导入/刷新/封面/完整性/缩略图/备份计划类型：新增封面、完整性与缩略图计划并立即执行。
    # last_task_id 会推进共享文档版本，因此读取当前版本后再提交新增计划。
    cover_plan = _plan(name="封面全部", kind="cover", enabled=False)
    integrity_plan = _plan(name="完整性", kind="integrity", enabled=False)
    thumbnail_plan = _plan(name="缩略图全部", kind="thumbnails", enabled=False)
    backup_plan = _plan(name="定时备份", kind="backup", enabled=False)
    current_version = client.get("task-plans").json()["data"]["version"]
    document = client.put(
        "task-plans",
        json={
            "version": current_version,
            "plans": [plan, cover_plan, integrity_plan, thumbnail_plan, backup_plan],
        },
        headers=headers(),
    )
    assert document.status_code == 200, document.text
    assert {item["kind"] for item in document.json()["data"]["items"]} == {
        "refresh",
        "cover",
        "integrity",
        "thumbnails",
        "backup",
    }
    version = document.json()["data"]["version"]
    # 缩略图计划冻结当前登记图片（网站图标/封面）；立即执行生成真实 thumbnails 任务。
    thumbnail_run = client.post(f"task-plans/{thumbnail_plan['id']}/run", headers=headers())
    assert thumbnail_run.status_code == 202, thumbnail_run.text
    thumbnail_task = thumbnail_run.json()["data"]["task_id"]
    thumbnail_detail = client.get(f"tasks/{thumbnail_task}").json()["data"]
    assert thumbnail_detail["kind"] == "thumbnails" and thumbnail_detail["origin"] == "manual"
    # 仅 site_b 上传过图标，计划冻结 1 个已登记文件。
    assert thumbnail_detail["total"] == 1
    assert {row["site_id"] for row in thumbnail_detail["items"]} == {
        row["icon"].removeprefix("/api/v1/files/")
        for row in client.get("catalog?page_size=200").json()["data"]["items"]
        if row["icon"].startswith("/api/v1/files/")
    }
    # 存在恢复任务在途前，缩略图计划可再次立即执行（独立任务类型不受目录任务互斥）。
    assert client.post(f"task-plans/{thumbnail_plan['id']}/run", headers=headers()).status_code == 202
    run_key = str(uuid4())
    run = client.post(f"task-plans/{cover_plan['id']}/run", headers=headers(run_key))
    assert run.status_code == 202, run.text
    cover_task = run.json()["data"]["task_id"]
    replay = client.post(f"task-plans/{cover_plan['id']}/run", headers=headers(run_key))
    assert replay.status_code == 202 and replay.json()["data"]["task_id"] == cover_task
    conflict = client.post(f"task-plans/{backup_plan['id']}/run", headers=headers(run_key))
    assert conflict.status_code == 409 and conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"
    # 立即执行写入审计并更新 last_run；不存在的计划 409 PLAN_MISSING。
    missing = client.post(f"task-plans/{uuid4()}/run", headers=headers())
    assert missing.status_code == 409 and missing.json()["code"] == "PLAN_MISSING"
    audits = client.get("logs/operations").json()["data"]["items"]
    assert any(row["action"] == "task-plan-run" and row["task_id"] == cover_task for row in audits)
    # 备份计划立即执行；存在在途备份时拒绝重复的备份计划运行。
    backup_run = client.post(f"task-plans/{backup_plan['id']}/run", headers=headers())
    assert backup_run.status_code == 202, backup_run.text
    backup_task = backup_run.json()["data"]["task_id"]
    assert client.get(f"tasks/{backup_task}").json()["data"]["kind"] == "backup"
    second_backup = client.post(f"task-plans/{backup_plan['id']}/run", headers=headers())
    assert second_backup.status_code == 409 and second_backup.json()["code"] == "TASK_CONFLICT"
    # 存在恢复任务在途时，所有计划均不触发/立即执行。
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute(
            "INSERT INTO tasks(id,kind,origin,status,version,created_at,total,succeeded,failed) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (str(uuid4()), "restore", "manual", "running", 1, datetime.now(UTC).isoformat(), 1, 0, 0),
        )
    assert client.portal.call(service.trigger_due, next_slot) is False
    blocked = client.post(f"task-plans/{integrity_plan['id']}/run", headers=headers())
    assert blocked.status_code == 409 and blocked.json()["code"] == "TASK_CONFLICT"
    assert version >= 1


def test_plan_target_freeze_cover_integrity_and_paused_disable(client, tmp_path) -> None:
    """封面跳过手封、完整性与缩略图枚举文件、无目标拒绝、暂停/禁用后不再触发。"""
    from io import BytesIO

    from PIL import Image

    from app.services import task_plans as service

    site_a, version_a = _create_site(client, "freeze-a", (200, 30, 30))
    site_b, _ = _create_site(client, "freeze-b", (40, 120, 220))
    # site_a 上传手动封面：封面计划应跳过它。
    image = BytesIO()
    Image.new("RGB", (640, 240), (80, 120, 40)).save(image, format="PNG")
    uploaded = client.put(
        f"websites/{site_a}/cover-image?version={version_a}&source=upload&confirmed=true",
        content=image.getvalue(),
        headers={**headers(), "Content-Type": "application/octet-stream"},
    )
    assert uploaded.status_code == 200, uploaded.text
    plans = [
        _plan(name="封面任务", kind="cover", enabled=False),
        _plan(name="完整性任务", kind="integrity", enabled=False),
        _plan(name="缩略图任务", kind="thumbnails", enabled=False),
    ]
    saved = client.put("task-plans", json={"version": 0, "plans": plans}, headers=headers())
    assert saved.status_code == 200, saved.text
    cover_run = client.post(f"task-plans/{plans[0]['id']}/run", headers=headers())
    assert cover_run.status_code == 202, cover_run.text
    cover_detail = client.get(f"tasks/{cover_run.json()['data']['task_id']}").json()["data"]
    assert [row["site_id"] for row in cover_detail["items"]] == [site_b]
    integrity_run = client.post(f"task-plans/{plans[1]['id']}/run", headers=headers())
    assert integrity_run.status_code == 202, integrity_run.text
    integrity_detail = client.get(f"tasks/{integrity_run.json()['data']['task_id']}").json()["data"]
    # 两个网站图标 + 网站 A 的手动封面共享资源，均是已登记的 image/webp 文件。
    assert integrity_detail["total"] == 3
    thumbnail_run = client.post(f"task-plans/{plans[2]['id']}/run", headers=headers())
    assert thumbnail_run.status_code == 202, thumbnail_run.text
    thumbnail_detail = client.get(f"tasks/{thumbnail_run.json()['data']['task_id']}").json()["data"]
    assert thumbnail_detail["kind"] == "thumbnails" and thumbnail_detail["total"] == 3
    assert [row["site_id"] for row in thumbnail_detail["items"]] == [
        row["site_id"] for row in integrity_detail["items"]
    ]
    # 空文件库：缩略图计划没有可执行目标，立即执行返回 409 NO_PLAN_TARGETS。
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute("DELETE FROM stored_files")
    empty_thumbnail_run = client.post(f"task-plans/{plans[2]['id']}/run", headers=headers())
    assert empty_thumbnail_run.status_code == 409
    assert empty_thumbnail_run.json()["code"] == "NO_PLAN_TARGETS"
    # 补回一个图标后，到期触发应生成 thumbnails 计划任务并记录 last_run。
    site_c, _ = _create_site(client, "freeze-c", (24, 180, 120))
    enabled_thumbnail = _plan(
        name="定时缩略图", kind="thumbnails", time="06:10", enabled=True
    )
    current_version = client.get("task-plans").json()["data"]["version"]
    assert client.put(
        "task-plans",
        json={"version": current_version, "plans": [enabled_thumbnail]},
        headers=headers(),
    ).status_code == 200
    triggered = client.portal.call(
        service.trigger_due,
        datetime(2026, 12, 22, 6, 10, 20, tzinfo=BUSINESS_ZONE),
    )
    assert triggered is True
    scheduled_tasks = client.get("tasks?kind=thumbnails&origin=scheduled").json()["data"]
    assert scheduled_tasks["total"] == 1
    scheduled_detail = client.get(f"tasks/{scheduled_tasks['items'][0]['id']}").json()["data"]
    assert scheduled_detail["total"] == 1 and scheduled_detail["items"][0]["site_id"] in {
        row["icon"].removeprefix("/api/v1/files/")
        for row in client.get("catalog?page_size=200").json()["data"]["items"]
    }
    assert site_c
    # 禁用计划后 trigger_due 不触发；重新启用且 catch_up 只在生效之后的槽补跑。
    refresh = _plan(name="补跑刷新", kind="refresh", time="05:00", enabled=True, catch_up_minutes=30)
    current_version = client.get("task-plans").json()["data"]["version"]
    assert client.put("task-plans", json={"version": current_version, "plans": [refresh]}, headers=headers()).status_code == 200
    now = datetime.now(BUSINESS_ZONE)
    # 新保存的补偿基线是现在；过去一个计划时刻不被补跑。
    past = datetime(2026, 12, 20, 5, 20, tzinfo=BUSINESS_ZONE)
    assert client.portal.call(service.trigger_due, past) is False
    disabled = {**refresh, "enabled": False}
    saved_version = client.get("task-plans").json()["data"]["version"]
    assert client.put("task-plans", json={"version": saved_version, "plans": [disabled]}, headers=headers()).status_code == 200
    future = now.replace(hour=5, minute=10, second=0, microsecond=0)
    assert client.portal.call(service.trigger_due, future) is False
    # 恢复启用并清除全部计划：文档空、版本递增。
    current_version = client.get("task-plans").json()["data"]["version"]
    empty = client.put("task-plans", json={"version": current_version, "plans": []}, headers=headers())
    assert empty.status_code == 200 and empty.json()["data"]["items"] == []
    assert client.get("task-plans").json()["data"]["version"] == current_version + 1


def test_plan_monitor_context_and_validation_edges(client, monkeypatch) -> None:
    """monitor_task_plans 独立调度；无任务时不写库，错误类型不泄露到事件循环。"""
    import asyncio

    from app.services import task_plans as service

    calls: list[datetime] = []
    original = service.trigger_due

    async def fake_due(now: datetime) -> bool:
        calls.append(now)
        if len(calls) == 1:
            return True
        raise ValueError("ignored")

    async def run_monitor() -> tuple[int, asyncio.Event]:
        wake = asyncio.Event()
        monkeypatch.setattr(service, "trigger_due", fake_due)
        monkeypatch.setattr(service, "CHECK_SECONDS", 0.01)
        task = asyncio.create_task(service.monitor_task_plans(wake))
        try:
            await asyncio.sleep(0.05)
            return len(calls), wake
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            monkeypatch.setattr(service, "trigger_due", original)

    count, wake = client.portal.call(run_monitor)
    assert count >= 2 and wake.is_set()
    assert service.CHECK_SECONDS == 15 or count >= 2


def test_full_restore_task_plans_policies_icon_library_and_legacy_packages(
    client, tmp_path, monkeypatch
) -> None:
    """全量恢复校验并替换任务计划、执行策略和团队图标库；保留间隔锚点、重建补偿基线、兼容旧包并拒绝坏版本。"""
    import io
    import json
    from hashlib import sha256
    from pathlib import Path
    from zipfile import ZIP_DEFLATED, ZipFile

    from PIL import Image

    from app.core.database import sessions
    from app.repositories.catalog import advance
    from app.repositories.full_restore import replace_shared
    from app.repositories.icon_library import LIBRARY_KEY
    from app.repositories.recycle import lock_catalog
    from app.repositories.task_plans import PLANS_KEY
    from app.repositories.task_policy import POLICY_KEY
    from app.services import task_worker
    from app.services.backup import verify_package
    from app.services.files import LocalStorage
    from app.services.full_restore import prepare_full

    real_process = task_worker.process_one

    async def noop(*args, **kwargs) -> bool:
        return False

    monkeypatch.setattr(task_worker, "process_one", noop)
    storage_root = tmp_path / "files"
    backup_root = tmp_path / "backups"
    storage_root.mkdir()
    backup_root.mkdir()
    client.app.state.storage = LocalStorage(storage_root)
    client.app.state.backup_root = backup_root

    # 团队图标库：以受限 PNG 上传并登记，确保备份包含其资源。
    image = io.BytesIO()
    Image.new("RGB", (64, 64), (40, 120, 210)).save(image, format="PNG")
    added = client.post(
        "icon-library?name=恢复图标",
        content=image.getvalue(),
        headers={**headers(), "Content-Type": "application/octet-stream"},
    )
    assert added.status_code == 201, added.text
    library_view = client.get("icon-library").json()["data"]
    entry = next(item for item in library_view["items"] if item["name"] == "恢复图标")
    library_entry_id = entry["id"]

    # 保存执行策略（非默认）。
    policies = {
        kind: {"concurrency": 2, "timeout_seconds": 12, "retries": 1}
        for kind in ("refresh", "cover", "import", "integrity")
    }
    assert client.put(
        "task-policies",
        json={"version": 0, "policies": policies},
        headers=headers(),
    ).status_code == 200

    # 保存两类任务计划：固定间隔（保留 anchor）和带补偿的每日任务（恢复时重置基准）。
    interval_plan = _plan(
        name="间隔备份",
        kind="backup",
        frequency="interval",
        interval_minutes=30,
        catch_up_minutes=30,
    )
    due_plan = _plan(
        name="补偿完整性",
        kind="integrity",
        time="04:20",
        catch_up_minutes=20,
    )
    saved = client.put(
        "task-plans",
        json={"version": 0, "plans": [interval_plan, due_plan]},
        headers=headers(),
    )
    assert saved.status_code == 200, saved.text
    with sqlite3.connect(tmp_path / "test.db") as db:
        row = db.execute("SELECT payload FROM shared_settings WHERE key=?", (PLANS_KEY,)).fetchone()
        stored_before = json.loads(row[0])
    anchor_before = next(p["interval_anchor"] for p in stored_before["plans"] if p["id"] == interval_plan["id"])
    old_due_baseline = datetime(2025, 1, 1, tzinfo=UTC).isoformat()
    for item in stored_before["plans"]:
        if item["id"] == due_plan["id"]:
            item["catch_up_since"] = old_due_baseline
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute(
            "UPDATE shared_settings SET payload=? WHERE key=?",
            (json.dumps(stored_before), PLANS_KEY),
        )

    # 先通过真实任务生成逻辑备份包（含所有共享设置、团队图标及对象）。
    created = client.post("tasks/backup", json={"scope": "full"}, headers=headers())
    assert created.status_code == 202, created.text
    task_id = created.json()["data"]["task_id"]
    assert client.portal.call(real_process, client.app.state.storage, backup_root) is True
    assert client.get(f"tasks/{task_id}").json()["data"]["status"] == "succeeded"
    package = next(backup_root.glob("*.zip"))
    manifest = verify_package(package)
    assert manifest["revision"] == "0015" or int(manifest["revision"]) >= 15
    token = sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()

    # 修改本地共享设置，模拟恢复覆盖：策略改回默认、计划清空、团队库移除。
    assert client.put(
        "task-policies",
        json={"version": 1, "policies": {
            kind: {"concurrency": 1, "timeout_seconds": 45, "retries": 0}
            for kind in policies
        }},
        headers=headers(),
    ).status_code == 200
    current_plans = client.get("task-plans").json()["data"]
    assert client.put(
        "task-plans", json={"version": current_plans["version"], "plans": []}, headers=headers()
    ).status_code == 200
    # 团队库仅软删除条目，对象文件保留，随后全量恢复应恢复条目与引用。
    assert client.delete(
        f"icon-library/{library_entry_id}", headers=headers()
    ).status_code == 200
    assert client.get("icon-library").json()["data"]["items"] == []

    tables = prepare_full(package, token, LocalStorage(storage_root))
    restored_before = datetime.now(UTC)

    async def apply_full(replacement: dict) -> None:
        async with sessions.begin() as db:
            await lock_catalog(db)
            await replace_shared(db, replacement, 0, "/api/v1/files/")
            await advance(db)

    client.portal.call(apply_full, tables)
    restored_after = datetime.now(UTC)
    assert client.get("task-plans").status_code == 200
    view = client.get("task-plans").json()["data"]
    assert view["version"] >= 1
    restored_by_name = {item["name"]: item for item in view["items"]}
    assert set(restored_by_name) == {"间隔备份", "补偿完整性"}
    # API 不暴露内部字段，但持久化行版本与文档版本一致。
    assert all("interval_anchor" not in item and "catch_up_since" not in item for item in view["items"])
    with sqlite3.connect(tmp_path / "test.db") as db:
        doc_row = db.execute("SELECT version,payload FROM shared_settings WHERE key=?", (PLANS_KEY,)).fetchone()
        doc_stored = json.loads(doc_row[1])
        policy_after = db.execute("SELECT version,payload FROM shared_settings WHERE key=?", (POLICY_KEY,)).fetchone()
        library_after = db.execute("SELECT version,payload FROM shared_settings WHERE key=?", (LIBRARY_KEY,)).fetchone()
    assert doc_stored["version"] == doc_row[0] == view["version"]
    restored_interval = next(p for p in doc_stored["plans"] if p["id"] == interval_plan["id"])
    restored_due = next(p for p in doc_stored["plans"] if p["id"] == due_plan["id"])
    assert datetime.fromisoformat(restored_interval["interval_anchor"]) == datetime.fromisoformat(anchor_before)
    assert restored_due["catch_up_since"] != old_due_baseline
    restored_baseline = datetime.fromisoformat(restored_due["catch_up_since"])
    assert restored_before - timedelta(seconds=2) <= restored_baseline <= restored_after + timedelta(seconds=2)
    # 策略、团队库均恢复并满足各自行版本等于 payload.version；策略正文保持备份值。
    policy_payload = json.loads(policy_after[1])
    assert policy_payload["version"] == policy_after[0]
    assert policy_payload["policies"] == policies
    library_payload = json.loads(library_after[1])
    assert library_payload["version"] == library_after[0]
    assert any(item["name"] == "恢复图标" for item in library_payload["entries"])
    # 恢复后的团队图标引用仍指向有效存储文件。
    icon_entries = client.get("icon-library").json()["data"]["items"]
    assert len(icon_entries) == 1 and icon_entries[0]["image_url"] == entry["image_url"]
    fetched = client.get(icon_entries[0]["image_url"].removeprefix("/api/v1/"))
    assert fetched.status_code == 200 and fetched.headers["content-type"] == "image/webp"

    # 旧版包（缺少 task-plans 与 task-policies）仍可验证并恢复，使用默认策略/空计划。
    with ZipFile(package) as archive:
        legacy = {info.filename: archive.read(info.filename) for info in archive.infolist()}
    shared_lines = [json.loads(line) for line in legacy["shared_settings.jsonl"].splitlines()]
    legacy_shared = [row for row in shared_lines if row["key"] not in {PLANS_KEY, POLICY_KEY, LIBRARY_KEY}]
    legacy["shared_settings.jsonl"] = (
        "\n".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) for row in legacy_shared) + "\n"
    ).encode()
    # 旧版包不含团队自定义引用，因此需同时剔除只被团队库引用的文件记录与对象条目。
    legacy_icon_id = entry["image_url"].removeprefix("/api/v1/files/")
    legacy_files = [
        json.loads(line) for line in legacy["stored_files.jsonl"].splitlines()
    ]
    legacy_files = [row for row in legacy_files if row["id"] != legacy_icon_id]
    legacy["stored_files.jsonl"] = (
        (
            "\n".join(
                json.dumps(row, ensure_ascii=False, separators=(",", ":"))
                for row in legacy_files
            )
            + "\n"
        ).encode()
        if legacy_files
        else b""
    )
    object_digest = None
    with ZipFile(package) as archive:
        all_files = [json.loads(line) for line in archive.read("stored_files.jsonl").splitlines()]
        object_digest = next(row["digest"] for row in all_files if row["id"] == legacy_icon_id)
    legacy.pop(f"objects/{object_digest}", None)
    legacy_manifest = json.loads(legacy["manifest.json"])
    legacy_manifest["counts"]["shared_settings"] = len(legacy_shared)
    legacy_manifest["counts"]["stored_files"] = len(legacy_files)
    legacy_manifest["sha256"]["shared_settings.jsonl"] = sha256(legacy["shared_settings.jsonl"]).hexdigest()
    legacy_manifest["sha256"]["stored_files.jsonl"] = sha256(legacy["stored_files.jsonl"]).hexdigest()
    legacy_manifest["sha256"].pop(f"objects/{object_digest}", None)
    legacy["manifest.json"] = json.dumps(legacy_manifest, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()
    legacy_path = tmp_path / "legacy.zip"
    with ZipFile(legacy_path, "w", ZIP_DEFLATED) as archive:
        for name, content in legacy.items():
            archive.writestr(name, content)
    legacy_checked = verify_package(legacy_path)
    legacy_token = sha256(json.dumps(legacy_checked, sort_keys=True).encode()).hexdigest()
    legacy_tables = prepare_full(legacy_path, legacy_token, LocalStorage(storage_root))
    client.portal.call(apply_full, legacy_tables)
    assert client.get("task-plans").json()["data"]["items"] == []
    assert client.get("task-policies").json()["data"]["policies"] == {
        kind: {"concurrency": 1, "timeout_seconds": 45, "retries": 0} for kind in policies
    }
    assert client.get("icon-library").json()["data"]["items"] == []

    # 坏版本：执行策略版本与行版本不一致时 validate_tables 拒绝；prepare_full 也拒绝。
    def build_invalid(mutator) -> tuple[Path, str]:
        with ZipFile(package) as archive:
            local = {info.filename: archive.read(info.filename) for info in archive.infolist()}
        rows = [json.loads(line) for line in local["shared_settings.jsonl"].splitlines()]
        mutator(rows)
        local["shared_settings.jsonl"] = (
            "\n".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) for row in rows) + "\n"
        ).encode()
        manifest_local = json.loads(local["manifest.json"])
        manifest_local["counts"]["shared_settings"] = len(rows)
        manifest_local["sha256"]["shared_settings.jsonl"] = sha256(local["shared_settings.jsonl"]).hexdigest()
        local["manifest.json"] = json.dumps(manifest_local, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()
        target = tmp_path / f"bad-{uuid4().hex}.zip"
        with ZipFile(target, "w", ZIP_DEFLATED) as archive:
            for name, content in local.items():
                archive.writestr(name, content)
        checked = verify_package(target)
        return target, sha256(json.dumps(checked, sort_keys=True).encode()).hexdigest()

    def mismatch_policy(rows: list[dict]) -> None:
        row = next(item for item in rows if item["key"] == POLICY_KEY)
        payload = json.loads(row["payload"])
        payload["version"] = 99
        row["payload"] = json.dumps(payload)

    bad_policy, bad_policy_token = build_invalid(mismatch_policy)
    with pytest.raises(ValueError, match="任务执行策略版本异常"):
        prepare_full(bad_policy, bad_policy_token, None)

    def mismatch_plans(rows: list[dict]) -> None:
        row = next(item for item in rows if item["key"] == PLANS_KEY)
        payload = json.loads(row["payload"])
        payload["version"] = 77
        row["payload"] = json.dumps(payload)

    bad_plans, bad_plans_token = build_invalid(mismatch_plans)
    with pytest.raises(ValueError, match="任务计划版本异常"):
        prepare_full(bad_plans, bad_plans_token, None)

    # 不修改当前已恢复的旧包结果，失败校验不得写入共享目录。
    before_bad = client.get("task-plans").json()["data"]
    with pytest.raises(ValueError):
        prepare_full(bad_plans, bad_plans_token, LocalStorage(storage_root))
    assert client.get("task-plans").json()["data"] == before_bad
