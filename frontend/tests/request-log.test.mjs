import test from "node:test";
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { registerHooks } from "node:module";
import { createServer } from "node:http";
import { fileURLToPath } from "node:url";

// Node 直接执行 TS 时不会自动补全无扩展名相对导入；仅在测试进程内解析到仓库 .ts 文件。
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith(".") && !specifier.endsWith(".ts") && context.parentURL) {
      const candidate = new URL(`${specifier}.ts`, context.parentURL);
      if (existsSync(fileURLToPath(candidate))) {
        return { url: candidate.href, shortCircuit: true };
      }
    }
    return nextResolve(specifier, context);
  },
});

const { api } = await import("../src/api/catalog.ts");
const { exportLogs, requestLogs } = await import("../src/api/request-log.ts");

const filters = {
  start: "",
  end: "",
  level: "",
  module: "",
  keyword: "",
  minimum_ms: 0,
  slow_only: false,
};
const entry = (sequence = 1) => ({
  sequence,
  time: "2026-12-23T01:00:00+00:00",
  request_id: "00000000-0000-4000-8000-000000000001",
  method: "GET",
  route: "/api/v1/catalog",
  status: 200,
  code: "",
  duration_ms: 350,
  level: "info",
  module: "catalog",
  slow_queries: { select: { count: 1, max_ms: 120 } },
});
const page = (overrides = {}) => ({
  items: [],
  more: false,
  total: 0,
  capacity: 2000,
  slow_query_ms: 100,
  slow_request_ms: 300,
  slow_endpoints: [],
  errors: [],
  ...overrides,
});

async function serve(data) {
  const server = createServer((request, response) => {
    response.setHeader("Content-Type", "application/json");
    response.end(JSON.stringify({ data }));
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  return {
    url: `http://127.0.0.1:${server.address().port}/api/v1`,
    close: () => new Promise(resolve => server.close(resolve)),
  };
}

test("慢接口数据通过公开字段校验并保留阈值与排序字段", async () => {
  const valid = page({
    total: 2,
    items: [entry(2), entry(1)],
    slow_endpoints: [
      { method: "GET", route: "/api/v1/catalog", count: 2, max_ms: 420, avg_ms: 385 },
      { method: "POST", route: "/api/v1/websites", count: 1, max_ms: 300, avg_ms: 300 },
    ],
    errors: [],
  });
  const server = await serve(valid);
  const originalBaseURL = api.defaults.baseURL;
  api.defaults.baseURL = server.url;
  try {
    const result = await requestLogs(filters, undefined, new AbortController().signal);
    assert.deepEqual(result, valid);
  } finally {
    api.defaults.baseURL = originalBaseURL;
    await server.close();
  }
});

test("慢接口响应拒绝缺失阈值、非数组、超额项、非法行与低于阈值的条目", async () => {
  const good = { method: "GET", route: "/api/v1/catalog", count: 1, max_ms: 300, avg_ms: 300 };
  const cases = [
    (() => { const value = page(); delete value.slow_request_ms; return value; })(),
    (() => { const value = page(); delete value.slow_endpoints; return value; })(),
    page({ slow_request_ms: "300" }),
    page({ slow_request_ms: -1 }),
    page({ slow_endpoints: {} }),
    page({ slow_endpoints: Array.from({ length: 11 }, () => good) }),
    page({ slow_endpoints: [{ ...good, method: "TRACE" }] }),
    page({ slow_endpoints: [{ ...good, route: "/catalog" }] }),
    page({ slow_endpoints: [{ ...good, route: "/api/v1/catalog?token=secret" }] }),
    page({ slow_endpoints: [{ ...good, count: 0 }] }),
    page({ slow_endpoints: [{ ...good, count: 1.5 }] }),
    page({ slow_endpoints: [{ ...good, max_ms: 299 }] }),
    page({ slow_endpoints: [{ ...good, avg_ms: 301 }] }),
    page({ slow_endpoints: [{ ...good, avg_ms: -1 }] }),
    page({ slow_endpoints: [null] }),
  ];
  const originalBaseURL = api.defaults.baseURL;
  for (const [index, bad] of cases.entries()) {
    const server = await serve(bad);
    api.defaults.baseURL = server.url;
    try {
      await assert.rejects(
        requestLogs(filters, undefined, new AbortController().signal),
        /无法核对接口日志格式/,
        `应拒绝第 ${index + 1} 个非法响应`,
      );
    } finally {
      api.defaults.baseURL = originalBaseURL;
      await server.close();
    }
  }
});

test("慢接口达到阈值、无慢接口与额外响应字段均可查询", async () => {
  const originalBaseURL = api.defaults.baseURL;
  const server = await serve(page({
    slow_endpoints: [{ method: "GET", route: "/api/v1/catalog", count: 1, max_ms: 300, avg_ms: 300 }],
    extra_server_only: { secret: "r31-server-field" },
  }));
  let emptyServer;
  api.defaults.baseURL = server.url;
  try {
    const withSlow = await requestLogs(filters, undefined, new AbortController().signal);
    assert.equal(withSlow.slow_request_ms, 300);
    assert.equal(withSlow.slow_endpoints[0].max_ms, 300);
    assert.equal(withSlow.extra_server_only.secret, "r31-server-field");
    await server.close();
    emptyServer = await serve(page());
    api.defaults.baseURL = emptyServer.url;
    const withoutSlow = await requestLogs(filters, undefined, new AbortController().signal);
    assert.deepEqual(withoutSlow.slow_endpoints, []);
    assert.equal(withoutSlow.slow_request_ms, 300);
  } finally {
    api.defaults.baseURL = originalBaseURL;
    await server.close();
    await emptyServer?.close();
  }
});

test("导出仅含本页 10 列白名单，不导出慢接口汇总或额外字段", async () => {
  const originalURL = globalThis.URL.createObjectURL;
  const originalRevoke = globalThis.URL.revokeObjectURL;
  const originalCreate = globalThis.document;
  const originalWindow = globalThis.window;
  let exportedBlob;
  let downloaded = "";
  let revoked = "";
  globalThis.URL.createObjectURL = blob => {
    exportedBlob = blob;
    return "blob:r31-slow-export";
  };
  globalThis.URL.revokeObjectURL = url => { revoked = url; };
  globalThis.window = { setTimeout: callback => { callback(); return 1; } };
  globalThis.document = {
    createElement: () => ({
      click() { downloaded = this.download; },
      href: "",
      download: "",
    }),
  };
  try {
    exportLogs([
      { ...entry(8), extra: "r31-extra-field" },
      { ...entry(7), duration_ms: 299 },
    ], "json");
    const blobText = await exportedBlob.text();
    const rows = JSON.parse(blobText);
    assert.equal(rows.length, 2);
    assert.deepEqual(Object.keys(rows[0]), [
      "time", "level", "module", "method", "route", "status", "code",
      "duration_ms", "request_id", "slow_queries",
    ]);
    assert.equal(rows[0].duration_ms, 350);
    assert.equal(rows[0].slow_queries, "select:1/120ms");
    assert.equal(rows[1].duration_ms, 299);
    assert.equal(Object.hasOwn(rows[0], "extra"), false);
    assert.equal(Object.hasOwn(rows[0], "slow_endpoints"), false);
    assert.equal(downloaded, "requests-8.json");
    assert.equal(revoked, "blob:r31-slow-export");
    assert.equal(blobText.includes("r31-extra-field"), false);
  } finally {
    globalThis.URL.createObjectURL = originalURL;
    globalThis.URL.revokeObjectURL = originalRevoke;
    globalThis.document = originalCreate;
    globalThis.window = originalWindow;
  }
});
