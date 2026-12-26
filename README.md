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
- 创建原生数据库快照使用 `python -m app.serve --backup-native PATH`（输出必须是不存在的新文件路径；SQLite 包含已提交 WAL，PostgreSQL 通过环境变量传递连接参数并脱敏错误）。原生快照只包含数据库，不包含 `ANYDOOR_STORAGE_ROOT`/S3 文件对象；逻辑备份 ZIP 包含共享业务表和去重资源，不包含任务、操作审计、发现历史、运行期服务状态、本机备份锁定记录与部署凭据。
- Linux Docker 与 Windows 打包入口在 `deploy/`、`scripts/package_windows.py`；部署步骤、S3 接入与恢复保护见[部署指南](docs/部署指南.md)，部署配置、日志与存储行为详见[配置说明](docs/配置说明.md)，接口与迁移说明见[API 设计](docs/API设计.md)、[数据库设计](docs/数据库设计.md)。

**0004 升级提醒**。启动新版服务前检查回收站。服务启动及运行期间每分钟检查一次，删除满 7 天且未恢复的网站将自动永久清理。需要保留的条目请在到期前恢复。详见[数据库设计](docs/数据库设计.md)。

当前正式测试命令：`frontend/` 执行 `pnpm test` 与 `pnpm build`；`backend/` 执行 `.venv/Scripts/python.exe -m pytest -q`（Linux/macOS 为 `.venv/bin/python`）。浏览器验收需要已构建前端、系统 Python 的 Playwright、Pillow、openpyxl 和本机 Edge；各 `tests/*_smoke.py` 都使用独立临时数据库、临时存储/备份/日志目录与随机回环端口，示例：`python tests/r30_smoke.py`、`python tests/r30_task_ui_smoke.py`、`python tests/r31_r19_r27_ui_smoke.py`、`python tests/r18_echarts_smoke.py`、`python tests/r18_site_ranking_smoke.py`、`python tests/r22_motion_smoke.py`。`backend/tests/test_postgres_integration.py` 的真实 PostgreSQL 用例默认跳过，设置 `ANYDOOR_TEST_POSTGRES_URL=postgresql+asyncpg://...` 指向允许创建临时 schema 的测试库后运行；2026-12-26 对隔离 PostgreSQL 18 实例设置后 3 项全部通过。

2026-12-24 补充：后端已接入 `loguru>=0.7,<1` 持久运行日志（策略、轮转、压缩、保留期归档清理与脱敏查询）和 `boto3>=1.35,<2` 存储适配；前端已按需引入 `echarts ^6.1.0` 统计图，首页不加载图表分包；网站名称拼音全拼与首字母已在写入时持久化，并由 `0018` 迁移分批回填历史网站，`0008`～`0017` 旧备份在读取/恢复时兼容补齐；视觉特效 Auto 已接入能力上限（核心数、内存、WebGL、视口宽度、DPR，最高 L3）与交互长任务负载降级/稳定恢复（仅在 Auto 可见且未减少动态效果时采样），缺失 `PerformanceObserver` 构造器的旧浏览器可跳过采样并保持能力上限。备份保留期到期自动清理已接入后台每 60 秒检查与 `POST /api/v1/backups/expire`；文件清理支持预览、策略与二次确认手动清理，后台 `monitor_file_cleanup` 每 3600 秒首轮只读检查、次轮起自动清理过期规范命名的临时与导出文件并记录摘要，无引用登记文件仍需确认后清理，清理成功同事务写 `file-cleanup` 操作审计；可配置的 `ANYDOOR_LOG_*` 见 `config/.env.example` 与[配置说明](docs/配置说明.md)。

2026-12-25 真实 S3 与 PostgreSQL 补充：内网 HTTPS VersityGW v1.12.0 已实测本地↔S3 迁移、条件写入、S3 主存储备份与恢复、独立备份桶/前缀、真实 `/files/storage-check` 探针与重启持久化；客户端使用 `when_required` 校验配置，并修复多 worker 恢复顺序、备份桶不可用时删除保护、S3→本地迁移路径及备份 S3 连接释放问题。PostgreSQL 18 隔离实库已完成迁移至 `0018`、目录/拼音/图标/统计、逻辑备份、全量恢复及 SQLite+S3 包跨库恢复。当时 Garage v2.1.0、Linux Docker 实机启动、多节点高可用、PostgreSQL→SQLite 反向跨库与大规模性能仍未验证。后续已于 2026-12-26 补充 Linux Docker 演练、隔离复测 Garage v2.1.0、完成 2000/10000/100000 站点顺序性能基线、10000 站点 16 并发读压测、PostgreSQL 16 并发混合读与 60 秒读/写浸泡、单机灾难恢复与并发演练、经用户授权的 PostgreSQL 真库门控、反向跨库恢复与只读预检，以及 PostgreSQL 原生 `pg_dump`/`pg_restore` 演练和测试端点 TLS 证书轮换，见下文。详见[部署指南](docs/部署指南.md)与[测试记录](docs/测试记录.md)。

2026-12-26 Windows 与真实 S3 补充：Windows 10 隔离实例与内网 HTTPS VersityGW v1.12.0 已实测本地↔S3 迁移、真实 `/files/storage-check`、独立 `anydoor-backups` 桶 `win-verify` 前缀备份、校验/预览/下载/全量恢复/删除、Windows 重启后 `active=s3, overridden=true` 持久化及回迁本地，输出 `WINDOWS + REAL S3 PASS`。该验证经 SSH 隧道与自签测试证书公钥完成。Windows 系统服务注册不在当前需求与技术选型范围内，交付仅包含离线包与启动脚本；全新干净机器、生产证书链与正式反向代理发布仍未验证，其余边界见[部署指南](docs/部署指南.md)与[测试记录](docs/测试记录.md)。

2026-12-26 Windows 离线包补充：修复全新空目录仅执行 `start.ps1 -Initialize` 后默认 `data/files` 未创建的问题。未显式配置 `ANYDOOR_STORAGE_ROOT` 时，`app.serve --init` 与正常启动会自动创建默认 `files/`（SQLite 为数据库同目录，非 SQLite 为应用 `data/files`）；显式配置的目录仍须预先存在且可写，`--check` 与 `--backup-native` 保持只读。本次最终复验包（未跟踪临时产物）`.tmp-r30/winpkg-new2/AnyDoor.zip` 为 34,102,644 字节、SHA-256 `3044632359d1c5b72bf70917afd8e24b6cee4c994f06048cf912b5bf5e660bca`、实测 157 个文件条目与 36 个 wheel。全新隔离目录离线安装、空目录初始化自动创建 `data/files`、默认策略启动后的真实 API/存储探针与 Edge 验证均通过，输出 `独立 Windows 离线部署包复验通过`；新增回归 `backend/tests/test_deploy.py::test_serve_prepares_default_local_storage_root_without_touching_check` 所在文件 5 项通过，后端全量 272 passed/3 skipped。旧包 `.tmp-r30/winpkg/AnyDoor.zip` 不含本次修复，详见[部署指南](docs/部署指南.md)与[测试记录](docs/测试记录.md)。

2026-12-26 Linux Docker 补充：修复空卷启动时镜像未创建 `/data/files`、`/data/logs` 导致 `StorageSettings` 校验失败的问题，`deploy/linux/Dockerfile` 现预创建 `/data`、`/data/files`、`/data/logs`、`/backups`（`anydoor:anydoor`、`750`），标准镜像部署无需手工 `mkdir`。隔离 Compose 项目 `anydoor-drill` 已在单节点、SQLite 本地存储、虚构数据与自建镜像范围内完成空卷初始化、本地存储探针、`0017` 旧镜像建库、升级门禁、`--backup-native`、Alembic 升级至 `0018`、拼音检索、升级后新增站点及回退到升级前数据库快照与旧镜像。`backend/tests/test_deploy.py` 新增目录覆盖断言后为 6 passed，后端隔离全量为 273 passed/3 skipped/6 warnings/12 subtests passed，`mypy` 83 个源文件与 Ruff 通过。标准初始化、升级与回退步骤见[部署指南](docs/部署指南.md) v1.5，完整证据见[测试记录](docs/测试记录.md) v1.46。本次演练不覆盖多节点高可用、S3 容器化部署或生产灾备，其余未验证边界保持记录。

2026-12-26 Garage v2.1.0 兼容性复测：开发方在服务器 `172.14.199.245` 隔离内部网络使用镜像 `docker.1ms.run/dxflrs/garage:v2.1.0`、独立卷与 `garage.toml` 启动 Garage v2.1.0，未发布宿主机端口，测试后容器、网络、卷、目录与临时脚本均已清理。使用 AnyDoor 镜像内 boto3 `1.45.7` 和与 `S3Storage` 相同的客户端配置探针时，`head_bucket` 返回 200，首次 `put_object(..., IfNoneMatch="*")` 返回 200，对同一 Key 第二次同类写入仍返回 200，未返回 412 `PreconditionFailed`，并覆盖原对象。随后 `get_object` 读回 24 字节 `second-content-different`，与第二次写入一致。Garage v2.1.0 仍忽略 `IfNoneMatch="*"`，无法满足 AnyDoor 条件写入去重与防覆盖契约，不列入支持的 S3 兼容服务。当前已支持并实测的 S3 兼容服务为 HTTPS VersityGW v1.12.0。右侧核对 `S3Storage.put()` 契约并复跑 `tests/test_files.py::test_s3_adapter_offline_failures_redaction_and_conditional_put` 为 1 passed in 1.15s。同轮隔离 PostgreSQL 16 替代尝试均因 `postmaster.pid: Operation not permitted` 失败，`pip download pgserver` 被自动审批以 Auto-Mode Bypass 拦截并停止，相关容器与卷已清理。后续经用户明确授权，已在隔离 PostgreSQL 18 容器完成反向跨库恢复与两项真库门控用例，见下段。详见[部署指南](docs/部署指南.md) v1.6、[API 设计](docs/API设计.md) v1.37、[配置说明](docs/配置说明.md) v1.15、[技术选型](技术选型.md) v1.9 与[测试记录](docs/测试记录.md) v1.47。

2026-12-26 隔离性能基线补充：完成 Windows 本机 2000/10000 站点级与 Linux 隔离容器 10000 站点级 SQLite 单进程顺序单连接基线，使用确定性虚构 `example.invalid` 数据、临时 SQLite revision `0018` 与真实 `app.serve`，分别采样 20/15 次请求与 10 次访问计数写入。Windows 2000 站点（2016 小时行、1,757,184 字节）目录与统计接口 p50 约 5.3～29.5 ms，名称首字母检索 p50 48.4 ms、p99 211.2 ms，访问写入 p50 16.0 ms。Windows 10000 站点（10008 小时行、7,962,624 字节）目录与统计接口 p50 约 11.5～35.6 ms，名称首字母检索 p50 54.8 ms、p99 215.8 ms，访问写入 p50 22.0 ms。Linux 容器 10000 站点档目录与统计接口 p50 约 9.9～48.5 ms，名称首字母检索 p50 59.8 ms、p99 161.6 ms，访问写入 p50 11.2 ms。右侧用同一脚本独立复跑 Windows 2000/10000 两档，数据库规模与延迟量级可复现。30 日趋势与后端检索约 50～70 ms，为主要热点，其余目录与统计接口整体约 5～50 ms。10000 站点时后端检索超过 `MAX_SEARCH_ROWS=5000` 返回空结果并由浏览器回退，脚本统计的是后端 API 延迟。上述 2000～10000 站点顺序基线不代表并发多用户、PostgreSQL、百万级目录、真实大文件迁移或长时间浸泡性能，也不构成固定 SLA；10 万站点与 16 并发读补充见下段。详见[部署指南](docs/部署指南.md) v1.7 与[测试记录](docs/测试记录.md) v1.48。

2026-12-26 更大规模与并发读性能补充：Linux 隔离容器使用正式镜像 `anydoor:stage0018`、`--network none`、非 root 与临时 SQLite revision `0018`，完成 100,000 站点、100,008 小时行、78,266,368 字节顺序单连接基线，启动就绪 4.6 s、每接口 10 样本。目录分页 p50 约 12.9～17.0 ms，`catalog/state` 68.1 ms、`overview` 67.6 ms、`popular` 68.8 ms、`day-ranking` 91.4 ms、`trend` 154.6 ms、`inactive` 246.3 ms 且响应 2,163,152 B，后端检索 p50 约 56.9～60.6 ms、响应 127 B，访问写入 p50/p95 为 11.3/14.3 ms。另在 10,000 站点上完成 16 并发客户端混合只读压测，16×40 共 640 次请求、0 错误，总吞吐 37.4 req/s、均值 382.1 ms、p50 82.2 ms、p95 1914.7 ms、p99 2079.9 ms、max 2318.9 ms，出现明显尾部延迟。右侧在 Windows 本机独立复跑 100,000 站点顺序档与 16 并发读，复现规模趋势与 0 错误，并发读 p95 分别为 1914.7 ms（Linux 容器）与 928.9 ms（Windows 本机）。SQLite 已覆盖 1 千～10 万站点顺序单连接与 1 万站点 16 并发读；PostgreSQL 并发读与 60 秒读/写浸泡补充见下段。详见[部署指南](docs/部署指南.md) v1.12 与[测试记录](docs/测试记录.md) v1.53。

2026-12-26 PostgreSQL 并发读与 60 秒读/写浸泡补充：服务器隔离 `anydoor-pgperf-db`（`postgres:18-alpine`、`--security-opt seccomp=unconfined`、独立卷 `anydoor-pgperf-vol` 与网络 `anydoor-pgperf-net`，未发布宿主端口，随机密码不输出）的临时库执行 Alembic 至 `0018`，写入 10,000 个虚构站点、10,008 条小时访问行，seed 4.5 s；同网络一次性容器以非 root `10001` 运行脚本与真实 `app.serve`。16 并发混合读 480 次、0 错误，吞吐 90.9 req/s、均值 165.8 ms、p50 140.6 ms、p95 363.2 ms、p99 541.3 ms、max 677.8 ms；4 并发持续读 60 秒 5,567 次、0 错误，吞吐 92.8 req/s、p50 21.3 ms、p95 136.1 ms、p99 166.2 ms、max 289.4 ms，RSS 从 138,124 KiB 到 142,200 KiB（约 +4 MiB）。服务器隔离 SQLite 容器（`anydoor:stage0018`、`--network none`、非 root、临时目录）先用真实 API 预置 20 个站点，再以 4 并发客户端持续写入 60 秒，成功写入 4,466 次（新增站点 1,318、访问计数 3,148）、0 错误，写吞吐 74.2 req/s、p50 27.1 ms、p95 144.4 ms、p99 743.0 ms、max 2458.3 ms，RSS 从 136,264 KiB 到 138,456 KiB（约 +2 MiB），`sites_after=1338`、`visit_total=3148`、`quick_check=ok`。右侧核对 `pg_perf_soak.py` 与 `sqlite_soak.py`，未直接连接远端 PostgreSQL，并在 Windows 本机完成 5 秒 4 并发 SQLite 写入冒烟，281 次成功写入、0 错误、`quick_check=ok`。已完成 60 秒级读/写浸泡与 16 并发 PostgreSQL 混合读；小时级长时间浸泡、百万级与 PostgreSQL 写并发仍未验证。结果仅记录隔离 SQLite/PostgreSQL 的短时并发与稳定性边界，不构成 SLA。详见[部署指南](docs/部署指南.md) v1.12 与[测试记录](docs/测试记录.md) v1.53。

2026-12-26 灾难恢复与并发补充：单机隔离演练从外部保存的逻辑备份 ZIP 在新初始化的 SQLite 与空 `files` 目录上恢复 3 个虚构站点及 3 个 PNG 图标，站点名称、ID 与图标 SHA-256 全部一致，拼音检索和存储探针正常。单进程 16 线程并发新增不同网站为 8 个 201、8 个按 `BODY_SLOTS=8` 返回 429，分批补充后目录为 16 条；8 线程并发相同 URL 为 1 个 201、7 个 409，6 线程并发旧版本编辑为 1 个 200、5 个 409。双进程指向同一临时 SQLite 与文件目录时，目录版本一致，跨进程同 URL 并发为 1 个 201、7 个 409，旧版本编辑返回 409 并保留先写更新，跨进程读取 `visit_count=3`。右侧独立复跑两项演练均通过。该验证不覆盖真实机房级灾备、异地多副本、自动化编排、多节点高可用、跨进程 SSE 广播、PostgreSQL 并发或长时间 SQLite 写锁争用。详见[部署指南](docs/部署指南.md) v1.8 与[测试记录](docs/测试记录.md) v1.49。

2026-12-26 PostgreSQL 真库补充：经用户明确授权，开发方在服务器 `172.14.199.245` 使用 `--security-opt seccomp=unconfined` 启动临时隔离容器 `anydoor-pgtest-db`（`postgres:18-alpine`、独立命名卷与网络，仅发布 `127.0.0.1:15432`），本机经 SSH `direct-tcpip` 隧道访问。设置 `ANYDOOR_TEST_POSTGRES_URL` 后 `backend/tests/test_postgres_integration.py` 为 3 passed, 1 warning in 11.06s，此前跳过的真实 PostgreSQL 目录/检索/统计/备份恢复及 SQLite+S3→PostgreSQL 跨库两项门控用例全部执行通过。另完成 PostgreSQL→SQLite 反向跨库恢复：源 PostgreSQL 创建 2 个虚构站点与 PNG 图标并生成 3,207 B 逻辑包，在全新 SQLite 实例上传、预览并全量恢复，站点名称与图标 SHA-256 一致，校验 `database_type=postgresql, websites=2`，输出 `REVERSE CROSS-DB RESTORE PASS`。隔离实例上 `app.serve --check` 返回 PostgreSQL 0018、`pending_revisions=[]`、`sqlite_integrity_checked=false`，`--init` 以退出码 1 拒绝并提示“此入口仅初始化全新 SQLite 文件”，输出 `PG CHECK PASS`。测试后容器、卷、网络与临时目录均已清理，端口 15432 已释放，主服务及既有 `sub2api`、`bomsystem` 容器未变。该验证不覆盖 PostgreSQL 高可用、PostgreSQL 写并发性能压测、百万级目录、多节点广播、S3 对象锁或机房级灾备。详见[部署指南](docs/部署指南.md) v1.12、[数据库设计](docs/数据库设计.md) v1.15、[配置说明](docs/配置说明.md) v1.17、[技术选型](技术选型.md) v1.11 与[测试记录](docs/测试记录.md) v1.53。

2026-12-26 PostgreSQL 原生备份与 TLS 证书轮换补充：在隔离 PostgreSQL 18 容器中，以基于 `anydoor:stage0018` 添加 PGDG `postgresql-client-18` 的临时演练镜像（`pg_dump`/`pg_restore 18.7`）执行 `python -m app.serve --backup-native /out/native-src.dump`，生成 28,739 B、0600 权限的 custom 格式 dump，`pg_restore --list` 回读列出 36 个 TABLE/SEQUENCE 条目。清空目标库后以 `pg_restore --no-owner --exit-on-error` 回灌退出码 0，`app.serve --check` 返回 PostgreSQL `0018`，真实服务读取到虚构站点“原生备份验证站”。临时演练镜像、容器、卷、网络与目录均已清理，标准运行时镜像未内置 PostgreSQL 客户端，生产启用 PostgreSQL 原生备份前须提供匹配主版本的 `pg_dump`（建议同时提供 `pg_restore`）。服务器 `/opt/anydoor` 测试端点还完成自签测试证书轮换，验证原地替换 `tls/cert.pem` 与 `tls/key.pem` 并只重建 `s3test` 时，`anydoor` 的 boto3 客户端仍持旧 `AWS_CA_BUNDLE` 信任链，`storage-check` 失败，重建 `anydoor` 后恢复全 `true`。同源 S3 部署轮换自签或内部 CA 时应同时重建 `s3test` 与 `anydoor` 容器，例如 `docker compose up -d --force-recreate s3test anydoor`。该验证限定单节点隔离 PostgreSQL、自签测试端点与测试部署，不覆盖生产 CA、生产证书链或正式反向代理发布。详见[部署指南](docs/部署指南.md) v1.12、[配置说明](docs/配置说明.md) v1.17 与[测试记录](docs/测试记录.md) v1.53。

OpenAPI 契约与前端类型（2026-12-23 补充）：离线导出后端 OpenAPI 到 `frontend/openapi.json`，再生成 `frontend/src/api/schema.d.ts`（仅开发依赖 `openapi-typescript 7.13.0`，不进入生产包）。导出脚本在干净环境、临时 SQLite/存储/备份路径与空元数据白名单下运行，不进入 lifespan、不连接工作库、不启动后台任务；修改接口或模型后重新执行：

```powershell
backend\.venv\Scripts\python.exe -X utf8 scripts\export_openapi.py
cd frontend
pnpm install --frozen-lockfile
pnpm openapi:types
```

当前导出含 73 条路径、47 个 schema；生成类型文件头注明自动生成勿手改，现有运行时接口校验保持不变。契约导出与类型产物的自动化验证位于 `backend/tests/test_openapi_export.py`。

详见[配置说明](docs/配置说明.md)、[开发进度](docs/开发进度.md)及[测试记录](docs/测试记录.md)。
