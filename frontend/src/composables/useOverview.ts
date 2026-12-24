import { ref, shallowRef, watch, type Ref } from 'vue'
import { explain, loadOverview, type Site } from '../api/catalog'

/** 首页与统计页共用一次请求，访问计数变化时即使目录版本不变也更新。 */
export function useOverview(sites: Ref<Site[]>, enabled: Ref<boolean>) {
  const overview = shallowRef<Awaited<ReturnType<typeof loadOverview>>>()
  const failure = ref('')
  const retry = ref(0)
  watch([sites, enabled, retry], async ([, visible], _, cleanup) => {
    if (!visible) return
    const controller = new AbortController()
    cleanup(() => controller.abort())
    failure.value = ''
    try {
      const result = await loadOverview(controller.signal)
      if (!controller.signal.aborted) overview.value = result
    } catch (error) {
      if (!controller.signal.aborted) failure.value = explain(error)
    }
  }, { immediate: true })
  return { overview, failure, retry }
}
