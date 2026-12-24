<script setup lang="ts">
import { onBeforeUnmount, onMounted, reactive, ref, shallowRef } from 'vue'
import { explain } from '../api/catalog'
import { exportOperations, operationLogs, operationNames, type OperationFilters } from '../api/request-log'

const props = defineProps<{ requestId?: string; taskId?: string }>()
const filters = reactive<OperationFilters>({
  start: '', end: '', request_id: props.requestId || '', task_id: props.taskId || '',
})
const page = shallowRef<Awaited<ReturnType<typeof operationLogs>>>()
const cursors = ref<string[]>([])
const loading = ref(false)
const error = ref('')
const date = new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', dateStyle: 'short', timeStyle: 'medium' })
const formats = ['txt', 'json', 'csv'] as const
let applied = { ...filters }
let active: AbortController | undefined

async function load() {
  active?.abort()
  const controller = active = new AbortController()
  loading.value = true
  error.value = ''
  page.value = undefined
  try {
    const next = await operationLogs(applied, cursors.value.at(-1), controller.signal)
    if (!controller.signal.aborted) page.value = next
  } catch (cause) {
    if (!controller.signal.aborted) error.value = explain(cause)
  } finally {
    if (active === controller) loading.value = false
  }
}
function apply() {
  cursors.value = []
  applied = { ...filters }
  void load()
}
function nextPage() {
  const last = page.value?.items.at(-1)
  if (!last || !page.value?.more) return
  cursors.value.push(last.id)
  void load()
}
function previousPage() {
  if (!cursors.value.length) return
  cursors.value.pop()
  void load()
}
onMounted(load)
onBeforeUnmount(() => active?.abort())
</script>

<template>
  <section aria-label="共享操作记录">
    <form @submit.prevent="apply">
      <label>开始日期<input v-model="filters.start" type="date" :max="filters.end"></label>
      <label>结束日期<input v-model="filters.end" type="date" :min="filters.start"></label>
      <label>请求 ID<input v-model.trim="filters.request_id" maxlength="36"></label>
      <label>任务 ID<input v-model.trim="filters.task_id" maxlength="36" :readonly="!!taskId"></label>
      <button class="primary">查询操作记录</button>
    </form>
    <p v-if="loading" role="status">正在读取操作记录…</p>
    <p v-if="error" role="alert">{{ error }} <button @click="load">重试</button></p>
    <template v-if="page">
      <div class="actions">
        <button :disabled="!cursors.length" @click="previousPage">上一页</button>
        <button :disabled="!page.more" @click="nextPage">下一页</button>
        <button v-for="format in formats" :key="format" :disabled="!page.items.length" @click="exportOperations(page.items, format)">
          导出本页 {{ format.toUpperCase() }}
        </button>
      </div>
      <p v-if="!page.items.length">当前页没有已提交的操作记录。</p>
      <details v-for="item in page.items" :key="item.id">
        <summary>{{ date.format(Date.parse(item.occurred_at)) }} · {{ operationNames[item.action] }} · 成功</summary>
        <p v-if="item.subject_id">对象 ID <code>{{ item.subject_id }}</code></p>
        <p v-if="item.request_id">请求 ID <code>{{ item.request_id }}</code></p>
        <p v-if="item.task_id">任务 ID <code>{{ item.task_id }}</code></p>
      </details>
    </template>
  </section>
</template>

<style scoped>
form { grid-template-columns: repeat(auto-fit, minmax(min(100%, 210px), 1fr)); margin-block: var(--gap) }
form label { min-width: 0 }
.actions { display: flex; flex-wrap: wrap; gap: 8px }
summary { cursor: pointer; padding-block: 12px; border-top: 1px solid var(--line) }
p { margin-block: 10px }
</style>
