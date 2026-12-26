<script setup lang="ts">
import { computed, ref, shallowRef, watch } from 'vue'
import { inactiveSites } from '../api/site-statistics'
import { explain } from '../api/catalog'
import { useShared } from '../stores/shared'
import type { Category, Site } from '../api/catalog'

const props = defineProps<{ sites: Site[]; groups: Category[] }>()
const emit = defineEmits<{ manage: [name: string, ids: string[]] }>()

const shared = useShared()
const inactivity = shallowRef<Awaited<ReturnType<typeof inactiveSites>>>()
const issue = ref('')
const retry = ref(0)
watch([()=>props.sites,()=>shared.current?.inactive_days,retry],async (_,__,cleanup)=>{
  const request = new AbortController()
  cleanup(()=>request.abort())
  issue.value = ''
  inactivity.value = undefined
  try {
    const result = await inactiveSites(request.signal)
    if (!request.signal.aborted) inactivity.value = result
  } catch (e) { if (!request.signal.aborted) issue.value = explain(e) }
},{immediate:true})

// 只读分析，不把同名误判为网址重复，也不因缺少图标而自动刷新。
const checks = computed(() => {
  const active = props.sites.filter(site => !site.deleted_at)
  const builtin = props.groups.find(group => group.builtin)?.id
  const counts = new Map<string, number>()
  for (const site of active) {
    const key = site.name.trim().toLowerCase()
    counts.set(key, (counts.get(key) ?? 0) + 1)
  }
  const conditions: Record<string, (site: Site) => boolean> = {
    从未访问: site => !site.visit_count,
    未分类: site => site.category_id === builtin,
    缺少维护人: site => !site.owner.trim(),
    缺少联系方式: site => !site.contact.trim(),
    缺少描述: site => !site.description.trim(),
    使用默认图标: site => !site.icon,
    使用默认封面: site => !site.cover && !site.cover_image,
    名称重复: site => (counts.get(site.name.trim().toLowerCase()) ?? 0) > 1,
  }
  return Object.entries(conditions).map(([name, matches]) => ({
    name, ids: active.filter(matches).map(site => site.id),
  }))
})
</script>

<template>
  <section aria-label="目录治理">
    <h2>目录治理</h2>
    <p>点击清单进入批量管理。仅展示当前范围，不自动选中、合并或修改网站。</p>
    <p>默认封面指随网站名称和分类自动生成、尚未单独保存配置的封面。个人隐藏封面不会影响统计。</p>
    <p v-if="issue" role="alert">{{ issue }} <button @click="retry++">重试未访问清单</button></p>
    <p v-else-if="inactivity">距最后一次团队访问已满 {{ inactivity.days }} 天的网站列为长期未访问。从未访问的网站从收录时起算。</p>
    <div class="checks">
      <button v-if="inactivity" :disabled="!inactivity.ids.length" @click="emit('manage','长期未访问',inactivity.ids)">长期未访问 · {{ inactivity.ids.length }}</button>
      <button v-for="check in checks" :key="check.name" :disabled="!check.ids.length"
        @click="emit('manage', check.name, check.ids)">{{ check.name }} · {{ check.ids.length }}</button>
    </div>
  </section>
</template>

<style scoped>
.checks { display:flex; flex-wrap:wrap; gap:10px; margin-block:var(--gap); }
.checks button { background:var(--panel); border:1px solid var(--line); }
</style>
