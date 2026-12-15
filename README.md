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

仅使用本机解释器运行基础测试，在根目录执行以下命令。

```powershell
node --test frontend/tests/search.test.mjs
cd backend
python -m unittest discover -s tests
```

详见[配置说明](docs/配置说明.md)、[开发进度](docs/开发进度.md)及[测试记录](docs/测试记录.md)。
