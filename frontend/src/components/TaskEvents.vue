<script setup lang="ts">
import { ref, shallowRef, watch } from 'vue'
import { explain } from '../api/catalog'
import { taskEvents, taskLabels, type Task } from '../api/tasks'

const props = defineProps<{ task:Task }>()
const open = ref(false)
const page = shallowRef<Awaited<ReturnType<typeof taskEvents>>>()
const cursors = ref<number[]>([])
const error = ref('')
const retry = ref(0)
const time = new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Shanghai', dateStyle:'short',timeStyle:'medium'})
function older() {
  const last = page.value?.items.at(-1)
  if (last && page.value?.more) cursors.value.push(last.version)
}
function latest() {
  cursors.value = []
  retry.value++
}
// 固定当前页，快速执行中的任务仅提示新版本，不在每次检查点后重读整页。
watch([open, () => cursors.value.at(-1), retry], async ([visible, before], _, cleanup) => {
  error.value = ''
  page.value = undefined
  if (!visible) return
  const controller = new AbortController()
  cleanup(() => controller.abort())
  try {
    const result = await taskEvents(props.task.id, before, controller.signal)
    if (!controller.signal.aborted) page.value = result
  } catch (cause) {
    if (!controller.signal.aborted) error.value = explain(cause)
  }
})
</script>

<template>
  <button :aria-expanded="open" @click="open = !open; cursors = []">{{ open ? '收起执行日志' : '查看执行日志' }}</button>
  <section v-if="open" aria-label="执行日志">
    <p v-if="error" role="alert">{{ error }} <button @click="retry++">重试读取日志</button></p>
    <p v-else-if="!page" role="status">正在读取执行日志…</p>
    <template v-else>
      <p v-if="!page.items.length">此任务暂无执行日志，旧版本未记录的操作无法追溯。</p>
      <p v-else>按任务版本从新到旧排列，时间为北京时间。</p>
      <button @click="latest">{{ !cursors.length && task.version > (page.items[0]?.version ?? task.version) ? '有新记录，刷新日志' : '查看最新日志' }}</button>
      <button v-if="cursors.length" @click="cursors.pop()">较新记录</button>
      <button v-if="page.more" @click="older">较早记录</button>
      <ul><li v-for="item in page.items" :key="item.version">
        <time :datetime="item.occurred_at">{{ time.format(Date.parse(item.occurred_at)) }}</time>
        · #{{ item.version }} {{ taskLabels[item.status] }} · 成功 {{ item.succeeded }} · 失败 {{ item.failed }}
      </li></ul>
    </template>
  </section>
</template>
