import { randomId } from "../utils/random-id";
import { ref, computed, onScopeDispose, type Ref } from "vue";
import { explain, save, type Site } from "../api/catalog";

/** 顺序提交，逐项保存结果；重试时仅在版本变化后分配新幂等键。 */
export function useSiteRefresh(
  rows: Ref<Site[]>,
  busy: Ref<boolean>,
  reload: () => Promise<void>,
) {
  let disposed = false;
  onScopeDispose(() => {
    disposed = true;
  });
  type Result = { site: Site; key: string; status: string; failed: boolean };
  const results = ref<Result[]>([]);
  const failures = computed(() => results.value.filter((r) => r.failed));
  function start(sites: Site[]) {
    results.value = sites.map((site) => ({
      site,
      key: randomId(),
      status: "等待刷新",
      failed: false,
    }));
    void run(results.value);
  }
  async function run(queue: Result[]) {
    if (busy.value) return;
    busy.value = true;
    try {
      for (const row of queue) {
        if (disposed) return;
        row.status = "刷新中…";
        row.failed = false;
        try {
          await save(
            "post",
            `/websites/${row.site.id}/refresh`,
            { version: row.site.version },
            row.key,
          );
          row.status = "刷新成功";
        } catch (e) {
          row.failed = true;
          row.status = explain(e);
        }
      }
      if (!disposed) await reload();
    } finally {
      busy.value = false;
    }
  }
  function retry() {
    const visible = new Map(rows.value.map((s) => [s.id, s]));
    const retryable = [];
    for (const row of failures.value) {
      const latest = visible.get(row.site.id);
      if (!latest) {
        row.status = "已不在当前列表";
        continue;
      }
      if (latest.version !== row.site.version) {
        row.site = latest;
        row.key = randomId();
      }
      retryable.push(row);
    }
    void run(retryable);
  }
  return { start, retry, results, failures };
}
