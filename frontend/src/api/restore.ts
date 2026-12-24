import { api } from './catalog'

export const actions = {add:'新增',change:'修改',remove:'移除',skip:'跳过',trash:'需核对回收站',same:'不变'}
export type Resource = 'sites'|'categories'|'icons'
export type Mode = 'incremental'|'full'
interface Item { key:string; action:keyof typeof actions; current:string|null; saved:string|null }
interface Preview {
  token:string; state:{version:number;total:number;deleted:number;visits:number}
  current:number; saved:number; page:number; size:number; created_at:string
  logical_bytes:number; icon_bytes:number; available_bytes:number|null
  protection_bytes:number|null; backup_free:number|null
  totals:Record<keyof typeof actions,number>; items:Item[]
}
const record = (value:unknown): value is Record<string,unknown> => !!value && typeof value==='object' && !Array.isArray(value)
const count = (value:unknown): value is number => typeof value==='number' && Number.isSafeInteger(value) && value>=0
const name = (value:unknown) => value===null || typeof value==='string'
function valid(value:unknown):value is Preview {
  if (!record(value) || !count(value.current) || !count(value.saved) || !count(value.size) || !value.size ||
      !count(value.page) || !value.page || typeof value.created_at!=='string' || !Number.isFinite(Date.parse(value.created_at)) ||
      !count(value.logical_bytes) || !count(value.icon_bytes) ||
      !(value.available_bytes === null || count(value.available_bytes)) ||
      !(value.protection_bytes === null || count(value.protection_bytes)) ||
      !(value.backup_free === null || count(value.backup_free)) ||
      !record(value.totals) || !Array.isArray(value.items)) return false
  if (typeof value.token !== 'string' || !/^[a-f0-9]{64}$/.test(value.token) || !record(value.state)) return false
  const state = value.state
  if (!['version','total','deleted','visits'].every(key=>count(state[key]))) return false
  const totals = value.totals
  return Object.keys(totals).length===Object.keys(actions).length && Object.keys(actions).every(key=>count(totals[key])) &&
    value.items.length<=value.size && value.items.every(item=>record(item) && typeof item.key==='string' &&
      /^[a-f0-9]{64}$/.test(item.key) && typeof item.action==='string' && Object.hasOwn(actions,item.action) &&
      name(item.current) && name(item.saved))
}
/** 只请求预览，不发送任何恢复写入。 */
export async function previewRestore(id:string, mode:Mode, page:number, signal:AbortSignal, kind:Resource='sites') {
  const {data} = await api.get<{data:unknown}>(`/backups/${encodeURIComponent(id)}/preview`,{
    params:{mode,page,kind}, signal, timeout:120000,
  })
  if (!valid(data.data) || data.data.page!==page) throw Error('备份差异数据异常')
  return data.data
}

/** 仅提交已确认的恢复模式，执行前服务端还会复核快照。 */
export async function submitRestore(source:string, preview:Preview, key:string, mode:Mode, overwrite:boolean) {
  const {data} = await api.post<{data:unknown}>(mode==='full' ? '/tasks/restore-full' : '/tasks/restore-incremental',{
    source,mode,confirm_overwrite:overwrite,token:preview.token,state:preview.state,confirmed:true,
  },{headers:{'Idempotency-Key':key}})
  if (!record(data.data) || typeof data.data.task_id!=='string') throw Error('请在任务中心核对恢复状态')
  return data.data.task_id
}
