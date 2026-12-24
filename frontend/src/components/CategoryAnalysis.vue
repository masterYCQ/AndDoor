<script setup lang="ts">
import { computed, ref, shallowRef, watch } from 'vue'
import { explain, loadTrend, type Category, type Site } from '../api/catalog'
import { categoryActivity } from '../api/category-analysis'
import { useChartAppearance } from '../composables/useChartAppearance'
import { categoryAddedOption, categoryVisitOption } from '../utils/chart-options'
import { addedAt } from '../utils/order'
import { comparison, DAY_MS, offset } from '../utils/statistics'
import EChart from './EChart.vue'

const props = defineProps<{ groups:Category[]; sites:Site[]; start:string; end:string }>()
const emit = defineEmits<{ category:[id:string] }>()
const report = shallowRef<Awaited<ReturnType<typeof categoryActivity>>>()
const error = ref('')
const retry = ref(0)
const chosen = ref<string[]>([])
const trends = shallowRef<number[][]>()
const trendError = ref('')
const trendRetry = ref(0)
const visitFailed = ref(false)
const addedFailed = ref(false)
const visitChart = ref<InstanceType<typeof EChart>>()
const addedChart = ref<InstanceType<typeof EChart>>()
const { theme: chartTheme } = useChartAppearance()
const rows = computed(()=>{
  const byId = new Map(props.sites.map(site=>[site.id,site.name]))
  const counts = new Map<string,number>()
  for (const site of props.sites) counts.set(site.category_id,(counts.get(site.category_id)??0)+1)
  return props.groups.map(group=>{
    const row = report.value?.get(group.id)
    return {...group, count:counts.get(group.id)??0, visits:row?.visits??0, previous:row?.previous??0,
      leader:row?.leader ? `${byId.get(row.leader)??'目录待同步'} · ${row.top} 次` : '—'}
  }).sort((a,b)=>b.visits-a.visits)
})
const total = computed(()=>rows.value.reduce((sum,row)=>sum+row.visits,0))
const selected = computed(()=>chosen.value.map(id=>props.groups.find(g=>g.id===id)).filter(g=>g!==undefined))
// 分类颜色跟随分类本身，而不是勾选顺序或排名；新增/访问两张图使用同一颜色槽位。
const paletteIndex = computed(() => new Map(props.groups.map((group, index) => [group.id, index % chartTheme.value.series.length])))
const added = computed(()=>{
  const first = Date.parse(`${props.start}T00:00:00+08:00`)
  const counts = new Map<string,number>()
  for (const site of props.sites) {
    const created = addedAt(site.id)
    if (!created || !chosen.value.includes(site.category_id)) continue
    const key = `${site.category_id}/${Math.floor((created.getTime()-first)/DAY_MS)}`
    counts.set(key,(counts.get(key)??0)+1)
  }
  return counts
})
const dates = computed(() => Array.from({ length: trends.value?.[0]?.length ?? 0 }, (_, index) => offset(props.start, index)))
const series = computed(() => selected.value.map(group => ({
  name: group.name, colorIndex: paletteIndex.value.get(group.id) ?? 0,
  values: trends.value?.[chosen.value.indexOf(group.id)] ?? [],
  added: dates.value.map((_, index) => added.value.get(`${group.id}/${index}`) ?? 0),
})))
const visitOption = computed(() => categoryVisitOption({ dates: dates.value, series: series.value, theme: chartTheme.value }))
const addedOption = computed(() => categoryAddedOption({ dates: dates.value, series: series.value.map(item => ({ name: item.name, colorIndex: item.colorIndex, values: item.added })), theme: chartTheme.value }))
watch(()=>props.groups, groups=>{ chosen.value = chosen.value.filter(id=>groups.some(g=>g.id===id)) })
watch([()=>props.start,()=>props.end,()=>props.sites,retry],async (_,__,cleanup)=>{
  const request = new AbortController()
  cleanup(()=>request.abort())
  report.value = undefined
  error.value = ''
  try {
    const data = await categoryActivity(props.start,props.end,request.signal)
    if (!request.signal.aborted) report.value = data
  } catch (e) { if (!request.signal.aborted) error.value = explain(e) }
},{immediate:true})
watch([selected,report,trendRetry],async (_,__,cleanup)=>{
  trends.value = undefined
  trendError.value = ''
  if (!report.value || !selected.value.length) return
  const request = new AbortController()
  cleanup(()=>request.abort())
  try {
    const data = await Promise.all(selected.value.map(group=>loadTrend({start:props.start,end:props.end,category:group.id},request.signal)))
    if (!request.signal.aborted) trends.value = data.map(row=>row.daily)
  } catch (e) { if (!request.signal.aborted) trendError.value = explain(e) }
})
watch([trends, chartTheme], () => { visitFailed.value = false; addedFailed.value = false })
function retryVisit() { visitFailed.value = false; visitChart.value?.retry() }
function retryAdded() { addedFailed.value = false; addedChart.value?.retry() }
</script>
<template>
  <section aria-label="分类分析">
    <h2>分类分析</h2>
    <p>{{ start }} 至 {{ end }} · 按当前在册网站归属统计，访问占比以所有在册网站为分母。勾选最多三个分类对比每日访问和新增。</p>
    <p v-if="error" role="alert">{{ error }} <button @click="retry++">重试分类分析</button></p>
    <p v-else-if="!report" role="status">正在汇总分类…</p>
    <template v-else>
      <div class="scroll" tabindex="0" aria-label="分类访问排行"><table>
        <thead><tr><th>对比</th><th>分类</th><th>网站数</th><th>访问</th><th>占比</th><th>较上期</th><th>热门网站</th></tr></thead>
        <tbody><tr v-for="row in rows" :key="row.id">
          <td><input type="checkbox" v-model="chosen" :value="row.id" :aria-label="`对比${row.name}`" :disabled="chosen.length>=3 && !chosen.includes(row.id)"></td>
          <th><button @click="emit('category',row.id)">{{ row.name }}</button></th><td>{{ row.count }}</td><td>{{ row.visits }}</td>
          <td>{{ total ? `${(row.visits*100/total).toFixed(1)}%` : '—' }}</td><td>{{ comparison(row.visits,row.previous) }}</td><td>{{ row.leader }}</td>
        </tr></tbody>
      </table></div>
      <p v-if="trendError" role="alert">{{ trendError }} <button @click="trendRetry++">重试分类趋势</button></p>
      <template v-else-if="trends">
        <div class="charts">
          <figure class="chart-card">
            <figcaption>每日访问次数 · 分类对比<button v-if="visitFailed" type="button" @click="retryVisit">重试图表</button></figcaption>
            <div class="chart-box"><EChart ref="visitChart" :option="visitOption" :fallback-alert="false" @ready="visitFailed = false" @failed="visitFailed = true" /></div>
          </figure>
          <figure class="chart-card">
            <figcaption>每日新增网站数 · 分类对比<button v-if="addedFailed" type="button" @click="retryAdded">重试图表</button></figcaption>
            <div class="chart-box"><EChart ref="addedChart" :option="addedOption" :fallback-alert="false" @ready="addedFailed = false" @failed="addedFailed = true" /></div>
          </figure>
        </div>
        <div class="scroll" tabindex="0" aria-label="分类逐日对比"><table>
          <caption>每日访问次数 / 新增网站数</caption>
          <thead><tr><th>日期</th><th v-for="g in selected" :key="g.id">{{ g.name }}</th></tr></thead>
          <tbody><tr v-for="(_,i) in trends[0]" :key="i"><th>{{ offset(start,i) }}</th>
            <td v-for="(g,j) in selected" :key="g.id">{{ trends[j]?.[i] }} / {{ added.get(`${g.id}/${i}`)??0 }}</td>
          </tr></tbody>
        </table></div>
      </template>
      <p v-else-if="chosen.length" role="status">正在读取分类趋势…</p>
    </template>
  </section>
</template>
<style scoped>
section { min-width:0 }
.scroll { max-width:100%; max-height:420px; overflow:auto; margin-block:12px }
table { width:100%; border-collapse:collapse; font-variant-numeric:tabular-nums }
th,td { padding:8px; border-bottom:1px solid var(--line); white-space:nowrap; text-align:left }
.charts { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,360px),1fr)); gap:var(--gap); margin-block:12px }
.chart-card { margin:0; min-width:0; border:1px solid var(--line); border-radius:var(--radius); background:var(--panel); padding:10px }
figcaption { display:flex; align-items:center; justify-content:space-between; gap:8px; flex-wrap:wrap; color:var(--muted); font-size:14px }
.chart-box { height:260px; min-width:0 }
</style>
