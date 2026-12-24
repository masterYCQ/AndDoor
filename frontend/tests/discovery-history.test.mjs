import test from "node:test";
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { registerHooks } from "node:module";
import { createServer } from "node:http";
import { fileURLToPath, pathToFileURL } from "node:url";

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
const { historyDetail, listHistory, retryHistory } = await import("../src/api/discovery-history.ts");
const { exportHistory, historyRecords, snapshotRows } = await import("../src/utils/discovery.ts");

const ID = "019c0000-7000-8000-8000-000000000001";
const TASK = "019c0000-7000-8000-8000-000000000002";
const CATEGORY = "00000000-0000-7000-8000-000000000001";
const CREATED = "2026-12-23T01:00:00+00:00";

const batch = (overrides = {}) => ({
  id: ID,
  created_at: CREATED,
  task_id: TASK,
  parent_id: null,
  status: "partial",
  total: 2,
  submitted: 1,
  succeeded: 0,
  failed: 1,
  ...overrides,
});
const result = (overrides = {}) => ({
  status: "failed",
  message: "分类已失效",
  finished_at: CREATED,
  ...overrides,
});
const row = (overrides = {}) => ({
  url: "https://alpha.example.com/",
  name: "=甲站点",
  description: "+描述",
  type: "开发协作",
  category_id: CATEGORY,
  category: "研发",
  status: "ready",
  reason: "内置产品识别 · 开发协作",
  owner: "维护人甲",
  contact: "demo@example.com",
  selected: true,
  result: result(),
  ...overrides,
});
const detail = (overrides = {}) => ({
  ...batch(),
  rows: [
    row(),
    row({ url: "https://unselected.example.com/", name: "已收录站", status: "exists", selected: false, result: null }),
  ],
  ...overrides,
});

async function serve(payload, status = 200) {
  const requests = [];
  const server = createServer((request, response) => {
    let body = "";
    request.on("data", chunk => { body += chunk; });
    request.on("end", () => {
      requests.push({ method: request.method, url: request.url, headers: request.headers, body });
      response.writeHead(status, { "Content-Type": "application/json" });
      response.end(JSON.stringify(payload));
    });
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  return {
    url: `http://127.0.0.1:${server.address().port}/api/v1`,
    requests,
    close: () => new Promise(resolve => server.close(resolve)),
  };
}

test("snapshotRows 仅保留 ready/exists/trash 行并冻结展示字段与勾选状态", () => {
  const groups = [
    { id: CATEGORY, name: "研发", builtin: 0 },
  ];
  const candidates = [
    {
      url: "https://alpha.example.com", name: "=甲站点", description: "描述", type: "开发协作",
      category_id: CATEGORY, status: "ready", reason: "内置产品识别", owner: "甲方", contact: "a@example.com",
      checked: true, invalid: "drop", duplicate: true,
    },
    {
      url: "https://exists.example.com", name: "已收录", description: "", type: "其他网站",
      category_id: "unknown", status: "exists", reason: "已收录", owner: "", contact: "", checked: false,
    },
    {
      url: "https://trash.example.com", name: "回收站", description: "", type: "其他网站",
      category_id: CATEGORY, status: "trash", reason: "回收站", owner: "", contact: "", checked: false,
    },
    {
      url: "bad", name: "无效", description: "", type: "", category_id: CATEGORY,
      status: "invalid", reason: "", owner: "", contact: "", checked: true,
    },
    {
      url: "https://dup.example.com", name: "重复", description: "", type: "", category_id: CATEGORY,
      status: "duplicate", reason: "", owner: "", contact: "", checked: false,
    },
  ];
  assert.deepEqual(snapshotRows(candidates, groups), [
    {
      url: "https://alpha.example.com", name: "=甲站点", description: "描述", type: "开发协作",
      category_id: CATEGORY, category: "研发", status: "ready", reason: "内置产品识别",
      owner: "甲方", contact: "a@example.com", selected: true,
    },
    {
      url: "https://exists.example.com", name: "已收录", description: "", type: "其他网站",
      category_id: "unknown", category: "", status: "exists", reason: "已收录",
      owner: "", contact: "", selected: false,
    },
    {
      url: "https://trash.example.com", name: "回收站", description: "", type: "其他网站",
      category_id: CATEGORY, category: "研发", status: "trash", reason: "回收站",
      owner: "", contact: "", selected: false,
    },
  ]);
  assert.deepEqual(snapshotRows([], groups), []);
});

test("historyRecords 仅输出 10 个约定字段，空结果映射为空字符串且不修改输入", () => {
  const source = [
    row(),
    row({ selected: false, result: null }),
  ];
  const before = JSON.stringify(source);
  const records = historyRecords(source);
  assert.deepEqual(records[0], {
    url: "https://alpha.example.com/", name: "=甲站点", description: "+描述", type: "开发协作",
    category: "研发", status: "ready", reason: "内置产品识别 · 开发协作", selected: true,
    result_status: "failed", result_message: "分类已失效",
  });
  assert.equal(records[1].selected, false);
  assert.equal(records[1].result_status, "");
  assert.equal(records[1].result_message, "");
  assert.equal(Object.hasOwn(records[0], "category_id"), false);
  assert.equal(Object.hasOwn(records[0], "owner"), false);
  assert.equal(JSON.stringify(source), before);
});

test("exportHistory 生成 JSON、CSV、Excel 三格式且导出不发起任何网络请求", async () => {
  const originalURL = globalThis.URL.createObjectURL;
  const originalRevoke = globalThis.URL.revokeObjectURL;
  const originalDocument = globalThis.document;
  const originalWindow = globalThis.window;
  const blobs = new Map();
  const downloads = [];
  let sequence = 0;
  globalThis.URL.createObjectURL = blob => {
    const url = `blob:r04-history-${sequence++}`;
    blobs.set(url, blob);
    return url;
  };
  globalThis.URL.revokeObjectURL = () => {};
  globalThis.window = { setTimeout: callback => { callback(); return 1; } };
  globalThis.document = {
    createElement: () => ({
      href: "",
      download: "",
      click() { downloads.push({ href: this.href, download: this.download }); },
    }),
  };
  try {
    const rows = [
      row(),
      row({
        url: "https://formula.example.com/", name: '=1+1,"引号"', description: "@SUM(A1:A2)", type: "-负数",
        category: "+分类", status: "exists", reason: "已收录", selected: false, result: null,
      }),
    ];
    exportHistory(rows, "json", "discovery-history-batch");
    exportHistory(rows, "csv", "discovery-history-batch");
    exportHistory(rows, "xlsx", "discovery-history-batch");
    assert.deepEqual(downloads.map(item => item.download), [
      "discovery-history-batch.json",
      "discovery-history-batch.csv",
      "discovery-history-batch.xlsx",
    ]);
    const jsonBlob = blobs.get(downloads[0].href);
    const jsonText = await jsonBlob.text();
    const exported = JSON.parse(jsonText);
    assert.equal(exported.length, 2);
    assert.equal(exported[0].result_status, "failed");
    assert.equal(exported[1].result_message, "");
    assert.deepEqual(Object.keys(exported[0]), [
      "url", "name", "description", "type", "category", "status", "reason", "selected",
      "result_status", "result_message",
    ]);
    const csvBlob = blobs.get(downloads[1].href);
    assert.equal(csvBlob.type, "text/csv;charset=utf-8");
    const csvBytes = new Uint8Array(await csvBlob.arrayBuffer());
    assert.deepEqual([...csvBytes.slice(0, 3)], [0xef, 0xbb, 0xbf]);
    const csvText = new TextDecoder("utf-8", { ignoreBOM: true }).decode(csvBytes);
    assert.equal(csvText.charCodeAt(0), 0xfeff);
    const lines = csvText.slice(1).split("\r\n");
    assert.equal(lines[0], "网址,名称,描述,类型,分类,状态,依据,已提交,处理状态,处理结果");
    assert.equal(lines.length, 3);
    assert.ok(lines[1].includes('"\'=甲站点"'), lines[1]);
    assert.ok(lines[2].includes('"\'=1+1,""引号"""'), lines[2]);
    assert.ok(lines[2].includes('"\'@SUM(A1:A2)"'), lines[2]);
    assert.ok(lines[2].includes('"\-负数"') === false || lines[2].includes('"\'-负数"'), lines[2]);
    assert.ok(lines[2].includes('"\'+分类"'), lines[2]);
    assert.ok(lines[2].includes('"否"'), lines[2]);
    assert.ok(lines[1].includes('"是"'), lines[1]);
    const xlsxBlob = blobs.get(downloads[2].href);
    assert.equal(xlsxBlob.type, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet");
    const bytes = new Uint8Array(await xlsxBlob.arrayBuffer());
    assert.deepEqual([...bytes.slice(0, 2)], [0x50, 0x4b]);
    const xlsxText = new TextDecoder().decode(bytes);
    assert.ok(xlsxText.includes("xl/worksheets/sheet1.xml"));
    assert.ok(xlsxText.includes("<t xml:space=\"preserve\">=甲站点</t>"));
    assert.ok(xlsxText.includes("<t xml:space=\"preserve\">&lt;t&gt;</t>") === false);
    assert.ok(xlsxText.includes("<c t=\"inlineStr\">"));
  } finally {
    globalThis.URL.createObjectURL = originalURL;
    globalThis.URL.revokeObjectURL = originalRevoke;
    globalThis.document = originalDocument;
    globalThis.window = originalWindow;
  }
});

test("listHistory 校验摘要分页字段并正确传参", async () => {
  const page = { items: [batch()], total: 21, page: 2, page_size: 20 };
  const server = await serve({ data: page });
  const originalBaseURL = api.defaults.baseURL;
  api.defaults.baseURL = server.url;
  try {
    const result = await listHistory(2, new AbortController().signal);
    assert.deepEqual(result, page);
    assert.equal(server.requests.length, 1);
    assert.equal(server.requests[0].method, "GET");
    assert.equal(server.requests[0].url, "/api/v1/discovery-history?page=2&page_size=20");
  } finally {
    api.defaults.baseURL = originalBaseURL;
    await server.close();
  }
});

test("listHistory 拒绝异常摘要、非法状态、超限数量与分类计数不一致", async () => {
  const cases = [
    { items: "bad", total: 0, page: 1, page_size: 20 },
    { items: Array.from({ length: 21 }, () => batch()), total: 21, page: 1, page_size: 20 },
    { items: [{ ...batch(), status: "bogus" }], total: 1, page: 1, page_size: 20 },
    { items: [{ ...batch(), total: 0 }], total: 1, page: 1, page_size: 20 },
    { items: [{ ...batch(), submitted: 3 }], total: 1, page: 1, page_size: 20 },
    { items: [{ ...batch(), succeeded: 1, failed: 1 }], total: 1, page: 1, page_size: 20 },
    { items: [{ ...batch(), parent_id: "bad" }], total: 1, page: 1, page_size: 20 },
    { items: [], total: "1", page: 1, page_size: 20 },
    { items: [], total: 0, page: 2, page_size: 20 },
    { items: [], total: 0, page: 1, page_size: 10 },
  ];
  const originalBaseURL = api.defaults.baseURL;
  for (const bad of cases) {
    const server = await serve({ data: bad });
    api.defaults.baseURL = server.url;
    try {
      await assert.rejects(listHistory(1, new AbortController().signal), /发现历史数据异常/);
    } finally {
      api.defaults.baseURL = originalBaseURL;
      await server.close();
    }
  }
});

test("historyDetail 校验批次 id、行数、勾选数、成功失败计数及结果字段", async () => {
  const originalBaseURL = api.defaults.baseURL;
  const good = detail();
  const validServer = await serve({ data: good });
  api.defaults.baseURL = validServer.url;
  try {
    assert.deepEqual(await historyDetail(ID, new AbortController().signal), good);
    assert.equal(validServer.requests[0].url, `/api/v1/discovery-history/${ID}`);
  } finally {
    api.defaults.baseURL = originalBaseURL;
    await validServer.close();
  }
  const second = row({ url: "https://second.example.com/", selected: true, result: { status: "succeeded", message: "导入成功", finished_at: CREATED } });
  const cases = [
    { ...good, id: TASK },
    { ...good, rows: [good.rows[0]] },
    { ...good, rows: [good.rows[0], { ...good.rows[1], selected: true }] },
    { ...good, rows: [good.rows[0], second], succeeded: 0, failed: 1 },
    { ...good, rows: [good.rows[0], { ...good.rows[1], selected: false, result: null }], total: 2, submitted: 1, succeeded: 1 },
    { ...good, rows: [{ ...good.rows[0], status: "unknown" }, good.rows[1]] },
    { ...good, rows: [{ ...good.rows[0], result: { status: "failed", message: "x", finished_at: "bad" } }, good.rows[1]] },
    { ...good, rows: [{ ...good.rows[0], result: { status: "failed", message: "x".repeat(241), finished_at: CREATED } }, good.rows[1]] },
    { ...good, rows: [{ ...good.rows[0], category_id: "bad" }, good.rows[1]] },
    { ...good, rows: [{ ...good.rows[0], selected: "yes" }, good.rows[1]] },
    { ...good, rows: null },
  ];
  for (const bad of cases) {
    const server = await serve({ data: bad });
    api.defaults.baseURL = server.url;
    try {
      await assert.rejects(historyDetail(ID, new AbortController().signal), /发现历史详情数据异常/);
    } finally {
      api.defaults.baseURL = originalBaseURL;
      await server.close();
    }
  }
});

test("retryHistory 提交修正条目、沿用幂等键并解析任务编号", async () => {
  const originalBaseURL = api.defaults.baseURL;
  const item = {
    url: "https://alpha.example.com/", name: "修正后", description: "描述", category_id: CATEGORY,
    owner: "甲", contact: "13800000000", type: "开发协作", reason: "修正后重试", category: "研发",
  };
  const server = await serve({ data: { task_id: TASK } });
  api.defaults.baseURL = server.url;
  try {
    const id = await retryHistory(ID, "019c0000-7000-8000-8000-000000000099", [item]);
    assert.equal(id, TASK);
    const sent = server.requests[0];
    assert.equal(sent.method, "POST");
    assert.equal(sent.url, `/api/v1/discovery-history/${ID}/retry`);
    assert.equal(sent.headers["idempotency-key"], "019c0000-7000-8000-8000-000000000099");
    assert.deepEqual(JSON.parse(sent.body), { items: [item] });
  } finally {
    api.defaults.baseURL = originalBaseURL;
    await server.close();
  }
  const badServer = await serve({ data: { missing: true } });
  api.defaults.baseURL = badServer.url;
  try {
    await assert.rejects(retryHistory(ID, "bad", [item]), /无法确认重试任务编号/);
  } finally {
    api.defaults.baseURL = originalBaseURL;
    await badServer.close();
  }
});
