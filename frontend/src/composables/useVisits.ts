import { onScopeDispose, ref, type Ref } from "vue";
import { explain, recordVisit, type Site } from "../api/catalog";
import { recentList, activeVisits } from "../utils/history";
import { shouldCount } from "../utils/order";
import { useShared } from '../stores/shared';

/** 每次点击保留最近访问时间，团队计数单独去重，不阻塞打开网站。 */
export function useVisits(notice: Ref<string>, reload: () => Promise<void>) {
  const recentKey = "anydoor.recent.v1";
  const countedKey = "anydoor.counted.v1";
  function timestamps(key: string): Record<string, number> {
    try {
      const raw: unknown = JSON.parse(localStorage.getItem(key) || "{}");
      if (
        raw &&
        typeof raw === "object" &&
        Object.values(raw).every(
          (v) => typeof v === "number" && Number.isFinite(v),
        )
      )
        return Object.fromEntries(Object.entries(raw));
    } catch {
      notice.value = "无法读取本地访问记录";
    }
    return {};
  }
  const frequencyKey = "anydoor.frequency.v1";
  const recent = ref(recentList(timestamps(recentKey)));
  const frequent = ref<Record<string, number[]>>({});
  const counted = timestamps(countedKey);
  let memoryOnly = false;
  function sync() {
    if (memoryOnly) return;
    try {
      const raw: unknown = JSON.parse(
        localStorage.getItem(frequencyKey) || "{}",
      );
      frequent.value = activeVisits(raw, Date.now());
    } catch {
      notice.value = "无法读取常用网站记录";
    }
    recent.value = recentList(timestamps(recentKey));
  }
  sync();
  function changed(event: StorageEvent) {
    if (!event.key || event.key === frequencyKey || event.key === recentKey)
      sync();
  }
  window.addEventListener("storage", changed);
  onScopeDispose(() => window.removeEventListener("storage", changed));
  function persist(key: string, value: object) {
    try {
      localStorage.setItem(key, JSON.stringify(value));
    } catch {
      memoryOnly = true;
      notice.value = "访问记录仅在当前页面生效";
    }
  }
  function removeRecent(id?: string) {
    sync();
    if (id) delete recent.value[id];
    else recent.value = {};
    persist(recentKey, recent.value);
  }
  const shared = useShared();
  async function visit(site: Site) {
    sync();
    const now = Date.now();
    delete recent.value[site.id];
    recent.value = recentList({ [site.id]: now, ...recent.value });
    persist(recentKey, recent.value);
    const latest = Math.max(
      counted[site.id] || 0,
      timestamps(countedKey)[site.id] || 0,
    );
    const send = shouldCount(latest || undefined, now, shared.current ? shared.current.visit_interval * 1000 : undefined);
    if (!send) return;
    counted[site.id] = now;
    frequent.value = activeVisits(frequent.value, now);
    (frequent.value[site.id] ??= []).unshift(now);
    persist(frequencyKey, frequent.value);
    persist(countedKey, { ...timestamps(countedKey), [site.id]: now });
    try {
      await recordVisit(site.id);
      await reload();
    } catch (e) {
      notice.value = `访问未计入团队统计：${explain(e)}`;
    }
  }
  function historyIds() {
    return [
      ...Object.keys(recent.value),
      ...Object.keys(frequent.value),
      ...Object.keys(counted),
    ];
  }
  function forgetExpired(ids: Set<string>) {
    sync();
    const latest = memoryOnly ? counted : timestamps(countedKey);
    for (const id of ids) {
      delete recent.value[id];
      delete frequent.value[id];
      delete counted[id];
      delete latest[id];
    }
    persist(recentKey, recent.value);
    persist(frequencyKey, frequent.value);
    persist(countedKey, latest);
  }
  return { recent, frequent, visit, removeRecent, historyIds, forgetExpired };
}
