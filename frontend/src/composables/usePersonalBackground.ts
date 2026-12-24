import { onMounted, onScopeDispose, ref } from 'vue'

const DATABASE = 'anydoor.personal.appearance'
const STORE = 'images'
const MAX_BYTES = 8 * 1024 * 1024
const MAX_PIXELS = 24_000_000
const MAX_EDGE = 2560
const STORAGE_TIMEOUT = 5000

/** 个人图片放在独立数据库中，避免清理目录快照时丢失。 */
function background(value?: Blob | null): Promise<Blob | undefined> {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open(DATABASE, 1)
    let stopped = false
    let transaction: IDBTransaction | undefined
    function fail() {
      stopped = true
      clearTimeout(timer)
      reject(new Error('个人背景存储不可用'))
    }
    const timer = window.setTimeout(() => {
      fail()
      try { transaction?.abort() } catch { /* 超时前事务可能已经关闭。 */ }
    }, STORAGE_TIMEOUT)
    request.onupgradeneeded = () => request.result.createObjectStore(STORE)
    request.onerror = request.onblocked = fail
    request.onsuccess = () => {
      const db = request.result
      try {
        if (stopped) return
        transaction = db.transaction(STORE, value === undefined ? 'readonly' : 'readwrite')
        transaction.onabort = fail
        const store = transaction.objectStore(STORE)
        const reading = value === undefined ? store.get('home') : undefined
        if (value === null) store.delete('home')
        else if (value) store.put(value, 'home')
        transaction.oncomplete = () => {
          clearTimeout(timer)
          const result: unknown = reading ? reading.result : value ?? undefined
          if (result === undefined || (result instanceof Blob && result.type === 'image/jpeg' && result.size <= MAX_BYTES)) resolve(result)
          else fail()
        }
      } catch { fail() } finally { db.close() }
    }
  })
}

/** 只保留位图首帧，缩放后重新编码，避免把原图元信息或动画写入偏好。 */
async function prepare(file: File) {
  if (!['image/jpeg','image/png','image/webp'].includes(file.type) || file.size > MAX_BYTES) {
    throw Error('请选择不超过 8 MiB 的 JPEG、PNG 或 WebP 图片。')
  }
  const bitmap = await createImageBitmap(file)
  try {
    if (bitmap.width * bitmap.height > MAX_PIXELS) throw Error('图片超过 2400 万像素。')
    const scale = Math.min(1, MAX_EDGE / Math.max(bitmap.width, bitmap.height))
    const canvas = document.createElement('canvas')
    canvas.width = Math.max(1, Math.round(bitmap.width * scale))
    canvas.height = Math.max(1, Math.round(bitmap.height * scale))
    const ctx = canvas.getContext('2d')
    if (!ctx) throw Error('浏览器无法处理图片。')
    ctx.fillStyle = '#fff'
    ctx.fillRect(0, 0, canvas.width, canvas.height)
    ctx.drawImage(bitmap, 0, 0, canvas.width, canvas.height)
    return await new Promise<Blob>((resolve, reject) => canvas.toBlob(blob => {
      if (blob && blob.size <= MAX_BYTES) resolve(blob)
      else reject(new Error('图片转换失败，请选择更小的图片。'))
    }, 'image/jpeg', 0.86))
  } finally { bitmap.close() }
}

/** 背景不上传；跨标签页只广播失效信号，不传递图片内容。 */
export function usePersonalBackground() {
  const image = ref('')
  const message = ref('')
  const busy = ref(false)
  let sequence = 0
  let disposed = false
  let channel: BroadcastChannel | undefined
  function apply(blob?: Blob) {
    const next = blob ? URL.createObjectURL(blob) : ''
    if (image.value) URL.revokeObjectURL(image.value)
    image.value = next
    const root = document.documentElement.style
    if (next) root.setProperty('--home-background', `url("${next}")`)
    else root.removeProperty('--home-background')
  }
  async function load() {
    const ticket = ++sequence
    try {
      const blob = await background()
      if (ticket === sequence && !disposed) apply(blob)
    } catch {
      if (ticket === sequence) message.value = '背景暂时无法读取，可重新选择图片。'
    }
  }
  async function save(file: File | null) {
    if (busy.value) return
    busy.value = true
    message.value = ''
    sequence++
    try {
      const next = file ? await prepare(file) : null
      if (disposed) return
      await background(next)
      if (disposed) return
      channel?.postMessage('updated')
      await load()
    } catch (e) {
      message.value = e instanceof Error && !(e instanceof DOMException) ? e.message : '无法保存背景，请检查图片或浏览器可用空间。'
    } finally { busy.value = false }
  }
  function pick(event: Event) {
    const input = event.target
    if (!(input instanceof HTMLInputElement)) return
    const file = input.files?.[0]
    input.value = ''
    if (file) void save(file)
  }
  onMounted(() => {
    try {
      channel = new BroadcastChannel(DATABASE)
      channel.onmessage = () => { if (!busy.value) void load() }
    } catch { channel = undefined } // 不支持跨标签通知时，下次打开页面再恢复。
    void load()
  })
  onScopeDispose(() => {
    disposed = true
    sequence++
    channel?.close()
    apply()
  })
  return { image, message, busy, pick, remove: () => save(null) }
}
