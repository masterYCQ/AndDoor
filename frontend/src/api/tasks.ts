import { api } from './catalog'

export const taskLabels = {
  queued: '等待中', running: '执行中', pausing: '等待暂停', paused: '已暂停',
  cancelling: '等待取消', cancelled: '已取消', succeeded: '已完成', partial: '部分成功', failed: '失败', interrupted:'已中断',
}
export type TaskStatus = keyof typeof taskLabels
export type TaskAction = 'pause' | 'resume' | 'cancel' | 'retry' | 'recheck'
export const originLabels = {
  manual:'手动执行', scheduled:'定时计划', protection:'恢复前保护', upload:'上传备份', retry:'失败重试', unknown:'历史未记录',
}
export type Task = {
  origin: keyof typeof originLabels
  id: string; kind: 'refresh'|'cover'|'import'|'integrity'|'backup'|'restore'|'thumbnails'|'cleanup'|'migrate'; version: number; status: TaskStatus; total: number
  succeeded: number; failed: number; created_at: string; started_at: string | null; ended_at: string | null
}
export type TaskResult = {
  position: number; site_id: string; status: 'queued'|'running'|'succeeded'|'failed'|'skipped'
  message: string; finished_at: string | null; attempts: number
}
const count = (n: unknown): n is number => typeof n === 'number' && Number.isSafeInteger(n) && n >= 0
const stamp = (s: unknown) => s === null || (typeof s === 'string' && Number.isFinite(Date.parse(s)))
const record = (v: unknown): v is Record<string, unknown> => !!v && typeof v === 'object' && !Array.isArray(v)
const isTask = (v: unknown): v is Task => record(v) && typeof v.id === 'string' && (v.kind === 'refresh' || v.kind === 'cover' || v.kind === 'import' || v.kind === 'integrity' || v.kind === 'backup' || v.kind === 'restore' || v.kind === 'thumbnails' || v.kind === 'cleanup' || v.kind === 'migrate') &&
  typeof v.origin === 'string' && Object.hasOwn(originLabels,v.origin) &&
  typeof v.status === 'string' && Object.hasOwn(taskLabels,v.status) && count(v.version) && v.version > 0 &&
  count(v.total) && v.total > 0 && v.total <= 500 && count(v.succeeded) && count(v.failed) && v.succeeded + v.failed <= v.total &&
  typeof v.created_at === 'string' && stamp(v.created_at) && stamp(v.started_at) && stamp(v.ended_at)
const isResult = (v: unknown): v is TaskResult => record(v) && count(v.position) && typeof v.site_id === 'string' &&
  typeof v.status === 'string' && ['queued','running','succeeded','failed','skipped'].includes(v.status) &&
  typeof v.message === 'string' && stamp(v.finished_at) && count(v.attempts) && v.attempts <= 4

/** 读取当前页，活动任务数不受筛选限制。 */
export async function listTasks(page: number, status: TaskStatus | '', signal: AbortSignal,
  kind?: Task['kind'] | '', dates?: { start: string; end: string; origin?: Task['origin'] | '' }) {
  const params = {page, origin:dates?.origin || undefined, status:status || undefined, kind:kind || undefined,
    start:dates?.start || undefined, end:dates?.end || undefined}
  const {data} = await api.get<{data:unknown}>('/tasks',{params,signal})
  const row = data.data
  if (!record(row) || !Array.isArray(row.items) || !row.items.every(isTask) || !count(row.active) ||
    !count(row.total) || row.page !== page || !count(row.page_size) || !row.page_size) throw Error('任务列表数据异常')
  return { items:row.items, active:row.active, total:row.total, size:row.page_size }
}

/** 清理指定北京时间日期前结束的普通目录任务，返回实际删除数。 */
export async function cleanupHistory(finishedBefore: string, signal: AbortSignal) {
  const { data } = await api.post<{ data: unknown }>('/tasks/history/cleanup',
    { finished_before: finishedBefore }, { signal })
  if (!record(data.data) || !count(data.data.deleted)) throw Error('无法确认历史清理结果')
  return data.data.deleted
}

/** 不读取外部请求正文，仅获取逐项结果和脱敏消息。 */
export async function taskDetail(id: string, signal: AbortSignal) {
  const {data} = await api.get<{data:unknown}>(`/tasks/${encodeURIComponent(id)}`,{signal})
  const row = data.data
  if (!isTask(row) || row.id!==id || !('items' in row) || !Array.isArray(row.items) ||
      row.items.length!==row.total || !row.items.every(isResult)) throw Error('任务明细数据异常')
  return { ...row, items: row.items }
}

export type TaskEvent = Pick<Task, 'version'|'status'|'succeeded'|'failed'> & { occurred_at:string }
function isEvent(value:unknown): value is TaskEvent {
  return record(value) && count(value.version) && value.version > 0 && typeof value.status === 'string' &&
    Object.hasOwn(taskLabels, value.status) && count(value.succeeded) && count(value.failed) &&
    typeof value.occurred_at === 'string' && stamp(value.occurred_at)
}

/** 读取任务状态和检查点，不接收目标、请求参数或内部异常信息。 */
export async function taskEvents(id:string, before:number | undefined, signal:AbortSignal) {
  const {data} = await api.get<{data:unknown}>(`/tasks/${encodeURIComponent(id)}/events`, {params:{before},signal})
  const page = data.data
  if (!record(page) || !Array.isArray(page.items) || page.items.length > 50 || !page.items.every(isEvent) ||
    typeof page.more !== 'boolean' || (page.more && page.items.length !== 50)) throw Error('执行日志数据异常')
  let cursor = before ?? Infinity
  for (const item of page.items) {
    if (item.version >= cursor) throw Error('执行日志版本顺序异常')
    cursor = item.version
  }
  return { items: page.items, more:page.more }
}

/** 幂等请求由界面保存原键，重试失败项会收到新的任务编号。 */
export interface ImportItem {
  url:string; name:string; description:string; category_id:string; owner:string; contact:string
}
/** 发现结果确认收录时随任务提交的完整快照，仅用于历史追溯与导出。 */
export interface DiscoverySubmission {
  rows: { url:string; name:string; description:string; type:string; category_id:string; category:string;
    status:'ready'|'exists'|'trash'; reason:string; owner:string; contact:string; selected:boolean }[]
}

export async function taskCommand(key: string, body: {scope:'full'} | {page:number} | {items:{id:string;version:number}[]; generate?:'cover'} | {items:ImportItem[]; discovery?:DiscoverySubmission} | {action:TaskAction;version:number}, id?:string, target?:'thumbnails') {
  const path = id ? `/tasks/${encodeURIComponent(id)}/commands` :
    'scope' in body ? '/tasks/backup' :
    'page' in body ? (target === 'thumbnails' ? '/tasks/thumbnails' : '/tasks/integrity') :
    'generate' in body && body.generate === 'cover' ? '/tasks/cover' :
    'items' in body && body.items.length && 'url' in body.items[0] ? '/tasks/import' : '/tasks/refresh'
  const {data} = await api.post<{data:unknown}>(path,body,{headers:{'Idempotency-Key':key}})
  if (!record(data.data) || typeof data.data.task_id !== 'string') throw Error('无法确认任务编号，请查看任务中心')
  return data.data.task_id
}
