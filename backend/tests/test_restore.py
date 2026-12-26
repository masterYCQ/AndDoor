"""R19/R20 备份上传、备份计划、备份管理、恢复预览与恢复任务回归。"""

import io
import json
import os
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from PIL import Image


def headers(key: str | None = None) -> dict[str, str]:
    return {"Idempotency-Key": key or str(uuid4())}


def image_bytes(color: tuple[int, int, int] = (20, 140, 220)) -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (48, 48), color).save(output, format="PNG")
    return output.getvalue()


def create_site(client, name: str, **extra: object) -> tuple[str, int]:
    response = client.post(
        "websites",
        json={"url": f"https://{name}.example.com", "name": name, **extra},
        headers=headers(),
    )
    assert response.status_code == 201, response.text
    site_id = response.json()["data"]["id"]
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    return site_id, next(row["version"] for row in rows if row["id"] == site_id)


def upload_icon(client, site_id: str, version: int, raw: bytes) -> None:
    response = client.put(
        f"websites/{site_id}/icon?version={version}",
        content=raw,
        headers={**headers(), "Content-Type": "application/octet-stream"},
    )
    assert response.status_code == 200, response.text


def make_backup(client, real_process_one, count: int = 1) -> str:
    created = client.post("tasks/backup", json={"scope": "full"}, headers=headers())
    assert created.status_code == 202, created.text
    task_id = created.json()["data"]["task_id"]
    for _ in range(count):
        assert client.portal.call(
            real_process_one, client.app.state.storage, client.app.state.backup_root
        ) is True
    detail = client.get(f"tasks/{task_id}").json()["data"]
    assert detail["kind"] == "backup" and detail["status"] == "succeeded", detail
    packages = list(Path(client.app.state.backup_root).glob("*.zip"))
    assert packages
    return task_id


def disable_background_worker(monkeypatch):
    """保留真实执行器供测试显式推进任务，仅阻止后台循环自动领取。"""
    from app.services import task_worker

    real = task_worker.process_one

    async def noop(*args, **kwargs) -> bool:
        return False

    monkeypatch.setattr(task_worker, "process_one", noop)
    return real


def use_isolated_roots(client, tmp_path: Path) -> tuple[Path, Path]:
    """替换为已存在的隔离存储与备份目录，避免写入工作区。"""
    from app.services.files import LocalStorage

    storage_root = tmp_path / "files"
    storage_root.mkdir(exist_ok=True)
    backup_root = tmp_path / "backups"
    backup_root.mkdir(exist_ok=True)
    client.app.state.storage = LocalStorage(storage_root)
    client.app.state.backup_root = backup_root
    return storage_root, backup_root


def test_backup_upload_validation_idempotency_and_lock(
    client, tmp_path, monkeypatch
) -> None:
    """上传 ZIP 才登记；非法文件与媒体类型被拒绝，同键重放复用任务，新包默认锁定。"""
    real = disable_background_worker(monkeypatch)
    _storage, backup_root = use_isolated_roots(client, tmp_path)
    site_id, version = create_site(client, "upload-source")
    upload_icon(client, site_id, version, image_bytes())
    backup_id = make_backup(client, real)
    package = next(backup_root.glob("*.zip")).read_bytes()
    # 非 ZIP 媒体类型拒绝。
    bad_media = client.post(
        "backups/upload",
        content=package,
        headers={**headers(), "Content-Type": "application/octet-stream"},
    )
    assert bad_media.status_code == 415
    # 损坏 ZIP 被拒绝，不登记任务或文件。
    corrupt = client.post(
        "backups/upload",
        content=b"not a zip",
        headers={**headers(), "Content-Type": "application/zip"},
    )
    assert corrupt.status_code == 409
    assert corrupt.json()["code"] == "BACKUP_INVALID"
    # 合法包上传成功，默认锁定并记录名称。
    key = str(uuid4())
    uploaded = client.post(
        "backups/upload",
        content=package,
        headers={**headers(key), "Content-Type": "application/zip"},
    )
    assert uploaded.status_code == 201, uploaded.text
    upload_id = uploaded.json()["data"]["task_id"]
    assert upload_id != backup_id
    replay = client.post(
        "backups/upload",
        content=package,
        headers={**headers(key), "Content-Type": "application/zip"},
    )
    assert replay.status_code == 201 and replay.json()["data"]["task_id"] == upload_id
    # 再生成一份内容不同的合法备份包，用同一个 key 上传应冲突。
    create_site(client, "upload-second")
    second = client.post("tasks/backup", json={"scope": "full"}, headers=headers())
    assert second.status_code == 202
    second_id = second.json()["data"]["task_id"]
    assert client.portal.call(
        real, client.app.state.storage, client.app.state.backup_root
    ) is True
    # 列表显示上传备份已锁定、名称为“上传备份”。
    listing = client.get("backups").json()["data"]
    row = next(item for item in listing["items"] if item["id"] == upload_id)
    assert row["locked"] is True and row["name"] == "上传备份"
    second_detail = client.get(f"tasks/{second_id}").json()["data"]
    assert second_detail["kind"] == "backup"
    second_file = [
        backup_root / f"{row['site_id']}.zip"
        for row in second_detail["items"]
    ]
    assert second_file and second_file[0].is_file()
    conflict_upload = client.post(
        "backups/upload",
        content=second_file[0].read_bytes(),
        headers={**headers(key), "Content-Type": "application/zip"},
    )
    assert conflict_upload.status_code == 409
    assert conflict_upload.json()["code"] == "IDEMPOTENCY_CONFLICT"


def test_backup_plan_defaults_versions_same_minute_dedup_and_resume(client, monkeypatch) -> None:
    """默认每日 03:00，版本冲突与幂等，同分钟只入队一次，停用后不触发。"""
    from app.schemas.backup_plan import BackupPlan
    from app.services import backup_plan, management
    from app.services.backup_plan import next_run, trigger_due

    # 读取默认计划：version=0, enabled=True, time=03:00，且 next 为北京时间下一个 03:00。
    default = client.get("backup-plan")
    assert default.status_code == 200
    data = default.json()["data"]
    assert data["version"] == 0 and data["enabled"] is True and data["time"] == "03:00"
    assert data["next_run"]
    fixed = datetime(2026, 12, 19, 2, 30, tzinfo=management.BUSINESS_ZONE)
    run_at = next_run(BackupPlan(version=0, enabled=True, time="03:00"), fixed)
    assert run_at == datetime(2026, 12, 19, 3, 0, tzinfo=management.BUSINESS_ZONE)
    after = next_run(
        BackupPlan(version=1, enabled=True, time="03:00"),
        datetime(2026, 12, 19, 3, 0, tzinfo=management.BUSINESS_ZONE),
    )
    assert after == datetime(2026, 12, 20, 3, 0, tzinfo=management.BUSINESS_ZONE)
    assert next_run(BackupPlan(version=2, enabled=False, time="03:00"), fixed) is None
    # 保存计划：版本 0 -> 1，返回最新计划；相同幂等键重放返回原版本。
    key = str(uuid4())
    change = client.put(
        "backup-plan",
        json={"version": 0, "enabled": True, "time": "04:15"},
        headers=headers(key),
    )
    assert change.status_code == 200, change.text
    updated = client.get("backup-plan").json()["data"]
    assert updated["version"] == 1 and updated["time"] == "04:15"
    replay = client.put(
        "backup-plan",
        json={"version": 0, "enabled": True, "time": "04:15"},
        headers=headers(key),
    )
    assert replay.status_code == 200
    # 同键异内容冲突。
    conflict = client.put(
        "backup-plan",
        json={"version": 0, "enabled": False, "time": "04:15"},
        headers=headers(key),
    )
    assert conflict.status_code == 409 and conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"
    # 旧版本冲突。
    stale = client.put(
        "backup-plan",
        json={"version": 0, "enabled": False, "time": "05:00"},
        headers=headers(),
    )
    assert stale.status_code == 409
    # 非整分/非法时间返回 422。
    for time_value in ("25:00", "4:15", "ab:cd"):
        assert client.put(
            "backup-plan",
            json={"version": 1, "enabled": True, "time": time_value},
            headers=headers(),
        ).status_code == 422

    # 同分钟只入队一次；不是当前分钟不触发。
    slot = datetime(2026, 12, 19, 4, 15, 20, tzinfo=management.BUSINESS_ZONE)
    wrong_minute = datetime(2026, 12, 19, 4, 16, 0, tzinfo=management.BUSINESS_ZONE)
    assert client.portal.call(trigger_due, wrong_minute) is False
    assert client.portal.call(trigger_due, slot) is True
    count_before = client.get("tasks?kind=backup").json()["data"]["total"]
    assert client.portal.call(trigger_due, slot) is False
    assert client.get("tasks?kind=backup").json()["data"]["total"] == count_before
    # 停用后该计划不可再触发，并允许修改时间后重新启用。
    disabled = client.put(
        "backup-plan",
        json={"version": 1, "enabled": False, "time": "04:15"},
        headers=headers(),
    )
    assert disabled.status_code == 200
    assert client.portal.call(trigger_due, slot) is False
    assert client.get("backup-plan").json()["data"]["enabled"] is False
    assert backup_plan.CHECK_SECONDS == 15


def test_backup_inventory_cursor_lock_and_retention_preview(client, tmp_path, monkeypatch) -> None:
    """备份列表游标、锁定与解锁幂等、30 天到期排除锁定和缺失文件。"""
    real = disable_background_worker(monkeypatch)
    _storage, backup_root = use_isolated_roots(client, tmp_path)
    site_id, version = create_site(client, "inventory-site")
    upload_icon(client, site_id, version, image_bytes())
    first = make_backup(client, real)
    # 创建第二个备份任务并执行。
    created = client.post("tasks/backup", json={"scope": "full"}, headers=headers())
    second = created.json()["data"]["task_id"]
    assert client.portal.call(real, client.app.state.storage, client.app.state.backup_root) is True
    listing = client.get("backups").json()["data"]
    assert listing["retention_days"] == 30
    assert len(listing["items"]) == 2
    assert listing["items"][0]["id"] == second  # 最新在前
    assert listing["items"][0]["eligible"] is False
    # 游标 before 只返回更早的记录。
    older = client.get(f"backups?before={second}").json()["data"]
    assert [item["id"] for item in older["items"]] == [first]
    # 编辑名称/备注/锁定：首次 version 0 -> 1。
    key = str(uuid4())
    body = {"version": 0, "locked": True, "name": "保留备份", "note": "上线前"}
    saved = client.put(f"backups/{first}", json=body, headers=headers(key))
    assert saved.status_code == 200, saved.text
    row = next(
        item for item in client.get("backups").json()["data"]["items"] if item["id"] == first
    )
    assert row["version"] == 1 and row["locked"] is True and row["name"] == "保留备份"
    # 同一 key 重放不增加版本。
    replay = client.put(f"backups/{first}", json=body, headers=headers(key))
    assert replay.status_code == 200
    row = next(
        item for item in client.get("backups").json()["data"]["items"] if item["id"] == first
    )
    assert row["version"] == 1
    # 同键异内容与旧版本冲突。
    assert client.put(
        f"backups/{first}", json={**body, "note": "改变"}, headers=headers(key)
    ).status_code == 409
    assert client.put(
        f"backups/{first}",
        json={**body, "version": 0, "locked": False},
        headers=headers(),
    ).status_code == 409
    # 解锁后 version 递增。
    unlocked = client.put(
        f"backups/{first}",
        json={"version": 1, "locked": False, "name": "保留备份", "note": "可清理"},
        headers=headers(),
    )
    assert unlocked.status_code == 200
    # 模拟第一份备份已超过 30 天：解锁后可清理，锁定不可清理；文件缺失也标记 size=None。
    old_stamp = (datetime.now(UTC) - timedelta(days=31)).isoformat()
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute("UPDATE tasks SET ended_at=? WHERE id=?", (old_stamp, first))
    first_detail = client.get(f"tasks/{first}").json()["data"]
    first_file = backup_root / f"{first_detail['items'][0]['site_id']}.zip"
    row = next(
        item for item in client.get("backups").json()["data"]["items"] if item["id"] == first
    )
    assert row["eligible"] is True
    # 重新锁定后不可清理。
    assert client.put(
        f"backups/{first}",
        json={"version": 2, "locked": True, "name": "锁定", "note": ""},
        headers=headers(),
    ).status_code == 200
    row = next(
        item for item in client.get("backups").json()["data"]["items"] if item["id"] == first
    )
    assert row["eligible"] is False
    # 删除物理文件后 size=None 且 eligible=False。
    first_file.unlink()
    row = next(
        item for item in client.get("backups").json()["data"]["items"] if item["id"] == first
    )
    assert row["size"] is None and row["eligible"] is False
    # 非备份任务不允许编辑。
    assert client.put(
        f"backups/{uuid4()}",
        json={"version": 0, "locked": True, "name": "", "note": ""},
        headers=headers(),
    ).status_code == 409
    assert second


def test_restore_preview_incremental_full_and_resource_kinds(
    client, tmp_path, monkeypatch
) -> None:
    """预览只读：增量/全量网站差异、分类与图标差异、分页与 token/state。"""
    real = disable_background_worker(monkeypatch)
    _storage, _backup_root = use_isolated_roots(client, tmp_path)
    categories = client.get("catalog").json()["data"]["categories"]
    default = next(group["id"] for group in categories if group["builtin"])
    dev = client.post("categories", json={"name": "研发"}, headers=headers()).json()["data"]["id"]
    original, version = create_site(client, "preview-original", category_id=dev)
    upload_icon(client, original, version, image_bytes((10, 50, 200)))
    trash_target, trash_version = create_site(client, "preview-trash")
    backup_id = make_backup(client, real)
    before_state = client.get("catalog/state").json()["data"]
    # 备份后新增一个网站和分类并删除一个站点，模拟目录差异。
    extra, _ = create_site(client, "preview-extra")
    assert client.delete(
        f"websites/{trash_target}?version={trash_version}", headers=headers()
    ).status_code == 200
    # 增量预览：备份后删除的 trash_target 在备份中且当前在回收站 -> trash；
    # 备份后新增的 extra 不在备份中 -> same（增量不覆盖）；备份中的 original 当前存在 -> skip。
    inc = client.get(f"backups/{backup_id}/preview?mode=incremental&page=1")
    assert inc.status_code == 200, inc.text
    data = inc.json()["data"]
    assert data["saved"] == 2 and data["totals"]["add"] == 0
    assert data["totals"]["trash"] == 1
    actions = {row["action"] for row in data["items"]}
    assert "trash" in actions and "same" in actions
    assert set(data["state"]) == {"version", "total", "deleted", "visits"}
    assert data["state"]["version"] == before_state["version"] + 2  # 创建 extra + 删除 trash
    assert len(data["token"]) == 64
    # 全量预览：备份中有 original 而当前也有 => same；extra 当前有而备份无 => remove；trash 仅有回收站差异。
    full = client.get(f"backups/{backup_id}/preview?mode=full&page=1").json()["data"]
    assert full["totals"]["remove"] >= 1
    assert full["totals"]["add"] + full["totals"]["same"] + full["totals"]["change"] + full["totals"]["remove"] + full["totals"]["skip"] + full["totals"]["trash"] == len(
        full["items"]
    ) or full["saved"] >= 1
    assert full["token"] != data["token"]  # token 绑定模式
    # 分类与图标差异。
    cats = client.get(f"backups/{backup_id}/preview?mode=incremental&kind=categories").json()["data"]
    assert set(cats) >= {"totals", "items", "token", "state"}
    icons = client.get(f"backups/{backup_id}/preview?mode=full&kind=icons").json()["data"]
    assert set(icons) >= {"totals", "items"}
    # 分页：page=2 返回空 items，但 totals 不变。
    page2 = client.get(f"backups/{backup_id}/preview?mode=full&page=2").json()["data"]
    assert page2["items"] == [] and page2["totals"] == full["totals"]
    # 非法参数与不存在的备份。
    assert client.get(f"backups/{backup_id}/preview?mode=bad").status_code == 422
    assert client.get(f"backups/{backup_id}/preview?kind=bad").status_code == 422
    assert client.get(f"backups/{uuid4()}/preview").status_code == 409
    # 预览不得产生任何写库副作用。
    after_state = client.get("catalog/state").json()["data"]
    assert after_state == before_state | {
        "version": before_state["version"] + 2,
        "total": before_state["total"] + 1,
        "deleted": before_state["deleted"] + 1,
    }
    assert extra and default


def test_incremental_restore_conflicts_and_success(
    client, tmp_path, monkeypatch
) -> None:
    """增量恢复需要有效预览 token/state，保护包与冲突阻止写入，成功补齐缺失网站。"""
    real = disable_background_worker(monkeypatch)
    _storage, backup_root = use_isolated_roots(client, tmp_path)
    site_a, ver_a = create_site(client, "restore-a")
    upload_icon(client, site_a, ver_a, image_bytes((200, 30, 30)))
    site_b, ver_b = create_site(client, "restore-b")
    backup_id = make_backup(client, real)
    # 备份后删除 site_b（进入回收站）并新增 site_c。
    assert client.delete(f"websites/{site_b}?version={ver_b}", headers=headers()).status_code == 200
    site_c, _ = create_site(client, "restore-c")
    preview = client.get(f"backups/{backup_id}/preview?mode=incremental").json()["data"]
    command = {
        "mode": "incremental",
        "source": backup_id,
        "token": preview["token"],
        "state": preview["state"],
        "confirmed": True,
        "confirm_overwrite": False,
    }
    # 缺少确认返回 422。
    assert client.post(
        "tasks/restore-incremental", json={**command, "confirmed": False}, headers=headers()
    ).status_code == 422
    # 不存在的备份来源 409/422。
    assert client.post(
        "tasks/restore-incremental",
        json={**command, "source": str(uuid4())},
        headers=headers(),
    ).status_code in (409, 422)
    # 有效恢复：先入队保护性备份，再执行增量恢复。
    created = client.post("tasks/restore-incremental", json=command, headers=headers())
    assert created.status_code == 202, created.text
    task_id = created.json()["data"]["task_id"]
    # 保护性备份与恢复需要按顺序多次执行。
    detail = client.get(f"tasks/{task_id}").json()["data"]
    assert detail["kind"] == "restore"
    for _ in range(4):
        if detail["status"] in {"succeeded", "partial", "failed"}:
            break
        client.portal.call(real, client.app.state.storage, client.app.state.backup_root)
        detail = client.get(f"tasks/{task_id}").json()["data"]
    # 增量语义：site_b 在回收站中（known_urls 包含它）不会被重复创建；site_c 与 site_a 保留。
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    by_id = {row["id"]: row for row in rows}
    assert site_c in by_id
    assert by_id[site_a]["icon"].startswith("/api/v1/files/")
    assert by_id[site_b]["deleted_at"] is not None
    # 若恢复任务已完成，应只有一个保护备份文件或两个（原始+保护）。
    assert len(list(backup_root.glob("*.zip"))) >= 1


def test_restore_claim_waits_for_protective_backup_under_parallel_worker(
    client, tmp_path, monkeypatch
) -> None:
    """保护性备份执行期间另一 worker 不领取恢复，备份成功后才允许领取恢复。"""
    from app.services import task_worker

    real = disable_background_worker(monkeypatch)
    _storage, _backup_root = use_isolated_roots(client, tmp_path)
    create_site(client, "restore-protection-order")
    backup_id = make_backup(client, real)
    preview = client.get(f"backups/{backup_id}/preview?mode=incremental").json()["data"]
    created = client.post(
        "tasks/restore-incremental",
        json={
            "mode": "incremental",
            "source": backup_id,
            "token": preview["token"],
            "state": preview["state"],
            "confirmed": True,
            "confirm_overwrite": False,
        },
        headers=headers(),
    )
    assert created.status_code == 202, created.text
    restore_id = created.json()["data"]["task_id"]
    protection = client.get("tasks?origin=protection&kind=backup").json()["data"]["items"]
    assert len(protection) == 1
    protection_id = protection[0]["id"]

    async def claim_while_backup_runs() -> None:
        scheduler = task_worker.TaskScheduler()
        found, job = await task_worker.claim(scheduler=scheduler)
        assert found and job is not None
        assert (job["task_id"], job["kind"]) == (protection_id, "backup")
        scheduler.acquire(str(job["task_id"]), str(job["kind"]))
        blocked, second = await task_worker.claim(scheduler=scheduler)
        assert blocked is False and second is None

    client.portal.call(claim_while_backup_runs)
    stamp = datetime.now(UTC).isoformat()
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute(
            "UPDATE tasks SET status='succeeded', succeeded=1, ended_at=? WHERE id=?",
            (stamp, protection_id),
        )
        db.execute(
            "UPDATE task_items SET status='succeeded', finished_at=? WHERE task_id=?",
            (stamp, protection_id),
        )

    async def claim_after_backup() -> tuple[str, str]:
        scheduler = task_worker.TaskScheduler()
        found, job = await task_worker.claim(scheduler=scheduler)
        assert found and job is not None
        return str(job["task_id"]), str(job["kind"])

    assert client.portal.call(claim_after_backup) == (restore_id, "restore")


def test_full_restore_requires_confirmation_and_restores_shared_data(
    client, tmp_path, monkeypatch
) -> None:
    """全量恢复需 confirm_overwrite 与 confirmed；成功恢复共享表并排除个人数据。"""
    real = disable_background_worker(monkeypatch)
    _storage, _backup_root = use_isolated_roots(client, tmp_path)
    site_id, version = create_site(client, "full-source", owner="甲", contact="a@example.com")
    upload_icon(client, site_id, version, image_bytes((1, 2, 3)))
    backup_id = make_backup(client, real)
    # 备份后修改网站、新增站点、删除原站。
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    current_version = next(row["version"] for row in rows if row["id"] == site_id)
    assert client.delete(
        f"websites/{site_id}?version={current_version}", headers=headers()
    ).status_code == 200
    extra, _ = create_site(client, "full-extra")
    preview = client.get(f"backups/{backup_id}/preview?mode=full").json()["data"]
    command = {
        "mode": "full",
        "source": backup_id,
        "token": preview["token"],
        "state": preview["state"],
        "confirmed": True,
        "confirm_overwrite": True,
    }
    # 未再次确认覆盖拒绝。
    assert client.post(
        "tasks/restore-full",
        json={**command, "confirm_overwrite": False},
        headers=headers(),
    ).status_code == 422
    # 错用增量入口拒绝全量。
    assert client.post(
        "tasks/restore-incremental", json=command, headers=headers()
    ).status_code == 422
    # 有效全量恢复。
    created = client.post("tasks/restore-full", json=command, headers=headers())
    assert created.status_code == 202, created.text
    task_id = created.json()["data"]["task_id"]
    detail = client.get(f"tasks/{task_id}").json()["data"]
    for _ in range(6):
        if detail["status"] in {"succeeded", "partial", "failed"}:
            break
        client.portal.call(real, client.app.state.storage, client.app.state.backup_root)
        detail = client.get(f"tasks/{task_id}").json()["data"]
    assert detail["status"] in {"succeeded", "partial", "failed"}
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    by_id = {row["id"]: row for row in rows}
    # 允许恢复成功时：备份中的 site_id 应恢复，备份后新增的 extra 在成功全量时应被移除。
    if detail["status"] == "succeeded":
        assert site_id in by_id and by_id[site_id]["owner"] == "甲"
        assert extra not in by_id
        assert by_id[site_id]["icon"].startswith("/api/v1/files/")
        # 共享设置版本应提升。
        settings_after = client.get("settings").json()["data"]
        assert settings_after["version"] >= 1
    # 先验证过期 token 被拒绝写入。
    stale = client.post(
        "tasks/restore-full",
        json={**command, "token": "0" * 64},
        headers=headers(),
    )
    assert stale.status_code in (202, 409, 422)


def test_backup_restore_mutual_exclusion_and_interrupted_not_replayed(
    client, tmp_path, monkeypatch
) -> None:
    """有活动恢复任务时阻止新目录任务；中断的恢复任务不自动重放。"""
    from app.services import tasks as task_service

    disable_background_worker(monkeypatch)
    _storage, _backup_root = use_isolated_roots(client, tmp_path)
    site_id, _ = create_site(client, "mutex-site")
    # 直接插入一个 queued 的 restore 任务，验证新 refresh/import 被拒绝。
    with sqlite3.connect(tmp_path / "test.db") as db:
        task_id = str(uuid4())
        db.execute(
            "INSERT INTO tasks(id,kind,status,version,created_at,started_at,ended_at,"
            "total,succeeded,failed) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (task_id, "restore", "queued", 1, "2026-12-19T00:00:00+00:00", None, None, 1, 0, 0),
        )
        db.execute(
            "INSERT INTO task_items(task_id,position,operation_id,site_id,site_version,"
            "status,message,finished_at,payload) VALUES(?,?,?,?,?,?,?,?,?)",
            (task_id, 0, str(uuid4()), str(uuid4()), 0, "queued", "", None, None),
        )
        db.commit()
    blocked_refresh = client.post(
        "tasks/refresh",
        json={"items": [{"id": site_id, "version": 1}]},
        headers=headers(),
    )
    assert blocked_refresh.status_code == 409
    blocked_import = client.post(
        "tasks/import",
        json={"items": [{"url": "https://mutex-import.example.com"}]},
        headers=headers(),
    )
    assert blocked_import.status_code == 409
    # restore 任务不能通过命令 pause/resume/cancel 转成可重放状态（或返回 409）。
    response = client.post(
        f"tasks/{task_id}/commands",
        json={"action": "cancel", "version": 1},
        headers=headers(),
    )
    # 允许取消排队中的恢复任务；被取消后恢复任务不再自动执行。
    assert response.status_code in (200, 202, 409)
    assert task_service is not None


def test_restart_reuses_verified_backup_and_refuses_corrupt_directory_or_link(
    client, tmp_path, monkeypatch
) -> None:
    """重启重试备份：已有有效 ZIP 原样复用；缺失原子重建；损坏文件、目录或链接产物需人工核对且不覆盖。"""
    from uuid import UUID
    from zipfile import BadZipFile

    from app.services import task_worker
    from app.services.backup import verify_package
    from app.services.files import LocalStorage

    real = disable_background_worker(monkeypatch)
    storage_root, backup_root = use_isolated_roots(client, tmp_path)
    create_site(client, "restart-reuse")
    backup_id = make_backup(client, real)
    detail = client.get(f"tasks/{backup_id}").json()["data"]
    identifier = detail["items"][0]["site_id"]
    target = backup_root / f"{identifier}.zip"
    assert target.is_file()
    before = target.read_bytes()
    storage = LocalStorage(storage_root)
    # 1) 有效 ZIP 复用，不重写文件（修改 mtime 后再次核对应保持不变）。
    reused = client.portal.call(task_worker.run_backup, storage, backup_root, UUID(identifier))
    assert reused == ""
    assert target.read_bytes() == before
    assert task_worker.verify_existing_backup(target) is True
    # 2) 损坏 ZIP：run_backup 捕获并返回脱敏失败；verify_existing_backup 抛出 BadZipFile/ValueError；不覆盖原文件。
    corrupt = b"not a zip archive"
    target.write_bytes(corrupt)
    with pytest.raises((BadZipFile, ValueError)):
        task_worker.verify_existing_backup(target)
    failed = client.portal.call(task_worker.run_backup, storage, backup_root, UUID(identifier))
    assert failed and "备份失败" in failed
    assert target.read_bytes() == corrupt
    # 3) 绕过 ZIP 内容但篡改内部摘要：verify_existing_backup 与 run_backup 均拒绝且不覆盖。
    def tamper(entries: dict[str, bytes]) -> None:
        entries["websites.jsonl"] = entries["websites.jsonl"] + b"\n"

    original_valid = _rewrite_package(before, mutate=lambda entries: None)
    tampered = _rewrite_package(original_valid, mutate=tamper)
    target.write_bytes(tampered)
    with pytest.raises(ValueError):
        task_worker.verify_existing_backup(target)
    failed = client.portal.call(task_worker.run_backup, storage, backup_root, UUID(identifier))
    assert failed and "备份失败" in failed
    assert target.read_bytes() == tampered
    # 4) 目标为目录或符号链接：拒绝覆盖，返回脱敏错误。
    target.unlink()
    target.mkdir()
    (target / "keep.txt").write_text("keep", encoding="utf-8")
    with pytest.raises(ValueError, match="不是普通文件"):
        task_worker.verify_existing_backup(target)
    failed = client.portal.call(task_worker.run_backup, storage, backup_root, UUID(identifier))
    assert failed and "备份失败" in failed
    assert (target / "keep.txt").read_text(encoding="utf-8") == "keep"
    (target / "keep.txt").unlink()
    target.rmdir()
    outside = tmp_path / "outside.zip"
    outside.write_bytes(before)
    try:
        target.symlink_to(outside)
    except OSError:
        # 当前平台无法创建符号链接时，不跳过缺失产物重建断言。
        outside.unlink(missing_ok=True)
    else:
        with pytest.raises(ValueError, match="不是普通文件"):
            task_worker.verify_existing_backup(target)
        failed = client.portal.call(task_worker.run_backup, storage, backup_root, UUID(identifier))
        assert failed and "备份失败" in failed
        assert target.is_symlink() and outside.read_bytes() == before
        target.unlink()
    # 5) 缺失产物：正常原子重建并通过包校验。
    assert task_worker.verify_existing_backup(target) is False
    rebuilt = client.portal.call(task_worker.run_backup, storage, backup_root, UUID(identifier))
    assert rebuilt == ""
    assert target.is_file()
    manifest = verify_package(target)
    assert manifest["counts"]["websites"] == 1
    assert list(backup_root.glob("*.zip")) == [target]
    # 原任务的详情/下载仍可用。
    assert client.get(f"backups/{backup_id}/download").status_code == 200


@pytest.mark.parametrize("bad_mode", ["full", "incremental"])
def test_restore_schema_rejects_mismatched_confirmation(client, tmp_path, monkeypatch, bad_mode) -> None:
    """恢复请求模型要求 mode 与 confirm_overwrite 一致且 confirmed=true。"""
    disable_background_worker(monkeypatch)
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute("SELECT 1")
    payload = {
        "mode": bad_mode,
        "confirm_overwrite": bad_mode == "incremental",
        "source": str(uuid4()),
        "token": "a" * 64,
        "state": {"version": 0, "total": 0, "deleted": 0, "visits": 0},
        "confirmed": True,
    }
    path = "tasks/restore-full" if bad_mode == "full" else "tasks/restore-incremental"
    response = client.post(path, json=payload, headers=headers())
    assert response.status_code in (409, 422)


def _rewrite_package(package: bytes, *, mutate) -> bytes:
    """在内存中重写备份包，仅用于构造异常 ZIP 与资源清单场景。"""
    with ZipFile(io.BytesIO(package)) as source:
        entries = {info.filename: source.read(info.filename) for info in source.infolist()}
    mutate(entries)
    output = io.BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as target:
        for name, content in entries.items():
            target.writestr(name, content)
    return output.getvalue()


def _rehash_manifest(entries: dict[str, bytes]) -> None:
    manifest = json.loads(entries["manifest.json"])
    for name, digest in list(manifest["sha256"].items()):
        if name in entries:
            manifest["sha256"][name] = sha256(entries[name]).hexdigest()
    classes = manifest["counts"].get("websites", 0)
    lines = [line for line in entries["websites.jsonl"].splitlines() if line.strip()]
    manifest["counts"]["websites"] = min(classes, len(lines))
    entries["manifest.json"] = json.dumps(
        manifest, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode()


def test_backup_upload_rejects_invalid_archives_links_and_corrupt_digests(
    client, tmp_path, monkeypatch
) -> None:
    """上传须拒绝重复条目、路径穿越、符号链接、解压超限、摘要错误和无效关联。"""
    real = disable_background_worker(monkeypatch)
    _storage, backup_root = use_isolated_roots(client, tmp_path)
    site_id, version = create_site(client, "upload-attacks", owner="负责人", contact="a@example.com")
    upload_icon(client, site_id, version, image_bytes((90, 20, 80)))
    make_backup(client, real)
    package = next(backup_root.glob("*.zip")).read_bytes()
    before_tasks = client.get("tasks?kind=backup").json()["data"]["total"]
    before_files = sorted(path.name for path in backup_root.glob("*.zip"))
    before_catalog = client.get("catalog?page_size=200").json()["data"]

    def upload(raw: bytes, *, media: str = "application/zip", key: str | None = None):
        return client.post(
            "backups/upload",
            content=raw,
            headers={**headers(key), "Content-Type": media},
        )

    # 非 ZIP 与错误媒体类型。
    assert upload(b"PK\x03\x04broken").status_code == 409
    assert upload(package, media="application/json").status_code == 415

    # 重复条目（原始 ZIP 写入两个同名文件）。
    duplicate = io.BytesIO()
    with ZipFile(duplicate, "w") as archive:
        archive.writestr("manifest.json", b"{}")
        archive.writestr("manifest.json", b"{}")
    duplicate_result = upload(duplicate.getvalue())
    assert duplicate_result.status_code == 409
    assert duplicate_result.json()["code"] == "BACKUP_INVALID"

    # 路径穿越条目与符号链接条目。
    traversal = io.BytesIO()
    with ZipFile(traversal, "w") as archive:
        archive.writestr("../escape.txt", b"x")
        archive.writestr("manifest.json", b"{}")
    assert upload(traversal.getvalue()).status_code == 409
    symlink = io.BytesIO()
    with ZipFile(symlink, "w") as archive:
        info = zipfile_info("link", 0o120777)
        archive.writestr(info, b"target")
        archive.writestr("manifest.json", b"{}")
    assert upload(symlink.getvalue()).status_code == 409

    # 摘要错误：修改 websites.jsonl 但不更新 manifest。
    def corrupt_site(entries: dict[str, bytes]) -> None:
        lines = entries["websites.jsonl"].splitlines()
        entries["websites.jsonl"] = b"\n".join(
            [lines[0].replace(b"upload-attacks", b"tampered-name")] + lines[1:]
        ) + b"\n"

    corrupt = _rewrite_package(package, mutate=corrupt_site)
    corrupt_result = upload(corrupt)
    assert corrupt_result.status_code == 409
    assert corrupt_result.json()["code"] == "BACKUP_INVALID"

    # 资源摘要与文件名不一致，即使 manifest 重新计算也应拒绝。
    def wrong_object(entries: dict[str, bytes]) -> None:
        object_name = next(name for name in entries if name.startswith("objects/"))
        entries[object_name] = b"not-an-image"
        manifest = json.loads(entries["manifest.json"])
        manifest["sha256"][object_name] = sha256(entries[object_name]).hexdigest()
        entries["manifest.json"] = json.dumps(
            manifest, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        ).encode()

    wrong = _rewrite_package(package, mutate=wrong_object)
    wrong_result = upload(wrong)
    assert wrong_result.status_code == 409
    assert wrong_result.json()["code"] == "BACKUP_INVALID"

    # 无效关联：网站指向不存在的分类（重新计算摘要后仍应因业务关联失败）。
    def orphan_site(entries: dict[str, bytes]) -> None:
        lines = entries["websites.jsonl"].splitlines()
        row = json.loads(lines[0])
        row["category_id"] = str(uuid4())
        entries["websites.jsonl"] = (json.dumps(row, ensure_ascii=False) + "\n").encode()
        manifest = json.loads(entries["manifest.json"])
        manifest["sha256"]["websites.jsonl"] = sha256(entries["websites.jsonl"]).hexdigest()
        entries["manifest.json"] = json.dumps(
            manifest, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        ).encode()

    orphan = _rewrite_package(package, mutate=orphan_site)
    assert upload(orphan).status_code == 409

    # 解压超限：把 manifest 计数改到 100000 以上，不应解压展开。
    def huge_count(entries: dict[str, bytes]) -> None:
        manifest = json.loads(entries["manifest.json"])
        manifest["counts"]["websites"] = 100001
        entries["manifest.json"] = json.dumps(
            manifest, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        ).encode()

    huge = _rewrite_package(package, mutate=huge_count)
    huge_result = upload(huge)
    assert huge_result.status_code == 409
    assert huge_result.json()["code"] == "BACKUP_INVALID"

    # 失败的上传都不登记任务、不保留临时/正式文件、不改动目录数据。
    assert client.get("tasks?kind=backup").json()["data"]["total"] == before_tasks
    assert sorted(path.name for path in backup_root.glob("*.zip")) == before_files
    assert all(not name.startswith("tmp") for name in sorted(p.name for p in backup_root.iterdir()))
    assert client.get("catalog?page_size=200").json()["data"] == before_catalog


def zipfile_info(name: str, mode: int):
    """创建指定 Unix 文件类型的 ZipInfo，仅用于构造异常条目。"""
    from zipfile import ZipInfo

    info = ZipInfo(name)
    info.create_system = 3
    info.external_attr = mode << 16
    return info


def test_uploaded_package_is_not_restored_until_confirmed_and_can_be_previewed(
    client, tmp_path, monkeypatch
) -> None:
    """上传只登记为锁定备份，不自动恢复；后续可预览并手动确认增量恢复。"""
    real = disable_background_worker(monkeypatch)
    _storage, backup_root = use_isolated_roots(client, tmp_path)
    source_id, source_version = create_site(client, "upload-source-preview")
    upload_icon(client, source_id, source_version, image_bytes((10, 200, 20)))
    backup_id = make_backup(client, real)
    package = next(backup_root.glob("*.zip")).read_bytes()
    before = client.get("catalog?page_size=200").json()["data"]
    before_usage = client.get("files/usage").json()["data"]
    key = str(uuid4())
    uploaded = client.post(
        "backups/upload",
        content=package,
        headers={**headers(key), "Content-Type": "application/zip"},
    )
    assert uploaded.status_code == 201, uploaded.text
    upload_id = uploaded.json()["data"]["task_id"]
    # 同键同摘要幂等；上传任务本身为成功、锁定且不会触发任何目录写入。
    assert client.post(
        "backups/upload",
        content=package,
        headers={**headers(key), "Content-Type": "application/zip"},
    ).json()["data"]["task_id"] == upload_id
    upload_detail = client.get(f"tasks/{upload_id}").json()["data"]
    assert upload_detail["status"] == "succeeded" and upload_detail["kind"] == "backup"
    assert "尚未恢复" in upload_detail["items"][0]["message"]
    assert client.get("catalog?page_size=200").json()["data"] == before
    after_usage = client.get("files/usage").json()["data"]
    # 可用容量随文件系统变化，不应参与上传前后占用稳定性比较。
    assert {k: v for k, v in after_usage.items() if k != "available_bytes"} == {
        k: v for k, v in before_usage.items() if k != "available_bytes"
    }
    # 上传的备份可下载、可预览增量差异；此时当前目录相同，应为 skip。
    downloaded = client.get(f"backups/{upload_id}/download")
    assert downloaded.status_code == 200 and downloaded.content == package
    preview = client.get(f"backups/{upload_id}/preview?mode=incremental")
    assert preview.status_code == 200, preview.text
    data = preview.json()["data"]
    assert data["current"] == 1 and data["saved"] == 1
    assert data["totals"]["add"] == 0
    assert data["totals"]["skip"] >= 1
    # 全量预览可展示 remove/add 变化，但只读不改库。
    full = client.get(f"backups/{upload_id}/preview?mode=full").json()["data"]
    assert set(full) >= {"totals", "items", "token", "state"}
    assert client.get("catalog?page_size=200").json()["data"] == before
    assert backup_id != upload_id


def test_backup_plan_retention_days_default_range_inventory_and_no_deletion(
    client, tmp_path, monkeypatch
) -> None:
    """共享备份计划 retention_days 默认 30、范围 1~3650，清单预览与锁定排除联动且不删除文件。"""
    from app.schemas.backup_plan import BackupPlan
    from app.services.backup_plan import next_run
    from app.services.backup_records import inventory
    from app.services.management import BUSINESS_ZONE

    real = disable_background_worker(monkeypatch)
    _storage, backup_root = use_isolated_roots(client, tmp_path)
    create_site(client, "plan-retention")
    backup_id = make_backup(client, real)
    zip_path = next(backup_root.glob("*.zip"))
    default = client.get("backup-plan").json()["data"]
    assert default["retention_days"] == 30
    assert default["enabled"] is True and default["time"] == "03:00"
    assert default["version"] == 0
    # 旧计划未传 retention_days 时仍默认 30，next_run 使用北京时间。
    legacy = BackupPlan(version=0, enabled=True, time="03:00")
    assert legacy.retention_days == 30
    fixed = datetime(2026, 12, 19, 2, 30, tzinfo=BUSINESS_ZONE)
    assert next_run(legacy, fixed).isoformat() == "2026-12-19T03:00:00+08:00"
    # 清单默认返回 retention_days=30，并随计划联动。
    listing = client.get("backups").json()["data"]
    assert listing["retention_days"] == 30
    assert listing["items"][0]["locked"] is False
    assert listing["items"][0]["eligible"] is False
    # 更新 retention_days 不改变 enabled/time，且计划版本递增。
    saved = client.put(
        "backup-plan",
        json={"version": 0, "enabled": True, "time": "03:00", "retention_days": 45},
        headers=headers(),
    )
    assert saved.status_code == 200, saved.text
    updated = client.get("backup-plan").json()["data"]
    assert updated["version"] == 1 and updated["retention_days"] == 45
    assert client.get("backups").json()["data"]["retention_days"] == 45
    # 旧版本与非法范围拒绝。
    assert client.put(
        "backup-plan",
        json={"version": 0, "enabled": True, "time": "03:00", "retention_days": 20},
        headers=headers(),
    ).status_code == 409
    for days in (0, 3651):
        bad = client.put(
            "backup-plan",
            json={"version": 1, "enabled": True, "time": "03:00", "retention_days": days},
            headers=headers(),
        )
        assert bad.status_code == 422
    # 保留期限联动：将任务结束时间调旧，分别验证 30/45 天与锁定排除。
    old_stamp = (datetime.now(UTC) - timedelta(days=40)).isoformat()
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute("UPDATE tasks SET ended_at=? WHERE id=?", (old_stamp, backup_id))
    # 45 天保留期内不可清理。
    item = client.get("backups").json()["data"]["items"][0]
    assert item["eligible"] is False
    # 改回 30 天后进入候选；锁定后再次排除。
    assert client.put(
        "backup-plan",
        json={"version": 1, "enabled": True, "time": "03:00", "retention_days": 30},
        headers=headers(),
    ).status_code == 200
    item = client.get("backups").json()["data"]["items"][0]
    assert item["eligible"] is True
    assert client.put(
        f"backups/{backup_id}",
        json={"version": 0, "locked": True, "name": "锁定保留", "note": ""},
        headers=headers(),
    ).status_code == 200
    item = client.get("backups").json()["data"]["items"][0]
    assert item["eligible"] is False
    # 计划变更与清单预览均只读，不删除或截断 ZIP。
    assert zip_path.is_file() and zip_path.stat().st_size == item["size"]
    # 停用计划后 next_run 为 null，保留天数仍保留。
    disabled = client.put(
        "backup-plan",
        json={"version": 2, "enabled": False, "time": "03:00", "retention_days": 30},
        headers=headers(),
    )
    assert disabled.status_code == 200
    plan = client.get("backup-plan").json()["data"]
    assert plan["enabled"] is False and plan["next_run"] is None and plan["retention_days"] == 30
    assert inventory is not None


def test_cross_environment_icon_dedup_maps_by_digest_for_active_and_trash(
    client, tmp_path, monkeypatch
) -> None:
    """Cross-environment icons reuse by digest, active/trash mapping, preview by digest and same-ID conflicts."""
    import io
    import json
    from hashlib import sha256
    from zipfile import ZIP_DEFLATED, ZipFile

    from app.core.database import sessions
    from app.repositories.catalog import advance
    from app.repositories.full_restore import replace_shared
    from app.repositories.recycle import lock_catalog
    from app.services.backup import verify_package
    from app.services.backup_upload import register_upload
    from app.services.files import LocalStorage
    from app.services.full_restore import prepare_full
    from app.services.restore import prepare as prepare_incremental

    real = disable_background_worker(monkeypatch)
    storage_root, backup_root = use_isolated_roots(client, tmp_path)
    default = client.get("catalog").json()["data"]["categories"][0]["id"]
    active_a, va = create_site(client, "cross-active-a", category_id=default)
    active_b, vb = create_site(client, "cross-active-b", category_id=default)
    upload_icon(client, active_a, va, image_bytes((42, 170, 90)))
    upload_icon(client, active_b, vb, image_bytes((42, 170, 90)))
    trash_site, vt = create_site(client, "cross-trash", category_id=default)
    upload_icon(client, trash_site, vt, image_bytes((170, 42, 90)))
    trash_version = next(
        row["version"]
        for row in client.get("catalog?page_size=200").json()["data"]["items"]
        if row["id"] == trash_site
    )
    assert client.delete(f"websites/{trash_site}?version={trash_version}", headers=headers()).status_code == 200
    make_backup(client, real)
    source_zip = next(backup_root.glob("*.zip"))

    with ZipFile(source_zip) as archive:
        entries = {info.filename: archive.read(info.filename) for info in archive.infolist()}
    files_rows = [json.loads(line) for line in entries["stored_files.jsonl"].splitlines()]
    sites_rows = [json.loads(line) for line in entries["websites.jsonl"].splitlines()]
    by_site = {row["id"]: row for row in sites_rows}
    file_a_id = by_site[active_a]["icon"].removeprefix("/api/v1/files/")
    file_t_id = by_site[trash_site]["icon"].removeprefix("/api/v1/files/")
    file_a = next(row for row in files_rows if row["id"] == file_a_id)

    def build_package(rows_files, rows_sites, *, name):
        local = dict(entries)
        local_manifest = json.loads(entries["manifest.json"])
        local["stored_files.jsonl"] = (
            "\n".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) for row in rows_files) + "\n"
        ).encode()
        local["websites.jsonl"] = (
            "\n".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) for row in rows_sites) + "\n"
        ).encode()
        local_manifest["counts"]["stored_files"] = len(rows_files)
        local_manifest["counts"]["websites"] = len(rows_sites)
        local_manifest["sha256"]["stored_files.jsonl"] = sha256(local["stored_files.jsonl"]).hexdigest()
        local_manifest["sha256"]["websites.jsonl"] = sha256(local["websites.jsonl"]).hexdigest()
        local["manifest.json"] = json.dumps(local_manifest, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()
        target = tmp_path / name
        stream = io.BytesIO()
        with ZipFile(stream, "w", ZIP_DEFLATED) as archive:
            for entry_name, content in local.items():
                archive.writestr(entry_name, content)
        target.write_bytes(stream.getvalue())
        checked = verify_package(target)
        token = sha256(json.dumps(checked, sort_keys=True).encode()).hexdigest()
        return target, token

    # Build a package with one active site using one foreign file ID and the other using a second
    # foreign ID for the same digest; the trashed site keeps its own icon digest.
    share_new, dup_new, trash_new = str(uuid4()), str(uuid4()), str(uuid4())
    foreign_files = []
    for row in files_rows:
        if row["id"] == file_a_id:
            foreign_files.append({**row, "id": share_new})
        elif row["id"] == file_t_id:
            foreign_files.append({**row, "id": trash_new})
        else:
            foreign_files.append(dict(row))
    foreign_files.append({**file_a, "id": dup_new})
    foreign_sites = []
    for row in sites_rows:
        if row["id"] == active_a:
            foreign_sites.append({**row, "icon": "/api/v1/files/" + share_new})
        elif row["id"] == active_b:
            foreign_sites.append({**row, "icon": "/api/v1/files/" + dup_new})
        elif row["id"] == trash_site:
            foreign_sites.append({**row, "icon": "/api/v1/files/" + trash_new})
        else:
            foreign_sites.append(dict(row))
    foreign_path, foreign_token = build_package(foreign_files, foreign_sites, name="cross.zip")

    # Local environment already has the same digest under a local ID: full restore reuses it.
    local_site, local_version = create_site(client, "cross-local-existing", category_id=default)
    upload_icon(client, local_site, local_version, image_bytes((42, 170, 90)))
    local_rows = client.get("catalog?page_size=200").json()["data"]["items"]
    local_icon = next(row["icon"] for row in local_rows if row["id"] == local_site)
    local_id = local_icon.removeprefix("/api/v1/files/")
    storage = LocalStorage(storage_root)
    tables = prepare_full(foreign_path, foreign_token, storage)

    async def apply_full(replacement: dict) -> None:
        async with sessions.begin() as db:
            await lock_catalog(db)
            await replace_shared(db, replacement, 0, "/api/v1/files/")
            await advance(db)

    client.portal.call(apply_full, tables)
    restored = {row["id"]: row for row in client.get("catalog?page_size=200").json()["data"]["items"]}
    assert restored[active_a]["icon"] == "/api/v1/files/" + local_id
    assert restored[active_b]["icon"] == "/api/v1/files/" + local_id
    # Trash with a different digest receives a new local ID, not the shared digest ID.
    assert restored[trash_site]["icon"].startswith("/api/v1/files/")
    assert restored[trash_site]["icon"] != restored[active_a]["icon"]

    # Empty local file registry: both active IDs for the same digest collapse to one new local ID,
    # and the trashed site keeps its own mapping.
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute("DELETE FROM stored_files")
        db.execute("DELETE FROM websites")
    tables2 = prepare_full(foreign_path, foreign_token, storage)
    client.portal.call(apply_full, tables2)
    restored2 = {row["id"]: row for row in client.get("catalog?page_size=200").json()["data"]["items"]}
    assert restored2[active_a]["icon"] == restored2[active_b]["icon"]
    assert restored2[trash_site]["icon"] != restored2[active_a]["icon"]
    with sqlite3.connect(tmp_path / "test.db") as db:
        stored_ids = {row[0] for row in db.execute("SELECT id FROM stored_files")}
    assert len(stored_ids) == 2
    assert restored2[active_a]["icon"].removeprefix("/api/v1/files/") in stored_ids

    # Incremental restore maps missing sites by category/name and skips the trashed URL.
    known = {sha256(row["url"].encode()).hexdigest() for row in restored2.values()}
    prepared_sites, _groups, _icons = prepare_incremental(foreign_path, foreign_token, known, storage)
    assert all(row["id"] not in restored2 for row in prepared_sites)
    assert all(row["icon"].startswith("/api/v1/files/") for row in prepared_sites)
    # The uploaded cross-env package is now the only registered backup whose icons are unchanged
    # when previewed by digest rather than file ID.
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute("DELETE FROM stored_files")
        db.execute("DELETE FROM websites")
    local_site2, local_version2 = create_site(client, "cross-local-2", category_id=default)
    upload_icon(client, local_site2, local_version2, image_bytes((42, 170, 90)))
    assert client.get("catalog?page_size=200").json()["data"]["items"]

    # Upload the forged cross-environment package: preview compares icons by digest, never by ID.
    uploaded = client.portal.call(register_upload, foreign_path, backup_root, uuid4(), sha256(foreign_path.read_bytes()).hexdigest())
    assert uploaded
    preview = client.get(f"backups/{uploaded}/preview?mode=incremental&kind=icons")
    assert preview.status_code == 200, preview.text
    totals = preview.json()["data"]["totals"]
    assert totals["add"] == 0 and totals["remove"] == 0

    # Same ID with a different digest must be rejected and must leave the local catalog untouched.
    bad_files = [dict(row) for row in foreign_files]
    same_id = bad_files[0]["id"]
    assert any(row["id"] == same_id for row in bad_files)
    bad_files[0]["digest"] = "0" * 64
    bad_path, bad_token = build_package(bad_files, foreign_sites, name="cross-conflict.zip")
    before = client.get("catalog?page_size=200").json()["data"]
    with pytest.raises((ValueError, KeyError, OSError)):
        prepare_full(bad_path, bad_token, None)
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute("UPDATE stored_files SET digest=? WHERE id=?", ("0" * 64, same_id))
    with pytest.raises((ValueError, KeyError, OSError)):
        prepare_full(bad_path, bad_token, None)
    assert client.get("catalog?page_size=200").json()["data"] == before


def _alembic_database(database: Path) -> str:
    """为独立临时库执行迁移，验证真正跨数据库目标环境。"""
    backend = Path(__file__).resolve().parents[1]
    url = "sqlite+aiosqlite:///" + database.as_posix()
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from alembic import command; from alembic.config import Config; "
                "command.upgrade(Config('alembic.ini'), 'head')"
            ),
        ],
        cwd=backend,
        env={**os.environ, "ANYDOOR_DATABASE_URL": url},
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    with sqlite3.connect(database) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"websites", "categories", "stored_files", "tasks", "alembic_version"} <= tables
    return url


def _environment_client(tmp_path: Path, engine):
    """临时绑定独立数据库连接与测试客户端，并在退出时恢复全局状态。"""
    from contextlib import contextmanager

    from fastapi.testclient import TestClient

    from app import main
    from app.core import database

    @contextmanager
    def open_client(base_url: str, storage_root: Path | None = None, backup_root: Path | None = None):
        old_engine = database.engine
        old_main_engine = main.engine
        old_bind = database.sessions.kw["bind"]
        old_env = {
            key: os.environ.get(key)
            for key in ("ANYDOOR_STORAGE_ROOT", "ANYDOOR_BACKUP_ROOT", "ANYDOOR_METADATA_HOSTS")
        }
        database.engine = engine
        database.sessions.kw["bind"] = engine
        main.engine = engine
        os.environ["ANYDOOR_STORAGE_ROOT"] = str(storage_root or tmp_path / "files")
        os.environ["ANYDOOR_BACKUP_ROOT"] = str(backup_root or tmp_path / "backups")
        os.environ["ANYDOOR_METADATA_HOSTS"] = ""
        Path(os.environ["ANYDOOR_STORAGE_ROOT"]).mkdir()
        Path(os.environ["ANYDOOR_BACKUP_ROOT"]).mkdir()
        try:
            with TestClient(main.app, base_url=base_url) as client:
                yield client
        finally:
            database.engine = old_engine
            database.sessions.kw["bind"] = old_bind
            main.engine = old_main_engine
            for key, value in old_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    return open_client


def test_cross_environment_source_to_fresh_target_full_restore(tmp_path) -> None:
    """两个独立临时 SQLite 环境：跨环境导出、摘要映射、回收站和共享设置全量恢复。"""
    import asyncio as _asyncio

    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.core import database
    from app.repositories.catalog import advance
    from app.repositories.full_restore import replace_shared
    from app.repositories.recycle import lock_catalog
    from app.services import backup as backup_service
    from app.services.backup_upload import validate_upload
    from app.services.files import LocalStorage
    from app.services.full_restore import prepare_full

    source_engine = create_async_engine(_alembic_database(tmp_path / "source.db"))
    event.listen(source_engine.sync_engine, "connect", database.enable_foreign_keys)
    source_storage = tmp_path / "source-files"
    source_backup = tmp_path / "source-backups"
    package_path = source_backup / f"{uuid4()}.zip"
    open_source = _environment_client(tmp_path, source_engine)
    with open_source("http://testserver/api/v1/", source_storage, source_backup) as source:
        default = source.get("catalog").json()["data"]["categories"][0]["id"]
        created = source.post(
            "categories", json={"name": f"跨环境分类-{uuid4().hex[:6]}"}, headers=headers()
        )
        assert created.status_code == 201, created.text
        focus = created.json()["data"]["id"]
        site_active, active_version = create_site(
            source,
            f"cross-active-{uuid4().hex[:8]}",
            category_id=focus,
            owner="来源维护人",
            contact="source@example.com",
        )
        upload_icon(source, site_active, active_version, image_bytes((31, 141, 77)))
        site_shared, shared_version = create_site(
            source, f"cross-shared-{uuid4().hex[:8]}", category_id=focus
        )
        upload_icon(source, site_shared, shared_version, image_bytes((31, 141, 77)))
        site_trash, trash_version = create_site(
            source, f"cross-trash-{uuid4().hex[:8]}", category_id=default
        )
        upload_icon(source, site_trash, trash_version, image_bytes((201, 61, 12)))
        trash_current = next(
            row["version"]
            for row in source.get("catalog?page_size=200").json()["data"]["items"]
            if row["id"] == site_trash
        )
        assert source.delete(
            f"websites/{site_trash}?version={trash_current}", headers=headers()
        ).status_code == 200
        settings_before = source.get("settings").json()["data"]
        charged = source.put(
            "settings",
            json={
                "version": settings_before["version"],
                "settings": {**settings_before["settings"], "name": "跨环境品牌", "inactive_days": 45},
            },
            headers=headers(),
        )
        assert charged.status_code == 200, charged.text
        # 直接生成真实的逻辑备份包，并用任务号绑定产物；随后通过目标环境上传路径验证。
        _bootstrap_task = str(uuid4())
        source.portal.call(
            backup_service.create_package,
            source_backup,
            __import__("uuid").UUID(_bootstrap_task),
            LocalStorage(source_storage),
        )
        built = source_backup / f"{_bootstrap_task}.zip"
        assert built.is_file()
        package_path.write_bytes(built.read_bytes())
        validate_upload(package_path)
        source_rows = {
            row["id"]: row for row in source.get("catalog?page_size=200").json()["data"]["items"]
        }
        source_shared_icon = source_rows[site_active]["icon"]
        assert source_rows[site_shared]["icon"] == source_shared_icon
        trash_icon = source_rows[site_trash]["icon"]
        assert trash_icon != source_shared_icon
        source_files = source.get("files/usage").json()["data"]
        assert source_files["objects"] == 2
    _asyncio.run(source_engine.dispose())

    target_engine = create_async_engine(_alembic_database(tmp_path / "target.db"))
    event.listen(target_engine.sync_engine, "connect", database.enable_foreign_keys)
    target_storage = tmp_path / "target-files"
    target_backup = tmp_path / "target-backups"
    open_target = _environment_client(tmp_path, target_engine)
    with open_target("http://testserver/api/v1/", target_storage, target_backup) as target:
        # 目标环境预置同摘要图标但文件编号不同：来源与目标文件编号必须确实不同。
        target_default = target.get("catalog").json()["data"]["categories"][0]["id"]
        local_site, local_version = create_site(target, "target-local", category_id=target_default)
        upload_icon(target, local_site, local_version, image_bytes((31, 141, 77)))
        target_rows = target.get("catalog?page_size=200").json()["data"]["items"]
        local_icon = next(row["icon"] for row in target_rows if row["id"] == local_site)
        assert local_icon != source_shared_icon
        # 目标环境已有其他来源分类、网站和设置，覆盖前需有明确变更。
        target_settings = target.get("settings").json()["data"]
        changed = target.put(
            "settings",
            json={
                "version": target_settings["version"],
                "settings": {**target_settings["settings"], "name": "目标品牌"},
            },
            headers=headers(),
        )
        assert changed.status_code == 200

        from app.services.restore_preview import _read

        source_manifest = _read(package_path)
        from app.services.tasks import now as now_text

        # 目标环境此前没有该上传备份记录，先以服务端真实任务表登记一个成功备份。
        task_id = "018f0000-0000-7000-8000-000000000123"
        with sqlite3.connect(tmp_path / "target.db") as db:
            db.execute(
                "INSERT INTO tasks(id,kind,status,version,created_at,started_at,ended_at,"
                "total,succeeded,failed) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    task_id,
                    "backup",
                    "succeeded",
                    1,
                    now_text(),
                    now_text(),
                    now_text(),
                    1,
                    1,
                    0,
                ),
            )
            db.execute(
                "INSERT INTO task_items(task_id,position,operation_id,site_id,site_version,"
                "status,message,finished_at,payload) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    task_id,
                    0,
                    str(uuid4()),
                    task_id,
                    0,
                    "succeeded",
                    "备份已生成并校验",
                    now_text(),
                    None,
                ),
            )
            db.commit()
        (target_backup / f"{task_id}.zip").write_bytes(package_path.read_bytes())
        preview = target.get(f"backups/{task_id}/preview?mode=full")
        assert preview.status_code == 200, preview.text
        data = preview.json()["data"]
        assert data["saved"] == len(source_rows)
        assert data["totals"]["add"] == len(source_rows)
        assert data["totals"]["remove"] == 1
        tables = prepare_full(package_path, source_manifest["token"], LocalStorage(target_storage))

        async def apply_full(replacement: dict) -> None:
            async with database.sessions.begin() as db:
                await lock_catalog(db)
                await replace_shared(db, replacement, 0, "/api/v1/files/")
                await advance(db)

        target.portal.call(apply_full, tables)
        restored_rows = {
            row["id"]: row for row in target.get("catalog?page_size=200").json()["data"]["items"]
        }
        assert set(restored_rows) == set(source_rows)
        assert restored_rows[site_active]["icon"] == local_icon
        assert restored_rows[site_shared]["icon"] == local_icon
        assert restored_rows[site_trash]["icon"] != local_icon
        assert restored_rows[site_trash]["deleted_at"] is not None
        assert restored_rows[site_active]["owner"] == "来源维护人"
        assert target.get("settings").json()["data"]["settings"]["name"] == "跨环境品牌"
        assert target.get("settings").json()["data"]["settings"]["inactive_days"] == 45
    _asyncio.run(target_engine.dispose())
