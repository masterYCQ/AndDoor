import { computed, onScopeDispose, ref } from 'vue'
import { defineStore } from 'pinia'

export const labels = {
  favorites: '我的收藏', recent: '最近访问', frequent: '常用网站', popular: '团队热门', overview: '统计概览',
}
export type ModuleId = keyof typeof labels
const initial: ModuleId[] = ['favorites', 'recent', 'frequent', 'popular', 'overview']
const KEY = 'anydoor.home.v1'

function modules(value: unknown): ModuleId[] {
  if (!Array.isArray(value)) return []
  return [...new Set(value.filter((id): id is ModuleId => typeof id === 'string' && Object.hasOwn(labels, id)))]
}

/** 模块位置和显隐独立保存，隐藏不丢失位置，新增模块补在末尾。 */
export const useHome = defineStore('home', () => {
  const order = ref([...initial])
  const hidden = ref<ModuleId[]>([])
  const notice = ref('')
  const visible = computed(() => order.value.filter(id => !hidden.value.includes(id)))

  function read() {
    try {
      const data: unknown = JSON.parse(localStorage.getItem(KEY) ?? '{}')
      if (!data || typeof data !== 'object') throw Error('无效布局')
      const saved = 'order' in data ? modules(data.order) : []
      order.value = [...saved, ...initial.filter(id => !saved.includes(id))]
      hidden.value = 'hidden' in data ? modules(data.hidden) : []
      notice.value = ''
    } catch { notice.value = '无法读取首页布局，当前页面仍可调整。' }
  }
  function save() {
    try {
      localStorage.setItem(KEY, JSON.stringify({ order: order.value, hidden: hidden.value }))
      notice.value = ''
    } catch { notice.value = '无法保存布局，调整仅在当前页面生效。' }
  }
  function move(id: ModuleId, to: number) {
    const from = order.value.indexOf(id)
    if (from < 0 || from === to || to < 0 || to >= order.value.length) return
    const next = order.value.filter(key => key !== id)
    next.splice(to, 0, id)
    order.value = next
    save()
  }
  function toggle(id: ModuleId) {
    hidden.value = hidden.value.includes(id) ? hidden.value.filter(key => key !== id) : [...hidden.value, id]
    save()
  }
  function reset() {
    order.value = [...initial]
    hidden.value = []
    save()
  }
  function sync(event: StorageEvent) {
    if (event.key === KEY || event.key === null) read()
  }
  read()
  window.addEventListener('storage', sync)
  onScopeDispose(() => window.removeEventListener('storage', sync))
  return { order, hidden, visible, notice, move, toggle, reset }
})
