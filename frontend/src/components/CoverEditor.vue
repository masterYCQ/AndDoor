<script setup lang="ts">
import { randomId } from "../utils/random-id";
import { ref } from 'vue'
import { explain, save, type Site } from '../api/catalog'
import { automaticCover, paletteFor, paletteLabels, parseCover, templates } from '../utils/cover'
import ArtCover from './ArtCover.vue'
import SiteCover from './SiteCover.vue'
import CoverUpload from './CoverUpload.vue'

const props = defineProps<{site:Site; iconHue?:number}>()
const emit = defineEmits<{saved:[]; saving:[active:boolean]}>()
const original = { ...props.site }
const saved = parseCover(original.cover)
const draft = ref(saved ? structuredClone(saved) : automaticCover(original.name, original.category_id, 0, props.iconHue))
const busy = ref(false)
const error = ref('')
const reset = ref(false)
let attempt = { body:'', key:'' }
function regenerate() {
  const next = automaticCover(original.name, original.category_id, crypto.getRandomValues(new Uint32Array(1))[0])
  if (draft.value.palette) next.palette = draft.value.palette
  draft.value = next
}
async function submit() {
  if (busy.value || (reset.value && draft.value.locked)) return
  const data = {version:original.version, cover:reset.value ? null : draft.value}
  busy.value = true
  emit('saving', true)
  error.value = ''
  try {
    const body = JSON.stringify(data)
    if (body !== attempt.body) attempt = {body,key:randomId()}
    await save('put',`/websites/${encodeURIComponent(original.id)}/cover`,data,attempt.key)
    emit('saved')
  } catch (cause) { error.value = explain(cause) }
  finally { busy.value = false; emit('saving', false) }
}
</script>

<template>
  <details v-if="original.cover_image">
    <summary>{{ original.cover_source === 'screenshot' ? '已确认共享的截图' : '已上传的共享封面' }}</summary>
    <SiteCover v-if="!reset" :site="original" full />
    <ArtCover v-else :name="original.name" :category="original.category_id" :icon-hue="iconHue" />
    <fieldset :disabled="busy">
      <legend>恢复自动生成后可重新编辑艺术封面</legend>
      <label><input v-model="reset" type="checkbox">解除当前图片引用，全员恢复自动生成</label>
      <button type="button" :disabled="!reset" @click="submit">确认恢复默认封面</button>
    </fieldset>
    <p v-if="error" role="alert">{{ error }}</p>
  </details>
  <details v-else>
    <summary>编辑共享艺术封面</summary>
    <ArtCover :name="original.name" :category="original.category_id" :icon-hue="iconHue" :draft="reset ? undefined : draft" />
    <fieldset :disabled="busy">
      <legend>保存后对全员生效</legend>
      <label><input v-model="draft.locked" type="checkbox" :disabled="reset">锁定封面，保留当前构图</label>
      <p v-if="saved?.locked">取消勾选并单独保存解锁后，才能更换或重置封面。</p>
      <template v-else-if="!draft.locked">
        <label v-if="saved"><input v-model="reset" type="checkbox">恢复自动生成</label>
        <template v-if="!reset">
          <label>模板<select v-model="draft.template"><option v-for="(label,key) in templates" :key="key" :value="key">{{ label }}</option></select></label>
          <template v-if="draft.palette">
            <label v-for="(label, key) in paletteLabels" :key="key">{{ label }}<input v-model="draft.palette[key]" type="color"></label>
            <button type="button" @click="delete draft.palette">恢复色相配色</button>
          </template>
          <template v-else>
            <label>色相 {{ draft.hue }}°<input v-model.number="draft.hue" type="range" min="0" max="359"></label>
            <button type="button" @click="draft.palette = paletteFor(draft.hue)">自定义配色</button>
          </template>
          <button type="button" @click="regenerate">重新生成预览</button>
        </template>
      </template>
      <button type="button" :disabled="saved?.locked && draft.locked" @click="submit">{{ busy ? '保存中…' : saved?.locked ? '确认解锁共享封面' : '确认保存共享封面' }}</button>
    </fieldset>
    <p v-if="error" role="alert">{{ error }}</p>
  </details>
  <CoverUpload v-if="!saved?.locked" :site="original" @saving="emit('saving', $event)" @saved="emit('saved')" />
</template>

<style scoped>
summary { cursor:pointer; padding-block:10px }
fieldset { display:flex; flex-wrap:wrap; align-items:center; gap:10px; min-width:0; border:1px solid var(--line); border-radius:var(--radius) }
label { display:flex; gap:6px; align-items:center; flex-wrap:wrap }
select { background:var(--panel); color:inherit; padding:8px }
</style>
