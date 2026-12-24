"""R30 备份漏跑补偿、积压限制、跨槽去重与重启恢复隔离验证。"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.core.recurrence import BUSINESS_ZONE


def headers(key: str | None = None) -> dict[str, str]:
    return {"Idempotency-Key": key or str(uuid4())}


def _plan_payload(client, **overrides: object) -> dict[str, object]:
    current = client.get("backup-plan").json()["data"]
    body: dict[str, object] = {
        "version": current["version"],
        "enabled": True,
        "time": "03:00",
        "frequency": "daily",
        "retention_days": 30,
    }
    body.update(overrides)
    return body


def _create_site(client, slug: str) -> str:
    response = client.post(
        "websites",
        json={"url": f"https://{slug}.example.com", "name": slug},
        headers=headers(),
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"]


def _seed_pending_backups(client, tmp_path, count: int, status: str = "queued") -> list[str]:
    """仅在隔离 SQLite 中写入虚构任务以检验积压上限，不执行备份。"""
    ids = []
    now = datetime.now(UTC).isoformat()
    with sqlite3.connect(tmp_path / "test.db") as db:
        for index in range(count):
            ident = str(uuid4())
            ids.append(ident)
            db.execute(
                "INSERT INTO tasks(id,kind,origin,status,version,created_at,total,succeeded,failed) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (ident, "refresh", "manual", status, 1, now, 1, 0, 0),
            )
            db.execute(
                "INSERT INTO task_items(task_id,position,operation_id,site_id,site_version,status,message) "
                "VALUES(?,0,?,?,1,'queued','')",
                (ident, str(uuid4()), str(uuid4())),
            )
    return ids


def test_backup_catch_up_window_boundaries_single_latest_and_persisted_baseline(
    client, tmp_path
) -> None:
    """启用补偿后仅补窗口内最近一槽，不早于生效时间；策略变更重置基线，禁用清空。"""
    import json

    from app.repositories.backup_plan import PLAN_KEY
    from app.services import backup_plan

    _create_site(client, "catchup-site")
    assert backup_plan.CHECK_SECONDS == 15
    # 保存每日 03:10、补偿 20 分钟的启用计划：catch_up_since 持久化为当前时刻。
    saved = client.put(
        "backup-plan",
        json=_plan_payload(client, time="03:10", catch_up_minutes=20),
        headers=headers(),
    )
    assert saved.status_code == 200, saved.text
    with sqlite3.connect(tmp_path / "test.db") as db:
        stored = json.loads(
            db.execute("SELECT payload FROM shared_settings WHERE key=?", (PLAN_KEY,)).fetchone()[0]
        )
    baseline = datetime.fromisoformat(stored["catch_up_since"])
    assert baseline.tzinfo is not None and stored["catch_up_minutes"] == 20
    assert "interval_anchor" not in stored
    # 过去（基线之前）且不在窗口内的槽不补跑（避开恰好命中 03:10 的整分钟）。
    past_slot = datetime(2026, 12, 20, 4, 10, 30, tzinfo=BUSINESS_ZONE)
    assert past_slot < baseline - timedelta(minutes=20)
    assert client.portal.call(backup_plan.trigger_due, past_slot) is False
    assert client.get("tasks?kind=backup").json()["data"]["total"] == 0
    # 将持久化基线设置到过去，验证窗口边界、只补最近一槽、不重复。
    slot = datetime(2026, 12, 22, 3, 10, tzinfo=BUSINESS_ZONE)
    with sqlite3.connect(tmp_path / "test.db") as db:
        stored["catch_up_since"] = (slot - timedelta(minutes=25)).isoformat()
        db.execute(
            "UPDATE shared_settings SET payload=? WHERE key=?",
            (json.dumps(stored), PLAN_KEY),
        )
    # 窗口外：21 分钟 > 20，无漏跑。
    outside = slot + timedelta(minutes=21)
    assert client.portal.call(backup_plan.trigger_due, outside) is False
    # 窗口内但未到下一日 03:10：补最近一个漏跑槽 03:10。
    inside = slot + timedelta(minutes=19, seconds=59)
    assert client.portal.call(backup_plan.trigger_due, inside) is True
    tasks = client.get("tasks?kind=backup").json()["data"]
    assert tasks["total"] == 1 and tasks["items"][0]["origin"] == "scheduled"
    # 同槽再次触发（包括精确分钟和同一补偿窗口内稍后时刻）不重复入队。
    assert client.portal.call(backup_plan.trigger_due, inside + timedelta(seconds=30)) is False
    assert client.get("tasks?kind=backup").json()["data"]["total"] == 1
    # 基准日精确分钟：即使没有补偿也应在当前分钟触发。
    with sqlite3.connect(tmp_path / "test.db") as db:
        stored = json.loads(
            db.execute("SELECT payload FROM shared_settings WHERE key=?", (PLAN_KEY,)).fetchone()[0]
        )
        stored["catch_up_minutes"] = 0
        stored.pop("catch_up_since", None)
        db.execute("UPDATE shared_settings SET payload=? WHERE key=?", (json.dumps(stored), PLAN_KEY))
    assert client.portal.call(backup_plan.trigger_due, inside) is False  # 仍在 20 分钟内且无补偿；但上一任务在途
    assert client.portal.call(backup_plan.trigger_due, slot + timedelta(days=1)) is False
    # 清除上一条未完成任务后，精确下一槽分钟触发。
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute("UPDATE tasks SET status='succeeded', total=1, succeeded=1, ended_at=? WHERE kind='backup'", (inside.isoformat(),))
    next_day = slot + timedelta(days=1)
    assert client.portal.call(backup_plan.trigger_due, next_day) is True
    assert client.get("tasks?kind=backup").json()["data"]["total"] == 2
    assert client.portal.call(backup_plan.trigger_due, next_day) is False


def test_backup_catch_up_plan_edit_reset_disable_and_default_no_catch_up(client, tmp_path) -> None:
    """修改触发时刻重置补偿窗口；无关字段不重置；禁用/零补偿清除基线；默认计划不补跑。"""
    import json

    from app.repositories.backup_plan import PLAN_KEY
    from app.services import backup_plan

    _create_site(client, "plan-edit")
    # 默认计划（无补偿）不补过去 1 分钟之外的漏跑。
    default_slot = datetime(2026, 12, 22, 3, 4, tzinfo=BUSINESS_ZONE)
    assert client.portal.call(backup_plan.trigger_due, default_slot) is False
    # 保存补偿后修改基线为较早时刻。
    assert client.put(
        "backup-plan",
        json=_plan_payload(client, time="03:00", catch_up_minutes=15),
        headers=headers(),
    ).status_code == 200
    with sqlite3.connect(tmp_path / "test.db") as db:
        stored = json.loads(db.execute("SELECT payload FROM shared_settings WHERE key=?", (PLAN_KEY,)).fetchone()[0])
        stored["catch_up_since"] = "2026-12-20T00:00:00+00:00"
        db.execute("UPDATE shared_settings SET payload=? WHERE key=?", (json.dumps(stored), PLAN_KEY))
    baseline = datetime.fromisoformat(stored["catch_up_since"])
    # 修改 retention_days 等无关字段不重置 catch_up_since。
    assert client.put(
        "backup-plan", json=_plan_payload(client, retention_days=45), headers=headers()
    ).status_code == 200
    with sqlite3.connect(tmp_path / "test.db") as db:
        stored = json.loads(db.execute("SELECT payload FROM shared_settings WHERE key=?", (PLAN_KEY,)).fetchone()[0])
    assert datetime.fromisoformat(stored["catch_up_since"]) == baseline
    assert stored["retention_days"] == 45
    # 修改 time 重置 catch_up_since 到当前时刻。
    assert client.put(
        "backup-plan", json=_plan_payload(client, time="04:00"), headers=headers()
    ).status_code == 200
    with sqlite3.connect(tmp_path / "test.db") as db:
        stored = json.loads(db.execute("SELECT payload FROM shared_settings WHERE key=?", (PLAN_KEY,)).fetchone()[0])
    changed = datetime.fromisoformat(stored["catch_up_since"])
    assert changed > baseline + timedelta(days=1)
    # 禁用后 catch_up_since 移除；启用后重新建立当前基线。
    assert client.put(
        "backup-plan", json=_plan_payload(client, enabled=False), headers=headers()
    ).status_code == 200
    with sqlite3.connect(tmp_path / "test.db") as db:
        stored = json.loads(db.execute("SELECT payload FROM shared_settings WHERE key=?", (PLAN_KEY,)).fetchone()[0])
    assert "catch_up_since" not in stored and stored["enabled"] is False
    assert client.put(
        "backup-plan", json=_plan_payload(client, enabled=True), headers=headers()
    ).status_code == 200
    with sqlite3.connect(tmp_path / "test.db") as db:
        stored = json.loads(db.execute("SELECT payload FROM shared_settings WHERE key=?", (PLAN_KEY,)).fetchone()[0])
    assert "catch_up_since" in stored
    # 补偿降为 0 时移除基线。
    assert client.put(
        "backup-plan", json=_plan_payload(client, catch_up_minutes=0), headers=headers()
    ).status_code == 200
    with sqlite3.connect(tmp_path / "test.db") as db:
        stored = json.loads(db.execute("SELECT payload FROM shared_settings WHERE key=?", (PLAN_KEY,)).fetchone()[0])
    assert "catch_up_since" not in stored
    # API 不暴露内部 interval_anchor / catch_up_since。
    view = client.get("backup-plan").json()["data"]
    assert "catch_up_since" not in view and "interval_anchor" not in view


def test_backup_trigger_respects_single_scheduled_inflight_restore_and_queue_backlog(
    client, tmp_path
) -> None:
    """同槽去重与在途限制：仅 scheduled 备份占位；恢复在途阻止；队列满返回不误标已执行。"""
    from app.services import backup_plan
    from app.services.tasks import MAX_BACKLOG

    assert MAX_BACKLOG == 100
    _create_site(client, "backlog-site")
    assert client.put(
        "backup-plan",
        json=_plan_payload(client, time="03:00", catch_up_minutes=15),
        headers=headers(),
    ).status_code == 200
    # 已有手动 queued 备份不阻止自动备份；自动备份存在则阻止第二项。
    manual = client.post("tasks/backup", json={"scope": "full"}, headers=headers())
    assert manual.status_code == 202
    import json

    from app.repositories.backup_plan import PLAN_KEY

    with sqlite3.connect(tmp_path / "test.db") as db:
        stored = json.loads(
            db.execute("SELECT payload FROM shared_settings WHERE key=?", (PLAN_KEY,)).fetchone()[0]
        )
        stored["catch_up_since"] = "2026-12-21T16:00:00+00:00"
        db.execute("UPDATE shared_settings SET payload=? WHERE key=?", (json.dumps(stored), PLAN_KEY))
    slot = datetime(2026, 12, 22, 3, 3, tzinfo=BUSINESS_ZONE)
    assert client.portal.call(backup_plan.trigger_due, slot) is True
    scheduled = client.get("tasks?kind=backup&origin=scheduled").json()["data"]
    assert scheduled["total"] == 1
    # 新的另一槽（改时间重置基线并等待下一日）由于 scheduled 仍在途不触发。
    assert client.put(
        "backup-plan", json=_plan_payload(client, time="03:05", catch_up_minutes=15), headers=headers()
    ).status_code == 200
    with sqlite3.connect(tmp_path / "test.db") as db:
        stored = json.loads(
            db.execute("SELECT payload FROM shared_settings WHERE key=?", (PLAN_KEY,)).fetchone()[0]
        )
        stored["catch_up_since"] = "2026-12-21T16:00:00+00:00"
        db.execute("UPDATE shared_settings SET payload=? WHERE key=?", (json.dumps(stored), PLAN_KEY))
    assert client.portal.call(backup_plan.trigger_due, datetime(2026, 12, 23, 3, 5, tzinfo=BUSINESS_ZONE)) is False
    assert client.get("tasks?kind=backup&origin=scheduled").json()["data"]["total"] == 1
    # 存在恢复任务在途阻止自动备份。
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute("UPDATE tasks SET status='succeeded', ended_at=? WHERE origin='scheduled'", (slot.isoformat(),))
        restore_id = str(uuid4())
        db.execute(
            "INSERT INTO tasks(id,kind,origin,status,version,created_at,total,succeeded,failed) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (restore_id, "restore", "manual", "running", 1, datetime.now(UTC).isoformat(), 1, 0, 0),
        )
    next_slot = datetime(2026, 12, 24, 3, 5, tzinfo=BUSINESS_ZONE)
    assert client.portal.call(backup_plan.trigger_due, next_slot) is False
    # 清理恢复任务与手动备份，写入 100 个未结束任务：入队上限阻止自动备份，且同槽不标记执行。
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute("DELETE FROM tasks")
    _seed_pending_backups(client, tmp_path, MAX_BACKLOG)
    # 与 task_plans._trigger_slot 一致：队列满时应返回 False，而不是让 Conflict 逸出。
    try:
        queued = client.portal.call(backup_plan.trigger_due, next_slot)
    except Exception as error:  # noqa: BLE001 - 保留开发方修复前缺陷的明确失败证据
        assert getattr(error, "args", None) and error.args[0] == "TASK_QUEUE_FULL"
        pytest.fail("备份计划在队列满时抛出 TASK_QUEUE_FULL，未像 task_plans 一样返回 False")
    assert queued is False
    assert client.get("tasks?kind=backup").json()["data"]["total"] == 0
    # 释放一个名额后，同槽可触发一次；再次触发仍去重。
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute(
            "UPDATE tasks SET status='succeeded', ended_at=? WHERE id=(SELECT id FROM tasks LIMIT 1)",
            (next_slot.isoformat(),),
        )
    assert client.portal.call(backup_plan.trigger_due, next_slot) is True
    assert client.get("tasks?kind=backup").json()["data"]["total"] == 1
    assert client.portal.call(backup_plan.trigger_due, next_slot) is False
    assert client.get("tasks?kind=backup").json()["data"]["total"] == 1


def test_backup_plan_cron_and_interval_api_trigger_and_invalid_keeps_original(client) -> None:
    """API 接受 Cron（内置可用）、周/月/间隔；非法 Cron 返回 422 INVALID_CRON 且不改原计划。"""
    from app.core.cron import cron_available
    from app.services import backup_plan

    assert cron_available() is True
    current = client.get("backup-plan").json()["data"]
    assert current["cron_available"] is True
    valid = client.put(
        "backup-plan",
        json=_plan_payload(client, frequency="cron", cron_expression="15,45 8-10/2 * * mon,wed,fri"),
        headers=headers(),
    )
    assert valid.status_code == 200, valid.text
    view = client.get("backup-plan").json()["data"]
    assert view["frequency"] == "cron" and view["cron_expression"] == "15,45 8-10/2 * * mon,wed,fri"
    assert view["next_run"] and view["next_run"].endswith("+08:00")
    # 四段表达式在请求模型层被拒绝为 422 INVALID_INPUT；五段但越界/0 步长/倒序范围由服务解析返回 422 INVALID_CRON。
    short = client.put(
        "backup-plan",
        json=_plan_payload(client, frequency="cron", cron_expression="0 3 * *"),
        headers=headers(),
    )
    assert short.status_code == 422 and short.json()["code"] == "INVALID_INPUT"
    for expression in ("60 3 * * *", "0 24 * * *", "*/0 * * * *", "0 3 20-10 * *"):
        response = client.put(
            "backup-plan",
            json=_plan_payload(client, frequency="cron", cron_expression=expression),
            headers=headers(),
        )
        assert response.status_code == 422 and response.json()["code"] == "INVALID_CRON", (expression, response.text)
    assert client.get("backup-plan").json()["data"]["version"] == view["version"]
    # 无匹配日（2 月 31 日）解析有效但无执行时刻，保存拒绝。
    impossible = client.put(
        "backup-plan",
        json=_plan_payload(client, frequency="cron", cron_expression="0 3 31 2 *"),
        headers=headers(),
    )
    assert impossible.status_code == 422 and impossible.json()["code"] == "INVALID_CRON"
    # 星期 0 与 7 均周日：2026-12-06 是周日。
    for weekday in ("0", "7"):
        saved = client.put(
            "backup-plan",
            json=_plan_payload(client, frequency="cron", cron_expression=f"0 3 * * {weekday}"),
            headers=headers(),
        )
        assert saved.status_code == 200, (weekday, saved.text)
    # 配置 interval 后，trigger_due 使用服务器 anchor；past 早于 anchor 不触发。
    interval = client.put(
        "backup-plan",
        json=_plan_payload(client, frequency="interval", interval_minutes=5, catch_up_minutes=10),
        headers=headers(),
    )
    assert interval.status_code == 200, interval.text
    view = client.get("backup-plan").json()["data"]
    assert view["interval_minutes"] == 5 and view["next_run"].endswith("+08:00")
    assert "interval_anchor" not in view
    assert backup_plan.CHECK_SECONDS == 15
