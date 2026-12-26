"""OpenAPI 离线导出与前端类型产物契约的隔离验证。"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
SCRIPT = ROOT / "scripts" / "export_openapi.py"
EXPORTED = ROOT / "frontend" / "openapi.json"
SCHEMA_TYPES = ROOT / "frontend" / "src" / "api" / "schema.d.ts"


def _script_module():
    spec = importlib.util.spec_from_file_location("anydoor_export_openapi", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _clean_env() -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in {
            "ANYDOOR_DATABASE_URL",
            "ANYDOOR_STORAGE_ROOT",
            "ANYDOOR_BACKUP_ROOT",
            "ANYDOOR_METADATA_HOSTS",
            "ANYDOOR_LOG_ROOT",
        }
    }
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def test_openapi_script_clean_environment_isolation_and_determinism() -> None:
    """脚本在不同工作目录、空环境变量和预置变量下均不触碰工作库，输出确定且可恢复环境。"""
    module = _script_module()
    before_catalog = _digest(BACKEND / "catalog.db") if (BACKEND / "catalog.db").exists() else None
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw:
        folder = Path(raw)
        first = folder / "nested" / "first.json"
        second = folder / "second.json"
        sentinel = folder / "sentinel"
        (sentinel / "files").mkdir(parents=True)
        (sentinel / "backups").mkdir(parents=True)
        clean_env = _clean_env()
        sentinel_env = {
            "ANYDOOR_DATABASE_URL": "sqlite+aiosqlite:///" + (sentinel / "should-not-exist.db").as_posix(),
            "ANYDOOR_STORAGE_ROOT": str(sentinel / "files"),
            "ANYDOOR_BACKUP_ROOT": str(sentinel / "backups"),
            "ANYDOOR_METADATA_HOSTS": "",
        }
        for target, env in ((first, clean_env), (second, {**clean_env, **sentinel_env})):
            result = subprocess.run(
                [sys.executable, "-X", "utf8", str(SCRIPT), str(target)],
                cwd=folder,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                check=False,
            )
            assert result.returncode == 0, result.stderr + result.stdout
            assert "paths=73" in result.stdout
        assert first.is_file() and second.is_file()
        first_bytes = first.read_bytes()
        second_bytes = second.read_bytes()
        assert first_bytes == second_bytes
        assert first_bytes.endswith(b"\n") and not first_bytes.startswith(b"\xef\xbb\xbf")
        schema = json.loads(first_bytes.decode("utf-8"))
        assert len(schema["paths"]) == 73
        assert not (sentinel / "should-not-exist.db").exists()
        assert not any((sentinel / "files").iterdir()) and not any((sentinel / "backups").iterdir())
        after_catalog = _digest(BACKEND / "catalog.db") if (BACKEND / "catalog.db").exists() else None
        assert after_catalog == before_catalog
        # 干净环境导出需与已提交的契约产物字节一致。
        assert first_bytes == EXPORTED.read_bytes()
        # 同进程调用需恢复预置环境变量；未设置项也应恢复为未设置。
        original = {name: os.environ.get(name) for name in module.ISOLATED_ENV}
        try:
            for name in module.ISOLATED_ENV:
                os.environ.pop(name, None)
            missing = module.build_schema()
            assert json.dumps(missing, ensure_ascii=False, indent=2, sort_keys=True) + "\n" == EXPORTED.read_text(
                encoding="utf-8"
            )
            assert {name: os.environ.get(name) for name in module.ISOLATED_ENV} == {
                name: None for name in module.ISOLATED_ENV
            }
            os.environ.update(sentinel_env)
            in_process = module.build_schema()
            assert len(in_process["paths"]) == 73
            assert {name: os.environ.get(name) for name in module.ISOLATED_ENV} == sentinel_env
        finally:
            for name, value in original.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value


def test_openapi_export_matches_live_routes_methods_parameters_and_schemas() -> None:
    """导出文件与实时 app.openapi() 一致：73 路径、方法集合、关键参数和契约 schema。"""
    from app.main import app

    exported = json.loads(EXPORTED.read_text(encoding="utf-8"))
    live = app.openapi()
    assert exported == json.loads(json.dumps(live, ensure_ascii=False, sort_keys=True))
    assert len(exported["paths"]) == 73
    assert len(exported["components"]["schemas"]) == 47
    http_methods = {"get", "post", "put", "delete", "patch", "head", "options"}
    exported_methods = {
        method.upper()
        for operations in exported["paths"].values()
        for method in operations
        if method in http_methods
    }
    live_methods = {
        method.upper()
        for operations in live["paths"].values()
        for method in operations
        if method in http_methods
    }
    assert exported_methods == live_methods == {"GET", "POST", "PUT", "DELETE"}
    assert exported["openapi"].startswith("3.")
    assert "/api/v1/discovery-history" in exported["paths"]
    assert "/api/v1/discovery-history/{batch_id}" in exported["paths"]
    assert "/api/v1/discovery-history/{batch_id}/retry" in exported["paths"]
    retry = exported["paths"]["/api/v1/discovery-history/{batch_id}/retry"]["post"]
    assert "202" in retry["responses"]
    assert {"name": "Idempotency-Key", "in": "header", "required": True} in [
        {"name": item["name"], "in": item["in"], "required": item.get("required", False)}
        for item in retry.get("parameters", [])
    ]
    task_plan = exported["paths"]["/api/v1/task-plans"]["put"]
    assert "requestBody" in task_plan
    assert "TaskPlanDocument" in json.dumps(task_plan, ensure_ascii=False)
    tasks_get = exported["paths"]["/api/v1/tasks"]["get"]
    kind_parameter = next(item for item in tasks_get["parameters"] if item["name"] == "kind")
    assert "cleanup" in json.dumps(kind_parameter)
    assert "migrate" in json.dumps(kind_parameter)
    runtime_query = exported["paths"]["/api/v1/logs/runtime"]["get"]
    runtime_params = {item["name"] for item in runtime_query.get("parameters", [])}
    assert {"start", "end", "level", "module", "keyword", "request_id", "task_id", "page", "page_size"} <= runtime_params
    for route, method in (
        ("/api/v1/logs/runtime/policy", "put"),
        ("/api/v1/logs/runtime/maintenance", "post"),
        ("/api/v1/storage/migrate", "post"),
        ("/api/v1/files/cleanup", "post"),
        ("/api/v1/files/cleanup/policy", "put"),
    ):
        operation = exported["paths"][route][method]
        required = {
            item["name"] for item in operation.get("parameters", []) if item.get("required")
        }
        assert "Idempotency-Key" in required, (route, method)
    expire_operation = exported["paths"]["/api/v1/backups/expire"]["post"]
    assert "requestBody" not in expire_operation and not expire_operation.get("parameters")
    status_operation = exported["paths"]["/api/v1/storage/status"]["get"]
    assert "parameters" not in status_operation or not status_operation["parameters"]
    assert "requestBody" in exported["paths"]["/api/v1/storage/migrate"]["post"]
    assert "requestBody" in exported["paths"]["/api/v1/files/cleanup"]["post"]
    schemas = exported["components"]["schemas"]
    for expected in (
        "DiscoverySnapshot",
        "DiscoveryRetry",
        "DiscoveryRow",
        "ImportTask",
        "TaskPlanDocument",
        "TaskPlan",
        "TaskCleanup",
        "TaskCommand",
        "RuntimeLogConfig",
        "RuntimeLogMaintenance",
        "StorageMigrationCommand",
        "FileCleanupCommand",
        "FileCleanupUpdate",
    ):
        assert expected in schemas, expected
    assert "cleanup" in schemas["TaskPlan"]["properties"]["kind"]["enum"]
    assert "restore" not in schemas["TaskPlan"]["properties"]["kind"]["enum"]
    assert schemas["ImportTask"]["properties"]["discovery"]["anyOf"][0]["$ref"].endswith("/DiscoverySnapshot")
    assert "Idempotency-Key" in json.dumps(exported, ensure_ascii=False)


def test_generated_types_file_covers_contract_without_runtime_import() -> None:
    """schema.d.ts 含生成头、73 路径、关键操作与 schema；运行时源码不引入该类型文件。"""
    text = SCHEMA_TYPES.read_text(encoding="utf-8")
    assert "openapi-typescript" in text.splitlines()[1] and "Do not make direct changes" in text
    assert "export interface paths" in text and "export interface components" in text
    assert "export interface operations" in text
    for route in (
        '"/api/v1/discovery-history"',
        '"/api/v1/discovery-history/{batch_id}"',
        '"/api/v1/discovery-history/{batch_id}/retry"',
        '"/api/v1/task-plans"',
        '"/api/v1/tasks/history/cleanup"',
        '"/api/v1/logs/runtime"',
        '"/api/v1/logs/runtime/policy"',
        '"/api/v1/logs/runtime/maintenance"',
        '"/api/v1/backups/expire"',
        '"/api/v1/storage/status"',
        '"/api/v1/storage/migrate"',
        '"/api/v1/files/cleanup"',
        '"/api/v1/files/cleanup/policy"',
    ):
        assert route in text, route
    for schema_name in (
        "DiscoverySnapshot:",
        "DiscoveryRetry:",
        "ImportTask:",
        "TaskPlanDocument:",
        "TaskPlan:",
        "TaskCleanup:",
        "RuntimeLogConfig:",
        "RuntimeLogMaintenance:",
        "StorageMigrationCommand:",
        "FileCleanupCommand:",
    ):
        assert schema_name in text, schema_name
    assert 'kind: "refresh" | "cover" | "integrity" | "backup" | "thumbnails" | "cleanup"' in text
    assert "discovery?: components[\"schemas\"][\"DiscoverySnapshot\"] | null;" in text
    assert len({line.strip().split('"')[1] for line in text.splitlines() if line.startswith('    "/api/v1/')}) == 73
    assert '"refresh" | "cover" | "import" | "integrity" | "backup" | "restore" | "thumbnails" | "cleanup" | "migrate"' in text
    assert "schema.d.ts" not in "\n".join(
        path.read_text(encoding="utf-8")
        for path in (ROOT / "frontend" / "src").rglob("*")
        if path.suffix in {".ts", ".vue"} and path != SCHEMA_TYPES
    )
    vite_config = (ROOT / "frontend" / "vite.config.ts").read_text(encoding="utf-8")
    assert "schema.d.ts" not in vite_config


def test_openapi_package_manifest_and_lock_record_dev_dependency() -> None:
    """package.json 与 pnpm-lock.yaml 固定 openapi-typescript 开发依赖与生成脚本，不进入运行时依赖。"""
    package = json.loads((ROOT / "frontend" / "package.json").read_text(encoding="utf-8"))
    assert package["scripts"]["openapi:types"] == "openapi-typescript openapi.json -o src/api/schema.d.ts"
    assert "openapi-typescript" in package["devDependencies"]
    assert package["devDependencies"]["openapi-typescript"] == "^7.13.0"
    assert "openapi-typescript" not in package.get("dependencies", {})
    lock = (ROOT / "frontend" / "pnpm-lock.yaml").read_text(encoding="utf-8")
    assert "openapi-typescript:" in lock
    assert "specifier: ^7.13.0" in lock
    assert "version: 7.13.0(typescript@5.9.3)" in lock
    assert "openapi-typescript@7.13.0:" in lock
