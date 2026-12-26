import { computed, onScopeDispose, ref, watch } from 'vue'
import { defineStore } from 'pinia'
import { usePreferences } from './preferences'
import {
  AUTO_FLOOR_LEVEL,
  capabilityCeiling,
  createGovernor,
  evaluateLoad,
  EVALUATE_TICK_MS,
  manualLevel,
  recordLongTask,
  restartGovernor,
  resumeGovernor,
  updateCeiling,
  type MotionEnvironment,
} from '../utils/motion-quality'

const MIN_INTERVAL = 100
const DURATION = 0.09
const frequencies = { favorite: 784, remove: 392, tab: 523, preview: 659 }

/** 初始化时探测一次 WebGL 并释放测试上下文，避免占用浏览器有限的上下文名额。 */
function detectWebGL(): boolean {
  try {
    const canvas = document.createElement('canvas')
    const context = canvas.getContext('webgl2') || canvas.getContext('webgl')
    const lost = context?.getExtension('WEBGL_lose_context')
    lost?.loseContext()
    return !!context
  } catch {
    return false
  }
}

function readEnvironment(webgl: boolean): MotionEnvironment {
  const memory = (navigator as Navigator & { deviceMemory?: number }).deviceMemory
  return {
    cores: navigator.hardwareConcurrency || 4,
    memory: typeof memory === 'number' ? memory : null,
    webgl,
    width: window.innerWidth,
    dpr: window.devicePixelRatio || 1,
  }
}

/** 当前浏览器支持的长任务观察类型；构造器缺失或都不支持时不采样，Auto 保持能力上限。 */
function longTaskEntryType(): string | undefined {
  if (typeof PerformanceObserver === 'undefined') return undefined
  const types = PerformanceObserver.supportedEntryTypes ?? []
  return types.includes('longtask')
    ? 'longtask'
    : types.includes('long-animation-frame')
      ? 'long-animation-frame'
      : undefined
}

/** 视觉偏好与实际输出隔离。当前目录最高使用局部 3D，不为高档偏好预加载场景。 */
export const useFeedback = defineStore('feedback', () => {
  const personal = usePreferences()
  const media = window.matchMedia('(prefers-reduced-motion: reduce)')
  const reduced = ref(media.matches)
  const soundError = ref('')
  const environment = ref<MotionEnvironment>(readEnvironment(detectWebGL()))
  const ceiling = computed(() => capabilityCeiling(environment.value))
  const governor = createGovernor(ceiling.value, performance.now())
  const autoLevel = ref(governor.level)
  const entryType = longTaskEntryType()
  // 仅 Auto 且页面可见、未要求减少动态效果时采样；其他情况不注册观察器、不设定时器。
  const sampling = computed(
    () => !reduced.value && personal.settings.effects === 'auto' && ceiling.value > AUTO_FLOOR_LEVEL,
  )
  let observer: PerformanceObserver | undefined
  let ticker: number | undefined

  function evaluateLoadNow(now: number) {
    const result = evaluateLoad(governor, now)
    if (result.changed) autoLevel.value = result.level
    // 存在待评估样本或当前低于上限时保留轻量定时器；稳定回到上限且无样本后立即停止。
    if (governor.level < governor.ceiling || governor.samples.length > 0) ensureRecoverTicker()
    else stopTicker()
  }

  function ensureRecoverTicker() {
    if (ticker !== undefined || !sampling.value || document.hidden) return
    ticker = window.setInterval(() => evaluateLoadNow(performance.now()), EVALUATE_TICK_MS)
  }

  function stopTicker() {
    window.clearInterval(ticker)
    ticker = undefined
  }

  function stopSampling() {
    observer?.disconnect()
    observer = undefined
    stopTicker()
  }

  function startSampling() {
    if (!sampling.value || observer || !entryType || document.hidden) return
    try {
      observer = new PerformanceObserver(list => {
        for (const entry of list.getEntries()) {
          recordLongTask(governor, entry.startTime, entry.duration)
        }
        evaluateLoadNow(performance.now())
      })
      observer.observe({ entryTypes: [entryType] })
      // 从当前时刻起算观察窗口；若此前已降级，恢复定时器继续驱动平稳回升。
      resumeGovernor(governor, performance.now())
      if (governor.level < governor.ceiling) ensureRecoverTicker()
    } catch {
      stopSampling()
    }
  }

  function syncSampling() {
    if (sampling.value && !document.hidden) startSampling()
    else stopSampling()
  }

  /** 尺寸或 WebGL 能力变化时重新计算上限；WebGL 丢失会立即夹紧当前档位。 */
  function refreshEnvironment(webgl: boolean) {
    const next = readEnvironment(webgl)
    environment.value = next
    if (updateCeiling(governor, capabilityCeiling(next), performance.now())) {
      autoLevel.value = governor.level
    }
    // 上限高于当前档位时，恢复窗口仍需由定时器驱动。
    if (sampling.value && governor.level < governor.ceiling) ensureRecoverTicker()
  }

  const actual = computed(() => {
    if (reduced.value) return 0
    const choice = personal.settings.effects
    if (choice === 'auto') return Math.min(ceiling.value, autoLevel.value)
    // 手动档位受设备能力上限约束，保留用户选择。
    return manualLevel(choice, ceiling.value)
  })
  const audible = computed(() => personal.settings.sound && !personal.settings.muted && personal.settings.volume > 0)
  let context: AudioContext | undefined
  let last = -Infinity
  function syncMotion() { reduced.value = media.matches }
  function release() {
    const previous = context
    context = undefined
    if (previous && previous.state !== 'closed') {
      void previous.close().catch(() => { soundError.value = '音频设备暂时不可用。' })
    }
  }
  function hide() { if (document.hidden) release() }
  async function play(kind: keyof typeof frequencies) {
    const now = performance.now()
    if (!audible.value || document.hidden || now - last < MIN_INTERVAL) return
    last = now
    try {
      const audio = context ??= new AudioContext()
      if (audio.state === 'suspended') await audio.resume()
      if (audio !== context || !audible.value || document.hidden) return
      const osc = audio.createOscillator()
      const gain = audio.createGain()
      const start = audio.currentTime
      osc.frequency.value = frequencies[kind]
      gain.gain.setValueAtTime(0, start)
      gain.gain.linearRampToValueAtTime(0.08 * personal.settings.volume / 100, start + 0.008)
      gain.gain.exponentialRampToValueAtTime(0.0001, start + DURATION)
      osc.connect(gain).connect(audio.destination)
      osc.onended = () => { osc.disconnect(); gain.disconnect() }
      osc.start(start)
      osc.stop(start + DURATION)
      soundError.value = ''
    } catch {
      release()
      soundError.value = '无法播放音效，请检查浏览器音频权限。'
    }
  }
  watch(actual, level => { document.documentElement.dataset.motion = String(level) }, { immediate: true })
  watch(audible, enabled => { if (!enabled) release() }, { flush: 'sync' })
  watch(sampling, syncSampling, { immediate: true })
  // 每次切换到 Auto 都从当前能力上限重新观察，不沿用上一段自动降级的历史状态。
  watch(
    () => personal.settings.effects,
    (choice, previous) => {
      if (choice === 'auto' && previous !== 'auto') {
        restartGovernor(governor, performance.now())
        autoLevel.value = governor.level
        stopTicker()
        syncSampling()
      }
    },
  )
  function onResize() { refreshEnvironment(environment.value.webgl) }
  function onContextLost(event: Event) {
    // 只响应页面内真实画布的上下文丢失；初始化探测用的离屏测试画布不降级。
    const target = event.target
    if (!(target instanceof HTMLCanvasElement) || !target.isConnected) return
    refreshEnvironment(false)
  }
  media.addEventListener('change', syncMotion)
  document.addEventListener('visibilitychange', hide)
  document.addEventListener('visibilitychange', syncSampling)
  window.addEventListener('resize', onResize)
  document.addEventListener('webglcontextlost', onContextLost, true)
  onScopeDispose(() => {
    stopSampling()
    release()
    media.removeEventListener('change', syncMotion)
    document.removeEventListener('visibilitychange', hide)
    document.removeEventListener('visibilitychange', syncSampling)
    window.removeEventListener('resize', onResize)
    document.removeEventListener('webglcontextlost', onContextLost, true)
    delete document.documentElement.dataset.motion
  })
  return { actual, reduced, audible, soundError, play }
})
