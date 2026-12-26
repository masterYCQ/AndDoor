<script setup lang="ts">
import { randomId } from "../utils/random-id";
import { canGenerateCover } from '../utils/cover';
import CoverEditor from "./CoverEditor.vue";
import SiteCover from "./SiteCover.vue";
import SiteIcon from "./SiteIcon.vue";
import SiteStatistics from "./SiteStatistics.vue";
import SiteQr from './SiteQr.vue';
import IconUpload from "./IconUpload.vue";
import SearchText from "./SearchText.vue";
import { computed, ref, shallowReactive, shallowRef, watch } from "vue";
import {
  ArrowDown,
  ArrowUp,
  ArrowUpRight,
  GripVertical,
  Info,
  Pencil,
  Pin,
  RotateCcw,
  Star,
  Trash2,
  X,
} from "lucide-vue-next";
import { save, explain, type Site, type Category } from "../api/catalog";
import {
  addedAt,
  moveFavorite,
  modes,
  ordered,
  moveIds,
  ipAddress,
  type Mode,
} from "../utils/order";
import { useMasonry } from '../composables/useMasonry';
import { useSiteRefresh } from "../composables/useSiteRefresh";
import { usePreferences } from '../stores/preferences';
import { useTasks } from '../stores/tasks';
import { copyText } from '../utils/clipboard';
import { useImageCache } from '../stores/image-cache';

const jobs = useTasks();
const personal = usePreferences();
const masonry = computed(() => personal.settings.layout === 'masonry');
const grid = useMasonry(masonry);
const showCovers = computed(() => personal.settings.covers && (masonry.value || personal.settings.layout === 'cards' || personal.settings.layout === 'dial'));
const props = defineProps<{
  sites: Site[];
  groups: Category[];
  version: number;
  category: string;
  filtered: boolean;
  governance?: boolean;
  unverified: boolean;
  query: string;
  tab: number;
  ranks?: Map<string, { rank: number; visits: number; lastVisit: string }>;
  recent: Record<string, number>;
  favorites: string[];
  reload: () => Promise<void>;
}>();
const emit = defineEmits<{
  visit: [site: Site];
  removeRecent: [id: string];
  reorderFavorites: [ids: string[]];
  favorite: [ids: string[], add: boolean];
  edit: [action: "编辑网站" | "删除网站" | "恢复网站", site: Site];
}>();
// 只保留当前目录使用的图标色相，列表替换后释放不再使用的内嵌图片键。
const hues = shallowReactive(new Map<string, number | undefined>());
const imageCache = useImageCache();
watch(() => imageCache.version, () => {
  for (const icon of hues.keys()) {
    if (icon.startsWith('/api/v1/files/')) hues.delete(icon);
  }
});
function cardTint(icon: Site['icon']) {
  const hue = personal.settings.iconTint && icon ? hues.get(icon) : undefined;
  return hue === undefined ? undefined : { '--site-icon-tone': `hsl(${hue} 70% 50%)` };
}
watch(() => props.sites, (sites) => {
  const icons = new Set(sites.map(site => site.icon));
  for (const key of hues.keys()) if (!icons.has(key)) hues.delete(key);
});
const LIMIT = 500;
const mode = ref<Mode>("默认排序");
const managing = ref(!!props.governance);
const chosen = ref<string[]>([]);
const busy = ref(false);
const notice = ref("");
const modal = ref<HTMLDialogElement>();
const panel = ref<"查看详情" | "批量修改" | "批量删除" | "刷新结果">(
  "查看详情",
);
const statisticsOpen = ref(false);
const detail = ref<Site>();
async function resourceSaved(label: string) {
  modal.value?.close();
  detail.value = undefined;
  try {
    await props.reload();
    notice.value = `${label}已更新`;
  } catch (error) {
    notice.value = explain(error);
  }
}
const problem = ref("");
const destination = ref("");
const owner = ref("");
const contact = ref("");
const clearOwner = ref(false);
const clearContact = ref(false);
const source = ref("");
const snapshot = ref<Site[]>([]);
let attempt = { payload: "", key: "" };
const canMove = computed(
  () =>
    ((props.tab === 0 && !!props.category) ||
      (props.tab === 1 && !props.category)) &&
    !props.filtered &&
    !managing.value,
);
const addedFormat = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai', dateStyle: 'medium', timeStyle: 'short',
});
function addedLabel(id: string) {
  const date = addedAt(id);
  return date ? addedFormat.format(date) : '时间未知';
}
const manual = computed(() => canMove.value && mode.value === "手动排序");
const rows = computed(() => {
  if (props.query) return props.sites;
  if (props.tab === 6) return ordered(props.sites, '添加时间', props.recent);
  if (props.tab >= 2) return props.sites;
  if (
    props.tab === 1 &&
    (mode.value === "默认排序" || mode.value === "手动排序")
  ) {
    const byId = new Map(props.sites.map((site) => [site.id, site]));
    return props.favorites.flatMap((id) => byId.get(id) ?? []);
  }
  return ordered(props.sites, mode.value, props.recent);
});
// 仅在浏览时收起其他卡片。管理、手动排序、搜索和回收站使用完整目录。
const SiteDial = shallowRef<typeof import('./SiteDial.vue')['default']>()
const dialError = ref(false)
const tuned = ref('')
const dialRequested = computed(() => personal.settings.layout === 'dial' && !managing.value &&
  !manual.value && !props.query && props.tab !== 2 && rows.value.length > 0)
async function loadDial() {
  dialError.value = false
  try { SiteDial.value = (await import('./SiteDial.vue')).default }
  catch { dialError.value = true }
}
watch(dialRequested, active => { if (active && !SiteDial.value) void loadDial() }, { immediate:true })
const dialActive = computed(() => dialRequested.value && !!SiteDial.value)
const dialIndex = computed(() => Math.max(0, rows.value.findIndex(site => site.id === tuned.value)))
const displayed = computed(() => dialActive.value ? rows.value.slice(dialIndex.value, dialIndex.value + 1) : rows.value)
function tune(index:number) {
  const site = rows.value[index]
  if (site) tuned.value = site.id
}
const picked = computed(() => {
  const ids = new Set(chosen.value);
  return rows.value.filter((s) => ids.has(s.id));
});
const blocked = computed(
  () => busy.value || !picked.value.length || picked.value.length > LIMIT,
);
const dirty = computed(
  () =>
    destination.value ||
    owner.value ||
    contact.value ||
    clearOwner.value ||
    clearContact.value,
);
const { start, retry, results, failures } = useSiteRefresh(
  rows,
  busy,
  props.reload,
);
watch(() => props.governance, active => {
  managing.value = !!active;
  chosen.value = [];
});
watch(canMove, (ok) => {
  if (!ok && mode.value === "手动排序") mode.value = "默认排序";
});
watch(rows, () => {
  chosen.value = picked.value.map((s) => s.id);
  source.value = "";
});
watch(
  () => props.tab,
  () => {
    mode.value = "默认排序";
    managing.value = false;
    chosen.value = [];
    notice.value = "";
  },
);
function select(invert = false) {
  const selected = new Set(chosen.value);
  chosen.value = rows.value
    .filter((s) => !invert || !selected.has(s.id))
    .map((s) => s.id);
}
function open(title: typeof panel.value, site?: Site) {
  panel.value = title;
  statisticsOpen.value = false;
  detail.value = site;
  snapshot.value = [...picked.value];
  destination.value = owner.value = contact.value = problem.value = "";
  clearOwner.value = clearContact.value = false;
  if (!modal.value?.open) modal.value?.showModal();
}
/** 供外部切换视图后直接打开某网站详情；只读展示，不修改目录或选择。 */
function openDetail(site: Site) {
  const latest = props.sites.find(row => row.id === site.id) ?? site;
  open("查看详情", latest);
}
defineExpose({ openDetail });
function generateCovers() {
  const targets = picked.value.filter(canGenerateCover);
  const skipped = picked.value.length - targets.length;
  if (!targets.length) {
    notice.value = '没有可重新生成的未锁定封面';
    return;
  }
  if (window.confirm(`将为全员重新生成 ${targets.length} 张封面，跳过 ${skipped} 个受保护条目。确认提交后台任务？`)) {
    void jobs.send(targets, 'cover');
  }
}
/** 空白区域复用标题链接，让浏览器处理打开方式并只记录一次访问。 */
function visitCard(event: MouseEvent) {
  if (managing.value || busy.value || source.value || event.defaultPrevented || event.button !== 0) return;
  if (!(event.target instanceof Element) || !(event.currentTarget instanceof HTMLElement)) return;
  if (event.target.closest('a,button,input,label,select,textarea,[data-sort-handle]')) return;
  if (window.getSelection()?.isCollapsed === false) return;
  const link = event.currentTarget.querySelector<HTMLAnchorElement>('h2 a[href]');
  if (!link) return;
  if (event.ctrlKey || event.metaKey || event.shiftKey) {
    link.dispatchEvent(new MouseEvent('click', {
      bubbles: true, cancelable: true, view: window,
      ctrlKey: event.ctrlKey, metaKey: event.metaKey, shiftKey: event.shiftKey,
    }));
  } else link.click();
}

async function copy(text: string) {
  const dialog = modal.value;
  const site = detail.value;
  if (!dialog || !site) return;
  const copied = await copyText(text, dialog);
  if (dialog.open && panel.value === "查看详情" && detail.value === site) {
    problem.value = copied ? "已复制" : "复制失败，请手动选择文本复制";
  }
}
async function write(path: string, data: unknown) {
  if (busy.value) return;
  busy.value = true;
  notice.value = problem.value = "";
  try {
    const payload = JSON.stringify([path, data]);
    if (attempt.payload !== payload)
      attempt = { payload, key: randomId() };
    await save(
      path.endsWith("/order") ? "put" : "post",
      path,
      data,
      attempt.key,
    );
    attempt.payload = "";
    if (
      modal.value?.open &&
      (panel.value === "批量修改" || panel.value === "批量删除")
    ) {
      modal.value.close();
      chosen.value = [];
    }
    await props.reload();
    notice.value = "共享目录已更新";
  } catch (e) {
    if (modal.value?.open) problem.value = explain(e);
    else notice.value = explain(e);
  } finally {
    busy.value = false;
  }
}
function batch(
  sites: Site[],
  changes: Partial<Pick<Site, "category_id" | "owner" | "contact">> & {
    pinned?: boolean;
  },
  remove = false,
) {
  const items = sites.map(({ id, version }) => ({ id, version }));
  return write("/websites/batch", {
    items,
    action: remove ? "delete" : "update",
    ...changes,
  });
}
function submit() {
  const ids = new Set(picked.value.map((s) => s.id));
  if (blocked.value || snapshot.value.some((s) => !ids.has(s.id))) {
    problem.value = "选择范围已改变，请重新选择";
    return;
  }
  void batch(
    snapshot.value,
    {
      category_id: destination.value || undefined,
      owner: clearOwner.value ? "" : owner.value || undefined,
      contact: clearContact.value ? "" : contact.value || undefined,
    },
    panel.value === "批量删除",
  );
}
function move(from: string, target?: Site) {
  if (!manual.value || !target || busy.value) return;
  if (props.tab === 1) {
    const order = moveFavorite(
      props.favorites,
      rows.value.map((s) => s.id),
      from,
      target.id,
    );
    source.value = "";
    if (order) emit("reorderFavorites", order);
    return;
  }
  const ids = moveIds(rows.value, from, target.id);
  source.value = "";
  if (ids)
    void write("/websites/order", {
      category_id: props.category,
      version: props.version,
      ids,
    });
}
function refreshSites(sites: Site[]) {
  open("刷新结果");
  start(sites);
}
</script>
<template>
  <div v-if="tab < 2" class="tools">
    <select v-if="!query" v-model="mode" aria-label="网站排序">
      <option
        v-for="m in modes"
        :key="m"
        :disabled="m === '手动排序' && !canMove"
      >
        {{ m }}
      </option>
    </select>
    <small v-if="manual">{{
      tab === 1
        ? "拖动或用箭头调整收藏，仅保存在此浏览器"
        : "拖动或用箭头调整同组网站，全员可见"
    }}</small><small v-else-if="!canMove && !managing && tab === 0"
      >选择单个分类并清空搜索后可手动排序</small
    >
    <button
      class="toggle"
      :aria-pressed="managing"
      :disabled="busy"
      @click="
        managing = !managing;
        chosen = [];
      "
    >
      {{ managing ? "退出批量管理" : "批量管理" }}
    </button>
  </div>
  <div v-if="managing" class="tools batch">
    <b>已选 {{ picked.length }}</b
    ><button @click="select()">全选</button
    ><button @click="select(true)">反选</button
    ><button @click="chosen = []">取消选择</button>
    <button :disabled="blocked" class="primary" @click="open('批量修改')">
      批量修改
    </button>
    <button :disabled="blocked" @click="refreshSites(picked)">批量刷新</button>
    <button :disabled="blocked || jobs.submitting" @click="generateCovers">批量生成封面</button>
    <button :disabled="blocked || jobs.submitting" @click="jobs.send(picked)">后台刷新</button>
    <button :disabled="blocked" @click="emit('favorite', chosen, true)">
      批量收藏</button
    ><button :disabled="blocked" @click="emit('favorite', chosen, false)">
      取消批量收藏
    </button>
    <button :disabled="blocked" @click="open('批量删除')">批量删除</button
    ><small>{{
      picked.length > LIMIT
        ? "一次最多选择 500 项"
        : "收藏仅保存在当前浏览器，其他修改全员可见"
    }}</small>
  </div>
  <p v-if="notice" role="status">{{ notice }}</p>
  <SiteDial v-if="dialActive && SiteDial" :rows="rows" :index="dialIndex" :covers="showCovers" @select="tune" />
  <p v-else-if="dialRequested && dialError" role="alert">旋钮加载失败，已显示普通卡片。<button @click="loadDial">重试加载旋钮</button></p>
  <section ref="grid" class="grid" :class="{ tuned: dialActive }" :data-layout="personal.settings.layout" :data-size="personal.settings.size">
    <article
      v-for="(s, i) in displayed"
      :key="s.id"
      :class="{ picked: chosen.includes(s.id), navigable: !s.deleted_at && !managing && !busy }"
      :style="cardTint(s.icon)"
      @click="visitCard"
      :draggable="manual && !busy"
      @dragstart="source = s.id"
      @dragend="source = ''"
      @dragover.prevent
      @drop.prevent="move(source, s)"
    >
      <SiteCover
        v-if="showCovers"
        :site="s" :icon-hue="hues.get(s.icon ?? '')"
      />
      <div class="row">
        <input
          v-if="managing"
          type="checkbox"
          :aria-label="'选择' + s.name"
          v-model="chosen"
          :value="s.id"
        />
        <SiteIcon :icon="s.icon" :name="s.name"
          :category="groups.some(group => group.id === s.category_id && !group.builtin)"
          :sample="!!s.icon && !hues.has(s.icon) && (personal.settings.iconTint || (showCovers && !s.cover && !s.cover_image))"
          @hue="value => s.icon && hues.set(s.icon, value)" />
        <small
          ><SearchText
            :text="groups.find((g) => g.id === s.category_id)?.name || '未分类'"
            field="cat"
            :query="query"
        /></small>
        <template v-if="!s.deleted_at"
          ><button
            :disabled="busy"
            :aria-label="s.pinned ? '取消置顶' : '置顶'"
            :title="s.pinned ? '取消置顶' : '置顶'"
            :aria-pressed="!!s.pinned"
            @click="batch([s], { pinned: !s.pinned })"
          >
            <Pin :fill="s.pinned ? 'currentColor' : 'none'" />
          </button>
          <button
            aria-label="收藏"
            :aria-pressed="favorites.includes(s.id)"
            @click="emit('favorite', [s.id], !favorites.includes(s.id))"
          >
            <Star
              :fill="favorites.includes(s.id) ? 'currentColor' : 'none'"
            /></button
        ></template>
      </div>
      <h2>
        <span v-if="s.deleted_at">{{ s.name }}</span><a
          v-else
          :href="s.url"
          :draggable="!manual"
          :target="personal.settings.target"
          rel="noopener noreferrer"
          @click="emit('visit', s)"
          @auxclick.middle="emit('visit', s)"
          ><SearchText :text="s.name" field="name" :site="s" :query="query" />
          <ArrowUpRight
        /></a>
      </h2>
      <small v-if="tab === 6">添加于 {{ addedLabel(s.id) }} · 北京时间</small>
      <small v-if="ranks?.has(s.id)">
        第 {{ ranks.get(s.id)?.rank }} 名 · {{ ranks.get(s.id)?.visits }} 次 ·
        最后访问 {{ ranks.get(s.id)?.lastVisit }}
      </small>
      <small v-if="personal.settings.visits">团队累计访问 {{ s.visit_count }} 次</small>
      <code v-if="personal.settings.address"><SearchText :text="s.url" field="url" :query="query" /></code>
      <button v-if="tab === 3" @click="emit('removeRecent', s.id)">
        移除访问记录
      </button>
      <p v-if="personal.settings.description">
        <SearchText :text="s.description" field="description" :query="query" />
      </p>
      <div v-if="manual" class="row" data-sort-handle>
        <GripVertical /><small>{{
          tab === 1
            ? "个人收藏顺序"
            : (s.pinned ? "置顶" : "普通") + " · 共享顺序"
        }}</small
        ><button
          aria-label="上移"
          :disabled="
            busy || i === 0 || (tab === 0 && rows[i - 1]?.pinned !== s.pinned)
          "
          @click="move(s.id, rows[i - 1])"
        >
          <ArrowUp /></button
        ><button
          aria-label="下移"
          :disabled="
            busy ||
            i === rows.length - 1 ||
            (tab === 0 && rows[i + 1]?.pinned !== s.pinned)
          "
          @click="move(s.id, rows[i + 1])"
        >
          <ArrowDown />
        </button>
      </div>
      <footer>
        <span v-if="personal.settings.owner"
          ><SearchText :text="s.owner" field="owner" :query="query" />
          <SearchText :text="s.contact" field="contact" :query="query"
        /></span>
        <button v-if="s.deleted_at" @click="emit('edit', '恢复网站', s)">
          <RotateCcw />恢复
        </button>
        <template v-else
          ><button
            :disabled="busy"
            aria-label="查看详情"
            title="查看详情"
            @click="open('查看详情', s)"
          >
            <Info /></button
          ><button aria-label="编辑" @click="emit('edit', '编辑网站', s)">
            <Pencil /></button
          ><button aria-label="删除" @click="emit('edit', '删除网站', s)">
            <Trash2 /></button
        ></template>
      </footer>
    </article>
  </section>
  <dialog
    ref="modal"
    aria-labelledby="site-panel"
    @close="statisticsOpen=false;detail=undefined"
    @cancel.prevent="!busy && modal?.close()"
  >
    <div class="row">
      <h2 id="site-panel">{{ panel }}</h2>
      <button aria-label="关闭" :disabled="busy" @click="modal?.close()">
        <X />
      </button>
    </div>
    <template v-if="detail">
      <h3>{{ detail.name }}</h3>
      <div v-if="!detail.deleted_at" class="tools" role="group" aria-label="详情内容">
        <button :aria-pressed="!statisticsOpen" @click="statisticsOpen=false">网站信息</button>
        <button :aria-pressed="statisticsOpen" @click="statisticsOpen=true">访问统计</button>
      </div>
      <SiteStatistics v-if="statisticsOpen" :id="detail.id" />
      <div v-show="!statisticsOpen">
      <code>{{ detail.url }}</code>
      <SiteQr v-if="!detail.deleted_at" :url="detail.url" :name="detail.name" />
      <p>{{ detail.description }}</p>
      <p>{{ detail.owner }} {{ detail.contact }}</p>
      <small>团队访问 {{ detail.visit_count }} 次</small>
      <fieldset v-if="!detail.deleted_at" class="resource-editors" :disabled="busy || unverified">
        <legend>共享图片</legend>
        <p v-if="unverified" role="alert">目录尚未联网核对，已保留取景，暂不能保存。</p>
        <IconUpload :key="detail.id" :site="detail" @saving="busy = $event" @saved="resourceSaved('网站图标')" />
        <CoverEditor :key="`cover-${detail.id}`" :site="detail" :icon-hue="hues.get(detail.icon ?? '')" @saving="busy = $event" @saved="resourceSaved('网站封面')" />
      </fieldset>
      <div class="tools">
        <button @click="copy(detail.url)">复制网址</button
        ><button
          v-if="ipAddress(detail.url)"
          @click="copy(ipAddress(detail.url))"
        >
          复制 IP</button
        ><button v-if="detail.contact" @click="copy(detail.contact)">
          复制联系方式</button
        ><button
          class="primary"
          :disabled="busy || unverified"
          @click="refreshSites([detail])"
        >
          刷新网站信息
        </button>
      </div>
      </div>
    </template>
    <template v-else-if="panel === '刷新结果'"
      ><p role="status">
        成功 {{ results.filter((r) => r.status === "刷新成功").length }} · 失败
        {{ failures.length }}
      </p>
      <p v-for="r in results" :key="r.site.id">
        {{ r.site.name }} · {{ r.status }}
      </p>
      <button v-if="failures.length" :disabled="busy" @click="retry">
        重试失败项
      </button></template
    >
    <form v-else @submit.prevent="submit">
      <template v-if="panel === '批量修改'"
        ><p>修改 {{ snapshot.length }} 个网站，留空保留原值。</p>
        <label
          >移动分类<select v-model="destination" aria-label="移动分类">
            <option value="">保持不变</option>
            <option v-for="g in groups" :key="g.id" :value="g.id">
              {{ g.name }}
            </option>
          </select></label
        >
        <label
          >批量维护人<input
            v-model.trim="owner"
            :disabled="clearOwner"
            maxlength="100" /></label
        ><label class="clear"
          ><input v-model="clearOwner" type="checkbox" />清空维护人</label
        >
        <label
          >批量联系方式<input
            v-model.trim="contact"
            :disabled="clearContact"
            maxlength="200" /></label
        ><label class="clear"
          ><input v-model="clearContact" type="checkbox" />清空联系方式</label
        >
        <button class="primary" :disabled="busy || !dirty">
          保存修改
        </button></template
      >
      <template v-else
        ><p>
          确认将
          {{ snapshot.length }}
          个网站移入共享回收站？所有成员的目录都会移除这些网站。
        </p>
        <p>{{ snapshot.map((s) => s.name).join("、") }}</p>
        <button class="primary" :disabled="busy">
          确认移入回收站
        </button></template
      >
    </form>
    <p v-if="problem" role="status">{{ problem }}</p>
  </dialog>
</template>
<style scoped>
.tools,
.clear {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.tools {
  margin: 12px 0 20px;
}
.tools select,
.toggle,
.batch {
  border: 1px solid var(--line);
  background: var(--panel);
  border-radius: var(--radius);
  padding: 8px 12px;
}
.toggle {
  margin-left: auto;
}
.batch {
  padding: 14px;
}
.batch b {
  font-size: 14px;
  margin-right: 8px;
}
article {
  background-image: linear-gradient(145deg,
    color-mix(in srgb, var(--panel) 87%, var(--site-icon-tone)), var(--panel) 72%);
}
@media (forced-colors: active) {
  article { background-image: none; }
}
article .row {
  gap: 4px;
}
article small {
  margin-left: 6px;
  min-width: 0;
}
article[draggable="true"] {
  cursor: grab;
}
.picked {
  border-color: var(--accent);
  box-shadow: inset 0 0 0 1px var(--accent);
}
input[type="checkbox"] {
  width: 20px;
  height: 20px;
  accent-color: var(--accent);
  flex: none;
}
dialog {
  overflow-wrap: anywhere;
}
p {
  margin: 10px 0;
}
button:disabled {
  cursor: not-allowed;
}
@media (max-width: 500px) {
  .tools small {
    order: 3;
    width: 100%;
  }
  article {
    padding: 16px;
  }
  article button {
    padding: 0 8px;
  }
}
</style>
