import { computed, ref, watch, type Ref } from "vue";
import {
  loadPopular,
  type Period,
  type PopularItem,
  type Site,
} from "../api/catalog";

const displayTime = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai",
  dateStyle: "medium",
  timeStyle: "short",
});

/** 首页和独立榜单共享周期。目录重新加载时补查不改变目录版本的访问计数。 */
export function usePopular(sites: Ref<Site[]>, enabled: Ref<boolean>) {
  const period = ref<Period>("7d");
  const results = ref<PopularItem[]>([]);
  const pending = ref(false);
  const failure = ref(false);
  const retry = ref(0);
  watch(
    [sites, enabled, period, retry],
    async (_, __, cleanup) => {
      results.value = [];
      pending.value = enabled.value;
      failure.value = false;
      if (!enabled.value) return;
      const controller = new AbortController();
      cleanup(() => controller.abort());
      try {
        const rows = await loadPopular(period.value, controller.signal);
        if (!controller.signal.aborted) results.value = rows;
      } catch {
        if (!controller.signal.aborted) failure.value = true;
      } finally {
        if (!controller.signal.aborted) pending.value = false;
      }
    },
    { immediate: true },
  );
  const popular = computed(() => {
    const directory = new Map(
      sites.value.filter((s) => !s.deleted_at).map((s) => [s.id, s]),
    );
    return results.value.flatMap((item, index) => {
      const site = directory.get(item.id);
      return site
        ? [
            {
              site,
              rank: index + 1,
              visits: item.visits,
              lastVisit: displayTime.format(Date.parse(item.last_visit)),
            },
          ]
        : [];
    });
  });
  return { period, popular, pending, failure, retry };
}
