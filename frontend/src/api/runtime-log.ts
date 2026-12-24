import { api } from './catalog'

/** 运行日志级别与模块中文标签，与后端白名单保持一致。 */
export const runtimeLevels = { debug: '调试', info: '信息', warning: '警告', error: '错误', critical: '严重' }
export const runtimeModules = {
  runtime: '运行', error: '错误', api: '接口', tasks: '任务', backups: '备份恢复',
  files: '文件管理', database: '数据库', catalog: '目录', statistics: '统计', other: '其他',
}
export const runtimeRotations = { size: '按大小', date: '按日期（每天零点）' }
export const runtimeCompressions = { zip: 'ZIP', gz: 'GZIP', none: '不压缩' }
export type RuntimeLevel = keyof typeof runtimeLevels
export type RuntimeModule = keyof typeof runtimeModules

export interface RuntimeFilters {
  start: string; end: string; level: string; module: string; keyword: string
  request_id: string; task_id: string; page_size: number
}
export interface RuntimeEntry {
  time: string; level: RuntimeLevel; module: RuntimeModule; event: string; message: string
  request_id: string | null; task_id: string | null; error_type: string; duration_ms: number | null
}
export interface RuntimeStorage {
  total_bytes: number; files: number; active_bytes: number; archive_bytes: number; archives: number
  oldest_archive: string | null; state: 'ok' | 'degraded'; message: string
}
export interface RuntimePolicy {
  version: number; level: string; rotation: 'size' | 'date'; max_size_mb: number; retention_days: number
  compression: 'zip' | 'gz' | 'none'
}
export interface RuntimePage {
  items: RuntimeEntry[]; total: number; page: number; page_size: number; more: boolean; truncated: boolean
  storage: RuntimeStorage; policy: RuntimePolicy
  error_groups: { error_type: string; count: number; last_at: string }[]
}
export interface RuntimeView { policy: RuntimePolicy; defaults: Omit<RuntimePolicy, 'version'>; state: 'ok' | 'degraded'; message: string }
export interface RuntimeMaintenance { action: 'rotate' | 'cleanup'; rotated: boolean; deleted: number; freed_bytes: number; storage: RuntimeStorage }

const record = (value: unknown): value is Record<string, unknown> => !!value && typeof value === 'object' && !Array.isArray(value)
const count = (value: unknown): value is number => typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
const uuid = (value: unknown): value is string | null => value === null || (typeof value === 'string' && /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/.test(value))
const text = (value: unknown, max: number) => typeof value === 'string' && value.length <= max
const stamp = (value: unknown): value is string => typeof value === 'string' && Number.isFinite(Date.parse(value))

function storageValid(value: unknown): value is RuntimeStorage {
  return record(value) && ['total_bytes', 'files', 'active_bytes', 'archive_bytes', 'archives'].every(key => count(value[key])) &&
    (value.oldest_archive === null || stamp(value.oldest_archive)) && (value.state === 'ok' || value.state === 'degraded') &&
    text(value.message, 200)
}
function policyValid(value: unknown, version: boolean): value is Record<string, unknown> {
  return record(value) && (!version || count(value.version)) &&
    typeof value.level === 'string' && /^(DEBUG|INFO|WARNING|ERROR|CRITICAL)$/.test(value.level) &&
    (value.rotation === 'size' || value.rotation === 'date') && count(value.max_size_mb) && value.max_size_mb >= 1 && value.max_size_mb <= 1024 &&
    count(value.retention_days) && value.retention_days >= 1 && value.retention_days <= 365 &&
    (value.compression === 'zip' || value.compression === 'gz' || value.compression === 'none')
}
function entryValid(value: unknown): value is RuntimeEntry {
  return record(value) && stamp(value.time) && typeof value.level === 'string' && Object.hasOwn(runtimeLevels, value.level) &&
    typeof value.module === 'string' && Object.hasOwn(runtimeModules, value.module) &&
    typeof value.event === 'string' && /^[a-z][a-z0-9_]{0,39}$/.test(value.event) &&
    text(value.message, 500) && uuid(value.request_id) && uuid(value.task_id) && text(value.error_type, 80) &&
    (value.duration_ms === null || (count(value.duration_ms) && value.duration_ms <= 86400000))
}
function pageValid(value: unknown): value is RuntimePage {
  if (!record(value) || !Array.isArray(value.items) || !value.items.every(entryValid) ||
      !count(value.total) || !count(value.page) || value.page < 1 || !count(value.page_size) ||
      value.page_size < 20 || value.page_size > 100 || typeof value.more !== 'boolean' || typeof value.truncated !== 'boolean' ||
      !storageValid(value.storage) || !policyValid(value.policy, true) || !Array.isArray(value.error_groups) ||
      value.error_groups.length > 10 || !value.error_groups.every(row => record(row) && text(row.error_type, 80) &&
        count(row.count) && row.count > 0 && stamp(row.last_at))) return false
  return value.items.length <= value.page_size
}

/** 查询脱敏运行日志与错误聚合，拒绝不合规响应。 */
export async function runtimeLogs(filter: RuntimeFilters, page: number, signal: AbortSignal) {
  const params = Object.fromEntries(Object.entries({ ...filter, page }).filter(([, value]) => value !== '' && value !== undefined))
  const { data } = await api.get<{ data: unknown }>('/logs/runtime', { params, signal, timeout: 30000 })
  if (!pageValid(data.data)) throw Error('无法核对运行日志格式')
  return data.data
}

/** 读取当前共享策略与部署默认值。 */
export async function runtimeLogPolicy(signal: AbortSignal) {
  const { data } = await api.get<{ data: unknown }>('/logs/runtime/policy', { signal })
  const value = data.data
  if (!record(value) || !policyValid(value.policy, true) || !policyValid(value.defaults, false) ||
      (value.state !== 'ok' && value.state !== 'degraded') || !text(value.message, 200)) throw Error('无法核对运行日志策略')
  return value as unknown as RuntimeView
}

/** 保存运行日志策略并按版本冲突保护。 */
export async function saveRuntimeLogPolicy(change: Omit<RuntimePolicy, 'version'> & { version: number }, key: string) {
  const { data } = await api.put<{ data: unknown }>('/logs/runtime/policy', change, { headers: { 'Idempotency-Key': key } })
  if (!record(data.data) || !count(data.data.version)) throw Error('无法确认运行日志策略保存结果')
  return data.data.version
}

/** 手动轮转当前日志或清理过期归档，不提供原始日志下载。 */
export async function maintainRuntimeLog(action: 'rotate' | 'cleanup', key: string) {
  const { data } = await api.post<{ data: unknown }>('/logs/runtime/maintenance', { action }, { headers: { 'Idempotency-Key': key } })
  const value = data.data
  if (!record(value) || value.action !== action || typeof value.rotated !== 'boolean' || !count(value.deleted) ||
      !count(value.freed_bytes) || !storageValid(value.storage)) throw Error('无法确认日志维护结果')
  return value as unknown as RuntimeMaintenance
}

/** 按白名单导出当前页：TXT/JSON/CSV 共用同一组脱敏字段，不拉取原始日志文件。 */
export function exportRuntimeLogs(items: RuntimeEntry[], format: 'json' | 'txt' | 'csv') {
  if (!items.length) return
  const rows = items.map(({ time, level, module, event, message, request_id, task_id, error_type, duration_ms }) => ({
    time: new Date(time).toISOString(), level, module, event, message,
    request_id: request_id ?? '', task_id: task_id ?? '', error_type, duration_ms: duration_ms ?? '',
  }))
  const headers = Object.keys(rows[0])
  let content: string
  if (format === 'json') content = JSON.stringify(rows)
  else {
    const sep = format === 'csv' ? ',' : '\t'
    const escape = (value: string | number) => {
      const raw = String(value)
      const safe = /^\s*[=+@-]/.test(raw) ? `'${raw}` : raw
      return format === 'csv' || /[\t\r\n]/.test(safe) ? `"${safe.replaceAll('"', '""')}"` : safe
    }
    content = '\ufeff' + [headers, ...rows.map(row => headers.map(key => Reflect.get(row, key) as string | number))]
      .map(row => row.map(escape).join(sep)).join('\r\n')
  }
  const url = URL.createObjectURL(new Blob([content], {
    type: format === 'json' ? 'application/json' : format === 'csv' ? 'text/csv' : 'text/plain',
  }))
  const link = document.createElement('a')
  link.href = url
  link.download = `runtime-logs-${items[0].time.slice(0, 19).replaceAll(/[:T]/g, '-')}.${format}`
  link.click()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}
