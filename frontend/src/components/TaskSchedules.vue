<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { randomId } from '../utils/random-id'
import { explain, staleEdit } from '../api/catalog'
import { taskLabels } from '../api/tasks'
import {
  normalizeTaskPlan, readTaskPlans, runTaskPlan, saveTaskPlans, taskPlanKinds, taskPlanProblem,
  toTaskPlanInput, type TaskPlanDocument, type TaskPlanDocumentInput, type TaskPlanInput,
  type TaskPlanRun, type TaskPlanView,
} from '../api/task-plans'
import { useTasks } from '../stores/tasks'
import TaskScheduleEditor from './TaskScheduleEditor.vue'

const MAX_PLANS = 20
const jobs = useTasks()
const loaded = ref<TaskPlanDocument>()
const draft = ref<TaskPlanInput[]>([])
const loading = ref(true)
const saving = ref(false)
const runningId = ref('')
const confirming = ref(false)
const overwrite = ref(false)
const conflict = ref(false)
const latestRead = ref(true)
const editingId = ref('')
const problem = ref('')
const conflictText = ref('')
const notice = ref('')
let reader: AbortController | undefined
let writer: AbortController | undefined
let attempt = { body: '', key: '' }
const runKeys = new Map<string, string>()

const dates = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai', dateStyle: 'short', timeStyle: 'short',
})
const weekdayLabels = ['周一', '周二', '周三', '周四', '周五', '周六', '周日']

const busy = computed(() => loading.value || saving.value || runningId.value !== '')
const baseline = computed<TaskPlanInput[]>(() =>
  (loaded.value?.items ?? []).map(item => normalizeTaskPlan(toTaskPlanInput(item))))
const canonical = computed<TaskPlanInput[]>(() => draft.value.map(normalizeTaskPlan))
const dirty = computed(() => JSON.stringify(canonical.value) !== JSON.stringify(baseline.value))
const serverItems = computed(() => {
  const items = new Map<string, TaskPlanView>()
  for (const item of loaded.value?.items ?? []) items.set(item.id, item)
  return items
})
const planIssues = computed(() => {
  const issues = new Map<string, string>()
  const names = new Map<string, string>()
  const cronAvailable = loaded.value?.cron_available ?? false
  for (const plan of draft.value) {
    const fieldProblem = taskPlanProblem(plan, cronAvailable)
    if (fieldProblem) issues.set(plan.id, fieldProblem)
    const key = plan.name.trim().toLocaleLowerCase()
    if (!key) continue
    const prior = names.get(key)
    if (prior === undefined) names.set(key, plan.name.trim())
    else if (!issues.has(plan.id)) issues.set(plan.id, `与计划「${prior}」重名`)
  }
  return issues
})
const valid = computed(() => draft.value.length <= MAX_PLANS && planIssues.value.size === 0)

function serverItem(id: string): TaskPlanView | undefined {
  return serverItems.value.get(id)
}
function lastRun(id: string): TaskPlanRun | null {
  return serverItem(id)?.last_run ?? null
}
function formatTime(value: string | null): string {
  return value && Number.isFinite(Date.parse(value)) ? dates.format(Date.parse(value)) : '—'
}
function nextRunText(id: string): string {
  const next = serverItem(id)?.next_run
  return next ? `下次运行：${formatTime(next)}（北京时间）` : '下次运行：—'
}
function lastRunText(id: string): string {
  const last = lastRun(id)
  return last ? `最近任务：${taskLabels[last.status]} · 成功 ${last.succeeded}/${last.total} · 失败 ${last.failed}` : ''
}
function whole(value: number): string {
  return Number.isInteger(value) ? String(value) : '—'
}
function describe(plan: TaskPlanInput): string {
  let schedule: string
  if (plan.frequency === 'cron') {
    schedule = `Cron ${plan.cron_expression.trim() || '（未填写）'}`
  } else if (plan.frequency === 'interval') {
    schedule = `每 ${whole(plan.interval_minutes)} 分钟`
  } else {
    const day = plan.frequency === 'weekly' ? `每${weekdayLabels[plan.weekday - 1] ?? '—'}`
      : plan.frequency === 'monthly' ? `每月 ${whole(plan.month_day)} 日` : '每天'
    schedule = `${day} ${plan.time}`
  }
  const extra = plan.enabled && plan.catch_up_minutes > 0
    ? ` · 漏跑补偿 ${whole(plan.catch_up_minutes)} 分钟` : ''
  return `${schedule}（北京时间）${extra}`
}

function adopt(document: TaskPlanDocument): void {
  loaded.value = document
  draft.value = document.items.map(toTaskPlanInput)
  conflict.value = false
  latestRead.value = true
  confirming.value = false
  overwrite.value = false
  conflictText.value = ''
  attempt = { body: '', key: '' }
  runKeys.clear()
  if (editingId.value && !draft.value.some(plan => plan.id === editingId.value)) editingId.value = ''
}

async function load(keepDraft = false): Promise<void> {
  reader?.abort()
  const current = new AbortController()
  reader = current
  loading.value = true
  if (!keepDraft) problem.value = ''
  try {
    const result = await readTaskPlans(current.signal)
    if (current.signal.aborted) return
    if (keepDraft) {
      loaded.value = result
      latestRead.value = true
      conflictText.value = '任务计划已被其他成员更新，当前草稿已保留。请核对最新共享版本后，选择放弃草稿或覆盖保存。'
    } else {
      adopt(result)
    }
  } catch (error) {
    if (current.signal.aborted) return
    if (keepDraft) {
      latestRead.value = false
      conflictText.value = `任务计划已被其他成员更新，当前草稿已保留；读取最新共享版本失败：${explain(error)}。`
    } else {
      problem.value = explain(error)
    }
  } finally {
    if (reader === current) loading.value = false
  }
}

async function loadLatest(): Promise<void> {
  if (loading.value) return
  latestRead.value = false
  await load(true)
}

function startConfirm(force = false): void {
  if (busy.value || !loaded.value || !valid.value) return
  if (conflict.value && !force) return
  if (!force && !dirty.value) return
  overwrite.value = force
  confirming.value = true
  problem.value = ''
  notice.value = ''
}
function cancelConfirm(): void {
  confirming.value = false
  overwrite.value = false
  problem.value = ''
}

async function save(): Promise<void> {
  if (busy.value || !loaded.value || !confirming.value || !valid.value) return
  if (conflict.value && !overwrite.value) return
  if (!overwrite.value && !dirty.value) return
  saving.value = true
  problem.value = ''
  notice.value = ''
  writer?.abort()
  const controller = new AbortController()
  writer = controller
  const body: TaskPlanDocumentInput = { version: loaded.value.version, plans: canonical.value }
  const payload = JSON.stringify(body)
  if (attempt.body !== payload) attempt = { body: payload, key: randomId() }
  try {
    const result = await saveTaskPlans(body, attempt.key, controller.signal)
    if (controller.signal.aborted) return
    adopt(result)
    notice.value = `共享任务计划已保存（版本 ${result.version}，共 ${result.items.length} 项）；已启用计划将按北京时间触发。`
  } catch (error) {
    if (controller.signal.aborted) return
    if (staleEdit(error)) {
      conflict.value = true
      latestRead.value = false
      confirming.value = false
      overwrite.value = false
      conflictText.value = '任务计划已被其他成员更新，当前草稿已保留。'
      await load(true)
    } else {
      problem.value = explain(error)
    }
  } finally {
    if (writer === controller) {
      writer = undefined
      saving.value = false
    }
  }
}

async function discard(): Promise<void> {
  if (busy.value || !loaded.value) return
  if (conflict.value) {
    if (latestRead.value) {
      adopt(loaded.value)
      notice.value = '已放弃计划草稿并采用最新共享版本。'
      return
    }
    await load()
    if (!conflict.value) notice.value = '已放弃计划草稿并采用最新共享版本。'
    return
  }
  adopt(loaded.value)
  problem.value = ''
  notice.value = '已放弃未保存修改。'
}

function updatePlan(index: number, value: TaskPlanInput): void {
  if (busy.value) return
  const current = draft.value[index]
  if (!current) return
  draft.value = draft.value.map((plan, position) => position === index ? value : plan)
  runKeys.delete(current.id)
  if (confirming.value) {
    confirming.value = false
    overwrite.value = false
  }
  problem.value = ''
  notice.value = ''
}
function toggleEdit(id: string): void {
  if (busy.value) return
  editingId.value = editingId.value === id ? '' : id
  if (confirming.value) {
    confirming.value = false
    overwrite.value = false
  }
}
function addPlan(): void {
  if (busy.value || draft.value.length >= MAX_PLANS) return
  const names = new Set(draft.value.map(plan => plan.name.trim().toLocaleLowerCase()))
  let serial = draft.value.length + 1
  while (names.has(`计划 ${serial}`.toLocaleLowerCase()) && serial < 10000) serial++
  const id = randomId().toLowerCase()
  draft.value = [...draft.value, {
    id, name: `计划 ${serial}`, kind: 'refresh', enabled: false, time: '03:00', frequency: 'daily',
    weekday: 1, month_day: 1, interval_minutes: 1440, cron_expression: '', catch_up_minutes: 0,
  }]
  editingId.value = id
  if (confirming.value) {
    confirming.value = false
    overwrite.value = false
  }
  problem.value = ''
  notice.value = ''
}
function removePlan(id: string): void {
  if (busy.value) return
  draft.value = draft.value.filter(plan => plan.id !== id)
  runKeys.delete(id)
  if (editingId.value === id) editingId.value = ''
  if (confirming.value) {
    confirming.value = false
    overwrite.value = false
  }
  problem.value = ''
  notice.value = ''
}

function canRun(id: string): boolean {
  return !busy.value && !confirming.value && !dirty.value && !conflict.value &&
    serverItems.value.has(id)
}
async function run(id: string): Promise<void> {
  if (!canRun(id)) return
  runningId.value = id
  problem.value = ''
  notice.value = ''
  writer?.abort()
  const controller = new AbortController()
  writer = controller
  const key = runKeys.get(id) ?? randomId()
  runKeys.set(id, key)
  try {
    const taskId = await runTaskPlan(id, key, controller.signal)
    if (controller.signal.aborted) return
    runKeys.delete(id)
    notice.value = '已创建任务，正在打开详情。'
    jobs.track(taskId)
  } catch (error) {
    if (!controller.signal.aborted) problem.value = explain(error)
  } finally {
    if (writer === controller) {
      writer = undefined
      runningId.value = ''
    }
  }
}
function openTask(id: string): void {
  if (busy.value || dirty.value || conflict.value || confirming.value) return
  const last = lastRun(id)
  if (last) jobs.track(last.id)
}

onMounted(() => void load())
onBeforeUnmount(() => {
  reader?.abort()
  writer?.abort()
})
</script>

<template>
  <details class="task-schedules">
    <summary>通用定时任务计划<span v-if="loaded && dirty"> · 有未保存修改</span></summary>
    <p>按北京时间自动创建共享任务，每次触发冻结当时目录目标；同一计划上一次任务未结束时不重叠触发。新增、编辑与移除在保存后对全员生效。</p>
    <p v-if="loading && !loaded">正在读取任务计划…</p>
    <div v-else-if="!loaded">
      <p role="alert">{{ problem || '无法读取共享任务计划' }} 读取成功前不能修改共享计划。</p>
      <button type="button" :disabled="loading" @click="load()">重新读取任务计划</button>
    </div>
    <template v-else>
      <p v-if="loading" role="status">正在同步最新共享任务计划…</p>
      <p v-if="problem" role="alert">{{ problem }}</p>
      <p v-if="loaded.items.length === 0 && draft.length === 0">暂无定时任务计划。</p>
      <ol v-if="draft.length" class="plan-list">
        <li v-for="(plan, index) in draft" :key="plan.id" class="plan-item">
          <div class="plan-head">
            <strong>{{ plan.name.trim() || '未命名计划' }}</strong>
            <span>{{ taskPlanKinds[plan.kind] }} · {{ plan.enabled ? '已启用' : '已停用' }}</span>
          </div>
          <p class="plan-meta">{{ describe(plan) }}</p>
          <p v-if="serverItem(plan.id)" class="plan-meta">{{ nextRunText(plan.id) }} · {{ lastRunText(plan.id) || '暂无最近任务' }}</p>
          <p v-else class="plan-meta">新计划，保存后生效。</p>
          <p v-if="planIssues.get(plan.id) && editingId !== plan.id" role="alert">{{ planIssues.get(plan.id) }}</p>
          <div class="plan-actions">
            <button type="button" :disabled="busy" :aria-expanded="editingId === plan.id" @click="toggleEdit(plan.id)">{{ editingId === plan.id ? '收起编辑' : '编辑' }}</button>
            <button v-if="serverItem(plan.id)" type="button" :disabled="!canRun(plan.id)" @click="run(plan.id)">{{ runningId === plan.id ? '正在提交…' : '立即执行' }}</button>
            <button v-if="lastRun(plan.id)" type="button" :disabled="busy || dirty || conflict || confirming" @click="openTask(plan.id)">查看最近任务</button>
            <button type="button" :disabled="busy" @click="removePlan(plan.id)">移除</button>
          </div>
          <fieldset v-if="editingId === plan.id" class="editor-fieldset" :disabled="busy">
            <TaskScheduleEditor :plan="plan" :cron-available="loaded.cron_available" :problem="planIssues.get(plan.id) || ''" @update:plan="value => updatePlan(index, value)" />
          </fieldset>
        </li>
      </ol>
      <template v-if="confirming">
        <div class="confirm" role="group" aria-label="确认保存任务计划">
          <p v-if="overwrite">当前草稿与最新共享版本不一致，保存将整体替换为当前 {{ canonical.length }} 项计划（基于最新版本 {{ loaded.version }}）；是否确认？</p>
          <p v-else-if="canonical.length === 0">保存将清空共享的全部 {{ loaded.items.length }} 项定时任务计划，是否确认？</p>
          <p v-else>保存后对全员生效，是否确认替换共享任务计划版本 {{ loaded.version }}（共 {{ canonical.length }} 项）？</p>
          <div class="row">
            <button type="button" :disabled="saving" @click="cancelConfirm">取消</button>
            <button type="button" :disabled="saving" @click="save">{{ saving ? '正在保存…' : '确认保存共享任务计划' }}</button>
          </div>
        </div>
      </template>
      <div v-else-if="conflict" class="conflict" role="group" aria-label="任务计划版本冲突">
        <p role="alert">{{ conflictText || '任务计划已被其他成员更新，当前草稿已保留。' }}</p>
        <template v-if="latestRead">
          <p>最新共享版本 {{ loaded.version }}（{{ loaded.items.length }} 项）：</p>
          <ul v-if="loaded.items.length" class="latest-list">
            <li v-for="item in loaded.items" :key="item.id">{{ item.name }} · {{ taskPlanKinds[item.kind] }} · {{ item.enabled ? '已启用' : '已停用' }}</li>
          </ul>
          <p v-else>最新共享计划为空。</p>
        </template>
        <div class="row">
          <button type="button" :disabled="busy" @click="discard">放弃计划草稿并采用最新值</button>
          <button v-if="latestRead" type="button" :disabled="busy || !valid" @click="startConfirm(true)">保留草稿并覆盖最新版本…</button>
          <button v-else type="button" :disabled="busy" @click="loadLatest">重新读取最新共享版本</button>
        </div>
      </div>
      <div v-else class="row">
        <button type="button" :disabled="busy || draft.length >= MAX_PLANS" @click="addPlan">新增计划</button>
        <button type="button" :disabled="busy || !valid || !dirty" @click="startConfirm()">保存任务计划…</button>
        <button type="button" :disabled="busy || !dirty" @click="discard">放弃未保存修改</button>
        <button type="button" :disabled="busy" @click="load()">重新读取</button>
      </div>
      <p v-if="draft.length >= MAX_PLANS && !confirming && !conflict" class="hint">最多可保存 {{ MAX_PLANS }} 项任务计划，达到上限时不能继续新增。</p>
      <p v-if="notice" role="status">{{ notice }}</p>
    </template>
  </details>
</template>

<style scoped>
.task-schedules { margin-block: 10px; }
.plan-list { padding-left: 20px; margin-block: 8px; }
.plan-item { margin-block: 10px; }
.plan-head { display: flex; flex-wrap: wrap; gap: 4px 8px; align-items: baseline; justify-content: space-between; }
.plan-meta { margin-block: 4px; font-size: .92em; }
.plan-actions, .row { display: flex; flex-wrap: wrap; gap: 8px; margin-block: 6px; }
.editor-fieldset { border: 0; margin: 0; padding: 0; min-width: 0; }
.conflict, .confirm { border: 1px solid var(--line); border-radius: 6px; padding: 8px; margin-block: 8px; }
.latest-list { margin-block: 6px; padding-left: 20px; }
.hint { font-size: .9em; opacity: .85; }
@media(max-width:520px){ .plan-head { justify-content: flex-start; } }
</style>
