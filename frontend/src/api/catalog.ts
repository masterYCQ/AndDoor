import { randomId } from "../utils/random-id";
import axios from 'axios'
import { validRules, type Rule } from '../utils/classification'
import { validBrand } from '../utils/brand-image'
import { terms } from '../utils/search-text'

/** 只发送共享字段，未能取得同版本候选时保留完整本地检索。 */
export async function searchCandidates(text:string, version:number, signal:AbortSignal) {
  const shared=terms(text).filter(t=>t.field!=='fav')
  if(!shared.length || shared.length>16 || shared.some(t=>!t.value || t.value.length>256)) return
  try {
    const {data}=await api.post<{data:unknown}>('/catalog/search',{terms:shared},{signal,timeout:3000})
    const result=data.data
    if(result && typeof result==='object' && 'version' in result && result.version===version &&
       'ids' in result && Array.isArray(result.ids) && result.ids.every((id:unknown)=>typeof id==='string')) {
      return new Set<string>(result.ids)
    }
  } catch(error) {
    if(!axios.isAxiosError(error)) throw error
    // 网络中断或旧服务不支持时，仍可搜索已加载的目录。
    return undefined
  }
}
import {validState} from '../utils/catalog-cache'

export interface Site {
  pinyin: string
  initials: string
  id: string
  url: string
  name: string
  description: string
  category_id: string
  owner: string
  contact: string
  version: number
  deleted_at: string | null
  position: number
  pinned: 0 | 1
  visit_count: number
  updated_at: string
  icon: string
  cover?: string | null
  cover_image?: string | null
  cover_source?: 'upload' | 'screenshot' | null
}
export interface Category { id: string; name: string; builtin: number }
export interface CatalogState {generation:string; version:number; total:number; deleted:number; visits:number}
export interface Page { items: Site[]; categories: Category[]; total: number; version: number }
export const API_ROOT = '/api/v1'
export const api = axios.create({baseURL:API_ROOT,timeout:10000})

/** 全应用共享的目录失效通知入口。 */
export function openDirectoryEvents() {
  return new EventSource(`${API_ROOT}/events`)
}

/** 仅管理当前服务进程中可重建的分类和榜单，不操作浏览器存储。 */
export async function businessCache(action:'read'|'clear', signal:AbortSignal) {
  const {data}=await api.request<{data:unknown}>({
    url:'/cache', method:action==='clear'?'DELETE':'GET', signal,
  })
  const status=data.data
  if (!status || typeof status!=='object' || !('entries' in status) || !('bytes' in status) ||
      typeof status.entries!=='number' || !Number.isSafeInteger(status.entries) || status.entries<0 ||
      typeof status.bytes!=='number' || !Number.isSafeInteger(status.bytes) || status.bytes<0) {
    throw Error('服务端缓存状态异常')
  }
  return {entries:status.entries, bytes:status.bytes}
}

/** 访问次数更新独立于目录编辑版本。 */
export async function loadCatalogState(signal:AbortSignal):Promise<CatalogState> {
  const {data}=await api.get<{data:unknown}>('/catalog/state',{signal})
  if(!validState(data.data))throw Error('目录版本信息异常')
  return data.data
}

/** 每批来自同一目录版本，避免混合并发写入前后的分页。 */
export async function loadCatalog(signal: AbortSignal, deletedOnly=false): Promise<Page> {
  const fetchPage = async (page: number) => (await api.get<{data: Page}>('/catalog', {
    params: {page, page_size:200,deleted_only:deletedOnly||undefined}, signal,
  })).data.data
  const result = await fetchPage(1)
  for (let page=2; result.items.length < result.total; page++) {
    const next = await fetchPage(page)
    if (next.version !== result.version || !next.items.length) throw Error('目录已更新，请重新加载')
    result.items.push(...next.items)
  }
  return result
}

export async function save(method: 'post'|'put'|'delete', url: string, data: unknown, key: string) {
  await api.request({method,url,data,headers:{'Idempotency-Key':key}})
}

/** 新建共享一级分类，重试沿用同一幂等键；返回新分类编号。 */
export async function createCategory(name: string, key: string) {
  const { data } = await api.post<{ data: unknown }>('/categories', { name }, { headers: { 'Idempotency-Key': key } })
  const result = data.data
  if (!result || typeof result !== 'object' || !('id' in result) || typeof result.id !== 'string' || !result.id) {
    throw Error('无法确认新建分类结果')
  }
  return result.id
}

/** 当前页跳转时允许浏览器继续发送无请求体的访问记录，不阻塞导航。 */
export async function recordVisit(id: string) {
  await api.post(`/websites/${id}/visit`, undefined, {
    adapter: 'fetch',
    fetchOptions: { keepalive: true },
    headers: { 'Idempotency-Key': randomId() },
  })
}

export type PreviewStatus = 'ready'|'invalid'|'duplicate'|'exists'|'trash'
export async function preview(urls: string[]) {
  return (await api.post<{data:{url:string;status:PreviewStatus}[]}>('/websites/preview',{urls})).data.data
}
export interface InspectedSite { url: string; available: boolean; name: string; description: string; icon: string }
/** 只读获取待录入网址的公开信息；不可用或不在允许范围时返回空字段，由成员手动补充。 */
export async function inspectSite(url: string, signal?: AbortSignal): Promise<InspectedSite> {
  const {data} = await api.post<{data:unknown}>('/websites/inspect',{url},{signal})
  const row = data.data
  if (!row || typeof row !== 'object' || !('url' in row) || typeof row.url !== 'string' ||
      !('available' in row) || typeof row.available !== 'boolean' ||
      !('name' in row) || typeof row.name !== 'string' ||
      !('description' in row) || typeof row.description !== 'string' ||
      !('icon' in row) || typeof row.icon !== 'string') throw Error('网站信息格式异常')
  return {url: row.url, available: row.available, name: row.name, description: row.description, icon: row.icon}
}
/** 版本过期或分类已被移除时，补查目录供编辑者核对，不自动重放写入。 */
export function staleEdit(error: unknown) {
  return axios.isAxiosError(error) && error.response?.status === 409 &&
    ['VERSION_CONFLICT', 'CATEGORY_MISSING'].includes(error.response.data?.code)
}

export function duplicate(error:unknown) {
  return axios.isAxiosError(error) && ['WEBSITE_ALREADY_EXISTS','WEBSITE_IN_RECYCLE_BIN'].includes(error.response?.data?.code)
}

/** 仅当网址仍在回收站保留期内时提示成员前往回收站恢复，不自动恢复。 */
export function recycled(error: unknown) {
  return axios.isAxiosError(error) && error.response?.data?.code === 'WEBSITE_IN_RECYCLE_BIN'
}

/** 仅当网址已收录于正常目录时提供原条目入口，不覆盖原信息。 */
export function listed(error: unknown) {
  return axios.isAxiosError(error) && error.response?.data?.code === 'WEBSITE_ALREADY_EXISTS'
}

export function explain(error: unknown): string {
  if (axios.isAxiosError(error)) return error.response?.data?.message || '无法确认请求结果，请检查连接后重试'
  return error instanceof Error ? error.message : '操作失败'
}

function validCount(input: unknown): input is number {
  return typeof input === 'number' && Number.isSafeInteger(input) && input >= 0
}

/** 统计日由服务端确定，不依赖设备时区。 */
export async function loadOverview(signal: AbortSignal) {
  const {data} = await api.get<{data:unknown}>('/statistics/overview',{signal})
  const x = data.data
  if (!x || typeof x !== 'object' || !('day' in x) || typeof x.day !== 'string' || !/^\d{4}-\d\d-\d\d$/.test(x.day) ||
      !('today' in x) || !validCount(x.today) || !('yesterday' in x) || !validCount(x.yesterday) ||
      !('week' in x) || !validCount(x.week) || !('month' in x) || !validCount(x.month) ||
      !('total' in x) || !validCount(x.total)) throw Error('统计概览数据异常')
  return {day:x.day, today:x.today, yesterday:x.yesterday, week:x.week, month:x.month, total:x.total}
}

/** 每日趋势和上一周期必须完整，拒绝部分数据导致的虚假零值。 */
export async function loadTrend(params:{start:string;end:string;category?:string;website?:string;growth?:boolean;hourly?:boolean;all_history?:boolean}, signal:AbortSignal) {
  const {data} = await api.get<{data:unknown}>('/statistics/trend',{params,signal})
  const x = data.data
  const start = params.all_history && x && typeof x === 'object' && 'start' in x ? x.start : params.start
  if (typeof start !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(start) || start < '1970-01-01' || start > params.end) throw Error('统计起点异常')
  const days = (Date.parse(params.end)-Date.parse(start))/86400000+1
  const counts = (a:unknown, size:number): a is number[] => Array.isArray(a) && a.length===size && a.every(validCount)
  const matrix = (a:unknown): a is number[][] => Array.isArray(a) && a.length===7 && a.every(row=>counts(row,24))
  if (!x || typeof x!=='object' || !('start' in x) || x.start!==start || !('end' in x) || x.end!==params.end ||
      !('daily' in x) || !counts(x.daily,days) || !('previous' in x) || !counts(x.previous,days) ||
      !('heat' in x) || !matrix(x.heat)) throw Error('统计趋势数据异常')
  const growth: {id:string;current:number;previous:number}[] = []
  if (params.growth && !params.website) {
    if (!('growth' in x) || !Array.isArray(x.growth) || x.growth.length > 10) throw Error('增长排行异常')
    for (const row of x.growth) {
      if (!row || typeof row.id !== 'string' || !row.id || !validCount(row.current) ||
          !validCount(row.previous) || row.current <= row.previous || growth.some(r => r.id === row.id)) {
        throw Error('增长排行异常')
      }
      growth.push({id:row.id,current:row.current,previous:row.previous})
    }
  }
  let hours: {current:number[]; previous:number[]} | undefined
  if (params.hourly) {
    const matchesDays = (values:unknown, totals:number[]): values is number[] =>
      counts(values, days * 24) && totals.every((total, index) =>
        values.slice(index * 24, (index + 1) * 24).reduce((sum, count) => sum + count, 0) === total)
    if (!('hourly' in x) || !matchesDays(x.hourly, x.daily) ||
        !('previous_hourly' in x) || !matchesDays(x.previous_hourly, x.previous)) {
      throw Error('小时明细与每日访问量不一致')
    }
    hours = {current:x.hourly, previous:x.previous_hourly}
  }
  return {start, daily:x.daily, previous:x.previous, heat:x.heat, growth, hours}
}

export interface SharedSettings {
  classification_rules: Rule[]
  logo: string
  favicon: string
  name: string
  english_name: string
  description: string
  footer: string
  popular_limit: number
  visit_interval: number
  inactive_days: number
  retention_days: number
}

function isSettings(value: unknown): value is SharedSettings {
  if (!value || typeof value !== 'object') return false
  const numberIn = (n: unknown, max: number) => typeof n === 'number' && Number.isInteger(n) && n >= 1 && n <= max
  return 'name' in value && typeof value.name === 'string' && !!value.name.trim() &&
    'english_name' in value && typeof value.english_name === 'string' && !!value.english_name.trim() &&
    'description' in value && typeof value.description === 'string' && 'footer' in value && typeof value.footer === 'string' &&
    'classification_rules' in value && validRules(value.classification_rules) &&
    'logo' in value && validBrand(value.logo, 'logo') && 'favicon' in value && validBrand(value.favicon, 'favicon') &&
    'popular_limit' in value && numberIn(value.popular_limit,50) &&
    'visit_interval' in value && numberIn(value.visit_interval,3600) &&
    'inactive_days' in value && numberIn(value.inactive_days,3650) &&
    'retention_days' in value && numberIn(value.retention_days,3650)
}

/** 只读取共享业务选项，不包含部署凭据或个人设置。 */
export async function readSettings(signal: AbortSignal) {
  const {data} = await api.get<{data:unknown}>('/settings',{signal})
  const row = data.data
  if (!row || typeof row !== 'object' || !('version' in row) || typeof row.version !== 'number' ||
      !Number.isSafeInteger(row.version) || row.version < 1 || !('settings' in row) || !isSettings(row.settings) ||
      !('defaults' in row) || !isSettings(row.defaults)) throw Error('全局设置格式异常')
  return {version:row.version, settings:row.settings, defaults:row.defaults}
}

export const periods = {today:'今日','7d':'近 7 天','30d':'近 30 天',all:'全部历史'} as const
export type Period = keyof typeof periods
export interface PopularItem {id:string; visits:number; last_visit:string}

/** 校验统计周期与榜单字段，避免错误数据混入共享目录。 */
export async function loadPopular(period:Period,signal:AbortSignal):Promise<PopularItem[]> {
  const {data} = await api.get<unknown>('/websites/popular',{params:{period},signal})
  const invalid = new Error('团队热门数据异常')
  if(!data || typeof data!=='object' || !('data' in data)) throw invalid
  const report=data.data
  if(!report || typeof report!=='object' || !('period' in report) || report.period!==period ||
     !('items' in report) || !Array.isArray(report.items) || report.items.length>50) throw invalid
  return rankingRows(report.items)
}

/** 日历按所选自然日及共享筛选维度查询，不传递任何个人记录。 */
export async function loadDayRanking(params:{day:string;category?:string;website?:string},signal:AbortSignal) {
  const {data} = await api.get<{data:unknown}>('/statistics/day-ranking',{params,signal})
  const result = data.data
  if(!result || typeof result!=='object' || !('day' in result) || result.day!==params.day ||
     !('items' in result) || !Array.isArray(result.items) || result.items.length>10) throw Error('当日排行数据异常')
  return rankingRows(result.items)
}

function rankingRows(items:unknown[]):PopularItem[] {
  const invalid = new Error('排行数据异常')
  return items.map((row:unknown)=>{
    if(!row || typeof row!=='object' || !('id' in row) || typeof row.id!=='string' ||
      !('visits' in row) || typeof row.visits!=='number' || !Number.isSafeInteger(row.visits) || row.visits<1 ||
      !('last_visit' in row) || typeof row.last_visit!=='string' || !Number.isFinite(Date.parse(row.last_visit))) throw invalid
    return {id:row.id,visits:row.visits,last_visit:row.last_visit}
  })
}

/** 只下载公开的到期标识，个人收藏和访问记录始终留在浏览器。 */
export async function confirmedExpired(missing:Set<string>,signal:AbortSignal) {
  const expired=new Set<string>()
  let after:string|undefined
  while(expired.size<missing.size){
    const response=await api.get<{data:unknown}>('/recycle-bin/expired',{params:{after},signal})
    const data:unknown=response.data.data
    if(!data || typeof data!=='object' || !('ids' in data) || !Array.isArray(data.ids) ||
      !('next' in data) || data.ids.length>200 || data.ids.some(id=>typeof id!=='string')) throw Error('到期列表异常')
    for(const id of data.ids) if(missing.has(id)) expired.add(id)
    if(data.next===null) break
    if(typeof data.next!=='string' || data.next!==(data.ids.at(-1)) || data.next<=(after??'')) throw Error('到期分页异常')
    after=data.next
  }
  return expired
}
