import { api } from './catalog'
import { taskLabels, type TaskStatus } from './tasks'

function isResult(value: unknown): value is { status: TaskStatus; ended_at: string } {
  return !!value && typeof value === 'object' && 'status' in value && typeof value.status === 'string' &&
    Object.hasOwn(taskLabels, value.status) && 'ended_at' in value && typeof value.ended_at === 'string' &&
    Number.isFinite(Date.parse(value.ended_at))
}

/** 服务端计算北京时间下一次计划，停用时必须为空。 */
export async function readBackupPlan(signal: AbortSignal) {
  const response = await api.get<{data:unknown}>('/backup-plan',{signal})
  const row = response.data.data
  if (!row || typeof row !== 'object' || !('version' in row) || typeof row.version !== 'number' ||
      !Number.isSafeInteger(row.version) || row.version < 0 || !('enabled' in row) || typeof row.enabled !== 'boolean' ||
      !('retention_days' in row) || typeof row.retention_days !== 'number' || !Number.isInteger(row.retention_days) || row.retention_days<1 || row.retention_days>3650 ||
      !('time' in row) || typeof row.time !== 'string' || !/^(?:[01]\d|2[0-3]):[0-5]\d$/.test(row.time) || !('next_run' in row)) {
    throw Error('备份计划响应异常')
  }
  const frequency = 'frequency' in row ? row.frequency : 'daily'
  const weekday = 'weekday' in row ? row.weekday : 1
  const monthDay = 'month_day' in row ? row.month_day : 1
  const intervalMinutes = 'interval_minutes' in row ? row.interval_minutes : 1440
  const cronExpression = 'cron_expression' in row ? row.cron_expression : ''
  const cronAvailable = 'cron_available' in row ? row.cron_available : false
  const next = row.next_run
  const lastRun = 'last_run' in row ? row.last_run : null
  const catchUpMinutes = 'catch_up_minutes' in row ? row.catch_up_minutes : 0
  if ((frequency !== 'daily' && frequency !== 'weekly' && frequency !== 'monthly' && frequency !== 'interval' && frequency !== 'cron') ||
      typeof cronExpression !== 'string' || !/^[a-zA-Z0-9*/, -]{0,120}$/.test(cronExpression) || typeof cronAvailable !== 'boolean' ||
      (lastRun !== null && !isResult(lastRun)) ||
      typeof catchUpMinutes !== 'number' || !Number.isInteger(catchUpMinutes) || catchUpMinutes < 0 || catchUpMinutes > 60 ||
      (next === null ? row.enabled && frequency !== 'cron' : !row.enabled || typeof next !== 'string' || !Number.isFinite(Date.parse(next))) ||
      typeof intervalMinutes !== 'number' || !Number.isInteger(intervalMinutes) || intervalMinutes < 1 || intervalMinutes > 43200 ||
      typeof weekday !== 'number' || !Number.isInteger(weekday) || weekday < 1 || weekday > 7 ||
      typeof monthDay !== 'number' || !Number.isInteger(monthDay) || monthDay < 1 || monthDay > 31) {
    throw Error('备份计划周期异常')
  }
  return {retention_days:row.retention_days, version:row.version, enabled:row.enabled, time:row.time,
    frequency, weekday, month_day:monthDay, interval_minutes:intervalMinutes,
    cron_expression:cronExpression, cron_available:cronAvailable, lastRun, catch_up_minutes:catchUpMinutes,
    next:typeof next === 'string' ? new Date(next).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai'}) : ''}
}
