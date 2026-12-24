<script setup lang="ts">
import { computed, reactive, watch } from 'vue'
import type { Category, Site } from '../api/catalog'

const fields = [
  ['url', '网址'], ['name', '网站名称'], ['category_id', '分类'],
  ['description', '描述'], ['owner', '维护人'], ['contact', '联系方式'],
] as const

type Field = typeof fields[number][0]
type Draft = Pick<Site, Field>
const props = defineProps<{
  original: Site
  latest: Site
  draft: Draft
  groups: Category[]
  disabled: boolean
}>()
const emit = defineEmits<{ merge: [latest: Site, draft: Draft] }>()
const choices = reactive<Partial<Record<Field, 'mine' | 'latest'>>>({})

// 继续编辑时仅撤销对应字段的旧决定，避免丢掉刚输入的值。
for (const [key] of fields) {
  watch(() => props.draft[key], () => { delete choices[key] })
}

// 单方修改直接纳入合并预览；同一字段改成不同值时必须由编辑者明确选择。
const differences = computed(() => fields.flatMap(([key, label]) => {
  const mine = props.draft[key]
  const latest = props.latest[key]
  const base = props.original[key]
  if (mine === latest) return []
  const conflict = mine !== base && latest !== base
  const selection = conflict ? choices[key] : mine === base ? 'latest' : 'mine'
  return [{ key, label, mine, latest, conflict, selection }]
}))
const merged = computed(() => {
  const result = { ...props.draft }
  for (const row of differences.value) {
    if (!row.selection) return
    if (row.selection === 'latest') result[row.key] = row.latest
  }
  return result
})

function display(key: Field, value: string) {
  if (key === 'category_id') return props.groups.find(group => group.id === value)?.name ?? '分类已删除'
  return value || '（空）'
}
</script>

<template>
  <section class="conflict" aria-label="版本冲突">
    <strong role="alert">网站已被其他成员修改，草稿已保留。</strong>
    <p>版本 {{ original.version }} → {{ latest.version }}。请核对差异，合并后仍需确认保存。</p>
    <p v-if="!differences.length">可编辑字段与最新内容一致，可更新草稿版本。</p>
    <fieldset v-for="row in differences" :key="row.key" :disabled="disabled">
      <legend>{{ row.label }}</legend>
      <p>我的草稿：{{ display(row.key, row.mine) }}</p>
      <p>最新内容：{{ display(row.key, row.latest) }}</p>
      <div v-if="row.conflict" class="row">
        <button type="button" :aria-pressed="row.selection === 'mine'" @click="choices[row.key] = 'mine'">保留我的</button>
        <button type="button" :aria-pressed="row.selection === 'latest'" @click="choices[row.key] = 'latest'">采用最新</button>
      </div>
      <small v-else>{{ row.selection === 'mine' ? '合并时保留我的修改' : '合并时采用最新内容' }}</small>
    </fieldset>
    <button type="button" :disabled="disabled || !merged" @click="merged && emit('merge', latest, merged)">合并到草稿</button>
  </section>
</template>

<style scoped>
.conflict { min-width: 0; overflow-wrap: anywhere; }
fieldset { min-width: 0; margin: var(--gap) 0; border: 1px solid var(--line); border-radius: var(--radius); }
p { white-space: pre-wrap; }
.row { flex-wrap: wrap; }
button[aria-pressed=true] { background: var(--ink); color: var(--paper); }
</style>
