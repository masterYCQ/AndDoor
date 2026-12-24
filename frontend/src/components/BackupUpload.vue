<script setup lang="ts">
import { randomId } from "../utils/random-id";
import { onBeforeUnmount, ref, shallowRef } from 'vue'
import { uploadPackage } from '../api/backup-upload'
import { explain } from '../api/catalog'

const emit = defineEmits<{ refresh:[] }>()
const file = shallowRef<File>()
const busy = ref(false)
const progress = ref(0)
const message = ref('')
let request:AbortController | undefined
let key = ''
function choose(event:Event) {
  if (!(event.target instanceof HTMLInputElement)) return
  const selected = event.target.files?.[0]
  event.target.value = ''
  file.value = undefined
  message.value = ''
  if (!selected) return
  if (!selected.size || selected.size>128*1024*1024 || !selected.name.toLowerCase().endsWith('.zip')) {
    message.value = '请选择不超过 128 MiB 的非空 ZIP 文件'
    return
  }
  file.value = selected
  key = randomId()
}
async function submit() {
  if (busy.value || !file.value) return
  const controller = request = new AbortController()
  busy.value = true
  progress.value = 0
  message.value = ''
  try {
    await uploadPackage(file.value,key,controller.signal,value=>{progress.value=value})
    if (controller.signal.aborted) return
    message.value = '校验通过，备份已锁定。共享目录未改变。'
    file.value = undefined
    emit('refresh')
  } catch (error) {
    message.value = controller.signal.aborted ? '已停止等待，请核对清单。服务端可能已完成登记。' : explain(error)
  } finally { busy.value = false }
}
onBeforeUnmount(()=>request?.abort())
</script>
<template>
  <details>
    <summary>上传备份 ZIP</summary>
    <p>仅上传来源可信的备份。校验通过后全员可下载，不会自动恢复。最大 128 MiB。</p>
    <input type="file" accept=".zip" aria-label="选择备份 ZIP" :disabled="busy" @change="choose">
    <p v-if="file">{{ file.name }} · {{ file.size.toLocaleString() }} 字节</p>
    <button v-if="file && !busy" @click="submit">上传并校验</button>
    <template v-if="busy">
      <progress aria-label="上传进度" :value="progress" max="100" />
      {{ progress===100 ? '正在校验' : `${progress}%` }}
      <button @click="request?.abort()">停止等待</button>
    </template>
    <p v-if="message" role="status">{{ message }}</p>
  </details>
</template>
<style scoped>input { max-width:100% } summary { cursor:pointer }</style>
