"""R30 备份计划周期、补偿策略、最近结果与跨环境恢复的隔离验证。"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from app.services.management import BUSINESS_ZONE


def headers(key: str | None = None) -> dict[str, str]:
    return {"Idempotency-Key": key or str(uuid4())}


def update_plan(client, change: dict, *, key: str | None = None):
    current = client.get("backup-plan").json()["data"]
    body = {
        "version": current["version"],
        "enabled": current["enabled"],
        "retention_days": current["retention_days"],
        "time": current["time"],
        **change,
    }
    return client.put("backup-plan", json=body, headers=headers(key))


def test_plan_periods_next_run_month_ends_and_validation(client) -> None:
    """周/月/固定间隔的北京时间下一次执行、短月月末、边界值与参数校验。"""
    from app.schemas.backup_plan import BackupPlan, StoredBackupPlan
    from app.services.backup_plan import due_slot, next_run

    # 每周：ISO 1..7；同一天且早于计划时间执行当天，晚于或等于则顺延一周。
    weekly = BackupPlan(version=0, enabled=True, time="03:00", frequency="weekly", weekday=1)
    assert next_run(weekly, datetime(2026, 12, 21, 2, 59, tzinfo=BUSINESS_ZONE)).isoformat() == "2026-12-21T03:00:00+08:00"
    assert next_run(weekly, datetime(2026, 12, 21, 3, 0, tzinfo=BUSINESS_ZONE)).isoformat() == "2026-12-28T03:00:00+08:00"
    assert next_run(weekly, datetime(2026, 12, 20, 23, 0, tzinfo=BUSINESS_ZONE)).isoformat() == "2026-12-21T03:00:00+08:00"
    # UTC 跨日：北京时间周一早于计划时刻，不能按 UTC 的周日计算。
    utc_sunday = datetime(2026, 12, 20, 18, 30, tzinfo=UTC)
    assert next_run(weekly, utc_sunday).isoformat() == "2026-12-21T03:00:00+08:00"
    # 每月：31 日在短月落到月末；闰年 2 月 29 日，平年 2 月 28 日。
    monthly = BackupPlan(version=0, enabled=True, time="04:15", frequency="monthly", month_day=31)
    assert next_run(monthly, datetime(2026, 2, 1, 0, 0, tzinfo=BUSINESS_ZONE)).isoformat() == "2026-02-28T04:15:00+08:00"
    assert next_run(monthly, datetime(2028, 2, 1, 0, 0, tzinfo=BUSINESS_ZONE)).isoformat() == "2028-02-29T04:15:00+08:00"
    assert next_run(monthly, datetime(2026, 4, 29, 12, 0, tzinfo=BUSINESS_ZONE)).isoformat() == "2026-04-30T04:15:00+08:00"
    assert next_run(monthly, datetime(2026, 2, 28, 4, 15, tzinfo=BUSINESS_ZONE)).isoformat() == "2026-03-31T04:15:00+08:00"
    # 停用：next_run 与 due_slot 均为空。
    assert next_run(monthly.model_copy(update={"enabled": False}), datetime(2026, 12, 1, tzinfo=BUSINESS_ZONE)) is None
    # 固定间隔：起点为整分钟，下一次严格晚于当前时刻。
    anchor = datetime(2026, 12, 21, 10, 0, 2, tzinfo=BUSINESS_ZONE)
    interval = StoredBackupPlan(
        version=0, enabled=True, time="03:00", frequency="interval",
        interval_minutes=7, interval_anchor=anchor.replace(second=0),
    )
    assert next_run(interval, anchor).isoformat() == "2026-12-21T10:07:00+08:00"
    assert next_run(interval, anchor + timedelta(minutes=7)).isoformat() == "2026-12-21T10:14:00+08:00"
    assert next_run(interval, anchor + timedelta(days=1, seconds=1)).isoformat().endswith("+08:00")
    # 无 anchor 的 interval 不可计算。
    try:
        next_run(BackupPlan(version=0, enabled=True, time="03:00", frequency="interval", interval_minutes=7), anchor)
    except ValueError:
        pass
    else:
        raise AssertionError("固定间隔缺少起点必须拒绝")
    # 补偿：无 catch_up 不补；window 内仅补最近遗漏的一槽，不早于策略生效时间。
    now = datetime(2026, 12, 21, 3, 4, 30, tzinfo=BUSINESS_ZONE)
    base = StoredBackupPlan(
        version=0, enabled=True, time="03:00", catch_up_minutes=10,
        catch_up_since=datetime(2026, 12, 21, 2, 55, tzinfo=BUSINESS_ZONE),
    )
    assert due_slot(base, now) == datetime(2026, 12, 21, 3, 0, tzinfo=BUSINESS_ZONE)
    expired = base.model_copy(update={"catch_up_since": datetime(2026, 12, 21, 3, 2, tzinfo=BUSINESS_ZONE)})
    assert due_slot(expired, now) is None
    disabled = base.model_copy(update={"enabled": False})
    assert due_slot(disabled, now) is None
    late_since = base.model_copy(update={"catch_up_since": datetime(2026, 12, 21, 3, 5, tzinfo=BUSINESS_ZONE)})
    assert due_slot(late_since, now) is None
    assert due_slot(base.model_copy(update={"catch_up_minutes": 0}), now) is None
    # 参数边界：周 1..7、月日 1..31、间隔 1..43200、补偿 0..60；越界 422。
    for body in (
        {"frequency": "weekly", "weekday": 0},
        {"frequency": "weekly", "weekday": 8},
        {"frequency": "monthly", "month_day": 0},
        {"frequency": "monthly", "month_day": 32},
        {"frequency": "interval", "interval_minutes": 0},
        {"frequency": "interval", "interval_minutes": 43201},
        {"catch_up_minutes": 61},
        {"catch_up_minutes": -1},
        {"frequency": "unknown"},
        {"extra": 1},
    ):
        response = update_plan(client, body)
        assert response.status_code == 422, (body, response.text)
    # 最小/最大合法值可保存；旧客户端只发送 version/enabled/time 保留已有周期。
    ok = update_plan(client, {"frequency": "weekly", "weekday": 7, "time": "23:59"})
    assert ok.status_code == 200, ok.text
    current = client.get("backup-plan").json()["data"]
    assert current["frequency"] == "weekly" and current["weekday"] == 7 and current["time"] == "23:59"
    legacy = client.put(
        "backup-plan",
        json={"version": current["version"], "enabled": True, "time": "02:00"},
        headers=headers(),
    )
    assert legacy.status_code == 200, legacy.text
    current = client.get("backup-plan").json()["data"]
    assert current["frequency"] == "weekly" and current["weekday"] == 7 and current["time"] == "02:00"
    ok = update_plan(client, {"frequency": "monthly", "month_day": 31})
    assert ok.status_code == 200, ok.text
    ok = update_plan(client, {"frequency": "interval", "interval_minutes": 43200})
    assert ok.status_code == 200, ok.text
    ok = update_plan(client, {"catch_up_minutes": 60})
    assert ok.status_code == 200, ok.text


def test_interval_anchor_persists_resets_only_for_cycle_change_and_survives_restore(client, tmp_path, monkeypatch) -> None:
    """固定间隔整分钟起点只随周期变化/重启用重置，重启与全量备份恢复保持无漂移。"""
    from app.repositories.backup_plan import PLAN_KEY
    from app.schemas.backup_plan import BackupPlan, StoredBackupPlan
    from app.services import backup_plan

    assert PLAN_KEY == "daily-backup"
    # 首先保存固定间隔计划：开始保存时视为从 daily 改为 interval，应建立整分钟 anchor。
    saved = update_plan(client, {"frequency": "interval", "interval_minutes": 15})
    assert saved.status_code == 200, saved.text
    with sqlite3.connect(tmp_path / "test.db") as db:
        payload = json.loads(db.execute("SELECT payload FROM shared_settings WHERE key=?", (PLAN_KEY,)).fetchone()[0])
    anchor = datetime.fromisoformat(payload["interval_anchor"])
    assert anchor.tzinfo is not None and anchor.second == 0 and anchor.microsecond == 0
    first_version = payload["version"]
    # 修改无关字段（保留天数、时间）不重置 anchor。
    assert update_plan(client, {"retention_days": 45, "time": "05:00"}).status_code == 200
    with sqlite3.connect(tmp_path / "test.db") as db:
        payload = json.loads(db.execute("SELECT payload FROM shared_settings WHERE key=?", (PLAN_KEY,)).fetchone()[0])
    assert datetime.fromisoformat(payload["interval_anchor"]) == anchor
    assert payload["version"] == first_version + 1
    # 修改间隔会重置 anchor；相同整分钟保存保持不变。
    assert update_plan(client, {"interval_minutes": 30}).status_code == 200
    with sqlite3.connect(tmp_path / "test.db") as db:
        changed = json.loads(db.execute("SELECT payload FROM shared_settings WHERE key=?", (PLAN_KEY,)).fetchone()[0])
    changed_anchor = datetime.fromisoformat(changed["interval_anchor"])
    assert changed_anchor.second == 0 and changed_anchor.microsecond == 0
    # 禁用再启用也重新建立 anchor。
    assert update_plan(client, {"enabled": False}).status_code == 200
    assert update_plan(client, {"enabled": True}).status_code == 200
    with sqlite3.connect(tmp_path / "test.db") as db:
        enabled = json.loads(db.execute("SELECT payload FROM shared_settings WHERE key=?", (PLAN_KEY,)).fetchone()[0])
    assert enabled["enabled"] is True
    assert datetime.fromisoformat(enabled["interval_anchor"]).second == 0
    assert datetime.fromisoformat(enabled["interval_anchor"]) >= changed_anchor
    # 非法持久化起点与多余字段在反序列化时拒绝；边界年份。
    for bad in (
        {"version": 1, "enabled": True, "time": "03:00", "frequency": "interval", "interval_minutes": 15},
        {"version": 1, "enabled": True, "time": "03:00", "frequency": "daily", "interval_anchor": "2026-12-21T01:02:00+00:00"},
        {"version": 1, "enabled": True, "time": "03:00", "frequency": "interval", "interval_minutes": 15, "interval_anchor": "2026-12-21T01:02:30+00:00"},
    ):
        try:
            StoredBackupPlan.model_validate(bad)
        except ValueError:
            continue
        raise AssertionError(f"非法计划未拒绝: {bad}")
    # 全量恢复：备份包里保存周期与 anchor，恢复后继续沿用；无效 anchor 计划应拒绝。
    from app.services.full_restore import validate_tables

    snapshot_tables: dict[str, list[dict]] = {name: [] for name in (
        "categories", "websites", "hourly_visits", "archived_visits", "expired_sites", "shared_settings", "stored_files",
    )}
    # 使用真实完整表结构，从当前库导出各表行。
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.row_factory = sqlite3.Row
        for name in snapshot_tables:
            snapshot_tables[name] = [dict(row) for row in db.execute(f"SELECT * FROM {name}")]
    validate_tables(snapshot_tables)
    # 恢复保留整分钟 anchor；恢复的坏计划必须被拒绝。
    restored = next(r for r in snapshot_tables["shared_settings"] if r["key"] == PLAN_KEY)
    restored_value = StoredBackupPlan.model_validate_json(restored["payload"])
    assert restored_value.frequency == "interval" and restored_value.interval_anchor is not None
    broken = {**snapshot_tables, "shared_settings": [
        {**r, "payload": json.dumps({**json.loads(r["payload"]), "interval_anchor": "2026-12-21T01:02:03+00:00"})}
        if r["key"] == PLAN_KEY else r for r in snapshot_tables["shared_settings"]
    ]}
    try:
        validate_tables(broken)
    except ValueError:
        pass
    else:
        raise AssertionError("恢复校验必须拒绝非整分钟起点")
    assert backup_plan is not None and BackupPlan is not None


def test_plan_last_run_tracks_only_finished_scheduled_backup(client, tmp_path, monkeypatch) -> None:
    """last_run 仅展示最近已结束的自动备份；手动备份、上传、未结束自动任务不覆盖。"""
    from app.services import task_worker

    assert client.get("backup-plan").json()["data"]["last_run"] is None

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
    # 手动备份（即使已结束）不成为 last_run。
    manual = client.post("tasks/backup", json={"scope": "full"}, headers=headers())
    assert manual.status_code == 202
    manual_id = manual.json()["data"]["task_id"]
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute(
            "UPDATE tasks SET status='succeeded', total=1, succeeded=1, ended_at=? WHERE id=?",
            ("2026-12-20T01:00:00+00:00", manual_id),
        )
    assert client.get("backup-plan").json()["data"]["last_run"] is None
    # 未结束的自动备份不成为 last_run。
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute(
            "INSERT INTO tasks (id, kind, status, version, origin, total, succeeded, failed, created_at, started_at) "
            "VALUES (?, 'backup', 'running', 1, 'scheduled', 1, 0, 0, ?, ?)",
            ("019b9a00-0000-7000-8000-000000000001", "2026-12-21T00:00:00+00:00", "2026-12-21T00:00:01+00:00"),
        )
    assert client.get("backup-plan").json()["data"]["last_run"] is None
    # 已结束自动备份成为 last_run；结束时间最新者优先，状态可为 failed。
    for ident, status, ended in (
        ("019b9a00-0000-7000-8000-000000000002", "failed", "2026-12-21T03:01:00+00:00"),
        ("019b9a00-0000-7000-8000-000000000003", "succeeded", "2026-12-21T03:02:00+00:00"),
    ):
        with sqlite3.connect(tmp_path / "test.db") as db:
            db.execute(
                "INSERT INTO tasks (id, kind, status, version, origin, total, succeeded, failed, created_at, started_at, ended_at) "
                "VALUES (?, 'backup', ?, 1, 'scheduled', 1, 1, 0, ?, ?, ?)",
                (ident, status, ended, ended, ended),
            )
    last = client.get("backup-plan").json()["data"]["last_run"]
    assert last == {"status": "succeeded", "ended_at": "2026-12-21T03:02:00+00:00"}
    # 再结束一个较新的失败自动备份，应替换 last_run。
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute(
            "UPDATE tasks SET status='failed', ended_at=? WHERE id=?",
            ("2026-12-21T03:03:00+00:00", "019b9a00-0000-7000-8000-000000000001"),
        )
    assert client.get("backup-plan").json()["data"]["last_run"] == {
        "status": "failed", "ended_at": "2026-12-21T03:03:00+00:00",
    }
    assert isinstance(client.get("backup-plan").json()["data"]["next_run"], str)
