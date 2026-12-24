<script setup lang="ts">
import { randomId } from "../utils/random-id";
import {computed,onBeforeUnmount,ref} from 'vue'
import {duplicate,explain,inspectSite,preview,save,type Category,type PreviewStatus} from '../api/catalog'
import {taskCommand} from '../api/tasks'
import {useTasks} from '../stores/tasks'
import {hostLabel} from '../utils/url-host'
import SiteIcon from './SiteIcon.vue'
const jobs=useTasks()
const props=defineProps<{groups:Category[]}>()
const emit=defineEmits<{updated:[];trash:[]}>()
const labels={ready:'可导入',invalid:'格式错误，请返回修改',duplicate:'同批重复',exists:'已收录',trash:'回收站中',done:'已导入',failed:'失败',skipped:'已跳过'}
type RowStatus=PreviewStatus|'done'|'failed'|'skipped'
interface Row {url:string;status:RowStatus;key:string;checked:boolean;name:string;description:string;icon:string;notice:string;error:string;inspected:boolean}
const modal=ref<HTMLDialogElement>()
const rows=ref<Row[]>([])
const input=ref('')
const group=ref('')
const owner=ref('')
const contact=ref('')
const busy=ref(false)
const submitted=ref(false)
const error=ref('')
let inspectController:AbortController|undefined
const selected=computed(()=>rows.value.filter(r=>r.checked&&r.status==='ready'))
const failed=computed(()=>rows.value.filter(r=>r.status==='failed'))
const success=computed(()=>rows.value.filter(r=>r.status==='done').length)
function stopInspect(){
  inspectController?.abort()
  inspectController=undefined
}
/** 对可导入条目读取公开信息，仅补充空白字段；分批并发，关闭或重新预览时取消旧请求。 */
async function inspectRows(targets:Row[]){
  stopInspect()
  const controller=inspectController=new AbortController()
  let cursor=0
  const worker=async()=>{
    while(cursor<targets.length && !controller.signal.aborted){
      const row=targets[cursor++]
      try{
        const result=await inspectSite(row.url,controller.signal)
        if(controller.signal.aborted)return
        row.inspected=true
        row.notice=result.available?'':'访问异常，可手动填写'
        if(!result.available)continue
        if(result.name && !row.name)row.name=result.name
        if(result.description && !row.description)row.description=result.description
        row.icon=result.icon
      }catch(e){
        if(controller.signal.aborted)return
        row.inspected=true
        row.notice='访问异常，可手动填写'
      }
    }
  }
  await Promise.all([worker(),worker(),worker()])
}
function open(){
  stopInspect()
  rows.value=[];input.value='';owner.value='';contact.value='';error.value='';submitted.value=false
  group.value=props.groups.find(g=>g.builtin)?.id||''
  modal.value?.showModal()
}
function close(){
  if(busy.value)return
  stopInspect()
  modal.value?.close()
}
async function inspect(){
  stopInspect()
  const urls=input.value.split(/\r?\n/).map(v=>v.trim()).filter(Boolean)
  if(!urls.length||urls.length>100){error.value='每次请提供 1 至 100 条网址';return}
  busy.value=true;error.value=''
  try{
    rows.value=(await preview(urls)).map(r=>({...r,checked:r.status==='ready',name:'',description:'',icon:'',notice:'',error:'',inspected:false,key:randomId()}))
    busy.value=false
    void inspectRows(rows.value.filter(r=>r.status==='ready'))
  }
  catch(e){error.value=explain(e);busy.value=false}
}
function toggle(value:boolean){for(const r of rows.value)r.checked=value&&r.status==='ready'}
let attempt: {key:string; fingerprint:string} | undefined
/** 请求结果未知时保留同一操作键，只有成员确认的条目能进入任务。 */
async function background(){
  if(busy.value || !selected.value.length)return
  stopInspect()
  const items=selected.value.map(({url,name,description})=>({
    url,name,description,category_id:group.value,owner:owner.value,contact:contact.value,
  }))
  const fingerprint=JSON.stringify(items)
  if(attempt?.fingerprint!==fingerprint)attempt={key:randomId(),fingerprint}
  busy.value=true
  error.value=''
  try{
    const id=await taskCommand(attempt.key,{items})
    attempt=undefined
    modal.value?.close()
    jobs.track(id)
  }catch(e){error.value=explain(e)}finally{busy.value=false}
}
async function submit(items:Row[]){
  if(busy.value)return
  stopInspect()
  busy.value=true;submitted.value=true
  try{
    for(const row of [...items]){
      try{
        await save('post','/websites',{url:row.url,name:row.name,description:row.description,category_id:group.value,owner:owner.value,contact:contact.value},row.key)
        row.status='done';row.error=''
      }catch(e){row.status=duplicate(e)?'skipped':'failed';row.error=explain(e)}
    }
  }finally{busy.value=false;emit('updated')}
}
onBeforeUnmount(stopInspect)
</script>
<template>
<button :disabled="!groups.length" @click="open">批量粘贴</button>
<dialog ref="modal" aria-label="批量粘贴" @cancel.prevent="close" @close="stopInspect">
<form @submit.prevent="!rows.length && !busy && inspect()">
<div class="row"><h2>批量粘贴</h2><button type="button" :disabled="busy" @click="close">关闭</button></div>
<template v-if="!rows.length">
<label>每行一个网址，最多 100 条<textarea v-model="input" rows="7" :disabled="busy" placeholder="https://example.com"></textarea></label>
<p v-if="error" role="alert">{{error}}</p><button class="primary" :disabled="busy">预览网址</button>
</template>
<template v-else>
<fieldset :disabled="busy">
<p v-if="error" role="alert">{{error}}</p>
<template v-if="!submitted">
<label>统一分类<select v-model="group"><option v-for="g in groups" :value="g.id" :key="g.id">{{g.name}}</option></select></label>
<label>统一维护人<input v-model.trim="owner" maxlength="100"></label><label>统一联系方式<input v-model.trim="contact" maxlength="200"></label>
<div class="row"><button type="button" @click="toggle(true)">全选</button><button type="button" @click="toggle(false)">取消全选</button><button type="button" @click="stopInspect();rows=[]">返回修改网址</button></div>
</template>
<p v-else role="status">成功 {{success}} · 失败 {{failed.length}} · {{busy?'处理中':'跳过 '+(rows.length-success-failed.length)}}</p>
<section v-for="row in rows" :key="row.key">
<label class="choice"><input v-if="!submitted" type="checkbox" v-model="row.checked" :disabled="row.status!=='ready'">{{row.url}}</label>
<small>{{labels[row.status]}} {{row.error}}</small>
<button v-if="row.status==='trash'" type="button" :disabled="busy" @click="close();emit('trash')">查看回收站</button>
<template v-if="row.checked&&!submitted">
<p v-if="row.notice" role="status"><img v-if="row.icon" :src="row.icon" alt="自动获取的网站图标" width="24" height="24"><SiteIcon v-else :icon="''" :name="row.name || hostLabel(row.url) || '网站'" :category="groups.some(g => g.id === group && !g.builtin)" />{{row.notice}}</p>
<p v-else-if="row.icon" role="status"><img :src="row.icon" alt="自动获取的网站图标" width="24" height="24">已自动获取网站图标</p>
<p v-else-if="row.inspected" role="status"><SiteIcon :icon="''" :name="row.name || hostLabel(row.url) || '网站'" :category="groups.some(g => g.id === group && !g.builtin)" />已自动生成网站图标</p>
<input v-model.trim="row.name" aria-label="网站名称" placeholder="名称（默认使用主机名）" maxlength="160"><input v-model.trim="row.description" aria-label="描述" placeholder="描述" maxlength="2000"></template>
<button v-if="row.status==='failed'" type="button" :disabled="busy" @click="submit([row])">重试此项</button>
</section>
<button v-if="!submitted" type="button" class="primary" :disabled="!selected.length" @click="submit(selected)">确认导入 {{selected.length}} 条</button>
<button v-if="!submitted" type="button" :disabled="!selected.length" @click="background">确认后台导入 {{selected.length}} 条</button>
</fieldset>
</template>
</form></dialog>
</template>
<style scoped>
fieldset{display:grid;gap:12px;min-width:0;border:0;margin:0;padding:0}dialog{width:min(580px,94vw)}section{display:grid;gap:8px;border-top:1px solid var(--line);padding-top:12px;min-width:0;overflow-wrap:anywhere}.choice{display:flex;align-items:center}.choice input{width:auto}.row{flex-wrap:wrap;gap:4px}form{grid-template-columns:minmax(0,1fr)}
</style>
