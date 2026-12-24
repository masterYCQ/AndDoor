import { api, type Site } from './catalog'

/** 只传送已预览的裁剪结果，截图须在客户端得到二次确认。 */
export async function uploadCover(site:Site, image:Blob, source:'upload'|'screenshot', key:string) {
  const response = await api.put<{data?:{id?:unknown}}>(`/websites/${encodeURIComponent(site.id)}/cover-image`, image, {
    params:{version:site.version, source, confirmed:true},
    headers:{'Idempotency-Key':key, 'Content-Type':'application/octet-stream'}, timeout:25000,
  })
  if (response.data.data?.id !== site.id) throw Error('请重新核对网站封面')
}

/** 以网站版本保护手动图标，同一张图重试复用操作键。 */
export async function uploadIcon(site: Site, file: File, key: string, crop?: {x:number; y:number; zoom:number}) {
  const response = await api.put<{data?:{id?:unknown}}>(`/websites/${encodeURIComponent(site.id)}/icon`, file, {
    params: { version: site.version, ...crop }, headers: { 'Idempotency-Key': key, 'Content-Type': 'application/octet-stream' },
    timeout: 25000,
  })
  if (response.data.data?.id !== site.id) throw Error('请重新核对网站图标')
}
