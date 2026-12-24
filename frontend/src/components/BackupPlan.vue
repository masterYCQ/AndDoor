<script setup lang="ts">
import { randomId } from "../utils/random-id";
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { readBackupPlan } from '../api/backup-plan'
import { taskLabels } from '../api/tasks'
import { explain, save, staleEdit } from '../api/catalog'
import { useTasks } from '../stores/tasks'

defineProps<{ editable?: boolean; runNow?: boolean }>()
const jobs = useTasks()
const runError = ref('')
const dates = new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', dateStyle: 'short', timeStyle: 'medium' })
const current = ref<Awaited<ReturnType<typeof readBackupPlan>>>()
const days = ref(30)
const catchUpMinutes = ref(0)
const enabled = ref(false)
const time = ref('')
const frequency = ref<NonNullable<typeof current.value>['frequency']>('daily')
const intervalMinutes = ref(1440)
const cronExpression = ref('')
const weekday = ref(1)
const monthDay = ref(1)
const weekdays = ['周一', '周二', '周三', '周四', '周五', '周六', '周日']
const error = ref('')
const busy = ref(false)
const conflict = ref(false)
const confirming = ref(false)
const changed = computed(() => {
  const saved = current.value
  return saved && (days.value !== saved.retention_days || time.value !== saved.time || enabled.value !== saved.enabled ||
    catchUpMinutes.value !== saved.catch_up_minutes || frequency.value !== saved.frequency || (frequency.value === 'weekly' && weekday.value !== saved.weekday) ||
    (frequency.value === 'monthly' && monthDay.value !== saved.month_day) ||
    (frequency.value === 'interval' && intervalMinutes.value !== saved.interval_minutes) ||
    (frequency.value === 'cron' && cronExpression.value !== saved.cron_expression))
})
const valid = computed(() => {
  if (!Number.isInteger(days.value) || days.value < 1 || days.value > 3650) return false
  if (!Number.isInteger(catchUpMinutes.value) || catchUpMinutes.value < 0 || catchUpMinutes.value > 60) return false
  if (frequency.value === 'cron') {
    return (!enabled.value || !!current.value?.cron_available) && cronExpression.value.trim().split(/\s+/).length === 5
  }
  if (frequency.value === 'interval') {
    return Number.isInteger(intervalMinutes.value) && intervalMinutes.value >= 1 && intervalMinutes.value <= 43200
  }
  return !!time.value && (frequency.value !== 'monthly' ||
    (Number.isInteger(monthDay.value) && monthDay.value >= 1 && monthDay.value <= 31))
})
const description = computed(() => {
  const saved = current.value
  if (!saved?.enabled) return '已停用'
  if (saved.frequency === 'cron') {
    if (!saved.cron_available) return 'Cron 调度组件不可用'
    return saved.next ? `${saved.cron_expression} · 下次 ${saved.next}（北京时间）` : 'Cron 计划没有可执行时刻'
  }
  if (saved.frequency === 'interval') return `每 ${saved.interval_minutes} 分钟 · 下次 ${saved.next}（北京时间）`
  const day = saved.frequency === 'weekly' ? `每周${weekdays[saved.weekday - 1].slice(1)}` :
    saved.frequency === 'monthly' ? `每月 ${saved.month_day} 日` : '每天'
  return `${day} ${saved.time} · 下次 ${saved.next}（北京时间）`
})
let attempt = {body:'',key:''}
let request:AbortController | undefined
async function load(keepDraft=false) {
  request?.abort()
  const controller = request = new AbortController()
  busy.value = true
  try {
    const data = await readBackupPlan(controller.signal)
    if (controller.signal.aborted) return
    current.value = data
    if (!keepDraft) {
      days.value = data.retention_days
      catchUpMinutes.value = data.catch_up_minutes
      time.value = data.time
      enabled.value = data.enabled
      frequency.value = data.frequency
      weekday.value = data.weekday
      monthDay.value = data.month_day
      intervalMinutes.value = data.interval_minutes
      cronExpression.value = data.cron_expression
      conflict.value = false
      error.value = ''
    }
  } catch (e) { if (!controller.signal.aborted) error.value = explain(e) }
  finally { if (controller === request) busy.value = false }
}
async function submit() {
  if (!current.value || !changed.value || !valid.value || busy.value || conflict.value) return
  if (!confirming.value) { confirming.value = true; return }
  busy.value = true
  error.value = ''
  const plan = {
    retention_days: days.value, version: current.value.version, enabled: enabled.value,
    catch_up_minutes: catchUpMinutes.value,
    time: frequency.value === 'interval' || frequency.value === 'cron' ? current.value.time : time.value,
    frequency: frequency.value,
    weekday: frequency.value === 'weekly' ? weekday.value : current.value.weekday,
    month_day: frequency.value === 'monthly' ? monthDay.value : current.value.month_day,
    interval_minutes: frequency.value === 'interval' ? intervalMinutes.value : current.value.interval_minutes,
    cron_expression: frequency.value === 'cron' ? cronExpression.value.trim() : current.value.cron_expression,
  }
  try {
    const body = JSON.stringify(plan)
    if (attempt.body !== body) attempt = {body,key:randomId()}
    await save('put','/backup-plan',plan,attempt.key)
    await load()
  } catch (e) {
    error.value = explain(e)
    if (staleEdit(e)) { conflict.value = true; await load(true) }
  } finally { busy.value = confirming.value = false }
}
async function runBackup() {
  runError.value = ''
  try { await jobs.startBackup() }
  catch (cause) { runError.value = explain(cause) }
}
onMounted(() => void load())
onBeforeUnmount(() => request?.abort())
</script>
<template>
  <section aria-label="自动备份计划">
    <h3>自动备份</h3>
    <p v-if="current">{{ description }}</p>
    <p v-if="current?.lastRun">最近一次自动备份 · {{ taskLabels[current.lastRun.status] }} · {{ dates.format(Date.parse(current.lastRun.ended_at)) }}</p>
    <p v-else-if="current">暂无已结束的自动备份。</p>
    <p v-if="error" role="alert">{{ error }}</p>
    <button v-if="runNow || editable" type="button" :disabled="jobs.backupSubmitting" @click="runBackup">立即创建备份</button>
    <p v-if="runError" role="alert">{{ runError }}</p>
    <button v-if="error || !editable" type="button" :disabled="busy" @click="load(!!current && !!changed)">重新核对计划</button>
    <template v-if="editable && current">
      <label><input type="checkbox" v-model="enabled" :disabled="busy" @change="confirming=false">启用自动备份</label>
      <label>运行周期
        <select v-model="frequency" :disabled="busy || !enabled" @change="confirming=false">
          <option value="daily">每天</option><option value="weekly">每周</option><option value="monthly">每月</option>
          <option value="interval">固定间隔</option>
          <option value="cron" :disabled="!current.cron_available">Cron{{ current.cron_available ? '' : '（组件不可用）' }}</option>
        </select>
      </label>
      <label v-if="frequency === 'weekly'">星期
        <select v-model.number="weekday" :disabled="busy || !enabled" @change="confirming=false">
          <option v-for="(label, index) in weekdays" :key="label" :value="index + 1">{{ label }}</option>
        </select>
      </label>
      <label v-if="frequency === 'monthly'">每月日期（短月份于月末执行）
        <input v-model.number="monthDay" type="number" min="1" max="31" :disabled="busy || !enabled" @input="confirming=false">
      </label>
      <label v-if="frequency === 'interval'">间隔分钟数
        <input v-model.number="intervalMinutes" type="number" min="1" max="43200" :disabled="busy || !enabled" @input="confirming=false">
      </label>
      <label v-else-if="frequency === 'cron'">Cron（分 时 日 月 星期，北京时间）
        <input v-model.trim="cronExpression" maxlength="120" placeholder="0 3 * * 1-5" :disabled="busy || !enabled || !current.cron_available" @input="confirming=false">
      </label>
      <label v-else>北京时间<input type="time" v-model="time" :disabled="busy || !enabled" @input="confirming=false"></label>
      <label>备份保留天数（未锁定备份到期自动清理）<input v-model.number="days" type="number" min="1" max="3650" :disabled="busy" @input="confirming=false"></label>
      <label>漏跑补偿窗口（分钟）
        <input v-model.number="catchUpMinutes" type="number" min="0" max="60" :disabled="busy || !enabled" @input="confirming=false">
      </label>
      <p>设为 0 时跳过漏跑。设为 1～60 时，最多补跑窗口内最近一次。保存后对全员生效。超过保留天数且未锁定的成功备份将被自动清理，锁定备份不受影响。</p>
      <button v-if="conflict" type="button" :disabled="busy" @click="load()">放弃计划草稿并采用最新值</button>
      <button v-else type="button" :disabled="!changed || !valid || busy" @click="submit">{{ confirming ? '确认变更全员备份计划' : '保存备份计划' }}</button>
    </template>
  </section>
</template>
