<script setup lang="ts">
import { randomId } from '../utils/random-id'
import { computed, onBeforeUnmount, ref, shallowRef, watch } from 'vue'
import { explain } from '../api/catalog'
import {
  cleanupSummary, fileCleanupState, migrateStorage, runFileCleanup, saveCleanupPolicy, storageLabels,
  storageStatus, type CleanupPreview, type CleanupResult, type StorageStatus,
} from '../api/storage'
import { useTasks } from '../stores/tasks'

const props = defineProps<{ active: boolean }>()
const jobs = useTasks()
const status = shallowRef<StorageStatus | null>(null)
const statusError = ref('')
const migrating = ref<'s3' | 'local' | null>(null)
const migrateError = ref('')
const confirmMigrate = ref<'s3' | 'local' | null>(null)
let migrateAttempt = { target: '', key: '' }
let statusController: AbortController | undefined

const policy = shallowRef<{ version: number; temp_retention_hours: number } | null>(null)
const preview = shallowRef<CleanupPreview | null>(null)
const cleanupError = ref('')
const cleanupNotice = ref('')
const hoursDraft = ref(24)
const hoursBusy = ref(false)
const cleanupBusy = ref(false)
const confirmCleanup = ref(false)
const lastResult = shallowRef<CleanupResult | null>(null)
let policyAttempt = { body: '', key: '' }
let cleanupAttempt = { body: '', key: '' }
let cleanupController: AbortController | undefined
const hoursChanged = computed(() => !!policy.value && Number.isInteger(hoursDraft.value) && hoursDraft.value >= 1 && hoursDraft.value <= 720 && hoursDraft.value !== policy.value.temp_retention_hours)
const cleanOptions = ref({ unreferenced: true, temporary: true })
const target = computed<'s3' | 'local'>(() => status.value?.active === 's3' ? 'local' : 's3')
const targetLabel = computed(() => status.value ? storageLabels[target.value] : '')
const date = new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', dateStyle: 'short', timeStyle: 'medium' })

async function loadStatus() {
  statusController?.abort()
  const controller = statusController = new AbortController()
  statusError.value = ''
  try {
    const value = await storageStatus(controller.signal)
    if (!controller.signal.aborted) status.value = value
  } catch (cause) {
    if (!controller.signal.aborted) statusError.value = explain(cause)
  }
}

async function loadCleanup() {
  cleanupController?.abort()
  const controller = cleanupController = new AbortController()
  cleanupError.value = ''
  try {
    const value = await fileCleanupState(controller.signal)
    if (controller.signal.aborted) return
    policy.value = value.config
    preview.value = value.preview
    hoursDraft.value = value.config.temp_retention_hours
  } catch (cause) {
    if (!controller.signal.aborted) cleanupError.value = explain(cause)
  }
}

function refresh() {
  if (!props.active) return
  void loadStatus()
  void loadCleanup()
}

async function submitMigration() {
  if (!status.value || !confirmMigrate.value || migrating.value) return
  const choice = confirmMigrate.value
  migrating.value = choice
  migrateError.value = ''
  try {
    const body = JSON.stringify(choice)
    if (migrateAttempt.target !== body) migrateAttempt = { target: body, key: randomId() }
    const taskId = await migrateStorage(choice, migrateAttempt.key)
    migrateAttempt = { target: '', key: '' }
    confirmMigrate.value = null
    // 迁移任务需要进度反馈，由任务中心展示；保留当前存储状态直到切换成功。
    await loadStatus()
    jobs.track(taskId)
  } catch (cause) {
    migrateError.value = explain(cause)
  } finally {
    migrating.value = null
  }
}

async function saveHours() {
  if (!policy.value || !hoursChanged.value || hoursBusy.value) return
  hoursBusy.value = true
  cleanupError.value = ''
  cleanupNotice.value = ''
  try {
    const body = JSON.stringify([policy.value.version, hoursDraft.value])
    if (policyAttempt.body !== body) policyAttempt = { body, key: randomId() }
    const saved = await saveCleanupPolicy(policy.value.version, hoursDraft.value, policyAttempt.key)
    policyAttempt = { body: '', key: '' }
    policy.value = { version: saved.version, temp_retention_hours: saved.temp_retention_hours }
    cleanupNotice.value = `临时与导出文件保留期已保存为 ${saved.temp_retention_hours} 小时。`
    await loadCleanup()
  } catch (cause) {
    cleanupError.value = explain(cause)
  } finally {
    hoursBusy.value = false
  }
}

async function executeCleanup() {
  if (cleanupBusy.value || !confirmCleanup.value) return
  cleanupBusy.value = true
  cleanupError.value = ''
  cleanupNotice.value = ''
  try {
    const body = JSON.stringify(cleanOptions.value)
    if (cleanupAttempt.body !== body) cleanupAttempt = { body, key: randomId() }
    const result = await runFileCleanup(true, cleanOptions.value.unreferenced, cleanOptions.value.temporary, cleanupAttempt.key)
    cleanupAttempt = { body: '', key: '' }
    lastResult.value = result
    confirmCleanup.value = false
    cleanupNotice.value = `已清理 ${result.deleted_total} 个对象，释放 ${result.freed_bytes.toLocaleString('zh-CN')} 字节${result.failed ? `，${result.failed} 个失败` : ''}。`
    await loadCleanup()
  } catch (cause) {
    cleanupError.value = explain(cause)
  } finally {
    cleanupBusy.value = false
  }
}

function reset() {
  statusController?.abort()
  cleanupController?.abort()
  statusController = cleanupController = undefined
  status.value = null
  policy.value = null
  preview.value = null
  statusError.value = cleanupError.value = cleanupNotice.value = migrateError.value = ''
  confirmMigrate.value = null
  confirmCleanup.value = false
  migrating.value = null
  lastResult.value = null
}

watch(() => props.active, visible => {
  if (visible) refresh()
  else reset()
}, { immediate: true })
onBeforeUnmount(reset)
</script>

<template>
  <section v-if="active" aria-label="存储迁移与清理" class="storage-ops">
    <h3>存储迁移与清理</h3>
    <p v-if="status">当前主存储：{{ storageLabels[status.active] }}（部署配置：{{ storageLabels[status.configured] }}{{ status.overridden ? '，已由迁移切换，重启后继续生效' : '' }}{{ status.migrated_at ? `，最近切换 ${date.format(Date.parse(status.migrated_at))}` : '' }}）。</p>
    <p v-if="statusError" role="alert">{{ statusError }} <button type="button" @click="loadStatus">重试存储状态</button></p>
    <template v-if="status">
      <p>可迁移到 {{ targetLabel }}：先在目标存储复制并逐项校验大小与 SHA-256，全部一致后才切换；失败时保留原存储供访问。迁移保留文件标识、引用及回收站资源，不改变备份位置。</p>
      <p v-if="migrateError" role="alert">{{ migrateError }}</p>
      <button v-if="!confirmMigrate" type="button" :disabled="!!migrating" @click="confirmMigrate = target">迁移到 {{ targetLabel }}</button>
      <div v-else class="confirm">
        <p role="alert">将把现有 {{ status.active === 'local' ? '本地' : 'S3' }} 文件复制到 {{ targetLabel }} 并校验后切换主存储。部署配置也需要改为 {{ target }} 后重启，迁移前建议先完成一次备份。</p>
        <button type="button" :disabled="!!migrating" @click="confirmMigrate = null">取消</button>
        <button type="button" :disabled="!!migrating" @click="submitMigration">{{ migrating ? '正在提交…' : `确认迁移到 ${targetLabel}` }}</button>
      </div>
    </template>

    <section aria-label="文件清理" class="cleanup">
      <h4>文件清理</h4>
      <p>回收站中的网站仍视为引用，仅清理无任何在册、回收站或团队图标库引用的登记文件；清理前先预览数量与预计释放空间。备份与当前正在写入的临时文件不在此范围；超过保留期的规范命名临时与导出文件由后台定期自动清理，仍可在此手动清理。</p>
      <template v-if="policy && preview">
        <label>临时与导出文件保留（小时）
          <input v-model.number="hoursDraft" type="number" min="1" max="720" :disabled="hoursBusy || cleanupBusy">
        </label>
        <button type="button" :disabled="!hoursChanged || hoursBusy || cleanupBusy" @click="saveHours">{{ hoursBusy ? '正在保存…' : '保存保留时间' }}</button>
        <p>当前保留 {{ preview.temp_retention_hours }} 小时；最近定期检查 {{ preview.last_check_at ? date.format(Date.parse(preview.last_check_at)) : '尚未执行' }}，超过保留期的临时与导出文件由后台定期自动清理，无引用登记文件仍需确认后清理。</p>
        <p role="status">清理预览：{{ cleanupSummary(preview) }}，合计 {{ preview.total_count }} 个、预计释放 {{ preview.total_bytes.toLocaleString('zh-CN') }} 字节。</p>
        <label><input type="checkbox" v-model="cleanOptions.temporary" :disabled="cleanupBusy || confirmCleanup">清理过期临时与导出文件</label>
        <label><input type="checkbox" v-model="cleanOptions.unreferenced" :disabled="cleanupBusy || confirmCleanup">清理无引用登记文件</label>
        <button type="button" :disabled="cleanupBusy || (!cleanOptions.temporary && !cleanOptions.unreferenced)" @click="loadCleanup">刷新预览</button>
        <template v-if="!confirmCleanup">
          <button type="button" :disabled="cleanupBusy || !preview.total_count || (!cleanOptions.temporary && !cleanOptions.unreferenced)" @click="confirmCleanup = true">清理所选范围…</button>
        </template>
        <div v-else class="confirm">
          <p role="alert">将永久清理{{ cleanOptions.unreferenced ? '无引用登记文件' : '' }}{{ cleanOptions.unreferenced && cleanOptions.temporary ? '与' : '' }}{{ cleanOptions.temporary ? '过期临时和导出文件' : '' }}，合计 {{ preview.total_count }} 个、预计释放 {{ preview.total_bytes.toLocaleString('zh-CN') }} 字节，无法恢复。</p>
          <button type="button" :disabled="cleanupBusy" @click="confirmCleanup = false">取消</button>
          <button type="button" :disabled="cleanupBusy" @click="executeCleanup">{{ cleanupBusy ? '正在清理…' : '确认清理' }}</button>
        </div>
        <p v-if="lastResult" role="status">{{ cleanupNotice }}</p>
        <p v-else-if="cleanupNotice">{{ cleanupNotice }}</p>
      </template>
      <p v-else-if="cleanupError" role="alert">{{ cleanupError }} <button type="button" @click="loadCleanup">重试清理预览</button></p>
      <p v-else-if="active" role="status">正在读取清理预览…</p>
    </section>
  </section>
</template>

<style scoped>
.storage-ops { border-top: 1px solid var(--line); margin-top: 16px; padding-top: 12px; display: grid; gap: 10px }
.cleanup { border: 1px solid var(--line); border-radius: var(--radius); padding: 12px; display: grid; gap: 8px }
.cleanup label { display: grid; gap: 4px; font-size: 14px; max-width: 300px }
.confirm { display: flex; flex-wrap: wrap; gap: 8px; align-items: center }
p { margin-block: 6px; overflow-wrap: anywhere }
</style>
