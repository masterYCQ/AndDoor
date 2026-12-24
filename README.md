# 任意门 AnyDoor

首阶段目录工程已在 Windows 本机完成 SQLite 联调，限本机开发。运行环境为 Python 3.13、uv、Node.js 24 以上及 pnpm 11。首次运行仅使用全新空库。依赖按 `uv.lock` 和 `pnpm-lock.yaml` 安装。浏览器验收另需系统 Python 安装 Playwright 和本机 Edge，构建后从根目录执行 `python tests/browser_smoke.py`，该脚本使用独立临时库。

```powershell
cd frontend
pnpm install --frozen-lockfile
pnpm test
pnpm build
cd ../backend
uv sync --frozen
uv run pytest
uv run alembic upgrade head
uv run uvicorn app.main:app --host 127.0.0.1 --port 8080 --no-access-log
```

打开 `http://127.0.0.1:8080/`。开发时可另开终端在 `frontend/` 执行 `pnpm dev`，开发代理保留原始 Host。FastAPI 启动时检测前端产物，首次构建后需重新启动后端。已有业务库升级前先校验并备份。

部署与数据保护（2026-12-22 补充）：

- 正式单进程入口为 `python -m app.serve`；升级或启动前可用 `python -m app.serve --check` 只读核对 SQLite 完整性与迁移版本并输出 JSON，不启动 Web 服务或后台任务；Windows 服务脚本可用 `deploy/windows/start.ps1 -Check`。
- 创建原生数据库快照使用 `python -m app.serve --backup-native PATH`（输出必须是不存在的新文件路径；SQLite 包含已提交 WAL，PostgreSQL 通过环境变量传递连接参数并脱敏错误）。原生快照只包含数据库，不包含 `ANYDOOR_STORAGE_ROOT`/S3 文件对象；逻辑备份 ZIP 包含共享业务表和去重资源，不包含任务、操作审计、本机备份锁定记录与部署凭据。
- Linux Docker 与 Windows 打包入口在 `deploy/`、`scripts/package_windows.py`；部署配置、日志与存储行为详见[配置说明](docs/配置说明.md)，接口与迁移说明见[API 设计](docs/API设计.md)、[数据库设计](docs/数据库设计.md)。

**0004 升级提醒**。启动新版服务前检查回收站。服务启动及运行期间每分钟检查一次，删除满 7 天且未恢复的网站将自动永久清理。需要保留的条目请在到期前恢复。详见[数据库设计](docs/数据库设计.md)。

当前正式测试命令：`frontend/` 执行 `pnpm test` 与 `pnpm build`；`backend/` 执行 `.venv/Scripts/python.exe -m pytest -q`（Linux/macOS 为 `.venv/bin/python`）。浏览器验收需要已构建前端、系统 Python 的 Playwright、Pillow、openpyxl 和本机 Edge；各 `tests/*_smoke.py` 都使用独立临时数据库与随机回环端口，示例：`python tests/r30_smoke.py`、`python tests/r30_task_ui_smoke.py`。

OpenAPI 契约与前端类型（2026-12-23 补充）：离线导出后端 OpenAPI 到 `frontend/openapi.json`，再生成 `frontend/src/api/schema.d.ts`（仅开发依赖 `openapi-typescript 7.13.0`，不进入生产包）。导出脚本在干净环境、临时 SQLite/存储/备份路径与空元数据白名单下运行，不进入 lifespan、不连接工作库、不启动后台任务；修改接口或模型后重新执行：

```powershell
backend\.venv\Scripts\python.exe -X utf8 scripts\export_openapi.py
cd frontend
pnpm install --frozen-lockfile
pnpm openapi:types
```

当前导出含 65 条路径、42 个 schema；生成类型文件头注明自动生成勿手改，现有运行时接口校验保持不变。契约导出与类型产物的自动化验证位于 `backend/tests/test_openapi_export.py`。

详见[配置说明](docs/配置说明.md)、[开发进度](docs/开发进度.md)及[测试记录](docs/测试记录.md)。
