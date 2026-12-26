import test from "node:test";
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { registerHooks } from "node:module";
import { fileURLToPath } from "node:url";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (
      (specifier.startsWith("./") || specifier.startsWith("../")) &&
      !/\.[a-z]+$/i.test(specifier) &&
      context.parentURL
    ) {
      const candidate = new URL(`${specifier}.ts`, context.parentURL);
      if (existsSync(fileURLToPath(candidate))) {
        return { url: candidate.href, shortCircuit: true };
      }
    }
    return nextResolve(specifier, context);
  },
});

const { createPinia, setActivePinia } = await import("pinia");
const { usePreferences } = await import("../src/stores/preferences.ts");

function installGlobals(storage) {
  const previous = {
    localStorage: globalThis.localStorage,
    window: globalThis.window,
    document: globalThis.document,
  };
  const listeners = new Map();
  const style = new Map();
  const root = {
    dataset: {},
    style: {
      setProperty(name, value) {
        style.set(name, value);
      },
      removeProperty(name) {
        style.delete(name);
      },
    },
  };
  globalThis.localStorage = storage;
  globalThis.window = {
    matchMedia: () => ({
      matches: false,
      addEventListener() {},
      removeEventListener() {},
    }),
    addEventListener(type, callback) {
      listeners.set(type, callback);
    },
    removeEventListener(type) {
      listeners.delete(type);
    },
  };
  globalThis.document = { documentElement: root };
  return () => {
    globalThis.localStorage = previous.localStorage;
    globalThis.window = previous.window;
    globalThis.document = previous.document;
  };
}

function memoryStorage(initial = {}) {
  const data = new Map(Object.entries(initial));
  return {
    getItem(key) {
      return data.has(key) ? data.get(key) : null;
    },
    setItem(key, value) {
      data.set(key, String(value));
    },
  };
}

test("新浏览器默认视觉特效为 Auto，重置后保留 Auto", () => {
  const restore = installGlobals(memoryStorage());
  try {
    setActivePinia(createPinia());
    const preferences = usePreferences();
    assert.equal(preferences.settings.effects, "auto");
    preferences.settings.effects = "L0";
    preferences.reset();
    assert.equal(preferences.settings.effects, "auto");
  } finally {
    restore();
  }
});

test("旧版空 effects 偏好回落为 Auto，合法手动档位保持不变", () => {
  for (const [stored, expected] of [
    ["", "auto"],
    ["auto", "auto"],
    ["L0", "L0"],
    ["L1", "L1"],
    ["L2", "L2"],
    ["L3", "L3"],
    ["L4", "L4"],
  ]) {
    const restore = installGlobals(
      memoryStorage({
        "anydoor.preferences.v1": JSON.stringify({ effects: stored, theme: "dark" }),
      }),
    );
    try {
      setActivePinia(createPinia());
      const preferences = usePreferences();
      assert.equal(preferences.settings.effects, expected, stored);
      assert.equal(preferences.settings.theme, "dark");
    } finally {
      restore();
    }
  }
});

test("非法视觉特效值回落为 Auto，不污染其他个人偏好", () => {
  const restore = installGlobals(
    memoryStorage({
      "anydoor.preferences.v1": JSON.stringify({
        effects: "L9",
        sound: true,
        volume: 70,
      }),
    }),
  );
  try {
    setActivePinia(createPinia());
    const preferences = usePreferences();
    assert.equal(preferences.settings.effects, "auto");
    assert.equal(preferences.settings.sound, true);
    assert.equal(preferences.settings.volume, 70);
  } finally {
    restore();
  }
});
