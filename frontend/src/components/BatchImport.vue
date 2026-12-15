<script setup lang="ts">
import {computed,ref} from 'vue'
import {duplicate,explain,preview,save,type Category,type PreviewStatus} from '../api/catalog'
const props=defineProps<{groups:Category[]}>()
const emit=defineEmits<{updated:[];trash:[]}>()
const labels={ready:'可导入',invalid:'格式错误，请返回修改',duplicate:'同批重复',exists:'已收录',trash:'回收站中',done:'已导入',failed:'失败',skipped:'已跳过'}
interface Row {url:string;status:PreviewStatus|'done'|'failed'|'skipped';key:string;checked:boolean;name:string;description:string;error:string}
const modal=ref<HTMLDialogElement>()
const rows=ref<Row[]>([])
const input=ref('')
const group=ref('')
const owner=ref('')
const contact=ref('')
const busy=ref(false)
const submitted=ref(false)
const error=ref('')
const selected=computed(()=>rows.value.filter(r=>r.checked&&r.status==='ready'))
const failed=computed(()=>rows.value.filter(r=>r.status==='failed'))
const success=computed(()=>rows.value.filter(r=>r.status==='done').length)
function open(){
  rows.value=[];input.value='';owner.value='';contact.value='';error.value='';submitted.value=false
  group.value=props.groups.find(g=>g.builtin)?.id||''
  modal.value?.showModal()
}
async function inspect(){
  const urls=input.value.split(/\r?\n/).map(v=>v.trim()).filter(Boolean)
  if(!urls.length||urls.length>100){error.value='每次请提供 1 至 100 条网址';return}
  busy.value=true;error.value=''
  try{rows.value=(await preview(urls)).map(r=>({...r,checked:r.status==='ready',name:'',description:'',error:'',key:crypto.randomUUID()}))}
  catch(e){error.value=explain(e)}finally{busy.value=false}
}
function toggle(value:boolean){for(const r of rows.value)r.checked=value&&r.status==='ready'}
async function submit(items:Row[]){
  if(busy.value)return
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
</script>
<template>
<button :disabled="!groups.length" @click="open">批量粘贴</button>
<dialog ref="modal" aria-label="批量粘贴" @cancel.prevent="!busy && modal?.close()">
<form @submit.prevent="inspect">
<div class="row"><h2>批量粘贴</h2><button type="button" :disabled="busy" @click="modal?.close()">关闭</button></div>
<template v-if="!rows.length">
<label>每行一个网址，最多 100 条<textarea v-model="input" rows="7" :disabled="busy" placeholder="https://example.com"></textarea></label>
<p v-if="error" role="alert">{{error}}</p><button class="primary" :disabled="busy">预览网址</button>
</template>
<template v-else>
<template v-if="!submitted">
<label>统一分类<select v-model="group"><option v-for="g in groups" :value="g.id" :key="g.id">{{g.name}}</option></select></label>
<label>统一维护人<input v-model.trim="owner" maxlength="100"></label><label>统一联系方式<input v-model.trim="contact" maxlength="200"></label>
<div class="row"><button type="button" @click="toggle(true)">全选</button><button type="button" @click="toggle(false)">取消全选</button><button type="button" @click="rows=[]">返回修改网址</button></div>
</template>
<p v-else role="status">成功 {{success}} · 失败 {{failed.length}} · {{busy?'处理中':'跳过 '+(rows.length-success-failed.length)}}</p>
<section v-for="row in rows" :key="row.key">
<label class="choice"><input v-if="!submitted" type="checkbox" v-model="row.checked" :disabled="row.status!=='ready'">{{row.url}}</label>
<small>{{labels[row.status]}} {{row.error}}</small>
<button v-if="row.status==='trash'" type="button" :disabled="busy" @click="modal?.close();emit('trash')">查看回收站</button>
<template v-if="row.checked&&!submitted"><input v-model.trim="row.name" aria-label="网站名称" placeholder="名称（默认使用主机名）" maxlength="160"><input v-model.trim="row.description" aria-label="描述" placeholder="描述" maxlength="2000"></template>
<button v-if="row.status==='failed'" type="button" :disabled="busy" @click="submit([row])">重试此项</button>
</section>
<button v-if="!submitted" type="button" class="primary" :disabled="!selected.length" @click="submit(selected)">确认导入 {{selected.length}} 条</button>
</template>
</form></dialog>
</template>
<style scoped>
dialog{width:min(580px,94vw)}section{display:grid;gap:8px;border-top:1px solid var(--line);padding-top:12px;min-width:0;overflow-wrap:anywhere}.choice{display:flex;align-items:center}.choice input{width:auto}.row{flex-wrap:wrap;gap:4px}form{grid-template-columns:minmax(0,1fr)}
</style>
