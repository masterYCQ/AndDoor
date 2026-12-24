import test from "node:test";
import assert from "node:assert/strict";
import { matches } from "../src/utils/search.ts";
const item = {
  name: "项目看板",
  url: "https://192.0.2.10:8443/8080",
  owner: "林",
  contact: "team@example.com",
  description: "Git",
};
const find = (query) => matches(item, "研发", true, query);
test("跨字段组合搜索", () => {
  assert.ok(find("git owner:林 cat:研发 fav:true name:看板"));
  assert.ok(find("https://192.0.2.10:8443 team@"));
  assert.ok(!find("git cat:办公"));
});
test("端口只匹配实际端口", () => {
  assert.ok(find("ip:192.0.2.10 port:8443"));
  assert.ok(!find("port:8080"));
  assert.ok(!find("port:844"));
});

test("全拼、首字母和名称容错仍须满足其他条件", () => {
  const site = { ...item, name: "GitLab", description: "", owner: "张三" };
  const cn = {
    ...site,
    name: "代码管理",
    pinyin: "daimaguanli",
    initials: "dmgl",
  };
  for (const word of ["dmgl", "name:daimaguanli"])
    assert.ok(matches(cn, "研发", false, word));
  assert.ok(matches(site, "研发", false, "gitlba owner:张三"));
  assert.ok(!matches(site, "研发", false, "gitlba owner:王"));
  for (const word of [
    "gitlub2",
    "8444",
    "192.0.2.11",
    "port:8444",
    "https://192.0.2.11:8443",
  ])
    assert.ok(!matches(site, "研发", false, word));
});
test("名称优先于域名、前缀和收藏描述，回收站排除", async () => {
  const { searchIds } = await import("../src/utils/search.ts");
  const docs = ["描述", "GitLab 工具", "GitLab", "服务", "GitLab"].map(
    (name, i) => ({
      ...item,
      name,
      id: String(i),
      category: "研发",
      description: "GitLab",
      url: i === 3 ? "http://gitlab/" : item.url,
      deleted_at: i === 4 ? "deleted" : null,
    }),
  );
  assert.deepEqual(
    searchIds(docs, "gitlab", { favorites: ["0"], recent: {}, counts: {} }),
    ["2", "3", "1", "0"],
  );
});

test("长词允许两处误拼，短词、地址与数字限制更严格", () => {
  const findName = (name, query) =>
    matches({ ...item, name }, "工具", false, "name:" + query);
  assert.ok(findName("Kubernetes 平台", "kubernats"));
  assert.ok(findName("GitLab 2", "gitlba"));
  assert.ok(!findName("GitHub", "gitlab"));
  assert.ok(!findName("gitlab.example.com", "gitlba"));
  assert.ok(!findName("GitLab 2", "gitlab3"));
  assert.ok(!findName("API", "apii"));
});

test("仅标记确实用到名称纠错的命中，描述精确匹配时不误标名称", async () => {
  const { rankIndex, indexSite } = await import("../src/utils/search.ts");
  const docs = ["Kubernetes", "Kubernetes"].map((name, i) =>
    indexSite({
      ...item,
      name,
      id: String(i),
      category: "研发",
      deleted_at: null,
      description: i ? "kubernats" : "",
    }),
  );
  const result = rankIndex(docs, "kubernats", {
    favorites: [],
    recent: {},
    counts: {},
  });
  assert.deepEqual(result.ids, ["1", "0"]);
  assert.deepEqual(result.fuzzyIds, ["0"]);
});
