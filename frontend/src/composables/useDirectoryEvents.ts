import { onMounted, onUnmounted, ref, watch, type Ref } from 'vue'
import { openDirectoryEvents } from '../api/catalog'
import { useTasks } from '../stores/tasks'

const POLL_MS = 30_000
const HEARTBEAT_LIMIT_MS = 45_000
const RETRY_MIN_MS = 1_000
const RETRY_MAX_MS = 60_000
const MERGE_MS = 200

function readSequence(event: Event, resource = 'catalog') {
  if (!(event instanceof MessageEvent) || typeof event.data !== 'string') return -1
  try {
    const value: unknown = JSON.parse(event.data)
    if (value && typeof value === 'object' && 'schema' in value && value.schema === 1 &&
        'resource' in value && value.resource === resource && 'sequence' in value &&
        typeof value.sequence === 'number' && Number.isSafeInteger(value.sequence)) return value.sequence
  } catch {
    // 畸形事件不能证明数据已同步，由调用方切换到摘要补偿。
    return -1
  }
  return -1
}

/** 根组件独占连接。推送只提示核对摘要，不能直接覆盖目录或编辑草稿。 */
export function useDirectoryEvents(
  busy: Ref<boolean>,
  reconcile: (signal: AbortSignal) => Promise<boolean>,
) {
  const tasks = useTasks()
  const status = ref('正在连接实时同步…')
  // 离线期间立即冻结编辑；网络恢复事件本身并不代表目录已核对成功。
  const needsVerification = ref(!navigator.onLine)
  let source: EventSource | undefined
  let pending: AbortController | undefined
  let poll: number | undefined
  let reconnect: number | undefined
  let watchdog: number | undefined
  let merge: number | undefined
  let delay = RETRY_MIN_MS
  let ready = false
  let dirty = false
  let active = false

  function degrade() {
    tasks.connection(false)
    status.value = '实时同步暂不可用，正在定期检查目录'
    if (poll === undefined) poll = window.setInterval(schedule, POLL_MS)
  }

  // 合并连续写入；正在同步期间到达的通知保留到下一轮。
  function schedule() {
    if (!active) return
    dirty = true
    if (!busy.value && !pending && merge === undefined) {
      merge = window.setTimeout(check, MERGE_MS)
    }
  }

  async function check() {
    merge = undefined
    if (!active || busy.value || pending) return
    dirty = false
    const controller = new AbortController()
    pending = controller
    try {
      const synced = await reconcile(controller.signal)
      if (controller.signal.aborted) return
      if (synced && navigator.onLine && !dirty) needsVerification.value = false
      if (!synced) degrade()
      else if (ready && !dirty) {
        window.clearInterval(poll)
        poll = undefined
        if (status.value) tasks.connection(true)
        status.value = ''
        delay = RETRY_MIN_MS
      }
    } catch {
      if (!controller.signal.aborted) degrade()
    } finally {
      if (pending === controller) {
        pending = undefined
        if (dirty) schedule()
      }
    }
  }

  function disconnect() {
    ready = false
    source?.close()
    source = undefined
    window.clearTimeout(watchdog)
  }

  function retry() {
    disconnect()
    if (!active) return
    degrade()
    window.clearTimeout(reconnect)
    reconnect = window.setTimeout(connect, delay)
    delay = Math.min(delay * 2, RETRY_MAX_MS)
  }

  function connect() {
    if (!active || source) return
    if (typeof EventSource === 'undefined') {
      degrade()
      return
    }
    try {
      const stream = source = openDirectoryEvents()
      let sequence = -1
      function heartbeat() {
        if (source !== stream) return
        window.clearTimeout(watchdog)
        watchdog = window.setTimeout(retry, HEARTBEAT_LIMIT_MS)
      }
      heartbeat()
      stream.addEventListener('heartbeat', heartbeat)
      stream.addEventListener('ready', event => {
        if (source !== stream) return
        heartbeat()
        sequence = readSequence(event)
        if (sequence < 0) return retry()
        ready = true
        tasks.notify()
        schedule()
      })
      let taskSequence = -1
      stream.addEventListener('task.progress', event => {
        if (source !== stream || !ready) return
        heartbeat()
        const next = readSequence(event, 'tasks')
        if (next < 0) return retry()
        if (next <= taskSequence) return
        taskSequence = next
        tasks.notify()
      })
      stream.addEventListener('catalog.changed', event => {
        if (source !== stream || !ready) return
        heartbeat()
        const next = readSequence(event)
        if (next < 0) return retry()
        if (next <= sequence) return
        sequence = next
        schedule()
      })
      stream.onerror = () => { if (source === stream) retry() }
    } catch {
      retry()
    }
  }

  function pause() {
    active = false
    disconnect()
    pending?.abort()
    pending = undefined
    window.clearTimeout(merge)
    window.clearTimeout(reconnect)
    window.clearInterval(poll)
    merge = poll = reconnect = undefined
  }

  function resume() {
    if (!navigator.onLine) {
      needsVerification.value = true
      pause()
      status.value = '网络已断开，联网后将重新同步'
      return
    }
    if (document.hidden) return pause()
    active = true
    connect()
    schedule()
  }

  watch(busy, loading => { if (!loading && dirty) schedule() })
  const triggers = ['focus', 'online', 'offline', 'pageshow'] as const
  onMounted(() => {
    document.addEventListener('visibilitychange', resume)
    for (const name of triggers) window.addEventListener(name, resume)
    window.addEventListener('pagehide', pause)
    resume()
  })
  onUnmounted(() => {
    pause()
    document.removeEventListener('visibilitychange', resume)
    for (const name of triggers) window.removeEventListener(name, resume)
    window.removeEventListener('pagehide', pause)
  })
  return { status, needsVerification }
}
