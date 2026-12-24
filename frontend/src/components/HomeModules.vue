<script setup lang="ts">
import { computed } from 'vue'
import type { Site } from '../api/catalog'
import { labels, useHome } from '../stores/home'
import { usePreferences } from '../stores/preferences'

const props = defineProps<{
  overview?: { today: number; total: number }
  team: boolean
  sites: Site[]
  categories: number
  favorites: string[]
  recent: string[]
  frequent: string[]
}>()
const emit = defineEmits<{ visit: [site: Site]; select: [tab: number] }>()
const home = useHome()
const personal = usePreferences()
const tabs = { favorites: 1, recent: 3, frequent: 4 }
const PREVIEW_LIMIT = 5
const active = computed(() => new Map(props.sites.filter(site => !site.deleted_at).map(site => [site.id, site])))
const visits = computed(() => Array.from(active.value.values()).reduce((sum, site) => sum + site.visit_count, 0))
function preview(ids: string[]) {
  const rows: Site[] = []
  for (const id of ids) {
    const site = active.value.get(id)
    if (site) rows.push(site)
    if (rows.length === PREVIEW_LIMIT) break
  }
  return rows
}
const lists = computed(() => ({ favorites: preview(props.favorites), recent: preview(props.recent), frequent: preview(props.frequent) }))
</script>

<template>
  <slot v-if="team" />
  <template v-for="id in team ? [] : home.visible" :key="id">
    <slot v-if="id==='popular'" />
    <section v-else-if="id==='overview'" class="summary" :aria-label="labels[id]">
      <b>{{ labels[id] }}</b><span>{{ active.size }} 个在册网站</span><span>{{ categories }} 个分类</span>
      <span>在册网站累计访问 {{ visits.toLocaleString() }} 次</span>
      <template v-if="overview"><span>今日访问 {{ overview.today.toLocaleString() }} 次</span><span>历史累计 {{ overview.total.toLocaleString() }} 次</span></template>
      <button @click="emit('select', 7)">查看统计</button>
    </section>
    <section v-else-if="lists[id].length" class="summary" :aria-label="labels[id]">
      <b>{{ labels[id] }}</b>
      <a v-for="site in lists[id]" :key="site.id" :href="site.url" :target="personal.settings.target"
        :title="site.name" rel="noopener noreferrer" @click="emit('visit', site)" @auxclick.middle="emit('visit',site)">{{ site.name }}</a>
      <button :aria-label="`查看全部${labels[id]}`" @click="emit('select',tabs[id])">查看全部</button>
    </section>
  </template>
</template>

<style scoped>
.summary { display:flex; gap:var(--gap); align-items:center; flex-wrap:wrap; padding-block:10px; border-bottom:1px solid var(--line); margin-bottom:var(--gap); }
.summary a { max-width:min(100%, 24ch); overflow:hidden; white-space:nowrap; text-overflow:ellipsis; }
.summary button { margin-left:auto; }
.summary span { color:var(--muted); }
</style>
