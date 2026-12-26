import test from "node:test";
import assert from "node:assert/strict";
import {
  AUTO_FLOOR_LEVEL,
  COOLDOWN_MS,
  EVALUATE_TICK_MS,
  LONG_TASK_MS,
  MAX_DIRECTORY_LEVEL,
  OBSERVE_WINDOW_MS,
  OVERLOAD_BLOCKING_MS,
  OVERLOAD_TASKS,
  RECOVER_WINDOWS,
  capabilityCeiling,
  createGovernor,
  evaluateLoad,
  manualLevel,
  recordLongTask,
  restartGovernor,
  resumeGovernor,
  updateCeiling,
} from "../src/utils/motion-quality.ts";

const environment = (overrides = {}) => ({
  cores: 16,
  memory: 8,
  webgl: true,
  width: 1440,
  dpr: 1,
  ...overrides,
});

test("自动选档常量保持观察窗口、冷却期与恢复门槛", () => {
  assert.deepEqual(
    {
      MAX_DIRECTORY_LEVEL,
      AUTO_FLOOR_LEVEL,
      OBSERVE_WINDOW_MS,
      COOLDOWN_MS,
      RECOVER_WINDOWS,
      OVERLOAD_BLOCKING_MS,
      OVERLOAD_TASKS,
      LONG_TASK_MS,
      EVALUATE_TICK_MS,
    },
    {
      MAX_DIRECTORY_LEVEL: 3,
      AUTO_FLOOR_LEVEL: 1,
      OBSERVE_WINDOW_MS: 4000,
      COOLDOWN_MS: 6000,
      RECOVER_WINDOWS: 2,
      OVERLOAD_BLOCKING_MS: 120,
      OVERLOAD_TASKS: 2,
      LONG_TASK_MS: 50,
      EVALUATE_TICK_MS: 2000,
    },
  );
  assert.equal(EVALUATE_TICK_MS, OBSERVE_WINDOW_MS / 2);
});

test("能力上限综合核心数、内存、WebGL、视口宽度与像素比", () => {
  assert.equal(capabilityCeiling(environment()), 3);
  assert.equal(capabilityCeiling(environment({ cores: 8, memory: null })), 3);
  assert.equal(capabilityCeiling(environment({ cores: 8, memory: 4, dpr: 3 })), 3);
  assert.equal(capabilityCeiling(environment({ cores: 16, memory: 2 })), 1);
  assert.equal(capabilityCeiling(environment({ cores: 16, memory: 2.1 })), 3);
  assert.equal(capabilityCeiling(environment({ cores: 2 })), 1);
  assert.equal(capabilityCeiling(environment({ cores: 1, dpr: 3 })), 1);
  assert.equal(capabilityCeiling(environment({ cores: 4 })), 2);
  assert.equal(capabilityCeiling(environment({ cores: 7 })), 2);
  assert.equal(capabilityCeiling(environment({ webgl: false })), 2);
  assert.equal(capabilityCeiling(environment({ width: 599 })), 2);
  assert.equal(capabilityCeiling(environment({ width: 600 })), 3);
  assert.equal(capabilityCeiling(environment({ cores: 7, dpr: 2.5 })), 2);
  assert.equal(capabilityCeiling(environment({ cores: 4, dpr: 2.49 })), 2);
  assert.equal(capabilityCeiling(environment({ dpr: 3 })), 3);
});

test("合法设备输入缺失时按 4 核与 DPR 1 回落，低核心与高像素比叠加仍受限", () => {
  for (const cores of [0, -1, Number.NaN, Number.POSITIVE_INFINITY]) {
    assert.equal(capabilityCeiling(environment({ cores, webgl: true })), 2);
  }
  for (const dpr of [0, -1, Number.NaN, Number.POSITIVE_INFINITY]) {
    assert.equal(capabilityCeiling(environment({ dpr })), 3);
  }
  assert.equal(
    capabilityCeiling(environment({ cores: 4, webgl: false, width: 390, dpr: 3 })),
    2,
  );
  assert.equal(
    capabilityCeiling(environment({ cores: 2, memory: 1, webgl: false, width: 390, dpr: 3 })),
    1,
  );
});

test("手动档位按能力上限夹持，首次未选择使用标准档且不向上越级", () => {
  assert.equal(manualLevel("", 3), 2);
  assert.equal(manualLevel("", 2), 2);
  assert.equal(manualLevel("", 1), 1);
  assert.equal(manualLevel("L4", 3), 3);
  assert.equal(manualLevel("L4", 2), 2);
  assert.equal(manualLevel("L4", 1), 1);
  assert.equal(manualLevel("L3", 2), 2);
  assert.equal(manualLevel("L2", 3), 2);
  assert.equal(manualLevel("L1", 3), 1);
  assert.equal(manualLevel("L0", 1), 0);
});

test("Auto 初始档位取能力上限，最高 L3 且不低于 L1", () => {
  assert.deepEqual(createGovernor(3, 120), {
    level: 3,
    ceiling: 3,
    lastChangeAt: Number.NEGATIVE_INFINITY,
    windowStart: 120,
    calmWindows: 0,
    samples: [],
  });
  assert.equal(createGovernor(2, 120).level, 2);
  assert.equal(createGovernor(1, 120).level, 1);
  assert.equal(createGovernor(4, 120).level, 3);
});

test("单窗口按长任务数量与累计阻塞判定超载，基线以下与未达阈值不降档", () => {
  const singleShort = createGovernor(3, 0);
  recordLongTask(singleShort, 100, 60);
  assert.deepEqual(evaluateLoad(singleShort, 4000), {
    changed: false,
    level: 3,
    blocking: 10,
    tasks: 1,
  });
  assert.equal(singleShort.level, 3);
  assert.equal(singleShort.lastChangeAt, Number.NEGATIVE_INFINITY);

  const singleThreshold = createGovernor(3, 0);
  recordLongTask(singleThreshold, 100, 170);
  assert.deepEqual(evaluateLoad(singleThreshold, 4000), {
    changed: true,
    level: 2,
    blocking: 120,
    tasks: 1,
  });
  assert.equal(singleThreshold.lastChangeAt, 4000);

  const justBelowThreshold = createGovernor(3, 0);
  recordLongTask(justBelowThreshold, 100, 169);
  assert.deepEqual(evaluateLoad(justBelowThreshold, 4000), {
    changed: false,
    level: 3,
    blocking: 119,
    tasks: 1,
  });

  const twoTasks = createGovernor(3, 0);
  recordLongTask(twoTasks, 100, 51);
  recordLongTask(twoTasks, 300, 51);
  assert.deepEqual(evaluateLoad(twoTasks, 4000), {
    changed: true,
    level: 2,
    blocking: 2,
    tasks: 2,
  });
});

test("未满观察窗口不评估，跨窗口边界且仍在当前窗口内的长任务计入阻塞", () => {
  const early = createGovernor(3, 0);
  recordLongTask(early, 100, 500);
  assert.deepEqual(evaluateLoad(early, 3999), {
    changed: false,
    level: 3,
    blocking: 0,
    tasks: 0,
  });
  assert.equal(early.windowStart, 0);
  assert.equal(early.samples.length, 1);

  const boundary = createGovernor(3, 0);
  recordLongTask(boundary, 3900, 200);
  assert.deepEqual(evaluateLoad(boundary, 4000), {
    changed: true,
    level: 2,
    blocking: 150,
    tasks: 1,
  });
  assert.equal(boundary.windowStart, 4000);
  assert.deepEqual(boundary.samples, []);

  const late = createGovernor(3, 0);
  recordLongTask(late, 100, 60);
  recordLongTask(late, 4100, 200);
  assert.deepEqual(evaluateLoad(late, 4000), {
    changed: false,
    level: 3,
    blocking: 10,
    tasks: 1,
  });
  assert.deepEqual(late.samples, []);
});

test("持续超载受冷却期限制逐级降档，到达 L1 下限后不再下降", () => {
  const state = createGovernor(3, 0);
  recordLongTask(state, 100, 170);
  assert.equal(evaluateLoad(state, 4000).changed, true);
  assert.equal(state.level, 2);
  assert.equal(state.lastChangeAt, 4000);

  recordLongTask(state, 5000, 170);
  assert.equal(evaluateLoad(state, 6000).changed, false);
  assert.deepEqual(evaluateLoad(state, 8000), {
    changed: false,
    level: 2,
    blocking: 120,
    tasks: 1,
  });
  assert.equal(state.lastChangeAt, 4000);

  recordLongTask(state, 9000, 170);
  assert.equal(evaluateLoad(state, 10000).changed, false);
  assert.deepEqual(evaluateLoad(state, 12000), {
    changed: true,
    level: 1,
    blocking: 120,
    tasks: 1,
  });
  assert.equal(state.lastChangeAt, 12000);

  for (const at of [13000, 17000, 21000, 25000]) {
    recordLongTask(state, at, 700);
    const result = evaluateLoad(state, at + 3000);
    assert.equal(result.changed, false);
    assert.equal(result.level, 1);
    assert.equal(state.level, AUTO_FLOOR_LEVEL);
  }
  assert.equal(state.lastChangeAt, 12000);
  assert.equal(state.calmWindows, 0);
});

test("稳定恢复需连续两个空闲窗口，并在冷却期满后逐级回到能力上限", () => {
  const state = createGovernor(3, 0);
  recordLongTask(state, 100, 170);
  evaluateLoad(state, 4000);
  recordLongTask(state, 5000, 170);
  evaluateLoad(state, 6000);
  evaluateLoad(state, 8000);
  recordLongTask(state, 9000, 170);
  evaluateLoad(state, 10000);
  assert.deepEqual(evaluateLoad(state, 12000), {
    changed: true,
    level: 1,
    blocking: 120,
    tasks: 1,
  });

  assert.deepEqual(evaluateLoad(state, 16000), {
    changed: false,
    level: 1,
    blocking: 0,
    tasks: 0,
  });
  assert.equal(state.calmWindows, 1);
  assert.deepEqual(evaluateLoad(state, 20000), {
    changed: true,
    level: 2,
    blocking: 0,
    tasks: 0,
  });
  assert.equal(state.lastChangeAt, 20000);
  assert.equal(state.calmWindows, 0);

  assert.equal(evaluateLoad(state, 24000).changed, false);
  assert.equal(state.calmWindows, 1);
  assert.deepEqual(evaluateLoad(state, 28000), {
    changed: true,
    level: 3,
    blocking: 0,
    tasks: 0,
  });
  assert.equal(state.lastChangeAt, 28000);

  assert.deepEqual(evaluateLoad(state, 32000), {
    changed: false,
    level: 3,
    blocking: 0,
    tasks: 0,
  });
  assert.equal(state.calmWindows, 0);
  assert.equal(RECOVER_WINDOWS, 2);
});

test("恢复期间再次超载会清零连续空闲窗口计数", () => {
  const state = createGovernor(2, 0);
  state.level = 1;
  state.lastChangeAt = 0;

  assert.equal(evaluateLoad(state, 4000).changed, false);
  assert.equal(state.calmWindows, 1);

  recordLongTask(state, 5000, 200);
  assert.deepEqual(evaluateLoad(state, 8000), {
    changed: false,
    level: 1,
    blocking: 150,
    tasks: 1,
  });
  assert.equal(state.calmWindows, 0);

  assert.equal(evaluateLoad(state, 12000).changed, false);
  assert.equal(state.calmWindows, 1);
  assert.deepEqual(evaluateLoad(state, 16000), {
    changed: true,
    level: 2,
    blocking: 0,
    tasks: 0,
  });
});

test("长任务记录过滤非法值并清理结束时间早于当前窗口的旧样本", () => {
  const state = createGovernor(3, 1000);
  for (const [at, duration] of [
    [Number.NaN, 100],
    [1000, Number.NaN],
    [Number.POSITIVE_INFINITY, 100],
    [1000, Number.POSITIVE_INFINITY],
    [1000, 0],
    [1000, -1],
  ]) {
    recordLongTask(state, at, duration);
  }
  assert.deepEqual(state.samples, []);

  recordLongTask(state, 900, 50);
  assert.deepEqual(state.samples, []);
  recordLongTask(state, 950, 50);
  recordLongTask(state, 1500, 100);
  assert.deepEqual(state.samples, [
    { at: 950, duration: 50 },
    { at: 1500, duration: 100 },
  ]);
});

test("能力上限下降时立即夹紧档位，提高上限不自动升档", () => {
  const state = createGovernor(3, 100);
  state.calmWindows = 1;
  assert.equal(updateCeiling(state, 2, 500), true);
  assert.equal(state.ceiling, 2);
  assert.equal(state.level, 2);
  assert.equal(state.lastChangeAt, 500);
  assert.equal(state.calmWindows, 0);

  assert.equal(updateCeiling(state, 3, 800), false);
  assert.equal(state.ceiling, 3);
  assert.equal(state.level, 2);
  assert.equal(state.lastChangeAt, 500);

  assert.equal(updateCeiling(state, 1, 900), true);
  assert.equal(state.level, 1);
  assert.equal(state.lastChangeAt, 900);
  assert.equal(updateCeiling(state, 1, 1000), false);
  assert.equal(state.lastChangeAt, 900);

  const standard = createGovernor(2, 0);
  assert.equal(updateCeiling(standard, 3, 200), false);
  assert.equal(standard.level, 2);
  assert.equal(standard.ceiling, 3);
  assert.equal(standard.lastChangeAt, Number.NEGATIVE_INFINITY);
});

test("重新进入 Auto 恢复到能力上限并清空历史，暂停恢复保留当前档位与上次变更时间", () => {
  const restarted = createGovernor(3, 0);
  restarted.level = 1;
  restarted.lastChangeAt = 12000;
  restarted.windowStart = 12000;
  restarted.calmWindows = 1;
  restarted.samples = [{ at: 13000, duration: 200 }];
  restartGovernor(restarted, 20000);
  assert.deepEqual(restarted, {
    level: 3,
    ceiling: 3,
    lastChangeAt: Number.NEGATIVE_INFINITY,
    windowStart: 20000,
    calmWindows: 0,
    samples: [],
  });

  const resumed = createGovernor(3, 0);
  resumed.level = 1;
  resumed.lastChangeAt = 12000;
  resumed.windowStart = 12000;
  resumed.calmWindows = 1;
  resumed.samples = [{ at: 13000, duration: 200 }];
  resumeGovernor(resumed, 16000);
  assert.deepEqual(resumed, {
    level: 1,
    ceiling: 3,
    lastChangeAt: 12000,
    windowStart: 16000,
    calmWindows: 0,
    samples: [],
  });
  assert.equal(evaluateLoad(resumed, 18000).changed, false);
  assert.equal(resumed.calmWindows, 0);
  assert.equal(evaluateLoad(resumed, 20000).changed, false);
  assert.equal(resumed.calmWindows, 1);
  assert.deepEqual(evaluateLoad(resumed, 24000), {
    changed: true,
    level: 2,
    blocking: 0,
    tasks: 0,
  });
});
