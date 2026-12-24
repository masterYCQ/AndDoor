<script setup lang="ts">
import { randomId } from '../utils/random-id'
import { computed, onBeforeUnmount, reactive, ref, shallowRef, watch } from 'vue'
import { explain } from '../api/catalog'
import {
  exportRuntimeLogs, maintainRuntimeLog, runtimeCompressions, runtimeLevels, runtimeLogPolicy,
  runtimeLogs, runtimeModules, runtimeRotations, saveRuntimeLogPolicy,
  type RuntimeFilters, type RuntimePage, type RuntimePolicy, type RuntimeView,
} from '../api/runtime-log'

const props = defineProps<{ active: boolean }>()
const draft = reactive<RuntimeFilters>({
  start: '', end: '', level: '', module: '', keyword: '', request_id: '', task_id: '', page_size: 50,
})
let applied: RuntimeFilters = { ...draft }
const pageNumber = ref(1)
const page = shallowRef<RuntimePage>()
const view = shallowRef<RuntimeView>()
const loading = ref(false)
const error = ref('')
const notice = ref('')
const policyDraft = reactive<Omit<RuntimePolicy, 'version'>>({
  level: 'INFO', rotation: 'size', max_size_mb: 20, retention_days: 14, compression: 'zip',
})
const policyError = ref('')
const policyNotice = ref('')
const policyBusy = ref(false)
const confirmPolicy = ref(false)
let policyAttempt = { body: '', key: '' }
const maintainBusy = ref(false)
const maintainError = ref('')
let maintainAttempt = { body: '', key: '' }
const date = new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', dateStyle: 'short', timeStyle: 'medium' })
const bytes = (value: number) => `${value.toLocaleString('zh-CN')} 字节`
const pages = computed(() => Math.max(1, Math.ceil((page.value?.total ?? 0) / (page.value?.page_size ?? 50))))
const policyChanged = computed(() => {
  const saved = view.value?.policy
  return !!saved && (Object.keys(policyDraft) as (keyof typeof policyDraft)[]).some(key => policyDraft[key] !== saved[key])
})
const policyValid = computed(() => Number.isInteger(policyDraft.max_size_mb) && policyDraft.max_size_mb >= 1 &&
  policyDraft.max_size_mb <= 1024 && Number.isInteger(policyDraft.retention_days) && policyDraft.retention_days >= 1 &&
  policyDraft.retention_days <= 365 && ['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'].includes(policyDraft.level))
let active: AbortController | undefined
let policyController: AbortController | undefined

function stop() {
  active?.abort()
  active = undefined
  policyController?.abort()
  policyController = undefined
  loading.value = false
}

async function load() {
  if (!props.active) return
  active?.abort()
  const controller = active = new AbortController()
  loading.value = true
  error.value = ''
  try {
    const result = await runtimeLogs(applied, pageNumber.value, controller.signal)
    if (controller.signal.aborted) return
    page.value = result
    if (!view.value) view.value = { policy: result.policy, defaults: result.policy, state: result.storage.state, message: result.storage.message }
    else view.value = { ...view.value, policy: result.policy, state: result.storage.state, message: result.storage.message }
  } catch (cause) {
    if (!controller.signal.aborted) error.value = explain(cause)
  } finally {
    if (active === controller) loading.value = false
  }
}

async function loadPolicy() {
  policyController?.abort()
  const controller = policyController = new AbortController()
  try {
    const result = await runtimeLogPolicy(controller.signal)
    if (controller.signal.aborted) return
    view.value = result
    syncDraft()
  } catch (cause) {
    if (!controller.signal.aborted) policyError.value = explain(cause)
  }
}

function syncDraft() {
  const saved = view.value?.policy
  if (!saved) return
  policyDraft.level = saved.level
  policyDraft.rotation = saved.rotation
  policyDraft.max_size_mb = saved.max_size_mb
  policyDraft.retention_days = saved.retention_days
  policyDraft.compression = saved.compression
  policyError.value = ''
  confirmPolicy.value = false
}

function apply() {
  pageNumber.value = 1
  applied = { ...draft }
  void load()
}

function go(pageTo: number) {
  if (pageTo < 1 || pageTo > pages.value) return
  pageNumber.value = pageTo
  void load()
}

async function savePolicy() {
  const saved = view.value?.policy
  if (!saved || !policyChanged.value || !policyValid.value || policyBusy.value) return
  if (!confirmPolicy.value) {
    confirmPolicy.value = true
    return
  }
  policyBusy.value = true
  policyError.value = ''
  policyNotice.value = ''
  const change = { version: saved.version, ...policyDraft }
  try {
    const body = JSON.stringify(change)
    if (policyAttempt.body !== body) policyAttempt = { body, key: randomId() }
    const version = await saveRuntimeLogPolicy(change, policyAttempt.key)
    policyAttempt = { body: '', key: '' }
    confirmPolicy.value = false
    policyNotice.value = `运行日志策略已保存并立即生效（版本 ${version}）。`
    if (view.value) view.value = { ...view.value, policy: { version, ...policyDraft } }
    await load()
  } catch (cause) {
    policyError.value = explain(cause)
    const message = explain(cause)
    if (message.includes('已变化')) await loadPolicy()
  } finally {
    policyBusy.value = false
  }
}

async function maintain(action: 'rotate' | 'cleanup') {
  if (maintainBusy.value) return
  maintainBusy.value = true
  maintainError.value = ''
  notice.value = ''
  try {
    const body = JSON.stringify(action)
    if (maintainAttempt.body !== body) maintainAttempt = { body, key: randomId() }
    const result = await maintainRuntimeLog(action, maintainAttempt.key)
    maintainAttempt = { body: '', key: '' }
    notice.value = action === 'rotate'
      ? `已轮转当前日志${result.storage.archives ? `，现有 ${result.storage.archives} 个归档` : ''}。`
      : `已清理 ${result.deleted} 个过期归档，释放 ${bytes(result.freed_bytes)}。`
    await load()
  } catch (cause) {
    maintainError.value = explain(cause)
  } finally {
    maintainBusy.value = false
  }
}

function reset() {
  stop()
  page.value = undefined
  view.value = undefined
  error.value = policyError.value = policyNotice.value = notice.value = maintainError.value = ''
  policyNotice.value = ''
  confirmPolicy.value = false
  pageNumber.value = 1
  draft.start = draft.end = draft.level = draft.module = draft.keyword = draft.request_id = draft.task_id = ''
  applied = { ...draft }
}

watch(() => props.active, visible => {
  if (visible) {
    void loadPolicy()
    void load()
  } else {
    reset()
  }
}, { immediate: true })
watch([() => draft.start, () => draft.end], ([start, end]) => {
  if (start && end && start > end) draft.end = start
})
onBeforeUnmount(reset)
</script>

<template>
  <section v-if="active" aria-label="运行日志">
    <form @submit.prevent="apply">
      <label>开始日期<input v-model="draft.start" type="date" :max="draft.end"></label>
      <label>结束日期<input v-model="draft.end" type="date" :min="draft.start"></label>
      <label>级别
        <select v-model="draft.level"><option value="">全部级别</option>
          <option v-for="(label, key) in runtimeLevels" :key="key" :value="key">{{ label }}</option></select>
      </label>
      <label>模块
        <select v-model="draft.module"><option value="">全部模块</option>
          <option v-for="(label, key) in runtimeModules" :key="key" :value="key">{{ label }}</option></select>
      </label>
      <label>关键词（消息、事件或错误类型）<input v-model.trim="draft.keyword" type="search" maxlength="100"></label>
      <label>请求 ID<input v-model.trim="draft.request_id" maxlength="36" placeholder="UUID"></label>
      <label>任务 ID<input v-model.trim="draft.task_id" maxlength="36" placeholder="UUID"></label>
      <label>每页条数
        <select v-model.number="draft.page_size"><option :value="20">20</option><option :value="50">50</option><option :value="100">100</option></select>
      </label>
      <button class="primary" :disabled="loading">查询运行日志</button>
    </form>

    <section v-if="view" aria-label="运行日志策略" class="policy">
      <h3>日志运行策略</h3>
      <p>当前等级 {{ runtimeLevels[view.policy.level.toLowerCase() as keyof typeof runtimeLevels] }}（{{ view.policy.level }}）· {{ runtimeRotations[view.policy.rotation] }}{{ view.policy.rotation === 'size' ? ` ${view.policy.max_size_mb} MB` : '' }} · 保留 {{ view.policy.retention_days }} 天 · {{ runtimeCompressions[view.policy.compression] }}。</p>
      <p v-if="view.state === 'degraded'" role="alert">日志存储降级：{{ view.message || '日志目录不可写或不可读' }}。已写入控制台的记录可能未持久化。</p>
      <label>日志等级
        <select v-model="policyDraft.level" :disabled="policyBusy" @change="confirmPolicy = false">
          <option v-for="(label, key) in { DEBUG: '调试 DEBUG', INFO: '信息 INFO', WARNING: '警告 WARNING', ERROR: '错误 ERROR', CRITICAL: '严重 CRITICAL' }" :key="key" :value="key">{{ label }}</option>
        </select>
      </label>
      <label>轮转方式
        <select v-model="policyDraft.rotation" :disabled="policyBusy" @change="confirmPolicy = false">
          <option v-for="(label, key) in runtimeRotations" :key="key" :value="key">{{ label }}</option>
        </select>
      </label>
      <label>单文件上限（MB，按大小轮转时生效）
        <input v-model.number="policyDraft.max_size_mb" type="number" min="1" max="1024" :disabled="policyBusy || policyDraft.rotation !== 'size'" @input="confirmPolicy = false">
      </label>
      <label>归档保留天数
        <input v-model.number="policyDraft.retention_days" type="number" min="1" max="365" :disabled="policyBusy" @input="confirmPolicy = false">
      </label>
      <label>归档压缩
        <select v-model="policyDraft.compression" :disabled="policyBusy" @change="confirmPolicy = false">
          <option v-for="(label, key) in runtimeCompressions" :key="key" :value="key">{{ label }}</option>
        </select>
      </label>
      <p>部署默认：{{ view.defaults.level }} · {{ runtimeRotations[view.defaults.rotation] }}{{ view.defaults.rotation === 'size' ? ` ${view.defaults.max_size_mb} MB` : '' }} · 保留 {{ view.defaults.retention_days }} 天 · {{ runtimeCompressions[view.defaults.compression] }}。调高等级不会关闭脱敏。</p>
      <button v-if="confirmPolicy" type="button" :disabled="policyBusy || !policyValid" @click="savePolicy">{{ policyBusy ? '正在保存…' : '确认保存全员运行日志策略' }}</button>
      <template v-else>
        <button type="button" :disabled="!policyChanged || !policyValid || policyBusy" @click="savePolicy">保存运行日志策略</button>
        <button type="button" :disabled="policyBusy || !policyChanged" @click="syncDraft">放弃草稿</button>
      </template>
      <p v-if="policyError" role="alert">{{ policyError }} <button type="button" @click="loadPolicy">重新核对策略</button></p>
      <p v-if="policyNotice" role="status">{{ policyNotice }}</p>
    </section>

    <p v-if="error" role="alert">{{ error }} <button @click="load">重试</button></p>
    <p v-else-if="loading && !page" role="status">正在读取运行日志…</p>
    <template v-if="page && view">
      <section aria-label="日志空间占用" class="storage">
        <h3>日志空间占用</h3>
        <p>共 {{ bytes(page.storage.total_bytes) }}，{{ page.storage.files }} 个文件（当前 {{ bytes(page.storage.active_bytes) }}，归档 {{ page.storage.archives }} 个共 {{ bytes(page.storage.archive_bytes) }}）。</p>
        <p v-if="page.storage.oldest_archive">最早归档 {{ date.format(Date.parse(page.storage.oldest_archive)) }}（北京时间）。</p>
        <div class="actions">
          <button type="button" :disabled="maintainBusy" @click="maintain('rotate')">立即轮转并压缩当前日志</button>
          <button type="button" :disabled="maintainBusy" @click="maintain('cleanup')">清理超过保留期的归档</button>
        </div>
        <p v-if="maintainError" role="alert">{{ maintainError }}</p>
        <p v-if="notice" role="status">{{ notice }}</p>
        <small>不会删除当前正在写入的日志文件；页面不提供原始日志文件下载，仅可导出当前页脱敏摘要。</small>
      </section>

      <details v-if="page.error_groups.length" aria-label="按错误类型汇总异常">
        <summary>按错误类型汇总异常（前十）</summary>
        <ul><li v-for="group in page.error_groups" :key="group.error_type">{{ group.error_type }} · {{ group.count }} 次 · 最近 {{ date.format(Date.parse(group.last_at)) }}</li></ul>
      </details>

      <p>匹配 {{ page.total }} 条 · 第 {{ page.page }} / {{ pages }} 页<template v-if="page.truncated"> · 仅扫描最近的有界日志范围，请缩小日期或关键词后重试</template></p>
      <div class="actions">
        <button type="button" :disabled="loading || page.page <= 1" @click="go(page.page - 1)">上一页</button>
        <button type="button" :disabled="loading || !page.more" @click="go(page.page + 1)">下一页</button>
        <button v-for="format in (['txt', 'json', 'csv'] as const)" :key="format" type="button"
          :disabled="!page.items.length" @click="exportRuntimeLogs(page.items, format)">导出本页运行日志 {{ format.toUpperCase() }}</button>
      </div>
      <p v-if="!page.items.length">当前没有匹配的运行日志。可放宽日期、级别、模块或关键词条件。</p>
      <details v-for="(item, index) in page.items" :key="`${item.time}-${index}`" class="entry">
        <summary>{{ date.format(Date.parse(item.time)) }} · {{ runtimeLevels[item.level] }} · {{ runtimeModules[item.module] }} · {{ item.event }}<template v-if="item.duration_ms !== null"> · {{ item.duration_ms }} ms</template></summary>
        <p>{{ item.message }}</p>
        <p v-if="item.error_type">错误类型 <code>{{ item.error_type }}</code></p>
        <p v-if="item.request_id">请求 ID <code>{{ item.request_id }}</code></p>
        <p v-if="item.task_id">任务 ID <code>{{ item.task_id }}</code></p>
      </details>
    </template>
  </section>
</template>

<style scoped>
form { grid-template-columns: repeat(auto-fit, minmax(min(100%, 200px), 1fr)); margin-block: var(--gap) }
form label { min-width: 0 }
.actions { display: flex; flex-wrap: wrap; gap: 8px }
.policy, .storage { border: 1px solid var(--line); border-radius: var(--radius); padding: 14px; margin-block: 12px; display: grid; gap: 10px }
.policy label { display: grid; gap: 4px; font-size: 14px; max-width: 320px }
summary { cursor: pointer; padding-block: 12px; border-top: 1px solid var(--line); overflow-wrap: anywhere }
.entry p { margin-block: 8px; overflow-wrap: anywhere }
p { margin-block: 10px }
</style>
