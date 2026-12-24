import {
  computed,
  provide,
  shallowRef,
  type InjectionKey,
  onScopeDispose,
  ref,
  watch,
  type Ref,
} from "vue";
import { searchCandidates, type Category, type Site } from "../api/catalog";
import { useSearchStore } from "../stores/search";
import type { Preferences, SearchDoc } from "../utils/search";

export const fuzzyMatches: InjectionKey<Ref<Set<string>>> =
  Symbol("fuzzyMatches");
const INPUT_DELAY_MS = 75;
const WORKER_TIMEOUT_MS = 3000;

/** 按版本复用后台索引，清空、重载和变更偏好都会使在途结果失效。 */
export function useWebsiteSearch(
  sites: Ref<Site[]>,
  groups: Ref<Category[]>,
  version: Ref<number>,
  query: Ref<string>,
  preferences: Ref<Preferences>,
  ids: Ref<string[]>,
) {
  const store = useSearchStore();
  const busy = ref(false),
    failed = ref(false);
  const fuzzy = shallowRef(new Set<string>());
  provide(fuzzyMatches, fuzzy);
  const hasQuery = computed(() => !!query.value.trim());
  const docs = computed<SearchDoc[]>(() => {
    if (!hasQuery.value) return [];
    const labels = new Map(groups.value.map((g) => [g.id, g.name]));
    return sites.value
      .filter((s) => !s.deleted_at)
      .map(
        ({
          id,
          name,
          url,
          category_id,
          owner,
          contact,
          description,
          pinyin,
          initials,
        }) => ({
          id,
          name,
          url,
          owner,
          contact,
          description,
          pinyin,
          initials,
          category: labels.get(category_id) ?? "未分类",
          deleted_at: null,
        }),
      );
  });
  let worker: Worker | undefined,
    indexed = -1,
    seq = 0,
    fallback = false;
  // 服务重启或手动重建后，即使版本号相同也要替换旧索引。
  watch(sites, () => { indexed = -1; });
  watch(
    [query, version, preferences, docs],
    ([text, revision, prefs, items], _, cleanup) => {
      const ticket = ++seq;
      failed.value = false;
      ids.value = [];
      busy.value = !!text.trim();
      if (!busy.value) return;
      let timeout: number | undefined;
      const finish = (result: { ids: string[]; fuzzyIds: string[] }) => {
        if (ticket !== seq || version.value !== revision) return;
        window.clearTimeout(timeout);
        ids.value = result.ids;
        fuzzy.value = new Set(result.fuzzyIds);
        busy.value = false;
      };
      const controller = new AbortController();
      let pending = false;
      async function local() {
        if (ticket !== seq || pending || controller.signal.aborted) return;
        pending = true;
        worker?.terminate();
        worker = undefined;
        indexed = -1;
        fallback = !store.preferServer;
        window.clearTimeout(timeout);
        try {
          const [{ rankIndex, indexSite }, candidates] = await Promise.all([
            import("../utils/search"),
            searchCandidates(text, revision, controller.signal),
          ]);
          if (ticket !== seq || controller.signal.aborted) return;
          const rows = candidates ? items.filter(s => candidates.has(s.id)) : items;
          finish(rankIndex(rows.map(indexSite), text, prefs));
        } catch {
          if (ticket === seq) {
            busy.value = false;
            failed.value = true;
          }
        }
      }
      const timer = window.setTimeout(() => {
        if (fallback || store.preferServer) return local();
        try {
          worker ??= new Worker(
            new URL("../utils/search-worker.ts", import.meta.url),
            { type: "module" },
          );
          worker.onerror = (event) => {
            event.preventDefault();
            local();
          };
          worker.onmessageerror = local;
          worker.onmessage = ({ data }) => {
            if (data.seq === ticket && data.version === revision) finish(data);
          };
          if (indexed !== revision) {
            worker.postMessage({ version: revision, docs: items });
            indexed = revision;
          }
          worker.postMessage({
            seq: ticket,
            version: revision,
            query: text,
            prefs,
          });
          timeout = window.setTimeout(local, WORKER_TIMEOUT_MS);
        } catch {
          local();
        }
      }, INPUT_DELAY_MS);
      cleanup(() => {
        controller.abort();
        window.clearTimeout(timer);
        window.clearTimeout(timeout);
      });
    },
    { immediate: true },
  );
  onScopeDispose(() => {
    seq++;
    worker?.terminate();
  });
  return { busy, failed };
}
