"""离线导出 FastAPI OpenAPI 描述，供 openapi-typescript 生成前端类型。

不连接任何数据库：导入应用时使用临时 SQLite 路径，只读取路由与 Pydantic 模型。
临时环境变量与 sys.path 在返回前恢复，便于测试或脚本重复调用。
"""

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
ISOLATED_ENV = (
    "ANYDOOR_DATABASE_URL",
    "ANYDOOR_STORAGE_ROOT",
    "ANYDOOR_BACKUP_ROOT",
    "ANYDOOR_METADATA_HOSTS",
)


def build_schema() -> dict[str, Any]:
    """仅在隔离配置下构造应用并返回 OpenAPI 字典，不进入 lifespan。"""
    saved_env = {name: os.environ.get(name) for name in ISOLATED_ENV}
    backend_text = str(BACKEND)
    added_path = backend_text not in sys.path
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        temporary = Path(folder)
        os.environ["ANYDOOR_DATABASE_URL"] = (
            "sqlite+aiosqlite:///" + (temporary / "openapi.db").as_posix()
        )
        os.environ["ANYDOOR_STORAGE_ROOT"] = str(temporary / "files")
        os.environ["ANYDOOR_BACKUP_ROOT"] = str(temporary / "backups")
        os.environ["ANYDOOR_METADATA_HOSTS"] = ""
        (temporary / "files").mkdir()
        (temporary / "backups").mkdir()
        if added_path:
            sys.path.insert(0, backend_text)
        try:
            from app.main import app

            result: dict[str, Any] = app.openapi()
            return result
        finally:
            for name, value in saved_env.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
            if added_path and backend_text in sys.path:
                sys.path.remove(backend_text)


def main() -> int:
    parser = argparse.ArgumentParser(description="导出 OpenAPI 描述")
    parser.add_argument(
        "output",
        nargs="?",
        default=str(ROOT / "frontend" / "openapi.json"),
        help="输出 JSON 路径，默认 frontend/openapi.json",
    )
    args = parser.parse_args()
    target = Path(args.output).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    schema = build_schema()
    target.write_text(
        json.dumps(schema, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    paths = schema.get("paths", {})
    count = len(paths) if isinstance(paths, dict) else 0
    sys.stdout.write(f"OpenAPI written: {target.name} paths={count}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
