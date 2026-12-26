"""R19 备份保留期到期自动清理：锁定/恢复/缺失跳过、墓碑回滚、审计、互斥与手动删除回归。"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from app.services import task_worker


def headers(key: str | None = None) -> dict[str, str]:
    return {"Idempotency-Key": key or str(uuid4())}


def _site(client, slug: str) -> None:
    response = client.post(
        "websites",
        json={"url": f"https://{slug}.example.com", "name": slug},
        headers=headers(),
    )
    assert response.status_code == 201, response.text


def _make_backup(client, real, tmp_path: Path) -> tuple[str, Path]:
    from app.services.files import LocalStorage

    files_root = tmp_path / "files"
    backup_root = tmp_path / "backups"
    files_root.mkdir(exist_ok=True)
    backup_root.mkdir(exist_ok=True)
    client.app.state.storage = LocalStorage(files_root)
    client.app.state.backup_root = backup_root
    created = client.post("tasks/backup", json={"scope": "full"}, headers=headers())
    assert created.status_code == 202, created.text
    task_id = created.json()["data"]["task_id"]
    assert client.portal.call(real, client.app.state.storage, backup_root) is True
    detail = client.get(f"tasks/{task_id}").json()["data"]
    assert detail["status"] == "succeeded", detail
    file_id = detail["items"][0]["site_id"]
    package = backup_root / f"{file_id}.zip"
    assert package.is_file()
    return task_id, package


def _age_backup(db_path: Path, task_id: str, days: int) -> None:
    stamp = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    with sqlite3.connect(db_path, timeout=10) as db:
        db.execute("UPDATE tasks SET ended_at=? WHERE id=?", (stamp, task_id))
        db.commit()


def _audit_rows(db_path: Path) -> list[tuple]:
    with sqlite3.connect(db_path, timeout=10) as db:
        return db.execute(
            "SELECT action, subject, subject_id, task_id FROM operation_audit WHERE action='backup-expire'"
        ).fetchall()


def test_expire_backups_boundaries_lock_missing_inflight_and_scope(client, tmp_path) -> None:
    """仅清理未锁定、保留期已过、无恢复在途且文件存在的成功备份；边界与锁定/缺失/恢复均跳过。"""
    from app.services.backup_expiry import expire_backups

    real = task_worker.process_one
    db_path = tmp_path / "test.db"
    _site(client, "expire-scope")
    # 先验证精确边界（独立于下方复合场景，避免共享 backup_root 时重复计数）。
    boundary_now = datetime.now(UTC)
    cutoff = boundary_now - timedelta(days=30)
    other, other_zip = _make_backup(client, real, tmp_path)
    with sqlite3.connect(db_path, timeout=10) as db:
        db.execute("UPDATE tasks SET ended_at=? WHERE id=?", (cutoff.isoformat(), other))
        db.commit()
    assert client.portal.call(expire_backups, tmp_path / "backups", boundary_now) == 1
    assert not other_zip.exists()
    other_b, other_b_zip = _make_backup(client, real, tmp_path)
    with sqlite3.connect(db_path, timeout=10) as db:
        db.execute(
            "UPDATE tasks SET ended_at=? WHERE id=?",
            ((cutoff + timedelta(seconds=1)).isoformat(), other_b),
        )
        db.commit()
    assert client.portal.call(expire_backups, tmp_path / "backups", boundary_now) == 0
    assert other_b_zip.is_file()
    with sqlite3.connect(db_path, timeout=10) as db:
        db.execute("DELETE FROM tasks WHERE id=?", (other_b,))
        db.execute("DELETE FROM operation_audit WHERE task_id=?", (other,))
        db.commit()
    other_b_zip.unlink()

    old_unlocked, old_unlocked_zip = _make_backup(client, real, tmp_path)
    old_locked, old_locked_zip = _make_backup(client, real, tmp_path)
    fresh, fresh_zip = _make_backup(client, real, tmp_path)
    missing_old, missing_old_zip = _make_backup(client, real, tmp_path)
    _age_backup(db_path, old_unlocked, 40)
    _age_backup(db_path, old_locked, 40)
    _age_backup(db_path, fresh, 5)
    _age_backup(db_path, missing_old, 40)
    # 锁定 40 天前的成功备份。
    locked = client.put(
        f"backups/{old_locked}",
        json={"version": 0, "locked": True, "name": "锁定保留", "note": ""},
        headers=headers(),
    )
    assert locked.status_code == 200, locked.text
    # 缺失文件（移走 ZIP）应跳过，保留任务与登记。
    missing_old_zip.unlink()

    # 清单只读：到期候选仅含未锁定旧备份，不删除任何文件。
    listing = client.get("backups").json()["data"]
    rows = {row["id"]: row for row in listing["items"]}
    assert rows[old_unlocked]["eligible"] is True
    assert rows[old_locked]["eligible"] is False
    assert rows[fresh]["eligible"] is False
    assert rows[missing_old]["eligible"] is False
    assert old_unlocked_zip.is_file() and old_locked_zip.is_file() and fresh_zip.is_file()
    # 在途恢复时整轮跳过：即使调用 expire 也不删除已到期的 old_unlocked。
    restore_id = str(uuid4())
    with sqlite3.connect(db_path, timeout=10) as db:
        db.execute(
            "INSERT INTO tasks(id,kind,origin,status,version,created_at,total,succeeded,failed) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (restore_id, "restore", "manual", "running", 1, datetime.now(UTC).isoformat(), 1, 0, 0),
        )
        db.commit()
    assert client.portal.call(expire_backups, tmp_path / "backups") == 0
    assert old_unlocked_zip.is_file()
    with sqlite3.connect(db_path, timeout=10) as db:
        db.execute("DELETE FROM tasks WHERE id=?", (restore_id,))
        db.commit()

    # 执行到期清理：仅 old_unlocked 被删除（任务、分项、事件、记录、ZIP 与墓碑均清除）。
    deleted = client.portal.call(expire_backups, tmp_path / "backups")
    assert deleted == 1
    assert not old_unlocked_zip.exists()
    assert old_locked_zip.is_file() and fresh_zip.is_file()
    assert not missing_old_zip.exists() and client.get(f"tasks/{missing_old}").status_code == 200
    assert not list((tmp_path / "backups").glob(".expiring-*"))
    assert client.get(f"tasks/{old_unlocked}").status_code == 404
    assert client.get(f"tasks/{old_locked}").status_code == 200
    assert client.get(f"tasks/{fresh}").status_code == 200
    with sqlite3.connect(db_path, timeout=10) as db:
        for table, column in (
            ("tasks", "id"), ("task_items", "task_id"), ("task_events", "task_id"), ("backup_records", "task_id"),
        ):
            count = db.execute(f"SELECT count(*) FROM {table} WHERE {column}=?", (old_unlocked,)).fetchone()[0]
            assert count == 0, table
    # 审计：动作 backup-expire，对象 backup，task_id 指向已清理备份；不记录名称/备注/路径。
    audits = _audit_rows(db_path)
    assert audits == [("backup-expire", "backup", old_unlocked, old_unlocked)]
    ops = client.get("logs/operations").json()["data"]["items"]
    audit_row = next(row for row in ops if row["action"] == "backup-expire")
    assert audit_row["subject"] == "backup" and audit_row["task_id"] == old_unlocked
    assert audit_row["subject_id"] == old_unlocked and audit_row["result"] == "succeeded"
    assert "锁定保留" not in client.get("logs/operations").text
    assert str(tmp_path) not in client.get("logs/operations").text
    # 幂等记录防止同一备份被重复计数；再次执行 deleted=0。
    assert client.portal.call(expire_backups, tmp_path / "backups") == 0
    with sqlite3.connect(db_path, timeout=10) as db:
        count = db.execute(
            "SELECT count(*) FROM operations WHERE result_id=? AND fingerprint LIKE 'backup-expire/%'",
            (old_unlocked,),
        ).fetchone()[0]
        assert count == 1

    # 解锁 old_locked 后可被自动清理；证明锁定仅延迟而非永久保护。
    unlock = client.put(
        f"backups/{old_locked}",
        json={"version": 1, "locked": False, "name": "解锁旧备份", "note": ""},
        headers=headers(),
    )
    assert unlock.status_code == 200, unlock.text
    assert client.portal.call(expire_backups, tmp_path / "backups") == 1
    assert not old_locked_zip.exists()
    assert client.get(f"tasks/{old_locked}").status_code == 404


def test_expire_backups_rollback_on_registration_error_and_nonregular_skip(client, tmp_path, monkeypatch) -> None:
    """登记删除失败时墓碑还原原 ZIP、事务回滚且无临时残留；非普通文件或空文件不清理。"""
    from app.services import backup_expiry

    real = task_worker.process_one
    db_path = tmp_path / "test.db"
    _site(client, "expire-rollback")
    task_id, package = _make_backup(client, real, tmp_path)
    _age_backup(db_path, task_id, 40)
    backup_root = tmp_path / "backups"
    original_bytes = package.read_bytes()

    original_delete = backup_expiry.delete_backup_rows
    calls = {"count": 0}

    async def broken_delete(db, target: str) -> None:
        calls["count"] += 1
        await original_delete(db, target)
        raise RuntimeError("simulated expiry registration failure")

    monkeypatch.setattr(backup_expiry, "delete_backup_rows", broken_delete)
    # 模拟失败：内部异常由 finally 还原 ZIP；未提交事务回滚保留登记与审计。
    # expire_backups 不吞掉该异常（由 monitor 捕获），测试直接验证补偿。
    try:
        client.portal.call(backup_expiry.expire_backups, backup_root)
    except RuntimeError as error:
        assert str(error) == "simulated expiry registration failure"
    else:
        raise AssertionError("预期模拟登记失败抛出异常")
    assert calls["count"] == 1
    assert package.is_file() and package.read_bytes() == original_bytes
    assert not list(backup_root.glob(".expiring-*"))
    assert client.get(f"tasks/{task_id}").status_code == 200
    assert _audit_rows(db_path) == []

    # 恢复实现后同一备份仍可正常到期清理（失败事务未留下去重或删除痕迹）。
    monkeypatch.setattr(backup_expiry, "delete_backup_rows", original_delete)
    assert client.portal.call(backup_expiry.expire_backups, backup_root) == 1
    assert not package.exists()
    # 非普通文件（目录）与空文件不进入候选，也不删除。
    _site(client, "expire-irregular")
    second, second_zip = _make_backup(client, real, tmp_path)
    _age_backup(db_path, second, 40)
    second_zip.unlink()
    second_zip.write_bytes(b"")
    assert client.portal.call(backup_expiry.expire_backups, backup_root) == 0
    assert second_zip.exists() and client.get(f"tasks/{second}").status_code == 200
    second_zip.unlink()
    second_zip.mkdir()
    assert client.portal.call(backup_expiry.expire_backups, backup_root) == 0
    assert second_zip.is_dir() and client.get(f"tasks/{second}").status_code == 200
    second_zip.rmdir()


def test_backup_expire_http_mutex_busy_and_manual_delete_regression(client, tmp_path, monkeypatch) -> None:
    """POST /backups/expire 与预览/恢复并发名额互斥（429 BACKUP_BUSY）；手动删除与到期清理互不干扰。"""
    real = task_worker.process_one
    db_path = tmp_path / "test.db"
    _site(client, "expire-http")
    expired, expired_zip = _make_backup(client, real, tmp_path)
    _age_backup(db_path, expired, 40)
    manual, manual_zip = _make_backup(client, real, tmp_path)

    # 占用 preview_slots 模拟其他备份/校验进行中：expire 返回 429 BACKUP_BUSY 且不删除。
    slots = client.app.state.preview_slots
    acquired = client.portal.call(slots.acquire)
    assert acquired is True
    try:
        busy = client.post("backups/expire")
        assert busy.status_code == 429 and busy.json()["code"] == "BACKUP_BUSY"
        assert expired_zip.is_file()
    finally:
        slots.release()

    # 正常执行：仅到期备份清理，手动删除仍是独立路径并遵守确认/锁定。
    ok = client.post("backups/expire")
    assert ok.status_code == 200 and ok.json()["data"] == {"deleted": 1}, ok.text
    assert not expired_zip.exists()
    assert manual_zip.is_file()
    locked = client.put(
        f"backups/{manual}",
        json={"version": 0, "locked": True, "name": "手动保留", "note": "备注"},
        headers=headers(),
    )
    assert locked.status_code == 200
    assert client.delete(f"backups/{manual}?version=1&confirmed=true", headers=headers()).status_code == 409
    unlocked = client.put(
        f"backups/{manual}",
        json={"version": 1, "locked": False, "name": "手动保留", "note": "备注"},
        headers=headers(),
    )
    assert unlocked.status_code == 200
    removed = client.delete(f"backups/{manual}?version=2&confirmed=true", headers=headers())
    assert removed.status_code == 200, removed.text
    assert not manual_zip.exists()
    assert [row[0] for row in _audit_rows(db_path)] == ["backup-expire"]
    # 再次 expire 为幂等空操作。
    assert client.post("backups/expire").json()["data"] == {"deleted": 0}


def test_backup_expiry_monitor_loop_logs_error_type_and_continues(client, tmp_path, monkeypatch) -> None:
    """定时监控循环捕获异常后继续下一轮，仅记录异常类型与固定脱敏文案。"""
    from app.services import backup_expiry

    async def exercise() -> None:
        rounds = {"count": 0}
        sleep_calls = {"count": 0}

        async def failing_expire(root: Path) -> int:
            rounds["count"] += 1
            raise OSError("C:/private/secret.zip")

        async def stop_after_two(seconds: float) -> None:
            sleep_calls["count"] += 1
            if rounds["count"] == 1:
                # 第一轮失败后应继续等待并进入第二轮，第二轮模拟正常。
                async def succeeding(root: Path) -> int:
                    rounds["count"] += 1
                    return 0

                monkeypatch.setattr(backup_expiry, "expire_backups", succeeding)
                return
            raise asyncio.CancelledError

        events: list[tuple] = []
        monkeypatch.setattr(backup_expiry, "expire_backups", failing_expire)
        monkeypatch.setattr(backup_expiry.asyncio, "sleep", stop_after_two)
        monkeypatch.setattr(
            backup_expiry,
            "log_event",
            lambda *args, **kwargs: events.append((args, kwargs)),
        )
        try:
            await backup_expiry.monitor_backup_expiry(tmp_path / "backups")
        except asyncio.CancelledError:
            pass
        assert rounds["count"] >= 1 and sleep_calls["count"] >= 1
        assert events, "应记录脱敏错误事件"
        args, kwargs = events[0]
        assert args[:3] == ("backups", "backup_expire_error", "error")
        assert kwargs["message"] == "到期备份自动清理失败"
        assert kwargs["error_type"] == "OSError"
        assert "C:/private" not in str(kwargs)
        assert backup_expiry.CHECK_SECONDS == 60

    asyncio.run(exercise())
