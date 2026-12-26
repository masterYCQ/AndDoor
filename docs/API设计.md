# AnyDoor API 设计

文档版本 v1.37 · 最后更新 2026-12-26

**已确认**。本文件记录完整版接口开发规范，关联[技术选型](../技术选型.md)第 15、16、19 项及[需求文档](../需求文档.md)中的 R27、R28、R29、R30、R31、R32。开发流程见[仓库协作规范](../AGENTS.md)。首阶段源码见 `backend/app/main.py`，已完成首轮 SQLite 联调。`POST websites/preview` 为只读预览，接收 `urls` 数组（1 至 100 项），返回规范化网址和 `ready`、`duplicate`、`invalid`、`exists` 或 `trash` 状态，不读取目标网站。确认后客户端逐条调用新增接口，提交时重新判重。以下路径相对 `/api/v1/`，写入均要求 UUID 格式 `Idempotency-Key`，成功返回 `data.id`。后续章节中的示例仅说明目标约定。

- `GET catalog` 接受 `page` 和 `page_size`（默认 1、200，上限每页 200），返回分页网站、分类 `categories` 与目录 `version`。回收站记录以 `deleted_at` 区分。
- `POST categories` 接受 `name`。`POST websites` 要求 `url`，可传 `name`、`category_id`、`description`、`owner`、`contact`。`PUT websites/{site_id}` 完整替换，另需 `version`。
- `DELETE websites/{site_id}?version=N` 软删除，`POST recycle-bin/{site_id}/restore` 请求体传 `version`。版本冲突或重复网址返回 409。

## 1. 资源与请求

- 使用 `/api/v1/`、UTF-8 和 RESTful 资源路径。集合使用英文复数名词，固定路径词组用 `kebab-case`，查询参数和 JSON 字段用 `snake_case`。时间点内部统一 UTC，传输使用带时区的 ISO 8601 格式。
- GET 只读，POST 创建资源或触发操作，PUT 完整替换，PATCH 局部更新，DELETE 按业务删除。网站删除按 R06、R07 进入回收站，禁止增加手动永久删除或清空接口。特殊操作用明确动作路径，例如 `POST /api/v1/recycle-bin/{id}/restore`。禁止用一个接口分派无关操作。
- 内网免登录，执行 R32 的部署边界和请求安全校验。搜索词、联系方式等敏感条件通过请求体传递，避免出现在 URL 中。请求体同样遵守 R31，禁止记录原文。个人收藏和访问历史留在浏览器。
- Pydantic 校验路径、查询、请求体和响应。明确长度、范围、枚举、集合与请求体上限，区分缺失、空串、`null`、`false` 和 `0`。服务端最终判定业务规则。响应模型只输出允许字段，不直接序列化数据库实体。

## 2. 响应、错误与追踪

普通 JSON 成功和失败响应均包含 `code`、中文 `message`、`data`、`request_id`。无业务数据时 `data` 可为 `null`。每次请求分别追踪，同一幂等操作的重试也使用本次请求 ID。文件、图片和 SSE 使用实际媒体类型，204、304 不发送响应体。无 JSON 响应时通过响应头提供请求 ID。

| HTTP 状态 | 语义 |
| --- | --- |
| 200、201、202 | 同步成功、已创建、异步任务已受理 |
| 204、304 | 成功且无响应体、条件读取命中缓存 |
| 400、403、404 | 请求格式错误、安全策略拒绝、资源不存在 |
| 409、412 | 业务或版本冲突、HTTP 前置条件不满足 |
| 413、415、422、429 | 内容过大、媒体类型不支持、字段校验失败、频率超限 |
| 500、503 | 内部异常、服务暂时不可用 |

集中维护稳定的大写下划线错误码、含义和 HTTP 映射。业务模块可用 `WEBSITE_ALREADY_EXISTS`、`WEBSITE_IN_RECYCLE_BIN` 等区分处理方式。字段错误在 `data.errors` 中逐项提供 `field`、`code`、`message`，不回显敏感输入。客户端按错误码分支，禁止匹配中文提示。异常响应不得暴露堆栈、SQL、内部路径或密钥。

以下示例分别表示创建任务已受理（202）和编辑冲突（409）。

```json
{"code":"TASK_ACCEPTED","message":"任务已受理","data":{"task_id":"task_001","status":"pending"},"request_id":"req_001"}
```

```json
{"code":"VERSION_CONFLICT","message":"网站已被修改，请对比最新内容","data":{"current_version":6},"request_id":"req_002"}
```

## 3. 查询、资源限制与文件

- 页码分页使用 `page`、`page_size`，响应 `data` 包含 `items`、`total`、`page`、`page_size`。建议从第 1 页开始，默认 20 条，最多 200 条。排序字段 `sort_by` 和方向 `sort_order` 用白名单，末尾追加唯一稳定排序键。明确筛选条件组合方式。连续日志可用游标并单独声明返回结构。
- 普通列表禁止无界读取。目录和索引同步使用专用版本同步接口。按端点限制批量规模、请求耗时、并发和频率，避免大结果集占满内存。具体限制值待配置及性能规范确定。
- 上传按 R27、R32 流式校验实际字节数、格式、文件内容、路径及图片像素，安全处理 SVG 和压缩包。按 SHA-256 去重，区分文件去重与业务提交幂等。失败清理本次临时资源，保留其他记录引用的文件。
- 下载使用稳定资源标识，限制可访问范围，设置正确的 `Content-Type` 和安全的下载文件名。大文件分块传输，断开时释放流。备份及敏感文件禁止公共缓存和持久缓存。流开始后出错时终止传输并脱敏记录，禁止混入 JSON 错误正文。

## 4. 幂等、并发与事务

- 新增、导入、批量删除、排序、上传、备份、恢复、任务创建及共享配置写入应防重复。建议使用 `Idempotency-Key`。一次用户操作生成一个键，网络重试沿用原键，新操作生成新键。仅对安全读取和受幂等保护的写入有限退避重试。
- 以操作范围和键原子登记请求，比较包含目标、内容和前置版本的请求摘要。相同键不同内容返回 409。相同内容执行中返回已有状态或任务 ID，完成后复用业务结果。已完成请求的重试先识别原结果，避免误判为新的旧版本写入。不得复用原请求的追踪 ID。
- 业务变更与幂等结果或任务关联应一致持久化。失败时区分已回滚和结果未知，结果未知先核对实际状态。禁止超时后盲目重放。清理仅处理超过保留期且已结案的记录，保留期和清理周期待数据库及配置规范确定。过期后仍须执行唯一性、版本和高影响操作保护。
- 编辑网站、分类、共享排序、规则和设置时提交读取版本，服务端以条件更新原子校验。版本不符返回 409，使用 `If-Match` 时前置条件失败返回 412。返回安全的冲突信息供重新查询，前端保留草稿以便对比。恢复按 R20 复核预览，过期重新确认，保护性备份成功后才可写入。
- 共享变更及数据版本同事务提交。提交后按范围失效缓存并推送事件，回滚不得发布成功通知。

## 5. 批量与后台任务

- 先声明原子操作或允许部分成功。原子操作失败整体回滚。允许部分成功时返回 `total`、`success`、`failed`、`skipped` 与逐项结果，三类计数之和等于总数。每项用原始序号或稳定标识关联输入，附状态、错误码和原因。只重试失败项，禁止把部分成功报告成全部成功。
- 耗时操作进入 R30 任务中心。持久化后返回 202、`task_id` 及当前状态。任务详情可查询进度、结果和允许操作。暂停、继续、取消、重试须校验任务能力和状态。请求断开后查询实际任务结果。恢复或数据库迁移中断禁止自动重放。

## 6. SSE、补偿与缓存

- FastAPI 使用 `StreamingResponse` 提供 `text/event-stream`，前端通过 `EventSource` 集中管理连接、心跳及重连。事件按资源和动作命名，例如 `catalog.changed`、`task.progress`。明确事件 ID、结构版本、资源或任务 ID 及对应数据版本或进度序号。推送最少必要数据，实时日志同样执行 R31 脱敏。
- 去重并忽略过期事件。发现版本缺口时补查权威数据，差异不可用时重新同步。打开页面、重新聚焦或重连时复核共享版本和未完成任务。SSE 不可用时轮询共享版本及活动任务，后台暂停常规轮询，网络错误退避。任务结束停止对应轮询，推送恢复且补偿成功后停止降级轮询。频率建议见技术选型第 15 项。
- 按 R28 使用 ETag 与 `If-None-Match` 支持条件读取，未变化时返回 304。静态资源使用版本化地址。共享缓存不得混入个人状态。敏感响应使用 `Cache-Control: no-store`，避免错误响应长期缓存。清理缓存保留浏览器个人数据。

## 7. 契约、兼容与验证

- 正式接口纳入 OpenAPI，声明方法、路径、用途、输入限制、必填及可空字段、默认值、媒体类型、返回模型、状态码、错误码、幂等要求、异步行为及成功和失败示例。另列 SSE 事件结构与补偿规则。接口变更同步更新本文、OpenAPI 和 `openapi-typescript` 生成的前端类型。
- 同一 API 主版本保持向后兼容。删除或更名字段、改变类型及语义、增加必填项等破坏性变更须先确认，明确版本切换和迁移安排。弃用时保留原契约记录，标注替代接口和迁移方式。
- 按影响范围验证正常请求、缺失和非法参数、边界值、稳定排序、条件缓存、限流、文件异常、脱敏及实际响应与 OpenAPI 的一致性。涉及数据访问时覆盖 SQLite、PostgreSQL 及受影响的存储组合。
- 对照 R29、R30 验证并发同键仅执行一次、同键异内容冲突、备份响应丢失后复用任务、旧版本提交保留草稿、回滚无推送、批量结果可追踪、超时与取消、断线轮询、重连补偿及过期事件不回退。按[仓库协作规范](../AGENTS.md)记录实测和未验证项。

## 分类维护接口（R11～R13）

`PUT categories/order` 接收完整无重复的 `ids` 和目录 `version`，成功返回空 data。`PUT categories/{category_id}` 接收 `name` 和目录 `version`。`DELETE categories/{category_id}?version=N` 校验确认时的目录版本，原子转移网站并删除分类。三者均需幂等键，旧版本、内置保护及重名返回 409。

发现结果流程复用 `POST /api/v1/categories`（请求体 `{name}`，1～60 字符且去除首尾空白，创建为共享自建一级分类并返回 201 `{id}`）。需 UUID 格式 `Idempotency-Key`：同键同内容重放返回原分类编号且不新增或推进版本，同键异内容返回 409 `IDEMPOTENCY_CONFLICT`；不同键提交已有分类名（含内置“未分类”）返回 409 `CATEGORY_EXISTS`，空名、超长、多余字段、缺失或非法幂等键返回 422。该接口仅新增分类本身，不自动收录网站、不修改发现结果中的勾选或分类；用户点击“应用到全部勾选项”并确认收录后，收录任务按选定 `category_id` 写入网站。

## 网站管理（R18、R24～R26）

目录项目增加 `position`、`pinned`（0 或 1）、`updated_at`、`visit_count`、`icon`。客户端合并分页后排序。以下写入沿用 `Idempotency-Key`，同键异参返回 409，参数校验失败返回 422。

- `PUT websites/order` 提交 `category_id`、目录 `version` 和分类内全部正常网站的 `ids`（1～10000 项，按默认位置保留置顶槽位）。拒绝跨组、遗漏及重复，成功返回空 data。
- `POST websites/batch` 提交 1～500 个互异的 `items`（`id` 和网站 `version`）。`action=update` 指定 `category_id`、布尔 `pinned`、`owner`、`contact` 中至少一项。省略保留，空串清空维护字段，拒绝 null。`action=delete` 仅软删除。版本冲突整批回滚并返回 409，成功返回 `total/success/failed/skipped/items`。
- `POST websites/{site_id}/visit` 无请求体，累计与小时统计同事务提交，目录和网站版本保持不变。
- `POST websites/{site_id}/refresh` 提交网站 `version`，成功返回 `id`。获取失败返回 409 和 `REFRESH_FAILED`。客户端逐站调用，各自提交并可重试失败项。

## 团队热门（R14、R17、R18）

`GET /api/v1/websites/popular` 为只读接口。`period` 可取 `today`、`7d`（默认）、`30d`、`all`，其他值返回 422。`data` 含 `period` 和 `items`，每项仅返回 `id`、`visits`（周期内次数）和 `last_visit`（最后有效访问的 UTC 时间）。无访问返回空数组。

当前按北京时间自然日计算，含今天，从首日零点至当前小时。全部历史读取累计值。仅展示正常且有访问的网站，按次数降序、最近访问降序、ID 升序取前 10。

## 回收站到期同步（R07、R15）

`GET /api/v1/recycle-bin/expired` 可选 UUID 游标 `after`，返回 `data.ids`（升序，最多 200 个已清理的网站 ID）与 `data.next`（下一页游标或 null）。仅目录缺少本地记录时查询，不上传个人列表。恢复接口在满 7 天时即拒绝恢复并返回 409，即使后台尚未清理。无手动永久删除接口。

## R03 目录检索键

`GET /api/v1/catalog` 的每个网站返回字符串 `pinyin` 和 `initials`，读取时直接使用 `websites.pinyin` / `websites.initials` 持久化列，不再逐项按名称临时计算。写入路径（新增、改名、自动刷新自动名称、后台导入）通过 `backend/app/services/phonetics.py` 的 `search_keys()` 在落库时生成，规则为 pypinyin 按完整名称生成词组读音并保留小写英文字母与数字；进程内以 4096 项缓存复用近期读音结果。历史网站的检索键由 `0018_website_phonetics.py` 迁移按现有名称回填（含回收站），阶段运行期按 500 项分批更新。改名或自动刷新名称后使用新键检索，手动名称在自动刷新时保持原值与原键；检索键只用于匹配，不替代展示名称。查询词、收藏和个人频次继续在浏览器内处理。

## R28 浏览器目录缓存（2026-12-17）

`GET /api/v1/catalog/state` 返回服务启动标识 `generation`、目录版本 `version`、含回收站的网站数 `total`、回收站数量 `deleted` 和现存网站累计访问 `visits`。访问不递增编辑版本。`GET /api/v1/catalog` 默认仍返回全部，传 `deleted_only=true` 时仅分页返回回收站，total 为过滤后总数。

## R03、R28 后端候选检索（2026-12-17）

只读 `POST /api/v1/catalog/search` 请求 `{"terms":[{"field":"name","value":"cqyh"}]}`。1～16 个 AND 条件，值长 1～256，字段为空字符串或 name、ip、port、cat、owner。禁止 fav 和附加属性。返回 data.version 与候选 ids（未排序，可能包含待纠错项）；超过 5000 个正常网站时 ids 为 null，须本地完整检索，不能视为空结果。名称条件按 `name`、持久化 `pinyin` 与 `initials` 做子串匹配，不再在候选扫描中逐行调用拼音生成；对 4～64 个纯小写字母查询仍保留基于名称字母片段的长度预筛，拼写纠错口径不变。

## R28 服务端业务缓存（2026-12-17）

`GET /api/v1/cache` 查看当前服务进程未过期的分类和团队热门缓存，`DELETE /api/v1/cache` 幂等清除这两类副本并返回状态。data.entries 为槽数，data.bytes 为 JSON 字节估算，不含浏览器目录和拼音缓存。不写数据库。

> 2026-12-22 更新：服务端 `BusinessCache` 现为七个未过期槽位：`categories`（1800 秒，按目录版本签名）、`settings`（1800 秒，按 `shared_settings.site.version` 签名，命中直接复用 `SiteSettings`）、`overview`（300 秒，签名 `(目录版本, 累计访问数, 北京时间今日)`）、`today`/`7d`/`30d`/`all`（各 60 秒，按目录版本与访问统计签名）。`GET /settings` 与 `GET /statistics/overview` 分别经 `cached_settings`/`overview(..., cache)` 读取；目录写操作、访问计数、跨日和设置 `PUT`/全量恢复改变相应版本后自动重算。`DELETE /cache` 一次性清空全部七槽并切断在途旧读取回填，`GET /cache` 的 `entries` 统计全部未过期槽位、`bytes` 按 JSON 序列化估算（Pydantic 模型先 `model_dump(mode="json")`）。幂等重放不推进设置版本；`GET /cache` 与清除本身不写数据库。

## R29 共享目录实时通知（2026-12-17）

GET /api/v1/events 返回 text/event-stream，ready 与 catalog.changed 的 id 为启动标识:递增序号，JSON 数据含 schema=1、resource=catalog、sequence（通知序号，非编辑版本）。闲置 15 秒发送 heartbeat，内容 alive。单进程合并通知，不留历史，首次及重连核对 /api/v1/catalog/state。

## R29 单站编辑冲突（2026-12-18）

`PUT /api/v1/websites/{site_id}` 仍以请求体 `version` 做原子校验。旧版本、记录已删除或目标不存在返回 409 `VERSION_CONFLICT`；分类被删除返回 409 `CATEGORY_MISSING`。客户端收到这两类错误后补查目录并展示最新内容，保留未保存草稿；合并到草稿只在前端更新基线与字段，不自动重放写入，需用户再次确认。同一 `Idempotency-Key` 重试相同内容返回首次结果且不推进版本；同键异内容返回 409 `IDEMPOTENCY_CONFLICT`。

## R14 最近添加与 R23 首页布局（2026-12-18）

最近添加视图由网站 UUIDv7 主键前 48 位时间戳推导添加时间，按创建时间降序并保持置顶优先；编辑、移动、恢复不改变创建时间。首页模块顺序与显隐保存在当前浏览器 `localStorage`，不进入共享接口、目录快照或备份；团队热门仍由 `GET /api/v1/websites/popular` 提供，独立榜单与首页模块显隐互不影响。

## R18 统计中心与日排行（2026-12-18）

统计接口均为只读，不接收访问者身份、IP 或个人偏好，成功响应使用统一信封并带 `Cache-Control: no-store`。`GET /api/v1/statistics/overview` 返回北京时间当天 `day`（`YYYY-MM-DD`）、`today`、`yesterday`、`week`（含今天 7 个自然日）、`month`（含今天 30 个自然日）和 `total`。全站访问将从在册小时表 `hourly_visits` 与到期归档表 `archived_visits` 合并，归档前后同一小时只计一次。

`GET /api/v1/statistics/trend` 必填 `start`、`end`（`YYYY-MM-DD`），可选 `category`、`website`（UUID）。返回 `start`、`end`、`daily`（按日补零）、`previous`（紧邻的等长周期，与 `daily` 等长）和 `heat`（7 行 × 24 列，星期一至星期日为行、北京时间小时为列）。日期须早于或等于北京时间今天、起始不早于 1970-01-01 且最长 366 天；越界、起止倒置和非日期格式返回 422，其中日期范围业务错误码为 `INVALID_PERIOD`。无访问区间返回全零数组，不产生虚假增长率。全站趋势含回收站与归档小时数据；指定 `category` 或 `website` 时仅统计当前正常网站，排除软删除和到期归档网站。

`GET /api/v1/statistics/day-ranking` 必填 `day`（`YYYY-MM-DD`），可选 `category`、`website`（UUID），按北京时间当天 0～23 时汇总正常网站访问次数并返回 `day` 与 `items`。每项为 `id`、`visits`、`last_visit`（UTC ISO 时间）；最多 10 项，按访问次数降序、最后访问时间降序、ID 升序排列；删除及归档网站不出现在当日排行中。`day` 早于 1970-01-01 返回 422 `INVALID_PERIOD`，非法日期或 UUID 返回 422。

`GET /api/v1/statistics/websites/{site_id}` 返回单站统计 `{id,total,last,rank,start,end,daily,previous,heat}`：固定近 30 天（含今日）及相邻等长上一周期，`heat` 为 7×24，`rank` 为全部在册网站按累计次数降序、最后访问降序、ID 升序后的名次（零访问为 `null`）；不存在或已删除返回 404 `WEBSITE_MISSING`，非法 UUID 返回 422。

`GET /api/v1/statistics/categories?start=YYYY-MM-DD&end=YYYY-MM-DD` 按当前正常网站归属返回 `{start,end,items}`，每项含 `{id,visits,previous,leader,top}`；零访问分类不返回，由前端按目录补零。`GET /api/v1/statistics/inactive` 返回 `{version,days,ids}`，含达到共享设置 `inactive_days` 阈值的在册网站：有访问记录时要求 `visit_count > 0`、`last_visit` 非空且不晚于阈值时间点；从未访问时要求 `visit_count == 0`、主键为有效 UUID v7（第 15 位版本号校验为 `7`）且 UUID v7 前 48 位毫秒时间前缀不晚于收录截点。接口排除已删除及回收站条目，无法推导收录时间的旧非 v7 主键不进入从未访问分支。`inactive_days` 默认 90，范围 1～3650，旧客户端未提交时保留现值；响应契约不变。

前端以当前时间范围和分类/单站筛选调用趋势接口；支持按天、按周（周一起）、按月汇总，所选区间首尾不足周期不向外补天。导出 CSV 按当前汇总方式输出三列（每日为“日期、访问次数、上一周期对应日访问次数”，周/月为“周内/月内日期范围、访问次数、上期对应时段访问次数”）并带 UTF-8 BOM，导出 JSON 含 `start`、`end`、`category`、`website`、`daily`、`heat`，周/月额外含 `interval` 与 `periods`；导出 Excel 为单页 Open XML 工作簿（inlineStr，无公式、宏或外链），含当前筛选、合计、空行分隔与 7×24 热力表。统计及导出不包含访问者身份或 IP。发现结果导出支持 Excel/CSV/JSON，Excel 按文本单元格写入，CSV 以单引号前缀防护 `= + - @` 开头的公式，不访问目标网站。

### R18 增长最快排行（2026-12-19）

`GET /api/v1/statistics/trend` 增加可选 `growth=true`。仅当未指定 `website`（全站或分类）时返回 `growth` 数组；默认和单站请求不返回该字段。数组最多 10 项，每项仅含 `id`、`current`、`previous`，分别表示当前周期和相邻等长上一周期的访问次数。只包含仍在正常目录（未软删除）且有正增量 `current > previous` 的网站，按 `current - previous` 降序、`current` 降序、ID 升序排列。零基期网站可正常进入排行（`previous=0`），但不计算百分比；前端仅在 `previous > 0` 时显示增长率。全站与分类口径遵循趋势接口约定（全站含归档，分类仅正常网站），已删除及归档网站排除。

## R30 持久任务中心（2026-12-19）

所有任务接口均使用 `/api/v1/` 统一信封，`Cache-Control: no-store`，并带 `X-Request-ID` 与安全响应头。任务类型 `kind` 取 `refresh`、`cover`、`import`、`integrity`、`thumbnails`、`backup`、`restore`、`cleanup` 与 `migrate`（存储迁移由 `POST /api/v1/storage/migrate` 创建，`TaskPlan.kind` 不包含 `migrate`）；状态 `status` 取 `queued`、`running`、`pausing`、`paused`、`cancelling`、`cancelled`、`succeeded`、`partial`、`failed`、`interrupted`。任务在 `tasks` 与 `task_items` 持久化，状态与分项检查点原子更新。

- `GET /api/v1/tasks?status=&kind=&page=1&page_size=20`：`kind`、`status` 可联筛，`page` 1～100000，`page_size` 1～100。返回 `items`、`total`、`active`、`page`、`page_size`；`active` 始终为全局活动任务数，不受筛选影响。按任务 ID 倒序（UUIDv7 即创建时间倒序）。
- `GET /api/v1/tasks/{task_id}`：返回任务头及按 `position` 升序的 `items`，每项仅含 `position`、`site_id`、`status`、`message`、`finished_at`，不暴露 `payload`、输入正文或内部路径。不存在返回 404 `TASK_NOT_FOUND`。
- `POST /api/v1/tasks/refresh`：提交 1～500 个互异 `{id, version}`，冻结当前网站版本后返回 202 `{task_id}`；重复网站、非法 UUID、`version<=0`、空列表返回 422。同一幂等键同内容复用任务，同键异内容返回 409 `IDEMPOTENCY_CONFLICT`。
- `POST /api/v1/tasks/import`：提交 1～100 条已确认的网站对象，按单站规则规范化网址并拒绝批内重复网址，返回 202 `{task_id}`；失败原因保持脱敏（如“网站已收录”“分类已失效”“网站在回收站中”）。
- `POST /api/v1/tasks/integrity`：提交 `{page}`（1～100000），冻结该批最多 500 个已登记图标的编号顺序返回 202；空批返回 409 `EMPTY_FILE_PAGE`。核验大小与 SHA-256，结果不回显路径。
- `POST /api/v1/tasks/thumbnails`：提交 `{page}`（1～100000，严格整数），冻结该批最多 500 个已登记图标的编号顺序返回 202 `{task_id}`；空批返回 409 `EMPTY_FILE_PAGE`，缺少或非 UUID 幂等键返回 422。同键同内容重放复用原任务，同键异内容 409 `IDEMPOTENCY_CONFLICT`。后台按既有资源逐项强制重建 `48/96/144/480/960` 五个展示尺寸的缩略图并替换缓存旧值，原图、共享引用与文件登记保持不变；单条成功消息为“缩略图已重建”，损坏/缺失对象返回脱敏失败原因（如“大小或摘要异常”），不泄露路径。
- `POST /api/v1/tasks/backup`：提交 `{scope:"full"}`，生成独立逻辑备份任务并返回 202。
- `POST /api/v1/tasks/restore-incremental` / `POST /api/v1/tasks/restore-full`：提交 `RestoreCommand`（见下节），分别创建保护性备份任务与恢复任务，返回 202 `{task_id}`。
- `POST /api/v1/tasks/{task_id}/commands`：提交 `{action, version}`，`action` 为 `pause`、`resume`、`cancel`、`retry`、`recheck`。状态转换：`queued→paused`、`running→pausing`（当前项检查点后转 `paused`）、`paused→queued`、`queued/paused→cancelled`、`running→cancelling`（当前项检查点后转 `cancelled`，未执行项标 `skipped`）。恢复任务开始后不允许暂停或重放，仅排队中可取消；备份任务仅在 `failed` 或 `interrupted` 后允许 `retry`、排队中可取消。目录类任务（含 `refresh`、`cover`、`import`、`integrity`、`thumbnails`）在 `partial/failed/cancelled/interrupted` 时可由成员显式 `retry`，仅生成包含失败项的新任务并标记 `origin=retry`；`integrity`/`thumbnails` 的 `retry` 仅重试失败文件，`recheck` 仅对已结束的 `integrity`/`thumbnails` 任务可用并按原文件编号重新处理全部条目（含已成功项）。无失败项返回 409 `NO_FAILURES`，非法转换或旧版本返回 409 `INVALID_TASK_STATE`/`VERSION_CONFLICT`，幂等键重放返回首次结果且不重复推送。

执行器 `task_worker` 每次只领取一项；网络抓取在事务外进行，写入业务提交后再写检查点。重启时若某条目已提交但尚未写入检查点（通过 `operations` 表的 `operation_id` 判断），会先补写检查点再继续，避免重复刷新。`pause`/`cancel` 在下一个安全检查点生效，已成功写入绝不回滚或标记为取消。任务进度通过 SSE `task.progress` 推送，事件 `id` 使用独立任务序号 `generation:tasks:N`，`data` 为 `{"schema":1,"resource":"tasks","sequence":N}`；推送只表示“应重新查询任务”，不携带任务正文。客户端合计 180ms 合并连续通知且不延后首个刷新时刻，SSE 不可用时降级轮询，任务完成时停止对应轮询。

## R27 图标、文件占用与完整性（2026-12-19）

- `PUT /api/v1/websites/{site_id}/icon?version=N`：请求体为原始静态位图（PNG/JPEG/WebP/ICO），`Content-Type: application/octet-stream`，需 UUID 幂等键。服务端按字节流限制最大 4 MiB（超限 413 `ICON_TOO_LARGE`）、最多 1200 万像素、拒绝动画与不可解码内容（409 `INVALID_ICON`），居中裁剪并转为 256 像素 WEBP，按 SHA-256 去重登记。成功返回 200 与 `data.id=site_id`，网站版本递增；版本冲突不覆盖原图标，并仅补偿本次新建且无登记引用的对象。上传与处理受并发名额和 20 秒超时保护（超时 408 `UPLOAD_TIMEOUT`，存储不可用 503 `STORAGE_ERROR`）。
- `GET /api/v1/files/{identifier}`：仅返回已登记且校验通过的 WebP；返回 `ETag: "<digest>"` 与 `Cache-Control: private, max-age=86400, immutable`，`If-None-Match` 命中返回 304。缺失或非法 404 `FILE_MISSING`，存储校验失败 503。
- `GET /api/v1/files/usage`：只读汇总已登记图标，返回 `objects`、`bytes`、`references`、`trash_references`、`trash_bytes`、`unused`、`unused_bytes`、`saved_bytes` 与 `largest`（最多 10 项：`id`、`size`、`refs`、`trash`）。一个文件被在册与回收站共用时不计入回收站独占空间。
- `POST /api/v1/tasks/integrity` 见任务中心；核验只读，不修改文件或登记。
- `POST /api/v1/tasks/thumbnails` 见任务中心；强制重建所有展示尺寸缩略图，原图与登记只读；缺少资源时按文件返回“文件缺失”或“大小或摘要异常”。`DELETE /api/v1/cache/thumbnails` 仍仅清理进程内缓存，清理发生在某次重建中途时按发起时代次停止整次回填。

## R19 逻辑备份与备份管理（2026-12-19）

备份包（ZIP）包含 `categories`、`websites`、`hourly_visits`、`archived_visits`、`expired_sites`、`shared_settings`、`stored_files` 七个 JSONL 文件、被引用资源 `objects/<sha256>` 与 `manifest.json`（格式版本、当前迁移版本 `0018`，可读取 `0008`～`0018` 的共享业务表兼容包，创建时间、目录状态、各表计数与逐项 SHA-256）。`0018` 起 `websites` 行包含 `pinyin` 与 `initials` 两列；`0008`～`0017` 旧包不得含这两列，读取预览/恢复准备时按 `name` 补齐对应拼音键。不包含 `operations`、`tasks`、`task_items`、`discovery_batches`、`service_state`、部署凭据或个人浏览器数据；`service_state` 保存的运行日志策略、当前主存储与文件清理配置不进入逻辑备份，也不随逻辑恢复覆盖目标环境。

- `GET /api/v1/backups?before=<UUID>`：游标分页（每页 20），返回 `items`、`before`、`retention_days`。每项包含 `id`、`ended_at`、`file_id`、`version`、`locked`、`name`、`note`、`size`、`eligible`。仅列出成功备份任务；`size=null` 表示文件缺失或非法；`eligible` 仅当文件存在、未锁定且结束时间早于当前时间减当前计划 `retention_days`（默认 30 天）时为真。
- `PUT /api/v1/backups/{task_id}`：提交 `{version, locked, name, note}`，需幂等键。首次编辑 `version=0`，成功后版本递增；同键重放复用结果，同键异内容 409 `IDEMPOTENCY_CONFLICT`，旧版本 409 `VERSION_CONFLICT`；非成功备份任务返回 409 `BACKUP_MISSING`。
- `GET /api/v1/backups/{task_id}/download`：仅允许下载已成功备份任务的对应 ZIP，返回 `application/zip` 与 `Cache-Control: private, no-store`，文件名固定 `backup-<UUID>.zip`，不接受客户端文件名。
- `POST /api/v1/backups/upload`：`Content-Type: application/zip`，请求体流式接收至 128 MiB，要求磁盘预留 64 MiB（空间不足 507 `SPACE_LOW`，超限 413 `BACKUP_TOO_LARGE`，超时或断连 408 `UPLOAD_INTERRUPTED`）。上传包必须通过完整结构、版本、摘要、图标尺寸与链接检查（失败 409 `BACKUP_INVALID`），成功后以新任务号登记并默认锁定（`name="上传备份"`），结果消息为“上传包已校验，尚未恢复”，不自动恢复目录。同键同摘要重放返回原任务，同键不同文件 409。
- `GET /api/v1/backup-plan`：返回 `{version, enabled, time, retention_days, next_run}`，默认 `version=0, enabled=true, time="03:00", retention_days=30`，`retention_days` 范围 1～3650，`next_run` 为北京时间下一次执行时刻（停用为 `null`）。`PUT /api/v1/backup-plan` 提交完整计划与 `version`，需幂等键；版本冲突 409，非法时间或保留天数 422；旧客户端未提交 `retention_days` 时保留现值。计划按北京时间精确分钟触发，同一计划时刻只入队一次（以计划版本和执行时刻为去重键），错过分钟不补跑。备份清单的 `eligible` 随 `retention_days` 联动，锁定、未到期及缺失文件不进入候选。后台每 60 秒按当前共享保留期清理到期且未锁定的成功备份（`ended_at <= 当前 UTC 时间 - retention_days` 即清理，临界时刻即到期）；锁定、缺失文件、非普通文件、恢复任务在途时不清理。
- `POST /api/v1/backups/expire`：无请求体、无幂等键，立即执行一次与后台共用的到期清理，返回 `{deleted}`。与备份预览/校验共用并发名额，已有任务在途时返回 429 `BACKUP_BUSY`；无到期候选返回 `{deleted:0}`。单项清理先移走 ZIP 再在同一事务内删除备份记录/任务/分项/事件、写幂等记录与 `operation_audit(action="backup-expire", subject="backup", subject_id=备份ID, task_id=备份ID)`，提交失败恢复原 ZIP；成功后删除墓碑临时文件。监控异常仅写脱敏运行日志事件 `backup_expire_error`，不泄露路径或备份名称。

## R20 恢复预览与恢复（2026-12-19）

- `GET /api/v1/backups/{task_id}/preview?mode=incremental|full&page=1&kind=sites|categories|icons`：只读校验备份包并与当前目录比较，不写库。返回 `totals`（`add/change/remove/skip/trash/same`）、`items`（每页 50，项含 `key`、`action`、`current`、`saved`）、`page`、`size`、`current`、`saved`、`created_at`、`state`（`version/total/deleted/visits`）和 `token`。`state` 与 `token` 绑定备份清单、任务号、比较模式与当时目录状态。增量模式下仅备份存在且当前不存在的非回收站网站为 `add`，当前在回收站且备份存在为 `trash`，备份中不存在或当前已存在为 `same`/`skip`；全量模式按当前/备份对比 `add/remove/change/same`。分类与图标在增量模式按同名分类/相同摘要复用，全量按稳定 ID 核对名称与顺序；回收站引用不遗漏。备份损坏或无效返回 409 `BACKUP_INVALID`。
- 跨环境恢复按图标内容摘要（而非来源文件编号）映射资源：全量恢复优先复用目标环境同摘要文件编号，缺失摘要再登记新编号；回收站引用独立映射；相同文件编号但摘要冲突时拒绝写入并保持目标目录不变。备份上传包的预览与恢复同样按摘要核对，不因跨环境编号不同误报增删。
- `POST /api/v1/tasks/restore-incremental`：提交 `{mode:"incremental", confirm_overwrite:false, source, token, state, confirmed:true}`。服务端在目录锁内复核来源备份、`catalog_state == state` 及 `preview_token`，先创建保护性备份任务，再入队恢复任务，恢复条目以保护性备份任务 ID 关联前置条件；保护任务仍处于 `queued`、`running`、`pausing`、`paused` 或 `cancelling` 时，调度器跳过恢复并继续扫描其他任务。保护任务到达终态或记录缺失后恢复才可被领取，恢复服务仍校验保护包与目录状态，失败时不写共享数据。存在任何排队/执行中的 `restore` 或 `import`/`refresh` 等目录任务时返回 409 `TASK_CONFLICT`。增量恢复仅补齐缺失正常网站及所需分类、图标，跳过已在回字典或回收站的网站，新站访问从零开始。
- `POST /api/v1/tasks/restore-full`：必须 `mode:"full"` 且 `confirm_overwrite:true`、`confirmed:true`，否则 422 `INVALID_MODE`。恢复前必须先生成保护性备份；覆盖共享表（分类、网站、统计、归档、过期标识、共享设置、文件）并提升设置版本，保留 `backup_records` 中的备份锁定状态；浏览器个人数据不在服务端因此不受影响。读取备份时，旧版（`0008`～`0017`）缺 `pinyin`/`initials` 的网站行按名称补齐、含任一键即拒绝，`0018` 起要求两者均为字符串；全量与增量恢复写入前均按当前网站名称重算两列，保证恢复后的检索键与新增、改名一致。恢复写入在单事务内完成并回滚失败；恢复开始后不可取消或自动重放，中断任务保持失败状态并给出脱敏提示。恢复提交后通过目录与任务 SSE 通知在线客户端。

## R32 安全响应头与同源写入（2026-12-19）

所有 HTTP 响应（JSON、错误、304、文件、SSE）附加：`Content-Security-Policy: default-src 'none'; base-uri 'none'; object-src 'none'; frame-ancestors 'none'; form-action 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self'; connect-src 'self'; worker-src 'self'`、`X-Content-Type-Options: nosniff`、`X-Frame-Options: DENY`、`Referrer-Policy: no-referrer`、`Permissions-Policy: camera=(), microphone=(), geolocation=(), payment=(), usb=()`、`Cross-Origin-Resource-Policy: same-origin` 与每次请求独立的 `X-Request-ID`（响应体 `request_id` 与响应头一致）。

写入请求（非 GET/HEAD）在进入业务前校验来源：要求单一 `Host`，`Origin` 至多一个且须与当前协议+Host 同源，`Sec-Fetch-Site` 若存在只能为 `same-origin`；仅有 `Referer` 时须以同源根地址开头；无浏览器来源头时拒绝 `application/x-www-form-urlencoded`、`text/plain`、`multipart/form-data` 简单表单，避免跨站表单绕过预检。不满足时返回 403 `ORIGIN_DENIED` 且不写库。只读接口不要求来源头。Host 不在 `ANYDOOR_ALLOWED_HOSTS` 时由 TrustedHostMiddleware 返回 400。

## R30 周期计划与任务执行策略（2026-12-22）

### 任务执行策略

- `GET /api/v1/task-policies` 返回 `{version, policies}`。`policies` 必须完整包含 `refresh`、`cover`、`import`、`integrity` 四类；每项 `concurrency` 为整数 1～4、`timeout_seconds` 为整数 2～600、`retries` 为整数 0～3。未保存时返回 `version=0` 与默认值 `{concurrency:1,timeout_seconds:45,retries:0}`。
- `PUT /api/v1/task-policies` 提交完整策略文档与 `version`，需 UUID `Idempotency-Key`。缺项、多余键、错误类型或越界值返回 422；旧版本返回 409 `VERSION_CONFLICT`；同键同内容重放复用原结果且不推进版本、不重复写审计，同键异内容返回 409 `IDEMPOTENCY_CONFLICT`。保存成功推进版本并写 `operation_audit(action="task-policies", subject="task_policy", subject_id=null)`，不回显策略正文、路径或凭据。备份与恢复固定单并发且不参与自动重试；策略只影响之后领取的任务条目。

### 通用定时任务计划

- `GET /api/v1/task-plans` 返回 `{version, cron_available, items}`。每项包含 `id`（UUID）、`name`（1～60，去除首尾空白后大小写不敏感去重）、`kind`（`refresh`/`cover`/`integrity`/`thumbnails`/`backup`/`cleanup`）、`enabled`、`time`（`HH:MM`，北京时间）、`frequency`（`daily`/`weekly`/`monthly`/`interval`/`cron`）、`weekday`（1～7，周一至周日）、`month_day`（1～31，短月落在月末）、`interval_minutes`（1～43200）、`cron_expression`（五段、最多 120 字符）、`catch_up_minutes`（0～60）、`next_run`（北京时间 ISO 或 `null`）和 `last_run`（`null` 或 `{id,status,total,succeeded,failed,created_at,started_at,ended_at}`）。最多 20 项；重复编号或名称返回 422。内部字段 `interval_anchor`、`catch_up_since`、`last_task_id` 不对外暴露。
- `PUT /api/v1/task-plans` 提交 `{version, plans}`（整份文档），需 UUID 幂等键。保存前校验全部字段，并核对启用 Cron 的表达式的真实下次执行时刻（可用内置解析，不依赖 APScheduler；`cron_available` 反映当前可用性）；不可用返回 409 `CRON_UNAVAILABLE`，无效/无执行时刻返回 409 `INVALID_CRON`，四段或非法字符由请求模型返回 422。旧版本 409 `VERSION_CONFLICT`；同键同内容重放不推进版本、不重复审计，同键异内容 409 `IDEMPOTENCY_CONFLICT`。固定间隔计划保存服务端整分钟 `interval_anchor`，修改间隔/启用状态时才重建；补偿基线 `catch_up_since` 在首次启用补偿或修改触发时间/频率/补偿窗口时重置为当前时间，禁用或补偿为 0 时清除。到期只补最近一个落在窗口内且不早于基线的槽；同一计划槽以 `plan_id/slot` 派生幂等键去重；同一计划上一次任务未结束、存在恢复任务或 `backup` 计划遇到未完成备份时不重叠触发。刷新计划冻结当前正常网站，封面计划冻结随后自动生成的未锁定封面目标，完整性计划枚举当前登记文件为 `integrity`，缩略图计划枚举同一登记文件为 `thumbnails`（最多 500 项，无文件时立即执行返回 409 `NO_PLAN_TARGETS` 且到期不写 `last_run`），备份计划创建 `backup(origin=scheduled)` 任务，定期清理计划在无需目录目标的情况下创建单条 `cleanup` 任务且不要求已登记文件；保存成功写 `operation_audit(action="task-plans", subject="task_plan", subject_id=null)`。
- `POST /api/v1/task-plans/{plan_id}/run` 无需请求体，需 UUID 幂等键；按当前计划冻结目标立即入队 `origin=manual`，返回 202 `{task_id}`；不存在/已删除返回 409 `PLAN_MISSING`，无可用目标返回 409 `NO_PLAN_TARGETS`，恢复在途或备份计划与在途备份冲突返回 409 `TASK_CONFLICT`。同键重放返回原任务；成功写 `operation_audit(action="task-plan-run", subject="task_plan", subject_id=plan_id, task_id=新任务)`。队列达到上限返回 409 `TASK_QUEUE_FULL`，不写计划最近任务或去重记录。

### 任务历史、事件与并发

- `GET /api/v1/tasks` 支持 `kind`（`refresh`/`cover`/`import`/`integrity`/`thumbnails`/`backup`/`restore`/`cleanup`）、`origin`（`unknown`/`manual`/`scheduled`/`protection`/`upload`/`retry`）、`start`/`end`（北京时间自然日，含止日；倒置、1970 前或 9999-12-31 返回 422 `INVALID_PERIOD`）；`GET /api/v1/tasks/{task_id}` 每项增加 `attempts`（0～4），结果仍不含 `payload`。
- `GET /api/v1/tasks/{task_id}/events?before=N` 返回 `{items, more}`，按版本从新到旧、最多 50 条；每项 `{version,status,succeeded,failed,occurred_at}`。不存在任务 404 `TASK_NOT_FOUND`，非法游标 422；旧任务未记录事件时返回空列表，不补造。
- `POST /api/v1/tasks/history/cleanup` 提交 `{finished_before: "YYYY-MM-DD"}`，只删除截止北京时间当日零点之前已结束的 `refresh`/`cover`/`import`/`integrity`/`thumbnails`/`cleanup` 任务及分项、事件；保留在途、暂停、备份、恢复和操作审计，返回 `{deleted}`，重复提交不重复计数。日期不在 1970～9998 返回 409 `INVALID_PERIOD`。
- 定期清理任务 `cleanup` 由周期计划或立即执行产生（`origin=manual`/`scheduled`），也允许对失败、中断、取消、部分成功的已结束清理任务显式 `retry` 生成新 `cleanup(origin=retry)` 任务。真实执行器调用 `run_scheduled_cleanup()` 在同一目录写锁内按当前 UTC 时间减 `CLEANUP_RETENTION_DAYS=30` 删除结束时间严格早于阈值且处于终态的普通任务（与人工清理相同的六类），保留未结束、暂停、备份、恢复、操作审计与发现历史；任务成功消息为“过期任务历史已清理”，仅实际有删除时在事务提交后发送任务进度通知；数据库/运行/值异常回滚并返回固定脱敏提示“过期任务历史清理失败，请稍后在任务历史清理中核对”，不抛出内部信息。存在未完成恢复任务时立即执行返回 409 `TASK_CONFLICT`、到期不触发；在途备份不阻止 `cleanup` 计划；该计划无需目录目标或文件库存。手动 `POST /api/v1/tasks/history/cleanup` 仍可清理已结束的 `cleanup` 任务。上述行为不新增接口，`cleanup` 归入 `tasks` 模块。
- 调度器按 `refresh`/`cover`/`import`/`integrity` 各自策略并发名额领取；`thumbnails` 等其余任务类型使用默认单并发，`backup` 与 `restore` 固定单并发。恢复任务还必须等待其保护性备份离开 `queued`/`running`/`pausing`/`paused`/`cancelling` 等未就绪状态，未就绪时跳过恢复并继续扫描其他任务。同一任务 ID 任意时刻最多一个条目在途。超时仅结束本次条目并按瞬时错误白名单和 `retries` 重排，确定性错误不重试；未超过次数时保留原 `operation_id`。停止时停止领取新任务，已在途条目在安全检查点收尾；重启后 `queued` 继续、`paused` 保持暂停、`restore` 的中断任务标记 `interrupted` 且不自动重放。`GET /api/v1/tasks/{task_id}/events` 的最终状态与命令转换（暂停/继续/取消/重试）同事务写事件。

## R31 日志查询与操作审计（2026-12-22，2026-12-23 补充错误码、慢接口与模块归类）

- `GET /api/v1/logs/requests` 支持查询参数 `before`、`start`、`end`（北京时间，倒置返回 422 `INVALID_PERIOD`）、`level`、`module`、`keyword`、`minimum_ms`、`slow_only`。仅保存当前进程最近 2000 条脱敏摘要（固定容量、每页 40）：包含 `sequence`/`time`/`request_id`/`method`/`route`（路由模板，非真实 URL）/`status`/`code`/`duration_ms`/`level`/`module`/`slow_queries`，另返回 `total`、`capacity`、`more`、`slow_query_ms`、`slow_request_ms`、前十 `errors` 与前十 `slow_endpoints` 汇总；查询 `logs/` 自身不产生摘要。慢查询门槛 100 ms，仅记录分类与最大耗时，不记录 SQL 参数。
- `code` 只记录稳定的大写错误码（格式 `[A-Z][A-Z0-9_]{0,63}`，最长 64 字符），不合规值归空串；真实应用中间件仅在 `status >= 400` 时透传响应写入的错误码，2xx/3xx 摘要的 `code` 为 `""`，且 3xx 与 2xx 均不进入 `errors`。常规业务响应、文件/备份响应助手与 `RequestLimits` 拒绝会写入稳定码；未匹配路由（含 405）及路由前拒绝（如 `ORIGIN_DENIED`、`RequestLimits` 拒绝）使用模板 `/api/v1/{unmatched}`，路由层未设定稳定码时记录为空串。`RequestLimits` 拒绝码为 403 `NETWORK_DENIED`、413 `REQUEST_TOO_LARGE`、400 `INVALID_LENGTH`、429 `REQUEST_BUSY`、408 `REQUEST_TIMEOUT`、499 `CLIENT_DISCONNECTED`。不保存响应正文、请求内容、真实 URL、查询串或凭据。
- `errors` 仅统计 `status >= 400` 的条目，按 `(method, route, status, code)` 聚合，每项 `{method, route, status, code, count}`，按 `count` 降序取前十。同接口不同错误码分别聚合，空码显示为“未记录错误码”。`keyword` 大小写不敏感匹配 `method`、`route`、`status`、`code` 与 `request_id`，错误码不能匹配响应正文、参数或凭据。
- `slow_request_ms` 固定为 300（`SLOW_REQUEST_MS`）。`slow_endpoints` 对经当前筛选（`start`/`end`/`level`/`module`/`keyword`/`minimum_ms`/`slow_only`）命中的、`duration_ms >= 300` 的条目按 `(method, route)` 聚合，返回 `{method, route, count, max_ms, avg_ms}`，其中 `avg_ms = total // count`；按 `max_ms` 降序，同值依次按累计耗时降序、次数降序、`(method, route)` 升序取前十。汇总不按状态码过滤，2xx/4xx/5xx 慢请求均参与；`before` 游标与分页截断不影响汇总，`errors`、条目白名单和容量不变。
- `module` 由路由模板第一段归类：`backups` 含 `backups`、`backup-plan`（含 `/backups/expire`）；`files` 含 `files`、`storage`、`cache`、`icon-library` 及以 `/icon`、`/cover-image` 结尾的上传路由（`/storage/status`、`/storage/migrate`、`/files/cleanup*` 归此模块）；`tasks` 含 `tasks`、`task-plans`、`task-policies`；`statistics` 含 `statistics`；`catalog` 含 `categories`、`websites`、`catalog`、`settings`、`search`、`recycle-bin`、`discovery-history`；`other` 为 `events`、`logs/runtime*` 及未匹配的占位模板。`GET /api/v1/logs/requests` 与 `GET /api/v1/logs/operations` 自身不产生摘要。当前 73 条注册路径中，除 `/api/v1/events`、`/api/v1/logs/requests`、`/api/v1/logs/operations` 外均归入上述业务模块（其中 `/api/v1/logs/runtime*` 三条归 `other`）；模块筛选同样作用于 `errors` 与 `slow_endpoints`，不改变条目 10 字段白名单或前端导出结构。
- `GET /api/v1/logs/operations` 读取已提交的共享操作审计，支持 `before`（UUID 游标）、`request_id`、`task_id`、`start`/`end`（北京时间自然日，倒置/越界返回 422）。每页最多 40 条，返回 `{items, more}`；每项仅含 `id`、`occurred_at`、`action`、`subject`、`subject_id`、`request_id`、`task_id`、`result="succeeded"`，不保存名称、备注、策略值、任务输入、路径或凭据。受支持动作包括网站/分类/目录/设置/备份计划/备份记录/备份删除/到期备份清理/任务策略/任务计划/立即执行计划/团队图标库增删/运行日志策略/存储迁移/文件清理；操作与业务写入、幂等结果同事务提交，失败回滚、幂等重放与冲突不留新记录。`POST /api/v1/files/cleanup` 成功后在同事务写 `operation_audit(action="file-cleanup", subject="files", subject_id=null, request_id=本次请求 ID, task_id=null)`，幂等重放、同键异内容冲突、未确认及缺/非法幂等键均不新增审计行，不保存删除计数、字节数、路径、文件名或保留期。全量恢复不删除既有审计。

## R31 持久运行日志、策略与维护（2026-12-24）

- `GET /api/v1/logs/runtime` 读取持久化的 JSON 行运行日志及空间与策略摘要。查询参数 `start`/`end`（北京时间自然日，含止日，倒置、1970 前或 9999-12-31 返回 422 `INVALID_PERIOD`）、`level`（`debug`/`info`/`warning`/`error`/`critical`）、`module`（`runtime`/`error`/`api`/`tasks`/`backups`/`files`/`database`/`catalog`/`statistics`/`other`，非法返回 422 `INVALID_MODULE`）、`keyword`（最多 100 字符，匹配 `message`/`event`/`error_type`/`request_id`/`task_id`）、`request_id`/`task_id`（UUID）、`page`（1～100000）、`page_size`（20～100，默认 50，越界 422）。读取当前活动文件 `runtime.log` 及规范命名的 `.log`/`.log.zip`/`.log.gz` 归档（不跟随链接，不读取任意文件），单次最多扫描 50000 行或 32 MiB，超过时置 `truncated=true`。返回 `{items, total, page, page_size, more, truncated, storage, policy, error_groups}`：`items` 仅含 `time`/`level`/`module`/`event`/`message`/`request_id`/`task_id`/`error_type`/`duration_ms`；`error_groups` 按 `error_type` 聚合取前十（`error_type`、`count`、`last_at`，同次数按类型升序，`error`/`critical` 且无类型时归入固定名称 `未分类错误`）；`storage` 为 `{total_bytes, files, active_bytes, archive_bytes, archives, oldest_archive, state, message}`，不返回路径或原始日志正文；`policy` 为当前共享策略。运行日志文件与控制台输出均经脱敏（邮箱、手机号、`token`/`password`/`secret` 等敏感参数、URL 查询串、IPv4、控制字符；异常仅保留类型与白名单附加字段），不提供原始日志文件下载，也不因查询新增接口摘要。
- `GET /api/v1/logs/runtime/policy` 返回 `{policy, defaults, state, message}`：`policy` 含 `version` 与当前生效策略（默认 `level=INFO`、`rotation=size`、`max_size_mb=20`、`retention_days=14`、`compression=zip`），`defaults` 为部署环境 `ANYDOOR_LOG_*` 默认值；`state` 为 `ok`/`degraded`，日志目录不可写时降级并回退控制台。
- `PUT /api/v1/logs/runtime/policy` 提交完整策略 `{version, level, rotation, max_size_mb, retention_days, compression}`，需 UUID 幂等键。`level` 限五档大写等级，`rotation` 限 `size`/`date`，`max_size_mb` 整数 1～1024，`retention_days` 整数 1～365，`compression` 限 `zip`/`gz`/`none`，多余字段、缺项、类型错误或越界返回 422。版本冲突返回 409 `VERSION_CONFLICT`，同键异内容返回 409 `IDEMPOTENCY_CONFLICT`，同键同内容重放不推进版本；成功返回 `{version}` 并立即热更新当前进程 sink，写 `operation_audit(action="runtime-log", subject="runtime_log", subject_id=null)`，不保存或回显策略正文到审计。
- `POST /api/v1/logs/runtime/maintenance` 提交 `{action:"rotate"|"cleanup"}`，需 UUID 幂等键。`rotate` 将非空活动日志移为规范归档并按当前 `compression` 压缩后重新打开（`rotated=false` 表示当前文件为空或移动失败）；`rotate`/`cleanup` 均清理超过 `retention_days` 的规范归档且绝不删除当前 `runtime.log`；非规范命名文件与保留期内归档保留。返回 `{action, rotated, deleted, freed_bytes, storage}`；同键同内容重放复用原结果，同键异内容返回 409 `IDEMPOTENCY_CONFLICT`。后台 `monitor_runtime_logs` 每 3600 秒按保留期清理归档，异常只写固定脱敏事件 `log_cleanup_error`。

## R27/R19 存储检查、团队图标库、未引用图片与备份删除（2026-12-22）

- `GET /api/v1/files/storage-check` 只读检查当前存储实现并返回 `Cache-Control: no-store`：本地模式字段 `{storage_type:"local", root_exists, layout_valid, readable, writable, cleanup, free}`；根目录缺失或 `objects` 非目录时给出对应布尔状态而不抛异常。读写探针使用唯一 `.anydoor-storage-check-*` 文件并删除，仅报告是否清理成功，不返回路径、系统异常或业务对象。S3 主存储（`S3Storage.self_check()`）通过独立探针对象核对桶可达、写入、读回与清理，返回 `{storage_type:"s3", root_exists, layout_valid, readable, writable, cleanup, free:null}`，不返回端点、桶名或凭据；未知远程实现仍返回 `{storage_type:"remote", root_exists:false, layout_valid:false, readable:false, writable:false, cleanup:true, free:null}`，不误用本机磁盘空间。`GET /api/v1/backups` 的 `size`、`GET /api/v1/backups/usage` 的 `bytes/available/unavailable` 与 `free` 对本地目录和 S3 备份位置均适用，S3 位置 `free` 为 `null`。2026-12-25 已在真实 HTTPS VersityGW v1.12.0 主存储上验证 `storage_type="s3"` 探针完成写入、读回与清理，响应不包含端点和凭据。
- `GET /api/v1/files/unused?after=<UUID>` 按文件 ID 升序返回最多 20 项 `{id,size}`、`more`、`total`（当前全部未引用数量）和 `total_bytes`（全部未引用字节数）；总量不随游标截断。排除在册网站、回收站网站和团队图标库引用，翻页时重新核对引用；不支持 DELETE。
- `GET /api/v1/icon-library` 返回 `{items:[{id,name,image_url,created_at}]}`，最多 200 项；`POST /api/v1/icon-library?name=<1～40字符>` 以 `application/octet-stream` 流式上传 PNG/JPEG/WebP/ICO（最大 4 MiB）或受限 SVG（最大 64 KiB），转码为静态 WebP 后登记并返回 201 `{id}`，需 UUID 幂等键；名称去空白后大小写不敏感去重（409 `ICON_LIBRARY_EXISTS`）、达到 200 项返回 409 `ICON_LIBRARY_FULL`、非法内容返回 409 `INVALID_ICON`、超时 408 `UPLOAD_TIMEOUT`、存储问题 503 `STORAGE_ERROR`。同键同内容重放返回原 ID，同键异内容 409 `IDEMPOTENCY_CONFLICT`。`DELETE /api/v1/icon-library/{library_id}` 只移出目录、不删除文件，条目不存在返回 409 `ICON_LIBRARY_MISSING`；审计动作 `icon-library-add`/`icon-library-delete`，`subject="icon_library"`，`subject_id` 为条目 ID，不记录名称/路径。团队库条目及引用计入备份、全量恢复按摘要重映射文件 ID。
- `DELETE /api/v1/backups/{task_id}?version=N&confirmed=true` 需 UUID 幂等键。未确认或 `confirmed=false` 返回 422 `CONFIRM_REQUIRED`；版本冲突返回 409 `VERSION_CONFLICT`；锁定备份 409 `BACKUP_LOCKED`；恢复任务在途 409 `TASK_CONFLICT`；不存在/非备份/未知任务 409 `BACKUP_MISSING`。成功删除对应 ZIP、备份任务、分项、事件与备份记录，其他备份与目录不变；先移走文件、清理后失败则恢复原 ZIP 并返回错误。审计动作 `backup-delete`，`subject="backup"`、`subject_id=task_id`；名称与备注不进入审计、日志导出。备份计划队列满时 `trigger_due()` 返回 `False` 且事务回滚，不写去重记录、不触发任务进度，释放名额后同一时刻槽可再触发。
- R19 独立备份位置通过部署配置 `ANYDOOR_BACKUP_S3_*` 启用，备份生成、上传、清单、校验、预览、下载、恢复、删除与到期清理接口透明使用本地目录或 S3 桶/前缀，无新增 API 路径或 Schema。备份桶不可达时 `GET /api/v1/backups` 将对应 `size` 降级为 `null`，`DELETE /api/v1/backups/{task_id}` 返回 `409 BACKUP_BUSY` 并保留登记与远端对象，其他 S3 服务错误按存储异常脱敏处理。S3 备份对象在校验、预览、下载和恢复时物化为本地临时文件，并在请求或后台任务结束后清理。真实 HTTPS VersityGW v1.12.0 已验证独立备份桶 `backups/` 前缀写入、校验、预览、下载、全量恢复与删除。
- 备份列表 `GET /api/v1/backups` 额外支持 `origin` 与 `locked=true|false` 筛选，返回仍包含全局 `summary`、`before`、`retention_days`；`PUT /api/v1/backups/{task_id}` 写 `backup-record` 审计（不保存名称/备注）。备份计划 `GET/PUT /api/v1/backup-plan` 增加 `frequency`、`weekday`、`month_day`、`interval_minutes`、`cron_expression`、`catch_up_minutes`，返回 `next_run`；`interval_anchor`/`catch_up_since` 仅服务端持久化，全量恢复后启用且补偿大于 0 的备份计划重置补偿基线。错误 Cron 返回 422 `INVALID_CRON`，请求结构不合规返回 422 `INVALID_INPUT`。

## R27 存储双向迁移与文件清理（2026-12-24）

- `GET /api/v1/storage/status` 只读返回 `{active, configured, overridden, migrated_at}`：`active` 为当前生效存储（`local`/`s3`），`configured` 为部署配置 `ANYDOOR_STORAGE`，`overridden=true` 表示曾通过迁移切换且当前生效值与部署配置不同，`migrated_at` 为最近一次切换的 UTC ISO 时间或 `null`。当前主存储覆盖值保存在 `service_state(key="storage-state")`。2026-12-25 已在真实 HTTPS VersityGW v1.12.0 上验证 S3 主存储迁移、备份恢复与重启持久化，独立 S3 备份位置同日已完成真实环境实测。2026-12-26 隔离复测确认 Garage v2.1.0 仍忽略 `IfNoneMatch="*"` 并覆盖已有对象，不满足条件写入去重与防覆盖契约，不列入支持的 S3 兼容服务。
- `POST /api/v1/storage/migrate` 提交 `{target:"local"|"s3"}`，需 UUID 幂等键，成功返回 202 `{task_id}` 并创建 `kind="migrate"` 任务。目标由服务端按部署配置解析，不接受浏览器提供凭据或端点；目标与当前主存储相同返回 409 `SAME_STORAGE`，当前或目标实现不支持迁移返回 409 `STORAGE_UNSUPPORTED`，目标配置缺失或探测/连通失败返回 409 `STORAGE_UNAVAILABLE`，存在在途 `migrate`/`restore`/`backup` 任务返回 409 `TASK_CONFLICT`，文件总数超过 `MAX_BATCHES(499) × 200` 返回 409 `TOO_MANY_FILES`。同键同内容重放返回原 `task_id`，同键异内容返回 409 `IDEMPOTENCY_CONFLICT`。写入 `operation_audit(action="storage-migrate", subject="storage", subject_id=null, task_id=新任务ID)`。任务按源对象分批复制（批次大小为 `max(20, ceil(文件总数/499))`，不超过 499 批，并在末尾追加最终核对项）；分批校验摘要与大小，最终核对源/目标全部登记文件一致后才在同一事务内写 `storage-state` 切换当前主存储，旧实现进入 `retired` 且源副本保留供回退。失败任务保留源存储与全部失败分项及不可变计划载荷，可由成员显式 `retry` 生成 `migrate(origin=retry)` 新任务；已成功的 `migrate` 任务不可重试（409 `INVALID_TASK_STATE`）。迁移期间备份读取源存储，源/目标切换前校验不一致时维持原主存储；`tasks?kind=migrate` 可筛选迁移任务，但 `TaskPlan.kind` 不包含 `migrate`。启用独立 S3 备份位置时，业务迁移仍以本地 `ANYDOOR_BACKUP_ROOT` 推算默认本地目标目录。
- `GET /api/v1/files/cleanup` 只读返回 `{config, preview}`：`config` 含 `version`、`temp_retention_hours`（默认 24，范围 1～720）与服务端维护的 `report`（`last_check_at`、`unreferenced_count/bytes`、`expired_temp_count/bytes`、`expired_export_count/bytes`）；`preview` 含 `temp_retention_hours`、`cutoff`（UTC ISO）、无引用文件、过期临时文件、过期导出文件的数量/字节数、`total_count`/`total_bytes` 与 `last_check_at`。预览只统计不删除，排除在册网站、回收站网站、团队图标库引用，以及仍在保留期内或非规范命名的临时/导出文件。后台 `monitor_file_cleanup` 每 3600 秒运行：首轮仅调用 `record_check` 记录只读检查摘要，此后每轮先 `purge_expired_files` 自动清理过期规范命名的 `tmp/`、`exports/` 普通文件（`mtime <= now - temp_retention_hours`，不跟随符号链接、不处理目录与不规范命名）再调用 `record_check` 记录摘要；`record_check` 本身始终只读。无引用登记文件不自动删除，仍须成员预览后经 `POST /api/v1/files/cleanup` `confirm=true` 二次确认清理。自动清理实际删除时写运行日志事件 `files`/`file_cleanup_auto`（含临时数、导出数、释放字节数，不含路径或文件名），无删除不写；自动清理失败写 `file_cleanup_auto_error`，检查失败写 `file_cleanup_check_error`，两项独立处理互不阻断，均只给固定脱敏文案。
- `PUT /api/v1/files/cleanup/policy` 提交完整 `{version, temp_retention_hours}`，需 UUID 幂等键；`temp_retention_hours` 为 1～720 的严格整数，越界、缺项、多余字段或错误类型返回 422。版本冲突返回 409 `VERSION_CONFLICT`，同键异内容返回 409 `IDEMPOTENCY_CONFLICT`，同键同内容重放复用结果且不推进版本；成功返回更新后的 `FileCleanupConfig`（`version` 递增，保留既有 `report`），立即影响后续预览与清理。
- `POST /api/v1/files/cleanup` 提交 `{confirm, unreferenced, temporary}`（均布尔，默认 `confirm=false`、`unreferenced=true`、`temporary=true`），需 UUID 幂等键。`confirm=false` 或省略返回 409 `CONFIRM_REQUIRED`；确认后按当前预览范围清理过期临时文件、过期导出文件，并在 `unreferenced=true` 时清理当前无引用的登记文件（`temporary=false` 时只清理无引用登记文件）。返回 `{deleted_unreferenced, deleted_temp, deleted_exports, deleted_total, freed_bytes, failed, preview}` 并回传清理后的预览；单项失败计入 `failed` 且保留未删除对象，不误报成功。同键同内容重放复用原结果，同键异内容返回 409 `IDEMPOTENCY_CONFLICT`。本地清理在写锁前将无引用对象移入墓碑，写锁内复核引用后删除登记，已重新引用的对象恢复原位并清除墓碑；远程清理在写锁内删除无引用登记，随后逐项调用 `discard_new` 删除对象，对象删除失败计入 `failed` 且保留该失败分项（登记不回滚）。成功后写运行日志事件 `file_cleanup`，并在最终幂等结果写事务内同事务写 `operation_audit(action="file-cleanup", subject="files", subject_id=null, request_id=本次请求 ID, task_id=null)`；幂等重放、同键异内容冲突、未确认与缺/非法幂等键不新增审计行，不保存计数、路径、文件名或保留期。`PUT /api/v1/files/cleanup/policy` 不属于 `file-cleanup` 操作审计范围，仍不写审计。

## 部署入口扩展（R32，2026-12-22）

- `python -m app.serve --check` 只读检查当前数据库（SQLite 含 `quick_check` 与外键检查、PostgreSQL 只读事务）与迁移链，输出 JSON `{database_type,current_revision,target_revision,pending_revisions,sqlite_integrity_checked}`，不启动 lifespan 或后台任务；错误不输出路径或连接串。
- `python -m app.serve --backup-native PATH` 创建原生数据库备份：SQLite 使用只读 URI 和 Online Backup API（包含未 checkpoint 的 WAL），完整性/外键校验通过后硬链接发布；不支持硬链接时以 `O_EXCL`/0600 独占复制，绝不覆盖已有文件或当前数据库。PostgreSQL 调用 `pg_dump --format=custom --no-password`，凭据仅通过环境变量传递，`pg_restore --list` 回读校验可用时执行；超时、失败、空文件均清理临时文件且不输出密码、主机、路径或原始错误。成功输出 `{"native_backup":"created"}`。输入不接受相对 SQLite 路径或带查询参数的数据库 URL。

## R08 录入自动获取网站信息（2026-12-22）

- `POST /api/v1/websites/inspect`：只读获取待录入网址的公开信息，无需幂等键。请求体仅允许 `{url}`（1～4096 字符，按与单条录入相同的规则规范化并校验；非法地址、空串、多余字段返回 422）。返回 `data` 为 `{url, available, name, description, icon}`；`available=false` 表示抓取失败或目标主机未配置在 `ANYDOOR_METADATA_HOSTS` 中，此时 `name`、`description`、`icon` 均为空字符串。成功抓取到的 `icon` 为同源受限下载并转码后的 `data:image/png;base64,`，不写目录、不推进目录版本、不产生通知。
- `POST /api/v1/websites`（`action="create"`）：服务端先按提交指纹与幂等键核对，同键已登记时直接复用原结果，不再抓取元数据。首次创建时先在只读会话执行统一判重预检 `_ensure_identity`，依次核对分类存在（`CATEGORY_MISSING`）、网址摘要（`HASH_COLLISION`）、回收站（`WEBSITE_IN_RECYCLE_BIN`）与已收录（`WEBSITE_ALREADY_EXISTS`）；必然失败的提交直接返回 409，不调用元数据获取。预检通过后在事务外调用受限元数据抓取自动补充名称、描述与图标，再在单个事务内复用同一 `_ensure_identity` 复核并落库；若预检与最终写入之间分类被删除或网址被并发写入，最终仍由事务内复核拒绝，此时可能在预检通过后才发生抓取，失败不留下网站或抓取结果。成员提交的非空名称与描述始终保留，仅空白值由服务端自动补充。内部来源标记 `manual_name`/`manual_description` 不对外返回：提交值与服务端自动获取值一致（含成员在界面自动填充后原样回传），或抓取失败时名称为空或与 `netloc`（含端口）一致，记 `0`（自动，可被后续刷新更新）；成员提交不同的非空值记 `1`（手动，刷新保留）。抓取失败且未填写时名称回退为规范化网址的 `netloc`，描述留空；获取失败或无可用图标时服务端不生成位图，`icon` 保存为空字符串，由客户端按个人默认图标样式渲染自动生成图标（已确认方案）。同一请求键同内容重放不再次抓取，同键异内容返回 409 `IDEMPOTENCY_CONFLICT` 且不触发抓取；不同幂等键重复网址、回收站网址或失效分类在预检阶段返回 409，不触发抓取且不改动原条目。
- `PUT /api/v1/websites/{site_id}`（`action="edit"`）：只在提交内容变化时更新手动来源标记，不调用元数据抓取；`POST /api/v1/websites/{site_id}/refresh` 继续仅更新仍为自动来源的字段并保护手动内容及上传图标。
- 后台导入 `POST /api/v1/tasks/import` 受理阶段不抓取；执行器逐项调用同一 `write("create")` 流程，因此单条、同步批量导入和后台导入复用相同的预检、名称/描述回退、图标写入和手动来源判定。重复网址、回收站网址、失效分类及显式重试失败项均由预检拒绝而不发起元数据获取，分项记录“网站已收录”“网站在回收站中，请先恢复”或“分类已失效”。
- `icon` 字段取值保持向后兼容：自动获取或刷新得到的 `data:image/png;base64,`、手动上传的 `/api/v1/files/<UUID>` 或空字符串。自动生成图标是浏览器按当前成员的默认图标样式（首字、渐变首字、中文双字、玻璃、金属、立体、几何、分类）即时渲染的展示结果，不写入数据库、备份或共享目录，目录治理“使用默认图标”继续按 `icon` 为空判定。

## R18 趋势图导出与 R01 批量单项重试客户端约定（2026-12-22）

- R18 趋势图 PNG/SVG 导出在浏览器本地对当前 `GET /api/v1/statistics/trend` 结果进行快照渲染，不新增服务端接口或数据字段。`trendImage(element, format)` 克隆当前 SVG，移除 `[data-pointer]` 交互层，固定 `width="900" height="360"` 并输出 `image/svg+xml`；PNG 以该 SVG 绘制至 1800×720 画布，客户端生成 `trend-<start>-<end>-<interval>.<format>` 下载名，不改变统计口径、筛选或访问记录。导出状态与失败提示由客户端处理，PNG 编码失败提示“图表导出失败，请重试或选择其他格式。”，可改用 SVG 重试。
- R01 同步批量粘贴对每个待导入条目使用各自 UUID `row.key` 作为 `POST /api/v1/websites` 的 `Idempotency-Key`。同批已收录与回收站条目经 `POST /websites/preview` 标为跳过，不发创建请求；单项失败保留错误信息并仅可重试该行。失败重试沿用首次请求的同一幂等键及同一请求体，由服务端同键重放返回原结果或原错误；已成功项不再次提交。服务端已落库而客户端收到 503 时，同键同内容重试复用原网站记录，不产生重复条目；放弃重试或关闭弹窗不会自动重放请求。

## R18 网站排行（2026-12-24）

- 统计中心新增“网站排行”区块，复用既有接口，无新增路由、响应字段或数据库迁移。热门排行调用 `GET /api/v1/websites/popular?period=today|7d|30d|all`，请求与响应契约不变，数量上限沿用共享设置 `popular_limit`，排序仍为周期访问次数降序、最后访问降序、ID 升序，仅返回正常网站。
- 长期未访问调用 `GET /api/v1/statistics/inactive`，返回 `{version, days, ids}` 的既有契约不变；`days` 来自共享设置 `inactive_days`。`ids` 包含两类达到阈值的在册网站：有访问记录的按 `visit_count > 0`、`last_visit` 非空且已满阈值判定；从未访问的按 `visit_count == 0`、有效 UUID v7 主键且前 48 位毫秒时间前缀已满阈值判定，排除已删除、回收站和旧非 v7 主键。结果按 `last_visit` 升序与 ID 升序排列，长期未访问与从未访问清单可重叠。
- 最近新增与从未访问清单在前端基于已加载的目录 `sites` 计算：仅保留 `deleted_at` 为空的在册网站，按 UUIDv7 添加时间降序，各最多显示 10 项；最近新增不新增后端请求，从未访问按 `visit_count == 0` 统计完整总数并截取前 10 项。
- 列表行操作不新增写接口：收藏仅更新当前浏览器的 `anydoor.favorites.v1`，不写共享目录；直接打开复用既有访问记录入口，按个人设置 `target` 打开网站并触发既有团队计数去重；查看详情、编辑与查看单站统计复用既有目录详情弹窗、编辑表单和统计单站筛选。热门与长期未访问请求独立失败、独立重试，取消或切换条件时以 `AbortController` 丢弃迟到响应。
- 验证契约仍为 73 条注册路径与 47 个 schema，`frontend/openapi.json` 与 `frontend/src/api/schema.d.ts` 无需重新生成。

## R04 发现结果历史、导出与失败修正重试（2026-12-23）

- `GET /api/v1/discovery-history?page=&page_size=` 分页读取发现结果确认收录历史，默认 `page=1`、`page_size=20`（1～100），按批次 ID 倒序返回 `{items, total, page, page_size}`。`items` 为摘要，仅包含 `id`、`created_at`、`task_id`、`parent_id`、`status`、`total`、`submitted`、`succeeded`、`failed`，不返回 `payload` 或 `rows`；任务仍存在时 `status` 以任务当前状态为准，任务历史清理后保留最后状态。
- `GET /api/v1/discovery-history/{batch_id}` 返回完整批次详情及 `rows`：每行包含提交快照字段 `url`、`name`、`description`、`type`、`category_id`、`category`、`status`（`ready`/`exists`/`trash`）、`reason`、`owner`、`contact`、`selected` 与 `result`（`null` 或 `{status, message, finished_at}`，状态为 `queued`/`running`/`succeeded`/`failed`/`skipped`）。不存在或已清理返回 404 `DISCOVERY_HISTORY_MISSING`。
- `POST /api/v1/discovery-history/{batch_id}/retry` 需 UUID `Idempotency-Key`，请求体 `{items:[{url,name,description,category_id,owner,contact,type,reason,category}]}`，1～100 条且规范化后的网址不可重复，否则返回 422 `INVALID_INPUT`；仅接受原批次中已勾选且 `result.status="failed"` 的网址，修正后的字段随重试任务写入新子批次，新子批次 `parent_id` 指向原批次，原批次快照与结果不变。成功返回 202 `{task_id}`；同键同内容重放返回原任务，同键异内容返回 409 `IDEMPOTENCY_CONFLICT`；越权/未勾选/成功项返回 409 `RETRY_NOT_ALLOWED`；无失败项返回 409 `NO_FAILURES`；批次不存在返回 409 `DISCOVERY_HISTORY_MISSING`；存在未完成恢复任务返回 409 `TASK_CONFLICT`。
- `POST /api/v1/tasks/import` 新增可选字段 `discovery: {rows:[DiscoveryRow]}`。提供时须满足 1～100 行、网址不重复、至少一项 `selected=true`，且按行顺序的已勾选行必须与 `items` 一一对应：网址顺序一致，`name`/`description`/`owner`/`contact`/`category_id` 与提交条目完全一致，已提交行 `status` 必须为 `ready`，否则 422。未提供 `discovery` 时保持旧导入行为且不创建历史批次；提供时历史批次与任务在同一事务登记，同键重放返回原任务且不重复建批次。执行检查点逐项把已提交行结果写入对应位置并更新 `succeeded`/`failed`/批次状态，取消时未处理的已提交行记为 `skipped`（消息“任务已取消”）；任务中心对导入任务的 `retry` 为失败项建立关联子批次。发现历史归入 `catalog` 模块。

## OpenAPI 契约导出与前端类型生成（2026-12-23）

- `scripts/export_openapi.py`（使用 `backend/.venv/Scripts/python.exe -X utf8 scripts/export_openapi.py`，默认写入 `frontend/openapi.json`，可传位置参数指定输出路径）离线导出 FastAPI OpenAPI 3.x 描述。脚本在隔离临时 SQLite、临时存储与备份目录及空 `ANYDOOR_METADATA_HOSTS` 下仅导入 `app.main.app` 并调用 `app.openapi()`，不进入 lifespan、不连接 `backend/catalog.db` 或外部服务、不启动后台任务；临时环境变量、存储/备份占位目录与 `sys.path` 在调用结束后恢复或随临时目录清理，不向工作库写入业务数据或运行状态。输出使用 UTF-8、`ensure_ascii=False`、`indent=2`、`sort_keys=True` 并以换行结尾，两次运行字节一致。当前契约含 73 条路径与 47 个 schema，HTTP 方法集合为 `GET/POST/PUT/DELETE`，包含 `DiscoverySnapshot`/`DiscoveryRetry`/`DiscoveryRow`/`ImportTask`/`TaskPlanDocument`/`TaskPlan`/`TaskCleanup`/`RuntimeLogConfig`/`RuntimeLogMaintenance`/`StorageMigrationCommand`/`FileCleanupCommand`/`FileCleanupUpdate` 等模型。
- 前端 `frontend/package.json` 的 `devDependencies` 固定 `openapi-typescript ^7.13.0`（仅开发依赖，不进入生产 bundle），提供 `pnpm openapi:types`（等价于 `openapi-typescript openapi.json -o src/api/schema.d.ts`）从 `frontend/openapi.json` 生成 `frontend/src/api/schema.d.ts`。生成文件头部标明自动生成勿手改，包含全部 73 条路径、方法与 `components.schemas`；重新生成与仓库产物字节一致。现有 `frontend/src/api/*.ts` 仍保留运行时严格校验，生成类型作为可选契约参考，供后续接口模块按需引用；修改后端路由或 Pydantic 模型后须重新导出并生成类型，同步核对本文与 OpenAPI。
- 验证由 `backend/tests/test_openapi_export.py` 覆盖：干净工作目录与预置环境变量下的离线隔离性、工作库未改动、两次输出与仓库产物字节一致、导出与实时 `app.openapi()` 完全一致、73 路径/47 schema/方法/参数（含 `Idempotency-Key` 请求头与 `tasks?kind=cleanup`、`tasks?kind=migrate` 及新增 8 条路径 10 个方法端点）/关键 schema（含 `ImportTask.discovery` 引用 `DiscoverySnapshot`、`TaskPlan.kind` 含 `cleanup` 不含 `restore` 且不含 `migrate`、`/backups/expire` 与 `/storage/status` 无请求体与幂等键参数）、`schema.d.ts` 生成头/路径/类型断言、运行时源码未引入该类型文件，以及 `package.json`/`pnpm-lock.yaml` 开发依赖与脚本配置。
