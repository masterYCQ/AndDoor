import { DAY_MS, offset } from './statistics'

export type CalendarPeriod = 'day' | 'week' | 'month'

/** 北京时间日期已经由服务端给出，使用 UTC 日历运算隔离浏览器所在时区。 */
function shiftMonth(day: string, months: number) {
  const date = new Date(day)
  const next = new Date(Date.UTC(date.getUTCFullYear(), date.getUTCMonth() + months + 1, 0))
  next.setUTCDate(Math.min(date.getUTCDate(), next.getUTCDate()))
  return next.toISOString().slice(0, 10)
}

/** 周同比取去年同一 ISO 周及相同星期范围。去年没有第 53 周时不替换为其他周。 */
function previousYearWeek(monday: string) {
  const year = Number(offset(monday, 3).slice(0, 4))
  const firstMonday = (year: number) => {
    const fourth = `${year}-01-04`
    return offset(fourth, -((new Date(fourth).getUTCDay() + 6) % 7))
  }
  const result = offset(firstMonday(year - 1), (Date.parse(monday) - Date.parse(firstMonday(year))) / DAY_MS)
  return result < firstMonday(year) ? result : null
}

/** 自然周和自然月截至今日，基期取对应进度，月底超出的日期截至目标月末。 */
export function calendarPeriods(today: string, period: CalendarPeriod) {
  if (period === 'week') {
    const elapsed = (new Date(today).getUTCDay() + 6) % 7
    const start = offset(today, -elapsed)
    const lastYear = previousYearWeek(start)
    return {
      current: { start, end: today },
      previous: { start: offset(start, -7), end: offset(today, -7) },
      yearly: lastYear ? { start: lastYear, end: offset(lastYear, elapsed) } : null,
    }
  }
  const month = period === 'month'
  const start = month ? `${today.slice(0, 7)}-01` : today
  const shifted = (months: number) => ({ start: shiftMonth(start, months), end: shiftMonth(today, months) })
  const yesterday = offset(today, -1)
  return {
    current: { start, end: today },
    previous: month ? shifted(-1) : { start: yesterday, end: yesterday },
    yearly: shifted(-12),
  }
}
