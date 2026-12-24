<script setup lang="ts">
import { onBeforeUnmount, reactive, ref, shallowRef } from 'vue'
import { explain } from '../api/catalog'
import { exportLogs, levels, modules, queryKinds, requestLogs, type Filters } from '../api/request-log'
import OperationLogs from './OperationLogs.vue'
import RuntimeLogs from './RuntimeLogs.vue'

const modal = ref<HTMLDialogElement>()
const auditOpen = ref(false)
const runtimeOpen = ref(false)
const auditRequestId = ref<string>()
const draft = reactive<Filters>({start:'',end:'',level:'',module:'',minimum_ms:0,keyword:'',slow_only:false})
let applied = {...draft}
const page = shallowRef<Awaited<ReturnType<typeof requestLogs>>>()
const cursors = ref<number[]>([])
const loading = ref(false)
const live = ref(false)
const error = ref('')
const date = new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Shanghai',dateStyle:'short',timeStyle:'medium'})
let request:AbortController | undefined
let timer:number | undefined
let failures = 0
const REFRESH_MS = 5000
function stop() {
  request?.abort()
  request = undefined
  window.clearTimeout(timer)
  loading.value = false
}
async function load() {
  stop()
  if (!modal.value?.open || document.hidden) return
  const controller = request = new AbortController()
  loading.value = true
  try {
    const result = await requestLogs(applied,cursors.value.at(-1),controller.signal)
    if (controller.signal.aborted) return
    page.value = result
    error.value = ''
    failures = 0
  } catch (cause) {
    if (controller.signal.aborted) return
    error.value = explain(cause)
    failures = Math.min(4,failures+1)
  } finally {
    if (request === controller) {
      loading.value = false
      if (live.value && !cursors.value.length) timer = window.setTimeout(load,REFRESH_MS*2**failures)
    }
  }
}
function apply() {
  cursors.value = []
  page.value = undefined
  applied = {...draft}
  void load()
}
function show() {
  modal.value?.showModal()
  document.addEventListener('visibilitychange',visibility)
  if (runtimeOpen.value) return
  apply()
}
function visibility() {
  if (auditOpen.value) return
  if (document.hidden) stop()
  else void load()
}
function showOperations(requestId?: string) {
  stop()
  runtimeOpen.value = false
  auditRequestId.value = requestId
  auditOpen.value = true
}
function showRequests() {
  auditOpen.value = false
  runtimeOpen.value = false
  void load()
}
function showRuntime() {
  stop()
  auditOpen.value = false
  page.value = undefined
  runtimeOpen.value = true
  live.value = false
}
function close() {
  stop()
  document.removeEventListener('visibilitychange',visibility)
  page.value = undefined
  error.value = draft.keyword = ''
  live.value = false
  auditOpen.value = false
  runtimeOpen.value = false
  auditRequestId.value = undefined
}
function navigate(older:boolean) {
  const sequence = page.value?.items.at(-1)?.sequence
  if (older && sequence) cursors.value.push(sequence)
  else cursors.value.pop()
  page.value = undefined
  void load()
}
onBeforeUnmount(close)
</script>

<template>
  <button @click="show">日志中心</button>
  <dialog ref="modal" aria-label="日志中心" @close="close">
    <div class="row"><h2>日志中心</h2><button @click="modal?.close()">关闭</button></div>
    <div class="actions" aria-label="日志类型">
      <button :aria-pressed="!auditOpen && !runtimeOpen" @click="showRequests">近期接口日志</button>
      <button :aria-pressed="auditOpen" @click="showOperations()">共享操作记录</button>
      <button :aria-pressed="runtimeOpen" @click="showRuntime">运行日志</button>
    </div>
    <OperationLogs v-if="auditOpen" :key="auditRequestId || 'all'" :request-id="auditRequestId" />
    <RuntimeLogs v-else-if="runtimeOpen" :active="runtimeOpen" />
    <template v-else>
    <p>仅显示当前进程启动以来的近期接口摘要。按北京时间筛选，耗时截至返回响应头。任务执行记录可在任务详情查看。</p>
    <form @submit.prevent="apply">
      <label>开始日期<input v-model="draft.start" type="date" :max="draft.end"></label>
      <label>结束日期<input v-model="draft.end" type="date" :min="draft.start"></label>
      <label>级别<select v-model="draft.level"><option value="">全部级别</option><option v-for="(v,k) in levels" :key="k" :value="k">{{ v }}</option></select></label>
      <label>模块<select v-model="draft.module"><option value="">全部模块</option><option v-for="(v,k) in modules" :key="k" :value="k">{{ v }}</option></select></label>
      <label>至少耗时（毫秒）<input v-model.number="draft.minimum_ms" min="0" max="86400000" type="number" required></label>
      <label>请求 ID、方法、路径模板、状态码或错误码<input v-model.trim="draft.keyword" type="search" maxlength="100"></label>
      <label><input v-model="draft.slow_only" type="checkbox">仅显示含慢查询的请求</label>
      <button class="primary">查询日志</button>
    </form>
    <label><input v-model="live" type="checkbox" @change="load">自动刷新最新一页</label>
    <p v-if="loading && !page" role="status">正在读取…</p>
    <p v-if="error" role="alert">{{ error }} <button @click="load">重试</button></p>
    <template v-if="page">
      <p>最近 {{ page.capacity }} 条内匹配 {{ page.total }} 条 · 第 {{ cursors.length+1 }} 页</p>
      <details v-if="page.errors.length"><summary>按接口、状态码和错误码汇总异常响应（前十）</summary>
        <p v-for="item in page.errors" :key="`${item.method}-${item.route}-${item.status}-${item.code}`">{{ item.status }} {{ item.code || '未记录错误码' }} · {{ item.method }} {{ item.route }} · {{ item.count }} 次</p>
      </details>
      <section v-if="page.slow_endpoints.length" class="slow-endpoints" aria-label="慢接口汇总">
        <p>慢接口汇总（响应耗时 ≥ {{ page.slow_request_ms }} ms，前十）</p>
        <ul>
          <li v-for="item in page.slow_endpoints" :key="`${item.method}-${item.route}`">{{ item.method }} {{ item.route }} · {{ item.count }} 次 · 最长 {{ item.max_ms }} ms · 平均 {{ item.avg_ms }} ms</li>
        </ul>
      </section>
      <div class="actions"><button :disabled="!cursors.length" @click="navigate(false)">上一页</button><button :disabled="!page.more" @click="navigate(true)">下一页</button>
        <button v-for="format in (['txt','json','csv'] as const)" :key="format" :disabled="!page.items.length" @click="exportLogs(page.items,format)">导出本页 {{ format.toUpperCase() }}</button>
      </div>
      <p v-if="!page.items.length">当前页没有匹配的接口记录。</p>
      <details v-for="item in page.items" :key="item.request_id">
        <summary>{{ date.format(Date.parse(item.time)) }} · {{ levels[item.level] }} {{ item.status }}{{ item.code ? ` ${item.code}` : '' }} · {{ item.method }} {{ item.route }} · {{ item.duration_ms }} ms</summary>
        <p>{{ modules[item.module] }} · 请求 ID <code>{{ item.request_id }}</code></p>
        <button v-if="item.status < 300 && item.method !== 'GET' && item.method !== 'HEAD'" @click="showOperations(item.request_id)">
          查询关联操作
        </button>
        <template v-if="Object.keys(item.slow_queries).length">
          <p>慢查询（单次游标执行 ≥ {{ page.slow_query_ms }} ms）</p>
          <ul>
            <template v-for="(timing, kind) in item.slow_queries" :key="kind">
              <li v-if="timing">{{ queryKinds[kind] }} · {{ timing.count }} 次 · 最长 {{ timing.max_ms }} ms</li>
            </template>
          </ul>
        </template>
      </details>
    </template>
    </template>
  </dialog>
</template>

<style scoped>
dialog { width:min(820px,94vw); overflow-wrap:anywhere }
form { grid-template-columns:repeat(auto-fit,minmax(min(100%,210px),1fr)); margin-block:var(--gap) }
form label { min-width:0 }
.actions { display:flex; flex-wrap:wrap; gap:8px }
summary { cursor:pointer; padding-block:12px; border-top:1px solid var(--line) }
p { margin-block:10px }
</style>
