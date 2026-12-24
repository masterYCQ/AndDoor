<script setup lang="ts">
import { randomId } from "../utils/random-id";
import { computed, onBeforeUnmount, ref, shallowRef } from 'vue'
import { backups, deleteBackup, type Backup } from '../api/backups'
import { API_ROOT, explain, save } from '../api/catalog'
import { originLabels } from '../api/tasks'
import { useTasks } from '../stores/tasks'
import RestorePreview from './RestorePreview.vue'
import BackupPlan from './BackupPlan.vue'
import BackupUpload from './BackupUpload.vue'
import BackupUsage from './BackupUsage.vue'
import BackupVerification from './BackupVerification.vue'

const modal = ref<HTMLDialogElement>()
const jobs = useTasks()
const previewId = ref('')
const visible = ref(false)
const page = shallowRef<Awaited<ReturnType<typeof backups>>>()
const draft = ref<Backup>()
const deletingId = ref('')
const deleteBusy = ref(false)
const deleteError = ref('')
const latest = computed(() => page.value?.rows.find(row => row.id === draft.value?.id))
const busy = ref(false)
const problem = ref('')
const cursors = ref<string[]>([])
const originFilter = ref<Backup['origin'] | ''>('')
const lockFilter = ref<'' | 'locked' | 'unlocked'>('')
let filters: Parameters<typeof backups>[2]
const dates = new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Shanghai',dateStyle:'medium',timeStyle:'medium'})
let controller: AbortController | undefined
let attempt = {body:'',key:''}
let deleteAttempt = {body:'',key:''}
async function load(next = cursors.value) {
  controller?.abort()
  const request = controller = new AbortController()
  busy.value = true
  problem.value = ''
  try {
    const value = await backups(next.at(-1), request.signal, filters)
    if (!request.signal.aborted) { page.value = value; cursors.value = next }
  } catch (e) { if (!request.signal.aborted) problem.value = explain(e) }
  finally { if (controller === request) busy.value = false }
}
function applyFilters() {
  deletingId.value = ''
  deleteError.value = ''
  filters = {
    origin: originFilter.value || undefined,
    locked: lockFilter.value ? lockFilter.value === 'locked' : undefined,
  }
  cursors.value = []
  page.value = undefined
  void load([])
}
function show() {
  deletingId.value = ''
  deleteError.value = ''
  visible.value = true
  modal.value?.showModal()
  void load([])
}
function close() {
  controller?.abort()
  previewId.value = ''
  visible.value = false
  draft.value = undefined
  deletingId.value = ''
  deleteError.value = ''
  page.value = undefined
}
/** 关闭备份弹窗后定位到该备份生成任务，查看执行日志与关联操作。 */
function viewTask(id: string) {
  if (busy.value || deleteBusy.value) return
  modal.value?.close()
  jobs.track(id)
}
async function submit() {
  if (!draft.value || busy.value || latest.value?.version !== draft.value.version) return
  const {id,version,locked,name,note} = draft.value
  busy.value = true
  try {
    const body = JSON.stringify([id,version,locked,name,note])
    if (attempt.body !== body) attempt = {body,key:randomId()}
    await save('put',`/backups/${id}`,{version,locked,name,note},attempt.key)
    draft.value = undefined
    await load()
  } catch (e) { problem.value = explain(e) }
  finally { busy.value = false }
}
function askDelete(row: Backup) {
  if (deleteBusy.value || row.locked) return
  deletingId.value = row.id
  deleteError.value = ''
  deleteAttempt = {body:'',key:''}
}
function cancelDelete() {
  if (deleteBusy.value) return
  deletingId.value = ''
  deleteError.value = ''
}
async function remove(row: Backup) {
  if (deleteBusy.value || row.locked || deletingId.value !== row.id) return
  const body = JSON.stringify([row.id, row.version])
  if (deleteAttempt.body !== body) deleteAttempt = {body, key:randomId()}
  deleteBusy.value = true
  deleteError.value = ''
  try {
    await deleteBackup(row.id, row.version, deleteAttempt.key)
    deletingId.value = ''
    if (previewId.value === row.id) previewId.value = ''
    if (draft.value?.id === row.id) draft.value = undefined
    await load([])
  } catch (e) { deleteError.value = explain(e) }
  finally { deleteBusy.value = false }
}
onBeforeUnmount(close)
</script>
<template>
  <button @click="show">备份中心</button>
  <dialog ref="modal" aria-label="备份中心" @close="close" @cancel.prevent="!busy && !deleteBusy && modal?.close()">
    <div class="row"><h2>共享备份</h2><button :disabled="busy || deleteBusy" @click="modal?.close()">关闭</button></div>
    <BackupPlan v-if="visible" run-now />
    <BackupUpload v-if="visible && !previewId && !draft && !deletingId" @refresh="load([])" />
    <p>下载包包含维护人和联系方式，请妥善保管。</p>
    <button :disabled="busy || deleteBusy" @click="load()">{{ busy ? '处理中…' : '重新核对清单' }}</button>
    <p v-if="problem" role="alert">{{ problem }}</p>
    <form v-if="!previewId && !draft" class="filters" @submit.prevent="applyFilters">
      <label>备份来源
        <select v-model="originFilter">
          <option value="">全部来源</option>
          <option v-for="(label, origin) in originLabels" :key="origin" :value="origin">{{ label }}</option>
        </select>
      </label>
      <label>锁定状态
        <select v-model="lockFilter">
          <option value="">全部状态</option>
          <option value="locked">已锁定</option>
          <option value="unlocked">未锁定</option>
        </select>
      </label>
      <button :disabled="busy || deleteBusy">筛选备份</button>
    </form>
    <template v-if="previewId">
      <button @click="previewId=''">返回备份清单</button>
      <RestorePreview :id="previewId" @submitted="id => { modal?.close(); jobs.track(id) }" />
    </template>
    <form v-else-if="draft" @submit.prevent="submit">
      <label>名称<input v-model.trim="draft.name" maxlength="100" :disabled="busy"></label>
      <label>备注<textarea v-model.trim="draft.note" maxlength="500" :disabled="busy"></textarea></label>
      <label><input v-model="draft.locked" type="checkbox" :disabled="busy">锁定，免于到期清理</label>
      <p v-if="latest?.version !== draft.version" role="alert">记录已变化。最新名称 {{ latest?.name }}，备注 {{ latest?.note }}，锁定状态 {{ latest ? (latest.locked ? '已锁定' : '未锁定') : '待核对' }}。</p>
      <button :disabled="busy || latest?.version !== draft.version">保存共享备份信息</button>
      <button type="button" :disabled="busy" @click="draft=undefined">放弃编辑</button>
    </form>
    <template v-else-if="page">
      <BackupUsage />
      <p>已登记 {{ page.summary.registered }} 份备份 · 最近生成结果 {{ page.summary.latest === null ? '暂无' : page.summary.latest === 'succeeded' ? '成功' : '失败' }}</p>
      <p>最近生成成功时间 {{ page.summary.last_success ? dates.format(Date.parse(page.summary.last_success)) : '暂无' }}</p>
      <p>生成成功率 {{ page.summary.completed ? `${(100 * page.summary.succeeded / page.summary.completed).toFixed(1)}%` : '暂无' }}（{{ page.summary.succeeded }} / {{ page.summary.completed }}）</p>
      <small>生成统计只计来源明确且成功或失败的生成任务。上传和来源未知的历史记录仅计入登记数量。</small>
      <p>保留 {{ page.days }} 天。本页有 {{ page.rows.filter(row => row.eligible).length }} 个到期候选，将由系统按保留期自动清理；锁定备份不会被清理。</p>
      <p v-if="!page.rows.length">{{ page.summary.registered ? '没有符合筛选条件的备份。' : '暂无成功备份。' }}</p>
      <article v-for="row in page.rows" :key="row.id">
        <h3>{{ row.name || dates.format(Date.parse(row.ended_at)) }}</h3>
        <small>{{ row.id }} · {{ row.locked ? '已锁定' : row.eligible ? '已到期' : '未锁定' }}</small>
        <p>{{ originLabels[row.origin] }} · {{ dates.format(Date.parse(row.ended_at)) }}
          <span v-if="row.started_at"> · 耗时 {{ (Math.max(0, Date.parse(row.ended_at) - Date.parse(row.started_at)) / 1000).toFixed(2) }} 秒</span>
        </p>
        <p v-if="row.note">{{ row.note }}</p>
        <div class="row"><a v-if="row.size" :href="`${API_ROOT}/backups/${row.id}/download`" download>下载 ZIP · {{ row.size.toLocaleString() }} 字节</a>
          <span v-else>文件不可用</span><button :disabled="busy || deleteBusy" @click="deletingId=''; deleteError=''; draft={...row}">编辑与锁定</button>
          <button :disabled="busy || deleteBusy" @click="viewTask(row.id)">查看任务日志</button>
          <button v-if="!row.locked" :disabled="busy || deleteBusy" @click="askDelete(row)">删除备份</button>
          <small v-else>锁定中，解锁后可删除</small></div>
        <div v-if="deletingId === row.id" role="alert">
          <p>将永久删除“{{ row.name || dates.format(Date.parse(row.ended_at)) }}”的备份文件、任务记录和执行日志，无法恢复；当前网站和目录不会删除。</p>
          <p v-if="deleteError">{{ deleteError }}</p>
          <button :disabled="deleteBusy" @click="cancelDelete">取消</button>
          <button :disabled="deleteBusy" @click="remove(row)">{{ deleteBusy ? '正在删除…' : '确认永久删除' }}</button>
        </div>
        <BackupVerification v-if="row.size && !busy && !deleteBusy" :id="row.id" />
        <button v-if="row.size" :disabled="busy || deleteBusy" @click="deletingId=''; deleteError=''; previewId=row.id">校验并预览网站差异</button>
      </article>
      <button v-if="cursors.length" :disabled="busy" @click="load(cursors.slice(0,-1))">上一页</button>
      <button v-if="page.before" :disabled="busy" @click="load([...cursors,page.before])">下一页</button>
    </template>
  </dialog>
</template>
<style scoped>
dialog { width:min(94vw,620px); overflow-wrap:anywhere }
article { border-top:1px solid var(--line); margin-block:16px }
.row { flex-wrap:wrap }
.filters { grid-template-columns:repeat(auto-fit,minmax(min(100%,140px),1fr)); align-items:end }
.filters label { min-width:0 }
</style>
