<script setup lang="ts">
import { computed, ref, shallowRef, watch } from 'vue'
import { explain } from '../api/catalog'
import { siteStatistics } from '../api/site-statistics'
import { useChartAppearance } from '../composables/useChartAppearance'
import { siteHoursOption, siteTrendOption } from '../utils/chart-options'
import { comparison, offset } from '../utils/statistics'
import EChart from './EChart.vue'

const props = defineProps<{ id:string }>()
const report = shallowRef<Awaited<ReturnType<typeof siteStatistics>>>()
const error = ref('')
const retry = ref(0)
const trendFailed = ref(false)
const hoursFailed = ref(false)
const trendChart = ref<InstanceType<typeof EChart>>()
const hoursChart = ref<InstanceType<typeof EChart>>()
const { theme: chartTheme } = useChartAppearance()
const sum = (values:number[]) => values.reduce((a,b)=>a+b,0)
const periods = computed(()=>{
  const data = report.value
  if (!data) return []
  const days = [...data.previous,...data.daily]
  return [1,7,30].map(n=>({label:n===1?'今日':`近 ${n} 天`,count:sum(days.slice(-n)),previous:sum(days.slice(-2*n,-n))}))
})
// 详情表格保留近 30 天每日与上期对应日；趋势图沿用同一序列与日期标签。
const siteDays = computed(() => {
  const data = report.value
  if (!data) return []
  return data.daily.map((visits, index) => ({
    day: offset(data.end, index - 29), visits, previous: data.previous[index] ?? 0,
  }))
})
const trendOption = computed(() => siteTrendOption({
  rows: siteDays.value, range: `${offset(report.value?.end ?? '', -29)} 至 ${report.value?.end ?? ''}`, theme: chartTheme.value,
}))
const hoursOption = computed(() => siteHoursOption({ hours: report.value?.hours ?? [], theme: chartTheme.value }))
watch([()=>props.id,retry],async ([id],_,cleanup)=>{
  const controller = new AbortController()
  cleanup(()=>controller.abort())
  report.value = undefined
  error.value = ''
  try {
    const data = await siteStatistics(id,controller.signal)
    if (!controller.signal.aborted) report.value = data
  } catch (e) { if (!controller.signal.aborted) error.value = explain(e) }
},{immediate:true})
watch([report, chartTheme], () => { trendFailed.value = false; hoursFailed.value = false })
function retryTrend() { trendFailed.value = false; trendChart.value?.retry() }
function retryHours() { hoursFailed.value = false; hoursChart.value?.retry() }
</script>
<template>
  <section aria-label="单站访问统计">
    <p v-if="error" role="alert">{{ error }} <button @click="retry++">重试</button></p>
    <template v-else-if="report">
      <p>累计 {{ report.total }} 次 · 团队累计排名 {{ report.rank ? `第 ${report.rank} 名` : '未上榜' }}</p>
      <p>最后访问 {{ report.last ? new Date(report.last).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai'}) : '暂无' }}（北京时间）</p>
      <p v-for="period in periods" :key="period.label"><b>{{ period.label }} {{ period.count }} 次</b><br>较上一等长周期{{ comparison(period.count,period.previous) }}</p>
      <p>近 30 天日均 {{ (sum(report.daily)/30).toFixed(2) }} 次（含今日）</p>
      <figure class="chart-card">
        <figcaption>近 30 天访问趋势<button v-if="trendFailed" type="button" @click="retryTrend">重试图表</button></figcaption>
        <div class="chart-box trend-box"><EChart ref="trendChart" :option="trendOption" :fallback-alert="false" @ready="trendFailed = false" @failed="trendFailed = true" /></div>
      </figure>
      <figure class="chart-card">
        <figcaption>近 30 天时段分布<button v-if="hoursFailed" type="button" @click="retryHours">重试图表</button></figcaption>
        <div class="chart-box"><EChart ref="hoursChart" :option="hoursOption" :fallback-alert="false" @ready="hoursFailed = false" @failed="hoursFailed = true" /></div>
      </figure>
      <details><summary>近 30 天访问趋势</summary>
        <table><thead><tr><th>日期</th><th>访问次数</th><th>上期对应日</th></tr></thead>
          <tbody><tr v-for="(visits,i) in report.daily" :key="i"><th>{{ offset(report.end,i-29) }}</th><td>{{ visits }}</td><td>{{ report.previous[i] }}</td></tr></tbody>
        </table>
      </details>
      <details><summary>近 30 天时段分布</summary>
        <ol><li v-for="(visits,hour) in report.hours" :key="hour">{{ hour }} 时 · {{ visits }} 次</li></ol>
      </details>
      <button @click="retry++">重新读取统计</button>
    </template>
    <p v-else role="status">正在读取访问统计…</p>
  </section>
</template>
<style scoped>
summary { cursor:pointer; padding-block:10px }
table { width:100%; text-align:left; font-variant-numeric:tabular-nums }
ol { display:grid; grid-template-columns:repeat(auto-fit,minmax(110px,1fr)); gap:8px; list-style:none; padding:0 }
.chart-card { margin-block:12px; border:1px solid var(--line); border-radius:var(--radius); background:var(--panel); padding:10px; min-width:0 }
figcaption { display:flex; align-items:center; justify-content:space-between; gap:8px; flex-wrap:wrap; font-size:14px; color:var(--muted) }
.chart-box { height:220px; min-width:0 }
.trend-box { height:240px }
</style>
