import { ref, shallowRef } from "vue";
import {
  loadCatalog,
  loadCatalogState,
  type Page,
  type CatalogState,
} from "../api/catalog";
import {
  readSnapshot,
  storeSnapshot,
  clearSnapshot,
  sameState,
  type Snapshot,
} from "../utils/catalog-cache";

/** 核验分页期间是否发生写入，包括独立计数和软删除。 */
function consistent(page: Page, state: CatalogState) {
  return (
    page.version === state.version &&
    page.items.length === state.total &&
    new Set(page.items.map((s) => s.id)).size === state.total &&
    page.items.filter((s) => s.deleted_at).length === state.deleted &&
    page.items.reduce((n, s) => n + s.visit_count, 0) === state.visits
  );
}

/** 管理可重建快照，个人数据始终由其原持有方管理。 */
export function useCatalogCache() {
  const stored = shallowRef<Snapshot>();
  const unavailable = ref(false);
  const offline = ref(false);
  let applied: CatalogState | undefined;

  /** SSE 和轮询只核对已展示的摘要，不因本地清缓存而重复下载。 */
  async function changed(signal: AbortSignal) {
    const remote = await loadCatalogState(signal);
    return offline.value || !applied || !sameState(applied, remote);
  }
  const cacheMessage = ref("");
  let writes = Promise.resolve();
  let generation = 0;
  function queue(action: () => Promise<void>) {
    writes = writes.then(action).catch(() => {
      unavailable.value = true;
    });
    return writes;
  }
  async function clear() {
    generation++;
    await queue(async () => {
      await clearSnapshot();
      stored.value = undefined;
      unavailable.value = false;
    });
    cacheMessage.value = unavailable.value
      ? "无法清除目录缓存"
      : "已清除目录缓存，当前页面保留已加载内容。";
  }
  async function load(signal: AbortSignal, force = false) {
    const ticket = generation;
    const snapshot = readSnapshot().then(
      (value) => ({ value, failed: false }),
      () => ({ value: undefined, failed: true }),
    );
    const [local, remote] = await Promise.all([
      snapshot,
      loadCatalogState(signal).then(
        (state) => ({ state }),
        (error: unknown) => ({ error }),
      ),
    ]);
    signal.throwIfAborted();
    const cached = ticket === generation ? local.value : undefined;
    if (ticket === generation) {
      stored.value = cached;
      unavailable.value = local.failed;
    }
    if ("error" in remote) {
      if (force || !cached) throw remote.error;
      offline.value = true;
      return cached.page;
    }
    let state = remote.state;
    for (let attempt = 0; attempt < 2; attempt++) {
      const hit =
        !force && !attempt && cached && sameState(cached.state, state);
      let page: Page;
      if (hit && cached) {
        page = cached.page;
        if (state.deleted) {
          const trash = await loadCatalog(signal, true);
          if (
            trash.version === state.version &&
            trash.items.every((s) => s.deleted_at)
          ) {
            page = {
              ...page,
              total: state.total,
              items: [...page.items, ...trash.items],
            };
          }
        }
      } else page = await loadCatalog(signal);
      signal.throwIfAborted();
      if (!consistent(page, state)) {
        if (!attempt) state = await loadCatalogState(signal);
        continue;
      }
      offline.value = false;
      if (!hit && ticket === generation) {
        await queue(async () => {
          if (signal.aborted || ticket !== generation) return;
          stored.value = await storeSnapshot(state, page);
          unavailable.value = false;
        });
      }
      signal.throwIfAborted();
      applied = state;
      return page;
    }
    throw Error("同步期间目录发生变化，请重新加载");
  }
  return { load, changed, stored, offline, unavailable, cacheMessage, clear };
}
