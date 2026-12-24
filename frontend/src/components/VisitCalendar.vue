<script setup lang="ts">
import { computed, ref, shallowRef, watch } from 'vue'
import { explain, loadDayRanking, loadTrend, type Site, type PopularItem } from '../api/catalog'
import { useChartAppearance } from '../composables/useChartAppearance'
import { calendarGeometry, calendarHeatOption } from '../utils/chart-options'
import EChart from './EChart.vue'
import RankingChart from './RankingChart.vue'

const props = defineProps<{ today: string; sites: Site[]; category: string; website: string }>()
const emit = defineEmits<{ day: [date: string] }>()
const currentYear = computed(() => Number(props.today.slice(0, 4)))
const year = ref(currentYear.value)
const cells = shallowRef<{date:string; visits:number}[]>([])
const chosen = ref('')
const hovered = ref('')
const ranking = shallowRef<PopularItem[]>([])
const error = ref('')
const dayError = ref('')
const loading = ref(false)
const retry = ref(0)
const retryDay = ref(0)
const chartReady = ref(false)
const chartFailed = ref(false)
const heatChart = ref<InstanceType<typeof EChart>>()
const { theme: chartTheme } = useChartAppearance()
const maximum = computed(() => Math.max(1, ...cells.value.map(cell => cell.visits)))
const names = computed(() => new Map(props.sites.filter(s => !s.deleted_at).map(s => [s.id, s.name])))
const firstRow = computed(() => (new Date(Date.UTC(year.value, 0, 1)).getUTCDay() + 6) % 7 + 1)
const filters = computed(() => ({category:props.category || undefined, website:props.website || undefined}))
const geometry = computed(() => calendarGeometry(cells.value.length, year.value))
const option = computed(() => calendarHeatOption({ cells: cells.value, year: year.value, theme: chartTheme.value }))

watch([year, filters, retry, () => props.sites, () => props.today], async (_, __, cleanup) => {
  const controller = new AbortController()
  cleanup(() => controller.abort())
  const start = `${year.value}-01-01`
  const end = year.value === currentYear.value ? props.today : `${year.value}-12-31`
  cells.value = []
  hovered.value = error.value = ''
  if (!chosen.value.startsWith(`${year.value}-`)) chosen.value = ''
  try {
    const report = await loadTrend({start,end,...filters.value},controller.signal)
    if (controller.signal.aborted) return
    cells.value = report.daily.map((visits,index) => ({
      date:new Date(Date.UTC(year.value,0,index+1)).toISOString().slice(0,10), visits,
    }))
  } catch (e) { if (!controller.signal.aborted) error.value = explain(e) }
}, {immediate:true})
watch([chosen, filters, retryDay, () => props.sites], async ([day], _, cleanup) => {
  ranking.value = []
  dayError.value = ''
  loading.value = !!day
  if (!day) return
  const controller = new AbortController()
  cleanup(() => controller.abort())
  try {
    const result = await loadDayRanking({day,...filters.value},controller.signal)
    if (!controller.signal.aborted) ranking.value = result
  } catch (e) { if (!controller.signal.aborted) dayError.value = explain(e) }
  finally { if (!controller.signal.aborted) loading.value = false }
})
watch(cells, () => { chartReady.value = false; chartFailed.value = false })
const rankingNames = computed(() => ranking.value.map(row => names.value.get(row.id) ?? '目录已变化'))
const rankingVisits = computed(() => ranking.value.map(row => row.visits))
function retryChart() { chartFailed.value = false; heatChart.value?.retry() }
</script>

<template>
  <section aria-label="日历热力图">
    <div class="row"><h2>日历热力图</h2>
      <select v-model.number="year" aria-label="日历年份">
        <option v-for="n in currentYear - 1969" :key="n" :value="currentYear-n+1">{{ currentYear-n+1 }} 年</option>
      </select>
    </div>
    <p v-if="error" role="alert">{{ error }} <button @click="retry++">重试日历</button></p>
    <p v-else-if="!cells.length" role="status">正在汇总日历…</p>
    <template v-else>
      <p aria-live="polite">{{ hovered || '每列为周一至周日，选择日期查看在册网站排行。' }}</p>
      <div class="calendar-scroll">
        <div class="calendar-stage" :class="{ 'has-chart': chartReady }" :style="{ width: `${geometry.width}px`, height: `${geometry.height}px` }">
          <EChart ref="heatChart" :option="option" :fallback-alert="false" @ready="chartReady = true; chartFailed = false" @failed="chartFailed = true" />
          <div class="calendar" role="group" aria-label="按日期选择">
            <button v-for="(cell,i) in cells" :key="cell.date" :aria-pressed="cell.date===chosen"
              :aria-label="`${cell.date} · ${cell.visits} 次`"
              :style="{gridRowStart:i===0?firstRow:undefined,'--intensity':`${100*Math.sqrt(cell.visits/maximum)}%`}"
              @mouseenter="hovered=`${cell.date} · ${cell.visits} 次`" @focus="hovered=`${cell.date} · ${cell.visits} 次`"
              @click="chosen=cell.date;hovered=`${cell.date} · ${cell.visits} 次`" />
          </div>
        </div>
      </div>
      <p v-if="chartFailed" role="status">交互图表暂不可用，已显示静态日历。<button type="button" @click="retryChart">重试图表</button></p>
    </template>
    <div v-if="chosen">
      <div class="row"><b>{{ chosen }} 在册网站前十</b><button @click="emit('day',chosen)">查看当日时段</button></div>
      <p v-if="dayError" role="alert">{{ dayError }} <button @click="retryDay++">重试当日排行</button></p>
      <p v-else-if="loading">正在查询排行…</p>
      <p v-else-if="!ranking.length">当天没有在册网站访问记录</p>
      <template v-else>
        <RankingChart :names="rankingNames" :visits="rankingVisits" label="当日排行图" />
        <ol><li v-for="row in ranking" :key="row.id">{{ names.get(row.id) ?? '目录已变化' }} · {{ row.visits }} 次</li></ol>
      </template>
    </div>
  </section>
</template>

<style scoped>
.calendar-scroll { max-width:100%; overflow-x:auto; border:1px solid var(--line); border-radius:var(--radius); background:var(--panel) }
.calendar-stage { position:relative }
.calendar-stage :deep(.echart-wrap) { position:absolute; inset:0 }
.calendar { position:absolute; left:0; top:0; display:grid; grid-auto-flow:column; grid-template-rows:repeat(7,24px); grid-auto-columns:24px; gap:4px; padding:56px 16px 10px 74px; pointer-events:none; }
.calendar button { min-height:0; padding:0; border-radius:4px; pointer-events:auto; background:color-mix(in srgb,var(--accent) var(--intensity),var(--line)); border:2px solid transparent; }
.calendar-stage.has-chart .calendar button { background:transparent; }
.calendar button[aria-pressed=true] { border-color:var(--ink); }
.calendar button:focus-visible { outline:2px solid var(--ink); outline-offset:1px; }
select { color:inherit; background:var(--panel); padding:8px; border:1px solid var(--line); border-radius:8px; }
.row { flex-wrap:wrap; }
li { overflow-wrap:anywhere; }
</style>
