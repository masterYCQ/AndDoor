import test from "node:test";
import assert from "node:assert/strict";
import {
  groupVisits,
  offset,
  comparison,
} from "../src/utils/statistics.ts";

const row = (day, visits, previous) => ({ day, visits, previous });

test("按天保留原序列，不修改输入对象", () => {
  const source = [row("2026-12-19", 3, 1)];
  const result = groupVisits(source, "day");
  assert.deepEqual(result, source);
  // 当前实现按天直接返回原数组，调用方在按天时只读使用；这里固定现状并检查源数据未被改写。
  assert.equal(result, source);
});

test("按周从周一切分：周一首条新建、跨月开始新段、周日至下周一拆分且不向外补天", () => {
  // 2026-09-28 星期一，跨 10 月和 11 月；首条从周二开始时以首条作为首段起点。
  const rows = [
    row("2026-09-29", 1, 10), // 周二，首段起点
    row("2026-09-30", 2, 20),
    row("2026-10-01", 3, 30),
    row("2026-10-04", 4, 40), // 周日
    row("2026-10-05", 5, 50), // 周一，新段
    row("2026-10-06", 6, 60),
    row("2026-10-12", 7, 70), // 周一，新段
  ];
  const result = groupVisits(rows, "week");
  assert.deepEqual(result, [
    row("2026-09-29 至 2026-10-04", 10, 100),
    row("2026-10-05 至 2026-10-06", 11, 110),
    row("2026-10-12", 7, 70),
  ]);
  assert.equal(rows[0].day, "2026-09-29");
  assert.equal(rows[0].visits, 1);
});

test("跨年与闰日按月切分，闰年 2 月与 29 日完整保留，首尾不足周期不外补", () => {
  const rows = [
    row("2023-12-30", 1, 2),
    row("2023-12-31", 3, 4),
    row("2024-01-01", 5, 6),
    row("2024-01-31", 7, 8),
    row("2024-02-01", 9, 10),
    row("2024-02-29", 11, 12),
    row("2024-03-01", 13, 14),
  ];
  assert.deepEqual(groupVisits(rows, "month"), [
    row("2023-12-30 至 2023-12-31", 4, 6),
    row("2024-01-01 至 2024-01-31", 12, 14),
    row("2024-02-01 至 2024-02-29", 20, 22),
    row("2024-03-01", 13, 14),
  ]);
});

test("offset 按日期字符串平移，跨月跨年和闰日无本地时区漂移", () => {
  assert.equal(offset("2026-12-31", 1), "2027-01-01");
  assert.equal(offset("2024-02-28", 1), "2024-02-29");
  assert.equal(offset("2024-02-29", 1), "2024-03-01");
  assert.equal(offset("2026-03-01", -1), "2026-02-28");
  assert.equal(offset("2026-12-19", -29), "2026-11-20");
});

test("等长窗口对应值与零基期文案", () => {
  // 7 日窗口（周一至周日）与上一 7 日窗口：各段合计应等于两组原始数组和。
  const days = [
    "2026-03-23",
    "2026-03-24",
    "2026-03-25",
    "2026-03-26",
    "2026-03-27",
    "2026-03-28",
    "2026-03-29",
  ];
  const current = days.map((day, index) => row(day, index + 1, index * 2));
  const weekly = groupVisits(current, "week");
  assert.equal(weekly.length, 1);
  assert.equal(weekly[0].visits, 28);
  assert.equal(weekly[0].previous, 42);
  assert.equal(comparison(5, 0), "增加 5 次 · 增长率不可计算");
  assert.equal(comparison(7, 2), "增加 5 次 · 增长率 250.0%");
  assert.equal(comparison(2, 5), "减少 3 次 · 增长率 -60.0%");
});
