<script setup lang="ts">
import {
  isTaskPlanFrequency, isTaskPlanKind, taskPlanKinds,
  type TaskPlanFrequency, type TaskPlanInput,
} from '../api/task-plans'

const props = defineProps<{ plan: TaskPlanInput; cronAvailable: boolean; problem: string }>()
const emit = defineEmits<{ (event: 'update:plan', value: TaskPlanInput): void }>()

const frequencies: ReadonlyArray<{ value: TaskPlanFrequency; label: string }> = [
  { value: 'daily', label: '每天' }, { value: 'weekly', label: '每周' },
  { value: 'monthly', label: '每月' }, { value: 'interval', label: '固定间隔' },
  { value: 'cron', label: 'Cron 表达式' },
]
const weekdays = ['周一', '周二', '周三', '周四', '周五', '周六', '周日']

function update(patch: Partial<TaskPlanInput>): void {
  emit('update:plan', { ...props.plan, ...patch })
}
function fieldText(event: Event): string {
  const target = event.target
  return target instanceof HTMLInputElement || target instanceof HTMLSelectElement ? target.value : ''
}
function fieldNumber(event: Event): number {
  const raw = fieldText(event).trim()
  return raw === '' ? Number.NaN : Number(raw)
}
function checked(event: Event): boolean {
  return event.target instanceof HTMLInputElement && event.target.checked
}
function shown(value: number): string {
  return Number.isFinite(value) ? String(value) : ''
}
function changeKind(event: Event): void {
  const value = fieldText(event)
  if (isTaskPlanKind(value)) update({ kind: value })
}
function changeFrequency(event: Event): void {
  const value = fieldText(event)
  if (isTaskPlanFrequency(value)) update({ frequency: value })
}
</script>

<template>
  <div class="schedule-editor">
    <label class="wide">计划名称
      <input :value="plan.name" type="text" maxlength="60" autocomplete="off"
        @input="update({ name: fieldText($event) })" />
    </label>
    <label>任务类型
      <select :value="plan.kind" @change="changeKind">
        <option v-for="(label, id) in taskPlanKinds" :key="id" :value="id">{{ label }}</option>
      </select>
    </label>
    <label>运行周期
      <select :value="plan.frequency" @change="changeFrequency">
        <option v-for="freq in frequencies" :key="freq.value" :value="freq.value">
          {{ freq.label }}{{ freq.value === 'cron' && !cronAvailable ? '（调度不可用）' : '' }}
        </option>
      </select>
    </label>
    <label v-if="plan.frequency === 'weekly'">星期
      <select :value="plan.weekday" @change="update({ weekday: fieldNumber($event) })">
        <option v-for="(label, index) in weekdays" :key="label" :value="index + 1">{{ label }}</option>
      </select>
    </label>
    <label v-else-if="plan.frequency === 'monthly'">每月日期（短月份于月末执行）
      <input :value="shown(plan.month_day)" type="number" min="1" max="31" step="1" inputmode="numeric"
        @input="update({ month_day: fieldNumber($event) })" />
    </label>
    <label v-else-if="plan.frequency === 'interval'">间隔分钟数（1 至 43200）
      <input :value="shown(plan.interval_minutes)" type="number" min="1" max="43200" step="1" inputmode="numeric"
        @input="update({ interval_minutes: fieldNumber($event) })" />
    </label>
    <label v-else-if="plan.frequency === 'cron'" class="wide">Cron 表达式（分 时 日 月 星期，北京时间）
      <input :value="plan.cron_expression" type="text" maxlength="120" placeholder="0 3 * * 1-5"
        autocomplete="off" spellcheck="false" @input="update({ cron_expression: fieldText($event) })" />
    </label>
    <label v-else>执行时间（北京时间）
      <input :value="plan.time" type="time" @input="update({ time: fieldText($event) })" />
    </label>
    <label class="check">
      <input type="checkbox" :checked="plan.enabled" @change="update({ enabled: checked($event) })" />启用此计划
    </label>
    <label>漏跑补偿窗口（分钟，0 为不补偿）
      <input :value="shown(plan.catch_up_minutes)" type="number" min="0" max="60" step="1" inputmode="numeric"
        @input="update({ catch_up_minutes: fieldNumber($event) })" />
    </label>
    <p class="hint wide">服务不可用期间错过的计划，恢复后仅在补偿窗口内补跑最近一次；Cron 的可执行时刻由服务端核对。</p>
    <p v-if="problem" class="wide" role="alert">{{ problem }}</p>
  </div>
</template>

<style scoped>
.schedule-editor { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; margin-block: 8px; padding: 8px; border: 1px solid var(--line); border-radius: 6px; }
label { display: grid; gap: 4px; min-width: 0; }
label.check { display: flex; align-items: center; gap: 6px; align-self: end; padding-block: 6px; }
input, select { width: 100%; min-width: 0; color: inherit; background: var(--panel); padding: 6px; }
label.check input { width: auto; }
.wide { grid-column: 1 / -1; }
.hint { margin: 0; font-size: .9em; opacity: .85; }
@media(max-width:520px){ .schedule-editor { grid-template-columns: 1fr; } .wide { grid-column: auto; } }
</style>
