import test from "node:test";
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { registerHooks } from "node:module";
import { fileURLToPath } from "node:url";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith(".") && !specifier.endsWith(".ts") && context.parentURL) {
      const candidate = new URL(`${specifier}.ts`, context.parentURL);
      if (existsSync(fileURLToPath(candidate))) return { url: candidate.href, shortCircuit: true };
    }
    return nextResolve(specifier, context);
  },
});
const { automaticCover, parseCover, templates, paletteFor, paletteLabels, canGenerateCover } = await import("../src/utils/cover.ts");
const { dominantHue } = await import("../src/utils/icon-hue.ts");
const { classifier, validRules, RULE_LIMIT, CONDITION_LIMIT } = await import("../src/utils/classification.ts");

test("十二种模板完整且默认自动封面只用首批四模板", () => {
  assert.deepEqual(Object.keys(templates), [
    "arch", "landscape", "geometry", "poster", "swiss", "liquid", "metal", "glass", "cube", "grain", "abstract", "grid",
  ]);
  for (const name of ["测试", "Alpha", "空 格", ""]) {
    const cover = automaticCover(name, "cat-1");
    assert.ok(["arch", "landscape", "geometry", "poster"].includes(cover.template));
    assert.equal(cover.revision, 1);
    assert.equal(cover.locked, false);
    assert.ok(cover.seed >= 0 && cover.seed <= 0xffffffff);
    assert.ok(cover.hue >= 0 && cover.hue <= 359);
    assert.ok(cover.initial.length >= 1);
  }
  assert.equal(automaticCover("", "cat").initial, "门");
});

test("自动封面同输入稳定、不同分类或名称不同、显式种子可用扩充模板", () => {
  assert.deepEqual(automaticCover("站点", "分类"), automaticCover("站点", "分类"));
  assert.notDeepEqual(automaticCover("站点", "分类A"), automaticCover("站点", "分类B"));
  assert.notDeepEqual(automaticCover("站点A", "分类"), automaticCover("站点B", "分类"));
  const seeded = new Set();
  for (let seed = 1; seed < 4000; seed++) seeded.add(automaticCover("站点", "分类", seed).template);
  assert.ok(seeded.size >= 12, `显式种子应覆盖十二模板，实际 ${seeded.size}`);
  assert.equal(automaticCover("😀测试", "分类").initial, "😀");
});

test("parseCover 仅接受白名单字段与范围，坏输入与旧缓存返回 undefined", () => {
  const valid = { revision: 1, template: "grid", seed: 4294967295, hue: 359, initial: "甲", locked: true };
  assert.deepEqual(parseCover(JSON.stringify(valid)), valid);
  for (const bad of [
    "", null, undefined, "not-json", "[]", "null", "{}",
    JSON.stringify({ ...valid, template: "unknown" }),
    JSON.stringify({ ...valid, template: "__proto__" }),
    JSON.stringify({ ...valid, revision: 2 }),
    JSON.stringify({ ...valid, hue: -1 }), JSON.stringify({ ...valid, hue: 360 }), JSON.stringify({ ...valid, hue: 1.5 }),
    JSON.stringify({ ...valid, seed: -1 }), JSON.stringify({ ...valid, seed: 4294967296 }), JSON.stringify({ ...valid, seed: 1.2 }),
    JSON.stringify({ ...valid, initial: "" }), JSON.stringify({ ...valid, initial: "😀😀😀😀😀" }),
    JSON.stringify({ ...valid, locked: "true" }),
    JSON.stringify({ ...valid, template: 123 }),
    JSON.stringify(valid) + "x",
  ]) {
    assert.equal(parseCover(bad), undefined, String(bad));
  }
  // 只读解析器忽略未知附加字段，不把未知字段带出；真正的写入由服务端 extra=forbid 拒绝。
  const sanitized = parseCover(JSON.stringify({ ...valid, extra: "x", svg: "<script>" }));
  assert.deepEqual(sanitized, valid);
});

test("R09 自定义色板：paletteFor 四色均为 #RRGGBB、parseCover 严格校验色板并兼容旧配置", () => {
  assert.deepEqual(Object.keys(paletteLabels), ["ink", "tone", "light", "accent"]);
  const colors = paletteFor(210);
  assert.deepEqual(Object.keys(colors), ["ink", "tone", "light", "accent"]);
  for (const value of Object.values(colors)) assert.match(value, /^#[0-9a-f]{6}$/);
  // 色相 0 与 359 边界都有效且颜色不同。
  assert.notDeepEqual(paletteFor(0), paletteFor(359));
  for (const value of [...Object.values(paletteFor(0)), ...Object.values(paletteFor(359))]) assert.match(value, /^#[0-9a-f]{6}$/);
  const base = { revision: 1, template: "metal", seed: 9, hue: 42, initial: "板", locked: false };
  const palette = { ink: "#112233", tone: "#AbCdEf", light: "#ffee00", accent: "#0088ff" };
  const parsed = parseCover(JSON.stringify({ ...base, palette }));
  assert.deepEqual(parsed, { ...base, palette });
  // palette:null 与旧配置（无 palette）都合法且不带出 palette 字段。
  assert.deepEqual(parseCover(JSON.stringify({ ...base, palette: null })), base);
  assert.deepEqual(parseCover(JSON.stringify(base)), base);
  for (const badPalette of [
    { ...palette, ink: "112233" }, { ...palette, ink: "#123" }, { ...palette, ink: "#11223344" },
    { ...palette, ink: "red" }, { ...palette, ink: "#gggggg" }, { ...palette, ink: "#12345g" },
    { ...palette, ink: null }, { ...palette, ink: 1 }, { ...palette, ink: ["#112233"] },
    { ...palette, extra: "#ffffff" }, { ink: "#112233", tone: "#112233", light: "#112233" },
    {}, "palette", [], 12, true,
  ]) {
    assert.equal(parseCover(JSON.stringify({ ...base, palette: badPalette })), undefined, JSON.stringify(badPalette));
  }
  // 无法识别的历史配置保守保留，不被自动重新生成覆盖（除非为 null/空字符串）。
  assert.equal(canGenerateCover({ cover: undefined, cover_image: null }), true);
  assert.equal(canGenerateCover({ cover: JSON.stringify({ ...base, locked: false }), cover_image: null }), true);
  assert.equal(canGenerateCover({ cover: JSON.stringify({ ...base, locked: true }), cover_image: null }), false);
  assert.equal(canGenerateCover({ cover: JSON.stringify({ ...base, palette }), cover_image: null }), true);
  assert.equal(canGenerateCover({ cover: JSON.stringify({ ...base, locked: true, palette }), cover_image: null }), false);
  assert.equal(canGenerateCover({ cover: "not-json", cover_image: null }), false);
  assert.equal(canGenerateCover({ cover: null, cover_image: "/api/v1/files/00000000-0000-7000-8000-000000000001" }), false);
});

test("R09 图标取主色：彩色加权、白底灰阶透明、无效像素跳过与失败回退为空", () => {
  const pixels = (rows) => Uint8ClampedArray.from(rows.flat());
  // 纯红不透明：0°，绿 120°，蓝 240°（容差 7.5° 桶宽）。
  const near = (actual, expected, tolerance = 8) => {
    assert.equal(typeof actual, "number", `expected hue near ${expected}, got ${actual}`);
    const diff = Math.abs(((actual - expected + 540) % 360) - 180);
    assert.ok(diff <= tolerance, `hue ${actual} not near ${expected}`);
  };
  near(dominantHue(pixels([[255, 0, 0, 255]])), 0);
  near(dominantHue(pixels([[0, 255, 0, 255]])), 120);
  near(dominantHue(pixels([[0, 0, 255, 255]])), 240);
  // 白底/浅灰/半透明暗噪点不主导：白 20 个 + 纯绿 1 个 => 绿色。
  const whiteNoise = Array.from({ length: 20 }, () => [255, 255, 255, 255]);
  near(dominantHue(pixels([...whiteNoise, [0, 200, 0, 255]])), 120);
  // 100% 透明彩色像素和全灰度/黑色/空数组均返回 undefined。
  assert.equal(dominantHue(pixels([[255, 0, 0, 0], [0, 255, 0, 63]])), undefined);
  assert.equal(dominantHue(pixels([[0, 0, 0, 255], [128, 128, 128, 255], [255, 255, 255, 255]])), undefined);
  assert.equal(dominantHue(pixels([])), undefined);
  assert.equal(dominantHue(new Uint8ClampedArray([1, 2, 3])), undefined);
  // 透明度加权：暗压红色 + 高亮蓝：明亮蓝权重应占上风。
  near(dominantHue(pixels([[120, 0, 0, 80], [0, 0, 255, 255]])), 240);
  // 结果始终在 [0, 360) 整数桶边界。
  const values = [];
  for (let r = 0; r <= 255; r += 37) for (let g = 0; g <= 255; g += 41) for (let b = 0; b <= 255; b += 43) {
    const hue = dominantHue(pixels([[r, g, b, 255]]));
    if (hue !== undefined) values.push(hue);
  }
  assert.ok(values.length > 20 && values.every((hue) => typeof hue === "number" && hue >= 0 && hue < 360));
});

test("R04 分类推荐规则纯函数：关键词/受限正则、all/any、优先级、启停与白名单校验", () => {
  const groups = [
    { id: "00000000-0000-7000-8000-000000000001", name: "未分类", builtin: 1 },
    { id: "00000000-0000-7000-8000-000000000002", name: "研发", builtin: 0 },
    { id: "00000000-0000-7000-8000-000000000003", name: "运维", builtin: 0 },
  ];
  const D = groups[1].id, O = groups[2].id;
  const rules = [
    { name: "禁用优先", enabled: false, category_id: O, match: "any", conditions: [{ field: "name", mode: "keyword", text: "GitLab" }] },
    { name: "精准域名", enabled: true, category_id: D, match: "all", conditions: [
      { field: "url", mode: "regex", text: "^https://abc\\.example\\.com/" },
      { field: "name", mode: "keyword", text: "代码" },
    ] },
    { name: "任一描述或名称", enabled: true, category_id: O, match: "any", conditions: [
      { field: "description", mode: "keyword", text: "监控" },
      { field: "name", mode: "keyword", text: "Grafana" },
    ] },
  ];
  assert.equal(validRules(rules), true);
  const classify = classifier(rules, groups);
  // 禁用规则先跳过，精准规则优先于后续 any 规则。
  assert.equal(classify({ url: "https://abc.example.com/home", name: "代码平台", description: "监控告警" }).name, "精准域名");
  // 正则大小写不敏感（按代码 /iu）。
  assert.equal(classify({ url: "https://ABC.example.com/", name: "代码平台", description: "" }).name, "精准域名");
  // all 不满足时进入下一条 any；域名不是限定格式不命中。
  assert.equal(classify({ url: "https://prod.example.com/", name: "Grafana", description: "监控平台" }).name, "任一描述或名称");
  assert.equal(classify({ url: "https://tools.corp.example.org/", name: "未知站", description: "普通" }), undefined);
  // 正则大小写不敏感，精确域名 + 名称同时满足才命中 all；任一条件不满足进入后续 any。
  assert.equal(classify({ url: "https://abc.example.com/home", name: "平台代码", description: "" }).name, "精准域名");
  // 正则不影响关键词规则；分支符（|）在受限正则中明确判无效。
  assert.equal(validRules([{ ...rules[1], conditions: [{ field: "url", mode: "regex", text: "abc+" }] }]), false);
  assert.equal(validRules([{ ...rules[2], conditions: [{ field: "name", mode: "regex", text: "Zabbix|Grafana" }] }]), false);
  assert.throws(() => classifier([{ ...rules[2], conditions: [{ field: "name", mode: "regex", text: "Zabbix|Grafana" }] }], groups), /请核对规则/);
  // 数组顺序决定优先级。
  const reordered = classifier([rules[2], rules[1]], groups);
  assert.equal(reordered({ url: "https://prod.example.com/", name: "Grafana", description: "监控" }).name, "任一描述或名称");
  // 分类不存在时不生效；全部禁用返回 undefined。
  assert.equal(classifier(rules, groups.filter((g) => g.id !== D))({ url: "https://abc.example.com/", name: "代码平台", description: "" }), undefined);
  assert.equal(classifier(rules, groups.filter((g) => g.id !== O))({ url: "https://prod.example.com/", name: "Grafana", description: "" }), undefined);
  assert.equal(classifier([rules[0]], groups)({ url: "https://x.example.com", name: "GitLab", description: "" }), undefined);
  // 超限规则数量、空规则、禁用/缺失组仍校验失败；超出条件数失败。
  assert.equal(validRules(Array.from({ length: RULE_LIMIT + 1 }, () => rules[1])), false);
  assert.equal(validRules([{ ...rules[1], conditions: Array.from({ length: CONDITION_LIMIT }, (_, i) => ({ field: "name", mode: "keyword", text: `x${i}` })) }]), true);
  const tooMany = { ...rules[1], conditions: Array.from({ length: CONDITION_LIMIT + 1 }, (_, i) => ({ field: "name", mode: "keyword", text: `x${i}` })) };
  assert.equal(validRules([tooMany]), false);
  assert.throws(() => classifier([tooMany], groups), /请核对规则/);
  for (const bad of [
    {}, null, "rules", 5,
    [{ ...rules[1], enabled: "true" }],
    [{ ...rules[1], match: "none" }],
    [{ ...rules[1], name: " " }],
    [{ ...rules[1], category_id: "bad" }],
    [{ ...rules[1], conditions: [] }],
    [{ ...rules[1], extra: 1 }],
    [{ ...rules[1], conditions: [{ field: "url", mode: "regex", text: "(a|b)" }] }],
    [{ ...rules[1], conditions: [{ field: "url", mode: "regex", text: "a+" }] }],
    [{ ...rules[1], conditions: [{ field: "url", mode: "regex", text: ".*" }] }],
    [{ ...rules[1], conditions: [{ field: "url", mode: "regex", text: "[unclosed" }] }],
    [{ ...rules[1], conditions: [{ field: "port", mode: "keyword", text: "80" }] }],
    [{ ...rules[1], conditions: [{ field: "name", mode: "keyword", text: "" }] }],
    [{ ...rules[1], conditions: [{ field: "name", mode: "keyword", text: "x".repeat(81) }] }],
    [{ ...rules[1], conditions: [{ field: "name", mode: "keyword", text: "x", extra: true }] }],
  ]) {
    assert.equal(validRules(bad), false, JSON.stringify(bad));
  }
});
