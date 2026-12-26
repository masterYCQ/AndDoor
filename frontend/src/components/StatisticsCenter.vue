<script setup lang="ts">
import { downloadWorkbook } from '../utils/workbook'
import { comparison, offset, DAY_MS, groupVisits, type Interval } from '../utils/statistics'
import { computed, ref, shallowRef, watch } from 'vue'
import { explain, loadTrend, type loadOverview, type Site, type Category } from '../api/catalog'
import { addedAt } from '../utils/order'
import { useChartAppearance } from '../composables/useChartAppearance'
import { weekdayHeatOption } from '../utils/chart-options'
import { readHeatCell, type ChartPoint } from '../utils/chart-theme'
import CalendarComparison from './CalendarComparison.vue'
import CategoryAnalysis from './CategoryAnalysis.vue'
import DirectoryGovernance from './DirectoryGovernance.vue'
import EChart from './EChart.vue'
import SiteRanking from './SiteRanking.vue'
import VisitCalendar from './VisitCalendar.vue'
import VisitTrend from './VisitTrend.vue'

const props = defineProps<{
  sites: Site[]
  groups: Category[]
  favorites: string[]
  overview: Awaited<ReturnType<typeof loadOverview>>
}>()
const emit = defineEmits<{
  category: [id: string]; select: [tab: number]; manage: [name: string, ids: string[]]
  visit: [site: Site]; favorite: [ids: string[], add: boolean]; detail: [site: Site]; edit: [site: Site]
}>()
const allHistory = ref(false)
const start = ref(offset(props.overview.day, -6))
const effectiveStart = computed(() => report.value?.start ?? start.value)
const end = ref(props.overview.day)
const category = ref('')
const website = ref('')
const retry = ref(0)
const pending = ref(false)
const problem = ref('')
const report = shallowRef<Awaited<ReturnType<typeof loadTrend>>>()
const { theme: chartTheme } = useChartAppearance()
const heatChart = ref<InstanceType<typeof EChart>>()
const heatFailed = ref(false)
const active = computed(() => props.sites.filter(site => !site.deleted_at))
const options = computed(() => active.value.filter(site => !category.value || category.value === site.category_id))
const groups = computed(() => {
  const counts = new Map<string, number>()
  for (const site of active.value) counts.set(site.category_id, (counts.get(site.category_id) ?? 0) + 1)
  return props.groups.map(group => ({ ...group, count: counts.get(group.id) ?? 0 }))
})
const metrics = computed(() => {
  const o = props.overview
  const startMs = Date.parse(`${o.day}T00:00:00+08:00`)
  const created = active.value.map(site => addedAt(site.id)?.getTime() ?? 0)
  const added = (days: number) => created.filter(t => t >= startMs - (days - 1) * DAY_MS && t < startMs + DAY_MS).length
  return {
    正常网站: active.value.length, 一级分类: props.groups.length, 今日访问: o.today, 昨日访问: o.yesterday,
    近7天访问: o.week, 近30天访问: o.month, 累计访问: o.total, 今日新增: added(1), 近7天新增: added(7),
    近30天新增: added(30), 未分类: groups.value.find(g => g.builtin)?.count ?? 0,
    回收站: props.sites.length - active.value.length, 缺少维护人: active.value.filter(s => !s.owner).length,
    从未访问: active.value.filter(s => !s.visit_count).length,
  }
})
const sum = (values: number[]) => values.reduce((a, b) => a + b, 0)
const growthNames = computed(() => new Map(options.value.map(site => [site.id, site.name])))

const comparisonLabel = computed(() => report.value ? comparison(sum(report.value.daily), sum(report.value.previous)) : '')
const daily = computed(() => report.value?.daily.map((visits, index) => ({
  day: offset(effectiveStart.value, index), visits, previous: report.value?.previous[index] ?? 0,
})) ?? [])
const interval = ref<Interval | 'hour'>('day')
const hourly = computed(() => interval.value === 'hour')
const grouped = computed(() => {
  if (interval.value !== 'hour') return groupVisits(daily.value, interval.value)
  const series = report.value?.hours
  if (!series) return []
  return series.current.map((visits, index) => ({
    day: `${daily.value[Math.floor(index / 24)].day} ${String(index % 24).padStart(2, '0')}:00`,
    visits, previous: series.previous[index],
  }))
})
// 逐小时明细最多 8784 行，表格分页渲染，导出始终取全部筛选结果。
const page = ref(1)
const pageSize = 96
const pages = computed(() => Math.ceil(grouped.value.length / pageSize))
const paginated = computed(() => hourly.value || grouped.value.length > 366)
const displayed = computed(() => paginated.value
  ? grouped.value.slice((page.value - 1) * pageSize, page.value * pageSize) : grouped.value)
watch([interval, report], () => { page.value = 1 })
const headers = computed(() => interval.value === 'day'
  ? ['日期','访问次数','上一周期对应日访问次数']
  : [hourly.value ? '小时（北京时间）' : interval.value === 'week' ? '周内日期范围' : '月内日期范围','访问次数','上期对应时段访问次数'])
const peak = computed(() => Math.max(1, ...(report.value?.heat.flat() ?? [])))
const days = ['一','二','三','四','五','六','日']
const picked = ref('')
const heatOption = computed(() => weekdayHeatOption({ heat: report.value?.heat ?? [], days, theme: chartTheme.value }))
/** 悬停或点击热力格时更新联动文本；离开画布后恢复提示。 */
function showHeat(point: ChartPoint | null) {
  if (!point) { picked.value = ''; return }
  const cell = readHeatCell(point.value)
  if (cell) picked.value = `星期${days[cell.day]} ${cell.hour} 时 · ${cell.visits} 次`
}
watch(report, () => { heatFailed.value = false })
function retryHeat() { heatFailed.value = false; heatChart.value?.retry() }
function history() {
  range(1)
  allHistory.value = true
  interval.value = 'month'
}
function range(count: number) {
  allHistory.value = false
  end.value = props.overview.day
  start.value = offset(end.value, 1 - count)
}
/** 排行清单的“查看单站统计”沿用趋势区的单站筛选，先清除分类限制以确保该站在选项中。 */
function inspectSite(id: string) {
  category.value = ''
  website.value = id
}
function exportRows(format: 'csv' | 'json' | 'xlsx') {
  if (!report.value || pending.value || problem.value) return
  if (format === 'xlsx') {
    const { heat, previous, daily: visits } = report.value
    return downloadWorkbook(`visits-${effectiveStart.value}-${end.value}`,
      [...headers.value,'分类编号','网站编号'], [
        ...grouped.value.map(row => [row.day,row.visits,row.previous,category.value,website.value]),
        ['合计',sum(visits),sum(previous)], [],
        ['星期（北京时间）','小时','访问次数'],
        ...heat.flatMap((hours,index) => hours.map((count,hour) => [`星期${days[index]}`,hour,count])),
      ])
  }
  const csv = [headers.value.join(','), ...grouped.value.map(row => `${row.day},${row.visits},${row.previous}`)]
  const blob = format === 'csv' ? new Blob(['\ufeff' + csv.join('\r\n')], { type: 'text/csv;charset=utf-8' }) :
    new Blob([JSON.stringify({ start: effectiveStart.value, end: end.value, category: category.value, website: website.value, daily: daily.value, ...(interval.value === 'day' ? {} : { interval: interval.value, periods: grouped.value }), heat: report.value?.heat })], { type: 'application/json' })
  const link = document.createElement('a')
  link.href = URL.createObjectURL(blob)
  link.download = `visits-${effectiveStart.value}-${end.value}.${format}`
  link.click()
  window.setTimeout(() => URL.revokeObjectURL(link.href), 1000)
}
watch(groups, items => {
  if (category.value && !items.some(g => g.id === category.value)) category.value = ''
})
watch(options, items => {
  if (website.value && !items.some(s => s.id === website.value)) website.value = ''
})
watch([start, end, category, website, hourly, allHistory, retry, () => props.sites], async (_, __, cleanup) => {
  const controller = new AbortController()
  cleanup(() => controller.abort())
  picked.value = problem.value = ''
  report.value = undefined
  pending.value = false
  const span = (Date.parse(end.value) - Date.parse(start.value)) / DAY_MS
  if (!Number.isFinite(span) || span < 0 || span >= 366 || end.value > props.overview.day) {
    problem.value = '请选择截至今天、最长 366 天的有效日期范围。'
    return
  }
  pending.value = true
  try {
    const result = await loadTrend({
      start: start.value, end: end.value, category: category.value || undefined,
      website: website.value || undefined, growth: website.value ? undefined : true,
      hourly: hourly.value || undefined, all_history: allHistory.value || undefined,
    }, controller.signal)
    if (!controller.signal.aborted) report.value = result
  } catch (error) {
    if (!controller.signal.aborted) problem.value = explain(error)
  } finally { if (!controller.signal.aborted) pending.value = false }
}, { immediate: true })
</script>

<template>
  <section class="statistics" aria-label="统计中心">
    <p>{{ overview.day }} · 北京时间 · 全站访问包含回收站和归档数据；分类及单站仅统计当前正常网站。</p>
    <dl><div v-for="(value,label) in metrics" :key="label"><dt>{{ label }}</dt><dd>{{ value.toLocaleString() }}</dd></div></dl>
    <div class="actions"><button @click="emit('select',5)">团队热门排行</button><button @click="emit('select',6)">最近新增网站</button></div>
    <h2>访问趋势</h2>
    <div class="actions">
      <button v-for="n in [1,7,30,90,365]" :key="n" @click="range(n)">{{ n === 1 ? '今日' : `近 ${n} 天` }}</button>
      <button @click="allHistory=false;start=end=offset(overview.day,-1)">昨日</button>
      <button :aria-pressed="allHistory" @click="history">全部历史</button>
      <button v-if="allHistory" @click="range(7)">返回自定义日期</button>
    </div>
    <div class="actions">
      <span v-if="allHistory">{{ report ? `${effectiveStart} 至 ${end}` : '全部历史' }} · 从所选范围的首次访问日开始，无记录时仅显示今日。超过 366 天请按天、周或月查看。</span>
      <template v-else>
        <label>开始日期<input v-model="start" type="date" min="1970-01-01" :max="overview.day"></label>
        <label>结束日期<input v-model="end" type="date" :min="start" :max="overview.day"></label>
      </template>
      <label>统计分类<select v-model="category"><option value="">全部分类</option><option v-for="g in groups" :key="g.id" :value="g.id">{{ g.name }}</option></select></label>
      <label>单站统计<select v-model="website"><option value="">全部网站</option><option v-for="s in options" :key="s.id" :value="s.id">{{ s.name }} · {{ s.url }}</option></select></label>
    </div>
    <CalendarComparison :today="overview.day" :category="category" :website="website" />
    <VisitCalendar :today="overview.day" :sites="sites" :category="category" :website="website" @day="day => { allHistory=false; start=day; end=day; picked='' }" />
    <label>汇总方式<select v-model="interval"><option value="hour">按小时</option><option value="day">按天</option><option value="week">按周（周一开始）</option><option value="month">按月</option></select></label>
    <p v-if="pending" role="status">正在汇总访问数据…</p>
    <p v-else-if="problem" role="alert">{{ problem }} <button @click="retry++">重试趋势</button></p>
    <template v-else-if="report">
      <div class="actions"><b>共 {{ sum(report.daily) }} 次</b><span>较上一等长周期{{ comparisonLabel }}</span>
        <button @click="exportRows('xlsx')">导出 Excel</button>
        <button @click="exportRows('csv')">导出 CSV</button><button @click="exportRows('json')">导出 JSON</button>
      </div>
      <VisitTrend :rows="grouped" :start="effectiveStart" :end="end" :interval="interval" :category="category" :website="website" />
      <div v-if="paginated && pages > 1" class="actions">
        <button :disabled="page <= 1" @click="page--">上一页{{ hourly ? '小时' : '分段' }}数据</button>
        <span aria-live="polite">第 {{ page }} / {{ pages }} 页，导出包含所有页</span>
        <button :disabled="page >= pages" @click="page++">下一页{{ hourly ? '小时' : '分段' }}数据</button>
      </div>
      <p v-if="interval !== 'day'">只统计所选范围内的日期。上期按整个查询范围向前平移 {{ daily.length }} 天，再合计对应日期的访问量。</p>
      <div class="scroll" tabindex="0" :aria-label="interval === 'day' ? '每日访问数据' : '分段访问数据'"><table>
        <thead><tr><th>{{ headers[0] }}</th><th>访问量</th><th>{{ interval === 'day' ? '上期对应日' : '上期对应时段' }}</th><th>变化</th></tr></thead>
        <tbody><tr v-for="row in displayed" :key="row.day"><th>{{ row.day }}</th><td>{{ row.visits }}</td><td>{{ row.previous }}</td><td>{{ comparison(row.visits,row.previous) }}</td></tr></tbody>
      </table></div>
      <section v-if="!website" aria-label="增长最快">
        <h2>增长最快</h2>
        <p>按较上一等长周期增加的访问次数排列，最多显示 10 个在册网站。</p>
        <ol v-if="report.growth.length">
          <li v-for="row in report.growth" :key="row.id">
            <button v-if="growthNames.has(row.id)" @click="website = row.id">
              {{ growthNames.get(row.id) }} · 查看单站统计
            </button>
            <span v-else>网站目录待同步</span>
            上期 {{ row.previous }} 次，本期 {{ row.current }} 次，{{ comparison(row.current, row.previous) }}
          </li>
        </ol>
        <p v-else>本期没有访问量增长的在册网站。</p>
      </section>
      <h2>星期与小时分布</h2>
      <p aria-live="polite">{{ picked || '悬停或点选热力格查看访问次数，颜色越深表示访问越多。' }}</p>
      <div class="heat-card">
        <EChart ref="heatChart" :option="heatOption" :fallback-alert="false" @ready="heatFailed = false" @failed="heatFailed = true" @hover="showHeat" @click="showHeat" />
      </div>
      <p v-if="heatFailed" role="status">交互图表暂不可用，已显示数据表。<button type="button" @click="retryHeat">重试图表</button></p>
      <details class="heat-data"><summary>查看星期与小时数据表</summary>
        <div class="scroll"><table class="heat"><thead><tr><th>星期</th><th v-for="h in 24" :key="h">{{ h-1 }}</th></tr></thead>
          <tbody><tr v-for="(row,i) in report.heat" :key="days[i]"><th>{{ days[i] }}</th><td v-for="(n,h) in row" :key="h">
            <button :style="{ '--amount': `${Math.round(n/peak*100)}%` }" :aria-label="`星期${days[i]} ${h} 时 ${n} 次`"
              @focus="picked=`星期${days[i]} ${h} 时 · ${n} 次`" @mouseenter="picked=`星期${days[i]} ${h} 时 · ${n} 次`" @click="picked=`星期${days[i]} ${h} 时 · ${n} 次`" />
          </td></tr></tbody>
        </table></div>
      </details>
    </template>
    <SiteRanking :sites="sites" :favorites="favorites" @visit="emit('visit', $event)"
      @favorite="(id, add) => emit('favorite', [id], add)" @detail="emit('detail', $event)"
      @edit="emit('edit', $event)" @inspect="inspectSite" />
    <CategoryAnalysis v-if="(!allHistory || report) && effectiveStart && end && effectiveStart <= end && end <= overview.day && Date.parse(end)-Date.parse(effectiveStart) <= 365*DAY_MS" :start="effectiveStart" :end="end" :sites="active" :groups="props.groups" @category="id => emit('category',id)" />
    <DirectoryGovernance :sites="sites" :groups="props.groups" @manage="(name, ids) => emit('manage', name, ids)" />
    <h2>分类分布</h2>
    <div class="actions"><button v-for="g in groups" :key="g.id" @click="emit('category',g.id)">{{ g.name }} · {{ g.count }} 个网站</button></div>
  </section>
</template>

<style scoped>
.statistics { display:grid; grid-template-columns:minmax(0,1fr); gap:var(--gap); }
dl { display:grid; grid-template-columns:repeat(auto-fit,minmax(140px,1fr)); gap:10px; }
dl div,.scroll { background:var(--panel); border:1px solid var(--line); border-radius:var(--radius); }
dl div { padding:14px; }
dt { color:var(--muted); font-size:14px; }
dd { margin:6px 0 0; font-size:24px; font-variant-numeric:tabular-nums; }
.actions { display:flex; flex-wrap:wrap; align-items:center; gap:10px; }
label { display:grid; gap:6px; max-width:100%; }
select,input { background:var(--panel); color:inherit; padding:10px; border:1px solid var(--line); border-radius:8px; width:min(240px,100%); min-width:0; }
.scroll { overflow:auto; max-height:360px; }
table { width:100%; white-space:nowrap; text-align:left; font-variant-numeric:tabular-nums; }
th,td { padding:10px; }
thead th { position:sticky; top:0; background:var(--panel); }
.heat td,.heat th { padding:3px; text-align:center; }
.heat button { background:color-mix(in srgb,var(--accent) var(--amount),var(--paper)); width:32px; height:32px; border-radius:5px; padding:0; }
.heat button:focus-visible { outline-offset:1px; }
.heat-card { height:320px; min-width:0; border:1px solid var(--line); border-radius:var(--radius); background:var(--panel); padding:6px; }
.heat-data { min-width:0; }
.heat-data summary { cursor:pointer; color:var(--muted); padding:4px 0; }
</style>
