<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { explain } from '../api/catalog'
import { policyKinds, readTaskPolicies, saveTaskPolicies, type PolicyKind, type TaskKindPolicy, type TaskPolicies } from '../api/task-policies'

const draft = ref<Record<PolicyKind, TaskKindPolicy>>({
  refresh:{concurrency:1,timeout_seconds:45,retries:0}, cover:{concurrency:1,timeout_seconds:45,retries:0},
  import:{concurrency:1,timeout_seconds:45,retries:0}, integrity:{concurrency:1,timeout_seconds:45,retries:0},
})
const version = ref(0)
const loading = ref(true)
const available = ref(false)
const busy = ref(false)
const confirming = ref(false)
const problem = ref('')
const notice = ref('')
const kinds = Object.keys(policyKinds) as PolicyKind[]
let controller: AbortController | undefined
const dirty = computed(() => kinds.some(kind => draft.value[kind].concurrency !== loaded.value.policies[kind].concurrency ||
  draft.value[kind].timeout_seconds !== loaded.value.policies[kind].timeout_seconds ||
  draft.value[kind].retries !== loaded.value.policies[kind].retries))
const loaded = ref<TaskPolicies>({version:0,policies:{
  refresh:{concurrency:1,timeout_seconds:45,retries:0}, cover:{concurrency:1,timeout_seconds:45,retries:0},
  import:{concurrency:1,timeout_seconds:45,retries:0}, integrity:{concurrency:1,timeout_seconds:45,retries:0},
}})
const valid = computed(() => kinds.every(kind => {
  const item = draft.value[kind]
  return Number.isSafeInteger(item.concurrency) && item.concurrency >= 1 && item.concurrency <= 4 &&
    Number.isSafeInteger(item.timeout_seconds) && item.timeout_seconds >= 2 && item.timeout_seconds <= 600 &&
    Number.isSafeInteger(item.retries) && item.retries >= 0 && item.retries <= 3
}))
function adopt(document: TaskPolicies) {
  loaded.value = document
  available.value = true
  version.value = document.version
  draft.value = Object.fromEntries(kinds.map(kind => [kind,{...document.policies[kind]}])) as Record<PolicyKind,TaskKindPolicy>
}
async function load() {
  controller?.abort()
  const current = controller = new AbortController()
  loading.value = true
  problem.value = ''
  try {
    const result = await readTaskPolicies(current.signal)
    if (current.signal.aborted) return
    adopt(result)
  } catch (error) {
    if (!current.signal.aborted) {
      available.value = false
      problem.value = explain(error)
    }
  } finally {
    if (controller === current) loading.value = false
  }
}
function edit() {
  confirming.value = false
  notice.value = ''
}
async function save() {
  if (busy.value || !valid.value || !dirty.value) return
  busy.value = true
  problem.value = ''
  notice.value = ''
  controller?.abort()
  const current = controller = new AbortController()
  try {
    const result = await saveTaskPolicies({version:version.value,policies:draft.value}, current.signal)
    if (current.signal.aborted) return
    adopt(result)
    confirming.value = false
    notice.value = '执行策略已保存，仅影响之后新领取的任务条目；已开始或结束的任务保持原结果。'
  } catch (error) {
    if (!current.signal.aborted) problem.value = `${explain(error)} 当前草稿已保留，可重新读取最新策略后核对。`
  } finally {
    if (controller === current) busy.value = false
  }
}
onMounted(load)
onBeforeUnmount(() => controller?.abort())
</script>

<template>
  <details class="task-policies">
    <summary>目录任务执行策略</summary>
    <p>仅对之后领取的刷新、封面、导入和完整性检查生效。并发上限按任务类型限制同时执行数，同一任务内部仍按顺序处理；超时只停止本次条目；瞬时失败按次数自动重试并保留原操作标识。备份、恢复保持单并发且不自动重试。</p>
    <p v-if="loading && !confirming">正在读取执行策略…</p>
    <div v-else-if="!available">
      <p role="alert">{{ problem }} 读取成功前不能修改共享策略。</p>
      <button :disabled="busy" @click="load">重新读取执行策略</button>
    </div>
    <div v-else>
      <fieldset :disabled="busy">
        <legend>每类任务的并发、时限与自动重试</legend>
        <div v-for="kind in kinds" :key="kind" class="policy-row">
          <b>{{ policyKinds[kind] }}</b>
          <label>并发上限<input v-model.number="draft[kind].concurrency" type="number" min="1" max="4" step="1" @input="edit" /></label>
          <label>超时（秒）<input v-model.number="draft[kind].timeout_seconds" type="number" min="2" max="600" step="1" @input="edit" /></label>
          <label>失败后重试次数<input v-model.number="draft[kind].retries" type="number" min="0" max="3" step="1" @input="edit" /></label>
        </div>
      </fieldset>
      <p v-if="!valid" role="alert">并发须为 1 至 4 的整数，超时须为 2 至 600 的整数秒，重试次数须为 0 至 3 的整数。</p>
      <div v-if="!confirming" class="row">
        <button :disabled="busy || loading || !valid || !dirty" @click="confirming=true">保存执行策略…</button>
        <button :disabled="busy || loading || !dirty" @click="adopt(loaded); edit()">放弃未保存修改</button>
        <button :disabled="busy || loading" @click="load">重新读取</button>
      </div>
      <div v-else class="row" role="group" aria-label="确认执行策略变更">
        <p>保存后新领取条目将使用这些并发、超时和重试上限；是否确认替换共享策略版本 {{ version }}？</p>
        <button :disabled="busy" @click="confirming=false">取消</button>
        <button :disabled="busy" @click="save">{{ busy ? '正在保存…' : '确认保存执行策略' }}</button>
      </div>
      <p v-if="problem" role="alert">{{ problem }} <button @click="load">重新读取最新策略</button></p>
      <p v-if="notice" role="status">{{ notice }}</p>
    </div>
  </details>
</template>

<style scoped>
.task-policies { margin-block: 10px; }
.policy-row { display: grid; grid-template-columns: minmax(0,1fr) repeat(3,minmax(0,1fr)); gap: 8px; align-items: end; margin-block: 8px; }
label { display: grid; gap: 4px; min-width: 0; }
input { width: 100%; min-width: 0; color: inherit; background: var(--panel); padding: 6px; }
.row { display: flex; flex-wrap: wrap; gap: 8px; margin-block: 10px; }
@media(max-width:520px){.policy-row{grid-template-columns:1fr}}
</style>
