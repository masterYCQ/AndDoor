<script setup lang="ts">
import type { Site } from '../api/catalog'
import { usePreferences } from '../stores/preferences'

const props = defineProps<{
  site: Site
  meta: string
  favorited: boolean
  rank?: number
}>()
const emit = defineEmits<{
  visit: [site: Site]
  favorite: [id: string, add: boolean]
  detail: [site: Site]
  edit: [site: Site]
  inspect: [id: string]
}>()
const personal = usePreferences()
</script>

<template>
  <li class="rank-row">
    <b v-if="props.rank !== undefined" class="rank-number">{{ props.rank }}</b>
    <span class="rank-main">
      <a :href="site.url" :target="personal.settings.target" rel="noopener noreferrer"
        @click="emit('visit', site)" @auxclick.middle="emit('visit', site)">{{ site.name }}</a>
      <small>{{ meta }}</small>
    </span>
    <span class="rank-actions">
      <button type="button" @click="emit('detail', site)">查看详情</button>
      <button type="button" :aria-pressed="favorited" @click="emit('favorite', site.id, !favorited)">{{ favorited ? '取消收藏' : '收藏' }}</button>
      <button type="button" @click="emit('edit', site)">编辑</button>
      <button type="button" @click="emit('inspect', site.id)">查看单站统计</button>
    </span>
  </li>
</template>

<style scoped>
.rank-row { display:flex; flex-wrap:wrap; align-items:center; gap:8px 12px; padding:8px 10px; border:1px solid var(--line); border-radius:10px; background:var(--paper); min-width:0; }
.rank-number { min-width:24px; text-align:center; font-variant-numeric:tabular-nums; color:var(--accent); }
.rank-main { flex:1 1 200px; min-width:0; display:grid; gap:2px; }
.rank-main a { font-weight:600; overflow-wrap:anywhere; }
.rank-main a:hover { text-decoration:underline; }
.rank-actions { display:flex; flex-wrap:wrap; gap:6px; }
.rank-actions button { border:1px solid var(--line); min-height:36px; font-size:13px; padding:0 10px; }
</style>
