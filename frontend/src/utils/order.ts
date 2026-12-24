import type { Site } from "../api/catalog";

export const modes = [
  "默认排序",
  "手动排序",
  "名称",
  "添加时间",
  "更新时间",
  "访问次数",
  "最近访问",
] as const;
export type Mode = (typeof modes)[number];
const names = new Intl.Collator("zh-Hans-CN-u-co-pinyin");
const newest = (a: Site, b: Site) => b.id.localeCompare(a.id);
const byPosition = (a: Site, b: Site) =>
  a.position - b.position || newest(a, b);
/** UUIDv7 的前 48 位记录创建毫秒数；编辑、移动或恢复均不改变添加时间。 */
export function addedAt(id: string) {
  if (!/^[0-9a-f]{8}-[0-9a-f]{4}-7/i.test(id)) return undefined;
  return new Date(Number.parseInt(id.replaceAll("-", "").slice(0, 12), 16));
}

const updated = (site: Site) =>
  Date.parse(site.updated_at) || addedAt(site.id)?.getTime() || 0;

/** 置顶优先，其他排序只改变展示，不覆盖共享位置。 */
export function ordered(
  sites: Site[],
  mode: Mode,
  recent: Record<string, number>,
) {
  function compare(a: Site, b: Site) {
    switch (mode) {
      case "名称":
        return names.compare(a.name, b.name);
      case "添加时间":
        return newest(a, b);
      case "更新时间":
        return updated(b) - updated(a);
      case "访问次数":
        return b.visit_count - a.visit_count;
      case "最近访问":
        return (recent[b.id] || 0) - (recent[a.id] || 0) || byPosition(a, b);
      default:
        return byPosition(a, b);
    }
  }
  return [...sites].sort(
    (a, b) => b.pinned - a.pinned || compare(a, b) || newest(a, b),
  );
}

/** 按原始顺序回填同组槽位，避免取消置顶后无关卡片移位。 */
export function moveIds(sites: Site[], from: string, to: string) {
  const source = sites.find((s) => s.id === from);
  if (
    !source ||
    from === to ||
    sites.some((s) => s.deleted_at || s.category_id !== source.category_id)
  )
    return;
  const sorted = [...sites].sort(byPosition);
  const ids = sorted.filter((s) => s.pinned === source.pinned).map((s) => s.id);
  const target = ids.indexOf(to);
  if (target < 0) return;
  ids.splice(ids.indexOf(from), 1);
  ids.splice(target, 0, from);
  let index = 0;
  return sorted.map((s) => (s.pinned === source.pinned ? ids[index++] : s.id));
}

const VISIT_WINDOW_MS = 30000;
/** 同一窗口内重复打开只更新最近访问时间。 */
export function shouldCount(last: number | undefined, now: number, windowMs = VISIT_WINDOW_MS) {
  return last === undefined || now - last >= windowMs || now < last;
}

/** URL 解析器已规范化主机，IPv6 复制时去掉方括号。 */
export function ipAddress(url: string) {
  const host = new URL(url).hostname;
  if (host.startsWith("[")) return host.slice(1, -1);
  return /^\d+(\.\d+){3}$/.test(host) ? host : "";
}

/** 仅重排可见收藏，回收站中的收藏保留原槽位。 */
export function moveFavorite(
  saved: string[],
  visible: string[],
  from: string,
  to: string,
) {
  const slots = new Set(visible);
  const ids = saved.filter((id) => slots.has(id));
  const start = ids.indexOf(from),
    end = ids.indexOf(to);
  if (start < 0 || end < 0 || start === end || ids.length !== slots.size)
    return;
  ids.splice(start, 1);
  ids.splice(end, 0, from);
  let index = 0;
  return saved.map((id) => (slots.has(id) ? ids[index++] : id));
}
