<script setup lang="ts">
import { randomId } from "../utils/random-id";
import { computed, ref, shallowRef, watch } from 'vue'
import { explain } from '../api/catalog'
import { actions, previewRestore, submitRestore, type Mode, type Resource } from '../api/restore'

const emit = defineEmits<{submitted:[id:string]}>()
const overwrite = ref(false)
const confirm = ref(false)
const submitting = ref(false)
const problem = ref('')
let key = ''
async function submit() {
  if (!report.value || !confirm.value || submitting.value || (mode.value === 'full' && !overwrite.value) || kind.value !== 'sites') return
  submitting.value = true
  try {
    key ||= randomId()
    emit('submitted',await submitRestore(props.id, report.value, key, mode.value, overwrite.value))
  } catch (e) { problem.value = explain(e) }
  finally { submitting.value = false }
}
const props = defineProps<{ id:string }>()
const resources = {sites:'网站',categories:'分类',icons:'图标与封面'}
const kind = ref<Resource>('sites')
const mode = ref<Mode>('incremental')
const page = ref(1)
const retry = ref(0)
const error = ref('')
const report = shallowRef<Awaited<ReturnType<typeof previewRestore>>>()
const pages = computed(() => report.value ? Math.ceil(Object.values(report.value.totals).reduce((a,b)=>a+b,0)/report.value.size) : 0)
watch([mode,kind], () => { page.value = 1 })
watch([mode,kind,page,retry,()=>props.id], async (_,__,cleanup) => {
  const controller = new AbortController()
  cleanup(()=>controller.abort())
  overwrite.value = confirm.value = false
  key = problem.value = ''
  report.value = undefined
  error.value = ''
  try {
    const next = await previewRestore(props.id,mode.value,page.value,controller.signal,kind.value)
    if (!controller.signal.aborted) report.value = next
  } catch (e) { if (!controller.signal.aborted) error.value = explain(e) }
},{immediate:true})
</script>
<template>
  <section aria-label="恢复网站差异预览">
    <h3>{{ resources[kind] }}差异预览</h3>
    <label>比较内容<select v-model="kind" :disabled="submitting"><option v-for="(label,key) in resources" :key="key" :value="key">{{ label }}</option></select></label>
    <p v-if="kind==='icons'">按内容摘要展示已引用的图标与封面。移除表示解除目录引用，不删除文件。</p>
    <p v-if="kind!=='sites' && mode==='incremental'">仅补入新增网站所需的分类和图片，复用同名分类及相同内容的图片。</p>
    <label>比较方式<select v-model="mode" :disabled="submitting"><option value="incremental">增量补充</option><option value="full">全量覆盖</option></select></label>
    <p>预览包含回收站，每页重新核对当前目录。只有明确确认后才会提交恢复。</p>
    <p v-if="mode==='full'">全量恢复会覆盖团队共享数据，当前目录独有的网站将被移除。</p>
    <p v-if="error" role="alert">{{ error }} <button @click="retry++">重试校验</button></p>
    <template v-else-if="report">
      <p>备份时间 {{ new Date(report.created_at).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai'}) }}（北京时间）</p>
      <details>
        <summary>恢复空间预估 · 图片最多写入 {{ report.icon_bytes.toLocaleString() }} 字节</summary>
        <p v-if="report.protection_bytes !== null">保护性备份估计峰值 {{ report.protection_bytes.toLocaleString() }} 字节，含当前目录快照、ZIP 和关联文件，未扣除压缩收益。备份卷可用空间 {{ report.backup_free === null ? '未知' : `${report.backup_free.toLocaleString()} 字节` }}。</p>
        <p>备份内全部逻辑数据为 {{ report.logical_bytes.toLocaleString() }} 字节。图片按当前恢复方式统计，复用已有内容可减少实际写入。</p>
        <p>文件存储卷可用空间 {{ report.available_bytes === null ? '未知' : `${report.available_bytes.toLocaleString()} 字节` }}。请另行预留数据库索引和事务日志空间。若备份和图片位于同一卷，需合并考虑两者的占用。</p>
      </details>
      <p v-if="report.protection_bytes !== null && report.backup_free !== null && report.protection_bytes > report.backup_free" role="alert">保护性备份预计峰值超过备份卷可用空间，请核对容量。保护性备份失败将停止恢复。</p>
      <p v-if="report.available_bytes !== null && report.icon_bytes > report.available_bytes" role="alert">若图片均需新写入，文件卷空间不足，请先核对可用容量。</p>
      <p>当前 {{ report.current }} 个{{ resources[kind] }} · 备份 {{ report.saved }} 个{{ resources[kind] }}</p>
      <ul><li v-for="(label,key) in actions" :key="key">{{ label }} {{ report.totals[key] }}</li></ul>
      <section v-if="kind==='sites' && mode==='incremental' && report.totals.add">
        <p>先创建保护性备份，再补入 {{ report.totals.add }} 个网站。新站访问从零开始，已有网站与回收站保持原样。开始后不能取消。</p>
        <label><input type="checkbox" v-model="confirm" :disabled="submitting">已核对增量清单及对全员的影响</label>
        <button :disabled="!confirm || submitting" @click="submit">确认备份并增量恢复</button>
        <p v-if="problem" role="alert">{{ problem }} <button @click="retry++">重新预览</button></p>
      </section>
      <section v-if="kind==='sites' && mode==='full'">
        <p>将覆盖所有成员的目录、回收站、访问统计和共享设置。保留本机备份记录和浏览器个人数据。</p>
        <label><input type="checkbox" v-model="confirm" :disabled="submitting" @change="overwrite=false">我已核对新增 {{ report.totals.add }}、修改 {{ report.totals.change }}、移除 {{ report.totals.remove }} 个网站</label>
        <button v-if="!overwrite" :disabled="!confirm" @click="overwrite=true">准备全量恢复</button>
        <template v-else>
          <p role="alert">再次确认覆盖全员数据。系统将先创建保护性备份，恢复开始后不可取消。</p>
          <button :disabled="submitting" @click="overwrite=confirm=false">取消全量恢复</button>
          <button :disabled="submitting || !confirm" @click="submit">确认备份并覆盖全员数据</button>
        </template>
        <p v-if="problem" role="alert">{{ problem }} <button @click="retry++">重新预览</button></p>
      </section>
      <ol><li v-for="item in report.items" :key="item.key">
        <strong>{{ actions[item.action] }}</strong> {{ item.current || '—' }} → {{ item.saved || '—' }}
      </li></ol>
      <div v-if="pages>1" class="row"><button :disabled="page<=1" @click="page--">上页差异</button>{{ page }} / {{ pages }}<button :disabled="page>=pages" @click="page++">下页差异</button></div>
    </template>
    <p v-else role="status">正在核对备份文件与当前目录…</p>
  </section>
</template>
<style scoped>
ul { display:flex; flex-wrap:wrap; gap:12px; padding:0; list-style:none }
li { overflow-wrap:anywhere; margin-block:4px }
</style>
