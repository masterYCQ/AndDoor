import { api } from './catalog'
import { originLabels } from './tasks'

/** 汇总成功备份对应的 ZIP 大小，无法取得的卷容量保留为未知。 */
export async function backupUsage(signal: AbortSignal) {
  const {data} = await api.get<{data:unknown}>('/backups/usage',{signal, timeout:120000})
  const x = data.data
  if (!x || typeof x !== 'object' || !('bytes' in x) || !count(x.bytes) ||
      !('available' in x) || !count(x.available) || !('unavailable' in x) || !count(x.unavailable) ||
      !('free' in x) || !(x.free === null || count(x.free))) throw Error('备份占用信息异常')
  return {bytes:x.bytes, available:x.available, unavailable:x.unavailable, free:x.free}
}

const count = (n: unknown): n is number => typeof n === 'number' && Number.isSafeInteger(n) && n >= 0

interface BackupSummary {
  registered: number
  completed: number
  succeeded: number
  last_success: string | null
  latest: 'succeeded' | 'failed' | null
}

function validSummary(value: unknown): value is BackupSummary {
  return !!value && typeof value === 'object' && 'registered' in value && count(value.registered) &&
    'completed' in value && count(value.completed) && 'succeeded' in value && count(value.succeeded) &&
    value.succeeded <= value.completed && value.succeeded <= value.registered &&
    'last_success' in value && (value.last_success === null || (typeof value.last_success === 'string' && Number.isFinite(Date.parse(value.last_success)))) &&
    'latest' in value && (value.latest === null || value.latest === 'succeeded' || value.latest === 'failed')
}

export interface Backup {
  id:string; name:string; note:string; locked:boolean; eligible:boolean
  version:number; ended_at:string; size:number|null
  origin:keyof typeof originLabels; started_at:string|null
}
function identifier(value:unknown):value is string {
  return typeof value === 'string' && /^[a-f0-9-]{36}$/.test(value)
}
function valid(row:unknown):row is Backup {
  return !!row && typeof row === 'object' && 'id' in row && identifier(row.id) &&
    'origin' in row && typeof row.origin === 'string' && Object.hasOwn(originLabels, row.origin) &&
    'started_at' in row && (row.started_at === null || (typeof row.started_at === 'string' && Number.isFinite(Date.parse(row.started_at)))) &&
    'ended_at' in row && typeof row.ended_at === 'string' && Number.isFinite(Date.parse(row.ended_at)) &&
    'locked' in row && typeof row.locked === 'boolean' && 'eligible' in row && typeof row.eligible === 'boolean' &&
    'version' in row && typeof row.version === 'number' && Number.isSafeInteger(row.version) && row.version >= 0 &&
    'name' in row && typeof row.name === 'string' && 'note' in row && typeof row.note === 'string' &&
    'size' in row && (row.size === null || (typeof row.size === 'number' && Number.isSafeInteger(row.size) && row.size > 0))
}
/** 仅读取本次完整性校验的摘要，不向浏览器传输备份正文。 */
export interface VerificationSummary {
  format: 1
  revision: string
  websites: number
  categories: number
  files: number
  checkedAt: string
  databaseType: 'sqlite' | 'postgresql' | null
  storageType: 'local' | 's3' | null
}

export async function verifyBackup(id: string, signal: AbortSignal): Promise<VerificationSummary> {
  const { data } = await api.get<{data: unknown}>(`/backups/${encodeURIComponent(id)}/verification`,
    { signal, timeout: 120000 })
  const x = data.data
  if (!x || typeof x !== 'object' || !('format' in x) || x.format !== 1 ||
      !('revision' in x) || typeof x.revision !== 'string' || !/^\d{4}$/.test(x.revision) ||
      !('websites' in x) || !count(x.websites) || !('categories' in x) || !count(x.categories) ||
      !('files' in x) || !count(x.files) || !('checked_at' in x) || typeof x.checked_at !== 'string' ||
      !Number.isFinite(Date.parse(x.checked_at))) throw Error('备份校验结果异常')
  const databaseType = 'database_type' in x ? x.database_type : null
  const storageType = 'storage_type' in x ? x.storage_type : null
  if ((databaseType !== null && databaseType !== 'sqlite' && databaseType !== 'postgresql') ||
      (storageType !== null && storageType !== 'local' && storageType !== 's3')) throw Error('备份来源类型异常')
  return { format:x.format, revision:x.revision, websites:x.websites, categories:x.categories,
    files:x.files, checkedAt:x.checked_at, databaseType, storageType }
}

/** 读取一页备份记录，拒绝不完整的锁定状态。 */
export async function backups(
  before: string | undefined,
  signal: AbortSignal,
  filters?: { origin?: Backup['origin']; locked?: boolean },
) {
  const { data } = await api.get<{ data: unknown }>('/backups', { params: { before, ...filters }, signal })
  const page = data.data
  if (!page || typeof page !== 'object' || !('summary' in page) || !validSummary(page.summary) ||
      !('items' in page) || !Array.isArray(page.items) || !page.items.every(valid) ||
      !('before' in page) || (page.before !== null && !identifier(page.before)) || !('retention_days' in page) ||
      typeof page.retention_days !== 'number' || !Number.isSafeInteger(page.retention_days) || page.retention_days < 1) {
    throw Error('备份清单数据异常')
  }
  return {rows:page.items, before:page.before, days:page.retention_days, summary:page.summary}
}

/** 二次确认后删除单个未锁定备份；结果不明时由调用方沿用同一幂等键重试。 */
export async function deleteBackup(id: string, version: number, key: string) {
  const { data } = await api.delete<{ data: unknown }>(
    `/backups/${encodeURIComponent(id)}`,
    { params: { version, confirmed: true }, headers: { 'Idempotency-Key': key } },
  )
  const result = data.data
  if (!result || typeof result !== 'object' || !('id' in result) || result.id !== id) {
    throw Error('备份删除结果异常')
  }
}
