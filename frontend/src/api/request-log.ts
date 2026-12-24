import { api } from './catalog'

export const modules = {catalog:'目录',tasks:'任务',files:'文件与缓存',backups:'备份',statistics:'统计',other:'其他'}
export const levels = { info:'信息', warning:'警告', error:'错误' }
export const queryKinds = { select: '查询', insert: '插入', update: '更新', delete: '删除', other: '其他' }
export interface Filters {
  start: string; end: string; module: string; level: string; keyword: string; minimum_ms: number; slow_only: boolean
}
interface Endpoint {method:string;route:string;status:number}
interface QueryTiming { count: number; max_ms: number }
interface Entry extends Endpoint {
  sequence:number; time:string; request_id:string; duration_ms:number; level:keyof typeof levels; module:keyof typeof modules
  code: string
  slow_queries: Partial<Record<keyof typeof queryKinds, QueryTiming>>
}
interface SlowEndpoint { method: string; route: string; count: number; max_ms: number; avg_ms: number }
interface Page {
  items: Entry[]; more: boolean; total: number; capacity: number; slow_query_ms: number; slow_request_ms: number
  slow_endpoints: SlowEndpoint[]
  errors: (Endpoint & { code: string; count: number })[]
}
const record = (v:unknown):v is Record<string,unknown> => !!v && typeof v === 'object'
const count = (v:unknown):v is number => typeof v === 'number' && Number.isSafeInteger(v) && v>=0
const code = (v: unknown): v is string => typeof v === 'string' && /^[A-Z][A-Z0-9_]{0,63}$/.test(v)
function endpoint(v:unknown):v is Endpoint {
  return record(v) && typeof v.method === 'string' && /^(GET|PUT|POST|DELETE|HEAD|PATCH|OPTIONS|OTHER)$/.test(v.method) &&
    typeof v.route === 'string' && /^\/api\/v1\/[\w/{}-]+$/.test(v.route) && count(v.status) && v.status>=100 && v.status<600
}
function queryTimings(v: unknown): v is Entry['slow_queries'] {
  return record(v) && !Array.isArray(v) && Object.entries(v).every(([kind, timing]) =>
    Object.hasOwn(queryKinds, kind) && record(timing) && count(timing.count) && timing.count > 0 && count(timing.max_ms))
}
function entry(v:unknown):v is Entry {
  return record(v) && count(v.sequence) && count(v.duration_ms) && typeof v.time === 'string' && Number.isFinite(Date.parse(v.time)) &&
    typeof v.request_id === 'string' && /^[a-f0-9-]{36}$/.test(v.request_id) && typeof v.level === 'string' && Object.hasOwn(levels,v.level) &&
    typeof v.module === 'string' && Object.hasOwn(modules,v.module) && endpoint(v) && (v.code === '' || code(v.code)) && queryTimings(v.slow_queries)
}
function errorRow(v: unknown): v is Endpoint & { code: string; count: number } {
  return record(v) && count(v.count) && (v.code === '' || code(v.code)) && endpoint(v)
}
function slowRow(v: unknown): v is SlowEndpoint {
  return record(v) && typeof v.method === 'string' && /^(GET|PUT|POST|DELETE|HEAD|PATCH|OPTIONS|OTHER)$/.test(v.method) &&
    typeof v.route === 'string' && /^\/api\/v1\/[\w/{}-]+$/.test(v.route) &&
    count(v.count) && v.count > 0 && count(v.max_ms) && count(v.avg_ms) && v.avg_ms <= v.max_ms
}
function valid(v:unknown):v is Page {
  if (!record(v)) return false
  const threshold = v.slow_request_ms
  if (!Array.isArray(v.items) || v.items.length > 40 || !v.items.every(entry) || typeof v.more !== 'boolean' ||
      !count(v.total) || !count(v.capacity) || !count(v.slow_query_ms) || !count(threshold) ||
      !Array.isArray(v.errors) || v.errors.length > 10 || !v.errors.every(errorRow) ||
      !Array.isArray(v.slow_endpoints) || v.slow_endpoints.length > 10) return false
  return v.total <= v.capacity && v.slow_endpoints.every(row => slowRow(row) && row.max_ms >= threshold)
}

/** 仅查询脱敏字段，拒绝不符合公开格式的内容。 */
export async function requestLogs(filter:Filters, before:number|undefined, signal:AbortSignal) {
  const params = Object.fromEntries(Object.entries({...filter,before}).filter(([,value])=>value!==''))
  const {data} = await api.get<{data:unknown}>('/logs/requests',{params,signal})
  if (!valid(data.data)) throw Error('无法核对接口日志格式')
  return data.data
}

/** 按白名单重建导出记录，不序列化接口返回的额外字段。 */
export function exportLogs(items:Entry[], format:'json'|'txt'|'csv') {
  const records = items.map(({ time, level, module, method, route, status, code, duration_ms, request_id, slow_queries }) => {
    const timings = Object.entries(slow_queries).flatMap(([kind, timing]) =>
      Object.hasOwn(queryKinds, kind) && count(timing.count) && count(timing.max_ms)
        ? [`${kind}:${timing.count}/${timing.max_ms}ms`] : [])
    return { time: new Date(time).toISOString(), level, module, method, route, status, code, duration_ms, request_id,
      slow_queries: timings.join(' ') }
  })
  if (records.length) saveRows(records, `requests-${items[0].sequence}`, format)
}

function saveRows(records: Record<string, string | number | null>[], filename: string, format: 'json' | 'txt' | 'csv') {
  const sep = format==='csv' ? ',' : '\t'
  const text = format==='json' ? JSON.stringify(records,null,2) : '\ufeff'+[Object.keys(records[0]),...records.map(row=>Object.values(row))].map(row=>row.join(sep)).join('\r\n')
  const url = URL.createObjectURL(new Blob([text],{type:format==='json'?'application/json':format==='csv'?'text/csv':'text/plain'}))
  const link = document.createElement('a')
  link.href = url
  link.download = `${filename}.${format}`
  link.click()
  window.setTimeout(()=>URL.revokeObjectURL(url),1000)
}

export const operationNames = {
  create: '收录网站', edit: '编辑网站', delete: '移入回收站', restore: '恢复网站', refresh: '刷新网站',
  icon: '更换图标', cover: '编辑封面', cover_image: '更换封面图片', generate_cover: '生成封面',
  category: '新增分类', category_rename: '编辑分类', category_delete: '删除分类', category_order: '分类排序',
  order: '网站排序', batch: '批量管理', settings: '保存共享设置', 'backup-plan': '保存备份计划',
  'backup-record': '编辑备份记录', 'backup-delete': '删除备份', 'backup-expire': '到期自动清理备份', 'task-policies': '保存任务执行策略',
  'task-plans': '保存定时任务计划', 'task-plan-run': '立即执行定时任务计划',
  'icon-library-add': '添加团队图标', 'icon-library-delete': '移除团队图标',
  'runtime-log': '保存运行日志策略', 'storage-migrate': '迁移文件存储', 'file-cleanup': '清理文件',
}
const subjects = { website: '网站', category: '分类', directory: '目录', settings: '共享设置', backup_plan: '备份计划', backup: '备份', task_policy: '任务执行策略', task_plan: '定时任务计划', icon_library: '团队图标库', runtime_log: '运行日志策略', storage: '文件存储', files: '文件' }
interface Operation {
  id: string
  occurred_at: string
  action: keyof typeof operationNames
  subject: keyof typeof subjects
  subject_id: string | null
  request_id: string | null
  task_id: string | null
  result: 'succeeded'
}
export interface OperationFilters { start: string; end: string; request_id: string; task_id: string }
interface OperationPage { items: Operation[]; more: boolean }

const uuid = (value: unknown): value is string => typeof value === 'string' &&
  /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/.test(value)
function operation(value: unknown): value is Operation {
  return record(value) && uuid(value.id) && typeof value.occurred_at === 'string' &&
    Number.isFinite(Date.parse(value.occurred_at)) && typeof value.action === 'string' &&
    Object.hasOwn(operationNames, value.action) && typeof value.subject === 'string' &&
    Object.hasOwn(subjects, value.subject) && value.result === 'succeeded' &&
    [value.subject_id, value.request_id, value.task_id].every(item => item === null || uuid(item))
}
function operationPage(value: unknown): value is OperationPage {
  return record(value) && Array.isArray(value.items) && value.items.length <= 40 &&
    value.items.every(operation) && typeof value.more === 'boolean'
}

/** 查询同事务保存的脱敏操作记录。 */
export async function operationLogs(filters: OperationFilters, before: string | undefined, signal: AbortSignal) {
  const params = Object.fromEntries(Object.entries({ ...filters, before }).filter(([, value]) => value))
  const { data } = await api.get<{data: unknown}>('/logs/operations', { params, signal })
  if (!operationPage(data.data)) throw Error('无法核对操作日志格式')
  return data.data
}

/** 导出已通过校验的本页操作记录。 */
export function exportOperations(items: Operation[], format: 'json' | 'txt' | 'csv') {
  if (!items.length) return
  const rows = items.map(({ id, occurred_at, action, subject, subject_id, request_id, task_id, result }) =>
    ({ id, occurred_at: new Date(occurred_at).toISOString(), action, subject, subject_id, request_id, task_id, result }))
  saveRows(rows, `operations-${items[0].id}`, format)
}
