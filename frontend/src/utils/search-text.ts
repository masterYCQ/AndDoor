import type { Site } from "../api/catalog";
const prefix = /^(name|ip|port|cat|owner|fav):/i;

/** 仅解析已知前缀，保留完整网址、IPv6 和 IP 加端口。 */
export function terms(query: string) {
  return query
    .trim()
    .toLowerCase()
    .split(/\s+/)
    .filter(Boolean)
    .map((token) => {
      const field = prefix.exec(token)?.[1] ?? "";
      return { field, value: field ? token.slice(field.length + 1) : token };
    });
}

/** 生成纯文本片段，禁止把目录字段拼接成 HTML。 */
export function highlights(
  text: string,
  query: string,
  field: string,
  site?: Site,
) {
  const lower = text.toLowerCase();
  const ranges: Array<[number, number]> = [];
  for (const { value, field: key } of terms(query)) {
    if (
      !value ||
      (key &&
        key !== field &&
        !(field === "url" && ["port", "ip"].includes(key)))
    )
      continue;
    let i = lower.indexOf(value);
    if (
      i < 0 &&
      site &&
      field === "name" &&
      (site.pinyin?.includes(value) || site.initials?.includes(value))
    )
      return [{ text, hit: true }];
    while (i >= 0) {
      ranges.push([i, i + value.length]);
      i = lower.indexOf(value, i + value.length);
    }
  }
  const parts = [];
  let cursor = 0;
  for (const [start, end] of ranges.sort((a, b) => a[0] - b[0])) {
    if (end <= cursor) continue;
    if (start > cursor)
      parts.push({ text: text.slice(cursor, start), hit: false });
    parts.push({ text: text.slice(Math.max(start, cursor), end), hit: true });
    cursor = end;
  }
  if (cursor < text.length)
    parts.push({ text: text.slice(cursor), hit: false });
  return parts;
}
