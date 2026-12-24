<script setup lang="ts">
import { randomId } from "../utils/random-id";
import { computed, ref, watch } from 'vue'
import { createCategory, explain, preview, type Category, type Site } from '../api/catalog'
import { taskCommand } from '../api/tasks'
import { useTasks } from '../stores/tasks'
import { exportResults, parseList, recommend, snapshotRows, type Candidate } from '../utils/discovery'

import { readDrafts, removeDraft, storeDraft } from '../utils/discovery-drafts'

import ClassificationRules from './ClassificationRules.vue'
import { classifier } from '../utils/classification'
import { useShared } from '../stores/shared'

const shared = useShared()
const draftName = ref('')
const draftMessage = ref('')
const drafts = ref<ReturnType<typeof readDrafts>>([])
const removing = ref('')
const props = defineProps<{groups:Category[];sites:Site[]}>()
const emit = defineEmits<{ trash: []; refresh: []; submitted: [] }>()
const jobs = useTasks()
const modal = ref<HTMLDialogElement>()
const input = ref('')
const rows = ref<Candidate[]>([])
const busy = ref(false)
const error = ref('')
const query = ref('')
const type = ref('')
const category = ref('')
const status = ref('')
const batchGroup = ref('')
const owner = ref('')
const contact = ref('')
const duplicates = ref(0)
// 没有合适分类时成员在发现流程内手动新建一级分类，成功后再由共享目录同步结果。
const newCategory = ref('')
const categoryMessage = ref('')
const categoryProblem = ref('')
const categoryBusy = ref(false)
let categoryAttempt = { name: '', key: '' }
const pendingCategory = ref('')
const labels = {ready:'未收录',exists:'已收录',trash:'回收站中',invalid:'格式错误',duplicate:'批内重复'}
const visible = computed(()=>rows.value.filter(row=>(!type.value || type.value===row.type) &&
  (!category.value || category.value===row.category_id) && (!status.value || status.value===row.status) &&
  `${row.url} ${row.name} ${row.description}`.toLowerCase().includes(query.value.trim().toLowerCase())))
const selected = computed(()=>rows.value.filter(row=>row.checked && row.status==='ready'))
const types = computed(()=>Array.from(new Set(rows.value.map(row=>row.type))))
let attempt = {body:'',key:''}
function updateDrafts(action?:()=>void) {
  draftMessage.value = ''
  try {
    action?.()
    drafts.value = readDrafts()
    removing.value = ''
    if (action) draftMessage.value = '本机草稿已更新'
  } catch (e) {
    draftMessage.value = e instanceof Error && e.name==='Error' ? e.message : '本机存储不可用或空间不足，原草稿未覆盖'
  }
}
async function restoreDraft(id:string) {
  const draft = drafts.value.find(item=>item.id===id)
  if (!draft || busy.value) return
  const previous = rows.value
  rows.value = draft.rows.map(row=>({...row}))
  if (!await inspect(true)) { rows.value = previous; return }
  draftName.value = draft.name
  duplicates.value = 0
  input.value = draft.rows.map(row=>row.url).join('\n')
  resetFilters()
  draftMessage.value = '已重新判重。已收录或在回收站中的条目已取消勾选。'
}
function show() {
  updateDrafts()
  categoryProblem.value = ''
  categoryMessage.value = ''
  newCategory.value = ''
  pendingCategory.value = ''
  modal.value?.showModal()
  if (rows.value.length) void inspect(true)
}
function resetFilters() { query.value = type.value = category.value = status.value = '' }
/** 成员明确新建一级分类；请求失败保留输入和同一幂等键，重名等业务错误直接提示。 */
async function addCategory() {
  const name = newCategory.value.trim()
  if (!name || categoryBusy.value || busy.value) return
  categoryBusy.value = true
  categoryProblem.value = ''
  categoryMessage.value = ''
  try {
    if (categoryAttempt.name !== name) categoryAttempt = { name, key: randomId() }
    const id = await createCategory(name, categoryAttempt.key)
    categoryAttempt = { name: '', key: '' }
    newCategory.value = ''
    pendingCategory.value = id
    categoryMessage.value = `已新建一级分类「${name}」，正在同步目录…`
    emit('refresh')
  } catch (e) {
    categoryProblem.value = explain(e)
  } finally {
    categoryBusy.value = false
  }
}
watch(() => props.groups, groups => {
  const id = pendingCategory.value
  if (!id) return
  const group = groups.find(g => g.id === id)
  if (!group) return
  pendingCategory.value = ''
  batchGroup.value = group.id
  categoryMessage.value = `已新建一级分类「${group.name}」，已选为统一分类。`
})
async function inspect(recheck=false) {
  if (busy.value) return false
  error.value = ''
  busy.value = true
  try {
    if (!recheck) {
      await shared.refresh()
      if (shared.failure || !shared.current) throw Error('暂时无法核对共享推荐规则，请重试')
    }
    const entries = recheck ? rows.value : parseList(input.value)
    const checked = await preview(entries.map(row=>row.url))
    if (checked.length!==entries.length) throw Error('预览条数不一致')
    const classify = classifier(shared.current?.classification_rules ?? [], props.groups)
    const next:Candidate[] = []
    let skipped = 0
    for (const [index,entry] of entries.entries()) {
      const {url,status} = checked[index]
      if (status==='duplicate') { skipped++; continue }
      if (status==='invalid') throw Error(`第 ${index+1} 条网址无效，请修改后重新预览`)
      if (recheck) {
        const original = rows.value[index]
        next.push({...original,status,url,checked:original.checked && status==='ready'})
      } else {
        next.push({...entry,url,status,checked:false,owner:'',contact:'',
          ...recommend(url,entry.name,entry.description,props.groups,props.sites,classify({...entry,url}))})
      }
    }
    rows.value = next
    if (!recheck) { duplicates.value = skipped; resetFilters() }
    return true
  } catch (e) { error.value = e instanceof Error && e.name==='Error' ? e.message : explain(e); return false }
  finally { busy.value = false }
}
function choose(value:boolean) {
  for (const row of visible.value) row.checked = value && row.status==='ready'
}
function applyBatch() {
  for (const row of selected.value) {
    if (batchGroup.value) { row.category_id = batchGroup.value; row.reason='手动批量指定' }
    if (owner.value) row.owner = owner.value
    if (contact.value) row.contact = contact.value
  }
}
async function submit() {
  if (busy.value || !selected.value.length) return
  const original = selected.value.length
  if (!await inspect(true)) return
  if (selected.value.length!==original) { error.value='收录状态已变化，请核对剩余勾选再确认'; return }
  if (selected.value.some(row=>!props.groups.some(g=>g.id===row.category_id))) {
    error.value='存在失效分类，请重新选择'; return
  }
  busy.value=true
  try {
    const items=selected.value.map(({url,name,description,category_id,owner,contact})=>({url,name,description,category_id,owner,contact}))
    // 提交时冻结完整快照供历史查看与导出，重试判定与幂等键同时覆盖提交条目和快照。
    const discovery={rows:snapshotRows(rows.value,props.groups)}
    const body=JSON.stringify([items,discovery])
    if (attempt.body!==body) attempt={body,key:randomId()}
    const id=await taskCommand(attempt.key,{items,discovery})
    attempt={body:'',key:''}
    for (const row of rows.value) row.checked=false
    modal.value?.close()
    emit('submitted')
    jobs.track(id)
  } catch (e) { error.value=explain(e) }
  finally { busy.value=false }
}
</script>
<template>
  <button :disabled="!groups.length" @click="show">发现结果</button>
  <dialog ref="modal" aria-label="发现结果" @cancel.prevent="!busy && modal?.close()">
    <div class="row"><h2>发现结果</h2><button :disabled="busy" @click="modal?.close()">关闭</button></div>
    <p>仅处理离线清单，不访问目标网站。未确认的内容不会加入目录。</p>
    <p v-if="error" role="alert">{{ error }}</p>
    <fieldset :disabled="busy">
      <ClassificationRules :groups="groups" />
      <p v-if="draftMessage" role="status">{{ draftMessage }}</p>
      <template v-if="!rows.length">
        <details v-if="drafts.length"><summary>本机草稿（{{ drafts.length }}）</summary>
          <article v-for="draft in drafts" :key="draft.id">
            <p>{{ draft.name || '未命名草稿' }} · {{ draft.rows.length }} 条 · {{ new Date(draft.saved).toLocaleString() }}</p>
            <button @click="restoreDraft(draft.id)">打开并核对</button>
            <button v-if="removing!==draft.id" @click="removing=draft.id">移除草稿</button>
            <template v-else><button @click="removing=''">取消</button><button @click="updateDrafts(()=>removeDraft(draft.id))">确认移除此草稿</button></template>
          </article>
        </details>
        <label>每行一个网址，可用制表符追加名称和描述（最多 100 条）<textarea v-model="input" rows="7" maxlength="630000" placeholder="https://example.com" /></label>
        <button @click="inspect()">识别并核对清单</button>
      </template>
      <template v-else>
        <details><summary>保存本机草稿</summary>
          <p>勾选、分类及维护人联系方式会保存在当前浏览器，使用同一浏览器的人也可以查看。</p>
          <label>草稿名称<input v-model.trim="draftName" maxlength="80"></label>
          <button @click="updateDrafts(()=>storeDraft(draftName,rows))">保存为新草稿</button>
        </details>
        <p>显示 {{ visible.length }} / {{ rows.length }} 条，去除批内重复 {{ duplicates }} 条。已选 {{ selected.length }} 条（含筛选外）。</p>
        <div class="tools">
          <input v-model="query" type="search" aria-label="搜索发现结果" placeholder="名称、描述、网址">
          <select v-model="type" aria-label="识别类型"><option value="">全部类型</option><option v-for="value in types" :key="value">{{ value }}</option></select>
          <select v-model="category" aria-label="按分类筛选"><option value="">全部分类</option><option v-for="group in groups" :key="group.id" :value="group.id">{{ group.name }}</option></select>
          <select v-model="status" aria-label="收录状态"><option value="">全部状态</option><option value="ready">未收录</option><option value="exists">已收录</option><option value="trash">回收站中</option></select>
          <button @click="resetFilters">清除筛选</button><button @click="inspect(true)">重新判重</button>
          <button @click="choose(true)">勾选可见未收录项</button><button @click="choose(false)">取消可见勾选</button>
          <button :disabled="!visible.length" @click="exportResults(visible,'xlsx',groups)">导出筛选结果 Excel</button>
          <button :disabled="!visible.length" @click="exportResults(visible,'csv',groups)">导出筛选结果 CSV</button>
          <button :disabled="!visible.length" @click="exportResults(visible,'json',groups)">导出筛选结果 JSON</button>
        </div>
        <details><summary>批量设置已选项</summary>
          <label>统一分类<select v-model="batchGroup"><option value="">保留原分类</option><option v-for="group in groups" :key="group.id" :value="group.id">{{ group.name }}</option></select></label>
          <label>统一维护人<input v-model.trim="owner" maxlength="100"></label>
          <label>统一联系方式<input v-model.trim="contact" maxlength="200"></label>
          <button :disabled="!selected.length" @click="applyBatch">应用到全部勾选项</button>
        </details>
        <details><summary>新建一级分类</summary>
          <p>没有合适的现有分类时，可先新建一个共享一级分类，再为勾选项选择它。</p>
          <label>新分类名称<input v-model.trim="newCategory" aria-label="新建分类名称" maxlength="60"></label>
          <button type="button" :disabled="categoryBusy || !newCategory" @click="addCategory">{{ categoryBusy ? '正在新建…' : '新建分类' }}</button>
          <p v-if="categoryProblem" role="alert">{{ categoryProblem }}</p>
          <p v-if="categoryMessage" role="status">{{ categoryMessage }}</p>
        </details>
        <article v-for="row in visible" :key="row.url">
          <label><input type="checkbox" v-model="row.checked" :disabled="row.status!=='ready'">{{ row.url }}</label>
          <p>{{ labels[row.status] }} · {{ row.type }} · {{ row.reason }}</p>
          <button v-if="row.status==='trash'" type="button" :disabled="busy" @click="modal?.close(); emit('trash')">查看回收站并恢复</button>
          <div v-if="row.status==='ready'" class="tools">
            <input v-model.trim="row.name" aria-label="网站名称" maxlength="160" placeholder="默认使用主机名">
            <input v-model.trim="row.description" aria-label="网站描述" maxlength="2000" placeholder="描述">
            <select v-model="row.category_id" aria-label="确认分类" @change="row.reason='手动指定'"><option v-for="g in groups" :key="g.id" :value="g.id">{{ g.name }}</option></select>
            <input v-model.trim="row.owner" aria-label="维护人" maxlength="100" placeholder="维护人">
            <input v-model.trim="row.contact" aria-label="联系方式" maxlength="200" placeholder="联系方式">
          </div>
        </article>
        <p v-if="!visible.length">没有匹配的结果。</p>
        <div class="tools"><button @click="rows=[]">返回原始清单</button>
          <button class="primary" :disabled="!selected.length" @click="submit">确认收录全部 {{ selected.length }} 个勾选项</button></div>
      </template>
    </fieldset>
  </dialog>
</template>
<style scoped>
dialog { width:min(94vw,780px); overflow-wrap:anywhere }
fieldset { border:0; padding:0; margin:0; min-width:0 }
.tools { display:flex; flex-wrap:wrap; gap:8px; margin-block:12px }
.tools input,.tools select { flex:1 1 160px; max-width:100%; min-width:0 }
article { border-top:1px solid var(--line); padding-block:12px }
summary { cursor:pointer }
</style>
