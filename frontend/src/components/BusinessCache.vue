<script setup lang="ts">
import { onMounted, onUnmounted, ref } from 'vue'
import { businessCache } from '../api/catalog'

const status = ref<Awaited<ReturnType<typeof businessCache>>>()
const confirming = ref(false)
const busy = ref(false)
const message = ref('')
const controller = new AbortController()

/** 清理请求结果不明时只允许重新读取，避免自动重复清理。 */
async function update(action: 'read' | 'clear') {
  if (busy.value) return
  busy.value = true
  confirming.value = false
  message.value = ''
  try {
    status.value = await businessCache(action, controller.signal)
    if (action === 'clear') message.value = '已清除，后续访问会自动重建。'
  } catch {
    if (controller.signal.aborted) return
    status.value = undefined
    message.value = action === 'clear' ? '无法确认清除结果，请重新读取状态。' : '读取失败，请重试。'
  } finally {
    busy.value = false
  }
}

onMounted(() => update('read'))
onUnmounted(() => controller.abort())
</script>

<template>
  <section aria-label="服务端业务缓存">
    <h3>服务端业务缓存</h3>
    <div role="status" aria-live="polite">
      <p v-if="busy">正在处理…</p>
      <p v-else-if="status">{{ status.entries }} 条缓存 · 估算 {{ status.bytes.toLocaleString() }} 字节</p>
      <p v-else>条目及占用未知</p>
      <p v-if="message">{{ message }}</p>
    </div>
    <p>所有成员共享分类、全局设置、统计概览和团队热门缓存。清除后首次读取可能稍慢，不删除网站、统计或个人数据。</p>
    <div v-if="confirming" class="row">
      <button @click="confirming = false">取消</button>
      <button class="primary" @click="update('clear')">确认清除</button>
    </div>
    <div v-else class="row">
      <button :disabled="busy" @click="update('read')">{{ status ? '刷新状态' : '重试' }}</button>
      <button :disabled="busy || !status || !status.entries" @click="confirming = true">清除服务端缓存</button>
    </div>
  </section>
</template>

<style scoped>
section { border-top: 1px solid var(--line); margin-top: 1rem; padding-bottom: 1rem; }
.row { flex-wrap: wrap; }
</style>
