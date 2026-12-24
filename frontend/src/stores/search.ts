import { defineStore } from "pinia";
import { ref, shallowRef } from "vue";

/** 目录筛选与全局面板互相隔离，搜索词和结果仅保留在内存。 */
export const useSearchStore = defineStore("search", () => {
  const preferServer = ref(false);
  const query = ref("");
  const owner = ref("");
  const selected = ref("");
  const matched = shallowRef<string[]>([]);
  const spotlight = ref(false);
  const text = ref("");
  const current = ref(0);
  const panelIds = shallowRef<string[]>([]);

  function clearFilters() {
    query.value = owner.value = selected.value = "";
    matched.value = [];
  }
  function closePanel() {
    spotlight.value = false;
    text.value = "";
    current.value = 0;
    panelIds.value = [];
  }
  return {
    preferServer,
    query,
    owner,
    selected,
    matched,
    spotlight,
    text,
    current,
    panelIds,
    clearFilters,
    closePanel,
  };
});
