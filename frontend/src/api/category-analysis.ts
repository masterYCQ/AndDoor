import { api } from './catalog'

interface CategoryActivity { id:string; visits:number; previous:number; leader:string; top:number }
const count = (value:unknown):value is number => typeof value==='number' && Number.isSafeInteger(value) && value>=0
function activity(row:unknown):row is CategoryActivity {
  return !!row && typeof row==='object' && 'id' in row && typeof row.id==='string' &&
    'visits' in row && count(row.visits) && 'previous' in row && count(row.previous) &&
    'leader' in row && typeof row.leader==='string' && 'top' in row && count(row.top) &&
    row.top<=row.visits && !!row.leader===!!row.top
}
/** 无访问的分类由本地的完整目录补零。 */
export async function categoryActivity(start:string,end:string,signal:AbortSignal) {
  const {data} = await api.get<{data:unknown}>('/statistics/categories',{params:{start,end},signal})
  const x = data.data
  if (!x || typeof x!=='object' || !('start' in x) || x.start!==start || !('end' in x) || x.end!==end ||
      !('items' in x) || !Array.isArray(x.items) || !x.items.every(activity)) throw Error('分类数据异常')
  const result = new Map<string,CategoryActivity>()
  for (const row of x.items) {
    if (result.has(row.id)) throw Error('分类记录重复')
    result.set(row.id,row)
  }
  return result
}
