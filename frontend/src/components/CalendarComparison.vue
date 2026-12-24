<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { explain, loadTrend } from '../api/catalog'
import { calendarPeriods, type CalendarPeriod } from '../utils/comparison-periods'
import { comparison } from '../utils/statistics'

const props = defineProps<{ today: string; category: string; website: string }>()
const open = ref(false)
const period = ref<CalendarPeriod>('day')
const periods = computed(() => calendarPeriods(props.today, period.value))
const retry = ref(0)
const error = ref('')
const totals = ref<{ current: number; previous: number; yearly: number | null }>()

/** 仅展开时查询，三个周期保持相同分类和网站，任一过期响应都不能混入下一组。 */
watch([open, periods, () => props.category, () => props.website, retry], async (_, __, cleanup) => {
  totals.value = undefined
  error.value = ''
  if (!open.value) return
  const controller = new AbortController()
  cleanup(() => controller.abort())
  const { current, previous, yearly } = periods.value
  const total = async (range: { start: string; end: string }) => {
    const result = await loadTrend({ ...range, category: props.category || undefined,
      website: props.website || undefined }, controller.signal)
    return result.daily.reduce((sum, count) => sum + count, 0)
  }
  try {
    const [now, before, year] = await Promise.all([total(current), total(previous), yearly ? total(yearly) : null])
    if (!controller.signal.aborted) totals.value = { current: now, previous: before, yearly: year }
  } catch (cause) {
    if (!controller.signal.aborted) error.value = explain(cause)
    controller.abort()
  }
})
</script>

<template>
  <details @toggle="open = ($event.currentTarget as HTMLDetailsElement).open">
    <summary>今日、本周与本月的同比和环比</summary>
    <p>沿用当前分类和网站，按北京时间截至今天的累计值比较。今天的数据仍在增加。</p>
    <label>对比周期 <select v-model="period">
      <option value="day">今日</option><option value="week">本周</option><option value="month">本月</option>
    </select></label>
    <p v-if="period === 'week'">周一开始，比较上周和去年同一 ISO 周的对应星期。</p>
    <p v-else>基期没有对应日期时，取该月最后一天。</p>
    <p v-if="error" role="alert">{{ error }} <button @click="retry++">重试周期对比</button></p>
    <template v-else-if="totals">
      <p>本期 {{ periods.current.start }} 至 {{ periods.current.end }} · {{ totals.current }} 次</p>
      <p>环比 {{ periods.previous.start }} 至 {{ periods.previous.end }} · {{ totals.previous }} 次，{{ comparison(totals.current, totals.previous) }}</p>
      <p v-if="periods.yearly && totals.yearly !== null">同比 {{ periods.yearly.start }} 至 {{ periods.yearly.end }} · {{ totals.yearly }} 次，{{ comparison(totals.current, totals.yearly) }}</p>
      <p v-else>去年没有对应的第 53 周，无法进行同比。</p>
    </template>
    <p v-else-if="open" role="status">正在计算同比和环比…</p>
  </details>
</template>

<style scoped>
details { border: 1px solid var(--line); border-radius: var(--radius); padding: 14px; }
summary { cursor: pointer; }
select { background: var(--panel); color: inherit; padding: 8px; border: 1px solid var(--line); border-radius: 8px; }
</style>
