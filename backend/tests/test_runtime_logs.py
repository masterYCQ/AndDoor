"""R31 运行日志：0017 服务状态、Loguru JSON/脱敏/轮转、查询筛选、策略与维护幂等。"""

from __future__ import annotations

import asyncio
import gzip
import json
import os
import sqlite3
import time
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError


def headers(key: str | None = None) -> dict[str, str]:
    return {"Idempotency-Key": key or str(uuid4())}


def _configure_logging(client, tmp_path: Path) -> Path:
    from app.core.runtime_logging import configure_runtime_logging, flush_runtime_logging
    from app.schemas.runtime_log import RuntimeLogSettings

    root = tmp_path / "logs"
    root.mkdir(parents=True, exist_ok=True)
    client.app.state.log_root = root
    configure_runtime_logging(
        root,
        RuntimeLogSettings(level="DEBUG", rotation="size", max_size_mb=1, retention_days=14, compression="zip"),
        json_console=False,
        console=False,
    )
    flush_runtime_logging()
    return root


def _raw_lines(root: Path) -> list[dict]:
    active = root / "runtime.log"
    if not active.is_file():
        return []
    return [json.loads(line) for line in active.read_text(encoding="utf-8").splitlines() if line]


def _read_all_text(root: Path) -> str:
    texts: list[str] = []
    for path in sorted(root.glob("runtime.*")):
        if path.suffix == ".zip":
            with zipfile.ZipFile(path) as archive:
                texts.extend(archive.read(name).decode("utf-8", "replace") for name in archive.namelist())
        elif path.suffix == ".gz":
            texts.append(gzip.decompress(path.read_bytes()).decode("utf-8", "replace"))
        elif path.suffix == ".log":
            texts.append(path.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(texts)


def test_0017_service_state_migration_constraints_backup_revisions_and_downgrade(tmp_path, monkeypatch) -> None:
    """0017 建立 service_state(key/version/payload) 与版本约束；备份版本扩至 0018，降级需保护性备份。"""
    from alembic import command as alembic_command
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.core import database
    from app.repositories.backup import BACKUP_REVISIONS, CURRENT_BACKUP_REVISION, TABLES

    assert BACKUP_REVISIONS == tuple(f"{year:04d}" for year in range(8, 19))
    assert CURRENT_BACKUP_REVISION == "0018"
    assert "service_state" not in {table.name for table in TABLES}
    db_path = tmp_path / "service-state.db"
    url = "sqlite+aiosqlite:///" + db_path.as_posix()
    monkeypatch.setenv("ANYDOOR_DATABASE_URL", url)
    engine = create_async_engine(url)
    event.listen(engine.sync_engine, "connect", database.enable_foreign_keys)
    monkeypatch.setattr(database, "engine", engine)
    config = Config("alembic.ini")
    alembic_command.upgrade(config, "0016")
    with sqlite3.connect(db_path) as db:
        assert "service_state" not in {
            row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    alembic_command.upgrade(config, "0017")
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == ("0017",)
        columns = {row[1]: row for row in db.execute("PRAGMA table_info(service_state)")}
        assert set(columns) == {"key", "version", "payload"}
        assert columns["key"][5] == 1
        assert columns["version"][3] == 1 and columns["payload"][3] == 1
        db.execute(
            "INSERT INTO service_state(key,version,payload) VALUES(?,?,?)",
            ("runtime-log", 1, '{"level":"INFO"}'),
        )
        # 主键不重复，版本必须大于 0。
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO service_state(key,version,payload) VALUES(?,?,?)",
                ("runtime-log", 1, "{}"),
            )
        for bad_version in (0, -1):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(
                    "INSERT INTO service_state(key,version,payload) VALUES(?,?,?)",
                    (f"bad-{bad_version}", bad_version, "{}"),
                )
        db.commit()
    # service_state 不进入逻辑备份表清单。
    assert "service_state" not in {table.name for table in TABLES}
    script = ScriptDirectory.from_config(config)
    with pytest.raises(RuntimeError, match="运行期服务状态"):
        script.get_revision("0017").module.downgrade()
    asyncio.run(engine.dispose())


def test_runtime_logging_json_redaction_whitelist_bridge_and_high_level(client, tmp_path, monkeypatch) -> None:
    """Loguru JSON 行、统一脱敏、extra 白名单、异常类型与 stdlib 桥接；调高等级仍保持脱敏。"""
    from app.core.runtime_logging import (
        flush_runtime_logging,
        log_event,
        manager,
        shutdown_runtime_logging,
    )

    root = _configure_logging(client, tmp_path)
    try:
        request_id = str(uuid4())
        task_id = str(uuid4())
        log_event(
            "api",
            "request",
            "warning",
            message=(
                "联系 a.user@example.com 电话 13800138000 "
                "token=topsecret password=p@ss secret=s3cr3t "
                "https://inner.example.com/path?token=querysecret&x=1 "
                "来自 10.20.30.40 控制\x00字符"
            ),
            request_id=request_id,
            task_id=task_id,
            error_type="ValueError",
            duration_ms=123,
        )
        # 白名单外附加字段被丢弃，非法 UUID / 非法错误类型被归一。
        from loguru import logger

        logger.bind(
            module="not-a-module",
            event="Bad Event!",
            request_id="not-a-uuid",
            task_id=None,
            error_type="bad type!",
            duration_ms="slow",
            password="extra-secret",
            user="private-user",
        ).info("额外字段测试")
        try:
            raise RuntimeError("内部秘密 secret=inner-token /private/path")
        except RuntimeError:
            logger.bind(module="tasks", event="worker_failed").exception("任务执行异常")
        flush_runtime_logging()

        lines = _raw_lines(root)
        assert len(lines) >= 3
        first = next(row for row in lines if row["record"]["extra"].get("request_id") == request_id)
        record = first["record"]
        assert set(first) >= {"text", "record"}
        assert record["level"]["name"] == "WARNING"
        extra = record["extra"]
        assert extra["module"] == "api" and extra["event"] == "request"
        assert extra["task_id"] == task_id and extra["error_type"] == "ValueError"
        assert extra["duration_ms"] == 123
        assert set(extra) == {"module", "event", "request_id", "task_id", "error_type", "duration_ms"}
        message = record["message"]
        for forbidden in (
            "a.user@example.com",
            "13800138000",
            "topsecret",
            "p@ss",
            "s3cr3t",
            "querysecret",
            "10.20.30.40",
            "\x00",
        ):
            assert forbidden not in message, (forbidden, message)
        for placeholder in ("[邮箱已脱敏]", "[号码已脱敏]", "[已脱敏]", "[参数已脱敏]", "[地址已脱敏]"):
            assert placeholder in message, message
        assert "error_type=ValueError" in message

        invalid = next(row for row in lines if row["record"]["message"] == "额外字段测试")
        invalid_extra = invalid["record"]["extra"]
        assert invalid_extra == {
            "module": "runtime",
            "event": "runtime",
            "request_id": None,
            "task_id": None,
            "error_type": "",
            "duration_ms": None,
        }
        assert "extra-secret" not in json.dumps(invalid, ensure_ascii=False)
        assert "private-user" not in json.dumps(invalid, ensure_ascii=False)

        # 带异常记录仅保留异常类型，不写堆栈、路径或秘密。
        failed = next(row for row in lines if row["record"]["extra"].get("event") == "worker_failed")
        assert failed["record"]["exception"] is None
        assert "RuntimeError" in failed["record"]["message"]
        assert failed["record"]["extra"]["error_type"] == "RuntimeError"
        joined = json.dumps(lines, ensure_ascii=False)
        assert "inner-token" not in joined and "/private/path" not in joined

        # 标准库桥接：app.* 映射模块/事件/请求与任务编号；uvicorn/sqlalchemy 仅固定脱敏信息。
        import logging

        std_logger = logging.getLogger("app.services.backup")
        std_logger.warning(
            "backup_expire_error=OSError request_id=%s task_id=%s email=bridge@example.com token=bridgesecret",
            request_id,
            task_id,
        )
        sql_logger = logging.getLogger("sqlalchemy.engine")
        sql_logger.error("SELECT secret FROM users WHERE password='sqlsecret'")
        uvicorn_logger = logging.getLogger("uvicorn.error")
        uvicorn_logger.error("bind failed at 192.168.1.9 secret=uvsecret")
        flush_runtime_logging()
        lines = _raw_lines(root)
        bridge = next(
            row
            for row in lines
            if row["record"]["extra"].get("module") == "backups"
        )
        assert bridge["record"]["extra"]["event"] == "backup_expire_error"
        assert bridge["record"]["extra"]["request_id"] == request_id
        assert bridge["record"]["extra"]["task_id"] == task_id
        assert "bridge@example.com" not in bridge["record"]["message"]
        assert "bridgesecret" not in bridge["record"]["message"]
        db_bridge = next(
            row for row in lines if row["record"]["extra"].get("module") == "database"
        )
        assert db_bridge["record"]["extra"]["event"] == "database"
        assert "sqlsecret" not in json.dumps(db_bridge, ensure_ascii=False)
        fw_bridge = next(
            row
            for row in lines
            if row["record"]["extra"].get("module") == "error"
            and row["record"]["extra"].get("event") == "framework_error"
        )
        assert "uvsecret" not in json.dumps(fw_bridge, ensure_ascii=False)
        assert "192.168.1.9" not in json.dumps(fw_bridge, ensure_ascii=False)

        # 调高等级后 Info 不再写文件，错误仍写文件且脱敏规则不变。
        from app.schemas.runtime_log import RuntimeLogConfig

        saved = client.put(
            "logs/runtime/policy",
            json={
                "version": 0,
                "level": "ERROR",
                "rotation": "size",
                "max_size_mb": 1,
                "retention_days": 7,
                "compression": "zip",
            },
            headers=headers(),
        )
        assert saved.status_code == 200 and saved.json()["data"]["version"] == 1, saved.text
        before = len(_raw_lines(root))
        log_event("api", "request", "info", message="info-level-should-drop")
        log_event(
            "api",
            "request",
            "error",
            message="邮箱 high@example.com 地址 10.1.2.3 token=highsecret",
            error_type="ExternalError",
        )
        flush_runtime_logging()
        lines = _raw_lines(root)
        assert len(lines) == before + 1
        assert lines[-1]["record"]["level"]["name"] == "ERROR"
        serialized = json.dumps(lines[-1], ensure_ascii=False)
        assert "high@example.com" not in serialized and "10.1.2.3" not in serialized
        assert "highsecret" not in serialized
        assert "[邮箱已脱敏]" in lines[-1]["record"]["message"]
        assert manager.active is True
        # 配置范围校验：越界与未知压缩方式被拒绝。
        for bad in (
            {"max_size_mb": 0},
            {"max_size_mb": 1025},
            {"retention_days": 0},
            {"retention_days": 366},
            {"rotation": "hourly"},
            {"compression": "tar"},
            {"level": "TRACE"},
        ):
            with pytest.raises(ValidationError):
                RuntimeLogConfig(version=1, **bad)
    finally:
        shutdown_runtime_logging()


def test_runtime_log_query_filters_pagination_errors_and_api_validation(client, tmp_path) -> None:
    """运行日志接口筛选（日期/级别/模块/关键词/请求与任务 ID）、分页、错误聚合、空间摘要与越界 422。"""
    root = _configure_logging(client, tmp_path)
    try:
        # 真实 HTTP 请求产生 api 模块摘要与 409/422 错误日志；/logs/* 自身不写入。
        assert client.get("catalog").status_code == 200
        assert client.get("catalog?token=r31-query-secret").status_code == 200
        assert client.post("categories", json={"name": "运行日志"}, headers=headers()).status_code == 201
        assert client.post("categories", json={"name": "运行日志"}, headers=headers()).status_code == 409
        assert client.post("categories", json={"name": ""}, headers=headers()).status_code == 422
        assert client.get(f"tasks/{uuid4()}").status_code == 404

        from app.core.runtime_logging import flush_runtime_logging, log_event

        req = str(uuid4())
        task = str(uuid4())
        # 构造多个错误类型与跨日记录，供聚合与筛选使用。
        for index in range(3):
            log_event(
                "tasks",
                "worker_failed",
                "error",
                message=f"任务失败次数 {index}",
                request_id=req,
                task_id=task,
                error_type="WorkerCrash",
            )
        log_event("tasks", "worker_failed", "error", message="未知错误之一", error_type="")
        log_event("tasks", "worker_failed", "error", message="未知错误之二", error_type="")
        log_event("files", "storage_switched", "info", message="主存储已从 local 切换到 s3")
        log_event("backups", "backup_expired", "info", message="到期备份已按保留期自动清理", task_id=task)
        flush_runtime_logging()

        page = client.get("logs/runtime?page_size=20")
        assert page.status_code == 200, page.text
        assert page.headers["cache-control"] == "no-store"
        data = page.json()["data"]
        assert set(data) >= {
            "items", "total", "page", "page_size", "more", "truncated",
            "storage", "policy", "error_groups",
        }
        assert data["total"] >= 10
        assert data["storage"]["state"] == "ok" and data["storage"]["active_bytes"] > 0
        assert data["storage"]["files"] >= 1 and data["storage"]["archives"] == 0
        assert data["policy"] == {
            "version": 0, "level": "INFO", "rotation": "size", "max_size_mb": 20,
            "retention_days": 14, "compression": "zip",
        }
        # 最新日志在前：刚写入的 backups 记录位于最前或靠前。
        assert data["items"][0]["module"] == "backups"
        assert data["items"][0]["event"] == "backup_expired"
        # 错误类型聚合：按次数降序，未分类错误按固定名称聚合，最多前十。
        groups = {row["error_type"]: row["count"] for row in data["error_groups"]}
        assert groups["WorkerCrash"] == 3
        assert groups["未分类错误"] >= 2
        assert len(data["error_groups"]) <= 10
        assert all(
            set(row) == {"error_type", "count", "last_at"} for row in data["error_groups"]
        )

        # 按模块、级别、关键词、请求 ID、任务 ID 筛选。
        tasks_error = client.get("logs/runtime?page_size=20&module=tasks&level=error").json()["data"]
        assert tasks_error["total"] == 5
        assert all(item["module"] == "tasks" and item["level"] == "error" for item in tasks_error["items"])
        by_keyword = client.get("logs/runtime?page_size=20&keyword=workercrash").json()["data"]
        assert by_keyword["total"] == 3
        by_request = client.get(f"logs/runtime?page_size=20&request_id={req}").json()["data"]
        assert by_request["total"] == 3 and all(item["request_id"] == req for item in by_request["items"])
        by_task = client.get(f"logs/runtime?page_size=20&task_id={task}").json()["data"]
        assert by_task["total"] == 4 and all(item["task_id"] == task for item in by_task["items"])
        by_module = client.get("logs/runtime?page_size=20&module=files").json()["data"]
        assert by_module["total"] == 1 and by_module["items"][0]["event"] == "storage_switched"
        # 日期边界：运行日志按北京时间归属日期，以最新一条真实日志的日期核对今天/明天。
        from app.core.request_log import BUSINESS_ZONE

        latest_at = datetime.fromisoformat(data["items"][0]["time"])
        today = latest_at.astimezone(BUSINESS_ZONE).date()
        in_range = client.get(f"logs/runtime?page_size=20&start={today.isoformat()}&end={today.isoformat()}")
        assert in_range.status_code == 200 and in_range.json()["data"]["total"] >= 10
        future = (today + timedelta(days=1)).isoformat()
        excluded = client.get(f"logs/runtime?page_size=20&start={future}&end={future}")
        assert excluded.status_code == 200 and excluded.json()["data"]["total"] == 0
        bad_period = client.get(f"logs/runtime?start={future}&end={today.isoformat()}")
        assert bad_period.status_code == 422 and bad_period.json()["code"] == "INVALID_PERIOD"
        for invalid_query in (
            "start=1969-12-31",
            "end=9999-12-31",
            "start=not-a-date",
            "level=trace",
            "module=unknown",
            "module=12345",
            "request_id=not-a-uuid",
            "page_size=19",
            "page_size=101",
            "page=0",
        ):
            response = client.get(f"logs/runtime?{invalid_query}")
            assert response.status_code == 422, (invalid_query, response.status_code, response.text)
        bad_module = client.get("logs/runtime?module=unknown")
        assert bad_module.json()["code"] == "INVALID_MODULE"

        # 分页：page_size=20，更多标记与不重复的跨页内容。
        first = client.get("logs/runtime?page=1&page_size=20").json()["data"]
        second = client.get("logs/runtime?page=2&page_size=20").json()["data"]
        assert len(first["items"]) <= 20 and len(second["items"]) <= 20
        assert first["more"] is (first["total"] > 20)
        if second["items"]:
            assert not ({item["time"] + item["message"] for item in first["items"]} & {
                item["time"] + item["message"] for item in second["items"]
            })

        # 响应不包含日志目录、原始日志文件名或登录级敏感查询值。
        blob = json.dumps(page.json(), ensure_ascii=False)
        assert str(root) not in blob and "runtime.log" not in blob
        assert "r31-query-secret" not in blob
        # 运行日志页签查询自身不会继续产生日志条目。
        count_before_self = client.get("logs/runtime?page_size=20").json()["data"]["total"]
        flush_runtime_logging()
        count_after_self = client.get("logs/runtime?page_size=20").json()["data"]["total"]
        assert count_after_self == count_before_self
    finally:
        from app.core.runtime_logging import shutdown_runtime_logging

        shutdown_runtime_logging()


def test_runtime_log_policy_version_conflict_idempotency_and_audit(client, tmp_path) -> None:
    """运行日志策略读取、保存版本递增、幂等重放/冲突、版本冲突、非法输入与操作审计。"""
    _configure_logging(client, tmp_path)
    try:
        view = client.get("logs/runtime/policy")
        assert view.status_code == 200, view.text
        assert view.json()["data"]["policy"]["version"] == 0
        assert view.json()["data"]["state"] == "ok"
        assert set(view.json()["data"]["defaults"]) == {
            "level", "rotation", "max_size_mb", "retention_days", "compression",
        }
        key = str(uuid4())
        change = {
            "version": 0,
            "level": "WARNING",
            "rotation": "date",
            "max_size_mb": 5,
            "retention_days": 30,
            "compression": "gz",
        }
        saved = client.put("logs/runtime/policy", json=change, headers=headers(key))
        assert saved.status_code == 200 and saved.json()["data"] == {"version": 1}, saved.text
        # 同键同内容重放返回原版本，不重复写审计或递增版本。
        replay = client.put("logs/runtime/policy", json=change, headers=headers(key))
        assert replay.status_code == 200 and replay.json()["data"] == {"version": 1}
        conflict = client.put(
            "logs/runtime/policy", json={**change, "level": "ERROR"}, headers=headers(key)
        )
        assert conflict.status_code == 409 and conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"
        # 旧版本提交返回 VERSION_CONFLICT；保存失败不改动当前策略。
        stale = client.put("logs/runtime/policy", json=change, headers=headers())
        assert stale.status_code == 409 and stale.json()["code"] == "VERSION_CONFLICT"
        current = client.get("logs/runtime/policy").json()["data"]["policy"]
        assert current["version"] == 1 and current["level"] == "WARNING"
        assert current["rotation"] == "date" and current["retention_days"] == 30
        assert current["compression"] == "gz"
        # 非法输入：越界、未知枚举、多余字段、缺失幂等键。
        for bad in (
            {**change, "version": 1, "max_size_mb": 0},
            {**change, "version": 1, "max_size_mb": 1025},
            {**change, "version": 1, "retention_days": 0},
            {**change, "version": 1, "retention_days": 366},
            {**change, "version": 1, "rotation": "hourly"},
            {**change, "version": 1, "compression": "bz2"},
            {**change, "version": 1, "level": "TRACE"},
            {**change, "version": 1, "extra": "x"},
            {**change, "version": -1},
        ):
            response = client.put("logs/runtime/policy", json=bad, headers=headers())
            assert response.status_code == 422, (bad, response.status_code, response.text)
        missing_key = client.put("logs/runtime/policy", json=change)
        assert missing_key.status_code == 422
        # 操作审计仅记录动作、对象与版本，不保存策略值。
        ops = client.get("logs/operations").json()["data"]["items"]
        audit_rows = [row for row in ops if row["action"] == "runtime-log"]
        assert len(audit_rows) == 1
        row = audit_rows[0]
        assert row["subject"] == "runtime_log" and row["subject_id"] is None
        assert row["result"] == "succeeded"
        assert "WARNING" not in json.dumps(ops, ensure_ascii=False)
        assert "retention_days" not in json.dumps(ops, ensure_ascii=False)
    finally:
        from app.core.runtime_logging import shutdown_runtime_logging

        shutdown_runtime_logging()


def test_runtime_log_maintenance_rotate_cleanup_idempotency_and_archive_scope(client, tmp_path) -> None:
    """手动轮转压缩、清理过期归档不删当前文件、维护幂等与冲突、轮转失败保留、定期清理与归档读取。"""
    from app.services import runtime_logs

    root = _configure_logging(client, tmp_path)
    try:
        from app.core.runtime_logging import flush_runtime_logging, log_event

        log_event("runtime", "seed", "info", message="第一条可轮转记录")
        flush_runtime_logging()
        assert (root / "runtime.log").stat().st_size > 0

        # 立即轮转：当前文件归档并压缩（zip），新运行日志重新打开；结果不含路径。
        key = str(uuid4())
        rotated = client.post("logs/runtime/maintenance", json={"action": "rotate"}, headers=headers(key))
        assert rotated.status_code == 200, rotated.text
        data = rotated.json()["data"]
        assert data["action"] == "rotate" and data["rotated"] is True
        assert data["deleted"] == 0 and data["freed_bytes"] == 0
        assert data["storage"]["archives"] >= 1 and data["storage"]["archive_bytes"] > 0
        assert "runtime.log" not in json.dumps(data, ensure_ascii=False)
        archives = list(root.glob("runtime.*.log.zip"))
        assert len(archives) == 1
        with zipfile.ZipFile(archives[0]) as archive:
            names = archive.namelist()
            assert len(names) == 1 and names[0].endswith(".log")
            assert "第一条可轮转记录" in archive.read(names[0]).decode("utf-8")
        # 同键同 action 重放返回原结果，不再轮转或新增归档。
        replay = client.post("logs/runtime/maintenance", json={"action": "rotate"}, headers=headers(key))
        assert replay.status_code == 200 and replay.json()["data"] == data
        assert len(list(root.glob("runtime.*.log.zip"))) == 1
        # 同键不同 action 返回 IDEMPOTENCY_CONFLICT。
        mixed = client.post("logs/runtime/maintenance", json={"action": "cleanup"}, headers=headers(key))
        assert mixed.status_code == 409 and mixed.json()["code"] == "IDEMPOTENCY_CONFLICT"
        # 新文件仍可读；清空当前文件后再次轮转 rotated=False，不产生新归档。
        assert (root / "runtime.log").exists()
        (root / "runtime.log").write_text("", encoding="utf-8")
        empty_rotate = client.post(
            "logs/runtime/maintenance", json={"action": "rotate"}, headers=headers()
        )
        assert empty_rotate.status_code == 200 and empty_rotate.json()["data"]["rotated"] is False
        # 归档扫描：无论明文、zip、gz 都能按原内容读取；点击清理前只读。
        plain_archive = root / "runtime.2026-01-01_00-00-00_000000.log"
        payload = json.dumps(
            {
                "text": "gz seed",
                "record": {
                    "time": {"timestamp": datetime(2026, 1, 1, tzinfo=UTC).timestamp()},
                    "level": {"name": "ERROR"},
                    "message": "历史归档错误",
                    "extra": {"module": "tasks", "event": "archived", "error_type": "ArchivedError"},
                },
            },
            ensure_ascii=False,
        )
        plain_archive.write_text(payload + "\n", encoding="utf-8")
        gz_archive = root / "runtime.2026-01-02_00-00-00_000000.log.gz"
        gz_payload = json.dumps(
            {
                "text": "gz seed",
                "record": {
                    "time": {"timestamp": datetime(2026, 1, 2, tzinfo=UTC).timestamp()},
                    "level": {"name": "ERROR"},
                    "message": "GZ 归档错误",
                    "extra": {"module": "files", "event": "gz_error", "error_type": "GzipError"},
                },
            },
            ensure_ascii=False,
        )
        with gzip.open(gz_archive, "wt", encoding="utf-8") as stream:
            stream.write(gz_payload + "\n")
        # 非本应用命名或非法后缀文件不被扫描/删除。
        stray = root / "notes.txt"
        stray.write_text("keep", encoding="utf-8")
        page = client.get("logs/runtime?page_size=50&keyword=归档错误").json()["data"]
        assert page["total"] == 2
        assert {item["error_type"] for item in page["items"]} == {"ArchivedError", "GzipError"}
        assert {item["error_type"]: item["count"] for item in page["error_groups"]} == {
            "ArchivedError": 1, "GzipError": 1,
        }

        # 将所有归档 mtime 调旧到保留期之外；当前 runtime.log 也调旧，但绝不能被清理。
        old = time.time() - 40 * 86400
        for archive in root.glob("runtime.*.log*"):
            os.utime(archive, (old, old))
        os.utime(root / "runtime.log", (old, old))
        current_before = (root / "runtime.log").stat().st_size
        cleaned = client.post(
            "logs/runtime/maintenance", json={"action": "cleanup"}, headers=headers()
        )
        assert cleaned.status_code == 200, cleaned.text
        result = cleaned.json()["data"]
        assert result["action"] == "cleanup" and result["rotated"] is False
        assert result["deleted"] >= 3 and result["freed_bytes"] > 0
        assert not list(root.glob("runtime.*.log*"))
        assert (root / "runtime.log").exists() and (root / "runtime.log").stat().st_size >= current_before - 1
        assert stray.exists()
        # 再次 clean 不重复计数。
        again = client.post(
            "logs/runtime/maintenance", json={"action": "cleanup"}, headers=headers()
        )
        assert again.status_code == 200 and again.json()["data"]["deleted"] == 0
        assert again.json()["data"]["freed_bytes"] == 0
        # 保留期内归档不清理。
        fresh_archive = root / "runtime.2026-12-24_00-00-00_000000.log.gz"
        with gzip.open(fresh_archive, "wt", encoding="utf-8") as stream:
            stream.write(gz_payload + "\n")
        os.utime(fresh_archive, None)
        kept = client.post(
            "logs/runtime/maintenance", json={"action": "cleanup"}, headers=headers()
        )
        assert kept.status_code == 200 and kept.json()["data"]["deleted"] == 0 and fresh_archive.exists()
        # 定期清理辅助函数同样仅处理过期归档并保留当前文件。
        deleted, freed = runtime_logs.cleanup_expired(
            root, 14, datetime(2026, 12, 24, 12, tzinfo=UTC)
        )
        assert (deleted, freed) == (0, 0)
        os.utime(fresh_archive, (old, old))
        deleted, freed = runtime_logs.cleanup_expired(
            root, 14, datetime(2026, 12, 24, 12, tzinfo=UTC)
        )
        assert deleted == 1 and freed > 0
        assert not fresh_archive.exists() and (root / "runtime.log").exists()
        # 无效维护参数 422。
        for bad in ({"action": "truncate"}, {}, {"action": "rotate", "extra": 1}):
            response = client.post("logs/runtime/maintenance", json=bad, headers=headers())
            assert response.status_code == 422, (bad, response.status_code, response.text)
    finally:
        from app.core.runtime_logging import shutdown_runtime_logging

        shutdown_runtime_logging()


def test_runtime_log_size_rotation_compression_and_unwritable_degraded(client, tmp_path, monkeypatch) -> None:
    """按大小轮转与 zip/gz/none 压缩、按日期轮转参数映射、不可写目录降级与控制台回退。"""
    from app.core.runtime_logging import (
        RuntimeLogEnv,
        configure_runtime_logging,
        flush_runtime_logging,
        log_event,
        manager,
        shutdown_runtime_logging,
    )
    from app.schemas.runtime_log import RuntimeLogSettings
    from app.services import runtime_logs

    # 环境默认值解析。
    monkeypatch.setenv("ANYDOOR_LOG_LEVEL", "ERROR")
    monkeypatch.setenv("ANYDOOR_LOG_ROTATION", "date")
    monkeypatch.setenv("ANYDOOR_LOG_MAX_SIZE_MB", "3")
    monkeypatch.setenv("ANYDOOR_LOG_RETENTION_DAYS", "9")
    monkeypatch.setenv("ANYDOOR_LOG_COMPRESSION", "gz")
    monkeypatch.setenv("ANYDOOR_LOG_JSON", "true")
    monkeypatch.setenv("ANYDOOR_LOG_CONSOLE", "false")
    env = RuntimeLogEnv()
    defaults = env.defaults()
    assert (defaults.level, defaults.rotation, defaults.max_size_mb, defaults.retention_days, defaults.compression) == (
        "ERROR", "date", 3, 9, "gz",
    )
    assert env.log_json is True and env.log_console is False
    assert runtime_logs.log_root(tmp_path / "backups", env) == tmp_path / "logs"
    explicit = tmp_path / "explicit-logs"
    monkeypatch.setenv("ANYDOOR_LOG_ROOT", str(explicit))
    assert runtime_logs.log_root(tmp_path / "backups", RuntimeLogEnv()) == explicit
    monkeypatch.delenv("ANYDOOR_LOG_ROOT")
    for key, bad in (
        ("ANYDOOR_LOG_MAX_SIZE_MB", "0"),
        ("ANYDOOR_LOG_MAX_SIZE_MB", "1025"),
        ("ANYDOOR_LOG_RETENTION_DAYS", "0"),
        ("ANYDOOR_LOG_RETENTION_DAYS", "366"),
        ("ANYDOOR_LOG_ROTATION", "hourly"),
        ("ANYDOOR_LOG_COMPRESSION", "tar"),
        ("ANYDOOR_LOG_LEVEL", "TRACE"),
    ):
        monkeypatch.setenv(key, bad)
        with pytest.raises(ValidationError):
            RuntimeLogEnv()
        monkeypatch.delenv(key)
    for key in ("ANYDOOR_LOG_LEVEL", "ANYDOOR_LOG_ROTATION", "ANYDOOR_LOG_MAX_SIZE_MB",
                "ANYDOOR_LOG_RETENTION_DAYS", "ANYDOOR_LOG_COMPRESSION", "ANYDOOR_LOG_JSON",
                "ANYDOOR_LOG_CONSOLE"):
        monkeypatch.delenv(key, raising=False)

    # 按大小轮转：1 MB 阈值，批量追加超过阈值后下一次写入触发压缩（zip / gz / none）。
    for compression, expected_suffix in (("zip", ".log.zip"), ("gz", ".log.gz"), ("none", ".log")):
        root = tmp_path / f"rotate-{compression}"
        root.mkdir()
        configure_runtime_logging(
            root,
            RuntimeLogSettings(level="INFO", rotation="size", max_size_mb=1, retention_days=7, compression=compression),
            console=False,
        )
        try:
            payload_line = json.dumps(
                {
                    "text": "x" * 900,
                    "record": {
                        "time": {"timestamp": time.time()},
                        "level": {"name": "INFO"},
                        "message": "x" * 900,
                        "extra": {"module": "runtime", "event": "bulk"},
                    },
                }
            )
            with (root / "runtime.log").open("a", encoding="utf-8") as stream:
                for _ in range(1300):
                    stream.write(payload_line + "\n")
            flush_runtime_logging()
            log_event("runtime", "after_rotation", "info", message="轮转后的新写入")
            flush_runtime_logging()
            archives = [
                path for path in root.iterdir()
                if path.name != "runtime.log" and path.name.startswith("runtime.")
            ]
            assert archives, [path.name for path in root.iterdir()]
            assert any(path.name.endswith(expected_suffix) for path in archives), [path.name for path in archives]
            if compression == "zip":
                with zipfile.ZipFile(next(path for path in archives if path.suffix == ".zip")) as archive:
                    assert archive.namelist()
            elif compression == "gz":
                assert gzip.decompress(next(path for path in archives if path.suffix == ".gz").read_bytes())
            # 新当前文件存在并包含轮转后内容。
            assert (root / "runtime.log").exists()
            assert "轮转后的新写入" in (root / "runtime.log").read_text(encoding="utf-8")
        finally:
            shutdown_runtime_logging()

    # 按日期轮转的 sink 参数：rotation=date 时 Loguru 使用零点轮转（通过拦截 logger.add 校验）。
    from app.core import runtime_logging

    captured: list[dict] = []
    original_add = runtime_logging.logger.add

    def capture_add(*args, **kwargs):
        captured.append({"path": args[0], **kwargs})
        return original_add(*args, **kwargs)

    monkeypatch.setattr(runtime_logging.logger, "add", capture_add)
    date_root = tmp_path / "date-rotation"
    date_root.mkdir()
    configure_runtime_logging(
        date_root,
        RuntimeLogSettings(level="WARNING", rotation="date", max_size_mb=10, retention_days=3, compression="none"),
        json_console=True,
        console=True,
    )
    shutdown_runtime_logging()
    file_sink = next(item for item in captured if str(item["path"]).endswith("runtime.log"))
    assert file_sink["rotation"] == "00:00"
    assert file_sink["retention"] == "3 days" and file_sink["compression"] is None
    assert file_sink["level"] == "WARNING" and file_sink["serialize"] is True
    assert file_sink["diagnose"] is False and file_sink["backtrace"] is False
    console_sink = next(item for item in captured if item["path"] is runtime_logging.sys.stderr)
    assert console_sink["serialize"] is True

    # 不可写日志目录：降级为仅控制台且错误提示固定，不泄露路径。
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x", encoding="utf-8")
    configure_runtime_logging(blocker, RuntimeLogSettings(), console=False)
    try:
        assert manager.active is False and manager.error == "日志目录不可写，仅输出到控制台"
        summary = runtime_logs.storage_summary(blocker)
        assert summary.state == "degraded"
        assert summary.message == "日志目录不可写，仅输出到控制台"
        assert str(blocker) not in summary.message
    finally:
        shutdown_runtime_logging()
    # 无可用 sink 时 log_event 为安全空操作。
    log_event("runtime", "inactive", "info", message="不写入")
