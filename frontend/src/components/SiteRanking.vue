<script setup lang="ts">
import { computed, ref, shallowRef, watch } from 'vue'
import { explain, loadPopular, periods, type Period, type Site } from '../api/catalog'
import { inactiveSites } from '../api/site-statistics'
import { useShared } from '../stores/shared'
import { addedAt } from '../utils/order'
import SiteRankingRow from './SiteRankingRow.vue'

const LIST_LIMIT = 10
const PERIOD_KEYS: Period[] = ['today', '7d', '30d', 'all']

const props = defineProps<{ sites: Site[]; favorites: string[] }>()
const emit = defineEmits<{
  visit: [site: Site]
  favorite: [id: string, add: boolean]
  detail: [site: Site]
  edit: [site: Site]
  inspect: [id: string]
}>()

const shared = useShared()
const activeSites = computed(() => props.sites.filter(site => !site.deleted_at))
const sitesById = computed(() => new Map(activeSites.value.map(site => [site.id, site])))
const timeFormat = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai', dateStyle: 'medium', timeStyle: 'short',
})
const popularLimit = computed(() => shared.current?.popular_limit ?? LIST_LIMIT)

/** 添加时间由 UUIDv7 主键前 48 位推导，与“最近添加”视图口径一致。 */
function addedLabel(id: string) {
  const date = addedAt(id)
  return date ? timeFormat.format(date) : '时间未知'
}

interface Row { site: Site; meta: string }

const period = ref<Period>('7d')
const popular = shallowRef<Row[]>([])
const popularPending = ref(false)
const popularProblem = ref('')
const popularRetry = ref(0)
watch([period, popularRetry, activeSites], async ([selected], _, cleanup) => {
  const controller = new AbortController()
  cleanup(() => controller.abort())
  popularProblem.value = ''
  popularPending.value = true
  try {
    const items = await loadPopular(selected, controller.signal)
    if (controller.signal.aborted) return
    popular.value = items.flatMap(item => {
      const site = sitesById.value.get(item.id)
      return site ? [{
        site,
        meta: `${item.visits} 次 · 最后访问 ${timeFormat.format(Date.parse(item.last_visit))}`,
      }] : []
    })
  } catch (error) {
    if (!controller.signal.aborted) popularProblem.value = explain(error)
  } finally {
    if (!controller.signal.aborted) popularPending.value = false
  }
}, { immediate: true })

const inactive = shallowRef<{ days: number; ids: string[] }>()
const inactivePending = ref(false)
const inactiveProblem = ref('')
const inactiveRetry = ref(0)
const inactiveTotal = computed(() => inactive.value?.ids.length ?? 0)
const inactiveRows = computed<Row[]>(() => (inactive.value?.ids ?? []).flatMap(id => {
  const site = sitesById.value.get(id)
  if (!site) return []
  const days = inactive.value?.days ?? 0
  const meta = site.visit_count
    ? `最后一次团队访问距今已满 ${days} 天`
    : `尚无团队访问记录，收录已满 ${days} 天`
  return [{ site, meta }]
}).slice(0, LIST_LIMIT))
watch([inactiveRetry, activeSites], async (_, __, cleanup) => {
  const controller = new AbortController()
  cleanup(() => controller.abort())
  inactiveProblem.value = ''
  inactivePending.value = true
  try {
    const result = await inactiveSites(controller.signal)
    if (!controller.signal.aborted) inactive.value = result
  } catch (error) {
    if (!controller.signal.aborted) inactiveProblem.value = explain(error)
  } finally {
    if (!controller.signal.aborted) inactivePending.value = false
  }
}, { immediate: true })

const newest = computed(() => [...activeSites.value].sort((a, b) => b.id.localeCompare(a.id)))
const recentRows = computed<Row[]>(() => newest.value.slice(0, LIST_LIMIT).map(site => ({
  site, meta: `添加于 ${addedLabel(site.id)} · 北京时间`,
})))
const neverRows = computed<Row[]>(() => newest.value
  .filter(site => !site.visit_count).slice(0, LIST_LIMIT)
  .map(site => ({ site, meta: `添加于 ${addedLabel(site.id)} · 尚无团队访问记录` })))
const neverTotal = computed(() => activeSites.value.filter(site => !site.visit_count).length)
</script>

<template>
  <section class="site-ranking" aria-label="网站排行">
    <h2>网站排行</h2>
    <p>保留今日、近 7 天、近 30 天和全部历史四种热门周期，并列出最近新增、长期未访问与从未访问清单；每项可直接打开、查看详情、收藏、编辑或查看单站统计，列表操作不会改动共享数据。</p>

    <h3>热门排行</h3>
    <div class="ranking-bar">
      <label>排行周期
        <select v-model="period">
          <option v-for="key in PERIOD_KEYS" :key="key" :value="key">{{ periods[key] }}</option>
        </select>
      </label>
      <small>北京时间自然日 · 最多显示 {{ popularLimit }} 名</small>
    </div>
    <p v-if="popularPending" role="status">正在加载热门排行…</p>
    <p v-else-if="popularProblem" role="alert">{{ popularProblem }} <button type="button" @click="popularRetry++">重试热门排行</button></p>
    <ol v-else-if="popular.length" class="ranking-list">
      <SiteRankingRow v-for="(row, index) in popular" :key="row.site.id" :rank="index + 1" :site="row.site" :meta="row.meta"
        :favorited="favorites.includes(row.site.id)" @visit="emit('visit', $event)"
        @favorite="(id, add) => emit('favorite', id, add)" @detail="emit('detail', $event)"
        @edit="emit('edit', $event)" @inspect="emit('inspect', $event)" />
    </ol>
    <p v-else>所选周期暂无团队访问记录。</p>

    <h3>最近新增</h3>
    <p>按添加时间倒序，最多显示 {{ LIST_LIMIT }} 个在册网站。</p>
    <ol v-if="recentRows.length" class="ranking-list">
      <SiteRankingRow v-for="row in recentRows" :key="row.site.id" :site="row.site" :meta="row.meta"
        :favorited="favorites.includes(row.site.id)" @visit="emit('visit', $event)"
        @favorite="(id, add) => emit('favorite', id, add)" @detail="emit('detail', $event)"
        @edit="emit('edit', $event)" @inspect="emit('inspect', $event)" />
    </ol>
    <p v-else>尚无已收录网站。</p>

    <h3>长期未访问</h3>
    <p v-if="inactivePending" role="status">正在读取长期未访问清单…</p>
    <p v-else-if="inactiveProblem" role="alert">{{ inactiveProblem }} <button type="button" @click="inactiveRetry++">重试长期未访问</button></p>
    <template v-else-if="inactive">
      <p>距最后一次团队访问已满 {{ inactive.days }} 天的在册网站，从未访问时从收录起算。共 {{ inactiveTotal }} 个{{ inactiveTotal > inactiveRows.length ? `，最多显示 ${inactiveRows.length} 个` : '' }}。</p>
      <ol v-if="inactiveRows.length" class="ranking-list">
        <SiteRankingRow v-for="row in inactiveRows" :key="row.site.id" :site="row.site" :meta="row.meta"
          :favorited="favorites.includes(row.site.id)" @visit="emit('visit', $event)"
          @favorite="(id, add) => emit('favorite', id, add)" @detail="emit('detail', $event)"
          @edit="emit('edit', $event)" @inspect="emit('inspect', $event)" />
      </ol>
      <p v-else>暂无长期未访问的在册网站。</p>
    </template>

    <h3>从未访问</h3>
    <p>尚无团队访问记录的在册网站，共 {{ neverTotal }} 个{{ neverTotal > neverRows.length ? `，最多显示 ${neverRows.length} 个` : '' }}。</p>
    <ol v-if="neverRows.length" class="ranking-list">
      <SiteRankingRow v-for="row in neverRows" :key="row.site.id" :site="row.site" :meta="row.meta"
        :favorited="favorites.includes(row.site.id)" @visit="emit('visit', $event)"
        @favorite="(id, add) => emit('favorite', id, add)" @detail="emit('detail', $event)"
        @edit="emit('edit', $event)" @inspect="emit('inspect', $event)" />
    </ol>
    <p v-else>所有在册网站均已有团队访问记录。</p>
  </section>
</template>

<style scoped>
.site-ranking { display:grid; grid-template-columns:minmax(0,1fr); gap:10px; min-width:0; }
.ranking-bar { display:flex; flex-wrap:wrap; align-items:flex-end; gap:10px; }
.ranking-bar label { display:grid; gap:6px; max-width:100%; }
.ranking-bar select { color:inherit; background:var(--panel); padding:8px; border:1px solid var(--line); border-radius:8px; }
.ranking-list { display:grid; gap:8px; margin:0; padding:0; list-style:none; min-width:0; }
</style>
