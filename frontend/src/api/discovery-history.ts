import { api } from './catalog'
import { taskLabels } from './tasks'

/** 发现结果行在提交时的收录状态，与目录预览的三态保持一致。 */
export const historyStatusLabels = { ready: '未收录', exists: '已收录', trash: '回收站中' } as const
export type HistoryRowStatus = keyof typeof historyStatusLabels
export const resultLabels = { queued: '等待中', running: '执行中', succeeded: '成功', failed: '失败', skipped: '已跳过' } as const
export type ResultStatus = keyof typeof resultLabels

export interface HistoryResult { status: ResultStatus; message: string; finished_at: string | null }
export interface HistoryRow {
  url: string; name: string; description: string; type: string; category_id: string; category: string
  status: HistoryRowStatus; reason: string; owner: string; contact: string; selected: boolean
  result: HistoryResult | null
}
export interface HistoryBatch {
  id: string; created_at: string; task_id: string; parent_id: string | null
  status: keyof typeof taskLabels; total: number; submitted: number; succeeded: number; failed: number
}
export interface HistoryDetail extends HistoryBatch { rows: HistoryRow[] }
export interface HistoryPage { items: HistoryBatch[]; total: number; page: number; page_size: number }
export interface RetryItem {
  url: string; name: string; description: string; category_id: string; owner: string; contact: string
  type: string; reason: string; category: string
}

const PAGE_SIZE = 20
const record = (v: unknown): v is Record<string, unknown> => !!v && typeof v === 'object' && !Array.isArray(v)
const count = (v: unknown): v is number => typeof v === 'number' && Number.isSafeInteger(v) && v >= 0
const uuid = (v: unknown): v is string => typeof v === 'string' &&
  /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/.test(v)
const stamp = (v: unknown): v is string => typeof v === 'string' && Number.isFinite(Date.parse(v))
const text = (v: unknown, max: number): v is string => typeof v === 'string' && v.length <= max

function batch(value: unknown): value is HistoryBatch {
  return record(value) && uuid(value.id) && stamp(value.created_at) && uuid(value.task_id) &&
    (value.parent_id === null || uuid(value.parent_id)) && typeof value.status === 'string' &&
    Object.hasOwn(taskLabels, value.status) && count(value.total) && value.total >= 1 && value.total <= 100 &&
    count(value.submitted) && value.submitted <= value.total && count(value.succeeded) && count(value.failed) &&
    value.succeeded + value.failed <= value.submitted
}
function result(value: unknown): value is HistoryResult {
  return record(value) && typeof value.status === 'string' && Object.hasOwn(resultLabels, value.status) &&
    text(value.message, 240) && (value.finished_at === null || stamp(value.finished_at))
}
function row(value: unknown): value is HistoryRow {
  return record(value) && text(value.url, 4096) && text(value.name, 160) && text(value.description, 2000) &&
    text(value.type, 60) && (value.category_id === '' || uuid(value.category_id)) && text(value.category, 60) &&
    typeof value.status === 'string' && Object.hasOwn(historyStatusLabels, value.status) &&
    text(value.reason, 240) && text(value.owner, 100) && text(value.contact, 200) &&
    typeof value.selected === 'boolean' && (value.result === null || result(value.result))
}
function detail(value: unknown, id: string): value is HistoryDetail {
  if (!batch(value) || value.id !== id || !('rows' in value) || !Array.isArray(value.rows) ||
      value.rows.length !== value.total || !value.rows.every(row)) return false
  const selected = value.rows.filter(item => item.selected)
  if (selected.length !== value.submitted) return false
  const succeeded = selected.filter(item => item.result?.status === 'succeeded').length
  const failed = selected.filter(item => item.result?.status === 'failed').length
  return succeeded === value.succeeded && failed === value.failed
}

/** 分页读取发现历史批次摘要，不包含快照正文与联系方式。 */
export async function listHistory(page: number, signal: AbortSignal) {
  const { data } = await api.get<{ data: unknown }>('/discovery-history', { params: { page, page_size: PAGE_SIZE }, signal })
  const value = data.data
  if (!record(value) || !Array.isArray(value.items) || value.items.length > PAGE_SIZE || !value.items.every(batch) ||
      !count(value.total) || value.page !== page || value.page_size !== PAGE_SIZE) throw Error('发现历史数据异常')
  return { items: value.items, total: value.total, page, page_size: PAGE_SIZE } satisfies HistoryPage
}

/** 读取单个批次完整快照与逐条处理结果。 */
export async function historyDetail(id: string, signal: AbortSignal) {
  const { data } = await api.get<{ data: unknown }>(`/discovery-history/${encodeURIComponent(id)}`, { signal })
  if (!detail(data.data, id)) throw Error('发现历史详情数据异常')
  return data.data
}

/** 仅重试原批次中失败的条目，响应丢失时由调用方沿用同一幂等键和修正内容。 */
export async function retryHistory(id: string, key: string, items: RetryItem[]) {
  const { data } = await api.post<{ data: unknown }>(`/discovery-history/${encodeURIComponent(id)}/retry`, { items },
    { headers: { 'Idempotency-Key': key } })
  if (!record(data.data) || typeof data.data.task_id !== 'string') throw Error('无法确认重试任务编号，请查看任务中心')
  return data.data.task_id
}
