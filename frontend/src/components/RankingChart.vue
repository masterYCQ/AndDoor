<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useChartAppearance } from '../composables/useChartAppearance'
import { rankingChartOption } from '../utils/chart-options'
import EChart from './EChart.vue'

/** 横向条形排行图：名称与访问次数一一对应，仅作视觉增强，原始列表与表格由调用方保留。 */
const props = defineProps<{ names: string[]; visits: number[]; label?: string }>()
const { theme: chartTheme } = useChartAppearance()
const failed = ref(false)
const chart = ref<InstanceType<typeof EChart>>()
const option = computed(() => rankingChartOption({ names: props.names, visits: props.visits, theme: chartTheme.value }))
const height = computed(() => `${Math.max(140, props.names.length * 30 + 24)}px`)
watch([() => props.names, () => props.visits], () => { failed.value = false })
function retry() { failed.value = false; chart.value?.retry() }
</script>

<template>
  <div class="ranking-chart" :style="{ height }">
    <EChart ref="chart" :option="option" :fallback-alert="false" @ready="failed = false" @failed="failed = true" />
    <p v-if="failed" class="ranking-fallback" role="status">{{ label || '排行图' }}暂不可用，可查看文本列表。<button type="button" @click="retry">重试图表</button></p>
  </div>
</template>

<style scoped>
.ranking-chart { position: relative; width: 100%; min-width: 0; }
.ranking-fallback { position: absolute; inset: 0; display: grid; place-content: center; justify-items: center; gap: 8px; color: var(--muted); font-size: 14px; text-align: center; }
</style>
