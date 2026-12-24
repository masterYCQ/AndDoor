<script setup lang="ts">
import { onBeforeUnmount, ref, shallowRef } from 'vue'
import { backupUsage } from '../api/backups'
import { explain } from '../api/catalog'

const usage = shallowRef<Awaited<ReturnType<typeof backupUsage>>>()
const busy = ref(false)
const problem = ref('')
let request: AbortController | undefined
async function refresh() {
  if (busy.value) return
  const controller = request = new AbortController()
  busy.value = true
  problem.value = ''
  try {
    const value = await backupUsage(controller.signal)
    if (!controller.signal.aborted) usage.value = value
  } catch (error) {
    if (!controller.signal.aborted) problem.value = explain(error)
  } finally {
    busy.value = false
  }
}
onBeforeUnmount(() => request?.abort())
</script>

<template>
  <section aria-label="备份空间">
    <button :disabled="busy" @click="refresh">{{ busy ? '正在盘点…' : problem ? '重试盘点' : '盘点全部备份空间' }}</button>
    <p v-if="problem" role="alert">{{ problem }}</p>
    <p v-if="usage" role="status">
      上次盘点的 {{ usage.available }} 份 ZIP 共 {{ usage.bytes.toLocaleString() }} 字节，另有 {{ usage.unavailable }} 份文件不可用。
      备份卷可用空间 {{ usage.free === null ? '未知' : `${usage.free.toLocaleString()} 字节` }}。
      盘点仅检查登记文件的大小，未校验内容。
    </p>
  </section>
</template>
