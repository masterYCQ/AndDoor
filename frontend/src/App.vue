<script setup lang="ts">
import { randomId } from "./utils/random-id";
import { computed, defineAsyncComponent, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import { useOverview } from './composables/useOverview'
import { ArrowUpRight, Plus, Search, X } from 'lucide-vue-next'
import { usePopular } from './composables/usePopular'
import { useCatalogCache } from './composables/useCatalogCache'
import { useDirectoryEvents } from './composables/useDirectoryEvents'
import BusinessCache from './components/BusinessCache.vue'
import SiteConflict from './components/SiteConflict.vue'
import SiteIcon from './components/SiteIcon.vue'
import PersonalSettings from './components/PersonalSettings.vue'
import HomeLayout from './components/HomeLayout.vue'
import SharedSettings from './components/SharedSettings.vue'
import { useShared } from './stores/shared'
import TaskCenter from './components/TaskCenter.vue'
import RankingChart from './components/RankingChart.vue'
import BackupCenter from './components/BackupCenter.vue'
import FileManager from './components/FileManager.vue'
import LogCenter from './components/LogCenter.vue'
import { useTasks } from './stores/tasks'
import HomeModules from './components/HomeModules.vue'
import { useHome } from './stores/home'
import { useFeedback } from './stores/feedback'
import { usePreferences } from './stores/preferences'
import { useImageCache } from './stores/image-cache'
import { confirmedExpired, periods, explain, inspectSite, listed, preview, recycled, save, staleEdit, type Category, type Site } from './api/catalog'
import { storeToRefs } from 'pinia'
import { useSearchStore } from './stores/search'
import SearchPanel from './components/SearchPanel.vue'
import { useWebsiteSearch } from './composables/useWebsiteSearch'
import SiteGrid from './components/SiteGrid.vue'
import DiscoveryResults from './components/DiscoveryResults.vue'
import DiscoveryHistory from './components/DiscoveryHistory.vue'
import BatchImport from './components/BatchImport.vue'

import { useVisits } from './composables/useVisits'
import { frequentList } from './utils/history'
import { hostLabel } from './utils/url-host'

const StatisticsCenter = defineAsyncComponent(() => import('./components/StatisticsCenter.vue'))
const tabs = ['网站目录','我的收藏','回收站','最近访问','常用网站','团队热门','最近添加','统计中心']
const emptyLabels = ['从第一个网站开始','还没有收藏','回收站是空的','还没有最近访问记录','近 30 天还没有访问记录','本周期暂无团队访问记录','还没有添加网站']
const historyDialog = ref<HTMLDialogElement>()
const visitNotice = ref('')
const {recent, frequent, visit, removeRecent, historyIds, forgetExpired} = useVisits(visitNotice, refresh)
const tab = ref(0)
const sites = ref<Site[]>([])
import CategoryManager from './components/CategoryManager.vue'
const version = ref(0)
const groups = ref<Category[]>([])
const favorites = ref<string[]>([])
const jobs = useTasks()
const historyOpen = ref(false)
const discoveryVersion = ref(0)
const shared = useShared()
const personal = usePreferences()
const feedback = useFeedback()
const searchStore=useSearchStore()
const {selected,query,owner,spotlight,matched}=storeToRefs(searchStore)
const owners = computed(()=>[...new Set(sites.value.filter(s=>!s.deleted_at && s.owner).map(s=>s.owner))].sort())
const preferences = computed(()=>({
  favorites:[...favorites.value],recent:{...recent.value},
  counts:Object.fromEntries(Object.entries(frequent.value).map(([id,visits])=>[id,visits.length]))
}))
const regular=computed(()=>frequentList(frequent.value,Date.now(),new Set(sites.value.filter(s=>!s.deleted_at).map(s=>s.id))))
const {busy:searching,failed:searchFailed}=useWebsiteSearch(sites,groups,version,query,preferences,matched)
const siteGrid = ref<{ openDetail: (site: Site) => void }>()
/** 统计中心排行中的“查看详情”切回网站目录并打开该站详情弹窗。 */
async function showSiteDetail(site: Site) {
  switchTab(0)
  await nextTick()
  siteGrid.value?.openDetail(site)
}
const search = ref<HTMLInputElement>()
const dialog = ref<HTMLDialogElement>()
const loading = ref(true)
const busy = ref(false)
const error = ref('')
const problem = ref('')
const recycledConflict = ref(false)
const listedUrl = ref('')
// 单条添加时按网址只读获取名称、描述和图标，只填入尚未手动改写的字段。
// generated 表示本轮获取已结束但没有可用图标，界面按 SiteIcon 显示自动生成的图标。
const inspected = ref<{available: boolean; icon: string; generated: boolean}>({available: false, icon: '', generated: false})
const inspecting = ref(false)
const inspectNotice = ref('')
let inspectTimer: number | undefined
let inspectController: AbortController | undefined
let inspectSeq = 0
let autoName = ''
let autoDescription = ''
const action = ref<'添加网站'|'编辑网站'|'新增分类'|'删除网站'|'恢复网站'>('添加网站')
const current = ref<Site>()
const empty = {name:'',url:'',category_id:'',description:'',owner:'',contact:''}
const form = ref({...empty})
const storageKey = 'anydoor.favorites.v1'
let active: AbortController | undefined
let attempt = {payload:'',key:''}
const starred = (id:string) => favorites.value.includes(id)
// 个人视图按访问记录排名，筛选不改变榜单范围。
const team = computed(() => tab.value===5)
const home = useHome()
const governance = ref<{name: string; ids: Set<string>}>()
function manageScope(name: string, ids: string[]) {
  switchTab(0)
  governance.value = { name, ids: new Set(ids) }
}
const showHome = computed(() => !governance.value && tab.value===0 && !selected.value && !owner.value && !query.value.trim())
const showPopular = computed(() => team.value || (showHome.value && home.visible.includes('popular')))
const recentIds = computed(() => Object.keys(recent.value))
const statistics = computed(() => tab.value === 7)
const { overview, failure: overviewError, retry: retryOverview } = useOverview(sites, computed(() =>
  !loading.value && !error.value && (statistics.value || (showHome.value && home.visible.includes('overview')))
))
function browseCategory(id: string) {
  switchTab(0)
  selected.value = id
}
const {period,popular,pending,failure,retry} = usePopular(sites,computed(()=>showPopular.value && !loading.value && !error.value))
const ranks = computed(()=>new Map(popular.value.map(item=>[item.site.id,item])))
const ranked = computed(() => {
  if (team.value) return popular.value.map(item=>item.site)
  if (tab.value < 3 || tab.value === 6) return sites.value
  const active = new Map(sites.value.filter(s => !s.deleted_at).map(s => [s.id,s]))
  const ids = tab.value === 3 ? Object.keys(recent.value)
    : regular.value
  return ids.flatMap(id => active.get(id) ?? [])
})
const visible = computed(() => {
  const rows=ranked.value.filter(s=>Boolean(s.deleted_at)===(tab.value===2)
    && (!governance.value || governance.value.ids.has(s.id))
    && (tab.value!==1 || starred(s.id)) && (!selected.value || selected.value===s.category_id)
    && (!owner.value || owner.value===s.owner))
  if(!query.value.trim())return rows
  const allowed=new Map(rows.map(s=>[s.id,s]))
  return matched.value.flatMap(id=>allowed.get(id)??[])
})

// 仅依据明确到期的标识清理，避免目录切换或备份恢复误删个人数据。
async function syncExpired(signal: AbortSignal) {
  const known=new Set(sites.value.map(site=>site.id))
  const missing=new Set([...favorites.value,...historyIds()].filter(id=>!known.has(id)))
  if (!missing.size) return
  try {
    const ids=await confirmedExpired(missing,signal)
    if(signal.aborted || !ids.size) return
    if(favorites.value.some(id=>ids.has(id))) saveFavorites(favorites.value.filter(id=>!ids.has(id)))
    forgetExpired(ids)
  } catch {
    if(!signal.aborted) visitNotice.value='到期记录同步失败，已保留个人数据，下次同步时重试'
  }
}
const {load,changed,stored,offline,unavailable,cacheMessage,clear}=useCatalogCache()
const cacheDialog=ref<HTMLDialogElement>()
const cacheOpen=ref(false)
const imageCache = useImageCache()
const imageCacheMessage = ref('')
function refreshImages() {
  const saved = imageCache.refresh()
  imageCacheMessage.value = saved
    ? '图片请求版本已更新，图标和封面将在显示时重新加载。'
    : '图片请求版本已更新，本次刷新仅在当前页面生效。'
}
const clearing=ref(false)
async function clearDirectory(){
  clearing.value=true
  try { await clear() } finally { clearing.value=false }
}
function refresh() { return synchronize(false) }
async function synchronize(force:boolean) {
  cacheMessage.value=''
  active?.abort()
  const controller = active = new AbortController()
  loading.value = true
  error.value = ''
  try {
    const page = await load(controller.signal,force)
    if (controller.signal.aborted) return
    sites.value = page.items
    searchStore.preferServer=unavailable.value && !offline.value
    if (offline.value) error.value='无法核对目录，当前显示缓存，内容可能已过期。'
    else void syncExpired(controller.signal)
    if(force) cacheMessage.value=unavailable.value?'目录已更新，缓存写入失败。':'目录已更新，搜索索引将在查询时重建。'
    groups.value = page.categories
    if (!offline.value && (!shared.current || shared.failure || version.value !== page.version)) void shared.refresh()
    version.value = page.version
    if (owner.value && !owners.value.includes(owner.value)) owner.value=''
    if (!page.categories.some(g=>g.id===selected.value)) selected.value=''
  } catch (e) {
    if (!controller.signal.aborted) error.value = explain(e)
  } finally {
    if (!controller.signal.aborted) loading.value = false
  }
}
function favorite(ids:string[],add:boolean) {
  void feedback.play(add ? 'favorite' : 'remove')
  const targets=new Set(ids)
  saveFavorites(add ? [...new Set([...favorites.value,...ids])] : favorites.value.filter(v=>!targets.has(v)))
}
function saveFavorites(ids:string[]) {
  favorites.value=ids
  try { localStorage.setItem(storageKey,JSON.stringify(favorites.value)) }
  catch { error.value = '浏览器无法保存收藏，本次更改仅在当前页面生效' }
}
// 编辑基线冻结在打开弹窗或上次手动合并时，不跟随 SSE 自动替换。
const latestSite = computed(() => action.value === '编辑网站' && current.value
  ? sites.value.find(site => site.id === current.value?.id) : undefined)
const editBlocked = computed(() => action.value === '编辑网站' &&
  (offline.value || needsVerification.value || !latestSite.value || !!latestSite.value.deleted_at ||
    latestSite.value.version !== current.value?.version))
const checkingConflict = ref(false)

async function checkConflict() {
  if (checkingConflict.value) return
  checkingConflict.value = true
  try {
    await refresh()
    if (!loading.value && !error.value && !offline.value && navigator.onLine) needsVerification.value = false
    recycledConflict.value = false
    listedUrl.value = ''
    problem.value = error.value ? '无法读取最新内容，草稿仍保留，请重试。' : ''
  } finally {
    checkingConflict.value = false
  }
}

/** 用后端统一规范化结果在已加载目录中定位原条目，避免前端另维护一套网址规则。 */
async function openListed() {
  if (busy.value || checkingConflict.value || !listedUrl.value) return
  checkingConflict.value = true
  try {
    const [row] = await preview([listedUrl.value])
    if (!row || row.status === 'invalid' || row.status === 'duplicate') {
      listedUrl.value = ''
      problem.value = '无法定位原条目，请核对网址后重试。'
      return
    }
    if (row.status === 'trash') {
      listedUrl.value = ''
      recycledConflict.value = true
      problem.value = '网址已移入回收站，请先恢复后再查看。'
      return
    }
    const locate = () => sites.value.find(site => !site.deleted_at && site.url === row.url)
    // 只有后端确认仍在正常目录时才信任本地副本；否则刷新一次最新目录再定位。
    let site = row.status === 'exists' ? locate() : undefined
    if (!site) {
      await refresh()
      site = locate()
    }
    if (!site) {
      listedUrl.value = ''
      problem.value = offline.value ? '当前显示缓存，原条目尚未同步，请联网后重试。' : '原条目尚未同步，请稍后重试。'
      return
    }
    dialog.value?.close()
    openForm('编辑网站', site)
  } catch (e) {
    problem.value = explain(e)
  } finally {
    checkingConflict.value = false
  }
}

function mergeDraft(latest: Site, draft: typeof empty) {
  if (busy.value || latest !== latestSite.value || latest.deleted_at || offline.value) return
  current.value = latest
  form.value = draft
  problem.value = ''
  recycledConflict.value = false
  listedUrl.value = ''
  attempt = {payload:'',key:''}
}

function fillFallbackName(url: string) {
  const fallback = hostLabel(url)
  if (fallback && (!form.value.name || form.value.name === autoName)) {
    form.value.name = fallback
    autoName = fallback
  }
}
function stopInspect() {
  window.clearTimeout(inspectTimer)
  inspectController?.abort()
  inspectController = undefined
  inspecting.value = false
  inspectSeq++
}
/** 只读获取待录入网站的名称、描述和图标；仅填入仍为空或上次自动填入的内容。 */
async function runInspect() {
  const url = form.value.url.trim()
  if (action.value !== '添加网站' || !url || busy.value) return
  const seq = ++inspectSeq
  inspectController?.abort()
  const controller = inspectController = new AbortController()
  inspecting.value = true
  inspectNotice.value = ''
  try {
    const result = await inspectSite(url, controller.signal)
    if (controller.signal.aborted || seq !== inspectSeq) return
    // 没有可用图标时由 SiteIcon 按成员偏好生成默认图标，表单同步给出预览。
    inspected.value = { available: result.available, icon: result.icon, generated: !result.icon }
    if (!result.available) {
      inspectNotice.value = '访问异常，无法自动获取网站信息，可手动填写后保存。'
      fillFallbackName(url)
      return
    }
    if (result.name && (!form.value.name || form.value.name === autoName)) {
      form.value.name = result.name
      autoName = result.name
    }
    if (result.description && (!form.value.description || form.value.description === autoDescription)) {
      form.value.description = result.description
      autoDescription = result.description
    }
  } catch {
    if (!controller.signal.aborted && seq === inspectSeq) {
      inspected.value = { available: false, icon: '', generated: true }
      inspectNotice.value = '访问异常，无法自动获取网站信息，可手动填写后保存。'
      fillFallbackName(url)
    }
  } finally {
    if (seq === inspectSeq) inspecting.value = false
  }
}
watch(() => form.value.url, () => {
  if (action.value !== '添加网站' || !dialog.value?.open || busy.value) return
  inspected.value = { available: false, icon: '', generated: false }
  inspectNotice.value = ''
  window.clearTimeout(inspectTimer)
  inspectController?.abort()
  inspectSeq++
  inspecting.value = false
  // 切换网址时撤掉上一网址自动填入且未被成员改写的名称与描述。
  if (form.value.name === autoName) form.value.name = ''
  if (form.value.description === autoDescription) form.value.description = ''
  autoName = autoDescription = ''
  if (!form.value.url.trim()) return
  inspectTimer = window.setTimeout(() => { void runInspect() }, 400)
})

function openForm(mode: typeof action.value, site?:Site) {
  action.value = mode
  current.value = site
  stopInspect()
  autoName = autoDescription = ''
  inspected.value = { available: false, icon: '', generated: false }
  inspectNotice.value = ''
  form.value = site ? {url:site.url,name:site.name,description:site.description,category_id:site.category_id,
    owner:site.owner,contact:site.contact} : {...empty,category_id:selected.value || groups.value.find(g=>g.builtin)?.id || ''}
  problem.value = ''
  recycledConflict.value = false
  listedUrl.value = ''
  attempt = {payload:'',key:''}
  dialog.value?.showModal()
}
async function submit() {
  if (busy.value || editBlocked.value || checkingConflict.value) return
  stopInspect()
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
    if (attempt.payload!==payload) attempt={payload,key:randomId()}
    await save(method,path,data,attempt.key)
    dialog.value?.close()
    if (action.value==='添加网站' || action.value==='恢复网站') switchTab(0)
    await refresh()
  } catch (e) {
    problem.value = explain(e)
    recycledConflict.value = recycled(e)
    listedUrl.value = listed(e) ? String(form.value.url) : ''
    if (action.value === '编辑网站' && staleEdit(e)) {
      await checkConflict()
      if (!editBlocked.value && !problem.value) problem.value = '请核对分类和最新内容后重新确认。'
    }
  } finally { busy.value=false }
}
function switchTab(i:number) {
  governance.value = undefined
  tab.value=i
  searchStore.clearFilters()
}
function shortcut(e:KeyboardEvent) {
  if (e.isComposing || document.querySelector('dialog[open]') || e.defaultPrevented) return
  if(e.target instanceof HTMLElement && (e.target.isContentEditable || e.target.closest('input, textarea, select')))return
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase()==='k') {
    e.preventDefault()
    spotlight.value=true
  } else if(e.key==='/' && !e.ctrlKey && !e.metaKey && !e.altKey) {
    e.preventDefault()
    if(tab.value===2 || statistics.value)switchTab(0)
    void nextTick(()=>search.value?.focus())
  }
}
function readFavorites(event?: StorageEvent) {
  if(event && event.key!==null && event.key!==storageKey) return
  try {
    const saved:unknown=JSON.parse(localStorage.getItem(storageKey) || '[]')
    if (Array.isArray(saved)) favorites.value=[...new Set(saved.filter((x):x is string=>typeof x==='string'))]
  } catch { visitNotice.value='收藏读取失败' }
}
onMounted(()=>{
  readFavorites()
  window.addEventListener('storage',readFavorites)
  window.addEventListener('keydown',shortcut)
  void refresh()
})
// 不打断用户主动发起的同步或缓存清理，也不改写正在编辑的表单。
const { status: syncStatus, needsVerification } = useDirectoryEvents(computed(()=>loading.value || clearing.value), async signal => {
  const stale = await changed(signal)
  if (signal.aborted || loading.value || clearing.value) return false
  if (stale) await refresh()
  return !loading.value && !offline.value && !error.value
})
onUnmounted(()=>{
  window.removeEventListener('storage',readFavorites)
  active?.abort()
  stopInspect()
  window.removeEventListener('keydown',shortcut)
})
</script>

<template>
  <main>
    <header><strong class="brand" :title="shared.current?.description"><img v-if="shared.logo" :src="shared.logo" alt="" width="36" height="36"><i v-else></i>{{ shared.current?.english_name || 'AnyDoor' }}</strong><nav><button v-for="(title,i) in tabs" :key="title" :aria-pressed="tab===i" @click="switchTab(i); feedback.play('tab')">{{ title }}</button></nav>
      <TaskCenter :sites="sites" />
      <button class="primary" :disabled="!groups.length" @click="openForm('添加网站')"><Plus/>添加网站</button></header>
    <div v-if="jobs.notice" class="row"><span role="status">{{ jobs.notice }}</span><button @click="jobs.viewNotice()">查看任务</button><button @click="jobs.notice=''">知道了</button></div>
    <div class="scale" aria-hidden="true"><b :style="{left:`${10+80*tab/(tabs.length-1)}%`}"></b></div>
    <section class="intro"><div><small>ANYDOOR / 0{{ tab+1 }}</small><h1>{{ tabs[tab] }}<sup v-if="!statistics">{{ visible.length }}</sup></h1></div>
      <div class="search"><Search/><input v-if="tab!==2 && !statistics" ref="search" v-model="query" aria-label="搜索网站" maxlength="512" placeholder="搜索名称、拼音、IP…" @keydown.esc="!$event.isComposing && (query='',search?.blur())"/>
        <button v-if="query" aria-label="清空搜索" @click="query=''; search?.focus()"><X/></button>
        <button aria-label="全局搜索" @click="spotlight=true"><kbd>Ctrl K</kbd></button>
      </div>
    </section>
    <SearchPanel v-if="spotlight" :sites="sites" :groups="groups" :version="version" :preferences="preferences" :regular="regular" @close="searchStore.closePanel" @favorite="favorite" @visit="visit" @edit="openForm('编辑网站',$event)"/>
    <div v-show="!statistics" class="filters"><button :aria-pressed="!selected" @click="selected=''">全部</button>
      <button v-for="g in groups" :key="g.id" :aria-pressed="selected===g.id" @click="selected=g.id">{{ g.name }}</button>
      <select v-if="tab!==2" aria-label="筛选维护人" v-model="owner"><option value="">全部维护人</option><option v-for="name in owners" :key="name" :value="name">{{ name }}</option></select>
      <button @click="openForm('新增分类')"><Plus/>新增分类</button>
      <PersonalSettings />
      <HomeLayout />
      <SharedSettings @saved="refresh" />
      <FileManager />
      <LogCenter />
      <BackupCenter />
      <button @click="cacheOpen=true; cacheDialog?.showModal()">目录缓存</button>
      <dialog ref="cacheDialog" aria-label="目录缓存" @close="cacheOpen=false">
        <div class="row"><h2>目录缓存</h2><button autofocus @click="cacheDialog?.close()">关闭</button></div>
        <h3>当前浏览器</h3>
        <p v-if="unavailable">缓存不可用，条目与占用未知。</p>
        <p v-else-if="stored">已缓存 {{ stored.page.total }} 个网站 · 版本 {{ stored.state.version }} · 约 {{ Math.ceil(stored.bytes/1024) }} KiB</p>
        <p v-else>尚未缓存</p>
        <p>仅清除当前浏览器的目录副本。收藏、访问记录、常用统计、偏好和共享数据均保留。重建将重新下载目录。</p>
        <p v-if="cacheMessage || error" role="status">{{ cacheMessage || error }}</p>
        <button :disabled="loading || clearing" @click="clearDirectory">清除目录缓存</button>
        <button :disabled="loading || clearing" @click="synchronize(true)">重建缓存与索引</button>
        <section aria-label="图片缓存">
          <h3>图片缓存</h3>
          <p>当前浏览器图片版本：{{ imageCache.version ? '已设置独立请求版本' : '未单独刷新' }} · 条目与占用由浏览器管理，未知。</p>
          <p>刷新后，此浏览器会重新请求上传的图标和封面。原始图片和网站设置会保留。</p>
          <button @click="refreshImages">刷新图片缓存</button>
          <p v-if="imageCacheMessage" role="status">{{ imageCacheMessage }}</p>
        </section>
        <BusinessCache v-if="cacheOpen" />
      </dialog>
      <CategoryManager :groups="groups" :sites="sites" :version="version" @refresh="refresh"/>
      <DiscoveryResults :groups="groups" :sites="sites" @trash="switchTab(2)" @refresh="refresh" @submitted="discoveryVersion++" />
      <button :disabled="!groups.length" @click="historyOpen=true">发现历史</button>
      <DiscoveryHistory :open="historyOpen" :version="discoveryVersion" :groups="groups" @close="historyOpen=false" />
      <BatchImport :groups="groups" @updated="switchTab(0);refresh()" @trash="switchTab(2)"/></div>
    <p v-if="syncStatus && !loading && !error" aria-live="polite">{{ syncStatus }}</p>
    <p v-if="overviewError && (statistics || (showHome && home.visible.includes('overview')))" role="alert">{{ overviewError }} <button @click="retryOverview++">重试统计</button></p>
    <StatisticsCenter v-if="statistics && overview" :overview="overview" :groups="groups" :sites="sites" :favorites="favorites" @category="browseCategory" @select="switchTab" @manage="manageScope"
      @visit="visit" @favorite="favorite" @detail="showSiteDetail" @edit="(site: Site) => openForm('编辑网站', site)" />
    <div v-if="governance" class="row">
      <span>治理清单：{{ governance.name }} · 进入时的 {{ governance.ids.size }} 个网站</span>
      <button @click="switchTab(0)">退出清单</button>
    </div>
    <HomeModules v-if="(showHome || team) && !loading && !error" :overview="overview" :team="team" :sites="sites"
      :categories="groups.length" :favorites="favorites" :recent="recentIds" :frequent="regular"
      @visit="visit" @select="switchTab">
    <section class="popular" aria-label="团队热门">
      <div class="row">
        <b>{{ team ? `访问量前 ${shared.current?.popular_limit ?? 10} 名` : '团队热门' }}</b>
        <small>北京时间 · 按自然日</small>
        <select v-model="period" aria-label="统计周期">
          <option v-for="(label,key) in periods" :value="key" :key="key">{{ label }}</option>
        </select>
      </div>
      <p v-if="pending" role="status">正在加载榜单…</p>
      <p v-else-if="failure" role="alert">团队热门加载失败 <button @click="retry++">重试榜单</button></p>
      <p v-else-if="!popular.length">本周期暂无团队访问记录</p>
      <template v-else-if="team">
        <RankingChart :names="popular.map(item => item.site.name)" :visits="popular.map(item => item.visits)" label="团队热门排行图" />
      </template>
      <ol v-else-if="!team">
        <li v-for="item in popular" :key="item.site.id">
          <a :href="item.site.url" :target="personal.settings.target" rel="noopener noreferrer" @click="visit(item.site)" @auxclick.middle="visit(item.site)">
            <b>{{ item.rank }}</b><span>{{ item.site.name }}</span><small>{{ item.visits }} 次</small>
          </a>
        </li>
      </ol>
    </section>
    </HomeModules>
    <p v-if="error" role="alert">{{ error }} <button @click="refresh">重新加载</button></p>
    <p v-else-if="loading" role="status">正在同步目录…</p>
    <p v-else-if="searchFailed" role="alert">检索组件加载失败，请清空后重试。</p>
    <p v-else-if="searching" role="status">正在搜索…</p>
    <section v-else-if="!statistics && !visible.length && (!team || popular.length)" class="empty"><div class="portal" aria-hidden="true"></div>
      <h2>{{ query || selected || owner ? '没有匹配的网站' : emptyLabels[tab] }}</h2>
      <button v-if="query || selected || owner" @click="switchTab(tab)">清除筛选</button>
      <button v-else-if="tab===0 || tab===6" class="primary" @click="openForm('添加网站')">添加第一个网站 <ArrowUpRight/></button>
      <button v-else @click="switchTab(0)">浏览网站目录 <ArrowUpRight/></button>
    </section>
    <p v-if="visitNotice" role="alert">{{ visitNotice }}</p>
    <div v-if="tab===3 || tab===4" class="row">
      <small>{{ tab===3 ? '此浏览器 · 最近 20 个网站' : '此浏览器 · 近 30 天访问次数前 10 名' }}</small>
      <button v-if="tab===3 && Object.keys(recent).length" @click="historyDialog?.showModal()">清空最近访问</button>
    </div>
    <dialog ref="historyDialog" aria-label="清空最近访问">
      <form method="dialog">
        <p>清空此浏览器的全部最近访问记录？常用统计、收藏及团队数据会保留。</p>
        <footer><button autofocus>取消</button><button class="primary" @click="removeRecent()">确认清空</button></footer>
      </form>
    </dialog>
    <SiteGrid v-if="!statistics" ref="siteGrid" :unverified="offline || needsVerification" :governance="!!governance" :query="query.trim()" :ranks="team ? ranks : undefined" :recent="recent" @visit="visit" @remove-recent="removeRecent" :sites="visible" :groups="groups" :version="version" :category="selected" :filtered="!!query.trim() || !!owner || !!governance"
      :tab="tab" :favorites="favorites" :reload="refresh" @reorder-favorites="saveFavorites" @favorite="favorite" @edit="openForm"/>
    <dialog ref="dialog" aria-labelledby="dialog-title" @close="stopInspect" @cancel.prevent="!busy && !checkingConflict && dialog?.close()">
      <form @submit.prevent="submit"><div class="row"><h2 id="dialog-title">{{ action }}</h2><button type="button" aria-label="关闭" :disabled="busy || checkingConflict" @click="dialog?.close()"><X/></button></div>
        <p v-if="action==='删除网站'">确认将「{{ current?.name }}」移入共享回收站？所有成员的目录都会移除该网站。</p>
        <p v-else-if="action==='恢复网站'">将「{{ current?.name }}」恢复至共享目录？</p>
        <label v-else-if="action==='新增分类'">分类名称<input v-model.trim="form.name" required maxlength="60"></label>
        <template v-else>
          <label>网址<input v-model.trim="form.url" required maxlength="4096" placeholder="example.com 或 192.0.2.1:8080"></label>
          <p v-if="action==='添加网站' && inspecting" role="status">正在获取网站信息…</p>
          <p v-else-if="action==='添加网站' && inspectNotice" role="status">{{ inspectNotice }}</p>
          <p v-if="action==='添加网站' && inspected.icon" class="row"><img :src="inspected.icon" alt="自动获取的网站图标" width="32" height="32">已自动获取网站图标</p>
          <p v-else-if="action==='添加网站' && inspected.generated" class="row"><SiteIcon :icon="''" :name="form.name || hostLabel(form.url) || '网站'" :category="groups.some(g => g.id === form.category_id && !g.builtin)" />已自动生成网站图标</p>
          <label>网站名称<input v-model.trim="form.name" maxlength="160" placeholder="留空使用主机名"></label>
          <label>分类<select v-model="form.category_id" required><option v-for="g in groups" :key="g.id" :value="g.id">{{ g.name }}</option></select></label>
          <label>描述<textarea v-model.trim="form.description" maxlength="2000"></textarea></label>
          <label>维护人<input v-model.trim="form.owner" maxlength="100"></label>
          <label>联系方式<input v-model.trim="form.contact" maxlength="200"></label>
        </template>
        <template v-if="editBlocked && current">
          <p v-if="offline || needsVerification" role="alert">目录尚未联网核对，草稿已保留，暂不能保存。</p>
          <p v-else-if="!latestSite || latestSite.deleted_at" role="alert">该网站已移入回收站或不存在。草稿已保留，不能覆盖已删除的网站。</p>
          <SiteConflict v-else :key="`${latestSite.id}:${latestSite.version}`" :original="current"
            :latest="latestSite" :draft="form" :groups="groups" :disabled="busy || checkingConflict"
            @merge="mergeDraft" />
        </template>
        <p v-if="problem" role="alert">{{ problem }}</p>
        <button v-if="recycledConflict" type="button" :disabled="busy || checkingConflict"
          @click="dialog?.close(); switchTab(2)">前往回收站恢复</button>
        <button v-if="listedUrl" type="button" :disabled="busy || checkingConflict"
          @click="openListed">查看并编辑原条目</button>
        <button v-if="action==='编辑网站' && (editBlocked || problem)" type="button"
          :disabled="busy || checkingConflict" @click="checkConflict">重新获取最新内容</button>
        <button class="primary" :disabled="busy || editBlocked || checkingConflict">{{ busy?'提交中…':action==='删除网站'?'确认移入回收站':'确认' }}</button>
      </form>
    </dialog>
    <footer v-if="shared.current?.footer" class="site-footer">{{ shared.current.footer }}</footer>
  </main>
</template>
