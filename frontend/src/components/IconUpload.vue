<script setup lang="ts">
import { randomId } from "../utils/random-id";
import { computed, h, onBeforeUnmount, ref, render, shallowRef, type Component } from 'vue'
import { Calendar, ChartColumn, Chrome, Code, Database, Figma, Folder, Github, Gitlab, Globe, Lock, Mail, Slack, Twitch, Youtube } from 'lucide-vue-next'
import { explain, type Site } from '../api/catalog'
import { uploadIcon } from '../api/files'
import { iconFileProblem } from '../utils/icon-file'
import TeamIconLibrary from './TeamIconLibrary.vue'

interface LibraryIcon { id: string; label: string; group: '通用' | '品牌'; icon: Component }
const library: LibraryIcon[] = [
  {id:'globe',label:'网站',group:'通用',icon:Globe}, {id:'folder',label:'目录',group:'通用',icon:Folder},
  {id:'code',label:'开发',group:'通用',icon:Code}, {id:'database',label:'数据',group:'通用',icon:Database},
  {id:'chart',label:'统计',group:'通用',icon:ChartColumn}, {id:'mail',label:'邮件',group:'通用',icon:Mail},
  {id:'lock',label:'权限',group:'通用',icon:Lock}, {id:'calendar',label:'日程',group:'通用',icon:Calendar},
  {id:'github',label:'GitHub',group:'品牌',icon:Github}, {id:'gitlab',label:'GitLab',group:'品牌',icon:Gitlab},
  {id:'chrome',label:'Chrome',group:'品牌',icon:Chrome}, {id:'figma',label:'Figma',group:'品牌',icon:Figma},
  {id:'slack',label:'Slack',group:'品牌',icon:Slack}, {id:'twitch',label:'Twitch',group:'品牌',icon:Twitch},
  {id:'youtube',label:'YouTube',group:'品牌',icon:Youtube},
]
const libraryGroups = ['通用', '品牌'] as const

const props = defineProps<{ site: Site }>()
const emit = defineEmits<{ saved: []; saving: [active: boolean] }>()
const file = shallowRef<File>()
const preview = ref('')
const busy = ref(false)
const ready = ref(false)
const problem = ref('')
const x = ref(50)
const y = ref(50)
const zoom = ref(100)
const ratio = ref(1)
const framing = computed(() => {
  const width = Math.max(1, ratio.value) * zoom.value
  const height = Math.max(1, 1 / ratio.value) * zoom.value
  return { width:`${width}%`, height:`${height}%`, left:`${(100-width)*x.value/100}%`, top:`${(100-height)*y.value/100}%` }
})
function resetCrop() {
  x.value = y.value = 50
  zoom.value = 100
}
let attempt = { fingerprint:'', key:'' }
function clear() {
  if (preview.value) URL.revokeObjectURL(preview.value)
  preview.value = ''
  ready.value = false
  file.value = undefined
}
function choose(event: Event) {
  if (!(event.target instanceof HTMLInputElement)) return
  const next = event.target.files?.[0]
  event.target.value = ''
  clear()
  problem.value = ''
  if (!next) return
  const invalid = next ? iconFileProblem(next) : ''
  if (invalid) {
    problem.value = invalid
    return
  }
  file.value = next
  resetCrop()
  attempt = {fingerprint:'',key:''}
  preview.value = URL.createObjectURL(next)
}
/** 选择内置图标后直接生成受控 SVG 文件，沿用预览、裁剪和上传流程。 */
function chooseLibrary(item: LibraryIcon) {
  if (busy.value) return
  clear()
  problem.value = ''
  resetCrop()
  attempt = {fingerprint:'',key:''}
  const host = document.createElement('div')
  render(h(item.icon,{size:256,color:'#334155','stroke-width':1.5}),host)
  const svg = host.querySelector('svg')
  if (!svg) { render(null,host); problem.value = '本地图标生成失败，请重试'; return }
  svg.removeAttribute('class')
  const markup = new XMLSerializer().serializeToString(svg)
  render(null,host)
  const next = new File([markup],`${item.id}.svg`,{type:'image/svg+xml'})
  if (next.size > 64 * 1024) { problem.value = '本地图标生成结果超过 64 KiB，无法使用'; return }
  file.value = next
  preview.value = URL.createObjectURL(next)
}
/** 使用团队库已有图标时沿用同一取景与上传流程，不修改库条目。 */
function useTeamIcon(next: File) {
  if (busy.value) return
  clear()
  problem.value = ''
  resetCrop()
  attempt = {fingerprint:'',key:''}
  file.value = next
  preview.value = URL.createObjectURL(next)
}
function loaded(event: Event) {
  const image = event.target
  if (!(image instanceof HTMLImageElement) || image.src !== preview.value) return
  if (image.naturalWidth * image.naturalHeight > 12000000) {
    clear()
    problem.value = '图片不能超过 1200 万像素'
  } else {
    ratio.value = image.naturalWidth / image.naturalHeight
    ready.value = true
  }
}
async function submit() {
  if (busy.value || !ready.value || !file.value) return
  busy.value = true
  emit('saving', true)
  problem.value = ''
  try {
    const crop = {x:x.value,y:y.value,zoom:zoom.value}
    const fingerprint = JSON.stringify([props.site.id,props.site.version,crop])
    if (attempt.fingerprint !== fingerprint) attempt = {fingerprint,key:randomId()}
    await uploadIcon(props.site, file.value, attempt.key, crop)
    clear()
    emit('saved')
  } catch (error) { problem.value = explain(error) }
  finally { busy.value = false; emit('saving', false) }
}
onBeforeUnmount(clear)
</script>
<template>
  <section aria-label="手动图标">
    <label>上传网站图标<input type="file" accept="image/png,image/jpeg,image/webp,image/svg+xml,.ico,.svg" :disabled="busy" @change="choose"></label>
    <small>静态图片最大 4 MiB，受限 SVG 最大 64 KiB。默认居中裁剪，自动刷新会保留上传图标。</small>
    <details class="library">
      <summary>从本地图标库选择</summary>
      <p>通用与品牌图标随部署包离线提供，不访问外部服务；选择后仍可裁剪和取消。</p>
      <div v-for="group in libraryGroups" :key="group" role="group" :aria-label="`${group}图标`" class="preset-group">
        <b>{{ group }}</b>
        <div class="presets">
          <button v-for="item in library.filter(entry => entry.group === group)" :key="item.id" type="button"
            class="preset" :disabled="busy" :aria-label="`选择${item.label}图标`" @click="chooseLibrary(item)">
            <component :is="item.icon" :size="20" aria-hidden="true" /><span>{{ item.label }}</span>
          </button>
        </div>
      </div>
    </details>
    <TeamIconLibrary :disabled="busy" @choose="useTeamIcon" />
    <div v-if="preview">
      <span class="crop"><img :key="preview" :src="preview" alt="图标裁剪预览" :style="framing" @load="loaded" @error="clear();problem='图片无法解码'"></span>
      <fieldset v-if="ready" :disabled="busy">
        <legend>调整取景</legend>
        <label>缩放 {{ zoom }}%<input type="range" min="100" max="400" v-model.number="zoom"></label>
        <label>水平 {{ x }}%<input type="range" min="0" max="100" :disabled="zoom===100 && ratio<=1" v-model.number="x"></label>
        <label>垂直 {{ y }}%<input type="range" min="0" max="100" :disabled="zoom===100 && ratio>=1" v-model.number="y"></label>
        <button type="button" @click="resetCrop">恢复居中</button>
      </fieldset>
      <button :disabled="busy || !ready" @click="submit">确认替换图标</button>
      <button :disabled="busy" @click="clear">取消选择</button>
    </div>
    <p v-if="problem" role="alert">{{ problem }}</p>
  </section>
</template>
<style scoped>
input { max-width:100%; min-width:0 }
.crop { position:relative; width:112px; aspect-ratio:1; overflow:hidden; border-radius:var(--radius); background:var(--panel) }
.crop img { position:absolute; max-width:none; max-height:none }
fieldset { min-width:0; max-width:100%; border:1px solid var(--line); border-radius:var(--radius) }
fieldset label { display:grid; gap:4px }
div { display:flex; align-items:center; flex-wrap:wrap; gap:8px }
.library { min-width:0; max-width:100%; margin-block:8px; }
.preset-group { display:block; margin-block:8px; }
.presets { display:grid; grid-template-columns:repeat(auto-fill,minmax(88px,1fr)); gap:6px; margin-top:4px; }
.preset { display:grid; justify-items:center; gap:4px; padding:8px 4px; min-width:0; }
.preset span { font-size:12px; overflow-wrap:anywhere; }
</style>
