import test from "node:test";
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { registerHooks } from "node:module";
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

const { calendarPeriods } = await import("../src/utils/comparison-periods.ts");

const range = (start, end) => ({ start, end });

test("今日对比：本期当天、环比昨日、同比去年同日（跨闰日按目标月末）", () => {
  assert.deepEqual(calendarPeriods("2026-12-19", "day"), {
    current: range("2026-12-19", "2026-12-19"),
    previous: range("2026-12-18", "2026-12-18"),
    yearly: range("2025-12-19", "2025-12-19"),
  });
  assert.deepEqual(calendarPeriods("2024-02-29", "day").yearly, range("2023-02-28", "2023-02-28"));
  assert.deepEqual(calendarPeriods("2025-03-01", "day").previous, range("2025-02-28", "2025-02-28"));
});

test("本周对比：周一开始截至今天、上周同进度、去年同一 ISO 周", () => {
  assert.deepEqual(calendarPeriods("2026-12-19", "week"), {
    current: range("2026-12-14", "2026-12-19"),
    previous: range("2026-12-07", "2026-12-12"),
    yearly: range("2025-12-15", "2025-12-20"),
  });
  assert.deepEqual(calendarPeriods("2026-12-14", "week"), {
    current: range("2026-12-14", "2026-12-14"),
    previous: range("2026-12-07", "2026-12-07"),
    yearly: range("2025-12-15", "2025-12-15"),
  });
  assert.deepEqual(calendarPeriods("2026-12-20", "week"), {
    current: range("2026-12-14", "2026-12-20"),
    previous: range("2026-12-07", "2026-12-13"),
    yearly: range("2025-12-15", "2025-12-21"),
  });
});

test("ISO 周跨年：2026-01-01（周四）属于 ISO 2026-W01，周一为 2025-12-29", () => {
  assert.deepEqual(calendarPeriods("2026-01-01", "week"), {
    current: range("2025-12-29", "2026-01-01"),
    previous: range("2025-12-22", "2025-12-25"),
    yearly: range("2024-12-30", "2025-01-02"),
  });
  assert.deepEqual(calendarPeriods("2024-12-30", "week").yearly, range("2024-01-01", "2024-01-01"));
});

test("无第 53 周时上年同比返回 null，不错误映射至其他周", () => {
  assert.equal(calendarPeriods("2026-12-31", "week").yearly, null);
  assert.equal(calendarPeriods("2020-12-31", "week").yearly, null);
  assert.equal(calendarPeriods("2015-12-31", "week").yearly, null);
  assert.equal(calendarPeriods("2027-01-01", "week").yearly, null);
  assert.ok(calendarPeriods("2024-12-23", "week").yearly);
});

test("本月对比：月初至今日、上月同进度（月末截至目标月最后一天）、去年同月", () => {
  assert.deepEqual(calendarPeriods("2026-03-31", "month"), {
    current: range("2026-03-01", "2026-03-31"),
    previous: range("2026-02-01", "2026-02-28"),
    yearly: range("2025-03-01", "2025-03-31"),
  });
  assert.deepEqual(calendarPeriods("2024-03-31", "month").yearly, range("2023-03-01", "2023-03-31"));
  assert.deepEqual(calendarPeriods("2025-03-31", "month").previous, range("2025-02-01", "2025-02-28"));
  assert.deepEqual(calendarPeriods("2024-03-30", "month").previous, range("2024-02-01", "2024-02-29"));
  assert.deepEqual(calendarPeriods("2025-03-29", "month").yearly, range("2024-03-01", "2024-03-29"));
  assert.deepEqual(calendarPeriods("2024-02-29", "month").yearly, range("2023-02-01", "2023-02-28"));
  assert.deepEqual(calendarPeriods("2024-02-28", "month").previous, range("2024-01-01", "2024-01-28"));
  assert.deepEqual(calendarPeriods("2024-01-31", "month").previous, range("2023-12-01", "2023-12-31"));
  assert.deepEqual(calendarPeriods("2025-02-28", "month").previous, range("2025-01-01", "2025-01-28"));
  assert.deepEqual(calendarPeriods("2026-01-15", "month"), {
    current: range("2026-01-01", "2026-01-15"),
    previous: range("2025-12-01", "2025-12-15"),
    yearly: range("2025-01-01", "2025-01-15"),
  });
});
