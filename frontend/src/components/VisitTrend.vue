<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useChartAppearance } from '../composables/useChartAppearance'
import { trendImage } from '../utils/trend-export'
import { trendChartOption } from '../utils/chart-options'
import EChart from './EChart.vue'

type Point = {day:string; visits:number; previous:number}
const props = defineProps<{rows:Point[]; start:string; end:string; interval:'hour'|'day'|'week'|'month'; category:string; website:string}>()
const chart = ref<SVGSVGElement>()
const cursor = ref<number>()
const error = ref('')
const saving = ref(false)
const chartReady = ref(false)
const chartFailed = ref(false)
const trendChart = ref<InstanceType<typeof EChart>>()
const { theme: chartTheme } = useChartAppearance()
const unit = {hour:'小时', day:'天', week:'周', month:'月'}
const dark = { surface:'#22241f', ink:'#f3f2ea', axis:'#b9bcb1', line:'#404239', current:'#338ced', previous:'#e76624' }
const light = { surface:'#fffef9', ink:'#20221f', axis:'#606259', line:'#d6d6cc', current:'#257de0', previous:'#e76624' }
const night = ref(document.documentElement.dataset.theme === 'dark')
const colors = computed(()=>night.value ? dark : light)
const observer = new MutationObserver(()=>{ night.value = document.documentElement.dataset.theme === 'dark' })
observer.observe(document.documentElement,{attributes:true,attributeFilter:['data-theme']})
const left = 106, right = 748, top = 98, bottom = 306
const last = computed(()=>props.rows.length-1)
const high = computed(()=>{
  const peak = props.rows.reduce((max,p)=>Math.max(max,p.visits,p.previous),1)
  const step = 10 ** Math.floor(Math.log10(peak))
  return Math.ceil(peak/step)*step
})
const ticks = computed(()=>{
  const count = Math.min(high.value,4)
  return Array.from({length:count+1},(_,i)=>Math.round(high.value*i/count))
})
const x = (i:number) => last.value ? left + (right-left)*i/last.value : (left+right)/2
const y = (value:number) => bottom - value/high.value*(bottom-top)
const series = computed(()=>{
  const end = props.rows[last.value]
  if (!end) return []
  const currentY = y(end.visits), previousY = y(end.previous)
  const close = Math.abs(currentY-previousY)<24
  const midpoint = Math.max(top+12,Math.min(bottom-12,(currentY+previousY)/2))
  return (['visits','previous'] as const).map((key,i)=>({
    key, name:i ? '上期' : '本期', color:i ? colors.value.previous : colors.value.current,
    dash:i ? '7 5' : undefined, total:props.rows.reduce((sum,row)=>sum+row[key],0),
    labelY:close ? midpoint + ((currentY <= previousY) === (i === 0) ? -12 : 12) : y(end[key]),
    end:end[key], path:props.rows.map((row,j)=>`${j?'L':'M'}${x(j).toFixed(2)} ${y(row[key]).toFixed(2)}`).join(''),
  }))
})
const selected = computed(()=>cursor.value == null ? undefined : props.rows[cursor.value])
// ECharts 趋势对比图与原生 SVG 共用同一数据；SVG 作为无障碍描述与导出源，ECharts 负责可见绘制。
const option = computed(() => trendChartOption({
  rows: props.rows, unit: unit[props.interval],
  range: `${props.start} 至 ${props.end}`, category: props.category, website: props.website, theme: chartTheme.value,
}))
function point(event:PointerEvent) {
  const rect = chart.value?.getBoundingClientRect()
  if (!rect?.width) return
  const coordinate = (event.clientX-rect.left)*900/rect.width
  cursor.value = Math.max(0, Math.min(last.value,Math.round((coordinate-left)*last.value/(right-left))))
}
let generation = 0
watch(()=>props.rows,()=>{ generation++; cursor.value=undefined; error.value=''; saving.value=false })
function onChartFailed() { chartReady.value = false; chartFailed.value = true }
function retryChart() { chartFailed.value = false; trendChart.value?.retry() }
onBeforeUnmount(()=>{ generation++; observer.disconnect() })
async function download(format:'svg'|'png') {
  if (!chart.value || saving.value) return
  const current = generation
  saving.value = true
  error.value = ''
  try {
    const blob = await trendImage(chart.value,format)
    if (generation !== current) return
    const link = document.createElement('a')
    link.download = `trend-${props.start}-${props.end}-${props.interval}.${format}`
    link.href = URL.createObjectURL(blob)
    link.click()
    window.setTimeout(()=>URL.revokeObjectURL(link.href),1000)
  } catch {
    if (generation===current) error.value='图表导出失败，请重试或选择其他格式。'
  } finally { if (generation===current) saving.value=false }
}
</script>

<template>
  <figure v-if="rows.length">
    <div class="plot" :class="{ 'has-chart': chartReady }" tabindex="0" aria-label="趋势图，可横向滚动，逐项数值见下方表格"
      @pointermove="point" @pointerdown="point" @pointerleave="cursor=undefined">
      <div class="stage">
        <svg ref="chart" role="img" aria-label="本期与上期访问次数对比" viewBox="0 0 900 360" :fill="colors.ink" font-size="15" font-family="system-ui,sans-serif">
          <rect width="900" height="360" :fill="colors.surface" />
          <text x="24" y="32" font-weight="bold" font-size="19">访问次数 · 按{{ unit[interval] }}汇总</text>
          <text x="24" y="63" :fill="colors.axis">{{ start }} 至 {{ end }} · 北京时间 · {{ category ? '指定分类' : '全部分类' }} · {{ website ? '指定网站' : '全部网站' }}</text>
          <desc>分类编号 {{ category || '全部' }}，网站编号 {{ website || '全部' }}，对比上一等长周期。</desc>
          <g v-for="value in ticks" :key="value">
            <line :x1="left" :x2="right" :y1="y(value)" :y2="y(value)" :stroke="colors.line" />
            <text :x="left-12" :y="y(value)+5" text-anchor="end" :fill="colors.axis">{{ value }}</text>
          </g>
          <g v-for="(item,i) in series" :key="item.key">
            <line :x1="460+i*210" :x2="492+i*210" y1="27" y2="27" :stroke="item.color" stroke-width="3" :stroke-dasharray="item.dash" />
            <text :x="500+i*210" y="32">{{ item.name }}合计 {{ item.total }}</text>
            <path :d="item.path" fill="none" :stroke="item.color" stroke-width="2" :stroke-dasharray="item.dash" stroke-linejoin="round" />
            <circle :cx="x(last)" :cy="y(item.end)" :r="i?5:7" :fill="item.color" :stroke="colors.surface" stroke-width="2" />
            <path :d="`M${x(last)+7} ${y(item.end)} L${right+16} ${item.labelY}`" :stroke="item.color" :stroke-dasharray="item.dash" fill="none" />
            <text :x="right+21" :y="item.labelY+5">{{ item.name }} {{ item.end }}</text>
          </g>
          <text :x="left" y="338" :fill="colors.axis">{{ rows[0].day }}</text>
          <text v-if="last" :x="right" y="338" text-anchor="end" :fill="colors.axis">{{ rows[last].day }}</text>
          <g v-if="selected && cursor!=null" data-pointer="true" pointer-events="none">
            <line :x1="x(cursor)" :x2="x(cursor)" :y1="top" :y2="bottom" :stroke="colors.axis" stroke-dasharray="3 3" />
            <circle v-for="item in series" :key="item.key" :cx="x(cursor)" :cy="y(selected[item.key])" r="5" :stroke="colors.surface" stroke-width="2" :fill="item.color" />
            <g :transform="`translate(${x(cursor)>450?x(cursor)-294:x(cursor)+12},100)`">
              <rect width="280" height="72" rx="8" :fill="colors.surface" :stroke="colors.axis" />
              <text x="12" y="27">{{ selected.day }}</text><text x="12" y="54">本期 {{ selected.visits }} · 上期 {{ selected.previous }}</text>
            </g>
          </g>
        </svg>
        <div class="trend-chart">
          <EChart ref="trendChart" :option="option" :fallback-alert="false" @ready="chartReady = true; chartFailed = false" @failed="onChartFailed" />
        </div>
      </div>
    </div>
    <p v-if="chartFailed" role="status">交互图表暂不可用，已显示静态趋势图。<button type="button" @click="retryChart">重试图表</button></p>
    <figcaption>实线为本期，虚线为上一等长周期。<button :disabled="saving" @click="download('png')">导出 PNG</button><button :disabled="saving" @click="download('svg')">导出 SVG</button></figcaption>
    <p v-if="error" role="alert">{{ error }}</p>
  </figure>
</template>

<style scoped>
figure { margin:var(--gap) 0; min-width:0; max-width:100% }
.plot { overflow:auto; border:1px solid var(--line); border-radius:var(--radius); background:var(--panel) }
.stage { position:relative; width:100%; min-width:680px; max-width:1100px; aspect-ratio:900/360; margin:auto }
svg { display:block; position:absolute; inset:0; width:100%; height:100% }
.plot.has-chart svg { opacity:0 }
.trend-chart { position:absolute; inset:0 }
figcaption { display:flex; align-items:center; flex-wrap:wrap; gap:8px; color:var(--muted) }
</style>
