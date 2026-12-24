const RECENT_LIMIT = 20;
const FREQUENT_LIMIT = 10;
const WINDOW_MS = 30 * 86400000;

/** 兼容旧版不限条数的时间映射。 */
export function recentList(raw: Record<string, number>) {
  return Object.fromEntries(
    Object.entries(raw)
      .sort((a, b) => b[1] - a[1])
      .slice(0, RECENT_LIMIT),
  );
}

/** 仅保留滚动窗口内的有效计数，按最近时间倒序。 */
export function activeVisits(
  raw: unknown,
  now: number,
): Record<string, number[]> {
  const result: Record<string, number[]> = Object.create(null);
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return result;
  for (const [id, values] of Object.entries(raw)) {
    if (!Array.isArray(values)) continue;
    const times = values.filter(
      (v): v is number =>
        typeof v === "number" && v > now - WINDOW_MS && v <= now,
    );
    if (times.length) result[id] = times.sort((a, b) => b - a);
  }
  return result;
}

/** 先排除已删除网站，再截取个人前十名。 */
export function frequentList(
  raw: Record<string, number[]>,
  now: number,
  available?: Set<string>,
) {
  return Object.entries(activeVisits(raw, now))
    .filter(([id]) => !available || available.has(id))
    .sort(([, a], [, b]) => b.length - a.length || b[0] - a[0])
    .slice(0, FREQUENT_LIMIT)
    .map(([id]) => id);
}
