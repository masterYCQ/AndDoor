<script setup lang="ts">
import { computed, ref } from 'vue'
import { storeToRefs } from 'pinia'
import { usePreferences } from '../stores/preferences'

import { usePersonalBackground } from '../composables/usePersonalBackground'
import { useFeedback } from '../stores/feedback'
import { useHome } from '../stores/home'
import { fallbackIconStyles } from '../utils/fallback-icon'
import SiteIcon from './SiteIcon.vue'

const { image, message, busy, pick, remove } = usePersonalBackground()
const store = usePreferences()
const feedback = useFeedback()
const home = useHome()
const levels = ['静态', '轻量', '标准', '高级', '旗舰']
async function resetPersonal() {
  confirming.value = false
  store.reset()
  home.reset()
  await remove()
}
const { settings, notice } = storeToRefs(store)
const iconBackground = computed({
  get: () => settings.value.iconBackground || settings.value.accent,
  set: value => { settings.value.iconBackground = value },
})
const modal = ref<HTMLDialogElement>()
const confirming = ref(false)
const colors = { 蓝色: '#2563eb', 橙色: '#e84b24', 绿色: '#047857', 紫色: '#7c3aed' }
const fields = { description: '描述', address: '地址', owner: '维护责任人', visits: '访问次数' }
</script>

<template>
  <button @click="modal?.showModal()">个人设置</button>
  <dialog ref="modal" aria-label="个人设置" @close="confirming=false">
    <div class="row"><h2>个人设置</h2><button autofocus @click="modal?.close()">完成</button></div>
    <p>即时生效，仅保存在当前浏览器。</p>
    <label>外观<select v-model="settings.theme">
      <option value="system">跟随系统</option><option value="light">浅色</option><option value="dark">深色</option>
    </select></label>
    <fieldset><legend>主题色</legend>
      <button v-for="(color, title) in colors" :key="color" :aria-label="title" :title="title"
        :aria-pressed="settings.accent === color" :style="{backgroundColor: color}"
        @click="settings.accent = color" />
      <input v-model="settings.accent" type="color" aria-label="自定义主题色">
    </fieldset>
    <fieldset class="background"><legend>首页背景</legend>
      <img v-if="image" :src="image" alt="当前背景预览">
      <small>仅本机保存 · JPEG、PNG、WebP · 最大 8 MiB</small>
      <input type="file" aria-label="选择背景图片" accept="image/jpeg,image/png,image/webp" :disabled="busy" @change="pick">
      <button v-if="image || message" :disabled="busy" @click="remove">恢复默认背景</button>
      <small v-if="busy" role="status">正在处理背景…</small>
      <small v-if="message" role="alert">{{ message }}</small>
    </fieldset>
    <label>网站展示<select v-model="settings.layout">
      <option value="cards">卡片</option><option value="masonry">瀑布流</option><option value="dial">立体旋钮</option><option value="list">列表</option><option value="compact">紧凑模式</option>
    </select></label>
    <label v-if="settings.layout==='cards' || settings.layout==='masonry'">卡片大小<select v-model="settings.size">
      <option value="small">小</option><option value="medium">中</option><option value="large">大</option>
    </select></label>
    <label v-if="settings.layout==='cards' || settings.layout==='masonry' || settings.layout==='dial'"><input v-model="settings.covers" type="checkbox">显示艺术封面</label>
    <fieldset class="icon-setting"><legend>网站图标</legend>
      <SiteIcon name="团队工具" category />
      <label>默认图标样式<select v-model="settings.fallbackIcon">
        <option v-for="(label, style) in fallbackIconStyles" :key="style" :value="style">{{ label }}</option>
      </select></label>
      <label>背景色<input v-model="iconBackground" type="color"></label>
      <button v-if="settings.iconBackground" class="icon-reset" @click="settings.iconBackground = ''">恢复自动背景</button>
      <label>形状<select v-model="settings.iconShape">
        <option value="default">默认</option><option value="round">圆形</option>
        <option value="rounded">圆角矩形</option><option value="original">原始比例</option>
      </select></label>
      <label>大小 {{ settings.iconScale }}%<input v-model.number="settings.iconScale" type="range" min="50" max="100"></label>
      <label>内边距 {{ settings.iconPadding }}%<input v-model.number="settings.iconPadding" type="range" min="0" max="20"></label>
      <label><input v-model="settings.iconTint" type="checkbox">用图标主色给卡片着色</label>
    </fieldset>
    <label>打开方式<select v-model="settings.target">
      <option value="_blank">新标签页</option><option value="_self">当前标签页</option>
    </select></label>
    <fieldset><legend>目录显示信息</legend>
      <label v-for="(label, key) in fields" :key="key"><input v-model="settings[key]" type="checkbox">{{ label }}</label>
    </fieldset>
    <label>视觉特效<select v-model="settings.effects">
      <option value="" disabled>尚未选择</option><option value="auto">Auto 自动选择</option>
      <option v-for="(label, level) in levels" :key="label" :value="`L${level}`">L{{ level }} {{ label }}</option>
    </select></label>
    <small>当前目录：L{{ feedback.actual }} {{ levels[feedback.actual] }}{{ feedback.reduced ? ' · 系统要求减少动态效果' : '' }}</small>
    <fieldset class="audio"><legend>交互音效</legend>
      <label><input v-model="settings.sound" type="checkbox">开启音效</label>
      <template v-if="settings.sound">
        <label>音量 {{ settings.volume }}%<input v-model.number="settings.volume" type="range" min="0" max="100"></label>
        <button :aria-pressed="settings.muted" @click="settings.muted=!settings.muted">{{ settings.muted ? '取消静音' : '静音' }}</button>
        <button :disabled="!feedback.audible" @click="feedback.play('preview')">试听</button>
        <small v-if="feedback.soundError" role="alert">{{ feedback.soundError }}</small>
      </template>
    </fieldset>
    <p v-if="notice || home.notice" role="alert">{{ notice || home.notice }}</p>
    <button v-if="!confirming" :disabled="busy" @click="confirming=true">恢复个人默认值</button>
    <div v-else><p>重置当前浏览器的外观、背景图片、首页布局、打开方式、特效和音效，保留收藏与访问记录。</p>
      <div class="row"><button @click="confirming=false">取消</button><button class="primary" :disabled="busy" @click="resetPersonal">确认重置</button></div>
    </div>
  </dialog>
</template>

<style scoped>
.row, label { display:flex; align-items:center; justify-content:space-between; gap:8px; }
dialog > label { padding-block:6px; }
.icon-setting { min-width:0; align-items:center; }
.icon-setting label { flex-wrap:wrap; }
.icon-setting input[type=range] { max-width:100%; }
.icon-setting .icon-reset { width:auto; height:auto; padding:6px 10px; border-radius:var(--radius); }
fieldset { display:flex; flex-wrap:wrap; gap:12px; margin:var(--gap) 0; padding:12px; border:1px solid var(--line); border-radius:var(--radius); }
.background { min-width:0; }
.background img { width:100%; height:96px; object-fit:cover; border-radius:var(--radius); }
.background input { max-width:100%; }
.audio { min-width:0; }
.audio label { flex-wrap:wrap; }
fieldset:not(.background,.audio) button, input[type=color] { width:36px; height:36px; padding:0; border-radius:50%; }
fieldset [aria-pressed=true] { outline:2px solid var(--ink); outline-offset:2px; }
input[type=checkbox] { width:18px; height:18px; accent-color:var(--accent); }
select { background:var(--panel); color:var(--ink); border:1px solid var(--line); padding:8px; border-radius:8px; }
</style>
