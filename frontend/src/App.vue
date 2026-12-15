<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { ArrowUpRight, Pencil, Plus, RotateCcw, Search, Star, Trash2, X } from 'lucide-vue-next'
import { explain, loadCatalog, save, type Category, type Site } from './api/catalog'
import { matches } from './utils/search'
import BatchImport from './components/BatchImport.vue'

const tabs = ['网站目录','我的收藏','回收站']
const tab = ref(0)
const sites = ref<Site[]>([])
const groups = ref<Category[]>([])
const favorites = ref<string[]>([])
const selected = ref('')
const query = ref('')
const search = ref<HTMLInputElement>()
const dialog = ref<HTMLDialogElement>()
const loading = ref(true)
const busy = ref(false)
const error = ref('')
const problem = ref('')
const action = ref<'添加网站'|'编辑网站'|'新增分类'|'删除网站'|'恢复网站'>('添加网站')
const current = ref<Site>()
const empty = {name:'',url:'',category_id:'',description:'',owner:'',contact:''}
const form = ref({...empty})
const storageKey = 'anydoor.favorites.v1'
let active: AbortController | undefined
let attempt = {payload:'',key:''}
const category = (id:string) => groups.value.find(g => g.id === id)?.name || '未分类'
const starred = (id:string) => favorites.value.includes(id)
const visible = computed(() => sites.value.filter(s => Boolean(s.deleted_at) === (tab.value===2)
  && (tab.value!==1 || starred(s.id)) && (!selected.value || selected.value===s.category_id)
  && matches(s,category(s.category_id),starred(s.id),query.value)))

async function refresh() {
  active?.abort()
  const controller = active = new AbortController()
  loading.value = true
  error.value = ''
  try {
    const page = await loadCatalog(controller.signal)
    if (controller.signal.aborted) return
    sites.value = page.items
    groups.value = page.categories
  } catch (e) {
    if (!controller.signal.aborted) error.value = explain(e)
  } finally {
    if (!controller.signal.aborted) loading.value = false
  }
}
function favorite(id:string) {
  favorites.value = starred(id) ? favorites.value.filter(v=>v!==id) : [id,...favorites.value]
  try { localStorage.setItem(storageKey,JSON.stringify(favorites.value)) }
  catch { error.value = '浏览器无法保存收藏，本次更改仅在当前页面生效' }
}
function openForm(mode: typeof action.value, site?:Site) {
  action.value = mode
  current.value = site
  form.value = site ? {url:site.url,name:site.name,description:site.description,category_id:site.category_id,
    owner:site.owner,contact:site.contact} : {...empty,category_id:selected.value || groups.value.find(g=>g.builtin)?.id || ''}
  problem.value = ''
  attempt = {payload:'',key:''}
  dialog.value?.showModal()
}
async function submit() {
  if (busy.value) return
  busy.value = true
  problem.value = ''
  try {
    const site = current.value
    let method: 'post'|'delete'|'put' = 'post'
    let path = '/websites'
    let data: unknown = form.value
    if (action.value==='新增分类') {
      path='/categories'
      data={name:form.value.name}
    } else if (site && action.value==='删除网站') {
      method='delete'
      path=`/websites/${site.id}?version=${site.version}`
      data=undefined
    } else if (site && action.value==='恢复网站') {
      path=`/recycle-bin/${site.id}/restore`
      data={version:site.version}
    } else if (site) {
      method='put'
      path=`/websites/${site.id}`
      data={...form.value,version:site.version}
    }
    const payload = JSON.stringify([method,path,data])
    if (attempt.payload!==payload) attempt={payload,key:crypto.randomUUID()}
    await save(method,path,data,attempt.key)
    dialog.value?.close()
    if (action.value==='添加网站' || action.value==='恢复网站') switchTab(0)
    await refresh()
  } catch (e) { problem.value=explain(e) }
  finally { busy.value=false }
}
function switchTab(i:number) {
  tab.value=i
  selected.value=''
  query.value=''
}
function shortcut(e:KeyboardEvent) {
  if (e.isComposing || document.querySelector('dialog[open]') || e.defaultPrevented) return
  if ((e.key==='/' && !(e.target instanceof HTMLInputElement)) || ((e.ctrlKey || e.metaKey) && e.key==='k')) {
    e.preventDefault()
    search.value?.focus()
  }
}
onMounted(()=>{
  try {
    const saved:unknown=JSON.parse(localStorage.getItem(storageKey) || '[]')
    if (Array.isArray(saved)) favorites.value=saved.filter(x=>typeof x==='string')
  } catch { problem.value='收藏读取失败' }
  window.addEventListener('keydown',shortcut)
  window.addEventListener('focus',refresh)
  void refresh()
})
onUnmounted(()=>{
  active?.abort()
  window.removeEventListener('keydown',shortcut)
  window.removeEventListener('focus',refresh)
})
</script>

<template>
  <main>
    <header><strong><i></i>AnyDoor</strong><nav><button v-for="(title,i) in tabs" :key="title" :aria-pressed="tab===i" @click="switchTab(i)">{{ title }}</button></nav>
      <button class="primary" :disabled="!groups.length" @click="openForm('添加网站')"><Plus/>添加网站</button></header>
    <div class="scale" aria-hidden="true"><b :style="{left:`${[10,50,90][tab]}%`}"></b></div>
    <section class="intro"><div><small>ANYDOOR / 0{{ tab+1 }}</small><h1>{{ tabs[tab] }}<sup>{{ visible.length }}</sup></h1></div>
      <label class="search"><Search/><input ref="search" v-model="query" aria-label="搜索网站" placeholder="搜索网站、地址、维护人…" @keydown.esc="query=''; search?.blur()"><kbd>/</kbd></label>
    </section>
    <div class="filters"><button :aria-pressed="!selected" @click="selected=''">全部</button>
      <button v-for="g in groups" :key="g.id" :aria-pressed="selected===g.id" @click="selected=g.id">{{ g.name }}</button>
      <button @click="openForm('新增分类')"><Plus/>新增分类</button>
      <BatchImport :groups="groups" @updated="switchTab(0);refresh()" @trash="switchTab(2)"/></div>
    <p v-if="error" role="alert">{{ error }} <button @click="refresh">重新加载</button></p>
    <p v-else-if="loading" role="status">正在同步目录…</p>
    <section v-else-if="!visible.length" class="empty"><div class="portal" aria-hidden="true"></div>
      <h2>{{ query || selected ? '没有匹配的网站' : ['从第一个网站开始','还没有收藏','回收站是空的'][tab] }}</h2>
      <button v-if="query || selected" @click="switchTab(tab)">清除筛选</button>
      <button v-else-if="tab===0" class="primary" @click="openForm('添加网站')">添加第一个网站 <ArrowUpRight/></button>
      <button v-else @click="switchTab(0)">浏览网站目录 <ArrowUpRight/></button>
    </section>
    <section class="grid">
      <article v-for="s in visible" :key="s.id">
        <div class="row"><span class="badge">{{ s.name.slice(0,1) }}</span><small>{{ category(s.category_id) }}</small>
          <button v-if="!s.deleted_at" aria-label="收藏" :aria-pressed="starred(s.id)" @click="favorite(s.id)"><Star :fill="starred(s.id)?'currentColor':'none'"/></button></div>
        <h2><span v-if="s.deleted_at">{{ s.name }}</span><a v-else :href="s.url" target="_blank" rel="noopener noreferrer">{{ s.name }} <ArrowUpRight/></a></h2>
        <code>{{ s.url }}</code><p>{{ s.description }}</p>
        <footer><span>{{ s.owner }} {{ s.contact }}</span>
          <button v-if="s.deleted_at" @click="openForm('恢复网站',s)"><RotateCcw/>恢复</button>
          <template v-else><button aria-label="编辑" @click="openForm('编辑网站',s)"><Pencil/></button><button aria-label="删除" @click="openForm('删除网站',s)"><Trash2/></button></template>
        </footer>
      </article>
    </section>
    <dialog ref="dialog" aria-labelledby="dialog-title" @cancel.prevent="!busy && dialog?.close()">
      <form @submit.prevent="submit"><div class="row"><h2 id="dialog-title">{{ action }}</h2><button type="button" aria-label="关闭" :disabled="busy" @click="dialog?.close()"><X/></button></div>
        <p v-if="action==='删除网站'">确认将「{{ current?.name }}」移入共享回收站？所有成员的目录都会移除该网站。</p>
        <p v-else-if="action==='恢复网站'">将「{{ current?.name }}」恢复至共享目录？</p>
        <label v-else-if="action==='新增分类'">分类名称<input v-model.trim="form.name" required maxlength="60"></label>
        <template v-else>
          <label>网址<input v-model.trim="form.url" required maxlength="4096" placeholder="example.com 或 192.0.2.1:8080"></label>
          <label>网站名称<input v-model.trim="form.name" maxlength="160" placeholder="留空使用主机名"></label>
          <label>分类<select v-model="form.category_id" required><option v-for="g in groups" :key="g.id" :value="g.id">{{ g.name }}</option></select></label>
          <label>描述<textarea v-model.trim="form.description" maxlength="2000"></textarea></label>
          <label>维护人<input v-model.trim="form.owner" maxlength="100"></label>
          <label>联系方式<input v-model.trim="form.contact" maxlength="200"></label>
        </template>
        <p v-if="problem" role="alert">{{ problem }}</p>
        <button class="primary" :disabled="busy">{{ busy?'提交中…':action==='删除网站'?'确认移入回收站':'确认' }}</button>
      </form>
    </dialog>
  </main>
</template>
