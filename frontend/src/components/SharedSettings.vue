<script setup lang="ts">
import { randomId } from "../utils/random-id";
import BackupPlan from './BackupPlan.vue'
import { brandPixels, brandUrl, type BrandKey } from '../utils/brand-image'
import { computed, ref, watch } from 'vue'
import { explain, save, staleEdit, type SharedSettings } from '../api/catalog'
import { useShared } from '../stores/shared'

const shared = useShared()
const emit = defineEmits<{ saved: [] }>()
const planVisible = ref(false)
const modal = ref<HTMLDialogElement>()
const draft = ref<SharedSettings>()
const base = ref<SharedSettings>()
const version = ref(0)
const confirming = ref(false)
const shorterConfirmed = ref(false)
const busy = ref(false)
const problem = ref('')
const labels: Record<keyof SharedSettings, string> = {
  name: '中文名称', english_name: '英文名称', description: '网站描述', footer: '页脚信息',
  classification_rules: '分类推荐规则',
  logo: '网站 Logo', favicon: '标签页图标',
  inactive_days: '长期未访问判定天数',
  popular_limit: '团队热门数量', visit_interval: '访问去重间隔（秒）', retention_days: '回收站保留天数',
}
const keys = Object.keys(labels) as (keyof SharedSettings)[]
const changed = computed(() => keys.filter(key => key === 'classification_rules'
  ? JSON.stringify(draft.value?.[key]) !== JSON.stringify(base.value?.[key])
  : draft.value?.[key] !== base.value?.[key]))
const stale = computed(() => !!base.value && version.value !== shared.snapshot?.version)
const shorter = computed(() => !!draft.value && !!base.value && draft.value.retention_days < base.value.retention_days)
let attempt = { body: '', key: '' }

const brandKeys: BrandKey[] = ['logo', 'favicon']
const previews = computed(() => ({
  logo: brandUrl(draft.value?.logo, 'logo'), favicon: brandUrl(draft.value?.favicon, 'favicon'),
}))
function describe(settings: SharedSettings, key: keyof SharedSettings) {
  if (key === 'classification_rules') return `${settings[key].length} 条规则`
  if (key === 'logo' || key === 'favicon') return settings[key] ? '自定义图片' : '系统默认'
  return settings[key] || '（空）'
}
async function selectBrand(event:Event, key:BrandKey) {
  if (!(event.target instanceof HTMLInputElement) || !draft.value || busy.value) return
  const file = event.target.files?.[0]
  event.target.value = ''
  if (!file) return
  const target = draft.value
  busy.value = true
  problem.value = ''
  try {
    const pixels = await brandPixels(file,key)
    if (target === draft.value) target[key] = pixels
  } catch (cause) { problem.value = cause instanceof Error ? cause.message : '无法生成站点标识' }
  finally { busy.value = false }
}
function loadLatest() {
  const snapshot = shared.snapshot
  if (!snapshot) return
  version.value = snapshot.version
  base.value = { ...snapshot.settings }
  draft.value = { ...snapshot.settings }
  confirming.value = shorterConfirmed.value = false
  problem.value = ''
}
function open() {
  draft.value = base.value = undefined
  problem.value = ''
  confirming.value = shorterConfirmed.value = false
  planVisible.value = true
  modal.value?.showModal()
  void shared.refresh()
}
watch(() => shared.snapshot, () => {
  if (!modal.value?.open) return
  if (!draft.value) loadLatest()
  else if (stale.value) confirming.value = false
})
function reset() {
  if (!shared.snapshot) return
  draft.value = { ...shared.snapshot.defaults }
  shorterConfirmed.value = false
  confirming.value = true
}
async function submit() {
  if (busy.value || stale.value || !draft.value || !changed.value.length || shared.loading || shared.failure) return
  if (!confirming.value) {
    shorterConfirmed.value = false
    confirming.value = true
    return
  }
  if (shorter.value && !shorterConfirmed.value) return
  busy.value = true
  problem.value = ''
  try {
    const data = { version: version.value, settings: { ...draft.value }, confirm_shorter_retention: shorter.value && shorterConfirmed.value }
    const body = JSON.stringify(data)
    if (attempt.body !== body) attempt = { body, key: randomId() }
    await save('put', '/settings', data, attempt.key)
    modal.value?.close()
    emit('saved')
  } catch (error) {
    problem.value = explain(error)
    if (staleEdit(error)) await shared.refresh()
  } finally { busy.value = false }
}
</script>

<template>
  <button @click="open">全局设置</button>
  <dialog @close="planVisible=false" ref="modal" aria-label="全局设置" @cancel.prevent="!busy && modal?.close()">
    <form @submit.prevent="submit">
      <div class="row"><h2>全局设置</h2><button type="button" :disabled="busy" @click="modal?.close()">关闭</button></div>
      <p v-if="shared.loading" role="status">正在读取共享设置…</p>
      <p v-if="shared.failure" role="alert">{{ shared.failure }} <button type="button" @click="shared.refresh()">重新读取</button></p>
      <template v-if="draft && base">
        <fieldset v-if="!confirming" :disabled="busy">
          <legend>保存后影响所有成员</legend>
          <label>中文名称<input v-model.trim="draft.name" required maxlength="60"></label>
          <label>英文名称<input v-model.trim="draft.english_name" required maxlength="60"></label>
          <small>标识支持 PNG、JPEG 和 WebP，最大 4 MiB。按原比例缩放，透明背景保留。</small>
          <div v-for="key in brandKeys" :key="key">
            <label>{{ labels[key] }}<input type="file" accept="image/png,image/jpeg,image/webp" @change="selectBrand($event,key)"></label>
            <div v-if="draft[key]" class="row"><img :src="previews[key]" :alt="labels[key]+'预览'" width="48" height="48">
              <button type="button" @click="draft[key]=''">恢复默认{{ labels[key] }}</button>
            </div>
          </div>
          <label>网站描述<textarea v-model.trim="draft.description" maxlength="240" /></label>
          <label>页脚信息<input v-model.trim="draft.footer" maxlength="240"></label>
          <label>团队热门数量<input v-model.number="draft.popular_limit" type="number" min="1" max="50" required></label>
          <label>访问去重间隔（秒）<input v-model.number="draft.visit_interval" type="number" min="1" max="3600" required></label>
          <label>长期未访问判定天数<input v-model.number="draft.inactive_days" type="number" min="1" max="3650" required></label>
          <label>回收站保留天数<input v-model.number="draft.retention_days" type="number" min="1" max="3650" required></label>
        </fieldset>
        <section v-if="stale && shared.current" aria-label="全局设置版本冲突">
          <p role="alert">其他成员已更新设置，当前草稿未覆盖。请核对最新内容。</p>
          <p v-for="key in keys.filter(k => shared.current?.[k] !== base?.[k])" :key="key">{{ labels[key] }}：最新为 {{ describe(shared.current, key) }}<img v-if="(key==='logo' || key==='favicon') && shared.current[key]" :src="brandUrl(shared.current[key],key)" :alt="labels[key]+'最新值'" width="48" height="48"></p>
          <button type="button" @click="loadLatest">放弃草稿并载入最新值</button>
        </section>
        <template v-else-if="confirming">
          <strong>以下变更将影响所有成员</strong>
          <p v-for="key in changed" :key="key">{{ labels[key] }}：{{ describe(base,key) }} → {{ describe(draft,key) }}<img v-if="(key==='logo' || key==='favicon') && draft[key]" :src="previews[key]" :alt="labels[key]+'确认预览'" width="48" height="48"></p>
          <label v-if="shorter" class="warning"><input v-model="shorterConfirmed" type="checkbox" required>我了解缩短保留期可能使回收站内的网站立即到期，自动清理后无法恢复。</label>
          <button type="button" :disabled="busy" @click="confirming=false">返回修改</button>
        </template>
        <button v-else type="button" :disabled="busy" @click="reset">预览恢复默认值</button>
        <p v-if="problem" role="alert">{{ problem }}</p>
        <div class="row">
          <button type="button" :disabled="busy" @click="modal?.close()">取消</button>
          <button class="primary" :disabled="busy || stale || !changed.length || shared.loading || !!shared.failure || (confirming && shorter && !shorterConfirmed)">{{ confirming ? '确认全员生效' : '保存设置' }}</button>
        </div>
      </template>
    </form>
    <BackupPlan v-if="planVisible" editable />
  </dialog>
</template>

<style scoped>
fieldset { display:grid; gap:10px; border:none; padding:0; min-width:0; }
fieldset > div, input[type=file] { min-width:0; max-width:100% }
legend { padding-bottom:12px; color:var(--muted); }
p { overflow-wrap:anywhere; }
.warning { display:flex; align-items:center; gap:10px; }
.warning input { width:20px; flex:none; }
</style>
