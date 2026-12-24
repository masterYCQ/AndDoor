import { api } from './catalog'

const count = (n:unknown): n is number => typeof n === 'number' && Number.isSafeInteger(n) && n >= 0
const series = (value:unknown, size:number): value is number[] => Array.isArray(value) && value.length===size && value.every(count)
const matrix = (value:unknown):value is number[][] => Array.isArray(value) && value.length===7 && value.every(row=>series(row,24))

/** 校验返回站点、周期长度及每日和小时汇总的一致性。 */
export async function siteStatistics(id:string, signal:AbortSignal) {
  const response = await api.get<{data:unknown}>(`/statistics/websites/${encodeURIComponent(id)}`,{signal})
  const x = response.data.data
  if (!x || typeof x!=='object' || !('id' in x) || x.id!==id || !('total' in x) || !count(x.total) ||
      !('last' in x) || (x.last!==null && (typeof x.last!=='string' || !Number.isFinite(Date.parse(x.last)))) ||
      !('rank' in x) || (x.total ? !count(x.rank) || !x.rank : x.rank!==null) ||
      !('end' in x) || typeof x.end!=='string' || !/^\d{4}-\d\d-\d\d$/.test(x.end) || !Number.isFinite(Date.parse(x.end)) ||
      !('daily' in x) || !series(x.daily,30) || !('previous' in x) || !series(x.previous,30) || !('heat' in x) || !matrix(x.heat) ||
      x.daily.reduce((a,b)=>a+b,0)!==x.heat.flat().reduce((a,b)=>a+b,0)) throw Error('单站统计数据异常')
  const heat = x.heat
  return {total:x.total, rank:x.rank, last:x.last, end:x.end, daily:x.daily, previous:x.previous,
    hours:Array.from({length:24}, (_,hour)=>sumHour(heat, hour))}
}
function sumHour(heat:number[][], hour:number) {
  return heat.reduce((total,row)=>total+row[hour],0)
}


/** 服务端判定团队访问间隔，个人历史不参与筛选。 */
export async function inactiveSites(signal:AbortSignal) {
  const {data} = await api.get<{data:unknown}>('/statistics/inactive',{signal})
  const x = data.data
  if (!x || typeof x!=='object' || !('days' in x) || !count(x.days) || x.days<1 || x.days>3650 ||
      !('ids' in x) || !Array.isArray(x.ids) || !x.ids.every((id:unknown):id is string=>typeof id==='string') ||
      new Set(x.ids).size!==x.ids.length) throw Error('长期未访问清单数据异常')
  return {days:x.days,ids:x.ids}
}
