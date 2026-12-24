import { api } from './catalog'

/** 直接传输 ZIP，不提交本机文件路径。 */
export async function uploadPackage(file:File, key:string, signal:AbortSignal, progress:(percent:number)=>void) {
  const {data} = await api.post<{data:unknown}>('/backups/upload',file,{
    headers:{'Content-Type':'application/zip','Idempotency-Key':key}, signal, timeout:300000,
    onUploadProgress:event=>progress(Math.min(100,Math.floor(100*event.loaded/file.size))),
  })
  const result = data.data
  if (!result || typeof result !== 'object' || !('task_id' in result) || typeof result.task_id !== 'string') {
    throw Error('请重新核对备份清单')
  }
  return result.task_id
}
