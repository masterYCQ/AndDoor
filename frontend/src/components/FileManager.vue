<script setup lang="ts">
import { randomId } from "../utils/random-id";
import { computed, onBeforeUnmount, ref, shallowRef } from 'vue'
import { checkStorage, clearThumbnails, fileUsage, purposes } from '../api/file-usage'
import { explain } from '../api/catalog'

import { taskCommand } from '../api/tasks'
import { useTasks } from '../stores/tasks'
import UnusedImages from './UnusedImages.vue'
import StorageManager from './StorageManager.vue'

const jobs = useTasks()
const batch = ref(1)
const sending = ref(false)
let attempt: {page:number;key:string;target?:'thumbnails'} | undefined
const modal = ref<HTMLDialogElement>()
const report = shallowRef<Awaited<ReturnType<typeof fileUsage>>>()
const batches = computed(() => Math.ceil((report.value?.objects ?? 0) / 500))
async function verify(target?: 'thumbnails') {
  if (sending.value || !Number.isInteger(batch.value) || batch.value < 1 || batch.value > batches.value) return
  sending.value = true
  error.value = ''
  try {
    if (attempt?.page !== batch.value || attempt?.target !== target) attempt = {page:batch.value,key:randomId(),target}
    const id = await taskCommand(attempt.key,{page:batch.value},undefined,target)
    attempt = undefined
    modal.value?.close()
    jobs.track(id)
  } catch (e) { error.value = explain(e) }
  finally { sending.value = false }
}
const checking = ref(false)
const checkError = ref('')
const checkReport = shallowRef<Awaited<ReturnType<typeof checkStorage>>>()
let storageRequest: AbortController | undefined
async function inspectStorage() {
  if (checking.value) return
  storageRequest?.abort()
  const controller = storageRequest = new AbortController()
  checking.value = true
  checkError.value = ''
  try {
    const result = await checkStorage(controller.signal)
    if (!controller.signal.aborted) checkReport.value = result
  } catch (cause) {
    if (!controller.signal.aborted) {
      checkReport.value = undefined
      checkError.value = explain(cause)
    }
  } finally {
    if (storageRequest === controller) checking.value = false
  }
}
const error = ref('')
const loading = ref(false)
let request:AbortController | undefined
const bytes = (value:number) => `${value.toLocaleString('zh-CN')} 字节`
async function load() {
  if (!modal.value?.open) {
    modal.value?.showModal()
    dialogOpen.value = true
  }
  request?.abort()
  const controller = request = new AbortController()
  loading.value = true
  error.value = ''
  try {
    const result = await fileUsage(controller.signal)
    if (!controller.signal.aborted) {
      report.value = result
      if (batch.value > batches.value) batch.value = 1
    }
  } catch (e) {
    if (!controller.signal.aborted) error.value = explain(e)
  } finally {
    if (request === controller) loading.value = false
  }
}
const confirming = ref(false)
const clearing = ref(false)
const notice = ref('')
async function rebuild() {
  if (clearing.value || !confirming.value) return
  clearing.value = true
  error.value = notice.value = ''
  try {
    await clearThumbnails()
    if (!modal.value?.open) return
    confirming.value = false
    notice.value = '已清除服务端缩略图缓存，下次读取时按需重建。'
    await load()
  } catch (cause) {
    if (modal.value?.open) error.value = explain(cause)
  } finally { clearing.value = false }
}
const dialogOpen = ref(false)
function stop() {
  dialogOpen.value = false
  confirming.value = false
  notice.value = ''
  request?.abort()
  request = undefined
  storageRequest?.abort()
  storageRequest = undefined
  checking.value = false
  report.value = undefined
  checkReport.value = undefined
  checkError.value = ''
}
onBeforeUnmount(stop)
</script>
<template>
  <button @click="load">文件管理</button>
  <dialog ref="modal" aria-label="文件管理" @close="stop">
    <div class="row"><h2>图标与封面存储</h2><button @click="modal?.close()">关闭</button></div>
    <p>统计已登记的上传图标、封面和共享截图，不含自动获取的内嵌图标和浏览器个人背景。</p>
    <button :disabled="loading" @click="load">{{ loading ? '正在读取…' : error ? '重试' : '刷新占用' }}</button>
    <div class="row">
      <button :disabled="checking" @click="inspectStorage">{{ checking ? '正在检查存储…' : '检查存储配置与读写' }}</button>
    </div>
    <p v-if="checkError" role="alert">{{ checkError }} <button @click="inspectStorage">重试存储检查</button></p>
    <section v-if="checkReport" aria-label="存储检查结果">
      <p v-if="checkReport.storage_type === 'remote'">当前部署标注为对象存储，本地目录读写探针不适用。</p>
      <template v-else-if="checkReport.storage_type === 's3'">
        <p role="status">S3 兼容对象存储检查：{{ checkReport.root_exists ? '存储桶可访问' : '存储桶不可访问' }}，{{ checkReport.readable ? '可读取' : '不可读取' }}，{{ checkReport.writable ? '可写入' : '不可写入' }}，{{ checkReport.cleanup ? '探针已清理' : '探针清理失败，请人工核对存储桶' }}。</p>
        <small>检查只创建、读取并删除自身临时探针对象，不修改已上传文件。对象存储不提供通用剩余空间。</small>
      </template>
      <template v-else>
        <p role="status">本地存储检查：目录{{ checkReport.root_exists ? '已就绪' : '不可用' }}，结构{{ checkReport.layout_valid ? '正常' : '异常' }}，{{ checkReport.readable ? '可读取' : '不可读取' }}，{{ checkReport.writable ? '可写入' : '不可写入' }}，{{ checkReport.cleanup ? '探针已清理' : '探针清理失败，请人工核对存储目录' }}。可用空间 {{ checkReport.free === null ? '未知' : bytes(checkReport.free) }}。</p>
        <small>检查只创建并删除自身临时探针，不修改已上传文件。可写入不等于剩余空间充足。</small>
      </template>
    </section>
    <p v-if="error" role="alert">{{ error }}</p>
    <template v-if="report">
      <p>存储卷可用空间 · {{ report.available_bytes === null ? '未知' : bytes(report.available_bytes) }}</p>
      <p>服务端缩略图缓存 · {{ report.thumbnails.items }} 张，{{ bytes(report.thumbnails.bytes) }} / {{ bytes(report.thumbnails.limit) }}。缓存淘汰后按需重建。</p>
      <button v-if="!confirming" :disabled="loading || clearing || !report.thumbnails.items" @click="confirming=true">按需重建缩略图</button>
      <div v-else>
        <p>清除全员共用的服务端缩略图缓存？原图和浏览器缓存会保留，后续首次读取可能较慢。</p>
        <button :disabled="clearing" @click="confirming=false">取消</button>
        <button :disabled="clearing || loading" @click="rebuild">确认清除缩略图缓存</button>
      </div>
      <p v-if="notice" role="status">{{ notice }}</p>
      <p v-if="!report.objects">尚未上传图标或封面。</p>
      <template v-else>
        <p>{{ report.objects }} 个文件共 {{ bytes(report.bytes) }}，被引用 {{ report.references }} 次。去重节省 {{ bytes(report.saved_bytes) }}。</p>
        <details>
          <summary>按用途查看图片占用</summary>
          <p>每个文件只统计一次。用于多种用途的图片单独列入跨用途共用。</p>
          <ul><li v-for="(label,key) in purposes" :key="key">{{ label }} · {{ report[key] }} 个，{{ bytes(report[`${key}_bytes`]) }}</li></ul>
        </details>
        <p>回收站引用 {{ report.trash_references }} 次，独占 {{ bytes(report.trash_bytes) }}。与在册网站共用的文件不计入独占空间。</p>
        <p>未引用 {{ report.unused }} 个，共 {{ bytes(report.unused_bytes) }}。未引用文件仍需核对保留期与备份引用。</p>
        <UnusedImages v-if="!loading && report.unused" />
        <h3>文件完整性检查</h3>
        <p>按文件编号每批最多 500 个，共 {{ batches }} 批。检查大小与 SHA-256，不修改文件。</p>
        <label v-if="batches > 1">检查批次<input type="number" v-model.number="batch" min="1" :max="batches" :disabled="sending"></label>
        <button :disabled="sending || loading || !Number.isInteger(batch) || batch < 1 || batch > batches" @click="verify()">后台检查第 {{ batch }} 批</button>
        <h3>缩略图重建</h3>
        <p>按文件编号每批最多 500 个，共 {{ batches }} 批。后台强制重建各展示尺寸缩略图，原图、共享引用与文件登记保持不变。</p>
        <button :disabled="sending || loading || !Number.isInteger(batch) || batch < 1 || batch > batches" @click="verify('thumbnails')">后台重建第 {{ batch }} 批缩略图</button>
        <h3>占用最大的 10 张图片</h3>
        <ol><li v-for="item in report.largest" :key="item.id">
          <code>{{ item.id }}</code><br>{{ bytes(item.size) }} · 在册引用 {{ item.refs-item.trash }} · 回收站引用 {{ item.trash }}
        </li></ol>
      </template>
    </template>
    <StorageManager :active="dialogOpen" />
  </dialog>
</template>
<style scoped>
dialog { width:min(94vw,560px); overflow-wrap:anywhere }
li { margin-block:12px }
</style>
