<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, shallowRef } from 'vue'
import { explain } from '../api/catalog'
import { addTeamIcon, listTeamIcons, removeTeamIcon, type TeamIcon } from '../api/icon-library'
import { iconFileProblem } from '../utils/icon-file'
import { randomId } from '../utils/random-id'

const props = defineProps<{ disabled: boolean }>()
const emit = defineEmits<{ choose: [file: File, label: string] }>()
const entries = shallowRef<TeamIcon[]>([])
const loading = ref(true)
const saving = ref(false)
const picking = ref('')
const removing = ref('')
const problem = ref('')
const notice = ref('')
const name = ref('')
const file = shallowRef<File>()
const fileInput = ref<HTMLInputElement>()
let listController: AbortController | undefined
let uploadController: AbortController | undefined
let pickController: AbortController | undefined
let attempt = {fingerprint:'',key:''}

async function load() {
  listController?.abort()
  const controller = listController = new AbortController()
  loading.value = true
  try {
    const items = await listTeamIcons(controller.signal)
    if (!controller.signal.aborted) entries.value = items
  } catch (error) {
    if (!controller.signal.aborted) problem.value = explain(error)
  } finally {
    if (listController === controller) loading.value = false
  }
}
function chooseFile(event: Event) {
  if (!(event.target instanceof HTMLInputElement)) return
  const next = event.target.files?.[0]
  event.target.value = ''
  problem.value = notice.value = ''
  const invalid = next ? iconFileProblem(next) : ''
  if (invalid) { file.value = undefined; problem.value = invalid; return }
  file.value = next
  attempt = {fingerprint:'',key:''}
}
async function save() {
  const selected = file.value
  const clean = name.value.trim()
  if (props.disabled || saving.value || !selected) return
  if (!clean) { problem.value = '请填写图标名称'; return }
  const invalid = iconFileProblem(selected)
  if (invalid) { problem.value = invalid; return }
  saving.value = true
  problem.value = notice.value = ''
  const fingerprint = JSON.stringify([clean,selected.name,selected.size,selected.lastModified])
  if (attempt.fingerprint !== fingerprint) attempt = {fingerprint,key:randomId()}
  uploadController?.abort()
  const controller = uploadController = new AbortController()
  try {
    await addTeamIcon(clean,selected,attempt.key,controller.signal)
    if (controller.signal.aborted) return
    attempt = {fingerprint:'',key:''}
    name.value = ''
    file.value = undefined
    if (fileInput.value) fileInput.value.value = ''
    notice.value = '已保存到共享团队图标库，可在上方列表选择使用。'
    await load()
  } catch (error) {
    if (!controller.signal.aborted) {
      problem.value = `${explain(error)} 如已保存但响应丢失，请先重新读取列表核对。`
    }
  } finally {
    if (uploadController === controller) saving.value = false
  }
}
async function pick(entry: TeamIcon) {
  if (props.disabled || picking.value || removing.value) return
  pickController?.abort()
  const controller = pickController = new AbortController()
  picking.value = entry.id
  problem.value = notice.value = ''
  try {
    const response = await fetch(entry.image_url,{signal:controller.signal,credentials:'same-origin'})
    if (!response.ok) throw Error('团队图标文件不可用')
    const blob = await response.blob()
    if (blob.size > 512 * 1024 || (blob.type && blob.type !== 'image/webp')) throw Error('团队图标文件格式异常')
    if (controller.signal.aborted) return
    emit('choose', new File([blob],`${entry.id}.webp`,{type:'image/webp'}), entry.name)
  } catch (error) {
    if (!controller.signal.aborted) problem.value = error instanceof Error ? error.message : '无法读取团队图标'
  } finally {
    if (pickController === controller) picking.value = ''
  }
}
async function remove(entry: TeamIcon) {
  if (props.disabled || picking.value || removing.value) return
  if (!window.confirm(`从团队图标库移除“${entry.name}”？已使用它的网站不受影响。`)) return
  const controller = pickController = new AbortController()
  removing.value = entry.id
  problem.value = notice.value = ''
  try {
    await removeTeamIcon(entry.id,randomId(),controller.signal)
    if (controller.signal.aborted) return
    notice.value = '已从团队图标库移除；已使用和仍被引用的文件保持不变。'
    await load()
  } catch (error) {
    if (!controller.signal.aborted) problem.value = explain(error)
  } finally {
    if (pickController === controller) removing.value = ''
  }
}
onMounted(load)
onBeforeUnmount(() => { listController?.abort(); uploadController?.abort(); pickController?.abort() })
</script>

<template>
  <section class="team-library" aria-label="团队自定义图标库">
    <h4>团队自定义图标</h4>
    <p>全员共享。移除库条目不会改动网站正在使用的图标，也不会直接删除文件。</p>
    <p v-if="loading && !entries.length">正在读取团队图标库…</p>
    <p v-else-if="!entries.length">团队图标库为空，可在下方添加。</p>
    <ul v-else>
      <li v-for="entry in entries" :key="entry.id">
        <img :src="entry.image_url" alt="" width="36" height="36" loading="lazy" decoding="async" />
        <span>{{ entry.name }}</span>
        <button type="button" :disabled="disabled || !!picking || !!removing"
          :aria-label="`选用团队图标${entry.name}`" @click="pick(entry)">{{ picking === entry.id ? '读取中…' : '选用' }}</button>
        <button type="button" :disabled="disabled || !!picking || !!removing"
          :aria-label="`移除团队图标${entry.name}`" @click="remove(entry)">{{ removing === entry.id ? '移除中…' : '移除…' }}</button>
      </li>
    </ul>
    <form @submit.prevent="save">
      <label>图标名称 <input v-model="name" required maxlength="40" :disabled="disabled || saving" placeholder="最多 40 个字符" /></label>
      <label>图标文件 <input ref="fileInput" type="file" :disabled="disabled || saving"
        accept="image/png,image/jpeg,image/webp,image/svg+xml,.ico,.svg" @change="chooseFile" /></label>
      <small>PNG、JPEG、WebP、ICO 最大 4 MiB；受限 SVG 最大 64 KiB。保存时统一转换为静态 WebP。</small>
      <button type="submit" :disabled="disabled || saving || !file || !name.trim()">{{ saving ? '正在保存…' : '保存到团队图标库' }}</button>
    </form>
    <p v-if="problem" role="alert">{{ problem }} <button type="button" @click="load">重新读取图标库</button></p>
    <p v-if="notice" role="status">{{ notice }}</p>
  </section>
</template>

<style scoped>
.team-library { min-width:0; max-width:100%; }
ul { list-style:none; padding:0; margin:8px 0; display:grid; gap:6px; }
li { display:grid; grid-template-columns:36px minmax(0,1fr) auto auto; align-items:center; gap:6px; }
img { width:36px; height:36px; object-fit:contain; border-radius:var(--radius); background:var(--panel); }
form { display:grid; gap:6px; margin-block:8px; }
form label { display:grid; gap:4px; min-width:0; }
input { min-width:0; max-width:100%; }
@media(max-width:400px){li{grid-template-columns:36px minmax(0,1fr)} li button{grid-column:2;}}
</style>
