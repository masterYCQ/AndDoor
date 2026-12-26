"""R32 部署预检、启动保护与 Windows 离线打包的隔离验证。"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
ROOT = BACKEND.parent


def _env(db_path: Path, **extra: str) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        ANYDOOR_DATABASE_URL="sqlite+aiosqlite:///" + db_path.as_posix(),
        ANYDOOR_BACKUP_ROOT=str(db_path.parent / "backups"),
        ANYDOOR_STORAGE_ROOT=str(db_path.parent / "files"),
        PYTHONPATH=str(BACKEND),
        PYTHONUTF8="1",
        PYTHONIOENCODING="utf-8",
        **extra,
    )
    return env


def _run(args: list[str], *, cwd: Path = BACKEND, env: dict[str, str] | None = None, timeout: int = 90):
    return subprocess.run(
        args, cwd=cwd, env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout, check=False,
    )


def _init_db(tmp_path: Path, name: str = "space path") -> tuple[Path, dict[str, str]]:
    folder = tmp_path / name
    folder.mkdir(parents=True)
    db_path = folder / "catalog.db"
    (folder / "backups").mkdir()
    (folder / "files").mkdir()
    env = _env(db_path)
    result = _run([sys.executable, "-m", "app.serve", "--init"], env=env)
    assert result.returncode == 0, result.stderr + result.stdout
    return db_path, env


def _init_db_at_revision(tmp_path: Path, name: str, revision: str) -> tuple[Path, dict[str, str]]:
    """? Alembic ????????????????????????????"""
    folder = tmp_path / name
    folder.mkdir(parents=True)
    db_path = folder / "catalog.db"
    env = _env(db_path)
    result = _run(
        [sys.executable, "-m", "alembic", "-c", "alembic.ini", "upgrade", revision],
        env=env,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    return db_path, env



def _head_revision() -> str:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    return ScriptDirectory.from_config(Config(str(BACKEND / "alembic.ini"))).get_current_head()


def _check(db_path: Path, env: dict[str, str]):
    return _run([sys.executable, "-m", "app.serve", "--check"], env=env)


def test_serve_check_head_old_unknown_multiple_corrupt_fk_and_read_only(tmp_path) -> None:
    """app.serve --check 对 head、旧版本、未知/多头、损坏、外键异常与带空格路径均只读。"""
    db_path, env = _init_db(tmp_path)
    assert " " in str(db_path)
    head = _check(db_path, env)
    assert head.returncode == 0, head.stderr + head.stdout
    report = json.loads(head.stdout)
    assert set(report) == {
        "database_type", "current_revision", "target_revision", "pending_revisions", "sqlite_integrity_checked",
    }
    assert report["database_type"] == "sqlite" and report["sqlite_integrity_checked"] is True
    assert report["current_revision"] == report["target_revision"] and report["pending_revisions"] == []
    assert str(db_path) not in head.stdout + head.stderr
    # 只读：mtime、内容摘要、WAL/SHM 文件和 schema 不变化。
    before_bytes = db_path.read_bytes()
    before_mtime = db_path.stat().st_mtime_ns
    assert _check(db_path, env).returncode == 0
    assert db_path.read_bytes() == before_bytes and db_path.stat().st_mtime_ns == before_mtime
    # 旧版本：报告待执行迁移且不执行升级。
    old_path, old_env = _init_db_at_revision(tmp_path, "old db", "0013")
    old = _check(old_path, old_env)
    assert old.returncode == 0, old.stderr + old.stdout
    old_report = json.loads(old.stdout)
    head_revision = _head_revision()
    assert old_report["current_revision"] == "0013" and old_report["target_revision"] == head_revision
    assert old_report["pending_revisions"][0] == "0014" and old_report["pending_revisions"][-1] == head_revision
    with sqlite3.connect(old_path) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == ("0013",)
        assert "operation_audit" not in {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    # 未知版本、多头版本、缺版本表。
    for bad_revision in ("9999", "future-head"):
        with sqlite3.connect(old_path) as db:
            db.execute("UPDATE alembic_version SET version_num=?", (bad_revision,))
        bad = _check(old_path, old_env)
        assert bad.returncode != 0 and "不属于当前构建的迁移链" in bad.stderr, bad.stderr + bad.stdout
    with sqlite3.connect(old_path) as db:
        db.execute("INSERT INTO alembic_version(version_num) VALUES ('0014')")
    multi = _check(old_path, old_env)
    assert multi.returncode != 0 and "唯一的迁移版本" in multi.stderr, multi.stderr + multi.stdout
    empty_path, empty_env = _init_db(tmp_path, "missing table")
    with sqlite3.connect(empty_path) as db:
        db.execute("DROP TABLE alembic_version")
    missing = _check(empty_path, empty_env)
    assert missing.returncode != 0, missing.stderr + missing.stdout
    # 外键不一致：只读发现并拒绝。
    fk_path, fk_env = _init_db(tmp_path, "fk bad")
    with sqlite3.connect(fk_path) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute(
            "INSERT INTO websites(id,url,url_key,name,description,owner,contact,category_id,version) "
            "VALUES ('019b9a00-0000-7000-8000-000000000010','https://fk.invalid','"+("a"*64)+"','x','','','','019b9a00-0000-7000-8000-000000000099',1)"
        )
    fk = _check(fk_path, fk_env)
    assert fk.returncode != 0 and "外键" in fk.stderr, fk.stderr + fk.stdout
    # 损坏文件（非 SQLite）与不存在文件。
    corrupt_path = tmp_path / "corrupt.db"
    corrupt_path.write_bytes(b"not a sqlite database" * 100)
    corrupt = _check(corrupt_path, _env(corrupt_path))
    assert corrupt.returncode != 0 and corrupt.stderr.strip(), corrupt.stderr + corrupt.stdout
    missing_file = _check(tmp_path / "none.db", _env(tmp_path / "none.db"))
    assert missing_file.returncode != 0, missing_file.stderr + missing_file.stdout
    # --check 输出绝不包含数据库路径或连接串。
    for result in (head, old):
        assert str(db_path) not in result.stdout + result.stderr
        assert "sqlite+aiosqlite" not in result.stdout + result.stderr


def test_serve_startup_gates_and_readonly_check_does_not_start_worker(tmp_path) -> None:
    """????????/??????? SQLite?--check ????????????"""
    folder = tmp_path / "startup"
    folder.mkdir()
    db_path = folder / "catalog.db"
    (folder / "backups").mkdir()
    (folder / "files").mkdir()
    env = _env(db_path)
    init = _run([sys.executable, "-m", "app.serve", "--init"], env=env)
    assert init.returncode == 0, init.stderr + init.stdout
    head_check = _check(db_path, env)
    assert head_check.returncode == 0, head_check.stderr + head_check.stdout
    assert {p.name for p in folder.iterdir()} <= {"catalog.db", "backups", "files"}
    # ??? --check????? pending ????????????????? uvicorn??
    old_path, old_env = _init_db_at_revision(tmp_path, "startup old", "0010")
    old_check = _check(old_path, old_env)
    assert old_check.returncode == 0 and json.loads(old_check.stdout)["current_revision"] == "0010"
    pending = json.loads(old_check.stdout)["pending_revisions"]
    assert pending[:4] == ["0011", "0012", "0013", "0014"] and pending[-1] == _head_revision()
    started = _run([sys.executable, "-m", "app.serve"], env=old_env, timeout=30)
    assert started.returncode != 0
    # ?????????? start ??? SystemExit?????????????????
    probe = (
        "import sys; from app import serve\n"
        "sys.argv = ['app.serve']\n"
        "try:\n    serve.main()\nexcept SystemExit as exc:\n    assert getattr(exc, 'code', None)\n"
        "else:\n    raise AssertionError('????????')\n"
    )
    old_probe = _run([sys.executable, "-c", probe], env=old_env, timeout=30)
    assert old_probe.returncode == 0, old_probe.stderr + old_probe.stdout
    # ? dist ??????? main()????? ROOT?alembic ??????????????????????
    probe_missing = "\n".join([
        "import sys",
        "from pathlib import Path",
        "from app import serve",
        "fake_root = Path(r'" + str(tmp_path / "no-dist") + "')",
        "fake_root.mkdir()",
        "cfg = (serve.ROOT / 'alembic.ini').read_text(encoding='utf-8')",
        "cfg = cfg.replace('script_location = migrations', 'script_location = ' + str(serve.ROOT / 'migrations'))",
        "cfg = cfg.replace('script_location = %(here)s/migrations', 'script_location = ' + str(serve.ROOT / 'migrations'))",
        "cfg = cfg.replace('script_location = %(here)s\\migrations', 'script_location = ' + str(serve.ROOT / 'migrations'))",
        "(fake_root / 'alembic.ini').write_text(cfg, encoding='utf-8')",
        "serve.ROOT = fake_root",
        "def stop(*args, **kwargs):",
        "    raise AssertionError('must not start uvicorn')",
        "serve.uvicorn.run = stop",
        "sys.argv = ['app.serve']",
        "try:",
        "    serve.main()",
        "except SystemExit as exc:",
        "    assert getattr(exc, 'code', None)",
        "else:",
        "    raise AssertionError('missing dist must exit')",
        "print('missing-dist-rejected')",
    ])
    missing_dist = _run([sys.executable, "-c", probe_missing], env=env, timeout=30)
    assert missing_dist.returncode == 0, missing_dist.stderr + missing_dist.stdout
    # --check ???? lifespan?????????????
    with sqlite3.connect(db_path) as db:
        task_count = db.execute("SELECT count(*) FROM tasks").fetchone()[0]
    before_bytes = db_path.read_bytes()
    assert _check(db_path, env).returncode == 0
    assert db_path.read_bytes() == before_bytes
    # 4) ?? SQLite ????????????
    rel_env = _env(Path("catalog.db"), ANYDOOR_PORT="0")
    relative = _run([sys.executable, "-m", "app.serve", "--check"], env=rel_env, timeout=30)
    assert relative.returncode != 0
    query_env = _env(db_path)
    query_env["ANYDOOR_DATABASE_URL"] = "sqlite+aiosqlite:///" + db_path.as_posix() + "?mode=ro"
    query = _run([sys.executable, "-m", "app.serve", "--check"], env=query_env, timeout=30)
    assert query.returncode != 0
    # 5) --init ????????????????
    again = _run([sys.executable, "-m", "app.serve", "--init"], env=env, timeout=30)
    assert again.returncode != 0 and db_path.read_bytes() == before_bytes
    assert task_count == 0


def test_start_ps1_check_and_environment_selection(tmp_path) -> None:
    """deploy/windows/start.ps1 -Check ???????????? + ?? app.serve??"""
    if os.name != "nt":
        pytest.skip("PowerShell ?????? Windows ??")
    shell = shutil.which("powershell") or shutil.which("pwsh")
    if shell is None:
        pytest.skip("???? PowerShell")
    db_path, env = _init_db(tmp_path, "script db")
    # ????? -Initialize ? -Check ????????????????????????
    both = _run(
        [shell, "-NoProfile", "-NonInteractive", "-File", str(ROOT / "deploy/windows/start.ps1"), "-Initialize", "-Check"],
        cwd=tmp_path, env=env, timeout=30,
    )
    assert both.returncode != 0, both.stderr + both.stdout
    script_text = (ROOT / "deploy/windows/start.ps1").read_text(encoding="utf-8")
    assert "$Check" in script_text and "-m app.serve --check" in script_text
    assert r"data\catalog.db" in script_text and r"Replace('\','/')" in script_text
    # ?? app.serve --check ???????????????????? JSON?
    check = _check(db_path, env)
    assert check.returncode == 0, check.stderr + check.stdout
    assert json.loads(check.stdout)["current_revision"] == _head_revision()


def test_package_windows_source_contract_and_no_final_on_failure(tmp_path) -> None:
    """Windows ??????????????? rename???????wheelhouse ??????"""
    script = (ROOT / "scripts/package_windows.py").read_text(encoding="utf-8")
    for token in (
        "TemporaryDirectory(dir=output.parent, prefix=\".anydoor-package-\")",
        "ZipFile(pending, \"x\", ZIP_DEFLATED)",
        "pending.rename(output)",
        "except FileExistsError",
        "\"--no-index\"", "\"--no-cache-dir\"", "\"--find-links\"",
        "output.exists()",
        "file.resolve().is_relative_to(group.resolve())",
        "not in {\".map\", \".db\", \".sqlite\", \".sqlite3\", \".pem\", \".key\", \".env\"}",
    ):
        assert token in script, token
    if sys.platform != "win32" or sys.version_info[:2] != (3, 13):
        pytest.skip("???????? Windows Python 3.13 ???????????????")
    spec = importlib.util.spec_from_file_location("anydoor_package_windows", ROOT / "scripts/package_windows.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with pytest.raises(SystemExit):
        module.package(tmp_path / "missing" / "out.zip")
    with pytest.raises(SystemExit):
        module.package(tmp_path / "out.tar")
    existing = tmp_path / "exists.zip"
    existing.write_bytes(b"keep")
    with pytest.raises(SystemExit):
        module.package(existing)
    assert existing.read_bytes() == b"keep"
    empty_wheels = tmp_path / "empty-wheelhouse"
    empty_wheels.mkdir()
    failed_output = tmp_path / "failed.zip"
    original_run = module.subprocess.run
    def fail_download(args, **kwargs):
        if "download" in args:
            raise subprocess.CalledProcessError(1, args)
        return original_run(args, **kwargs)
    module.subprocess.run = fail_download
    try:
        assert (ROOT / "frontend/dist/index.html").is_file(), "??????????????"
        with pytest.raises(subprocess.CalledProcessError):
            module.package(failed_output, empty_wheels)
    finally:
        module.subprocess.run = original_run
    assert not failed_output.exists()
    assert not list(tmp_path.glob(".anydoor-package-*"))
    race_output = tmp_path / "race.zip"
    seen_args: list[list[str]] = []
    def create_race(args, **kwargs):
        seen_args.append(list(map(str, args)))
        if "download" in args:
            dest = Path(args[args.index("-d") + 1])
            dest.mkdir(parents=True, exist_ok=True)
            (dest / "fake-1.0-py3-none-any.whl").write_bytes(b"wheel")
            race_output.write_bytes(b"winner")
            return subprocess.CompletedProcess(args, 0)
        if "export" in args:
            output = Path(args[args.index("--output-file") + 1])
            output.write_text("fake==1.0 --hash=sha256:" + "0" * 64 + "\n", encoding="utf-8")
            return subprocess.CompletedProcess(args, 0)
        return original_run(args, **kwargs)
    module.subprocess.run = create_race
    try:
        with pytest.raises(SystemExit) as raised:
            module.package(race_output, empty_wheels)
        assert raised.value.code == "打包期间输出已存在，请另选 ZIP 路径"
    finally:
        module.subprocess.run = original_run
    assert race_output.read_bytes() == b"winner"
    assert not list(tmp_path.glob(".anydoor-package-*"))
    download = next(args for args in seen_args if "download" in args)
    assert "--no-index" in download and "--no-cache-dir" in download
    assert download[download.index("--find-links") + 1] == str(empty_wheels.resolve())


def test_serve_prepares_default_local_storage_root_without_touching_check(tmp_path) -> None:
    """默认本地目录在初始化和启动前准备，显式配置或只读预检不创建目录。"""
    folder = tmp_path / "default root"
    folder.mkdir()
    db_path = folder / "catalog.db"
    env = {
        key: value
        for key, value in _env(db_path).items()
        if key not in {"ANYDOOR_STORAGE_ROOT", "ANYDOOR_BACKUP_ROOT"}
    }
    init = _run([sys.executable, "-m", "app.serve", "--init"], env=env)
    assert init.returncode == 0, init.stderr + init.stdout
    assert (folder / "files").is_dir()
    check = _run([sys.executable, "-m", "app.serve", "--check"], env=env)
    assert check.returncode == 0, check.stderr + check.stdout
    assert (folder / "files").is_dir()
    # 删除默认目录后只读预检不会隐式重建。
    (folder / "files").rmdir()
    check = _run([sys.executable, "-m", "app.serve", "--check"], env=env)
    assert check.returncode == 0, check.stderr + check.stdout
    assert not (folder / "files").exists()
    # 正常启动路径与初始化共用同一准备逻辑。
    probe = (
        "from pathlib import Path\n"
        "from app import serve\n"
        f"serve.prepare_local_root(Path(r'{db_path}'))\n"
    )
    ready = _run([sys.executable, "-c", probe], env=env, timeout=30)
    assert ready.returncode == 0, ready.stderr + ready.stdout
    assert (folder / "files").is_dir()
    # 显式配置本地存储目录时不在预检或启动时擅自创建缺失目录。
    explicit = folder / "explicit-missing"
    custom = {**env, "ANYDOOR_STORAGE_ROOT": str(explicit)}
    probe_explicit = (
        "from pathlib import Path\n"
        "from app import serve\n"
        f"serve.prepare_local_root(Path(r'{db_path}'))\n"
    )
    skipped = _run([sys.executable, "-c", probe_explicit], env=custom, timeout=30)
    assert skipped.returncode == 0, skipped.stderr + skipped.stdout
    assert not explicit.exists()


def test_linux_image_prepares_directories_required_by_compose_environment() -> None:
    """Linux 镜像必须创建 compose 显式配置的本地存储、日志与备份目录，避免首次启动校验失败。"""
    compose = (ROOT / "deploy/linux/compose.yaml").read_text(encoding="utf-8")
    dockerfile = (ROOT / "deploy/linux/Dockerfile").read_text(encoding="utf-8")
    import re

    required = set()
    for key in ("ANYDOOR_STORAGE_ROOT", "ANYDOOR_LOG_ROOT", "ANYDOOR_BACKUP_ROOT"):
        match = re.search(rf"^\s*{key}:\s*(\S+)\s*$", compose, re.MULTILINE)
        assert match, key
        required.add(match.group(1).strip("'\""))
    install_lines = [line for line in dockerfile.splitlines() if "install -d" in line]
    assert install_lines, "Dockerfile 缺少目录创建指令"
    # 解析 install -d 后面的路径列表（忽略 -o/-g/-m 参数与值）。
    tokens = install_lines[0].split()
    paths = [token for index, token in enumerate(tokens) if token.startswith("/") and index > 0]
    for path in required:
        assert path in paths, f"Dockerfile 未创建 compose 要求目录 {path}: {paths}"
