<script setup lang="ts">
import { ref, shallowRef, watch } from 'vue'
import { explain } from '../api/catalog'
import { unusedImages, type UnusedPage } from '../api/file-usage'

const open = ref(false)
const cursors = ref<string[]>([])
const page = shallowRef<UnusedPage>()
const error = ref('')
const retry = ref(0)

function next() {
  const last = page.value?.items.at(-1)
  if (last && page.value?.more) cursors.value.push(last.id)
}

watch([open, () => cursors.value.at(-1), retry], async ([visible, after], _, cleanup) => {
  page.value = undefined
  error.value = ''
  if (!visible) return
  const controller = new AbortController()
  cleanup(() => controller.abort())
  try {
    const result = await unusedImages(after, controller.signal)
    if (!controller.signal.aborted) page.value = result
  } catch (cause) {
    if (!controller.signal.aborted) error.value = explain(cause)
  }
})
</script>

<template>
  <button :aria-expanded="open" @click="open = !open; cursors = []">{{ open ? '收起清单' : '预览未引用图片' }}</button>
  <section v-if="open" aria-label="未引用图片">
    <p>已排除在册、回收站网站及团队图标库引用的图片。翻页时重新核对引用，预览不会删除文件。</p>
    <p v-if="error" role="alert">{{ error }} <button @click="retry++">重试</button></p>
    <p v-else-if="!page" role="status">正在核对引用…</p>
    <template v-else>
      <p>当前未引用 {{ page.total.toLocaleString() }} 个，预计可释放 {{ page.total_bytes.toLocaleString() }} 字节。</p>
      <p v-if="!page.items.length">当前页没有未引用图片。</p>
      <ul v-else><li v-for="item in page.items" :key="item.id"><code>{{ item.id }}</code> · {{ item.size.toLocaleString() }} 字节</li></ul>
      <button :disabled="!cursors.length" @click="cursors.pop()">上一页</button>
      <button :disabled="!page.more" @click="next">下一页</button>
    </template>
  </section>
</template>

<style scoped>
code { overflow-wrap:anywhere }
</style>
