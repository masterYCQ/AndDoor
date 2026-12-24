<script setup lang="ts">
import { onBeforeUnmount, ref, shallowRef } from 'vue'
import { verifyBackup } from '../api/backups'
import { explain } from '../api/catalog'

const props = defineProps<{ id: string }>()
const result = shallowRef<Awaited<ReturnType<typeof verifyBackup>>>()
const error = ref('')
const busy = ref(false)
const dates = new Intl.DateTimeFormat('zh-CN', { timeZone:'Asia/Shanghai', dateStyle:'medium', timeStyle:'medium' })
const databases = { sqlite: 'SQLite', postgresql: 'PostgreSQL' }
const storageTypes = { local: '本地文件', s3: 'S3 兼容对象存储' }
let request: AbortController | undefined

async function check() {
  if (busy.value) return
  const controller = request = new AbortController()
  busy.value = true
  result.value = undefined
  error.value = ''
  try {
    const summary = await verifyBackup(props.id, controller.signal)
    if (!controller.signal.aborted) result.value = summary
  } catch (cause) {
    if (!controller.signal.aborted) error.value = explain(cause)
  } finally {
    busy.value = false
  }
}
onBeforeUnmount(() => request?.abort())
</script>

<template>
  <div>
    <button :disabled="busy" @click="check">{{ busy ? '正在校验备份…' : error ? '重试完整性校验' : '校验文件完整性' }}</button>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-if="result" role="status">
      {{ dates.format(Date.parse(result.checkedAt)) }}（北京时间）包结构、摘要与行数校验通过。
      格式 v{{ result.format }} · 数据库版本 {{ result.revision }} · 网站 {{ result.websites }}（含回收站） · 分类 {{ result.categories }} · 文件 {{ result.files }}。
      备份标注的来源为 {{ result.databaseType ? databases[result.databaseType] : '未知数据库' }}、{{ result.storageType ? storageTypes[result.storageType] : '未知存储' }}。
      恢复前仍需核对业务数据和差异。
    </p>
  </div>
</template>
