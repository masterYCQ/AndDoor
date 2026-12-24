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
const { cleanupHistory, listTasks, taskDetail } = await import("../src/api/tasks.ts");
const { isTaskPlanKind, parseTaskPlans, taskPlanKinds, taskPlanProblem } = await import("../src/api/task-plans.ts");

const ID = "019c0000-7000-8000-8000-000000000001";
const PLAN = "019c0000-7000-8000-8000-000000000002";
const ORIGIN = "2026-12-23T01:00:00+00:00";

const task = (overrides = {}) => ({
  id: ID,
  kind: "cleanup",
  origin: "scheduled",
  status: "succeeded",
  version: 2,
  total: 1,
  succeeded: 1,
  failed: 0,
  created_at: ORIGIN,
  started_at: ORIGIN,
  ended_at: ORIGIN,
  ...overrides,
});

const result = (overrides = {}) => ({
  position: 0,
  site_id: "ffffffff-ffff-7fff-8000-000000000001",
  status: "succeeded",
  message: "过期任务历史已清理",
  finished_at: ORIGIN,
  attempts: 0,
  ...overrides,
});

const plan = (overrides = {}) => ({
  id: PLAN,
  name: "每日定期清理",
  kind: "cleanup",
  enabled: true,
  time: "04:30",
  frequency: "daily",
  weekday: 1,
  month_day: 1,
  interval_minutes: 1440,
  cron_expression: "",
  catch_up_minutes: 0,
  next_run: "2026-12-23T04:30:00+08:00",
  last_run: {
    id: ID,
    status: "succeeded",
    total: 1,
    succeeded: 1,
    failed: 0,
    created_at: ORIGIN,
    started_at: ORIGIN,
    ended_at: ORIGIN,
  },
  ...overrides,
});

async function serve(payload, status = 200, onRequest = undefined) {
  const requests = [];
  const server = createServer((request, response) => {
    let body = "";
    request.on("data", chunk => { body += chunk; });
    request.on("end", () => {
      requests.push({ method: request.method, url: request.url, headers: request.headers, body });
      if (onRequest) onRequest(response);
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

test("taskPlanKinds 包含定期清理任务历史并接受 cleanup 计划解析", () => {
  assert.equal(taskPlanKinds.cleanup, "定期清理任务历史");
  assert.equal(isTaskPlanKind("cleanup"), true);
  assert.equal(isTaskPlanKind("restore"), false);
  assert.equal(isTaskPlanKind("unknown"), false);
  const valid = plan();
  const document = parseTaskPlans({ version: 1, cron_available: true, items: [valid] });
  assert.equal(document.items[0].kind, "cleanup");
  assert.equal(document.items[0].name, "每日定期清理");
  assert.equal(document.items[0].last_run.status, "succeeded");
  assert.equal(taskPlanProblem({ ...valid, next_run: undefined, last_run: undefined }, true), "");
  const malformed = plan({ kind: "restore" });
  assert.throws(() => parseTaskPlans({ version: 1, cron_available: true, items: [malformed] }), /任务计划数据异常/);
  assert.equal(taskPlanProblem({ ...malformed, next_run: undefined, last_run: undefined }, true), "请选择有效的任务类型");
});

test("parseTaskPlans 对 cleanup 详情的计数、时间和重复名称校验与其他计划一致", () => {
  const badRun = plan({ last_run: { ...plan().last_run, succeeded: 2 } });
  assert.throws(() => parseTaskPlans({ version: 1, cron_available: true, items: [badRun] }), /任务计划运行记录异常/);
  const badStatus = plan({ last_run: { ...plan().last_run, status: "bogus" } });
  assert.throws(() => parseTaskPlans({ version: 1, cron_available: true, items: [badStatus] }), /任务计划运行记录异常/);
  const disabledWithNext = plan({ enabled: false, next_run: "2026-12-23T04:30:00+08:00" });
  assert.throws(() => parseTaskPlans({ version: 1, cron_available: true, items: [disabledWithNext] }), /任务计划下次运行时间与启用状态不一致/);
  const enabledMissingNext = plan({ next_run: null });
  assert.throws(() => parseTaskPlans({ version: 1, cron_available: true, items: [enabledMissingNext] }), /任务计划下次运行时间与启用状态不一致/);
  const duplicate = [plan(), plan({ id: "019c0000-7000-8000-8000-000000000003" })];
  assert.throws(() => parseTaskPlans({ version: 1, cron_available: true, items: duplicate }), /任务计划编号或名称重复/);
  const disabled = parseTaskPlans({ version: 1, cron_available: true, items: [plan({ enabled: false, next_run: null })] });
  assert.equal(disabled.items[0].enabled, false);
  assert.equal(disabled.items[0].next_run, null);
});

test("listTasks 接受 cleanup 列表与筛选参数并校验任务字段", async () => {
  const page = { items: [task()], total: 1, active: 0, page: 2, page_size: 20 };
  const server = await serve({ data: page });
  const originalBaseURL = api.defaults.baseURL;
  api.defaults.baseURL = server.url;
  try {
    const result = await listTasks(2, "", new AbortController().signal, "cleanup", {
      start: "2026-12-01", end: "2026-12-23", origin: "scheduled",
    });
    assert.deepEqual(result, { items: [task()], active: 0, total: 1, size: 20 });
    const url = new URL(server.requests[0].url, "http://127.0.0.1");
    assert.equal(url.pathname, "/api/v1/tasks");
    assert.equal(url.searchParams.get("kind"), "cleanup");
    assert.equal(url.searchParams.get("origin"), "scheduled");
    assert.equal(url.searchParams.get("start"), "2026-12-01");
    assert.equal(url.searchParams.get("end"), "2026-12-23");
    assert.equal(url.searchParams.get("page"), "2");
    assert.equal(url.searchParams.has("status"), false);
  } finally {
    api.defaults.baseURL = originalBaseURL;
    await server.close();
  }
  for (const bad of [
    task({ kind: "bogus" }),
    task({ origin: "bogus" }),
    task({ status: "bogus" }),
    task({ version: 0 }),
    task({ total: 0 }),
    task({ total: 501 }),
    task({ succeeded: 2 }),
    task({ ended_at: "bad" }),
    task({ kind: null }),
  ]) {
    const badServer = await serve({ data: { ...page, items: [bad] } });
    api.defaults.baseURL = badServer.url;
    try {
      await assert.rejects(listTasks(2, "", new AbortController().signal, "cleanup"), /任务列表数据异常/);
    } finally {
      api.defaults.baseURL = originalBaseURL;
      await badServer.close();
    }
  }
});

test("taskDetail 接受 cleanup 单条结果并校验目标和消息结构", async () => {
  const good = { ...task(), items: [result()] };
  const server = await serve({ data: good });
  const originalBaseURL = api.defaults.baseURL;
  api.defaults.baseURL = server.url;
  try {
    assert.deepEqual(await taskDetail(ID, new AbortController().signal), good);
    assert.equal(server.requests[0].url, `/api/v1/tasks/${ID}`);
  } finally {
    api.defaults.baseURL = originalBaseURL;
    await server.close();
  }
  for (const bad of [
    { ...good, id: PLAN },
    { ...good, items: [] },
    { ...good, items: [result({ status: "bogus" })] },
    { ...good, items: [result({ attempts: 5 })] },
    { ...good, items: [result({ message: 1 })] },
    { ...good, items: [result({ finished_at: "bad" })] },
    { ...good, kind: "unknown" },
  ]) {
    const badServer = await serve({ data: bad });
    api.defaults.baseURL = badServer.url;
    try {
      await assert.rejects(taskDetail(ID, new AbortController().signal), /任务明细数据异常/);
    } finally {
      api.defaults.baseURL = originalBaseURL;
      await badServer.close();
    }
  }
});

test("cleanupHistory 提交北京时间日期并解析删除数，拒绝异常响应", async () => {
  const server = await serve({ data: { deleted: 3 } });
  const originalBaseURL = api.defaults.baseURL;
  api.defaults.baseURL = server.url;
  try {
    assert.equal(await cleanupHistory("2026-12-20", new AbortController().signal), 3);
    const sent = server.requests[0];
    assert.equal(sent.method, "POST");
    assert.equal(sent.url, "/api/v1/tasks/history/cleanup");
    assert.deepEqual(JSON.parse(sent.body), { finished_before: "2026-12-20" });
  } finally {
    api.defaults.baseURL = originalBaseURL;
    await server.close();
  }
  for (const bad of [{ deleted: -1 }, { deleted: 1.5 }, { deleted: "3" }, { missing: true }, null]) {
    const badServer = await serve({ data: bad });
    api.defaults.baseURL = badServer.url;
    try {
      await assert.rejects(cleanupHistory("2026-12-20", new AbortController().signal), /无法确认历史清理结果/);
    } finally {
      api.defaults.baseURL = originalBaseURL;
      await badServer.close();
    }
  }
});
