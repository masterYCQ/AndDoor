import test from "node:test";
import assert from "node:assert/strict";
import { recentList, frequentList } from "../src/utils/history.ts";

test("21 个网站淘汰最早一条，重复打开第 2 个网站只保留首位", () => {
  const raw = Object.fromEntries(
    Array.from({ length: 21 }, (_, i) => ["site" + i, i + 1]),
  );
  const result = recentList({ ...raw, site1: 22 });
  assert.equal(Object.keys(result).length, 20);
  assert.equal(Object.keys(result)[0], "site1");
  assert.equal(result.site0, undefined);
});
test("30 天窗口排除过期记录，次数优先，同次取最近，最多十条", () => {
  const now = 4e9;
  const visits = Object.fromEntries(
    Array.from({ length: 12 }, (_, i) => ["site" + i, [now - 100 + i]]),
  );
  visits.old = [now - 30 * 86400000, now - 31 * 86400000];
  visits.first = [now - 500, now - 400];
  const ranked = frequentList(visits, now);
  assert.equal(ranked.length, 10);
  assert.deepEqual(ranked.slice(0, 2), ["first", "site11"]);
  assert.deepEqual(frequentList({ old: visits.old }, now), []);
});
