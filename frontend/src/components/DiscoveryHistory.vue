<script setup lang="ts">
import { randomId } from '../utils/random-id'
import { computed, onBeforeUnmount, reactive, ref, shallowRef, watch } from 'vue'
import { explain, type Category } from '../api/catalog'
import {
  historyDetail, historyStatusLabels, listHistory, resultLabels, retryHistory,
  type HistoryBatch, type RetryItem,
} from '../api/discovery-history'
import { taskLabels } from '../api/tasks'
import { useTasks } from '../stores/tasks'
import { exportHistory } from '../utils/discovery'

const props = defineProps<{ open: boolean; version: number; groups: Category[] }>()
const emit = defineEmits<{ close: [] }>()
const jobs = useTasks()
const modal = ref<HTMLDialogElement>()
const page = shallowRef<{ items: HistoryBatch[]; total: number; page: number; page_size: number }>()
const current = shallowRef<Awaited<ReturnType<typeof historyDetail>>>()
const loading = ref(false)
const detailLoading = ref(false)
const error = ref('')
const detailError = ref('')
const retrying = ref(false)
const retryProblem = ref('')
const retryMessage = ref('')
const date = new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', dateStyle: 'short', timeStyle: 'medium' })
const drafts = reactive<Record<string, RetryItem>>({})
let retryAttempt = { body: '', key: '' }
let retryTask = ''
let active: AbortController | undefined
let detailRequest: AbortController | undefined
const pageCount = computed(() => page.value ? Math.max(1, Math.ceil(page.value.total / page.value.page_size)) : 1)
const failedRows = computed(() => current.value?.rows.filter(row => row.selected && row.result?.status === 'failed') ?? [])
const defaultCategory = () => props.groups.find(group => group.builtin)?.id ?? props.groups[0]?.id ?? ''

/** 只重置局部状态与在途请求，对话框关闭由原生 close 事件统一处理。 */
function reset() {
  active?.abort()
  detailRequest?.abort()
  active = detailRequest = undefined
  loading.value = detailLoading.value = false
  current.value = page.value = undefined
  error.value = detailError.value = retryProblem.value = retryMessage.value = ''
  for (const key of Object.keys(drafts)) delete drafts[key]
  retryAttempt = { body: '', key: '' }
  retryTask = ''
}
function dismiss() {
  if (modal.value?.open) modal.value.close()
}
function finished() {
  reset()
  emit('close')
}
async function load(target = 1) {
  active?.abort()
  const controller = active = new AbortController()
  loading.value = true
  error.value = ''
  try {
    const next = await listHistory(target, controller.signal)
    if (controller.signal.aborted) return
    page.value = next
  } catch (cause) {
    if (!controller.signal.aborted) error.value = explain(cause)
  } finally {
    if (active === controller) loading.value = false
  }
}
async function openBatch(batch: HistoryBatch) {
  detailRequest?.abort()
  const controller = detailRequest = new AbortController()
  detailLoading.value = true
  detailError.value = retryProblem.value = ''
  current.value = undefined
  for (const key of Object.keys(drafts)) delete drafts[key]
  try {
    const next = await historyDetail(batch.id, controller.signal)
    if (controller.signal.aborted) return
    current.value = next
    const known = new Set(props.groups.map(group => group.id))
    for (const row of next.rows) {
      if (row.result?.status !== 'failed') continue
      drafts[row.url] = {
        url: row.url, name: row.name, description: row.description,
        category_id: known.has(row.category_id) ? row.category_id : defaultCategory(),
        owner: row.owner, contact: row.contact, type: row.type, reason: row.reason, category: row.category,
      }
    }
  } catch (cause) {
    if (!controller.signal.aborted) detailError.value = explain(cause)
  } finally {
    if (detailRequest === controller) detailLoading.value = false
  }
}
function back() {
  detailRequest?.abort()
  current.value = undefined
  detailError.value = retryProblem.value = retryMessage.value = ''
  retryAttempt = { body: '', key: '' }
  retryTask = ''
  for (const key of Object.keys(drafts)) delete drafts[key]
  void load(page.value?.page ?? 1)
}
/** 仅提交修正后的原失败行；键随修正内容生成，未修正的默认值也可重试。 */
async function retryFailed() {
  const batch = current.value
  if (!batch || retrying.value || !failedRows.value.length) return
  const items = failedRows.value.map(row => ({ ...drafts[row.url] }))
  if (items.some(item => !props.groups.some(group => group.id === item.category_id))) {
    retryProblem.value = '请为每条失败项选择有效分类后再重试'
    return
  }
  const body = JSON.stringify(items)
  if (retryAttempt.body !== body) retryAttempt = { body, key: randomId() }
  retrying.value = true
  retryProblem.value = ''
  retryMessage.value = ''
  try {
    const id = await retryHistory(batch.id, retryAttempt.key, items)
    retryAttempt = { body: '', key: '' }
    retryTask = id
    await openBatch(batch)
    retryMessage.value = `已提交 ${items.length} 条失败项重试，任务中心可查看结果。`
  } catch (cause) {
    retryProblem.value = explain(cause)
  } finally {
    retrying.value = false
  }
}
function viewRetryTask() {
  const id = retryTask
  dismiss()
  if (id) jobs.track(id)
}
function exportBatch(format: 'xlsx' | 'csv' | 'json') {
  if (!current.value) return
  exportHistory(current.value.rows, format, `discovery-history-${current.value.id}`)
}
watch(() => props.open, value => {
  if (value) {
    reset()
    if (!modal.value?.open) modal.value?.showModal()
    void load(1)
  } else if (modal.value?.open) {
    modal.value.close()
  }
}, { flush: 'post' })
watch(() => props.version, () => {
  if (!props.open) return
  if (current.value) void openBatch(current.value)
  else if (page.value) void load(page.value.page)
})
onBeforeUnmount(reset)
</script>

<template>
  <dialog ref="modal" aria-label="发现历史" @close="finished" @cancel.prevent="dismiss">
    <div class="row"><h2>发现历史</h2><button autofocus @click="dismiss">关闭</button></div>
    <template v-if="!current">
      <p>查看历史确认收录批次及逐条处理结果。历史快照不进入目录搜索。</p>
      <p v-if="loading && !page" role="status">正在读取发现历史…</p>
      <p v-if="error" role="alert">{{ error }} <button @click="load(page?.page ?? 1)">重试</button></p>
      <template v-if="page">
        <div class="row"><p>共 {{ page.total }} 个批次 · 第 {{ page.page }} / {{ pageCount }} 页</p>
          <button :disabled="loading" @click="load(page.page)">刷新列表</button></div>
        <p v-if="!page.items.length">暂无发现历史。确认收录后将在此记录批次与处理结果。</p>
        <button v-for="batch in page.items" :key="batch.id" class="job" @click="openBatch(batch)">
          <span>{{ date.format(Date.parse(batch.created_at)) }} · {{ taskLabels[batch.status] }} · 已提交 {{ batch.submitted }} / {{ batch.total }} 条</span>
          <small>成功 {{ batch.succeeded }} · 失败 {{ batch.failed }}<template v-if="batch.parent_id"> · 失败项重试</template></small>
        </button>
        <div class="row"><button :disabled="loading || page.page <= 1" @click="load(page.page - 1)">上一页</button>{{ page.page }} / {{ pageCount }}<button :disabled="loading || page.page >= pageCount" @click="load(page.page + 1)">下一页</button></div>
      </template>
    </template>
    <template v-else>
      <button @click="back">返回历史列表</button>
      <section aria-label="批次详情">
        <h3>{{ date.format(Date.parse(current.created_at)) }} · {{ taskLabels[current.status] }}</h3>
        <p>已提交 {{ current.submitted }} / {{ current.total }} 条 · 成功 {{ current.succeeded }} · 失败 {{ current.failed }}</p>
        <p>任务 ID <code>{{ current.task_id }}</code><template v-if="current.parent_id"> · 原批次 <code>{{ current.parent_id }}</code></template></p>
        <p v-if="retryMessage" role="status">{{ retryMessage }} <button @click="viewRetryTask">查看任务</button></p>
        <p v-if="detailLoading" role="status">正在读取批次详情…</p>
        <p v-if="detailError" role="alert">{{ detailError }} <button @click="current && openBatch(current)">重试</button></p>
        <div class="tools">
          <button :disabled="detailLoading" @click="exportBatch('xlsx')">导出批次 Excel</button>
          <button :disabled="detailLoading" @click="exportBatch('csv')">导出批次 CSV</button>
          <button :disabled="detailLoading" @click="exportBatch('json')">导出批次 JSON</button>
        </div>
        <table aria-label="批次快照与处理结果">
          <thead><tr><th>网址</th><th>名称</th><th>类型</th><th>分类</th><th>收录状态</th><th>依据</th><th>已提交</th><th>处理结果</th></tr></thead>
          <tbody>
            <tr v-for="row in current.rows" :key="row.url">
              <td>{{ row.url }}</td><td>{{ row.name }}</td><td>{{ row.type }}</td><td>{{ row.category }}</td>
              <td>{{ historyStatusLabels[row.status] }}</td><td>{{ row.reason }}</td><td>{{ row.selected ? '是' : '否' }}</td>
              <td>{{ row.result ? `${resultLabels[row.result.status]}${row.result.message ? ` · ${row.result.message}` : ''}` : '—' }}</td>
            </tr>
          </tbody>
        </table>
        <section v-if="failedRows.length" aria-label="修正并重试失败项">
          <p>仅重试失败的 {{ failedRows.length }} 条；可修正名称、描述、分类、维护人与联系方式后提交。</p>
          <div v-for="row in failedRows" :key="row.url" class="failed-row">
            <p>{{ row.url }} · {{ row.result?.message }}</p>
            <label>名称<input v-model="drafts[row.url].name" :aria-label="`修正名称 ${row.name || row.url}`" maxlength="160"></label>
            <label>描述<input v-model="drafts[row.url].description" :aria-label="`修正描述 ${row.name || row.url}`" maxlength="2000"></label>
            <label>分类<select v-model="drafts[row.url].category_id" :aria-label="`修正分类 ${row.name || row.url}`">
              <option value="" disabled>请选择有效分类</option>
              <option v-for="group in groups" :key="group.id" :value="group.id">{{ group.name }}</option>
            </select></label>
            <label>维护人<input v-model="drafts[row.url].owner" :aria-label="`修正维护人 ${row.name || row.url}`" maxlength="100"></label>
            <label>联系方式<input v-model="drafts[row.url].contact" :aria-label="`修正联系方式 ${row.name || row.url}`" maxlength="200"></label>
          </div>
          <p v-if="retryProblem" role="alert">{{ retryProblem }}</p>
          <button :disabled="retrying" @click="retryFailed">{{ retrying ? '正在提交重试…' : `仅重试这 ${failedRows.length} 条失败项` }}</button>
        </section>
      </section>
    </template>
  </dialog>
</template>

<style scoped>
dialog { width: min(94vw, 900px); overflow-wrap: anywhere; }
.job { width: 100%; display: grid; grid-template-columns: minmax(0, 1fr) auto; padding: 12px 0; border-bottom: 1px solid var(--line); text-align: left; white-space: normal; }
.tools { display: flex; flex-wrap: wrap; gap: 8px; margin-block: 12px; }
table { width: 100%; border-collapse: collapse; display: block; overflow-x: auto; }
th, td { padding: 6px 8px; border-bottom: 1px solid var(--line); text-align: left; vertical-align: top; }
.failed-row { border-top: 1px solid var(--line); padding-block: 10px; display: grid; gap: 6px; }
.failed-row input, .failed-row select { width: 100%; min-width: 0; }
@media (max-width: 520px) { .job { grid-template-columns: 1fr; } }
</style>
