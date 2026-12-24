<script setup lang="ts">
import SiteIcon from './SiteIcon.vue';
import { storeToRefs } from "pinia";
import { useSearchStore } from "../stores/search";
import { usePreferences } from '../stores/preferences';
import { useFeedback } from '../stores/feedback';
import {
  computed,
  nextTick,
  onMounted,
  onBeforeUnmount,
  ref,
  toRef,
  watch,
} from "vue";
import { Copy, Pencil, Search, Star, X } from "lucide-vue-next";
import type { Site, Category } from "../api/catalog";
import type { Preferences } from "../utils/search";
import { useWebsiteSearch } from "../composables/useWebsiteSearch";
import SearchText from "./SearchText.vue";
import { copyText } from "../utils/clipboard";

const props = defineProps<{
  sites: Site[];
  groups: Category[];
  version: number;
  preferences: Preferences;
  regular: string[];
}>();
const emit = defineEmits<{
  close: [];
  edit: [site: Site];
  favorite: [ids: string[], add: boolean];
  visit: [site: Site];
}>();
const panel = ref<HTMLDialogElement>(),
  input = ref<HTMLInputElement>();
const personal = usePreferences();
const feedback = useFeedback();
watch(() => feedback.actual, level => { if (level < 2) stopMotion(); });
const { text, current, panelIds: ids } = storeToRefs(useSearchStore());
const notice = ref("");
const { busy, failed } = useWebsiteSearch(
  toRef(props, "sites"),
  toRef(props, "groups"),
  toRef(props, "version"),
  text,
  toRef(props, "preferences"),
  ids,
);
const directory = computed(
  () => new Map(props.sites.filter((s) => !s.deleted_at).map((s) => [s.id, s])),
);
const categories = computed(
  () => new Map(props.groups.map((g) => [g.id, g.name])),
);
const results = computed(() => {
  const sections = text.value.trim()
    ? [{ title: "匹配网站", keys: ids.value }]
    : [
        { title: "最近访问", keys: Object.keys(props.preferences.recent) },
        { title: "常用网站", keys: props.regular },
      ];
  return sections.flatMap(({ title, keys }) =>
    keys.flatMap((id) => {
      const site = directory.value.get(id);
      return site
        ? [{ title, site, starred: props.preferences.favorites.includes(id) }]
        : [];
    }),
  );
});
const batch = 40;
const limit = ref(batch);
watch(results, () => {
  current.value = 0;
  limit.value = batch;
  notice.value = "";
  panel.value?.querySelector(".hits")?.scrollTo(0, 0);
});
const reduced = window.matchMedia("(prefers-reduced-motion: reduce)");
let motion:
  ReturnType<typeof import("../utils/gsap-search").animateSearch> | undefined;
let closing = false;
function finish() {
  if (!panel.value?.open) return;
  panel.value.close();
  emit("close");
}
function close() {
  if (closing) return;
  closing = true;
  if (motion && !reduced.matches) {
    if (panel.value) panel.value.inert = true;
    motion.exit();
  } else finish();
}
function stopMotion() {
  motion?.dispose();
  motion = undefined;
  if (closing) finish();
}
function edit(site: Site) {
  if (closing) return;
  finish();
  emit("edit", site);
}
async function copy(site: Site) {
  const dialog = panel.value;
  const displayedResults = results.value;
  if (!dialog) return;
  const copied = await copyText(site.url, dialog);
  if (dialog.open && !closing && results.value === displayedResults) {
    notice.value = copied ? "已复制网址" : "复制失败，请选中网址手动复制";
  }
}
function navigate(event: KeyboardEvent) {
  if (event.key === "Escape" && !event.isComposing && !event.defaultPrevented) {
    event.preventDefault();
    close();
    return;
  }
  if (
    event.isComposing ||
    event.defaultPrevented ||
    busy.value ||
    !results.value.length
  )
    return;
  if (!["ArrowUp", "ArrowDown", "Enter"].includes(event.key)) return;
  event.preventDefault();
  if (event.key === "Enter") {
    if (!event.repeat)
      panel.value
        ?.querySelector<HTMLAnchorElement>(`#hit-${current.value}`)
        ?.click();
    return;
  }
  current.value = Math.max(
    0,
    Math.min(
      results.value.length - 1,
      current.value + (event.key === "ArrowDown" ? 1 : -1),
    ),
  );
  if (current.value >= limit.value) limit.value += batch;
  void nextTick(() =>
    panel.value
      ?.querySelector(`#hit-${current.value}`)
      ?.scrollIntoView({ block: "nearest" }),
  );
}
onMounted(async () => {
  const element = panel.value;
  if (!element) return;
  element.showModal();
  input.value?.focus();
  if (reduced.matches || feedback.actual < 2) return;
  reduced.addEventListener("change", stopMotion);
  try {
    const { animateSearch } = await import("../utils/gsap-search");
    if (element.open && panel.value === element && !closing && !reduced.matches && feedback.actual >= 2)
      motion = animateSearch(element, finish);
  } catch {
    // 离线资源不全时维持原生对话框和键盘交互。
    stopMotion();
  }
});
onBeforeUnmount(() => {
  reduced.removeEventListener("change", stopMotion);
  motion?.dispose();
});
</script>
<template>
  <dialog
    ref="panel"
    class="spotlight"
    aria-label="全局搜索"
    @cancel.prevent="close"
    @click.self="close"
  >
    <div class="bar">
      <Search /><input
        type="search"
        ref="input"
        v-model="text"
        autofocus
        aria-label="全局搜索关键词"
        placeholder="名称、拼音、IP 或维护人"
        maxlength="512"
        @keydown="navigate"
      /><button @click="close" aria-label="关闭搜索"><X /></button>
    </div>
    <div class="hits">
      <p v-if="failed" role="alert">检索组件加载失败，请重新输入。</p>
      <p v-else-if="busy" role="status">正在搜索…</p>
      <p v-else-if="!results.length">
        {{ text.trim() ? "没有匹配的网站" : "最近访问和常用网站会显示在这里" }}
      </p>
      <template
        v-for="({ site, title, starred }, i) in results.slice(0, limit)"
        :key="title + site.id"
      >
        <h3 v-if="i === 0 || results[i - 1].title !== title">{{ title }}</h3>
        <div class="hit" :class="{ active: i === current }">
          <a
            :id="`hit-${i}`"
            :href="site.url"
            :target="personal.settings.target"
            rel="noopener noreferrer"
            :aria-current="i === current"
            @click="
              emit('visit', site);
              close();
            "
            @auxclick.middle="emit('visit', site)"
          >
            <SiteIcon class="symbol" :icon="site.icon" :name="site.name"
              :category="groups.some(group => group.id === site.category_id && !group.builtin)" />
            <span class="label"
              ><b
                ><SearchText
                  :text="site.name"
                  field="name"
                  :query="text"
                  :site="site"
              /></b>
              <small
                ><SearchText
                  :text="categories.get(site.category_id) || '未分类'"
                  field="cat"
                  :query="text" /></small
              ><code
                ><SearchText :text="site.url" field="url" :query="text" /></code
            ></span>
          </a>
          <button
            aria-label="收藏"
            :aria-pressed="starred"
            @click="emit('favorite', [site.id], !starred)"
          >
            <Star :fill="starred ? 'currentColor' : 'none'" />
          </button>
          <button aria-label="复制网址" @click="copy(site)"><Copy /></button
          ><button aria-label="编辑网站" @click="edit(site)">
            <Pencil />
          </button></div
      ></template>
      <button v-if="results.length > limit" @click="limit += batch">
        显示更多结果
      </button>
    </div>
    <div class="bar foot">
      <small role="status">{{
        notice || (text.trim() ? `${results.length} 个结果` : "当前浏览器")
      }}</small><small>↑ ↓ 选择 · Enter 打开 · Esc 关闭</small>
    </div>
  </dialog>
</template>
<style scoped>
.spotlight {
  padding: 0;
  width: min(700px, calc(100vw - 32px));
  margin: 10dvh auto auto;
  max-height: 80dvh;
  overflow: hidden;
}
.spotlight[open] {
  display: flex;
  flex-direction: column;
}
.bar,
.hit,
.hit a,
.symbol {
  display: flex;
  align-items: center;
}
.bar {
  padding: 10px 16px;
  gap: 10px;
  border-bottom: 1px solid var(--line);
}
.bar input {
  flex: 1;
  padding: 10px 2px;
}
.hits {
  padding: 8px;
  overflow: auto;
  overscroll-behavior: contain;
}
.hits p,
h3 {
  margin: 14px;
  font-size: 14px;
  color: var(--muted);
}
.hit {
  border-radius: 10px;
  padding: 4px 6px;
  scroll-margin: 8px;
}
.active,
.hit:hover {
  background: var(--paper);
}
.active {
  box-shadow: inset 3px 0 var(--accent);
}
.hit a {
  flex: 1;
  min-width: 0;
  gap: 10px;
  padding: 8px;
  color: inherit;
  text-decoration: none;
}
.label {
  min-width: 0;
  overflow-wrap: anywhere;
}
.symbol {
  justify-content: center;
  flex: none;
  background: var(--ink);
  color: var(--paper);
  height: 34px;
  width: 34px;
  border-radius: 10px;
}
.symbol:not(.custom-background, [data-icon-shape='original']) :deep(img) {
  background: var(--panel);
}
code {
  display: block;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--muted);
}
.foot {
  justify-content: space-between;
  border-top: 1px solid var(--line);
  flex-wrap: wrap;
}
.hit button {
  padding: 0;
  width: 40px;
  min-height: 44px;
}
@media (max-width: 480px) {
  .hit button {
    width: 34px;
  }
  .hit a {
    padding: 6px;
    gap: 6px;
  }
  .symbol {
    width: 26px;
    height: 26px;
  }
  .label small {
    display: block;
  }
}
</style>
