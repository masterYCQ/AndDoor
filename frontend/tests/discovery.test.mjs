import test from "node:test";
import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import { existsSync } from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

// discovery.ts 引用无扩展名的相对模块；测试加载钩子仅在判断需要时补 .ts。
registerHooks({
  resolve(specifier, context, nextResolve) {
    if ((specifier.startsWith("./") || specifier.startsWith("../")) && !path.extname(specifier) && context.parentURL) {
      const base = path.dirname(fileURLToPath(context.parentURL));
      const candidate = path.resolve(base, specifier + ".ts");
      if (existsSync(candidate)) {
        return { url: pathToFileURL(candidate).href, shortCircuit: true };
      }
    }
    return nextResolve(specifier, context);
  },
});
const { parseList, recommend } = await import(
  new URL("../src/utils/discovery.ts", import.meta.url).href
);

const groups = [
  { id: "u", name: "未分类", builtin: 1 },
  { id: "d", name: "研发", builtin: 0 },
  { id: "v", name: "运维监控", builtin: 0 },
];
const sites = [
  {
    id: "s1",
    url: "https://grafana.example.com/",
    name: "旧监控",
    category_id: "d",
    deleted_at: null,
  },
];

test("TSV 解析去空白、支持默认空字段并拒绝多余列或超限", () => {
  assert.deepEqual(parseList(" https://a.example.com \t 甲 \t 描述 \n\nhttps://b.example.com\t乙"), [
    { url: "https://a.example.com", name: "甲", description: "描述" },
    { url: "https://b.example.com", name: "乙", description: "" },
  ]);
  assert.throws(() => parseList(""), /1 至 100 条/);
  assert.throws(() => parseList("https://a.example.com\t甲\t描述\t额外列"), /第 1 条格式或长度不正确/);
  assert.throws(() => parseList("https://a.example.com\t" + "x".repeat(161)), /第 1 条格式或长度不正确/);
  assert.throws(
    () => parseList(Array.from({ length: 101 }, (_, i) => `https://${i}.example.com`).join("\n")),
    /1 至 100 条/,
  );
});

test("离线识别只依赖清单文字和当前目录：内置产品优先、同主机分类、关键词与未分类回退", () => {
  assert.deepEqual(
    recommend("https://gitlab.example.com", "GitLab 自建", "代码托管平台", groups, []),
    { type: "开发协作", category_id: "d", reason: "内置产品识别 · 开发协作" },
  );
  const withDev = [
    { id: "u", name: "未分类", builtin: 1 },
    { id: "dev", name: "开发协作", builtin: 0 },
  ];
  assert.deepEqual(
    recommend("https://gitlab.example.com", "代码平台", "", withDev, []),
    { type: "开发协作", category_id: "dev", reason: "内置产品识别 · 开发协作" },
  );
  assert.deepEqual(
    recommend("https://grafana.example.com", "Grafana", "监控", groups, sites),
    { type: "监控运维", category_id: "v", reason: "内置产品识别 · 监控运维" },
  );
  assert.deepEqual(
    recommend("https://internal.example.com", "研发工具", "", groups, sites),
    { type: "其他网站", category_id: "d", reason: "名称或描述包含「研发」" },
  );
  assert.deepEqual(
    recommend("https://unknown.example.com", "未知网站", "", groups, sites),
    { type: "其他网站", category_id: "u", reason: "依据不足，建议未分类" },
  );
});
