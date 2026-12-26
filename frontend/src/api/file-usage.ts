import { api } from './catalog'

export const purposes = { icon:'图标', upload:'上传封面', screenshot:'共享截图', library:'团队图标库', shared:'跨用途共用', unused:'未引用' }
const fields = ['objects','bytes','references','trash_references','trash_bytes','unused','unused_bytes','saved_bytes',
  'icon','icon_bytes','upload','upload_bytes','screenshot','screenshot_bytes','library','library_bytes','shared','shared_bytes'] as const
interface Entry { id:string; size:number; refs:number; trash:number }
type Usage = Record<typeof fields[number],number> & {largest:Entry[]; available_bytes:number|null; thumbnails:{items:number; bytes:number; limit:number}}
const count = (value:unknown): value is number => typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
function valid(value:unknown): value is Usage {
  if (!value || typeof value !== 'object' || !('largest' in value) || !Array.isArray(value.largest)) return false
  if (!('available_bytes' in value) || !(value.available_bytes === null || count(value.available_bytes))) return false
  if (!('thumbnails' in value)) return false
  const cache = value.thumbnails
  if (!cache || typeof cache !== 'object' || !('items' in cache) || !count(cache.items) ||
      !('bytes' in cache) || !count(cache.bytes) || !('limit' in cache) || !count(cache.limit) || cache.bytes > cache.limit) return false
  if (!fields.every(field => count(Reflect.get(value,field)))) return false
  const keys = Object.keys(purposes)
  for (const [total, suffix] of [['objects', ''], ['bytes', '_bytes']] as const) {
    const sum = keys.reduce((amount, key) => amount + Number(Reflect.get(value, key + suffix)), 0)
    if (sum !== Reflect.get(value, total)) return false
  }
  return value.largest.length <= 10 &&
    value.largest.every(row => row && typeof row.id === 'string' && /^[a-f0-9-]{36}$/.test(row.id) &&
      count(row.size) && count(row.refs) && count(row.trash) && row.trash <= row.refs)
}

/** 仅清除服务端缩略图缓存，不改动原始资源和浏览器个人数据。 */
export async function clearThumbnails() {
  const { data } = await api.delete<unknown>('/cache/thumbnails')
  if (!data || typeof data !== 'object' || !('code' in data) || data.code !== 'SUCCESS') {
    throw Error('无法确认缩略图缓存清理结果，请刷新占用')
  }
}

export interface UnusedPage { items: {id:string; size:number}[]; more:boolean; total:number; total_bytes:number }

function validPage(page: unknown): page is UnusedPage {
  if (!page || typeof page !== 'object' || !('more' in page) || typeof page.more !== 'boolean' ||
    !('total' in page) || !('total_bytes' in page) || !('items' in page) || !Array.isArray(page.items)) return false
  const total = page.total
  const totalBytes = page.total_bytes
  if (!count(total) || !count(totalBytes) || page.items.length > 20 || (page.more && page.items.length !== 20)) return false
  if (total < page.items.length || page.items.some(item =>
    !item || typeof item.id !== 'string' || !/^[a-f0-9-]{36}$/.test(item.id) || !count(item.size))) return false
  return page.items.every(item => item.size <= totalBytes) && totalBytes >= page.items.reduce((sum, item) => sum + item.size, 0)
}

/** 每次翻页重新查询当前引用，不使用上次预览作为清理授权。 */
export async function unusedImages(after: string | undefined, signal: AbortSignal) {
  const { data } = await api.get<{data:unknown}>('/files/unused', {params:{after}, signal})
  if (!validPage(data.data)) throw Error('无法核对未引用图片清单')
  return data.data
}

/** 显式运行服务端存储探针，不把报告缓存到浏览器。 */
export async function checkStorage(signal: AbortSignal) {
  const { data } = await api.get<{ data: unknown }>('/files/storage-check', { signal })
  const x = data.data
  if (!x || typeof x !== 'object' || !('storage_type' in x) ||
      (x.storage_type !== 'local' && x.storage_type !== 's3' && x.storage_type !== 'remote') ||
      !('free' in x) || !(x.free === null || count(x.free)) ||
      !['root_exists', 'layout_valid', 'readable', 'writable', 'cleanup'].every(key =>
        key in x && typeof Reflect.get(x, key) === 'boolean')) throw Error('存储检查结果异常')
  return {
    storage_type: x.storage_type,
    root_exists: Reflect.get(x, 'root_exists') === true,
    layout_valid: Reflect.get(x, 'layout_valid') === true,
    readable: Reflect.get(x, 'readable') === true,
    writable: Reflect.get(x, 'writable') === true,
    cleanup: Reflect.get(x, 'cleanup') === true,
    free: x.free,
  }
}

/** 被动读取文件登记信息，不触发扫描或清理。 */
export async function fileUsage(signal:AbortSignal) {
  const {data} = await api.get<{data:unknown}>('/files/usage',{signal})
  if (!valid(data.data)) throw Error('文件占用数据异常')
  return data.data
}
