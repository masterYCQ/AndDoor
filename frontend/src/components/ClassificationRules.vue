<script setup lang="ts">
import { randomId } from "../utils/random-id";
import { computed, reactive, ref, watch } from 'vue'
import { explain, save, staleEdit, type Category } from '../api/catalog'
import { useShared } from '../stores/shared'
import { classifier, CONDITION_LIMIT, fields, RULE_LIMIT, validRules, type Condition, type Rule } from '../utils/classification'

const props = defineProps<{groups:Category[]}>()
const shared = useShared()
const rules = ref<Rule[]>([])
const base = ref('')
const version = ref(0)
const sample = reactive({url:'',name:'',description:''})
const message = ref('')
const error = ref('')
const busy = ref(false)
const dirty = computed(()=>JSON.stringify(rules.value) !== base.value)
const stale = computed(()=>version.value !== shared.snapshot?.version)
let attempt = { body:'', key:'' }
const ids = new WeakMap<object,number>()
let nextId = 0
function id(value:object) {
  if (!ids.has(value)) ids.set(value,++nextId)
  return ids.get(value)
}
function load() {
  const snapshot = shared.snapshot
  if (!snapshot) return
  version.value = snapshot.version
  base.value = JSON.stringify(snapshot.settings.classification_rules)
  rules.value = structuredClone(snapshot.settings.classification_rules)
  message.value = error.value = ''
}
watch(()=>shared.snapshot,()=>{ if (!version.value || !dirty.value) load() },{immediate:true})
watch([rules,sample],()=>{ message.value = '' },{deep:true,flush:'sync'})
function condition():Condition { return {field:'name',mode:'keyword',text:''} }
function add() {
  if (rules.value.length >= RULE_LIMIT) return
  rules.value.push({name:'',enabled:true,category_id:props.groups.find(g=>g.builtin)?.id ?? '',match:'all',conditions:[condition()]})
}
function move(index:number, delta:number) {
  const target = index + delta
  if (target >= 0 && target < rules.value.length) rules.value.splice(target,0,...rules.value.splice(index,1))
}
function remove(index:number) {
  if (window.confirm('从当前草稿移除此规则？保存后全员生效。')) rules.value.splice(index,1)
}
function valid(value:unknown):value is Rule[] {
  error.value = ''
  if (!validRules(value)) error.value = '请核对规则名称、条件长度和正则格式，最多 30 条规则，每条 1 至 5 个条件。'
  else if (value.some(rule=>!props.groups.some(g=>g.id===rule.category_id))) error.value = '目标分类不存在，请先核对分类。'
  else return true
  return false
}
function test() {
  if (!valid(rules.value)) return
  const result = classifier(rules.value,props.groups)(sample)
  message.value = result ? `命中「${result.name}」，推荐「${props.groups.find(g=>g.id===result.category_id)?.name}」` : '未命中启用的自定义规则'
}
async function importRules(event:Event) {
  if (!(event.target instanceof HTMLInputElement)) return
  const file = event.target.files?.[0]
  event.target.value = ''
  if (!file) return
  if (file.size > 128 * 1024) { error.value = '规则文件不能超过 128 KiB'; return }
  busy.value = true
  try {
    const value:unknown = JSON.parse(await file.text())
    if (valid(value) && window.confirm(`将当前规则草稿替换为导入的 ${value.length} 条规则？`)) rules.value = value
  } catch { error.value = '无法读取规则，请检查 JSON 格式' }
  finally { busy.value = false }
}
function exportRules() {
  if (!valid(rules.value)) return
  const link = document.createElement('a')
  const url = URL.createObjectURL(new Blob([JSON.stringify(rules.value,null,2)],{type:'application/json'}))
  link.href = url
  link.download = 'classification-rules.json'
  link.click()
  window.setTimeout(()=>URL.revokeObjectURL(url),1000)
}
async function submit() {
  if (!shared.current || stale.value || busy.value || !dirty.value || !valid(rules.value)) return
  if (!window.confirm(`将 ${rules.value.length} 条分类规则保存给全员？只影响后续识别，不改动已有网站和草稿。`)) return
  busy.value = true
  try {
    const data = {version:version.value,settings:{...shared.current,classification_rules:rules.value}}
    const body = JSON.stringify(data)
    if (attempt.body!==body) attempt = {body,key:randomId()}
    await save('put','/settings',data,attempt.key)
    base.value = JSON.stringify(rules.value)
    await shared.refresh()
    message.value = shared.failure ? '已保存，尚未读回最新设置。' : '已保存共享分类规则。'
  } catch (cause) {
    error.value = explain(cause)
    if (staleEdit(cause)) await shared.refresh()
  } finally { busy.value = false }
}
</script>

<template>
  <details>
    <summary>分类推荐规则（{{ rules.length }}）</summary>
    <p>依次匹配，第一条命中即采用。正则支持锚点、点号和字符类，不支持量词、括号或分支。</p>
    <p v-if="shared.failure" role="alert">{{ shared.failure }} <button @click="shared.refresh()">重新读取设置</button></p>
    <fieldset :disabled="busy || !version">
      <legend>规则草稿</legend>
      <article v-for="(rule,index) in rules" :key="id(rule)">
        <label>规则名称<input v-model.trim="rule.name" maxlength="60"></label>
        <label><input v-model="rule.enabled" type="checkbox">启用</label>
        <label>目标分类<select v-model="rule.category_id"><option v-for="group in groups" :key="group.id" :value="group.id">{{ group.name }}</option></select></label>
        <label>匹配方式<select v-model="rule.match"><option value="all">全部符合</option><option value="any">任一符合</option></select></label>
        <div v-for="(item,i) in rule.conditions" :key="id(item)" class="tools">
          <select v-model="item.field" aria-label="匹配字段"><option v-for="(label,key) in fields" :key="key" :value="key">{{ label }}</option></select>
          <select v-model="item.mode" aria-label="条件类型"><option value="keyword">关键词</option><option value="regex">正则</option></select>
          <input v-model.trim="item.text" maxlength="80" aria-label="匹配内容">
          <button :disabled="rule.conditions.length===1" @click="rule.conditions.splice(i,1)">移除条件</button>
        </div>
        <div class="tools"><button :disabled="rule.conditions.length>=CONDITION_LIMIT" @click="rule.conditions.push(condition())">增加条件</button>
          <button :disabled="!index" @click="move(index,-1)">规则上移</button><button :disabled="index===rules.length-1" @click="move(index,1)">规则下移</button>
          <button @click="remove(index)">删除规则</button></div>
      </article>
      <button :disabled="rules.length>=RULE_LIMIT" @click="add">新增分类规则</button>
      <label>导入规则 JSON<input type="file" accept=".json" @change="importRules"></label>
      <button @click="exportRules">导出规则 JSON</button>
      <details><summary>本地匹配测试</summary>
        <label v-for="(label,key) in fields" :key="key">样例{{ label }}<input v-model="sample[key]" :maxlength="key==='url'?4096:key==='name'?160:2000"></label>
        <button @click="test">测试匹配</button>
      </details>
      <p v-if="stale" role="alert">共享设置已变化，规则草稿已保留。<button @click="load">放弃草稿并载入最新规则</button></p>
      <button :disabled="!dirty || stale || shared.loading || !!shared.failure" @click="submit">保存共享规则</button>
    </fieldset>
    <p v-if="error" role="alert">{{ error }}</p><p v-if="message" role="status">{{ message }}</p>
  </details>
</template>

<style scoped>
fieldset { min-width:0; display:grid; grid-template-columns:minmax(0,1fr); gap:10px; border:1px solid var(--line); border-radius:var(--radius) }
label { display:flex; gap:8px; align-items:center; flex-wrap:wrap }
input,select { min-width:0; max-width:100% }
summary { cursor:pointer; padding-block:8px }
</style>
