import { defineStore } from 'pinia'
import { computed, onScopeDispose, ref, watch } from 'vue'
import { isFallbackIconStyle, type FallbackIconStyle } from '../utils/fallback-icon'

const KEY = 'anydoor.preferences.v1'
const displayDefaults = {
  theme: 'system', accent: '#2563eb', layout: 'cards', size: 'medium',
  target: '_blank', covers: true, description: true, address: true, owner: true, visits: false,
  effects: 'auto', sound: false, muted: false, volume: 30,
  iconBackground: '', iconShape: 'default', iconScale: 100, iconPadding: 0, iconTint: false,
}
const defaults: typeof displayDefaults & { fallbackIcon: FallbackIconStyle } = {
  ...displayDefaults, fallbackIcon: 'initial',
}

/** 只恢复已知偏好，不能把浏览器存储中的任意内容写进 CSS 或链接目标。 */
function decode(raw: string | null) {
  const value: unknown = JSON.parse(raw ?? '{}')
  const result = { ...defaults }
  if (!value || typeof value !== 'object') return result
  if ('fallbackIcon' in value && isFallbackIconStyle(value.fallbackIcon)) {
    result.fallbackIcon = value.fallbackIcon
  }
  for (const [key, options] of [
    ['theme', ['system', 'light', 'dark']], ['layout', ['cards', 'masonry', 'dial', 'list', 'compact']],
    ['size', ['small', 'medium', 'large']], ['target', ['_blank', '_self']],
    ['effects', ['auto', 'L0', 'L1', 'L2', 'L3', 'L4']],
    ['iconShape', ['default', 'round', 'rounded', 'original']],
  ] as const) {
    const field: unknown = Reflect.get(value, key)
    if (typeof field === 'string' && options.some(option => option === field)) result[key] = field
  }
  if ('volume' in value && typeof value.volume === 'number' && Number.isInteger(value.volume) && value.volume >= 0 && value.volume <= 100) result.volume = value.volume
  for (const key of ['description', 'address', 'owner', 'visits', 'sound', 'muted', 'covers', 'iconTint'] as const) {
    const field: unknown = Reflect.get(value, key)
    if (typeof field === 'boolean') result[key] = field
  }
  for (const key of ['accent', 'iconBackground'] as const) {
    const color: unknown = Reflect.get(value, key)
    if (typeof color === 'string' && /^#[a-f0-9]{6}$/i.test(color)) result[key] = color
  }
  for (const [key, min, max] of [['iconScale', 50, 100], ['iconPadding', 0, 20]] as const) {
    const field: unknown = Reflect.get(value, key)
    if (typeof field === 'number' && Number.isInteger(field) && field >= min && field <= max) {
      result[key] = field
    }
  }
  return result
}

/** 个人展示选项只在当前浏览器同步，不参与共享目录快照和备份。 */
export const usePreferences = defineStore('preferences', () => {
  const settings = ref({ ...defaults })
  const notice = ref('')
  let restoring = false
  function restore() {
    restoring = true
    try {
      settings.value = decode(localStorage.getItem(KEY))
      notice.value = ''
    } catch {
      notice.value = '无法读取个人设置，暂时保留当前显示。'
    } finally {
      restoring = false
    }
  }
  restore()
  watch(settings, value => {
    if (restoring) return
    try {
      localStorage.setItem(KEY, JSON.stringify(value))
      notice.value = ''
    } catch {
      notice.value = '无法保存设置，本次调整仅在当前页面生效。'
    }
  }, { deep: true, flush: 'sync' })
  const system = window.matchMedia('(prefers-color-scheme: dark)')
  const systemDark = ref(system.matches)
  const dark = computed(() => settings.value.theme === 'system' ? systemDark.value : settings.value.theme === 'dark')
  function updateSystem() { systemDark.value = system.matches }
  function sync(event: StorageEvent) {
    if (event.key === KEY || event.key === null) restore()
  }
  const root = document.documentElement
  watch([dark, () => settings.value.accent], ([night, color]) => {
    root.dataset.theme = night ? 'dark' : 'light'
    root.style.setProperty('--personal-accent', color)
  }, { immediate: true })
  window.addEventListener('storage', sync)
  system.addEventListener('change', updateSystem)
  onScopeDispose(() => {
    window.removeEventListener('storage', sync)
    system.removeEventListener('change', updateSystem)
    delete root.dataset.theme
    root.style.removeProperty('--personal-accent')
  })
  function reset() { settings.value = { ...defaults } }
  return { settings, notice, reset }
})
