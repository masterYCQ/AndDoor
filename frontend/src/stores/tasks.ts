import { randomId } from "../utils/random-id";
import { computed, onScopeDispose, ref, shallowRef, watch } from 'vue'
import { defineStore } from 'pinia'
import { explain, type Site } from '../api/catalog'
import { listTasks, taskCommand, taskDetail, type TaskAction, type TaskStatus } from '../api/tasks'

const ACTIVE_MS = 1000
const IDLE_MS = 30000
const MERGE_MS = 180
const MAX_BACKOFF_MS = 60000

/** 全局只管理一份任务状态；关闭窗口不影响已提交的服务端任务。 */
export const useTasks = defineStore('tasks', () => {
  const page = ref(1)
  const kind = ref<''|import('../api/tasks').Task['kind']>('')
  const filter = ref<TaskStatus | ''>('')
  const origin = ref<import('../api/tasks').Task['origin'] | ''>('')
  const start = ref('')
  const end = ref('')
  const selected = ref('')
  const open = ref(false)
  const submitting = ref(false)
  const backupSubmitting = ref(false)
  let backupKey = ''
  const problem = ref('')
  const failure = ref('')
  const notice = ref('')
  const report = shallowRef<Awaited<ReturnType<typeof listTasks>>>()
  const detail = shallowRef<Awaited<ReturnType<typeof taskDetail>>>()
  const active = computed(() => report.value?.active ?? 0)
  let timer: number | undefined
  let request: AbortController | undefined
  let connected = false
  let dirty = false
  let errors = 0
  let attempt = {payload:'',key:''}
  const noticeId = ref('')
  const observed = new Map<string,string>()

  let scheduledAt = Infinity
  function schedule(delay: number) {
    if (document.hidden || !navigator.onLine) return
    // 快速导入会连续推送进度，保留最早刷新时刻，避免一直推迟到整批结束。
    const deadline = performance.now() + delay
    if (scheduledAt <= deadline) return
    window.clearTimeout(timer)
    scheduledAt = deadline
    timer = window.setTimeout(() => {
      scheduledAt = Infinity
      void refresh()
    },delay)
  }
  function notify() {
    if (request) dirty = true
    else schedule(MERGE_MS)
  }
  function connection(ready: boolean) {
    connected = ready
    notify()
  }
  async function refresh() {
    if (request) { dirty = true; return }
    if (document.hidden || !navigator.onLine) return
    const controller = request = new AbortController()
    const id = selected.value
    const previous = report.value
    dirty = false
    try {
      const [next, info] = await Promise.all([
        listTasks(page.value, filter.value, controller.signal, kind.value, {start:start.value, end:end.value, origin:origin.value}),
        id ? taskDetail(id,controller.signal) : Promise.resolve(undefined),
      ])
      if (controller.signal.aborted) return
      for (const job of info ? [...next.items,info] : next.items) {
        const prior = observed.get(job.id)
        if (prior && prior !== job.status && job.ended_at) {
          noticeId.value = job.id
          notice.value = `${job.kind === 'cover' ? '封面生成' : job.kind === 'restore' ? '恢复' : job.kind === 'backup' ? '备份' : job.kind === 'integrity' ? '文件核验' : job.kind === 'thumbnails' ? '缩略图重建' : job.kind === 'import' ? '导入' : job.kind === 'cleanup' ? '定期清理' : job.kind === 'migrate' ? '文件迁移' : '刷新'}任务结束：成功 ${job.succeeded} 项，失败 ${job.failed} 项`
        }
        observed.set(job.id,job.status)
      }
      if (observed.size > 200) {
        for (const key of observed.keys()) {
          if (!next.items.some(row => row.id===key) && key!==id) observed.delete(key)
        }
      }
      report.value = next
      detail.value = info
      failure.value = ''
      errors = 0
      if (previous && page.value > 1 && !next.items.length) page.value--
    } catch (e) {
      if (!controller.signal.aborted) {
        failure.value = explain(e)
        errors = Math.min(6,errors+1)
      }
    } finally {
      if (request === controller) {
        request = undefined
        if (dirty) schedule(MERGE_MS)
        else if (errors) schedule(Math.min(MAX_BACKOFF_MS, ACTIVE_MS * 2 ** errors))
        else if (!connected) schedule(active.value ? ACTIVE_MS : IDLE_MS)
      }
    }
  }
  function stop() {
    scheduledAt = Infinity
    window.clearTimeout(timer)
    request?.abort()
    request = undefined
  }
  function changeScope() {
    stop()
    detail.value = undefined
    schedule(0)
  }
  function visibility() {
    if (document.hidden || !navigator.onLine) stop()
    else notify()
  }
  /** 创建响应早于首次列表查询时，也要跟踪快速完成的任务。 */
  function track(id:string) {
    if (!observed.has(id)) observed.set(id,'queued')
    origin.value = kind.value = filter.value = start.value = end.value = ''
    page.value = 1
    selected.value = id
    open.value = true
    notify()
  }
  /** 多个入口共享提交状态，响应丢失时沿用同一个操作标识。 */
  async function startBackup() {
    if (backupSubmitting.value) return
    backupSubmitting.value = true
    try {
      backupKey ||= randomId()
      const id = await taskCommand(backupKey, { scope: 'full' })
      backupKey = ''
      track(id)
    } finally {
      backupSubmitting.value = false
    }
  }
  function viewNotice() {
    selected.value = noticeId.value
    notice.value = ''
    open.value = true
    notify()
  }
  async function send(input: Site[] | TaskAction, generate?: 'cover') {
    if (submitting.value) return
    const task = detail.value
    if (!Array.isArray(input) && !task) return
    const id = Array.isArray(input) ? undefined : task?.id
    const body = Array.isArray(input) ? {items:input.map(({id,version})=>({id,version})),generate} :
      {action:input,version:task?.version ?? 0}
    submitting.value = true
    problem.value = ''
    try {
      const payload = JSON.stringify([id,body])
      if (attempt.payload !== payload) attempt = {payload,key:randomId()}
      const result = await taskCommand(attempt.key,body,id)
      attempt = {payload:'',key:''}
      if (!id || input === 'retry' || input === 'recheck') {
        track(result)
      }
    } catch (e) {
      problem.value = explain(e)
      open.value = true
    } finally {
      submitting.value = false
      notify()
    }
  }
  watch([filter,kind,origin,start,end], () => {
    page.value = 1
    report.value = undefined
  })
  watch([page,filter,kind,origin,start,end,selected],changeScope)
  document.addEventListener('visibilitychange',visibility)
  window.addEventListener('online',visibility)
  window.addEventListener('offline',visibility)
  onScopeDispose(() => {
    stop()
    document.removeEventListener('visibilitychange',visibility)
    window.removeEventListener('online',visibility)
    window.removeEventListener('offline',visibility)
  })
  notify()
  return {open,page,kind,filter,origin,start,end,report,detail,selected,active,notice,problem,failure,submitting,send,notify,connection,track,viewNotice,backupSubmitting,startBackup}
})
