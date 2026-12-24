"""R19 备份单条手动删除：确认、锁定、版本、幂等、恢复互斥、清理与补偿回归。"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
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
    assert client.portal.call(
        real, client.app.state.storage, client.app.state.backup_root
    ) is True
    detail = client.get(f"tasks/{task_id}").json()["data"]
    assert detail["status"] == "succeeded", detail
    file_id = detail["items"][0]["site_id"]
    package = backup_root / f"{file_id}.zip"
    assert package.is_file()
    return task_id, package


def _row(client, task_id: str) -> dict:
    items = client.get("backups").json()["data"]["items"]
    return next(item for item in items if item["id"] == task_id)


def test_delete_backup_requires_confirmation_lock_version_and_idempotency(client, tmp_path) -> None:
    """二次确认、锁定/版本/不存在限制、成功清理 ZIP 与任务日志、审计、幂等重放。"""
    real = task_worker.process_one
    _site(client, "delete-source")
    task_id, package = _make_backup(client, real, tmp_path)
    file_id = package.stem
    key = str(uuid4())
    # confirmed 缺失或 false：422 CONFIRM_REQUIRED，文件与记录不变。
    missing = client.delete(f"backups/{task_id}?version=0", headers=headers(key))
    assert missing.status_code == 422 and missing.json()["code"] == "CONFIRM_REQUIRED"
    false = client.delete(f"backups/{task_id}?version=0&confirmed=false", headers=headers(key))
    assert false.status_code == 422 and false.json()["code"] == "CONFIRM_REQUIRED"
    assert package.is_file() and _row(client, task_id)["locked"] is False
    # 默认未锁定，version 必须匹配；旧版本与未来版本 409 VERSION_CONFLICT。
    for version in (1, 2, -1):
        if version == -1:
            assert client.delete(
                f"backups/{task_id}?version={version}&confirmed=true", headers=headers()
            ).status_code == 422
        else:
            conflict = client.delete(
                f"backups/{task_id}?version={version}&confirmed=true", headers=headers()
            )
            assert conflict.status_code == 409 and conflict.json()["code"] == "VERSION_CONFLICT"
    # 锁定后必须先解锁；锁定拒绝不消耗/不改动文件。
    lock = client.put(
        f"backups/{task_id}",
        json={"version": 0, "locked": True, "name": "待删备份", "note": "备注文字"},
        headers=headers(),
    )
    assert lock.status_code == 200, lock.text
    locked_delete = client.delete(
        f"backups/{task_id}?version=1&confirmed=true", headers=headers()
    )
    assert locked_delete.status_code == 409 and locked_delete.json()["code"] == "BACKUP_LOCKED"
    assert package.is_file()
    unlock = client.put(
        f"backups/{task_id}",
        json={"version": 1, "locked": False, "name": "待删备份", "note": "备注文字"},
        headers=headers(),
    )
    assert unlock.status_code == 200
    # 存在在途恢复任务时拒绝删除（409 TASK_CONFLICT）。
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute(
            "INSERT INTO tasks(id,kind,origin,status,version,created_at,total,succeeded,failed) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (str(uuid4()), "restore", "manual", "running", 1, datetime.now(UTC).isoformat(), 1, 0, 0),
        )
    busy = client.delete(f"backups/{task_id}?version=2&confirmed=true", headers=headers())
    assert busy.status_code == 409 and busy.json()["code"] == "TASK_CONFLICT"
    assert package.is_file()
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute("DELETE FROM tasks WHERE kind='restore'")
    # 非备份任务/不存在 409 BACKUP_MISSING；非 UUID 422。
    missing_id = client.delete(f"backups/{uuid4()}?version=0&confirmed=true", headers=headers())
    assert missing_id.status_code == 409 and missing_id.json()["code"] == "BACKUP_MISSING"
    bad_uuid = client.delete("backups/not-a-uuid?version=0&confirmed=true", headers=headers())
    assert bad_uuid.status_code == 422
    # 成功删除：文件、tasks/task_items/task_events/backup_records 全部移除、详情 404、列表不再展示。
    delete_key = str(uuid4())
    deleted = client.delete(
        f"backups/{task_id}?version=2&confirmed=true", headers=headers(delete_key)
    )
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["data"]["id"] == task_id
    assert not package.exists()
    assert not list((tmp_path / "backups").glob(".deleting-*"))
    assert client.get(f"tasks/{task_id}").status_code == 404
    assert all(item["id"] != task_id for item in client.get("backups").json()["data"]["items"])
    with sqlite3.connect(tmp_path / "test.db") as db:
        for table in ("tasks", "task_items", "task_events", "backup_records"):
            assert db.execute(f"SELECT count(*) FROM {table} WHERE {'id' if table=='tasks' else 'task_id'}=?", (task_id,)).fetchone()[0] == 0
        audit = db.execute(
            "SELECT action,subject,subject_id,task_id FROM operation_audit WHERE action='backup-delete'"
        ).fetchall()
    assert audit == [("backup-delete", "backup", task_id, task_id)]
    logs = client.get("logs/operations").json()["data"]["items"]
    assert any(row["action"] == "backup-delete" and row["subject"] == "backup" for row in logs)
    assert "备注文字" not in client.get("logs/operations").text and "待删备份" not in client.get("logs/operations").text
    # 同键同请求重放返回原成功结果，不同版本/目标返回 IDEMPOTENCY_CONFLICT。
    replay = client.delete(
        f"backups/{task_id}?version=2&confirmed=true", headers=headers(delete_key)
    )
    assert replay.status_code == 200 and replay.json()["data"]["id"] == task_id
    other_version = client.delete(
        f"backups/{task_id}?version=1&confirmed=true", headers=headers(delete_key)
    )
    assert other_version.status_code == 409 and other_version.json()["code"] == "IDEMPOTENCY_CONFLICT"
    other_target = client.delete(
        f"backups/{uuid4()}?version=2&confirmed=true", headers=headers(delete_key)
    )
    assert other_target.status_code == 409 and other_target.json()["code"] == "IDEMPOTENCY_CONFLICT"
    assert file_id


def test_delete_backup_missing_file_non_regular_file_and_registration_error_compensation(
    client, tmp_path, monkeypatch
) -> None:
    """ZIP 缺失仍清登记、非普通文件拒绝、登记删除异常时恢复原 ZIP 且无临时残留。"""
    from app.repositories import backups as backup_repo
    from app.services import backup_records

    real = task_worker.process_one
    _site(client, "delete-edge")
    first, first_zip = _make_backup(client, real, tmp_path)
    # 缺失 ZIP：仍可清理登记。
    first_zip.unlink()
    response = client.delete(f"backups/{first}?version=0&confirmed=true", headers=headers())
    assert response.status_code == 200, response.text
    assert client.get(f"tasks/{first}").status_code == 404
    # 构造第二个备份：ZIP 改为目录（非普通文件）拒绝且不改登记。
    second, second_zip = _make_backup(client, real, tmp_path)
    second_zip.unlink()
    second_zip.mkdir()
    irregular = client.delete(f"backups/{second}?version=0&confirmed=true", headers=headers())
    assert irregular.status_code == 409 and irregular.json()["code"] == "BACKUP_INVALID"
    assert second_zip.is_dir() and client.get(f"tasks/{second}").status_code == 200
    second_zip.rmdir()
    # 恢复真实文件，模拟登记删除异常（在 delete_backup_rows 之后抛错）：原 ZIP 必须恢复、无临时文件。
    # 直接重新生成该备份 ZIP 内容：创建第三个正常备份并复制其 ZIP 字节到 second 文件名。
    third, third_zip = _make_backup(client, real, tmp_path)
    second_zip.write_bytes(third_zip.read_bytes())
    original_replace = backup_records.delete_backup_rows

    async def broken_rows(db, target: str) -> None:
        await original_replace(db, target)
        raise RuntimeError("simulated registration failure")

    monkeypatch.setattr(backup_records, "delete_backup_rows", broken_rows)
    failed_key = str(uuid4())
    try:
        failed = client.delete(
            f"backups/{second}?version=0&confirmed=true", headers=headers(failed_key)
        )
    except RuntimeError as error:
        assert str(error) == "simulated registration failure"
        failed_status = 500
    else:
        failed_status = failed.status_code
        if failed_status == 500:
            assert failed.json()["code"] == "INTERNAL_ERROR"
    assert failed_status == 500
    # Starlette ????????????????????????????? 500 ???
    # ? ZIP ????????????????????
    assert second_zip.is_file() and second_zip.read_bytes() == third_zip.read_bytes()
    assert client.get(f"tasks/{second}").json()["data"]["status"] == "succeeded"
    assert not list((tmp_path / "backups").glob(".deleting-*"))
    monkeypatch.setattr(backup_records, "delete_backup_rows", original_replace)
    # 同一幂等键在同一次失败（事务回滚）后重试应成功，不会残留去重记录。
    retried = client.delete(
        f"backups/{second}?version=0&confirmed=true", headers=headers(failed_key)
    )
    assert retried.status_code == 200, retried.text
    assert not second_zip.exists()
    assert backup_repo is not None and third


def test_delete_backup_admin_and_frontend_contract(client, tmp_path) -> None:
    """删除成功后备份统计/保留清单一致，其他备份不受影响；文件名和备注不进入删除审计。"""
    real = task_worker.process_one
    _site(client, "delete-two-a")
    first, first_zip = _make_backup(client, real, tmp_path)
    _site(client, "delete-two-b")
    second, second_zip = _make_backup(client, real, tmp_path)
    before = client.get("backups").json()["data"]
    assert len(before["items"]) == 2 and before["summary"]["registered"] == 2
    assert client.delete(f"backups/{first}?version=0&confirmed=true", headers=headers()).status_code == 200
    after = client.get("backups").json()["data"]
    assert [row["id"] for row in after["items"]] == [second]
    assert after["summary"]["registered"] == 1 and after["summary"]["succeeded"] == 1
    assert second_zip.is_file() and not first_zip.exists()
    # 删除不会把备份审计记录或关联操作带走；按 task_id 查询返回空是未找到已删任务记录之外的行为，
    # 但审计留存可由数据库和全局操作日志确认。
    logs = client.get("logs/operations").json()["data"]["items"]
    deletes = [row for row in logs if row["action"] == "backup-delete"]
    assert len(deletes) == 1 and deletes[0]["task_id"] == first
    # 下载/预览/校验已删备份返回明确错误（404 任务缺失或 409 备份缺失，由路由边界决定）。
    for path in (f"backups/{first}/download", f"backups/{first}/verification", f"backups/{first}/preview"):
        response = client.get(path)
        assert response.status_code in (404, 409), (path, response.status_code, response.text)
    # 前端契约：BackupCenter 文本包含删除确认与锁定禁用提示，request-log 含 backup-delete 映射。
    from pathlib import Path
    frontend = Path(__file__).resolve().parents[2] / "frontend" / "src"
    center = (frontend / "components" / "BackupCenter.vue").read_text(encoding="utf-8")
    assert "删除备份" in center and "解锁后可删除" in center and "确认永久删除" in center
    request_log = (frontend / "api" / "request-log.ts").read_text(encoding="utf-8")
    assert "'backup-delete': '删除备份'" in request_log and "backup: '备份'" in request_log
