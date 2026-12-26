"""R22 视觉特效 Auto 自动选档、交互负载降级/恢复与 WebGL 回退的隔离浏览器验收。"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import tempfile
import time
from itertools import pairwise
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from playwright.sync_api import Browser, Page, expect, sync_playwright
from playwright.sync_api import Error as PlaywrightError

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
PYTHON = BACKEND / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")

INIT_SCRIPT = """
(({ cores, memory, webgl, entryTypes, exposeObserver = true }) => {
  const defineValue = (target, key, value) => {
    Object.defineProperty(target, key, { value, configurable: true });
  };
  defineValue(navigator, 'hardwareConcurrency', cores);
  defineValue(navigator, 'deviceMemory', memory);

  const state = {
    contexts: [],
    observers: [],
    timerCreated: 0,
    timerCleared: 0,
    activeTimers: new Set(),
    pulses: [],
  };
  window.__motionState = state;

  const nativeGetContext = HTMLCanvasElement.prototype.getContext;
  HTMLCanvasElement.prototype.getContext = function (type, ...args) {
    if ((type === 'webgl2' || type === 'webgl') && !this.isConnected) {
      const record = { type, lostContext: 0 };
      state.contexts.push(record);
      if (!webgl) return null;
      return {
        getExtension(name) {
          return name === 'WEBGL_lose_context'
            ? {
                loseContext() {
                  record.lostContext += 1;
                },
              }
            : null;
        },
      };
    }
    return nativeGetContext.call(this, type, ...args);
  };
  window.__motionProbePending = true;

  if (exposeObserver) {
    class FakeObserver {
      constructor(callback) {
        this.callback = callback;
        this.types = [];
        this.active = false;
        state.observers.push(this);
      }
      observe(options) {
        this.types = options.entryTypes || [];
        this.active = true;
      }
      disconnect() {
        this.active = false;
      }
    }
    FakeObserver.supportedEntryTypes = entryTypes;
    window.PerformanceObserver = FakeObserver;
  } else {
    delete window.PerformanceObserver;
  }

  const nativeSetInterval = window.setInterval.bind(window);
  const nativeClearInterval = window.clearInterval.bind(window);
  window.setInterval = (callback, delay, ...args) => {
    const id = nativeSetInterval(callback, delay, ...args);
    if (delay === 2000) {
      state.timerCreated += 1;
      state.activeTimers.add(id);
    }
    return id;
  };
  window.clearInterval = id => {
    if (state.activeTimers.delete(id)) state.timerCleared += 1;
    return nativeClearInterval(id);
  };

  const recordMotion = (level, at) => state.pulses.push({ level, at });
  window.__recordMotion = recordMotion;
  window.__burn = (duration, count) => {
    const active = state.observers.filter(observer => observer.active);
    for (let index = 0; index < count; index += 1) {
      const startTime = performance.now() - 40;
      for (const observer of active) {
        observer.callback({ getEntries: () => [{ startTime, duration }] });
      }
    }
  };
  let loadTimer;
  window.__startLoad = (duration = 700, count = 2, interval = 1000) => {
    window.__stopLoad();
    loadTimer = nativeSetInterval(() => window.__burn(duration, count), interval);
  };
  window.__stopLoad = () => {
    if (loadTimer !== undefined) nativeClearInterval(loadTimer);
    loadTimer = undefined;
  };
})(__MOTION_CONFIG__);
"""

WATCH_MOTION_SCRIPT = """
(() => {
  if (window.__motionWatchInstalled) return;
  window.__motionWatchInstalled = true;
  const root = document.documentElement;
  const report = () => {
    const level = root.dataset.motion;
    const pulses = window.__motionState.pulses;
    if (level !== undefined && (!pulses.length || pulses[pulses.length - 1].level !== level)) {
      window.__recordMotion(level, performance.now());
    }
  };
  new MutationObserver(report).observe(root, { attributes: true, attributeFilter: ['data-motion'] });
  report();
})();
"""


def api(origin: str, method: str, path: str, payload: object | None = None) -> tuple[int, dict]:
    """调用隔离后端并返回状态码和 JSON 响应。"""
    body = None if payload is None else json.dumps(payload).encode()
    request = Request(
        origin + "/api/v1/" + path,
        data=body,
        method=method,
        headers={"Content-Type": "application/json", "Idempotency-Key": str(uuid4())},
    )
    try:
        with urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read())
    except HTTPError as error:
        return error.code, json.loads(error.read())


def seed(origin: str) -> None:
    """写入一个虚构站点，便于验证目录首屏可用且不访问外网。"""
    status, created = api(
        origin,
        "POST",
        "websites",
        {
            "url": "https://motion.example.com/",
            "name": "动效测试站",
            "description": "R22 自动选档与交互负载",
            "owner": "测试维护人",
        },
    )
    assert status == 201, created


def config(
    *,
    cores: int = 8,
    memory: float | None = 8,
    webgl: bool = True,
    entry_types: list[str] | None = None,
    expose_observer: bool = True,
) -> str:
    """构造可观测浏览器替身配置，普通场景优先 longtask 通道。"""
    payload = {
        "cores": cores,
        "memory": memory,
        "webgl": webgl,
        "entryTypes": (
            ["longtask", "long-animation-frame"] if entry_types is None else entry_types
        ),
        "exposeObserver": expose_observer,
    }
    return INIT_SCRIPT.replace(
        "__MOTION_CONFIG__",
        json.dumps(payload, ensure_ascii=False),
    )


def install_guards(page: Page, origin: str) -> tuple[list[str], list[str]]:
    """记录页面异常、控制台错误与站外请求。"""
    errors: list[str] = []
    external: list[str] = []

    def on_pageerror(error: object) -> None:
        errors.append(f"pageerror: {error}")

    def on_console(event: object) -> None:
        if getattr(event, "type", "") == "error":
            errors.append(f"console: {getattr(event, 'text', '')}")

    def on_request(request: object) -> None:
        url = getattr(request, "url", "")
        if url.startswith(("http://", "https://")) and not url.startswith(origin + "/"):
            external.append(url)

    page.on("pageerror", on_pageerror)
    page.on("console", on_console)
    page.on("request", on_request)
    return errors, external


def open_page(
    browser: Browser,
    origin: str,
    *,
    viewport: dict[str, int],
    init_script: str | None = None,
) -> tuple[object, Page, list[str], list[str]]:
    """创建独立浏览器上下文并完成首屏加载与动效变更跟踪。"""
    context = browser.new_context(viewport=viewport)
    page = context.new_page()
    page.set_default_timeout(10000)
    errors, external = install_guards(page, origin)
    if init_script is None:
        init_script = config()
    page.add_init_script(init_script)
    page.goto(origin)
    page.wait_for_selector("article")
    expect(page.locator("article")).to_have_count(1)
    page.evaluate(WATCH_MOTION_SCRIPT)
    return context, page, errors, external


def open_settings(page: Page):
    """打开个人设置弹窗并返回弹窗定位器。"""
    page.get_by_role("button", name="个人设置", exact=True).click()
    dialog = page.get_by_role("dialog", name="个人设置")
    expect(dialog).to_be_visible()
    return dialog


def wait_until(page: Page, expression: str, timeout_ms: int = 10000) -> None:
    """在页面 CSP 禁止 eval 的条件下轮询可观测状态，避免依赖 wait_for_function。"""
    deadline = time.monotonic() + timeout_ms / 1000
    last_error: object | None = None
    while time.monotonic() < deadline:
        try:
            if page.evaluate(expression):
                return
        except PlaywrightError as error:
            last_error = error
        time.sleep(0.1)
    raise AssertionError(f"条件超时未满足：{expression}；最后错误：{last_error}")


def active_observer_types(page: Page) -> list[list[str]]:
    """读取当前活动负载观察器的类型列表。"""
    return page.evaluate(
        "window.__motionState.observers.filter(o => o.active).map(o => o.types)"
    )


def timer_count(page: Page) -> int:
    """读取尚未清除的 2000 ms 评估定时器数量。"""
    return page.evaluate("window.__motionState.activeTimers.size")


def motion_pulses(page: Page) -> list[dict[str, object]]:
    """读取 data-motion 的真实变更序列（含时间戳）。"""
    return page.evaluate("window.__motionState.pulses")


def assert_cooldown(
    pulses: list[dict[str, object]],
    minimum_ms: int = 5500,
) -> None:
    """检查 Auto 连续自动降档之间的冷却期，保留浏览器调度抖动余量。"""
    for previous, current in pairwise(pulses):
        if int(current["level"]) >= int(previous["level"]):
            continue
        guard = current["at"] - previous["at"]
        assert guard >= minimum_ms, f"档位变化间隔过短：{pulses}"


def check_desktop(browser: Browser, origin: str) -> None:
    """验证桌面能力上限、Auto 采样生命周期、降级恢复、WebGL 丢失与持久化。"""
    context, page, errors, external = open_page(
        browser,
        origin,
        viewport={"width": 1440, "height": 900},
    )
    try:
        assert page.evaluate("document.documentElement.dataset.motion") == "3"
        wait_until(
            page,
            "window.__motionState.observers.some(o => o.active && o.types.includes('longtask'))",
        )
        assert active_observer_types(page) == [["longtask"]]
        assert timer_count(page) == 0
        state = page.evaluate(
            "({ contexts: window.__motionState.contexts,"
            " observers: window.__motionState.observers.length,"
            " timers: window.__motionState.activeTimers.size })"
        )
        assert state["contexts"] == [{"type": "webgl2", "lostContext": 1}]

        dialog = open_settings(page)
        expect(dialog.get_by_label("视觉特效")).to_have_value("auto")
        expect(dialog).to_contain_text("当前目录：L3 高级")
        dialog.get_by_label("视觉特效").select_option("L3")
        expect(page.locator("html")).to_have_attribute("data-motion", "3")
        wait_until(page, "window.__motionState.observers.every(o => !o.active)")
        assert timer_count(page) == 0

        dialog.get_by_label("视觉特效").select_option("auto")
        expect(page.locator("html")).to_have_attribute("data-motion", "3")
        expect(dialog).to_contain_text("当前目录：L3 高级")
        wait_until(
            page,
            "window.__motionState.observers.some(o => o.active && o.types.includes('longtask'))",
        )
        assert active_observer_types(page) == [["longtask"]]
        assert timer_count(page) == 0

        page.evaluate(
            "Object.defineProperty(document,'hidden',{value:true,configurable:true});"
            "document.dispatchEvent(new Event('visibilitychange'))"
        )
        wait_until(page, "window.__motionState.observers.every(o => !o.active)")
        assert timer_count(page) == 0
        page.evaluate(
            "Object.defineProperty(document,'hidden',{value:false,configurable:true});"
            "document.dispatchEvent(new Event('visibilitychange'))"
        )
        wait_until(
            page,
            "window.__motionState.observers.some(o => o.active && o.types.includes('longtask'))",
        )
        assert timer_count(page) == 0

        # 单条 60 ms 与 169 ms 各自在独立窗口内不超载；样本存在时保留评估定时器，窗口结束后清除。
        page.evaluate("window.__burn(60, 1)")
        wait_until(page, "window.__motionState.activeTimers.size === 1")
        wait_until(page, "window.__motionState.activeTimers.size === 0", timeout_ms=8000)
        expect(page.locator("html")).to_have_attribute("data-motion", "3")

        page.evaluate("window.__burn(169, 1)")
        wait_until(page, "window.__motionState.activeTimers.size === 1")
        wait_until(page, "window.__motionState.activeTimers.size === 0", timeout_ms=8000)
        expect(page.locator("html")).to_have_attribute("data-motion", "3")

        # 两个 51 ms 长任务触发降档；持续超载在冷却期满后降到 L1 并保持下限。
        page.evaluate("window.__burn(51, 2)")
        wait_until(page, "window.__motionState.activeTimers.size === 1")
        expect(page.locator("html")).to_have_attribute("data-motion", "2", timeout=12000)
        expect(dialog).to_contain_text("当前目录：L2 标准")
        assert timer_count(page) == 1
        page.evaluate("window.__startLoad(700, 2, 1000)")
        expect(page.locator("html")).to_have_attribute("data-motion", "1", timeout=16000)
        expect(dialog).to_contain_text("当前目录：L1 轻量")
        page.wait_for_timeout(8000)
        expect(page.locator("html")).to_have_attribute("data-motion", "1")
        assert timer_count(page) == 1
        pulses = motion_pulses(page)
        assert [pulse["level"] for pulse in pulses] == ["3", "2", "1"], pulses
        assert_cooldown(motion_pulses(page))

        # 停止负载后恢复正常，连续两个稳定窗口逐级回升 L2 → L3，回到上限且无样本后清除定时器。
        page.evaluate("window.__stopLoad()")
        expect(page.locator("html")).to_have_attribute("data-motion", "2", timeout=20000)
        expect(page.locator("html")).to_have_attribute("data-motion", "3", timeout=20000)
        expect(dialog).to_contain_text("当前目录：L3 高级")
        wait_until(page, "window.__motionState.activeTimers.size === 0")
        pulses = motion_pulses(page)
        assert [pulse["level"] for pulse in pulses] == [
            "3",
            "2",
            "1",
            "2",
            "3",
        ], pulses
        assert_cooldown(motion_pulses(page))
        assert active_observer_types(page) == [["longtask"]]

        # 手动档位停止采样；注入长任务不改档位；切回 Auto 立即恢复到上限。
        dialog.get_by_label("视觉特效").select_option("L2")
        expect(page.locator("html")).to_have_attribute("data-motion", "2")
        wait_until(page, "window.__motionState.observers.every(o => !o.active)")
        assert timer_count(page) == 0
        page.evaluate("window.__burn(700, 4)")
        page.wait_for_timeout(500)
        expect(page.locator("html")).to_have_attribute("data-motion", "2")
        dialog.get_by_label("视觉特效").select_option("auto")
        expect(page.locator("html")).to_have_attribute("data-motion", "3")
        wait_until(
            page,
            "window.__motionState.observers.some(o => o.active && o.types.includes('longtask'))",
        )
        assert timer_count(page) == 0

        # 断开或离屏画布丢失 WebGL 不触发降级；仍连接的页面真实画布才夹紧至 L2。
        dialog.get_by_label("视觉特效").select_option("L4")
        expect(page.locator("html")).to_have_attribute("data-motion", "3")
        wait_until(page, "window.__motionState.observers.every(o => !o.active)")
        page.evaluate(
            "() => {"
            "  const detached = document.createElement('canvas');"
            "  detached.dispatchEvent(new Event('webglcontextlost'));"
            "}"
        )
        expect(page.locator("html")).to_have_attribute("data-motion", "3")
        page.evaluate(
            "() => {"
            "  const canvas = document.createElement('canvas');"
            "  document.body.append(canvas);"
            "  canvas.dispatchEvent(new Event('webglcontextlost'));"
            "  canvas.remove();"
            "}"
        )
        expect(page.locator("html")).to_have_attribute("data-motion", "2")
        expect(dialog).to_contain_text("当前目录：L2 标准")
        expect(dialog.get_by_label("视觉特效")).to_have_value("L4")
        dialog.get_by_label("视觉特效").select_option("L0")
        expect(page.locator("html")).to_have_attribute("data-motion", "0")
        dialog.get_by_label("视觉特效").select_option("auto")
        expect(page.locator("html")).to_have_attribute("data-motion", "2")
        wait_until(
            page,
            "window.__motionState.observers.some(o => o.active && o.types.includes('longtask'))",
        )
        assert timer_count(page) == 0

        # 减少动态效果强制 L0 并停止采样，保留 Auto 偏好；取消后恢复当前上限并重新采样。
        page.emulate_media(reduced_motion="reduce")
        expect(page.locator("html")).to_have_attribute("data-motion", "0")
        expect(dialog).to_contain_text("系统要求减少动态效果")
        wait_until(page, "window.__motionState.observers.every(o => !o.active)")
        assert timer_count(page) == 0
        page.emulate_media(reduced_motion="no-preference")
        expect(page.locator("html")).to_have_attribute("data-motion", "2")
        wait_until(
            page,
            "window.__motionState.observers.some(o => o.active && o.types.includes('longtask'))",
        )
        assert timer_count(page) == 0
        expect(dialog.get_by_label("视觉特效")).to_have_value("auto")
        page.keyboard.press("Escape")

        # 刷新后保持 Auto；新文档重新探测一次 WebGL，并从能力上限开始采样。
        page.reload()
        page.wait_for_selector("article")
        page.evaluate(WATCH_MOTION_SCRIPT)
        expect(page.locator("html")).to_have_attribute("data-motion", "3")
        wait_until(
            page,
            "window.__motionState.observers.some(o => o.active && o.types.includes('longtask'))",
        )
        assert timer_count(page) == 0
        reloaded = page.evaluate(
            "({ contexts: window.__motionState.contexts,"
            " timerCreated: window.__motionState.timerCreated,"
            " timerCleared: window.__motionState.timerCleared })"
        )
        assert reloaded["contexts"] == [{"type": "webgl2", "lostContext": 1}]
        assert reloaded["timerCreated"] == 0
        assert reloaded["timerCleared"] == 0
        assert not errors, errors
        assert not external, external
    finally:
        context.close()


def check_mobile(browser: Browser, origin: str) -> None:
    """验证 390×844 以下的能力上限与页面无横向溢出。"""
    context, page, errors, external = open_page(
        browser,
        origin,
        viewport={"width": 390, "height": 844},
    )
    try:
        assert page.evaluate("document.documentElement.dataset.motion") == "2"
        wait_until(
            page,
            "window.__motionState.observers.some(o => o.active && o.types.includes('longtask'))",
        )
        assert active_observer_types(page) == [["longtask"]]
        assert timer_count(page) == 0
        dialog = open_settings(page)
        expect(dialog.get_by_label("视觉特效")).to_have_value("auto")
        dialog.get_by_label("视觉特效").select_option("L3")
        expect(page.locator("html")).to_have_attribute("data-motion", "2")
        expect(dialog.get_by_label("视觉特效")).to_have_value("L3")
        dialog.get_by_label("视觉特效").select_option("auto")
        expect(page.locator("html")).to_have_attribute("data-motion", "2")
        expect(dialog).to_contain_text("当前目录：L2 标准")
        wait_until(
            page,
            "window.__motionState.observers.some(o => o.active && o.types.includes('longtask'))",
        )
        assert timer_count(page) == 0
        assert (
            page.evaluate(
                "document.documentElement.scrollWidth - document.documentElement.clientWidth"
            )
            <= 1
        )
        assert not errors, errors
        assert not external, external
    finally:
        context.close()


def check_static_capabilities(browser: Browser, origin: str) -> None:
    """验证低核心、低内存、无 WebGL 的能力上限，以及手动偏好保留。"""
    scenarios = [
        (2, 8, True, "1"),
        (8, 2, True, "1"),
        (4, 8, True, "2"),
        (8, 8, False, "2"),
    ]
    for cores, memory, webgl, expected in scenarios:
        context, page, errors, external = open_page(
            browser,
            origin,
            viewport={"width": 1440, "height": 900},
            init_script=config(cores=cores, memory=memory, webgl=webgl),
        )
        try:
            assert page.evaluate("document.documentElement.dataset.motion") == expected
            if webgl:
                assert page.evaluate("window.__motionState.contexts") == [
                    {"type": "webgl2", "lostContext": 1}
                ]
            else:
                assert page.evaluate("window.__motionState.contexts") == [
                    {"type": "webgl2", "lostContext": 0},
                    {"type": "webgl", "lostContext": 0},
                ]
            dialog = open_settings(page)
            expect(dialog.get_by_label("视觉特效")).to_have_value("auto")
            if expected != "1":
                wait_until(
                    page,
                    "window.__motionState.observers.some("
                    "o => o.active && o.types.includes('longtask'))",
                )
            dialog.get_by_label("视觉特效").select_option("L4")
            expect(page.locator("html")).to_have_attribute("data-motion", expected)
            expect(dialog.get_by_label("视觉特效")).to_have_value("L4")
            dialog.get_by_label("视觉特效").select_option("auto")
            expect(page.locator("html")).to_have_attribute("data-motion", expected)
            if expected == "1":
                assert page.evaluate("window.__motionState.observers.length") == 0
                assert timer_count(page) == 0
            else:
                wait_until(
                    page,
                    "window.__motionState.observers.some("
                    "o => o.active && o.types.includes('longtask'))",
                )
            assert not errors, errors
            assert not external, external
        finally:
            context.close()


def check_observer_fallbacks(browser: Browser, origin: str) -> None:
    """验证 long-animation-frame 降级通道、空支持列表及缺失构造器时的降级。"""
    context, page, errors, external = open_page(
        browser,
        origin,
        viewport={"width": 1440, "height": 900},
        init_script=config(entry_types=["long-animation-frame"]),
    )
    try:
        assert active_observer_types(page) == [["long-animation-frame"]]
        assert timer_count(page) == 0
        wait_until(
            page,
            "window.__motionState.observers.some("
            "o => o.active && o.types.includes('long-animation-frame'))",
        )
        dialog = open_settings(page)
        expect(dialog.get_by_label("视觉特效")).to_have_value("auto")
        expect(page.locator("html")).to_have_attribute("data-motion", "3")
        wait_until(
            page,
            "window.__motionState.observers.some("
            "o => o.active && o.types.includes('long-animation-frame'))",
        )
        assert active_observer_types(page) == [["long-animation-frame"]]
        assert timer_count(page) == 0
        page.evaluate("window.__startLoad(700, 2, 1000)")
        expect(page.locator("html")).to_have_attribute("data-motion", "2", timeout=12000)
        page.evaluate("window.__stopLoad()")
        assert not errors, errors
        assert not external, external
    finally:
        context.close()

    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    page.set_default_timeout(10000)
    errors, external = install_guards(page, origin)
    page.add_init_script(config(expose_observer=False))
    page.goto(origin)
    try:
        page.wait_for_selector("article")
        expect(page.locator("article")).to_have_count(1)
        assert page.evaluate("document.documentElement.dataset.motion") == "3"
        assert page.evaluate("typeof window.PerformanceObserver") == "undefined"
        dialog = open_settings(page)
        expect(dialog.get_by_label("视觉特效")).to_have_value("auto")
        dialog.get_by_label("视觉特效").select_option("L3")
        expect(page.locator("html")).to_have_attribute("data-motion", "3")
        dialog.get_by_label("视觉特效").select_option("auto")
        expect(page.locator("html")).to_have_attribute("data-motion", "3")
        expect(dialog).to_contain_text("当前目录：L3 高级")
        page.wait_for_timeout(300)
        assert timer_count(page) == 0
        assert not errors, errors
        assert not external, external
    finally:
        context.close()

    context, page, errors, external = open_page(
        browser,
        origin,
        viewport={"width": 1440, "height": 900},
        init_script=config(entry_types=[]),
    )
    try:
        dialog = open_settings(page)
        expect(dialog.get_by_label("视觉特效")).to_have_value("auto")
        expect(page.locator("html")).to_have_attribute("data-motion", "3")
        page.wait_for_timeout(300)
        assert page.evaluate("window.__motionState.observers.length") == 0
        assert timer_count(page) == 0
        assert not errors, errors
        assert not external, external
    finally:
        context.close()


def run() -> None:
    """启动隔离后端与 Edge，按场景复验 R22 Auto 动效能力。"""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw, socket.socket() as sock:
        tmp = Path(raw)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        db_path = tmp / "motion.db"
        files, backups, logs = tmp / "files", tmp / "backups", tmp / "logs"
        files.mkdir()
        backups.mkdir()
        logs.mkdir()
        env = dict(
            os.environ,
            ANYDOOR_DATABASE_URL="sqlite+aiosqlite:///" + db_path.as_posix(),
            ANYDOOR_STORAGE_ROOT=str(files),
            ANYDOOR_BACKUP_ROOT=str(backups),
            ANYDOOR_LOG_ROOT=str(logs),
            ANYDOOR_METADATA_HOSTS="",
            PYTHONUTF8="1",
        )
        subprocess.run(
            [str(PYTHON), "-m", "alembic", "upgrade", "head"],
            cwd=BACKEND,
            env=env,
            check=True,
        )
        log = (tmp / "server.log").open("w", encoding="utf-8")
        process = subprocess.Popen(
            [
                str(PYTHON),
                "-m",
                "uvicorn",
                "app.main:app",
                "--port",
                str(port),
                "--no-access-log",
            ],
            cwd=BACKEND,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        origin = f"http://127.0.0.1:{port}"
        try:
            for _ in range(200):
                if process.poll() is not None:
                    raise RuntimeError("服务提前退出")
                try:
                    with urlopen(origin + "/api/v1/catalog", timeout=1) as response:
                        if response.status == 200:
                            break
                except OSError:
                    time.sleep(0.1)
            else:
                raise TimeoutError("服务启动超时")
            seed(origin)
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="msedge", headless=True)
                try:
                    check_desktop(browser, origin)
                    check_mobile(browser, origin)
                    check_static_capabilities(browser, origin)
                    check_observer_fallbacks(browser, origin)
                finally:
                    browser.close()
        finally:
            process.terminate()
            process.wait(timeout=10)
            log.close()
    print("R22 Auto 自动选档与负载降级 smoke passed")


if __name__ == "__main__":
    run()
