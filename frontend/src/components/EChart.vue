<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { readChartPoint, type ChartOption, type ChartPoint } from '../utils/chart-theme'
import { loadChartRuntime, onChartRuntimeReady, type ChartRuntime, type EChartsType } from '../utils/echarts-loader'

/**
 * 按需加载 ECharts 的图表容器：首次挂载时才下载图表运行时，组件卸载或页面隐藏、离屏时暂停动效并释放实例。
 * 图表只作视觉增强，调用方保留对应的可访问表格或原生图形作为数据来源和静态回退。
 */
const props = defineProps<{ option: ChartOption; fallbackAlert?: boolean }>()
const emit = defineEmits<{
  ready: []
  failed: [error: unknown]
  hover: [point: ChartPoint | null]
  click: [point: ChartPoint]
}>()

const host = ref<HTMLDivElement>()
const state = ref<'loading' | 'ready' | 'paused' | 'failed'>('loading')
const motion = computed(() => (props.option.animation === false ? 'off' : 'on'))
let chart: EChartsType | undefined
let resizeObserver: ResizeObserver | undefined
let intersectionObserver: IntersectionObserver | undefined
let unsubscribe: (() => void) | undefined
let generation = 0
let onScreen = true
let suspended = false

function suspendChart() {
  if (suspended || !chart) return
  suspended = true
  const animation = chart.getZr().animation
  animation.pause()
  animation.stop()
}

function resumeChart() {
  if (!suspended || !chart) return
  suspended = false
  chart.getZr().animation.resume()
  chart.getZr().wakeUp()
}

/** 页面隐藏或图表离屏时停止动画与帧循环，回到前台且可见后继续。 */
function syncActivity() {
  if (!chart) return
  if (document.hidden || !onScreen) {
    suspendChart()
    state.value = 'paused'
  } else {
    resumeChart()
    state.value = 'ready'
  }
}

function release() {
  resizeObserver?.disconnect()
  resizeObserver = undefined
  intersectionObserver?.disconnect()
  intersectionObserver = undefined
  document.removeEventListener('visibilitychange', syncActivity)
  unsubscribe?.()
  unsubscribe = undefined
  const current = chart
  chart = undefined
  suspended = false
  if (current && !current.isDisposed()) current.dispose()
}

/** 创建图表实例；动态导入失败后再次调用会重新尝试加载。 */
async function start() {
  const current = ++generation
  release()
  state.value = 'loading'
  let runtime: ChartRuntime
  try {
    runtime = await loadChartRuntime()
  } catch (error) {
    if (current !== generation) return
    state.value = 'failed'
    // 同一轮加载中其他图表重试成功后，自动恢复当前图表。
    unsubscribe = onChartRuntimeReady(() => {
      if (current === generation && state.value === 'failed') void start()
    })
    emit('failed', error)
    return
  }
  const element = host.value
  if (current !== generation || !element) return
  try {
    const instance = runtime.createChart(element)
    if (current !== generation) {
      instance.dispose()
      return
    }
    chart = instance
    instance.on('mouseover', params => emit('hover', readChartPoint(params)))
    instance.on('globalout', () => emit('hover', null))
    instance.on('click', params => {
      const point = readChartPoint(params)
      if (point) emit('click', point)
    })
    instance.setOption(props.option, { notMerge: true })
    resizeObserver = new ResizeObserver(() => {
      if (chart && !chart.isDisposed()) chart.resize()
    })
    resizeObserver.observe(element)
    intersectionObserver = new IntersectionObserver(entries => {
      const entry = entries[entries.length - 1]
      onScreen = entry?.isIntersecting ?? true
      syncActivity()
    })
    intersectionObserver.observe(element)
    document.addEventListener('visibilitychange', syncActivity)
    state.value = 'ready'
    syncActivity()
    emit('ready')
  } catch (error) {
    release()
    state.value = 'failed'
    emit('failed', error)
  }
}

watch(
  () => props.option,
  option => {
    if (!chart || chart.isDisposed()) return
    try {
      chart.setOption(option, { notMerge: true })
      // 隐藏期间更新配置可能重新唤醒帧循环，更新后再次停住直到恢复可见。
      if (suspended) chart.getZr().animation.stop()
    } catch (error) {
      emit('failed', error)
    }
  },
)

onMounted(() => {
  void start()
})
onBeforeUnmount(() => {
  generation++
  release()
})
defineExpose({ retry: start })
</script>

<template>
  <div class="echart-wrap" :data-state="state" :data-motion="motion">
    <div ref="host" class="echart-host" aria-hidden="true" />
    <p v-if="state === 'failed' && fallbackAlert !== false" class="echart-error" role="alert">
      交互图表加载失败，可查看表格数据。<button type="button" @click="start">重试图表</button>
    </p>
  </div>
</template>

<style scoped>
.echart-wrap { position: relative; width: 100%; height: 100%; min-width: 0; }
.echart-host { position: relative; width: 100%; height: 100%; min-width: 0; }
.echart-error { position: absolute; inset: 0; display: grid; place-content: center; justify-items: center; gap: 8px; color: var(--muted); font-size: 14px; text-align: center; background: var(--panel); }
</style>
