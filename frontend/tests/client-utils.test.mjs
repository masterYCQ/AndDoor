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

const { fallbackIconStyles, isFallbackIconStyle, fallbackIconText, iconForeground } =
  await import("../src/utils/fallback-icon.ts");
const { randomId } = await import("../src/utils/random-id.ts");
const { copyText } = await import("../src/utils/clipboard.ts");

test("R08 默认图标样式白名单、中文双字与前景对比度", () => {
  assert.deepEqual(Object.keys(fallbackIconStyles), [
    "initial", "gradient", "han", "glass", "metal", "raised", "geometry", "category",
  ]);
  assert.equal(isFallbackIconStyle("initial"), true);
  assert.equal(isFallbackIconStyle("__proto__"), false);
  assert.equal(isFallbackIconStyle("toString"), false);
  assert.equal(isFallbackIconStyle("unknown"), false);
  assert.equal(isFallbackIconStyle(1), false);
  // 中文双字取开头连续汉字（最多两个）；英文和空白仍取首字。
  assert.equal(fallbackIconText("浙江金融职业学院", "han"), "浙江");
  assert.equal(fallbackIconText(" 中文", "han"), "中文");
  assert.equal(fallbackIconText("A工具", "han"), "A");
  assert.equal(fallbackIconText("GitLab", "initial"), "G");
  assert.equal(fallbackIconText("  ", "gradient"), "门");
  // sRGB 相对亮度阈值：黑/白背景、灰阶和强制色对比。
  // 函数按 WCAG 相对亮度计算（非简单 YIQ）：阈值 sqrt(0.0525)-0.05 ≈ 0.179。
  assert.equal(iconForeground("#ffffff"), "black");
  assert.equal(iconForeground("#000000"), "white");
  assert.equal(iconForeground("#777777"), "black");
  assert.equal(iconForeground("#eeeeee"), "black");
  assert.equal(iconForeground("#2563eb"), "white");
  assert.equal(iconForeground("#ffff00"), "black");
  assert.equal(iconForeground("#222222"), "white");
});

test("普通 HTTP 随机 ID：原生 randomUUID 与 getRandomValues 兼容分支", () => {
  const pattern = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
  const originalCrypto = globalThis.crypto;
  const originalDescriptor = Object.getOwnPropertyDescriptor(globalThis, "crypto");
  let uuidCalls = 0;
  try {
    // 原生分支直接使用 randomUUID。
    Object.defineProperty(globalThis, "crypto", {
      configurable: true,
      value: {
        randomUUID() {
          uuidCalls += 1;
          return "11111111-2222-4333-8444-555555555555";
        },
        getRandomValues() { throw Error("原生分支不应调用 getRandomValues"); },
      },
    });
    assert.equal(randomId(), "11111111-2222-4333-8444-555555555555");
    assert.equal(uuidCalls, 1);
    // 非安全上下文（普通 HTTP）缺少 randomUUID 时使用 getRandomValues，正确设置版本和变体位。
    let sourceValue = 0xff;
    Object.defineProperty(globalThis, "crypto", {
      configurable: true,
      value: { getRandomValues: (bytes) => { bytes.fill(sourceValue); return bytes; } },
    });
    assert.equal(randomId(), "ffffffff-ffff-4fff-bfff-ffffffffffff");
    sourceValue = 0x00;
    assert.equal(randomId(), "00000000-0000-4000-8000-000000000000");
    sourceValue = 0xab;
    assert.match(randomId(), pattern);
    // 每次调用使用新的随机字节：不同随机源必产生不同结果。
    let cursor = 0;
    Object.defineProperty(globalThis, "crypto", {
      configurable: true,
      value: {
        getRandomValues(bytes) {
          bytes.fill(cursor++ & 0xff);
          return bytes;
        },
      },
    });
    const ids = new Set(Array.from({ length: 50 }, () => randomId()));
    assert.equal(ids.size, 50);
    for (const id of ids) assert.match(id, pattern);
  } finally {
    if (originalDescriptor) Object.defineProperty(globalThis, "crypto", originalDescriptor);
    else globalThis.crypto = originalCrypto;
  }
});

test("R25 对话快捷复制：原生剪贴板、拒绝降级、对话框生命周期与焦点恢复", async () => {
  const originalNavigator = Object.getOwnPropertyDescriptor(globalThis, "navigator");
  const originalHTMLElement = globalThis.HTMLElement;
  const createNodes = () => {
    const events = { exec: 0, selects: 0, removed: false, focused: [] };
    class FakeElement {
      constructor(tag) {
        this.tagName = tag;
        this.open = true;
        this.isConnected = true;
        this.children = [];
        this.style = {};
        this.value = "";
        this.readOnly = false;
        this.tabIndex = 0;
        this.ownerDocument = null;
      }
      focus(options) { events.focused.push([this.tagName, options]); const doc = this.ownerDocument ?? this._doc; if (doc) doc.activeElement = this; }
      select() { events.selects += 1; }
      contains(node) { return this.children.includes(node) || node === this || node._inDialog === true; }
      append(node) { this.children.push(node); node.ownerDocument = this.ownerDocument; }
      remove() { events.removed = true; }
    }
    class FakeHTMLElement extends FakeElement {}
    const dialog = new FakeHTMLElement("dialog");
    const trigger = new FakeHTMLElement("button");
    trigger._inDialog = true;
    const document = {
      activeElement: trigger,
      createElement(tag) { return new FakeHTMLElement(tag.toLowerCase()); },
      execCommand(command) {
        events.exec += 1;
        return command === "copy" && events.exec === 1;
      },
    };
    dialog.ownerDocument = document;
    trigger._doc = document;
    globalThis.HTMLElement = FakeHTMLElement;
    return { dialog, trigger, document, events, FakeHTMLElement };
  };
  let clipDisabled = false;
  const setClipboard = (clipboard) => {
    Object.defineProperty(globalThis, "navigator", {
      configurable: true,
      value: { clipboard },
    });
  };
  try {
    // 1) 原生剪贴板可用，直接写入且不创建兼容输入框；已关闭或卸载对话框拒绝。
    const native = createNodes();
    let written = "";
    setClipboard({ writeText: async (text) => { written = text; } });
    assert.equal(await copyText("http://[2001:db8::10]:8080/docs?x=1#a", native.dialog), true);
    assert.equal(written, "http://[2001:db8::10]:8080/docs?x=1#a");
    assert.equal(native.events.selects, 0);
    native.dialog.open = false;
    assert.equal(await copyText("bad", native.dialog), false);
    native.dialog.open = true;
    native.dialog.isConnected = false;
    assert.equal(await copyText("bad", native.dialog), false);
    // 2) navigator.clipboard 缺失 -> 兼容复制成功，焦点归还触发点，临时控件移除。
    setClipboard(undefined);
    const legacy = createNodes();
    assert.equal(await copyText("192.0.2.10:8080/docs", legacy.dialog), true);
    assert.equal(legacy.events.exec, 1);
    assert.equal(legacy.events.selects, 1);
    assert.equal(legacy.events.removed, true);
    assert.equal(legacy.document.activeElement, legacy.trigger);
    const field = legacy.dialog.children[0];
    assert.equal(field.readOnly, true);
    assert.equal(field.tabIndex, -1);
    assert.equal(field.value, "192.0.2.10:8080/docs");
    // 3) API 拒绝 -> 降级；execCommand 返回 false -> 返回 false 且仍清理并恢复焦点。
    setClipboard({ writeText: async () => { throw Error("NotAllowedError"); } });
    const denied = createNodes();
    assert.equal(await copyText("联系人：运维 192.0.2.10", denied.dialog), true);
    assert.equal(denied.events.exec, 1);
    assert.equal(denied.document.activeElement, denied.trigger);
    const failed = createNodes();
    failed.document.execCommand = () => { failed.events.exec += 1; return false; };
    setClipboard(undefined);
    assert.equal(await copyText("联系邮箱 ops@example.invalid", failed.dialog), false);
    assert.equal(failed.events.removed, true);
    assert.equal(failed.document.activeElement, failed.trigger);
    // 4) execCommand 抛异常 -> 安全返回 false；焦点已移出对话框不抢回。
    const thrown = createNodes();
    thrown.document.execCommand = () => { throw Error("blocked"); };
    assert.equal(await copyText("x", thrown.dialog), false);
    assert.equal(thrown.events.removed, true);
    const outside = createNodes();
    const outsideFocus = new outside.FakeHTMLElement("input");
    outside.dialog.contains = () => false;
    outside.document.execCommand = () => { outside.document.activeElement = outsideFocus; return true; };
    assert.equal(await copyText("x", outside.dialog), true);
    // 非本对话框的节点不应被抢回焦点（使用同一文档模拟外部输入框）。
    assert.equal(outside.document.activeElement, outsideFocus);
  } finally {
    if (originalNavigator) Object.defineProperty(globalThis, "navigator", originalNavigator);
    else delete globalThis.navigator;
    if (originalHTMLElement === undefined) delete globalThis.HTMLElement;
    else globalThis.HTMLElement = originalHTMLElement;
  }
});
