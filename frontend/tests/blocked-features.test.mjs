import test from "node:test";
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { registerHooks } from "node:module";
import { createServer } from "node:http";
import { fileURLToPath } from "node:url";

// Node 直接执行 TS 时不会自动补全无扩展名相对导入；仅在测试进程内解析到仓库 .ts 文件。
registerHooks({
  resolve(specifier, context, nextResolve) {
    if ((specifier.startsWith("./") || specifier.startsWith("../")) && !/\.[a-z]+$/i.test(specifier) && context.parentURL) {
      const candidate = new URL(`${specifier}.ts`, context.parentURL);
      if (existsSync(fileURLToPath(candidate))) {
        return { url: candidate.href, shortCircuit: true };
      }
    }
    return nextResolve(specifier, context);
  },
});

const { api } = await import("../src/api/catalog.ts");
const {
  exportRuntimeLogs, maintainRuntimeLog, runtimeLogPolicy, runtimeLogs, saveRuntimeLogPolicy,
} = await import("../src/api/runtime-log.ts");
const {
  cleanupSummary, fileCleanupState, migrateStorage, runFileCleanup, saveCleanupPolicy,
  storageLabels, storageStatus,
} = await import("../src/api/storage.ts");
const { cssColorToHex, escapeChartHtml, readChartPoint, readChartTheme, readHeatCell } = await import(
  "../src/utils/chart-theme.ts"
);
const {
  CALENDAR_CELL, CALENDAR_LEFT, CALENDAR_TOP, calendarGeometry, calendarHeatOption,
  categoryAddedOption, categoryVisitOption, rankingChartOption, siteHoursOption, siteTrendOption,
  trendChartOption, weekdayHeatOption,
} = await import("../src/utils/chart-options.ts");

const UUID = "019c0000-7000-8000-8000-000000000001";
const TIME = "2026-12-24T01:00:00+00:00";

const runtimeEntry = (overrides = {}) => ({
  time: TIME,
  level: "warning",
  module: "api",
  event: "request",
  message: "GET /api/v1/catalog 409 CATEGORY_EXISTS",
  request_id: UUID,
  task_id: null,
  error_type: "CATEGORY_EXISTS",
  duration_ms: 35,
  ...overrides,
});
const storageSummary = (overrides = {}) => ({
  total_bytes: 2300,
  files: 3,
  active_bytes: 1500,
  archive_bytes: 800,
  archives: 2,
  oldest_archive: TIME,
  state: "ok",
  message: "",
  ...overrides,
});
const runtimePolicy = (overrides = {}) => ({
  version: 1,
  level: "INFO",
  rotation: "size",
  max_size_mb: 20,
  retention_days: 14,
  compression: "zip",
  ...overrides,
});
const runtimePage = (overrides = {}) => ({
  items: [runtimeEntry()],
  total: 1,
  page: 1,
  page_size: 50,
  more: false,
  truncated: false,
  storage: storageSummary(),
  policy: runtimePolicy(),
  error_groups: [{ error_type: "CATEGORY_EXISTS", count: 1, last_at: TIME }],
  ...overrides,
});
const cleanupReport = (overrides = {}) => ({
  last_check_at: TIME,
  unreferenced_count: 1,
  unreferenced_bytes: 120,
  expired_temp_count: 2,
  expired_temp_bytes: 80,
  expired_export_count: 1,
  expired_export_bytes: 40,
  ...overrides,
});
const cleanupPreview = (overrides = {}) => ({
  temp_retention_hours: 24,
  cutoff: "2026-12-23T01:00:00+00:00",
  unreferenced_count: 1,
  unreferenced_bytes: 120,
  expired_temp_count: 2,
  expired_temp_bytes: 80,
  expired_export_count: 1,
  expired_export_bytes: 40,
  total_count: 4,
  total_bytes: 240,
  last_check_at: TIME,
  ...overrides,
});
const cleanupConfig = (overrides = {}) => ({
  version: 1,
  temp_retention_hours: 24,
  report: cleanupReport(),
  ...overrides,
});

const lightTheme = () => readChartTheme(false, true);
const darkTheme = () => readChartTheme(true, false);

async function serveOnce(data, status = 200) {
  const seen = [];
  const server = createServer((request, response) => {
    let body = "";
    request.on("data", chunk => { body += chunk; });
    request.on("end", () => {
      seen.push({ method: request.method, url: request.url, headers: request.headers, body });
      response.writeHead(status, { "Content-Type": "application/json" });
      response.end(JSON.stringify(data));
    });
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  return {
    url: `http://127.0.0.1:${server.address().port}/api/v1`,
    seen,
    close: () => new Promise(resolve => server.close(resolve)),
  };
}

async function withBase(data, action, status = 200) {
  const original = api.defaults.baseURL;
  const server = await serveOnce(data, status);
  api.defaults.baseURL = server.url;
  try {
    const result = await action();
    return { result, seen: server.seen };
  } finally {
    api.defaults.baseURL = original;
    await server.close();
  }
}

function captureDownload() {
  const originalURL = globalThis.URL.createObjectURL;
  const originalRevoke = globalThis.URL.revokeObjectURL;
  const originalCreate = globalThis.document;
  const originalWindow = globalThis.window;
  const state = { blob: undefined, downloaded: "", revoked: "" };
  globalThis.URL.createObjectURL = blob => {
    state.blob = blob;
    return "blob:export-test";
  };
  globalThis.URL.revokeObjectURL = url => { state.revoked = url; };
  globalThis.window = { setTimeout: callback => { callback(); return 1; } };
  globalThis.document = {
    createElement: () => ({
      click() { state.downloaded = this.download; },
      href: "",
      download: "",
    }),
  };
  return {
    state,
    restore() {
      globalThis.URL.createObjectURL = originalURL;
      globalThis.URL.revokeObjectURL = originalRevoke;
      globalThis.document = originalCreate;
      globalThis.window = originalWindow;
    },
  };
}

test("R31 运行日志：响应校验、查询参数、策略保存与维护结果校验", async () => {
  const original = api.defaults.baseURL;
  const server = await serveOnce({
    data: runtimePage({
      items: [runtimeEntry({ request_id: null, task_id: UUID, duration_ms: null, error_type: "" })],
      extra_server_only: "kept",
    }),
  });
  api.defaults.baseURL = server.url;
  try {
    const page = await runtimeLogs(
      { start: "", end: "", level: "warning", module: "api", keyword: "", request_id: "", task_id: "", page_size: 50 },
      2,
      new AbortController().signal,
    );
    assert.equal(page.extra_server_only, "kept");
    assert.equal(page.items[0].task_id, UUID);
    const query = new URL(server.seen[0].url, "http://localhost").searchParams;
    assert.equal(query.get("level"), "warning");
    assert.equal(query.get("module"), "api");
    assert.equal(query.get("page"), "2");
    assert.equal(query.get("page_size"), "50");
    assert.equal(query.has("start"), false);
  } finally {
    api.defaults.baseURL = original;
    await server.close();
  }
  // 拒绝异常分页、非法枚举、长度超限与错误计数。
  for (const bad of [
    runtimePage({ page_size: 19, items: [] }),
    runtimePage({ page_size: 101, items: [] }),
    runtimePage({ page: 0 }),
    runtimePage({ total: -1 }),
    runtimePage({ items: [runtimeEntry({ level: "trace" })] }),
    runtimePage({ items: [runtimeEntry({ module: "unknown" })] }),
    runtimePage({ items: [runtimeEntry({ event: "Bad Event" })] }),
    runtimePage({ items: [runtimeEntry({ message: "x".repeat(501) })] }),
    runtimePage({ items: [runtimeEntry({ request_id: "bad" })] }),
    runtimePage({ items: [runtimeEntry({ duration_ms: 86400001 })] }),
    runtimePage({ items: [runtimeEntry({ duration_ms: -1 })] }),
    runtimePage({ error_groups: Array.from({ length: 11 }, () => ({ error_type: "E", count: 1, last_at: TIME })) }),
    runtimePage({ error_groups: [{ error_type: "E", count: 0, last_at: TIME }] }),
    runtimePage({ storage: storageSummary({ state: "broken" }) }),
    runtimePage({ storage: storageSummary({ oldest_archive: "bad" }) }),
    runtimePage({ policy: runtimePolicy({ level: "TRACE" }) }),
    runtimePage({ policy: runtimePolicy({ max_size_mb: 1025 }) }),
    runtimePage({ policy: runtimePolicy({ retention_days: 0 }) }),
    runtimePage({ policy: runtimePolicy({ compression: "tar" }) }),
    runtimePage({ page_size: 20, items: Array.from({ length: 21 }, () => runtimeEntry()) }),
  ]) {
    await assert.rejects(
      withBase({ data: bad }, () => runtimeLogs(
        { start: "", end: "", level: "", module: "", keyword: "", request_id: "", task_id: "", page_size: 50 },
        1,
        new AbortController().signal,
      )),
      /无法核对运行日志格式/,
    );
  }
  // 策略读取与保存。
  const policyView = {
    policy: runtimePolicy(),
    defaults: (() => { const { version, ...rest } = runtimePolicy(); return rest; })(),
    state: "degraded",
    message: "日志目录不可写，仅输出到控制台",
  };
  const viewResult = await withBase({ data: policyView }, () => runtimeLogPolicy(new AbortController().signal));
  assert.equal(viewResult.result.state, "degraded");
  await assert.rejects(
    withBase({ data: { ...policyView, policy: runtimePolicy({ version: -1 }) } }, () => runtimeLogPolicy(new AbortController().signal)),
    /无法核对运行日志策略/,
  );
  await assert.rejects(
    withBase({ data: { ...policyView, state: "unknown" } }, () => runtimeLogPolicy(new AbortController().signal)),
    /无法核对运行日志策略/,
  );
  const saved = await withBase(
    { data: { version: 2 } },
    () => saveRuntimeLogPolicy(
      { level: "WARNING", rotation: "date", max_size_mb: 5, retention_days: 30, compression: "gz", version: 1 },
      "019c0000-7000-8000-8000-0000000000aa",
    ),
  );
  assert.equal(saved.result, 2);
  assert.equal(saved.seen[0].headers["idempotency-key"], "019c0000-7000-8000-8000-0000000000aa");
  assert.equal(JSON.parse(saved.seen[0].body).level, "WARNING");
  await assert.rejects(
    withBase({ data: { version: -1 } }, () => saveRuntimeLogPolicy(
      { level: "WARNING", rotation: "date", max_size_mb: 5, retention_days: 30, compression: "gz", version: 1 },
      "019c0000-7000-8000-8000-0000000000aa",
    )),
    /无法确认运行日志策略保存结果/,
  );
  // 维护结果校验：rotate / cleanup 与 action 一致性。
  for (const action of ["rotate", "cleanup"]) {
    const maintenance = await withBase(
      { data: { action, rotated: action === "rotate", deleted: 2, freed_bytes: 900, storage: storageSummary() } },
      () => maintainRuntimeLog(action, "019c0000-7000-8000-8000-0000000000bb"),
    );
    assert.equal(maintenance.result.action, action);
    assert.equal(JSON.parse(maintenance.seen[0].body).action, action);
  }
  for (const bad of [
    { action: "cleanup", rotated: false, deleted: 0, freed_bytes: 0, storage: storageSummary() },
    { action: "rotate", rotated: "yes", deleted: 0, freed_bytes: 0, storage: storageSummary() },
    { action: "rotate", rotated: true, deleted: -1, freed_bytes: 0, storage: storageSummary() },
  ]) {
    if (bad.action === "cleanup") {
      await assert.rejects(
        withBase({ data: bad }, () => maintainRuntimeLog("rotate", "019c0000-7000-8000-8000-0000000000bb")),
        /无法确认日志维护结果/,
      );
    } else {
      await assert.rejects(
        withBase({ data: bad }, () => maintainRuntimeLog("rotate", "019c0000-7000-8000-8000-0000000000bb")),
        /无法确认日志维护结果/,
      );
    }
  }
});

test("R31 运行日志导出：TXT/JSON/CSV 白名单 9 字段、空值占位、公式防护与文件名", async () => {
  const items = [
    runtimeEntry({
      message: "=SUM(A1:A2)",
      task_id: UUID,
      duration_ms: 88,
      extra: "must-not-export",
    }),
    runtimeEntry({ level: "info", request_id: null, task_id: null, duration_ms: null, error_type: "", message: "含,逗号和\"引号\"" }),
  ];
  const expectedHeaders = ["time", "level", "module", "event", "message", "request_id", "task_id", "error_type", "duration_ms"];
  // 空数组不导出。
  exportRuntimeLogs([], "json");
  for (const [format, extension] of [["json", "json"], ["csv", "csv"], ["txt", "txt"]]) {
    const capture = captureDownload();
    try {
      exportRuntimeLogs(items, format);
      assert.equal(capture.state.downloaded, `runtime-logs-${TIME.slice(0, 19).replaceAll(/[:T]/g, "-")}.${extension}`);
      assert.equal(capture.state.revoked, "blob:export-test");
      const bytes = new Uint8Array(await capture.state.blob.arrayBuffer());
      const text = await capture.state.blob.text();
      assert.equal(text.includes("must-not-export"), false);
      if (format === "json") {
        assert.notDeepEqual([...bytes.slice(0, 3)], [0xef, 0xbb, 0xbf]);
        const rows = JSON.parse(text);
        assert.equal(rows.length, 2);
        assert.deepEqual(Object.keys(rows[0]), expectedHeaders);
        assert.equal(rows[0].message, "=SUM(A1:A2)");
        assert.equal(rows[1].request_id, "");
        assert.equal(rows[1].task_id, "");
        assert.equal(rows[1].duration_ms, "");
      } else {
        assert.deepEqual([...bytes.slice(0, 3)], [0xef, 0xbb, 0xbf]);
        const lines = text.split("\r\n");
        assert.equal(lines.length, 3);
        if (format === "csv") {
          assert.equal(
            lines[0],
            expectedHeaders.map(header => `"${header}"`).join(","),
          );
        } else {
          assert.equal(lines[0], expectedHeaders.join("\t"));
        }
        // 公式前缀加单引号；CSV 字段均带引号并正确转义。
        if (format === "csv") {
          assert.ok(lines[1].includes("'=SUM(A1:A2)"));
          assert.ok(lines[2].includes('"含,逗号和""引号"""'));
        } else {
          assert.ok(lines[1].includes("'=SUM(A1:A2)"));
        }
      }
    } finally {
      capture.restore();
    }
  }
});

test("R19/R27 存储 API：状态、迁移、清理状态/策略/执行与摘要校验", async () => {
  const status = await withBase(
    { data: { active: "s3", configured: "local", overridden: true, migrated_at: TIME } },
    () => storageStatus(new AbortController().signal),
  );
  assert.equal(status.result.active, "s3");
  await assert.rejects(
    withBase({ data: { active: "ftp", configured: "local", overridden: false, migrated_at: null } }, () => storageStatus(new AbortController().signal)),
    /无法核对当前存储状态/,
  );
  await assert.rejects(
    withBase(
      { data: { active: "s3", configured: "local", overridden: "yes", migrated_at: null } },
      () => storageStatus(new AbortController().signal),
    ),
    /无法核对当前存储状态/,
  );
  const migrated = await withBase(
    { data: { task_id: UUID } },
    () => migrateStorage("s3", "019c0000-7000-8000-8000-0000000000cc"),
  );
  assert.equal(migrated.result, UUID);
  assert.equal(JSON.parse(migrated.seen[0].body).target, "s3");
  await assert.rejects(
    withBase({ data: { task_id: "" } }, () => migrateStorage("s3", UUID)),
    /无法确认迁移任务编号/,
  );

  const state = await withBase(
    { data: { config: cleanupConfig(), preview: cleanupPreview() } },
    () => fileCleanupState(new AbortController().signal),
  );
  assert.equal(state.result.preview.total_count, 4);
  for (const bad of [
    { config: cleanupConfig({ version: -1 }), preview: cleanupPreview() },
    { config: cleanupConfig(), preview: cleanupPreview({ total_count: 99 }) },
    { config: cleanupConfig(), preview: cleanupPreview({ total_bytes: 1 }) },
    { config: cleanupConfig(), preview: cleanupPreview({ temp_retention_hours: 0 }) },
    { config: cleanupConfig(), preview: cleanupPreview({ temp_retention_hours: 721 }) },
    { config: cleanupConfig(), preview: cleanupPreview({ cutoff: "not-time" }) },
    { config: cleanupConfig({ report: cleanupReport({ expired_temp_count: -1 }) }), preview: cleanupPreview() },
  ]) {
    await assert.rejects(
      withBase({ data: bad }, () => fileCleanupState(new AbortController().signal)),
      /无法核对文件清理预览/,
    );
  }

  const saved = await withBase(
    { data: cleanupConfig({ version: 2, temp_retention_hours: 48 }) },
    () => saveCleanupPolicy(1, 48, "019c0000-7000-8000-8000-0000000000dd"),
  );
  assert.equal(saved.result.version, 2);
  assert.equal(JSON.parse(saved.seen[0].body).temp_retention_hours, 48);
  assert.equal(saved.seen[0].headers["idempotency-key"], "019c0000-7000-8000-8000-0000000000dd");
  await assert.rejects(
    withBase({ data: cleanupConfig({ temp_retention_hours: -1 }) }, () => saveCleanupPolicy(1, 48, UUID)),
    /无法确认保留期保存结果/,
  );

  const cleanResult = {
    deleted_unreferenced: 1,
    deleted_temp: 2,
    deleted_exports: 1,
    deleted_total: 4,
    freed_bytes: 240,
    failed: 0,
    preview: cleanupPreview(),
    extra: "server-field",
  };
  const ran = await withBase(
    { data: cleanResult },
    () => runFileCleanup(true, true, true, "019c0000-7000-8000-8000-0000000000ee"),
  );
  assert.equal(ran.result.deleted_total, 4);
  assert.equal(Object.hasOwn(ran.result, "extra"), false);
  assert.deepEqual(JSON.parse(ran.seen[0].body), { confirm: true, unreferenced: true, temporary: true });
  for (const bad of [
    { ...cleanResult, deleted_total: 5 },
    { ...cleanResult, deleted_unreferenced: -1 },
    { ...cleanResult, failed: "0" },
    { ...cleanResult, preview: cleanupPreview({ total_count: 9 }) },
    { ...cleanResult, freed_bytes: null },
  ]) {
    await assert.rejects(
      withBase({ data: bad }, () => runFileCleanup(true, true, true, UUID)),
      /无法确认文件清理结果/,
    );
  }
  assert.equal(
    cleanupSummary(cleanupPreview()),
    "无引用登记文件 1 个（120 字节）、过期临时文件 2 个（80 字节）、过期导出文件 1 个（40 字节）",
  );
  assert.equal(storageLabels.local, "本地文件系统");
  assert.equal(storageLabels.s3, "S3 兼容对象存储");
});

test("R18 图表主题：CSS 颜色归一、主题令牌、HTML 转义与事件点/热力格校验", () => {
  assert.equal(cssColorToHex("#abc", "#000000"), "#aabbcc");
  assert.equal(cssColorToHex(" #ABCDEF ", "#000000"), "#abcdef");
  assert.equal(cssColorToHex("rgb(37, 125, 224)", "#000000"), "#257de0");
  assert.equal(cssColorToHex("rgba(255,0, 128, 0.5)", "#000000"), "#ff0080");
  assert.equal(cssColorToHex("color(srgb 0.1 0.5 1)", "#000000"), "#1a80ff");
  // 正通道越界值夹取到 255，负号不匹配 rgb() 正则时回退，未知格式回退。
  assert.equal(cssColorToHex("rgb(999, 10, 16.6)", "#000000"), "#ff0a11");
  assert.equal(cssColorToHex("rgb(999, -10, 16.6)", "#123456"), "#123456");
  assert.equal(cssColorToHex("hsl(120 50% 50%)", "#123456"), "#123456");
  assert.equal(cssColorToHex("", "#123456"), "#123456");
  assert.equal(escapeChartHtml(`<script>&"'`), "&lt;script&gt;&amp;&quot;&#39;");
  assert.equal(escapeChartHtml("普通分类"), "普通分类");

  const light = lightTheme();
  const dark = darkTheme();
  assert.equal(light.dark, false);
  assert.equal(dark.dark, true);
  assert.equal(light.animation, true);
  assert.equal(dark.animation, false);
  assert.equal(light.surface, "#fffef9");
  assert.equal(dark.surface, "#22241f");
  // 每个色带均为 #rrggbb 且深浅系列不同。
  for (const palette of [...light.series, ...light.sequential, ...dark.series, ...dark.sequential]) {
    assert.match(palette, /^#[0-9a-f]{6}$/);
  }
  assert.notDeepEqual(light.series, dark.series);
  assert.equal(light.sequential.length >= 5, true);

  // 事件点与热力格校验。
  assert.deepEqual(readChartPoint({ dataIndex: 0, name: "本期", seriesName: "访问次数", value: 12 }), {
    name: "本期", seriesName: "访问次数", dataIndex: 0, value: 12,
  });
  assert.deepEqual(readChartPoint({ dataIndex: 2 }), { name: "", seriesName: "", dataIndex: 2, value: undefined });
  for (const bad of [null, undefined, "x", {}, { dataIndex: -1 }, { dataIndex: 1.5 }, { dataIndex: "1" }]) {
    assert.equal(readChartPoint(bad), null, String(bad));
  }
  assert.deepEqual(readHeatCell([0, 0, 0]), { hour: 0, day: 0, visits: 0 });
  assert.deepEqual(readHeatCell([23, 6, 10]), { hour: 23, day: 6, visits: 10 });
  for (const bad of [
    null, "x", [0, 0], [24, 0, 1], [-1, 0, 1], [0, 7, 1], [0, -1, 1], [0.5, 0, 1], [0, 1, -1], [0, 1, "3"], [0, 1, Number.NaN],
  ]) {
    assert.equal(readHeatCell(bad), null, String(bad));
  }
});

test("R18 图表配置：趋势/分类/排行/热力/日历/单站 option 结构与几何", () => {
  const theme = lightTheme();
  const dark = darkTheme();
  const rows = [
    { day: "2026-12-22", visits: 3, previous: 1 },
    { day: "2026-12-23", visits: 5, previous: 4 },
  ];
  const trend = trendChartOption({
    rows, unit: "天", range: "2026-12-22 至 2026-12-23", category: "", website: "", theme,
  });
  assert.equal(trend.animation, true);
  assert.equal(trend.title.text, "访问次数 · 按天汇总");
  assert.ok(trend.title.subtext.includes("全部分类 · 全部网站"));
  assert.ok(trend.title.subtext.includes("本期合计 8 · 上期合计 5"));
  assert.equal(trend.series.length, 2);
  assert.deepEqual(trend.series[0].data, [3, 5]);
  assert.deepEqual(trend.series[1].data, [1, 4]);
  assert.equal(trend.series[1].lineStyle.type, "dashed");
  assert.equal(trend.series[0].lineStyle.color, theme.series[0]);
  assert.equal(trend.series[1].lineStyle.color, theme.series[1]);
  assert.equal(trendChartOption({ rows, unit: "天", range: "r", category: "", website: "", theme: dark }).animation, false);
  // 40 个点不显示符号。
  const longTrend = trendChartOption({
    rows: Array.from({ length: 40 }, (_, index) => ({ day: `d${index}`, visits: 1, previous: 0 })),
    unit: "天", range: "r", category: "", website: "", theme,
  });
  assert.equal(longTrend.series[0].showSymbol, false);

  const categoryInput = {
    dates: ["2026-12-22", "2026-12-23"],
    series: [
      { name: "研发", values: [1, 2], colorIndex: 0 },
      { name: "行政", values: [0, 1], colorIndex: 1 },
    ],
    theme,
  };
  const visits = categoryVisitOption(categoryInput);
  assert.equal(visits.series.length, 2);
  assert.equal(visits.series[0].type, "line");
  assert.equal(visits.series[0].lineStyle.color, theme.series[0]);
  assert.equal(visits.series[1].itemStyle.color, theme.series[1]);
  const added = categoryAddedOption(categoryInput);
  assert.equal(added.series[0].type, "bar");
  assert.deepEqual(added.series[0].itemStyle.borderRadius, [4, 4, 0, 0]);
  assert.equal(added.series[0].barMaxWidth, 16);
  // colorIndex 超出系列长度时按模取色，不越界。
  const wrapped = categoryVisitOption({
    ...categoryInput,
    series: [{ name: "甲", values: [1], colorIndex: 9 }],
  });
  assert.equal(wrapped.series[0].lineStyle.color, theme.series[9 % theme.series.length]);

  const ranking = rankingChartOption({ names: ["甲", "乙"], visits: [10, 4], theme });
  assert.equal(ranking.series[0].type, "bar");
  assert.deepEqual(ranking.series[0].data, [10, 4]);
  assert.equal(ranking.series[0].label.show, true);
  assert.deepEqual(ranking.series[0].itemStyle.borderRadius, [0, 4, 4, 0]);
  assert.equal(ranking.series[0].label.formatter({ dataIndex: 1 }), "4");
  assert.equal(ranking.series[0].label.formatter({ dataIndex: 9 }), "");

  const heat = weekdayHeatOption({
    heat: Array.from({ length: 7 }, (_, day) => Array.from({ length: 24 }, (_, hour) => day * 24 + hour)),
    days: ["一", "二", "三", "四", "五", "六", "日"],
    theme,
  });
  assert.equal(heat.series[0].type, "heatmap");
  assert.equal(heat.series[0].data.length, 168);
  assert.deepEqual(heat.series[0].data[0], [0, 0, 0]);
  assert.equal(heat.visualMap.max, 167);
  assert.deepEqual(heat.visualMap.inRange.color, [...theme.sequential]);
  assert.equal(heat.tooltip.formatter({ dataIndex: 25 }), "星期二 1 时 · 25 次");
  assert.equal(heat.tooltip.formatter({ dataIndex: 168 }), "");

  // 日历几何：2024 闰年 366 天，2026 年 1 月 1 日周四偏移 3，7 行固定。
  assert.equal(CALENDAR_CELL, 28);
  assert.equal(CALENDAR_LEFT, 72);
  assert.equal(CALENDAR_TOP, 54);
  const geometry2024 = calendarGeometry(366, 2024);
  assert.equal(geometry2024.offset, 0);
  assert.equal(geometry2024.weeks, 53);
  assert.equal(geometry2024.height, CALENDAR_TOP + 7 * CALENDAR_CELL + 10);
  assert.equal(geometry2024.width, CALENDAR_LEFT + 53 * CALENDAR_CELL + 16);
  const geometry2026 = calendarGeometry(365, 2026);
  assert.equal(geometry2026.offset, 3);
  assert.equal(geometry2026.weeks, 53);
  assert.equal(calendarGeometry(1, 2026).weeks, 1);
  assert.equal(calendarGeometry(4, 2026).weeks, 1);
  assert.equal(calendarGeometry(5, 2026).weeks, 2);

  const cells = [
    { date: "2026-12-22", visits: 4 },
    { date: "2026-12-23", visits: 9 },
  ];
  const calendar = calendarHeatOption({ cells, year: 2026, theme });
  assert.equal(calendar.calendar.firstDay, undefined);
  assert.equal(calendar.calendar.dayLabel.firstDay, 1);
  assert.deepEqual(calendar.calendar.range, ["2026-12-22", "2026-12-23"]);
  assert.equal(calendar.calendar.cellSize, CALENDAR_CELL);
  assert.equal(calendar.calendar.left, CALENDAR_LEFT);
  assert.equal(calendar.calendar.top, CALENDAR_TOP);
  assert.deepEqual(calendar.calendar.dayLabel.nameMap, ["日", "一", "二", "三", "四", "五", "六"]);
  assert.equal(calendar.series[0].coordinateSystem, "calendar");
  // 数据按平方根缩放，峰值 9 → sqrt=3。
  assert.deepEqual(calendar.series[0].data, [["2026-12-22", 2], ["2026-12-23", 3]]);
  assert.equal(calendar.visualMap.max, 3);
  assert.equal(calendar.tooltip.formatter({ dataIndex: 1 }), "2026-12-23 · 9 次");
  assert.equal(calendar.tooltip.formatter({ dataIndex: -1 }), "");
  const emptyCalendar = calendarHeatOption({ cells: [], year: 2026, theme });
  assert.deepEqual(emptyCalendar.calendar.range, ["2026-01-01", "2026-12-31"]);
  assert.equal(emptyCalendar.visualMap.max, 1);

  const siteTrend = siteTrendOption({
    rows, range: "2026-12-22 至 2026-12-23", theme,
  });
  assert.equal(siteTrend.title.text, "近 30 天访问趋势");
  assert.equal(siteTrend.series.length, 2);
  assert.equal(siteTrend.series[0].showSymbol, false);
  assert.equal(siteTrend.series[1].lineStyle.type, "dashed");
  const siteHours = siteHoursOption({ hours: Array.from({ length: 24 }, (_, hour) => hour), theme });
  assert.equal(siteHours.series[0].type, "bar");
  assert.equal(siteHours.series[0].data.length, 24);
  assert.equal(siteHours.tooltip.formatter([{ dataIndex: 5 }]), "5 时 · 5 次");
  assert.equal(siteHours.tooltip.formatter({ dataIndex: 5 }), "5 时 · 5 次");
  assert.equal(siteHours.tooltip.formatter({ dataIndex: 24 }), "");
});
