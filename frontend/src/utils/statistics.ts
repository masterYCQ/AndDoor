export const DAY_MS = 86400000
export type Interval = 'day' | 'week' | 'month'
interface VisitRow { day: string; visits: number; previous: number }

/** 对北京时间连续日序列分组，基期沿用等长窗口中的对应日期，首尾不向外补天。 */
export function groupVisits(rows: VisitRow[], interval: Interval): VisitRow[] {
  if (interval === 'day') return rows
  const result: VisitRow[] = []
  let first = ''
  for (const row of rows) {
    const boundary = interval === 'week' ? new Date(row.day).getUTCDay() === 1 : row.day.endsWith('-01')
    if (!first || boundary) {
      first = row.day
      result.push({ ...row })
    } else {
      const current = result[result.length - 1]
      current.day = `${first} 至 ${row.day}`
      current.visits += row.visits
      current.previous += row.previous
    }
  }
  return result
}
/** 业务自然日按日期字符串平移，避免浏览器本地时区偏移。 */
export function offset(day: string, n: number) {
  return new Date(Date.parse(day) + n * DAY_MS).toISOString().slice(0, 10)
}

/** 基期为零时只展示绝对变化。 */
export function comparison(now: number, before: number) {
  const delta = now - before
  return `${delta >= 0 ? '增加' : '减少'} ${Math.abs(delta)} 次 · ${before ? `增长率 ${(delta / before * 100).toFixed(1)}%` : '增长率不可计算'}`
}
