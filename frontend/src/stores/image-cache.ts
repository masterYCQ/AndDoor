import { defineStore } from 'pinia'
import { onScopeDispose, ref } from 'vue'
import { randomId } from '../utils/random-id'

const KEY = 'anydoor.image-cache-version.v1'
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/

/** 图片版本只影响当前浏览器的共享图片请求。 */
export const useImageCache = defineStore('image-cache', () => {
  const version = ref('')
  let storage: Storage | undefined
  try {
    storage = window.localStorage
    const saved = storage.getItem(KEY)
    if (saved && UUID.test(saved)) version.value = saved
  } catch {
    // 禁用浏览器存储时仍可在页面内刷新图片。
  }

  function sync(event: StorageEvent) {
    if (!storage || event.storageArea !== storage || (event.key !== KEY && event.key !== null)) return
    version.value = event.newValue && UUID.test(event.newValue) ? event.newValue : ''
  }
  window.addEventListener('storage', sync)
  onScopeDispose(() => window.removeEventListener('storage', sync))

  function refresh(): boolean {
    version.value = randomId()
    try {
      storage = window.localStorage
      storage.setItem(KEY, version.value)
      return true
    } catch {
      return false
    }
  }

  function source(path: string, side?: number): string {
    const query = new URLSearchParams()
    if (side !== undefined) query.set('side', String(side))
    if (version.value) query.set('image_version', version.value)
    const suffix = query.toString()
    return suffix ? `${path}?${suffix}` : path
  }

  return { version, refresh, source }
})
