"""R32 原生数据库备份：SQLite Online Backup、原子发布、PostgreSQL 命令脱敏与失败清理。"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import redirect_stdout
from pathlib import Path

import pytest
from sqlalchemy.engine import make_url

BACKEND = Path(__file__).resolve().parents[1]


def _temp_files(target: Path) -> list[Path]:
    return list(target.parent.glob(f".{target.name}.*.tmp"))


def _create_wal_source(path: Path) -> tuple[sqlite3.Connection, sqlite3.Connection]:
    writer = sqlite3.connect(path)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute("CREATE TABLE items(id INTEGER PRIMARY KEY, value TEXT)")
    writer.executemany("INSERT INTO items VALUES(?,?)", [(1, "alpha"), (2, "beta")])
    writer.commit()
    # 保持读取事务，防止 WAL 在备份前被 checkpoint 合并。
    reader = sqlite3.connect(path)
    reader.execute("BEGIN")
    assert reader.execute("SELECT count(*) FROM items").fetchone() == (2,)
    return writer, reader


def test_sqlite_online_backup_includes_uncheckpointed_wal_and_publishes_only_success(
    tmp_path,
) -> None:
    from app.core.native_backup import backup_database

    source = tmp_path / "source.db"
    writer, reader = _create_wal_source(source)
    try:
        assert (tmp_path / "source.db-wal").stat().st_size > 0
        target = tmp_path / "native backup.db"
        output = io.StringIO()
        with redirect_stdout(output):
            published = backup_database(
                make_url("sqlite+aiosqlite:///" + source.as_posix()), source, str(target)
            )
        assert published == target
        assert json.loads(output.getvalue()) == {"native_backup": "created"}
        # 备份发布本身不附带 WAL 伴随文件；后续打开副本检查时才可能由 SQLite 新建。
        assert _temp_files(target) == []
        assert not Path(f"{target}-journal").exists()
        assert not Path(f"{target}-wal").exists()
        assert not Path(f"{target}-shm").exists()
        with sqlite3.connect(target) as copy:
            assert copy.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert copy.execute("SELECT id, value FROM items ORDER BY id").fetchall() == [
                (1, "alpha"),
                (2, "beta"),
            ]
        # 原数据库保持可读写且内容不变，目标目录没有临时文件或伴随文件。
        assert source.stat().st_size > 0
        assert not (tmp_path / "source.db-journal").exists()
    finally:
        reader.close()
        writer.close()


def test_sqlite_backup_rejects_unsafe_targets_and_cleans_corrupt_sources(
    tmp_path, monkeypatch
) -> None:
    from app.core import native_backup
    from app.core.native_backup import backup_database

    source = tmp_path / "source.db"
    writer, reader = _create_wal_source(source)
    try:
        url = make_url("sqlite+aiosqlite:///" + source.as_posix())
        for raw in ("", "   "):
            with pytest.raises(SystemExit, match="请指定"):
                backup_database(url, source, raw)
        missing_parent = tmp_path / "missing" / "out.db"
        with pytest.raises(SystemExit, match="目录不存在"):
            backup_database(url, source, str(missing_parent))
        assert not missing_parent.exists()
        existing = tmp_path / "existing.db"
        existing.write_bytes(b"keep-existing")
        with pytest.raises(SystemExit, match="已存在"):
            backup_database(url, source, str(existing))
        assert existing.read_bytes() == b"keep-existing"
        with pytest.raises(SystemExit, match="不能覆盖当前数据库"):
            native_backup._backup_sqlite(source, source)
        with pytest.raises(SystemExit, match="缺少有效的绝对数据库路径"):
            backup_database(url, None, str(tmp_path / "no-path.db"))
        assert not (tmp_path / "no-path.db").exists()
        with pytest.raises(SystemExit, match="不支持原生备份"):
            backup_database(make_url("mysql+pymysql://user:secret@host/db"), None, str(tmp_path / "x.db"))
        assert not (tmp_path / "x.db").exists()
    finally:
        reader.close()
        writer.close()

    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a sqlite database")
    corrupt_target = tmp_path / "corrupt-backup.db"
    with pytest.raises(SystemExit, match="原生备份失败"):
        backup_database(
            make_url("sqlite+aiosqlite:///" + corrupt.as_posix()), corrupt, str(corrupt_target)
        )
    assert not corrupt_target.exists() and _temp_files(corrupt_target) == []

    orphan = tmp_path / "orphan.db"
    with sqlite3.connect(orphan) as connection:
        connection.execute("CREATE TABLE parent(id INTEGER PRIMARY KEY)")
        connection.execute(
            "CREATE TABLE child(id INTEGER PRIMARY KEY, parent_id INTEGER REFERENCES parent(id))"
        )
        connection.execute("INSERT INTO child VALUES(1, 999)")
    orphan_target = tmp_path / "orphan-backup.db"
    with pytest.raises(SystemExit, match="外键检查未通过"):
        backup_database(
            make_url("sqlite+aiosqlite:///" + orphan.as_posix()), orphan, str(orphan_target)
        )
    assert not orphan_target.exists() and _temp_files(orphan_target) == []
    assert corrupt.read_bytes() == b"not a sqlite database"

    # 源文件不存在时直接拒绝，不留下目标或临时文件。
    absent = tmp_path / "absent.db"
    absent_target = tmp_path / "absent-backup.db"
    with pytest.raises(SystemExit, match="数据库文件不存在"):
        backup_database(
            make_url("sqlite+aiosqlite:///" + absent.as_posix()), absent, str(absent_target)
        )
    assert not absent_target.exists() and _temp_files(absent_target) == []
    monkeypatch.undo()


def test_sqlite_publish_falls_back_to_exclusive_copy_and_never_overwrites_race(
    tmp_path, monkeypatch
) -> None:
    from app.core import native_backup

    source = tmp_path / "source.db"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE items(id INTEGER PRIMARY KEY)")
        connection.execute("INSERT INTO items VALUES(7)")
    url = make_url("sqlite+aiosqlite:///" + source.as_posix())
    target = tmp_path / "fallback.db"

    def deny_link(*args, **kwargs):
        raise OSError("hard link unavailable")

    monkeypatch.setattr(native_backup.os, "link", deny_link)
    native_backup.backup_database(url, source, str(target))
    with sqlite3.connect(target) as copy:
        assert copy.execute("SELECT id FROM items").fetchall() == [(7,)]
    assert _temp_files(target) == []

    # 链接不可用且独占创建时发现竞争目标：不覆盖赢家内容。
    raced = tmp_path / "raced.db"

    def race_link(temp: Path, destination: Path):
        destination.write_bytes(b"winner")
        raise OSError("hard link unavailable")

    monkeypatch.setattr(native_backup.os, "link", race_link)
    with pytest.raises(SystemExit, match="已存在"):
        native_backup.backup_database(url, source, str(raced))
    assert raced.read_bytes() == b"winner"
    assert _temp_files(raced) == []

    # 独占复制写盘失败时清除半成品，并报告固定中文错误。
    broken = tmp_path / "broken.db"
    monkeypatch.setattr(native_backup.os, "link", deny_link)

    def fail_copy(source_handle, destination_handle, length):
        raise OSError("disk full")

    monkeypatch.setattr(native_backup.shutil, "copyfileobj", fail_copy)
    with pytest.raises(SystemExit, match="写入备份输出文件失败"):
        native_backup.backup_database(url, source, str(broken))
    assert not broken.exists() and _temp_files(broken) == []


def test_postgres_environment_mapping_hides_password_and_respects_query_overrides(
    monkeypatch,
) -> None:
    from app.core.native_backup import _postgres_environment

    for name in (
        "PGHOST",
        "PGPORT",
        "PGDATABASE",
        "PGUSER",
        "PGPASSWORD",
        "PGSSLMODE",
        "PGSSLROOTCERT",
        "PGSSLCERT",
        "PGSSLKEY",
    ):
        monkeypatch.delenv(name, raising=False)
    url = make_url(
        "postgresql+asyncpg://alice:top-secret@db.internal:5432/catalog"
        "?host=override.internal&port=6543&sslmode=require"
        "&sslrootcert=%2Fcerts%2Fca.pem&sslcert=%2Fcerts%2Fclient.pem&sslkey=%2Fcerts%2Fclient.key"
        "&connect_timeout=5"
    )
    env = _postgres_environment(url)
    assert env["PGHOST"] == "override.internal"
    assert env["PGPORT"] == "6543"
    assert env["PGDATABASE"] == "catalog"
    assert env["PGUSER"] == "alice"
    assert env["PGPASSWORD"] == "top-secret"
    assert env["PGSSLMODE"] == "require"
    assert env["PGSSLROOTCERT"] == "/certs/ca.pem"
    assert env["PGSSLCERT"] == "/certs/client.pem"
    assert env["PGSSLKEY"] == "/certs/client.key"
    assert "PGPASSWORD" not in {key for key, value in env.items() if value == "top-secret" and key != "PGPASSWORD"}
    assert "cookie" not in url.query


def test_postgres_backup_command_contract_timeouts_failures_and_redaction(
    tmp_path, monkeypatch
) -> None:
    from app.core import native_backup

    url = make_url("postgresql+asyncpg://alice:top-secret@db.internal:5432/catalog")
    commands: list[tuple[list[str], dict[str, str]]] = []

    def fake_which(name: str):
        return f"/fake/bin/{name}" if name in {"pg_dump", "pg_restore"} else None

    def successful_run(args, **kwargs):
        commands.append((list(map(str, args)), dict(kwargs["env"])))
        if "--file" in args:
            Path(args[args.index("--file") + 1]).write_bytes(b"PGDMP")
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(native_backup.shutil, "which", fake_which)
    monkeypatch.setattr(native_backup.subprocess, "run", successful_run)
    target = tmp_path / "pg.dump"
    native_backup.backup_database(url, None, str(target))
    assert target.read_bytes() == b"PGDMP"
    assert _temp_files(target) == []
    assert len(commands) == 2
    dump_args, dump_env = commands[0]
    restore_args, _restore_env = commands[1]
    assert dump_args[:4] == ["/fake/bin/pg_dump", "--format=custom", "--no-password", "--file"]
    assert restore_args[0] == "/fake/bin/pg_restore" and "--list" in restore_args
    assert "top-secret" not in " ".join(dump_args + restore_args)
    assert "postgresql" not in " ".join(dump_args + restore_args)
    assert dump_env["PGPASSWORD"] == "top-secret"

    # 缺少 pg_dump 时不生成目标或临时文件。
    monkeypatch.setattr(native_backup.shutil, "which", lambda name: None)
    missing = tmp_path / "missing-pg.dump"
    with pytest.raises(SystemExit, match="缺少 pg_dump"):
        native_backup.backup_database(url, None, str(missing))
    assert not missing.exists() and _temp_files(missing) == []

    def timeout_run(args, **kwargs):
        raise subprocess.TimeoutExpired(args, timeout=1, stderr=b"top-secret db.internal")

    monkeypatch.setattr(native_backup.shutil, "which", fake_which)
    monkeypatch.setattr(native_backup.subprocess, "run", timeout_run)
    timed_out = tmp_path / "timeout.dump"
    with pytest.raises(SystemExit) as raised:
        native_backup.backup_database(url, None, str(timed_out))
    assert "超时" in str(raised.value) and "top-secret" not in str(raised.value)
    assert not timed_out.exists() and _temp_files(timed_out) == []

    # 只有 pg_dump 成功、pg_restore --list 超时时，仍不得发布半成品。
    calls = 0

    def restore_timeout(args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            Path(args[args.index("--file") + 1]).write_bytes(b"PGDMP")
            return subprocess.CompletedProcess(args, 0)
        raise subprocess.TimeoutExpired(args, timeout=1)

    monkeypatch.setattr(native_backup.subprocess, "run", restore_timeout)
    restore_failed = tmp_path / "restore-timeout.dump"
    with pytest.raises(SystemExit, match="回读校验超时"):
        native_backup.backup_database(url, None, str(restore_failed))
    assert not restore_failed.exists() and _temp_files(restore_failed) == []

    # pg_dump 失败（含秘密的 stderr）与空文件均返回固定文案且无残留。
    def dump_failed(args, **kwargs):
        raise subprocess.CalledProcessError(
            1, args, stderr="password top-secret rejected for db.internal"
        )

    monkeypatch.setattr(native_backup.subprocess, "run", dump_failed)
    failed = tmp_path / "failed.dump"
    with pytest.raises(SystemExit) as failed_raised:
        native_backup.backup_database(url, None, str(failed))
    message = str(failed_raised.value)
    assert "原生备份失败" in message and "top-secret" not in message and "db.internal" not in message
    assert not failed.exists() and _temp_files(failed) == []

    def empty_dump(args, **kwargs):
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(native_backup.subprocess, "run", empty_dump)
    empty = tmp_path / "empty.dump"
    with pytest.raises(SystemExit, match="未生成有效文件"):
        native_backup.backup_database(url, None, str(empty))
    assert not empty.exists() and _temp_files(empty) == []

    # pg_restore 缺失是可接受的降级，不阻止已生成的 pg_dump 归档发布。
    monkeypatch.setattr(
        native_backup.shutil,
        "which",
        lambda name: "/fake/bin/pg_dump" if name == "pg_dump" else None,
    )
    monkeypatch.setattr(native_backup.subprocess, "run", successful_run)
    without_restore = tmp_path / "without-restore.dump"
    native_backup.backup_database(url, None, str(without_restore))
    assert without_restore.read_bytes() == b"PGDMP"


def test_serve_backup_native_cli_creates_validated_snapshot_and_rejects_reuse(tmp_path) -> None:
    folder = tmp_path / "serve backup"
    folder.mkdir()
    db_path = folder / "catalog.db"
    (folder / "backups").mkdir()
    (folder / "files").mkdir()
    env = dict(os.environ)
    env.update(
        ANYDOOR_DATABASE_URL="sqlite+aiosqlite:///" + db_path.as_posix(),
        ANYDOOR_BACKUP_ROOT=str(folder / "backups"),
        ANYDOOR_STORAGE_ROOT=str(folder / "files"),
        PYTHONPATH=str(BACKEND),
        PYTHONUTF8="1",
        PYTHONIOENCODING="utf-8",
    )

    init = subprocess.run(
        [sys.executable, "-m", "app.serve", "--init"],
        cwd=BACKEND,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
        check=False,
    )
    assert init.returncode == 0, init.stderr + init.stdout
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            "INSERT INTO shared_settings(key, version, payload) VALUES(?,?,?)",
            ("native-backup-probe", 1, '{"ok":true}'),
        )
        connection.commit()

    target = folder / "backups" / "manual native backup.db"
    result = subprocess.run(
        [sys.executable, "-m", "app.serve", "--backup-native", str(target)],
        cwd=BACKEND,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
        check=False,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert json.loads(result.stdout) == {"native_backup": "created"}
    assert str(db_path) not in result.stdout + result.stderr
    assert "sqlite+aiosqlite" not in result.stdout + result.stderr
    with sqlite3.connect(target) as copy:
        assert copy.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert copy.execute(
            "SELECT payload FROM shared_settings WHERE key='native-backup-probe'"
        ).fetchone() == ('{"ok":true}',)
        assert copy.execute("SELECT version_num FROM alembic_version").fetchone() is not None
    assert _temp_files(target) == []

    original = target.read_bytes()
    reused = subprocess.run(
        [sys.executable, "-m", "app.serve", "--backup-native", str(target)],
        cwd=BACKEND,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
        check=False,
    )
    assert reused.returncode != 0
    assert "已存在" in reused.stderr + reused.stdout
    assert "Traceback" not in reused.stderr
    assert target.read_bytes() == original

    # 相对数据库路径与带查询参数 URL 在部署入口被拒绝，不创建备份。
    for bad_url in (
        "sqlite+aiosqlite:///relative.db",
        "sqlite+aiosqlite:///" + db_path.as_posix() + "?mode=ro",
    ):
        bad_target = folder / "backups" / "bad.db"
        bad_env = {**env, "ANYDOOR_DATABASE_URL": bad_url}
        rejected = subprocess.run(
            [sys.executable, "-m", "app.serve", "--backup-native", str(bad_target)],
            cwd=BACKEND,
            env=bad_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        assert rejected.returncode != 0
        assert not bad_target.exists()
        assert "Traceback" not in rejected.stderr
