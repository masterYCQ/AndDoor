import { randomId } from "./random-id";
import type { Candidate } from './discovery'

const KEY = 'anydoor.discovery.drafts.v1'
const LIMIT = 10
interface Draft { id:string; name:string; saved:string; rows:Candidate[] }
const record = (value:unknown):value is Record<string,unknown>=>!!value && typeof value==='object' && !Array.isArray(value)
function validRow(row:unknown):row is Candidate {
  if (!record(row) || typeof row.checked!=='boolean' || typeof row.url!=='string' ||
      !['ready','exists','trash'].includes(String(row.status))) return false
  const limits = {name:160,description:2000,category_id:36,owner:100,contact:200,url:4096,type:60,reason:240}
  for (const [key,max] of Object.entries(limits)) {
    const value = row[key]
    if (typeof value!=='string' || value.length>max) return false
  }
  try {
    const address = new URL(row.url)
    return ['http:','https:'].includes(address.protocol) && !address.username && !address.password
  } catch { return false }
}
function valid(value:unknown):value is Draft {
  return record(value) && typeof value.id==='string' && typeof value.name==='string' && value.name.length<=80 &&
    typeof value.saved==='string' && Number.isFinite(Date.parse(value.saved)) && Array.isArray(value.rows) &&
    value.rows.length>0 && value.rows.length<=100 && value.rows.every(validRow)
}
/** 仅保存成员主动选择的本机草稿，读取失败时禁止用空数组覆盖旧记录。 */
export function readDrafts():Draft[] {
  const data:unknown = JSON.parse(localStorage.getItem(KEY) ?? '[]')
  if (!Array.isArray(data) || !data.every(valid)) throw Error('草稿格式异常，已保留原数据')
  return data
}
/** 创建独立快照，不覆盖历史版本或自动淘汰旧草稿。 */
export function storeDraft(name:string, rows:Candidate[]) {
  const drafts = readDrafts()
  if (drafts.length>=LIMIT) throw Error('本机最多保存 10 份草稿，请先移除不需要的草稿')
  const item = {id:randomId(),name:name.trim(),saved:new Date().toISOString(),rows}
  if (!valid(item)) throw Error('请核对草稿字段和网址')
  localStorage.setItem(KEY,JSON.stringify([item,...drafts]))
}
/** 仅删除成员明确选择的本机快照。 */
export function removeDraft(id:string) {
  const drafts = readDrafts()
  localStorage.setItem(KEY,JSON.stringify(drafts.filter(draft=>draft.id!==id)))
}
