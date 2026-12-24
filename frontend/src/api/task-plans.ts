import { api } from './catalog'
import { taskLabels, type TaskStatus } from './tasks'

export const taskPlanKinds = {
  refresh: '网站信息刷新',
  cover: '批量生成封面',
  integrity: '文件完整性检查',
  backup: '共享备份',
  thumbnails: '缩略图重建',
  cleanup: '定期清理任务历史',
} as const
export type TaskPlanKind = keyof typeof taskPlanKinds

export type TaskPlanFrequency = 'daily' | 'weekly' | 'monthly' | 'interval' | 'cron'

export interface TaskPlanInput {
  id: string
  name: string
  kind: TaskPlanKind
  enabled: boolean
  time: string
  frequency: TaskPlanFrequency
  weekday: number
  month_day: number
  interval_minutes: number
  cron_expression: string
  catch_up_minutes: number
}

export interface TaskPlanRun {
  id: string
  status: TaskStatus
  total: number
  succeeded: number
  failed: number
  created_at: string
  started_at: string | null
  ended_at: string | null
}

export interface TaskPlanView extends TaskPlanInput {
  next_run: string | null
  last_run: TaskPlanRun | null
}

export interface TaskPlanDocument {
  version: number
  cron_available: boolean
  items: TaskPlanView[]
}

export interface TaskPlanDocumentInput {
  version: number
  plans: TaskPlanInput[]
}

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/
const TIME = /^(?:[01]\d|2[0-3]):[0-5]\d$/
const CRON = /^[a-zA-Z0-9*/, -]{0,120}$/

const record = (value: unknown): value is Record<string, unknown> =>
  !!value && typeof value === 'object' && !Array.isArray(value)
const count = (value: unknown): value is number =>
  typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
const stamp = (value: unknown): value is string | null =>
  value === null || (typeof value === 'string' && Number.isFinite(Date.parse(value)))
export const isTaskPlanKind = (value: unknown): value is TaskPlanKind =>
  typeof value === 'string' && Object.hasOwn(taskPlanKinds, value)
export const isTaskPlanFrequency = (value: unknown): value is TaskPlanFrequency =>
  value === 'daily' || value === 'weekly' || value === 'monthly' ||
  value === 'interval' || value === 'cron'
const isStatus = (value: unknown): value is TaskStatus =>
  typeof value === 'string' && Object.hasOwn(taskLabels, value)

/** 返回首个不满足的字段说明；Cron 的实际可执行时刻由服务端继续校验。 */
export function taskPlanProblem(plan: TaskPlanInput, cronAvailable: boolean): string {
  if (!UUID.test(plan.id)) return '计划编号格式不正确'
  const name = plan.name.trim()
  if (!name) return '计划名称不能为空'
  if (name.length > 60) return '计划名称不能超过 60 个字符'
  if (!isTaskPlanKind(plan.kind)) return '请选择有效的任务类型'
  if (typeof plan.enabled !== 'boolean') return '启用状态异常'
  if (!TIME.test(plan.time)) return '执行时间须为 HH:MM'
  if (!isTaskPlanFrequency(plan.frequency)) return '请选择有效的运行周期'
  if (typeof plan.cron_expression !== 'string' || !CRON.test(plan.cron_expression)) {
    return 'Cron 表达式只能包含数字、字母及 * , / - 和空格，最多 120 个字符'
  }
  if (typeof plan.weekday !== 'number' || !Number.isInteger(plan.weekday) || plan.weekday < 1 || plan.weekday > 7) {
    return '星期须为周一至周日'
  }
  if (typeof plan.month_day !== 'number' || !Number.isInteger(plan.month_day) || plan.month_day < 1 || plan.month_day > 31) {
    return '月内日期须为 1 至 31 的整数'
  }
  if (typeof plan.interval_minutes !== 'number' || !Number.isInteger(plan.interval_minutes) ||
      plan.interval_minutes < 1 || plan.interval_minutes > 43200) {
    return '间隔分钟数须为 1 至 43200 的整数'
  }
  if (typeof plan.catch_up_minutes !== 'number' || !Number.isInteger(plan.catch_up_minutes) ||
      plan.catch_up_minutes < 0 || plan.catch_up_minutes > 60) {
    return '漏跑补偿窗口须为 0 至 60 的整数分钟'
  }
  if (plan.frequency === 'cron') {
    if (plan.cron_expression.trim().split(/\s+/).length !== 5) return 'Cron 表达式须包含五段（分 时 日 月 星期）'
    if (plan.enabled && !cronAvailable) return '当前环境 Cron 调度不可用，无法启用此计划'
  }
  return ''
}

/** 与后端保持一致的基础范围，具体 Cron 可执行时刻由服务端校验。 */
export function validTaskPlan(plan: TaskPlanInput, cronAvailable: boolean): boolean {
  return taskPlanProblem(plan, cronAvailable) === ''
}

function parseRun(value: unknown): TaskPlanRun | null {
  if (value === null) return null
  if (!record(value) || typeof value.id !== 'string' || !value.id || !isStatus(value.status) ||
      !count(value.total) || !count(value.succeeded) || !count(value.failed) ||
      value.succeeded + value.failed > value.total ||
      typeof value.created_at !== 'string' || !stamp(value.created_at) ||
      !('started_at' in value) || !stamp(value.started_at) ||
      !('ended_at' in value) || !stamp(value.ended_at)) {
    throw Error('任务计划运行记录异常')
  }
  return {
    id: value.id, status: value.status, total: value.total,
    succeeded: value.succeeded, failed: value.failed,
    created_at: value.created_at, started_at: value.started_at, ended_at: value.ended_at,
  }
}

function parsePlan(value: unknown): TaskPlanView {
  if (!record(value) || typeof value.id !== 'string' || !UUID.test(value.id) ||
      typeof value.name !== 'string' || !value.name.trim() || value.name.trim().length > 60 ||
      !isTaskPlanKind(value.kind) || typeof value.enabled !== 'boolean' ||
      typeof value.time !== 'string' || !TIME.test(value.time) || !isTaskPlanFrequency(value.frequency) ||
      typeof value.weekday !== 'number' || !Number.isInteger(value.weekday) || value.weekday < 1 || value.weekday > 7 ||
      typeof value.month_day !== 'number' || !Number.isInteger(value.month_day) || value.month_day < 1 || value.month_day > 31 ||
      typeof value.interval_minutes !== 'number' || !Number.isInteger(value.interval_minutes) ||
      value.interval_minutes < 1 || value.interval_minutes > 43200 ||
      typeof value.cron_expression !== 'string' || !CRON.test(value.cron_expression) ||
      typeof value.catch_up_minutes !== 'number' || !Number.isInteger(value.catch_up_minutes) ||
      value.catch_up_minutes < 0 || value.catch_up_minutes > 60 ||
      !('next_run' in value) || !('last_run' in value)) {
    throw Error('任务计划数据异常')
  }
  const nextRun = value.next_run
  if (nextRun !== null && (typeof nextRun !== 'string' || !Number.isFinite(Date.parse(nextRun)))) {
    throw Error('任务计划下次运行时间异常')
  }
  if ((!value.enabled && nextRun !== null) ||
      (value.enabled && value.frequency !== 'cron' && nextRun === null)) {
    throw Error('任务计划下次运行时间与启用状态不一致')
  }
  const plan: TaskPlanView = {
    id: value.id, name: value.name, kind: value.kind, enabled: value.enabled, time: value.time,
    frequency: value.frequency, weekday: value.weekday, month_day: value.month_day,
    interval_minutes: value.interval_minutes, cron_expression: value.cron_expression,
    catch_up_minutes: value.catch_up_minutes, next_run: nextRun, last_run: parseRun(value.last_run),
  }
  if (!validTaskPlan(plan, true)) {
    throw Error('任务计划字段超出允许范围')
  }
  return plan
}

/** 运行时校验整份计划文档，拒绝重复编号、重复名称或不一致的状态。 */
export function parseTaskPlans(value: unknown): TaskPlanDocument {
  if (!record(value) || !count(value.version) || typeof value.cron_available !== 'boolean' ||
      !Array.isArray(value.items) || value.items.length > 20) {
    throw Error('任务计划响应异常')
  }
  const items = value.items.map(parsePlan)
  if (new Set(items.map(plan => plan.id)).size !== items.length ||
      new Set(items.map(plan => plan.name.toLocaleLowerCase())).size !== items.length) {
    throw Error('任务计划编号或名称重复')
  }
  return { version: value.version, cron_available: value.cron_available, items }
}

export function toTaskPlanInput(plan: TaskPlanInput): TaskPlanInput {
  return {
    id: plan.id, name: plan.name, kind: plan.kind, enabled: plan.enabled, time: plan.time,
    frequency: plan.frequency, weekday: plan.weekday, month_day: plan.month_day,
    interval_minutes: plan.interval_minutes, cron_expression: plan.cron_expression,
    catch_up_minutes: plan.catch_up_minutes,
  }
}

/** 草稿比较和保存前统一去除首尾空白，与后端字段规范化保持一致。 */
export function normalizeTaskPlan(plan: TaskPlanInput): TaskPlanInput {
  const input = toTaskPlanInput(plan)
  return { ...input, name: input.name.trim(), cron_expression: input.cron_expression.trim() }
}

export async function readTaskPlans(signal: AbortSignal): Promise<TaskPlanDocument> {
  const response = await api.get<{ data: unknown }>('/task-plans', { signal })
  return parseTaskPlans(response.data.data)
}

/** 同一版本和计划内容可安全重放，操作标识由调用方保留至成功或草稿变化。 */
export async function saveTaskPlans(
  body: TaskPlanDocumentInput, key: string, signal: AbortSignal,
): Promise<TaskPlanDocument> {
  const response = await api.put<{ data: unknown }>('/task-plans', body, {
    signal, headers: { 'Idempotency-Key': key },
  })
  return parseTaskPlans(response.data.data)
}

export async function runTaskPlan(id: string, key: string, signal: AbortSignal): Promise<string> {
  const response = await api.post<{ data: unknown }>(
    `/task-plans/${encodeURIComponent(id)}/run`, undefined,
    { signal, headers: { 'Idempotency-Key': key } },
  )
  const data = response.data.data
  if (!record(data) || typeof data.task_id !== 'string' || !data.task_id) {
    throw Error('无法确认任务编号，请查看任务中心')
  }
  return data.task_id
}
