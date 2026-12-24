import { computed, onScopeDispose, ref, watch } from 'vue'
import { defineStore } from 'pinia'
import { usePreferences } from './preferences'

const MIN_INTERVAL = 100
const DURATION = 0.09
const frequencies = { favorite: 784, remove: 392, tab: 523, preview: 659 }

/** 视觉偏好与实际输出隔离。当前目录最高使用局部 3D，不为高档偏好预加载场景。 */
export const useFeedback = defineStore('feedback', () => {
  const personal = usePreferences()
  const media = window.matchMedia('(prefers-reduced-motion: reduce)')
  const reduced = ref(media.matches)
  const soundError = ref('')
  const actual = computed(() => {
    if (reduced.value) return 0
    const choice = personal.settings.effects
    const cores = navigator.hardwareConcurrency || 4
    const ceiling = cores <= 2 ? 1 : cores < 8 ? 2 : 3
    // 首次未选择时沿用标准目录反馈，并不写入 Auto 偏好。
    if (!choice) return Math.min(2, ceiling)
    if (choice === 'auto') return ceiling
    return Math.min(ceiling, Number(choice.slice(1)))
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
  media.addEventListener('change', syncMotion)
  document.addEventListener('visibilitychange', hide)
  onScopeDispose(() => {
    release()
    media.removeEventListener('change', syncMotion)
    document.removeEventListener('visibilitychange', hide)
    delete document.documentElement.dataset.motion
  })
  return { actual, reduced, audible, soundError, play }
})
