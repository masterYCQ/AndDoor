<script setup lang="ts">
import { randomId } from "../utils/random-id";
import { computed, ref } from "vue";
import {
  ArrowDown,
  ArrowUp,
  GripVertical,
  Pencil,
  Trash2,
  X,
} from "lucide-vue-next";
import { save, explain, staleEdit, type Category, type Site } from "../api/catalog";

const props = defineProps<{
  groups: Category[];
  sites: Site[];
  version: number;
}>();
const emit = defineEmits<{ refresh: [] }>();
const modal = ref<HTMLDialogElement>();
const list = ref<Category[]>([]);
const counts = ref(new Map<string, number>());
const snapshot = ref(0);
const source = ref(-1);
const target = ref<Category>();
const name = ref("");
const removing = ref(false);
const error = ref("");
const busy = ref(false);
const originalOrder = ref<string[]>([]);
const changed = computed(() =>
  list.value.some((g, i) => g.id !== originalOrder.value[i]),
);
const stale = computed(() => snapshot.value !== props.version);
const latest = computed(() => props.groups.find(g => g.id === target.value?.id));
const currentCount = computed(() => props.sites.filter(s => s.category_id === target.value?.id).length);
const canRebase = computed(() => !target.value || !!latest.value);
let attempt = { payload: "", key: "" };

function capture() {
  snapshot.value = props.version;
  originalOrder.value = props.groups.map(g => g.id);
  source.value = -1;
  list.value = [...props.groups];
  const totals = new Map<string, number>();
  for (const s of props.sites)
    totals.set(s.category_id, (totals.get(s.category_id) || 0) + 1);
  counts.value = totals;
  error.value = "";
}

/** 保留草稿中的相对次序，已删除分类跳过，新分类留在最新共享位置。 */
function rebase(keepOrder: boolean) {
  if (busy.value || !canRebase.value) return;
  const saved = keepOrder && changed.value ? list.value.map(g => g.id) : [];
  const current = latest.value;
  capture();
  if (current) target.value = current;
  if (!saved.length) return;
  const byId = new Map(props.groups.map(g => [g.id, g]));
  const preserved = new Set(saved);
  const remaining = saved.flatMap(id => byId.get(id) ?? []);
  let index = 0;
  list.value = props.groups.map(g => preserved.has(g.id) ? remaining[index++] ?? g : g);
}

function open() {
  capture();
  target.value = undefined;
  modal.value?.showModal();
}
function move(from: number, to: number) {
  if (busy.value || from < 0 || to < 0 || to >= list.value.length) return;
  const [row] = list.value.splice(from, 1);
  list.value.splice(to, 0, row);
  source.value = -1;
}
function choose(group: Category, remove: boolean) {
  target.value = group;
  name.value = group.name;
  removing.value = remove;
  error.value = "";
}
async function submit() {
  if (busy.value || stale.value) return;
  const version = snapshot.value;
  const group = target.value;
  const path = group ? `/categories/${group.id}` : "/categories/order";
  const remove = group && removing.value;
  const body = group
    ? { name: name.value, version }
    : { ids: list.value.map((g) => g.id), version };
  const payload = JSON.stringify([path, remove, body]);
  if (payload !== attempt.payload)
    attempt = { payload, key: randomId() };
  busy.value = true;
  try {
    if (remove)
      await save(
        "delete",
        `${path}?version=${version}`,
        undefined,
        attempt.key,
      );
    else await save("put", path, body, attempt.key);
    modal.value?.close();
    emit("refresh");
  } catch (e) {
    error.value = explain(e);
    if (staleEdit(e)) emit('refresh');
  } finally {
    busy.value = false;
  }
}
function close() {
  if (busy.value) return;
  if (target.value) {
    target.value = undefined;
    error.value = "";
  } else modal.value?.close();
}
</script>
<template>
  <button :disabled="!groups.length" @click="open">分类管理</button>
  <dialog ref="modal" aria-labelledby="manage-title" @cancel.prevent="close">
    <form @submit.prevent="submit">
      <div class="row">
        <h2 id="manage-title">
          {{ target ? (removing ? "删除分类" : "重命名分类") : "分类管理" }}
        </h2>
        <button
          type="button"
          :disabled="busy"
          aria-label="关闭管理"
          @click="close"
        >
          <X />
        </button>
      </div>
      <template v-if="target">
        <p v-if="removing">
          「{{ target.name }}」下有
          {{
            counts.get(target.id) || 0
          }}
          个网站（含回收站）。删除分类后，这些网站将转入「未分类」，原有信息和回收站状态不变。指向该分类的推荐规则将停用，目标改为「未分类」。此操作影响全员。
        </p>
        <label v-else
          >新分类名称<input v-model.trim="name" required maxlength="60"
        /></label>
      </template>
      <template v-else>
        <small>拖动分类或使用箭头调整顺序。保存后所有成员共享。</small>
        <div
          v-for="(g, i) in list"
          :key="g.id"
          class="group"
          :draggable="!busy"
          @dragstart="source = i"
          @dragover.prevent
          @drop.prevent="move(source, i)"
          @dragend="source = -1"
        >
          <GripVertical /><span
            >{{ g.name }} <small>{{ counts.get(g.id) || 0 }}</small></span
          >
          <button
            type="button"
            :disabled="busy || i === 0"
            :aria-label="`上移${g.name}`"
            @click="move(i, i - 1)"
          >
            <ArrowUp />
          </button>
          <button
            type="button"
            :disabled="busy || i === list.length - 1"
            :aria-label="`下移${g.name}`"
            @click="move(i, i + 1)"
          >
            <ArrowDown />
          </button>
          <template v-if="!g.builtin">
            <button
              type="button"
              :disabled="busy || changed"
              :aria-label="`重命名${g.name}`"
              @click="choose(g, false)"
            >
              <Pencil />
            </button>
            <button
              type="button"
              :disabled="busy || changed"
              :aria-label="`删除分类${g.name}`"
              @click="choose(g, true)"
            >
              <Trash2 />
            </button>
          </template>
        </div>
      </template>
      <section v-if="stale && !busy" class="revision" aria-label="分类版本冲突">
        <strong role="alert">共享目录已更新，请核对后再保存。</strong>
        <template v-if="target">
          <p v-if="!latest">原分类「{{ target.name }}」已被删除，无法继续操作。</p>
          <template v-else>
            <p>原名称：{{ target.name }} · 最新名称：{{ latest.name }}</p>
            <p v-if="removing">最新影响范围：{{ currentCount }} 个网站（含回收站）。更新后仍需确认删除。</p>
            <button type="button" @click="rebase(false)">{{ removing ? '更新删除预览' : '保留草稿并更新版本' }}</button>
          </template>
        </template>
        <template v-else>
          <p>最新顺序：{{ groups.map(g => g.name).join(' → ') }}</p>
          <p v-if="changed">保留排序时跳过已删除分类，新分类维持最新位置。</p>
          <button v-if="changed" type="button" @click="rebase(true)">保留我的排序</button>
          <button type="button" @click="rebase(false)">采用最新顺序</button>
        </template>
      </section>
      <p v-else-if="error" role="alert">{{ error }}</p>
      <div class="row">
        <button type="button" :disabled="busy" @click="close">取消</button>
        <button
          :class="['primary', { danger: target && removing }]"
          :disabled="busy || stale || (target ? !removing && !name : !changed)"
        >
          {{ target ? (removing ? "确认删除分类" : "保存名称") : "保存排序" }}
        </button>
      </div>
    </form>
  </dialog>
</template>
<style scoped>
dialog {
  width: min(540px, 94vw);
}
.revision {
  overflow-wrap: anywhere;
  border-top: 1px solid var(--line);
  padding-block: var(--gap);
}
.group {
  display: flex;
  align-items: center;
  cursor: grab;
  border-bottom: 1px solid var(--line);
}
.group span {
  flex: 1;
  overflow-wrap: anywhere;
}
.group button {
  padding: 0 10px;
}
.group button:disabled {
  cursor: default;
  opacity: 0.3;
}
.danger {
  background: #ad3019;
  color: white;
}
form {
  grid-template-columns: minmax(0, 1fr);
}
p {
  overflow-wrap: anywhere;
}
</style>
