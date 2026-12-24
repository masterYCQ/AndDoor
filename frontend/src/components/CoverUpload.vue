<script setup lang="ts">
import { randomId } from "../utils/random-id";
import { onBeforeUnmount, reactive, ref, watch } from 'vue'
import { explain, type Site } from '../api/catalog'
import { uploadCover } from '../api/files'
import { drawCover, encodeCover, openCover } from '../utils/cover-crop'

const props = defineProps<{site: Site}>()
const emit = defineEmits<{saved: []; saving: [active: boolean]}>()
const site = { ...props.site }
const source = ref<'upload' | 'screenshot'>('upload')
const canvas = ref<HTMLCanvasElement>()
const defaults = { ratio: 420 / 156, zoom: 100, x: 50, y: 50 }
const crop = reactive({ ...defaults })
const confirmed = ref(false)
const ready = ref(false)
const loading = ref(false)
const busy = ref(false)
const error = ref('')
let bitmap: ImageBitmap | undefined
let revision = 0
let attempt: { key: string; image: Blob } | undefined

function clearImage() {
  revision++
  bitmap?.close()
  bitmap = undefined
  attempt = undefined
  confirmed.value = ready.value = loading.value = false
  error.value = ''
  if (canvas.value) canvas.value.width = 0
  Object.assign(crop, defaults)
}

function preview() {
  confirmed.value = ready.value = false
  attempt = undefined
  error.value = ''
  if (!bitmap || !canvas.value) return
  try {
    drawCover(canvas.value, bitmap, crop)
    ready.value = true
  } catch (cause) { error.value = explain(cause) }
}

async function choose(event: Event) {
  const input = event.target
  if (!(input instanceof HTMLInputElement) || busy.value) return
  const file = input.files?.[0]
  input.value = ''
  if (!file) return
  clearImage()
  const current = revision
  loading.value = true
  try {
    const image = await openCover(file)
    if (current !== revision) return image.close()
    bitmap = image
    preview()
  } catch (cause) {
    if (current === revision) error.value = cause instanceof Error ? cause.message : '图片读取失败'
  } finally {
    if (current === revision) loading.value = false
  }
}

async function submit() {
  if (!canvas.value || !confirmed.value || busy.value || !ready.value) return
  const current = revision
  busy.value = true
  emit('saving', true)
  error.value = ''
  try {
    if (!attempt) {
      const image = await encodeCover(canvas.value)
      if (current !== revision) return
      attempt = { key: randomId(), image }
    }
    await uploadCover(site, attempt.image, source.value, attempt.key)
    if (current === revision) emit('saved')
  } catch (cause) {
    if (current === revision) error.value = explain(cause)
  } finally { busy.value = false; emit('saving', false) }
}

watch([crop, source], preview, { flush: 'sync' })
onBeforeUnmount(clearImage)
</script>

<template>
  <details>
    <summary>{{ site.cover_image ? '替换共享封面' : '上传封面或截图' }}</summary>
    <fieldset :disabled="busy">
      <legend>仅共享裁剪后的画面</legend>
      <label>图片来源<select v-model="source"><option value="upload">手动上传</option><option value="screenshot">我提供的截图</option></select></label>
      <label>选择封面图片（PNG、JPEG、WebP，最多 4 MiB）<input type="file" accept="image/png,image/jpeg,image/webp" :disabled="loading" @change="choose"></label>
      <span v-if="loading" role="status">正在本地读取…</span>
      <canvas v-show="ready" ref="canvas" aria-label="封面裁剪预览" />
      <template v-if="ready">
        <label>宽高比<select v-model="crop.ratio"><option :value="defaults.ratio">卡片</option><option :value="16/9">16:9</option><option :value="4/3">4:3</option><option :value="1">1:1</option></select></label>
        <label>缩放 {{ crop.zoom }}%<input v-model.number="crop.zoom" type="range" min="100" max="400"></label>
        <label>水平定位 {{ crop.x }}%<input v-model.number="crop.x" type="range" min="0" max="100"></label>
        <label>垂直定位 {{ crop.y }}%<input v-model.number="crop.y" type="range" min="0" max="100"></label>
        <button type="button" @click="Object.assign(crop, defaults)">重置取景</button>
        <label><input v-model="confirmed" type="checkbox">{{ source === 'screenshot' ? '我已检查截图中的敏感信息，确认将预览区域共享给全员' : '确认将预览区域共享给全员' }}</label>
        <button type="button" :disabled="!confirmed" @click="submit">{{ busy ? '上传中…' : '保存共享图片封面' }}</button>
      </template>
      <button v-if="ready || loading || error" type="button" @click="clearImage">取消选图</button>
      <p v-if="error" role="alert">{{ error }}</p>
    </fieldset>
  </details>
</template>

<style scoped>
summary { cursor:pointer; padding-block:10px }
fieldset { display:grid; grid-template-columns:minmax(0,1fr); min-width:0; gap:10px; border:1px solid var(--line); border-radius:var(--radius) }
canvas { display:block; width:100%; max-height:40vh; object-fit:contain }
input, select { max-width:100%; min-width:0 }
label { display:flex; align-items:center; flex-wrap:wrap; gap:6px }
input[type=range] { flex:1 }
</style>
