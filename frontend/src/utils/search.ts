import { terms } from "./search-text.ts";
import Fuse from "fuse.js";
type Searchable = {
  url: string;
  name: string;
  description: string;
  owner: string;
  contact: string;
  pinyin?: string;
  initials?: string;
};
export type SearchDoc = Searchable & {
  id: string;
  category: string;
  deleted_at: string | null;
};
export type Preferences = {
  favorites: string[];
  recent: Record<string, number>;
  counts: Record<string, number>;
};
// Fuse 的换位距离按两次编辑计。短词只对此特例放宽，避免 GitLab 命中 GitHub。
function adjacentSwap(word: string, value: string) {
  if (word.length !== value.length) return false;
  let i = 0;
  while (i < word.length && word[i] === value[i]) i++;
  return (
    i + 1 < word.length &&
    word[i] === value[i + 1] &&
    word[i + 1] === value[i] &&
    word.slice(i + 2) === value.slice(i + 2)
  );
}

/** 仅在纯文本名称片段中纠错，域名、IP、路径、版本号和字段条件保持字面匹配。 */
function closeName(name: string, value: string) {
  if (!/^[a-z]{4,64}$/.test(value)) return false;
  const errors = value.length >= 8 ? 2 : 1;
  return name.split(/\s+/).some((part) => {
    if (/[:/@.]|\d/.test(part)) return false;
    return part.split(/[^a-z]+/).some((word) => {
      if (word.length < 4 || Math.abs(word.length - value.length) > errors)
        return false;
      return (
        adjacentSwap(word, value) ||
        Fuse.match(value, word, {
          threshold: errors / value.length,
          location: 0,
          distance: 1,
        }).isMatch
      );
    });
  });
}

/** 一次构建字段索引，避免每次输入重新解析 URL。 */
export function indexSite(site: SearchDoc) {
  const url = new URL(site.url);
  return {
    ...site,
    name: site.name.toLowerCase(),
    category: site.category.toLowerCase(),
    owner: site.owner.toLowerCase(),
    contact: site.contact.toLowerCase(),
    description: site.description.toLowerCase(),
    url: site.url.toLowerCase(),
    host: url.host,
    hostname: url.hostname,
    port: url.port || (url.protocol === "https:" ? "443" : "80"),
  };
}
type Indexed = ReturnType<typeof indexSite>;
function score(
  s: Indexed,
  favorite: boolean,
  tokens: ReturnType<typeof terms>,
  fuzzy?: Set<string>,
) {
  let total = 0;
  for (const { field, value: v } of tokens) {
    if (!v) return -1;
    if (field === "fav") {
      if (String(favorite) !== v) return -1;
      continue;
    }
    if (field === "port") {
      if (s.port !== v) return -1;
      continue;
    }
    if (field === "ip") {
      if (!/^[\d.]+$|^\[/.test(s.hostname) || !s.hostname.includes(v))
        return -1;
      continue;
    }
    if (field === "cat" || field === "owner") {
      if (!(field === "cat" ? s.category : s.owner).includes(v)) return -1;
      continue;
    }
    if (s.name === v) continue;
    const plain = !field;
    if (plain && (s.hostname === v || s.host === v)) total += 1;
    else if (s.name.startsWith(v)) total += 2;
    else if (s.name.includes(v)) total += 3;
    else if (s.pinyin?.includes(v)) total += 4;
    else if (s.initials?.includes(v)) total += 5;
    else if (
      plain &&
      [s.url, s.owner, s.category, s.contact].some((x) => x.includes(v))
    )
      total += 6;
    else if (plain && s.description.includes(v)) total += 7;
    else if (closeName(s.name, v)) {
      total += 8;
      fuzzy?.add(s.id);
    } else return -1;
  }
  return total;
}

/** 单条匹配也使用同一套字段与分词规则。 */
export function matches(
  site: Searchable,
  category: string,
  favorite: boolean,
  query: string,
) {
  return (
    score(
      indexSite({ ...site, id: "", category, deleted_at: null }),
      favorite,
      terms(query),
    ) >= 0
  );
}

/** 排序只在同分时应用个人偏好，不回写目录顺序。 */
export function rankIndex(index: Indexed[], query: string, prefs: Preferences) {
  const tokens = terms(query),
    favorites = new Set(prefs.favorites);
  const hits = [];
  const fuzzy = new Set<string>();
  for (const row of index) {
    const favorite = favorites.has(row.id),
      rank = score(row, favorite, tokens, fuzzy);
    if (rank >= 0) hits.push({ id: row.id, rank, favorite: Number(favorite) });
  }
  const ids = hits
    .sort(
      (a, b) =>
        a.rank - b.rank ||
        b.favorite - a.favorite ||
        (prefs.recent[b.id] || 0) - (prefs.recent[a.id] || 0) ||
        (prefs.counts[b.id] || 0) - (prefs.counts[a.id] || 0),
    )
    .map((r) => r.id);
  return { ids, fuzzyIds: ids.filter((id) => fuzzy.has(id)) };
}

/** 主线程降级与 Worker 共用检索实现。 */
export function searchIds(
  docs: SearchDoc[],
  query: string,
  prefs: Preferences,
) {
  return rankIndex(
    docs.filter((s) => !s.deleted_at).map(indexSite),
    query,
    prefs,
  ).ids;
}
