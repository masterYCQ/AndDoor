import { computed, onScopeDispose, ref, shallowRef, watch } from 'vue'
import { defineStore } from 'pinia'
import { explain, readSettings } from '../api/catalog'
import { brandUrl } from '../utils/brand-image'

/** 共享配置以服务器为准，网络失败保留上次值，不将默认预览用作写入基线。 */
export const useShared = defineStore('shared', () => {
  const snapshot = shallowRef<Awaited<ReturnType<typeof readSettings>>>()
  const current = computed(() => snapshot.value?.settings)
  const failure = ref('')
  const loading = ref(false)
  let active: AbortController | undefined
  async function refresh() {
    active?.abort()
    const controller = active = new AbortController()
    loading.value = true
    try {
      const next = await readSettings(controller.signal)
      if (controller.signal.aborted) return
      snapshot.value = next
      failure.value = ''
    } catch (error) {
      if (!controller.signal.aborted) failure.value = explain(error)
    } finally {
      if (!controller.signal.aborted) loading.value = false
    }
  }
  watch(current, value => {
    if (value) document.title = `${value.name} · ${value.english_name}`
  })
  const logo = computed(() => brandUrl(current.value?.logo, 'logo'))
  const icon = document.querySelector<HTMLLinkElement>('link[rel="icon"]')
  const original = icon?.href
  watch(() => current.value?.favicon, value => {
    if (icon && original) icon.href = brandUrl(value, 'favicon') || original
  })
  onScopeDispose(() => {
    active?.abort()
    if (icon && original) icon.href = original
  })
  return { snapshot, current, logo, failure, loading, refresh }
})
