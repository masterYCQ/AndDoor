<script setup lang="ts">
import { canGenerateCover } from '../utils/cover'
import { downloadWorkbook } from '../utils/workbook'
import BackupPlan from './BackupPlan.vue'
import TaskPolicies from './TaskPolicies.vue'
import TaskSchedules from './TaskSchedules.vue'
import OperationLogs from './OperationLogs.vue'
import TaskEvents from './TaskEvents.vue'
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { cleanupHistory, taskLabels, originLabels, type Task, type TaskResult } from '../api/tasks'
import { API_ROOT, explain, type Site } from '../api/catalog'
import { useTasks } from '../stores/tasks'

const props = defineProps<{ sites: Site[] }>()
const jobs = useTasks()
const modal = ref<HTMLDialogElement>()
const cancelling = ref(false)
const linkedOperations = ref(false)
const names = computed(() => new Map(props.sites.map(site => [site.id, site.name])))
const dates = new Intl.DateTimeFormat('zh-CN', {timeZone:'Asia/Shanghai',dateStyle:'short',timeStyle:'medium'})
const displayTime = (time: string | null) => time ? dates.format(Date.parse(time)) : '—'
const kinds = {cover:'批量生成封面',restore:'数据恢复',backup:'共享备份',integrity:'文件完整性检查',thumbnails:'缩略图重建',import:'批量导入',refresh:'网站信息刷新',cleanup:'定期清理任务历史',migrate:'存储文件迁移'}
const itemLabels = { queued:'等待中', running:'执行中', skipped:'已跳过', succeeded:'成功', failed:'失败' }
const done = (job:Task) => job.succeeded + job.failed
const today = new Date(Date.now() + 8 * 3600000).toISOString().slice(0, 10)
const purgeDate = ref(new Date(Date.now() + 8 * 3600000 - 30 * 86400000).toISOString().slice(0, 10))
const purgeBusy = ref(false)
const purgeConfirm = ref(false)
const purgeMessage = ref('')
let purgeController: AbortController | undefined
async function purgeHistory() {
  if (purgeBusy.value || !purgeConfirm.value) return
  purgeBusy.value = true
  purgeMessage.value = ''
  purgeController?.abort()
  const controller = purgeController = new AbortController()
  try {
    const deleted = await cleanupHistory(purgeDate.value, controller.signal)
    if (controller.signal.aborted) return
    purgeConfirm.value = false
    purgeMessage.value = deleted ? `已清理 ${deleted} 条已结束的普通任务历史。` : '截止日期前没有可清理的普通任务历史。'
    jobs.page = 1
    jobs.notify()
  } catch (error) {
    if (!controller.signal.aborted) purgeMessage.value = explain(error)
  } finally {
    if (purgeController === controller) purgeBusy.value = false
  }
}
onBeforeUnmount(() => purgeController?.abort())
const startDraft = ref(jobs.start)
const endDraft = ref(jobs.end)
function applyDates() {
  jobs.start = startDraft.value
  jobs.end = endDraft.value
}
function clearDates() {
  startDraft.value = endDraft.value = ''
  applyDates()
}
watch([() => jobs.start, () => jobs.end, () => jobs.open, () => jobs.selected], () => {
  startDraft.value = jobs.start
  endDraft.value = jobs.end
})
watch([() => jobs.open, () => jobs.selected], () => { linkedOperations.value = false })
const pageCount = computed(() => jobs.report ? Math.max(1,Math.ceil(jobs.report.total / jobs.report.size)) : 1)
async function backup() {
  if (jobs.backupSubmitting) return
  jobs.problem = ''
  try { await jobs.startBackup() }
  catch (error) { jobs.problem = explain(error) }
}
/** 按历史目标重新确认，目录任务冻结最新版本，恢复与导入不重放原始载荷。 */
async function repeatTask() {
  const task = jobs.detail
  if (!task?.ended_at || jobs.submitting || jobs.backupSubmitting) return
  if (task.kind === 'backup') {
    if (task.origin !== 'upload' && window.confirm('为当前共享目录新建一份完整备份？')) await backup()
    return
  }
  if (task.kind === 'integrity') {
    if (window.confirm(`按原文件编号重新检查全部 ${task.total} 项，包含已成功和已跳过项？`)) await jobs.send('recheck')
    return
  }
  if (task.kind === 'thumbnails') {
    if (window.confirm(`按原文件编号重新重建全部 ${task.total} 项的缩略图，包含已成功和已跳过项？`)) await jobs.send('recheck')
    return
  }
  if (task.kind !== 'refresh' && task.kind !== 'cover') return
  const current = new Map(props.sites.filter(site => !site.deleted_at).map(site => [site.id,site]))
  const targets = task.items.flatMap(item => {
    const site = current.get(item.site_id)
    return site && (task.kind !== 'cover' || canGenerateCover(site)) ? [site] : []
  })
  if (!targets.length) {
    jobs.problem = '当前没有可重新执行的网站，请核对目录和封面保护状态。'
    return
  }
  const action = task.kind === 'cover' ? '重新生成共享艺术封面' : '重新刷新网站信息'
  if (window.confirm(`按当前版本为 ${targets.length} 个网站${action}？跳过 ${task.total - targets.length} 项，已成功的目标也会重新执行。`)) {
    await jobs.send(targets, task.kind === 'cover' ? 'cover' : undefined)
  }
}
function show() {
  jobs.notice = jobs.problem = ''
  jobs.open = true
  jobs.notify()
}
function back() {
  jobs.selected = jobs.problem = ''
  cancelling.value = false
}
function close() {
  jobs.open = false
  back()
}
/** CSV 只使用任务结果字段，转义引号并阻止表格软件执行公式。 */
function csv(rows:TaskResult[]) {
  const quote = (text:string) => {
    const safe = /^\s*[=+@-]/.test(text) ? "'" + text : text
    return `"${safe.replaceAll('"','""')}"`
  }
  const lines = rows.map(row => [String(row.position + 1), row.site_id, itemLabels[row.status],
    row.message, row.finished_at || ''].map(quote).join(','))
  return '\uFEFF序号,目标编号,状态,说明,完成时间（UTC）\r\n' + lines.join('\r\n')
}
const percent = (job:Task) => Math.floor(done(job) * 100 / job.total)
function elapsed(job:Task) {
  if (!job.started_at || !job.ended_at) return '—'
  const ms = Date.parse(job.ended_at) - Date.parse(job.started_at)
  return `${(Math.max(0, ms) / 1000).toFixed(2)} 秒（含暂停）`
}
function download(rows:TaskResult[], format:'json'|'csv'|'xlsx'='json') {
  if (format === 'xlsx') return downloadWorkbook(`task-${jobs.selected}`,
    ['序号','目标编号','状态','说明','完成时间（UTC）'],
    rows.map(row => [row.position + 1, row.site_id, itemLabels[row.status], row.message, row.finished_at || '']))
  const blob = format === 'csv' ? new Blob([csv(rows)],{type:'text/csv;charset=utf-8'}) :
    new Blob([JSON.stringify(rows,null,2)],{type:'application/json'})
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.download = `task-${jobs.selected}.${format}`
  link.href = url
  link.click()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}
watch(() => jobs.open, opened => {
  if (opened) modal.value?.showModal()
  else {
    purgeController?.abort()
    purgeConfirm.value = false
    modal.value?.close()
  }
}, {flush:'post'})
watch(() => jobs.detail?.status, () => { cancelling.value = false })
</script>

<template>
  <button @click="show">任务中心<span v-if="jobs.active"> · {{ jobs.active }}</span></button>
  <dialog ref="modal" aria-label="任务中心" @close="close">
    <div class="row"><h2>任务中心</h2><button autofocus @click="close">关闭</button></div>
    <BackupPlan v-if="jobs.open && !jobs.selected" />
    <TaskSchedules v-if="jobs.open && !jobs.selected" />
    <TaskPolicies v-if="jobs.open && !jobs.selected" />
    <p>所有成员共享 · 北京时间 · 关闭此窗口不会取消任务。</p>
    <p v-if="jobs.problem || jobs.failure" role="alert">{{ jobs.problem || jobs.failure }} <button @click="jobs.problem='';jobs.notify()">刷新状态</button></p>
    <template v-if="!jobs.selected">
      <div class="controls">
        <button :disabled="jobs.backupSubmitting" @click="backup">创建共享备份</button>
        <label>任务类型 <select v-model="jobs.kind"><option value="">全部类型</option><option value="refresh">网站信息刷新</option><option value="cover">批量生成封面</option><option value="import">批量导入</option><option value="restore">数据恢复</option><option value="backup">共享备份</option><option value="integrity">文件完整性检查</option><option value="thumbnails">缩略图重建</option><option value="cleanup">定期清理任务历史</option><option value="migrate">存储文件迁移</option></select></label>
        <label>触发方式 <select v-model="jobs.origin"><option value="">全部方式</option><option v-for="(label,id) in originLabels" :key="id" :value="id">{{ label }}</option></select></label>
        <form class="controls" @submit.prevent="applyDates">
          <label>创建起日 <input v-model="startDraft" type="date" min="1970-01-01" :max="endDraft || '9999-12-30'" /></label>
          <label>创建止日 <input v-model="endDraft" type="date" :min="startDraft || '1970-01-01'" max="9999-12-30" /></label>
          <button type="submit" :disabled="startDraft === jobs.start && endDraft === jobs.end">应用日期</button>
          <button v-if="jobs.start || jobs.end || startDraft || endDraft" type="button" @click="clearDates">清除日期</button>
        </form>
        <label>任务状态 <select v-model="jobs.filter"><option value="">全部</option><option v-for="(label,id) in taskLabels" :key="id" :value="id">{{ label }}</option></select></label><button @click="jobs.notify()">刷新任务</button></div>
      <section class="history-cleanup" aria-label="清理任务历史">
        <label>清理该日之前已结束的普通任务
          <input v-model="purgeDate" type="date" min="1970-01-01" :max="today" :disabled="purgeBusy"
            @input="purgeConfirm = false; purgeMessage = ''" />
        </label>
        <button v-if="!purgeConfirm" :disabled="purgeBusy || !purgeDate" @click="purgeConfirm = true">清理历史…</button>
        <div v-else class="controls">
          <p>不可恢复。仅删除截止北京时间 {{ purgeDate }} 零点前结束的刷新、封面、导入、完整性检查、缩略图重建和定期清理任务及其日志，保留备份、恢复任务和操作审计。</p>
          <button :disabled="purgeBusy" @click="purgeConfirm = false">取消</button>
          <button :disabled="purgeBusy" @click="purgeHistory">{{ purgeBusy ? '正在清理…' : '确认清理历史' }}</button>
        </div>
        <p v-if="purgeMessage" role="status">{{ purgeMessage }}</p>
      </section>
      <p v-if="!jobs.report && !jobs.failure">正在读取任务…</p>
      <p v-else-if="jobs.report && !jobs.report.items.length">暂无此类任务</p>
      <button v-for="job in jobs.report?.items" :key="job.id" class="job" @click="jobs.selected=job.id">
        <span>{{ kinds[job.kind] }} · {{ taskLabels[job.status] }} · {{ originLabels[job.origin] }}</span><small>{{ displayTime(job.created_at) }}</small>
        <progress :max="job.total" :value="done(job)" aria-label="执行进度" />
        <span>{{ done(job) }}/{{ job.total }} · {{ percent(job) }}% · 失败 {{ job.failed }}</span>
      </button>
      <div v-if="pageCount>1" class="row"><button :disabled="jobs.page<=1" @click="jobs.page--">上一页</button>{{ jobs.page }} / {{ pageCount }}<button :disabled="jobs.page>=pageCount" @click="jobs.page++">下一页</button></div>
    </template>
    <template v-else>
      <button @click="back">返回任务列表</button>
      <section v-if="jobs.detail && jobs.detail.id===jobs.selected" aria-label="任务详情">
        <h3>{{ kinds[jobs.detail.kind] }} · {{ taskLabels[jobs.detail.status] }}</h3>
        <p v-if="jobs.detail.status==='interrupted'" role="alert">
          任务已中断，系统不会自动重新执行。
          <template v-if="jobs.detail.kind==='restore'">请核对下方失败条目的检查结果及保护性备份记录；需要继续时，请返回备份中心重新校验并预览，再次确认后提交。</template>
          <template v-else>请核对下方逐项结果后再决定是否新建任务。</template>
        </p>
        <p>触发方式 · {{ originLabels[jobs.detail.origin] }}</p>
        <code>{{ jobs.detail.id }}</code>
        <p>创建 {{ displayTime(jobs.detail.created_at) }} · 开始 {{ displayTime(jobs.detail.started_at) }} · 结束 {{ displayTime(jobs.detail.ended_at) }}</p>
        <p v-if="jobs.detail.ended_at && jobs.detail.started_at">耗时 {{ elapsed(jobs.detail) }}</p>
        <progress :max="jobs.detail.total" :value="done(jobs.detail)" aria-label="任务进度" />
        <p>{{ done(jobs.detail) }}/{{ jobs.detail.total }} · {{ percent(jobs.detail) }}% · 成功 {{ jobs.detail.succeeded }} · 失败 {{ jobs.detail.failed }} · 跳过 {{ jobs.detail.items.filter(row=>row.status==='skipped').length }}</p>
        <div class="controls">
          <a v-if="jobs.detail.kind==='backup' && jobs.detail.status==='succeeded'" :href="`${API_ROOT}/backups/${encodeURIComponent(jobs.detail.id)}/download`" download>下载备份 ZIP（含维护人及联系方式）</a>
          <button v-if="!['backup','restore'].includes(jobs.detail.kind) && ['queued','running'].includes(jobs.detail.status)" :disabled="jobs.submitting" @click="jobs.send('pause')">暂停</button>
          <button v-if="jobs.detail.status==='paused'" :disabled="jobs.submitting" @click="jobs.send('resume')">继续执行</button>
          <button v-if="jobs.detail.kind!=='restore' && jobs.detail.ended_at && jobs.detail.failed" :disabled="jobs.submitting" @click="jobs.send('retry')">仅重试失败项</button>
          <button v-if="['backup','restore'].includes(jobs.detail.kind) ? jobs.detail.status==='queued' : ['queued','running','paused','pausing'].includes(jobs.detail.status)" :disabled="jobs.submitting" @click="cancelling=true">取消任务</button>
          <button v-if="jobs.detail.ended_at && jobs.detail.origin !== 'upload' && !['restore','import','cleanup','migrate'].includes(jobs.detail.kind)" :disabled="jobs.submitting || jobs.backupSubmitting" @click="repeatTask">沿用目标新建任务</button>
          <button @click="download(jobs.detail.items,'xlsx')">导出 Excel</button>
          <button @click="download(jobs.detail.items,'csv')">导出 CSV</button>
          <button @click="download(jobs.detail.items)">导出 JSON</button>
        </div>
        <div v-if="cancelling" class="controls">停止后续条目并保留已完成结果？<button @click="cancelling=false">返回</button><button :disabled="jobs.submitting" @click="jobs.send('cancel')">确认取消任务</button></div>
        <TaskEvents :key="jobs.detail.id" :task="jobs.detail" />
        <template v-if="['import', 'refresh', 'cover', 'backup'].includes(jobs.detail.kind)">
          <button :aria-expanded="linkedOperations" @click="linkedOperations = !linkedOperations">
            {{ linkedOperations ? '收起关联操作' : '查看关联操作' }}
          </button>
          <OperationLogs v-if="linkedOperations" :key="jobs.detail.id" :task-id="jobs.detail.id" />
        </template>
        <ol><li v-for="item in jobs.detail.items" :key="item.site_id">
          <b>{{ jobs.detail.kind === 'cleanup' ? '过期任务历史清理' : ['integrity','backup','restore','thumbnails','migrate'].includes(jobs.detail.kind) ? item.site_id : names.get(item.site_id) || (jobs.detail.kind === 'import' ? `导入项 ${item.position + 1}` : '已移除网站') }}</b> · {{ itemLabels[item.status] }} · {{ item.message }} <small>{{ displayTime(item.finished_at) }}<template v-if="item.attempts > 1"> · 已尝试 {{ item.attempts }} 次</template></small>
        </li></ol>
      </section>
      <p v-else-if="!jobs.failure">正在读取详情…</p>
    </template>
  </dialog>
</template>

<style scoped>
dialog { width:min(680px,94vw); overflow-wrap:anywhere; }
.controls,.row { display:flex; gap:8px; flex-wrap:wrap; margin-block:10px; }
.job { width:100%; display:grid; grid-template-columns:minmax(0,1fr) auto; padding:12px 0; border-bottom:1px solid var(--line); text-align:left; white-space:normal; }
progress { width:100%; accent-color:var(--accent); }
select { color:inherit; background:var(--panel); padding:8px; }
li { margin-block:8px; }
@media(max-width:520px){.job{grid-template-columns:1fr}}
</style>
