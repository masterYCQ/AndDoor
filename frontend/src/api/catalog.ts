import axios from 'axios'

export interface Site {
  id: string
  url: string
  name: string
  description: string
  category_id: string
  owner: string
  contact: string
  version: number
  deleted_at: string | null
}
export interface Category { id: string; name: string; builtin: number }
interface Page { items: Site[]; categories: Category[]; total: number; version: number }
const api = axios.create({baseURL:'/api/v1',timeout:10000})

/** 每批来自同一目录版本，避免混合并发写入前后的分页。 */
export async function loadCatalog(signal: AbortSignal): Promise<Page> {
  const fetchPage = async (page: number) => (await api.get<{data: Page}>('/catalog', {
    params: {page, page_size:200}, signal,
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

export type PreviewStatus = 'ready'|'invalid'|'duplicate'|'exists'|'trash'
export async function preview(urls: string[]) {
  return (await api.post<{data:{url:string;status:PreviewStatus}[]}>('/websites/preview',{urls})).data.data
}
export function duplicate(error:unknown) {
  return axios.isAxiosError(error) && ['WEBSITE_ALREADY_EXISTS','WEBSITE_IN_RECYCLE_BIN'].includes(error.response?.data?.code)
}

export function explain(error: unknown): string {
  if (axios.isAxiosError(error)) return error.response?.data?.message || '无法确认请求结果，请检查连接后重试'
  return error instanceof Error ? error.message : '操作失败'
}
