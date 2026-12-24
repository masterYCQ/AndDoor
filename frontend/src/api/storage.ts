import { api } from './catalog'

const record = (value: unknown): value is Record<string, unknown> => !!value && typeof value === 'object' && !Array.isArray(value)
const count = (value: unknown): value is number => typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
const stamp = (value: unknown): value is string => typeof value === 'string' && Number.isFinite(Date.parse(value))

export interface StorageStatus { active: 'local' | 's3'; configured: 'local' | 's3'; overridden: boolean; migrated_at: string | null }
function statusValid(value: unknown): value is StorageStatus {
  return record(value) && (value.active === 'local' || value.active === 's3') &&
    (value.configured === 'local' || value.configured === 's3') && typeof value.overridden === 'boolean' &&
    (value.migrated_at === null || stamp(value.migrated_at))
}
export async function storageStatus(signal: AbortSignal) {
  const { data } = await api.get<{ data: unknown }>('/storage/status', { signal })
  if (!statusValid(data.data)) throw Error('无法核对当前存储状态')
  return data.data
}
export async function migrateStorage(target: 'local' | 's3', key: string) {
  const { data } = await api.post<{ data: unknown }>('/storage/migrate', { target }, { headers: { 'Idempotency-Key': key } })
  if (!record(data.data) || typeof data.data.task_id !== 'string' || !data.data.task_id) throw Error('无法确认迁移任务编号')
  return data.data.task_id
}

export interface CleanupConfig { version: number; temp_retention_hours: number; report: CleanupReport }
export interface CleanupReport {
  last_check_at: string | null; unreferenced_count: number; unreferenced_bytes: number
  expired_temp_count: number; expired_temp_bytes: number; expired_export_count: number; expired_export_bytes: number
}
export interface CleanupPreview {
  temp_retention_hours: number; cutoff: string; unreferenced_count: number; unreferenced_bytes: number
  expired_temp_count: number; expired_temp_bytes: number; expired_export_count: number; expired_export_bytes: number
  total_count: number; total_bytes: number; last_check_at: string | null
}
export interface CleanupResult {
  deleted_unreferenced: number; deleted_temp: number; deleted_exports: number; deleted_total: number
  freed_bytes: number; failed: number; preview: CleanupPreview
}
function reportValid(value: unknown): value is CleanupReport {
  return record(value) && (value.last_check_at === null || stamp(value.last_check_at)) &&
    ['unreferenced_count', 'unreferenced_bytes', 'expired_temp_count', 'expired_temp_bytes', 'expired_export_count', 'expired_export_bytes']
      .every(key => count(value[key]))
}
function previewValid(value: unknown): value is CleanupPreview {
  return record(value) && count(value.temp_retention_hours) && value.temp_retention_hours >= 1 && value.temp_retention_hours <= 720 &&
    stamp(value.cutoff) && reportValid(value) && count(value.total_count) && count(value.total_bytes) &&
    value.total_count === value.unreferenced_count + value.expired_temp_count + value.expired_export_count &&
    value.total_bytes === value.unreferenced_bytes + value.expired_temp_bytes + value.expired_export_bytes
}
export async function fileCleanupState(signal: AbortSignal) {
  const { data } = await api.get<{ data: unknown }>('/files/cleanup', { signal })
  const value = data.data
  if (!record(value) || !record(value.config) || !count(value.config.version) || !count(value.config.temp_retention_hours) ||
      !reportValid(value.config.report) || !previewValid(value.preview)) throw Error('无法核对文件清理预览')
  return { config: value.config as unknown as CleanupConfig, preview: value.preview }
}
export async function saveCleanupPolicy(version: number, hours: number, key: string) {
  const { data } = await api.put<{ data: unknown }>('/files/cleanup/policy', { version, temp_retention_hours: hours },
    { headers: { 'Idempotency-Key': key } })
  const value = data.data
  if (!record(value) || !count(value.version) || !count(value.temp_retention_hours) || !reportValid(value.report)) throw Error('无法确认保留期保存结果')
  return { version: value.version, temp_retention_hours: value.temp_retention_hours, report: value.report as unknown as CleanupReport }
}
export async function runFileCleanup(confirm: boolean, unreferenced: boolean, temporary: boolean, key: string) {
  const { data } = await api.post<{ data: unknown }>('/files/cleanup', { confirm, unreferenced, temporary },
    { headers: { 'Idempotency-Key': key }, timeout: 120000 })
  const value = data.data
  if (!record(value) || !previewValid(value.preview)) throw Error('无法确认文件清理结果')
  const fields = ['deleted_unreferenced', 'deleted_temp', 'deleted_exports', 'deleted_total', 'freed_bytes', 'failed'] as const
  const numbers = fields.map(field => value[field])
  if (!numbers.every(count)) throw Error('无法确认文件清理结果')
  const [deletedUnreferenced, deletedTemp, deletedExports, total, freed, failed] = numbers as [
    number, number, number, number, number, number,
  ]
  if (total !== deletedUnreferenced + deletedTemp + deletedExports) throw Error('无法确认文件清理结果')
  return {
    deleted_unreferenced: deletedUnreferenced, deleted_temp: deletedTemp, deleted_exports: deletedExports,
    deleted_total: total, freed_bytes: freed, failed, preview: value.preview,
  }
}

/** 清理预览的中文摘要，供二次确认前展示。 */
export function cleanupSummary(preview: CleanupPreview) {
  return `无引用登记文件 ${preview.unreferenced_count} 个（${preview.unreferenced_bytes.toLocaleString('zh-CN')} 字节）、过期临时文件 ${preview.expired_temp_count} 个（${preview.expired_temp_bytes.toLocaleString('zh-CN')} 字节）、过期导出文件 ${preview.expired_export_count} 个（${preview.expired_export_bytes.toLocaleString('zh-CN')} 字节）`
}

export const storageLabels = { local: '本地文件系统', s3: 'S3 兼容对象存储' } as const
