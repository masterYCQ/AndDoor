import type { Category, PreviewStatus, Site } from '../api/catalog'
import { downloadWorkbook } from './workbook'
import type { ImportItem } from '../api/tasks'

export interface Candidate extends ImportItem {
  checked:boolean; type:string; reason:string; status:PreviewStatus
}
/** 历史批次导出所需的只读快照字段，与当前发现结果导出的前七列保持一致。 */
export interface HistoryExportRow {
  url:string; name:string; description:string; type:string; category:string; status:string; reason:string
  selected:boolean; result:{ status:string; message:string } | null
}
export interface HistoryExportRecord extends Omit<HistoryExportRow,'result'> {
  result_status:string; result_message:string
}

/** 发现结果提交快照：剔除预览阶段的无效或批内重复占位行。 */
export function snapshotRows(rows:Candidate[], groups:Category[]) {
  const names = new Map(groups.map(group=>[group.id,group.name]))
  return rows.flatMap(row=>{
    if (row.status!=='ready' && row.status!=='exists' && row.status!=='trash') return []
    return [{
      url:row.url, name:row.name, description:row.description, type:row.type, category_id:row.category_id,
      category:names.get(row.category_id)??'', status:row.status, reason:row.reason,
      owner:row.owner, contact:row.contact, selected:row.checked,
    }]
  })
}

const products = [
  {pattern:/\b(gitlab|gitea|github|jenkins|sonarqube)\b/i,type:'开发协作',labels:['开发工具','研发','开发','代码托管']},
  {pattern:/\b(grafana|prometheus|zabbix|kibana)\b/i,type:'监控运维',labels:['运维监控','运维','监控']},
  {pattern:/\b(confluence|wiki|bookstack|docusaurus)\b/i,type:'知识库',labels:['知识库','文档','学习资料']},
  {pattern:/\b(jira|redmine|zentao)\b|禅道/i,type:'项目管理',labels:['项目管理','团队协作','协作']},
]

/** 离线只使用清单文字与当前目录中明确的同主机分类，绝不访问目标地址。 */
export function recommend(url:string, name:string, description:string, groups:Category[], sites:Site[], custom?: {name:string; category_id:string}) {
  const fallback = groups.find(g=>g.builtin)?.id ?? ''
  const host = new URL(url).hostname
  const text = `${name} ${description}`
  const product = products.find(rule=>rule.pattern.test(`${host} ${text}`))
  const type = product?.type ?? '其他网站'
  if (custom && groups.some(group=>group.id===custom.category_id)) {
    return {type,category_id:custom.category_id,reason:`自定义规则 · ${custom.name}`}
  }
  const match = product && groups.find(g=>!g.builtin && [product.type,...product.labels].includes(g.name))
  if (match) return {type,category_id:match.id,reason:`内置产品识别 · ${type}`}
  const same = new Set(sites.filter(site=>!site.deleted_at && new URL(site.url).hostname===host && site.category_id!==fallback).map(site=>site.category_id))
  const existing = groups.find(group=>same.size===1 && same.has(group.id))
  if (existing) return {type,category_id:existing.id,reason:'同主机的在册网站使用同一分类'}
  const keyword = groups.filter(g=>!g.builtin && g.name.length>=2 && text.toLowerCase().includes(g.name.toLowerCase()))
  if (keyword.length===1) return {type,category_id:keyword[0].id,reason:`名称或描述包含「${keyword[0].name}」`}
  return {type,category_id:fallback,reason:'依据不足，建议未分类'}
}

/** TSV 支持从表格直接粘贴，拒绝多余列和超限内容，避免静默截断。 */
export function parseList(text:string) {
  const lines = text.split(/\r?\n/).filter(line=>line.trim())
  if (!lines.length || lines.length>100) throw Error('请提供 1 至 100 条结果')
  return lines.map((line,i)=>{
    const [url,name='',description='',extra] = line.split('\t').map(v=>v.trim())
    if (!url || url.length>4096 || name.length>160 || description.length>2000 || extra!==undefined) {
      throw Error(`第 ${i+1} 条格式或长度不正确`)
    }
    return {url,name,description}
  })
}

/** 导出前对表格公式起始字符和双引号进行转义。 */
export function exportResults(rows:Candidate[], format:'csv'|'json'|'xlsx', groups:Category[]) {
  const names = new Map(groups.map(group=>[group.id,group.name]))
  const records = rows.map(({url,name,description,type,category_id,status,reason})=>({
    url,name,description,type,category:names.get(category_id)??'',status,reason,
  }))
  if (format === 'xlsx') return downloadWorkbook('discovery',
    ['网址','名称','描述','类型','分类','状态','依据'], records.map(row => Object.values(row)))
  const quote = (value:string)=>`"${(/^\s*[=+@-]/.test(value)?"'":"")+value.replaceAll('"','""')}"`
  const data = format==='json' ? JSON.stringify(records,null,2) : '\uFEFF网址,名称,描述,类型,分类,状态,依据\r\n'+records.map(row=>Object.values(row).map(quote).join(',')).join('\r\n')
  const url = URL.createObjectURL(new Blob([data],{type:format==='json'?'application/json':'text/csv;charset=utf-8'}))
  const link = document.createElement('a')
  link.href=url
  link.download=`discovery.${format}`
  link.click()
  window.setTimeout(()=>URL.revokeObjectURL(url),1000)
}

/** 历史批次导出记录：保留提交时的收录状态、分类与依据，并附带逐条处理结果。 */
export function historyRecords(rows:HistoryExportRow[]):HistoryExportRecord[] {
  return rows.map(({url,name,description,type,category,status,reason,selected,result})=>({
    url,name,description,type,category,status,reason,selected,
    result_status:result?.status??'', result_message:result?.message??'',
  }))
}

/** 历史批次导出仅在本机生成 Excel/CSV/JSON，不调用任何服务端写接口。 */
export function exportHistory(rows:HistoryExportRow[], format:'csv'|'json'|'xlsx', name='discovery-history') {
  const records = historyRecords(rows)
  const headers = ['网址','名称','描述','类型','分类','状态','依据','已提交','处理状态','处理结果']
  const values = records.map(row=>[row.url,row.name,row.description,row.type,row.category,row.status,row.reason,
    row.selected?'是':'否',row.result_status,row.result_message])
  if (format === 'xlsx') return downloadWorkbook(name, headers, values)
  if (format === 'json') {
    const data = JSON.stringify(records, null, 2)
    const url = URL.createObjectURL(new Blob([data],{type:'application/json'}))
    const link = document.createElement('a')
    link.href=url
    link.download=`${name}.json`
    link.click()
    window.setTimeout(()=>URL.revokeObjectURL(url),1000)
    return
  }
  const quote = (value:string)=>`"${(/^\s*[=+@-]/.test(value)?"'":"")+value.replaceAll('"','""')}"`
  const data = '\uFEFF'+headers.join(',')+'\r\n'+values.map(row=>row.map(quote).join(',')).join('\r\n')
  const url = URL.createObjectURL(new Blob([data],{type:'text/csv;charset=utf-8'}))
  const link = document.createElement('a')
  link.href=url
  link.download=`${name}.csv`
  link.click()
  window.setTimeout(()=>URL.revokeObjectURL(url),1000)
}
