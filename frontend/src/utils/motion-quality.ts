/**
 * R22 视觉特效等级计算：按浏览器能力、WebGL、视口与像素比确定可用上限，
 * 并按交互期间的长任务负载调整 Auto 的实际档位；全部为纯函数，便于独立验证。
 */

export interface MotionEnvironment {
  /** navigator.hardwareConcurrency，缺失或非法时按 4 核处理。 */
  cores: number
  /** navigator.deviceMemory（GiB），不支持时为 null。 */
  memory: number | null
  /** 当前设备能否创建 WebGL 上下文。 */
  webgl: boolean
  /** 视口宽度（CSS 像素）。 */
  width: number
  /** 设备像素比。 */
  dpr: number
}

export interface LoadSample {
  at: number
  duration: number
}

export interface LoadGovernor {
  level: number
  ceiling: number
  /** 上次调整档位的时间，与 COOLDOWN_MS 一起防止频繁跳档。 */
  lastChangeAt: number
  /** 当前观察窗口的起点；窗口只在采样期间累计，恢复时重置。 */
  windowStart: number
  /** 连续空闲的观察窗口数，达到 RECOVER_WINDOWS 后回升一档。 */
  calmWindows: number
  samples: LoadSample[]
}

export interface GovernorResult {
  changed: boolean
  level: number
  blocking: number
  tasks: number
}

/** 当前目录最高使用局部 3D，不为 L4 预加载完整场景，因此能力上限封顶 L3。 */
export const MAX_DIRECTORY_LEVEL = 3
/** 自动降级保留轻量过渡，不停留在完全静态的 L0，以免核心反馈消失。 */
export const AUTO_FLOOR_LEVEL = 1
/** 观察窗口：只在交互期间计时，空闲时不绘制也不采样。 */
export const OBSERVE_WINDOW_MS = 4000
/** 冷却期：两次档位调整的最小间隔，避免持续重负载下频繁跳档。 */
export const COOLDOWN_MS = 6000
/** 稳定恢复需要连续保持空闲的观察窗口数，比降级更保守。 */
export const RECOVER_WINDOWS = 2
/** 单个观察窗口内累计阻塞时长达到该值即视为超预算（主线程负载）。 */
export const OVERLOAD_BLOCKING_MS = 120
/** 单个观察窗口内长任务数量达到该值即视为超预算（帧耗时）。 */
export const OVERLOAD_TASKS = 2
/** 长任务判定阈值，与浏览器 Long Tasks API 的 50 ms 基线一致。 */
export const LONG_TASK_MS = 50
/** 评估定时器间隔取半个观察窗口，兼顾及时响应与低开销。 */
export const EVALUATE_TICK_MS = OBSERVE_WINDOW_MS / 2

/** 依据设备能力确定可用的最高特效档位，低于上限时局部降级但保留用户选择。 */
export function capabilityCeiling(env: MotionEnvironment): number {
  let ceiling: number = MAX_DIRECTORY_LEVEL
  const cores = Number.isFinite(env.cores) && env.cores > 0 ? env.cores : 4
  if (cores <= 2) ceiling = Math.min(ceiling, 1)
  else if (cores < 8) ceiling = Math.min(ceiling, 2)
  if (env.memory !== null && Number.isFinite(env.memory) && env.memory > 0 && env.memory <= 2) {
    ceiling = Math.min(ceiling, 1)
  }
  // WebGL 不可用时回退到不含 3D 交互的档位。
  if (!env.webgl) ceiling = Math.min(ceiling, 2)
  // 小视口与高像素比叠加低核心数时降低上限，减少每帧绘制压力。
  if (Number.isFinite(env.width) && env.width > 0 && env.width < 600) ceiling = Math.min(ceiling, 2)
  const dpr = Number.isFinite(env.dpr) && env.dpr > 0 ? env.dpr : 1
  if (dpr >= 2.5 && cores < 8) ceiling = Math.min(ceiling, 2)
  return Math.max(0, ceiling)
}

/** Auto 初始档位取能力上限，之后只按负载下降或逐级恢复。 */
export function createGovernor(ceiling: number, now: number): LoadGovernor {
  return {
    level: Math.max(AUTO_FLOOR_LEVEL, Math.min(ceiling, MAX_DIRECTORY_LEVEL)),
    ceiling,
    lastChangeAt: -Infinity,
    windowStart: now,
    calmWindows: 0,
    samples: [],
  }
}

/** 重新开始一段自动观察：恢复到能力上限并清空历史样本与恢复计数。 */
export function restartGovernor(state: LoadGovernor, now: number): void {
  state.level = Math.max(AUTO_FLOOR_LEVEL, Math.min(state.ceiling, MAX_DIRECTORY_LEVEL))
  state.lastChangeAt = -Infinity
  state.windowStart = now
  state.calmWindows = 0
  state.samples = []
}

/** 暂停后恢复观察时丢弃暂停前样本，避免把不可见时段计入空闲恢复。 */
export function resumeGovernor(state: LoadGovernor, now: number): void {
  state.windowStart = now
  state.calmWindows = 0
  state.samples = []
}

/** 记录一次长任务；仅保留与当前观察窗口有重叠的样本，避免长时间运行积累。 */
export function recordLongTask(state: LoadGovernor, at: number, duration: number): void {
  if (!Number.isFinite(at) || !Number.isFinite(duration) || duration <= 0) return
  state.samples.push({ at, duration })
  // 窗口边界前后开始但尚未结束的任务仍计入当前窗口，避免临界长任务被漏掉。
  while (state.samples.length && state.samples[0].at + state.samples[0].duration < state.windowStart) {
    state.samples.shift()
  }
}

/** 每个完整观察窗口结束时评估一次：超预算则降一档，连续稳定后升一档。 */
export function evaluateLoad(state: LoadGovernor, now: number): GovernorResult {
  const empty: GovernorResult = { changed: false, level: state.level, blocking: 0, tasks: 0 }
  if (!Number.isFinite(now) || now - state.windowStart < OBSERVE_WINDOW_MS) return empty
  // 窗口以实际经过的区间为准，确保部分窗口内的样本不会被另一种边界丢弃。
  const start = state.windowStart
  state.windowStart = now
  const samples = state.samples.filter(
    sample => sample.at + sample.duration >= start && sample.at <= now,
  )
  state.samples = []
  const blocking = samples.reduce(
    (sum, sample) => sum + Math.max(0, sample.duration - LONG_TASK_MS),
    0,
  )
  const tasks = samples.length
  const overloaded = tasks >= OVERLOAD_TASKS || blocking >= OVERLOAD_BLOCKING_MS
  if (overloaded) {
    state.calmWindows = 0
    if (state.level > AUTO_FLOOR_LEVEL && now - state.lastChangeAt >= COOLDOWN_MS) {
      state.level -= 1
      state.lastChangeAt = now
      return { changed: true, level: state.level, blocking, tasks }
    }
    return { changed: false, level: state.level, blocking, tasks }
  }
  if (state.level < state.ceiling) {
    state.calmWindows += 1
    if (state.calmWindows >= RECOVER_WINDOWS && now - state.lastChangeAt >= COOLDOWN_MS) {
      state.level += 1
      state.lastChangeAt = now
      state.calmWindows = 0
      return { changed: true, level: state.level, blocking, tasks }
    }
  } else {
    state.calmWindows = 0
  }
  return { changed: false, level: state.level, blocking, tasks }
}

/** 能力上限变化（如 WebGL 丢失）时立即夹紧当前档位，返回是否发生降档。 */
export function updateCeiling(state: LoadGovernor, ceiling: number, now: number): boolean {
  state.ceiling = ceiling
  if (state.level > ceiling) {
    state.level = ceiling
    state.lastChangeAt = now
    state.calmWindows = 0
    return true
  }
  return false
}

/** 手动档位解析：非法值回落到首次未选择的标准档位，不自动向上提升。 */
export function manualLevel(choice: string, ceiling: number): number {
  if (!choice) return Math.min(2, ceiling)
  const value = Number(choice.slice(1))
  return Number.isFinite(value) ? Math.min(ceiling, value) : Math.min(2, ceiling)
}
