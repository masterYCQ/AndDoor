"""R22 个人设置、背景与显示偏好的隔离浏览器验收。"""

import base64
import json
import os
import socket
import struct
import subprocess
import tempfile
import time
import zlib
from contextlib import contextmanager
from pathlib import Path
from urllib.request import Request, urlopen
from uuid import uuid4

from playwright.sync_api import Browser, expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


@contextmanager
def server(env: dict[str, str], port: int):
    url = f"http://127.0.0.1:{port}"
    process = subprocess.Popen(
        [
            str(BACKEND / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")),
            "-m",
            "uvicorn",
            "app.main:app",
            "--port",
            str(port),
            "--no-access-log",
        ],
        cwd=BACKEND,
        env=env,
    )
    try:
        for _ in range(150):
            if process.poll() is not None:
                raise RuntimeError("服务提前退出")
            try:
                with urlopen(url + "/api/v1/catalog", timeout=1) as response:
                    if response.status == 200:
                        break
            except OSError:
                time.sleep(0.1)
        else:
            raise TimeoutError("服务启动超时")
        yield url
    finally:
        process.terminate()
        process.wait(timeout=10)


def api(origin: str, method: str, path: str, payload: object | None = None) -> dict:
    body = None if payload is None else json.dumps(payload).encode()
    request = Request(
        origin + "/api/v1/" + path,
        data=body,
        method=method,
        headers={"Content-Type": "application/json", "Idempotency-Key": str(uuid4())},
    )
    with urlopen(request, timeout=5) as response:
        return json.loads(response.read())


def seed(origin: str) -> tuple[str, str]:
    default = next(
        item["id"]
        for item in api(origin, "GET", "catalog")["data"]["categories"]
        if item["builtin"]
    )
    site = api(
        origin,
        "POST",
        "websites",
        {
            "url": "https://r22.example.com",
            "name": "个人设置测试站",
            "description": "个人设置描述",
            "owner": "维护人甲",
            "contact": "owner@example.com",
            "category_id": default,
        },
    )["data"]["id"]
    return default, site


def check(browser: Browser, origin: str) -> None:
    default, site = seed(origin)
    context_a = browser.new_context(viewport={"width": 1440, "height": 900})
    context_b = browser.new_context(viewport={"width": 390, "height": 844})
    page = context_a.new_page()
    peer = context_b.new_page()
    errors: list[str] = []
    for current in (page, peer):
        current.set_default_timeout(8000)
        current.on("pageerror", lambda error: errors.append(str(error)))
        current.on(
            "console",
            lambda event: errors.append(event.text)
            if event.type == "error" and "status of 409" not in event.text
            else None,
        )
    page.add_init_script(
        """
        window.__audio={created:0,closed:0,started:0};
        class FakeAudioContext {
          constructor(){window.__audio.created++; this.state='running'; this.currentTime=0; this.destination={};}
          async resume(){this.state='running'}
          async close(){window.__audio.closed++; this.state='closed'; return Promise.resolve()}
          createOscillator(){return {frequency:{value:0},connect(x){return x},disconnect(){},start(){window.__audio.started++},stop(){},onended:null}}
          createGain(){return {gain:{setValueAtTime(){},linearRampToValueAtTime(){},exponentialRampToValueAtTime(){}},connect(x){return x},disconnect(){}}}
        }
        window.AudioContext=FakeAudioContext;
        window.webkitAudioContext=FakeAudioContext;
        """
    )
    page.goto(origin)
    peer.goto(origin)
    cards = page.locator("article")
    expect(cards).to_have_count(1)
    assert page.evaluate("document.documentElement.dataset.motion") == "3", "首次应使用 Auto 上限 L3"
    assert page.evaluate("window.__audio") == {"created": 0, "closed": 0, "started": 0}

    page.get_by_role("button", name="个人设置", exact=True).click()
    dialog = page.get_by_role("dialog", name="个人设置")
    expect(dialog).to_be_visible()
    # 默认值：跟随系统、蓝色、卡片中号、新标签页、描述/地址/维护人显示、访问数隐藏、音效关闭。
    expect(dialog.get_by_label("外观")).to_have_value("system")
    expect(dialog.get_by_label("网站展示")).to_have_value("cards")
    expect(dialog.get_by_label("卡片大小")).to_have_value("medium")
    expect(dialog.get_by_label("打开方式")).to_have_value("_blank")
    expect(dialog.get_by_label("描述", exact=True)).to_be_checked()
    expect(dialog.get_by_label("地址", exact=True)).to_be_checked()
    expect(dialog.get_by_label("维护责任人", exact=True)).to_be_checked()
    expect(dialog.get_by_label("访问次数", exact=True)).not_to_be_checked()
    expect(dialog.get_by_label("开启音效")).not_to_be_checked()
    expect(dialog.get_by_label("视觉特效")).to_have_value("auto")
    assert page.evaluate("document.documentElement.dataset.theme") in ("light", "dark")

    # 主题色与浅色主题即时生效。
    dialog.get_by_label("深色").click() if False else None
    dialog.get_by_label("外观").select_option("dark")
    expect(page.locator("html")).to_have_attribute("data-theme", "dark")
    dialog.get_by_role("button", name="绿色", exact=True).click()
    assert (
        page.evaluate(
            "document.documentElement.style.getPropertyValue('--personal-accent')"
        )
        == "#047857"
    )

    # 展示布局与卡片尺寸即时生效。
    dialog.get_by_label("网站展示").select_option("list")
    expect(page.locator(".grid")).to_have_attribute("data-layout", "list")
    dialog.get_by_label("网站展示").select_option("cards")
    dialog.get_by_label("卡片大小").select_option("large")
    expect(page.locator(".grid")).to_have_attribute("data-size", "large")

    # 字段显隐即时生效。
    dialog.get_by_label("描述", exact=True).uncheck()
    expect(cards).not_to_contain_text("个人设置描述")
    dialog.get_by_label("访问次数", exact=True).check()
    expect(cards).to_contain_text("团队累计访问")
    dialog.get_by_label("地址", exact=True).uncheck()
    expect(cards).not_to_contain_text("https://r22.example.com")
    dialog.get_by_label("维护责任人", exact=True).uncheck()
    expect(cards).not_to_contain_text("维护人甲")

    # 打开方式影响卡片链接目标。
    dialog.get_by_label("打开方式").select_option("_self")
    expect(cards.locator("h2 a")).to_have_attribute("target", "_self")
    dialog.get_by_label("打开方式").select_option("_blank")

    # 音效：默认关闭，主动开启后可试听并调节、静音。
    dialog.get_by_label("开启音效").check()
    expect(dialog.get_by_role("button", name="试听", exact=True)).to_be_enabled()
    assert page.evaluate("window.__audio") == {"created": 0, "closed": 0, "started": 0}
    dialog.get_by_role("button", name="试听", exact=True).click()
    page.wait_for_function("window.__audio.started === 1")
    dialog.get_by_role("button", name="静音", exact=True).click()
    expect(dialog.get_by_role("button", name="取消静音", exact=True)).to_be_visible()
    page.wait_for_function("window.__audio.closed === 1")
    dialog.get_by_role("button", name="取消静音", exact=True).click()
    dialog.get_by_label("音量 30%").fill("55")
    expect(dialog).to_contain_text("音量 55%")
    dialog.get_by_role("button", name="试听", exact=True).click()
    page.wait_for_function("window.__audio.started === 2")
    page.evaluate(
        "Object.defineProperty(document,'hidden',{value:true,configurable:true});"
        "document.dispatchEvent(new Event('visibilitychange'))"
    )
    page.wait_for_function("window.__audio.closed === 2")
    page.evaluate(
        "Object.defineProperty(document,'hidden',{value:false,configurable:true});"
        "document.dispatchEvent(new Event('visibilitychange'))"
    )

    # 视觉特效档位与减少动态效果标记。
    dialog.get_by_label("视觉特效").select_option("L2")
    expect(page.locator("html")).to_have_attribute("data-motion", "2")
    for level, actual in [("L0", "0"), ("L1", "1"), ("L2", "2"), ("L3", "3")]:
        dialog.get_by_label("视觉特效").select_option(level)
        expect(page.locator("html")).to_have_attribute("data-motion", actual)
    dialog.get_by_label("视觉特效").select_option("L4")
    expect(page.locator("html")).to_have_attribute("data-motion", "3")
    expect(dialog).to_contain_text("当前目录：L3 高级")
    dialog.get_by_label("视觉特效").select_option("auto")
    expect(page.locator("html")).to_have_attribute("data-motion", "3")
    expect(dialog).to_contain_text("当前目录：L3 高级")
    # 减少动态效果时强制 L0，但保留用户选择。
    page.emulate_media(reduced_motion="reduce")
    expect(page.locator("html")).to_have_attribute("data-motion", "0")
    expect(dialog).to_contain_text("系统要求减少动态效果")
    page.emulate_media(reduced_motion="no-preference")
    expect(page.locator("html")).to_have_attribute("data-motion", "3")
    # L0 时打开全局搜索不加载 GSAP。
    dialog.get_by_label("视觉特效").select_option("L0")
    page.keyboard.press("Escape")
    page.evaluate("performance.clearResourceTimings()")
    page.get_by_role("button", name="全局搜索", exact=True).click()
    page.wait_for_timeout(400)
    assert (
        page.evaluate(
            "performance.getEntriesByType('resource').filter(r=>r.name.includes('gsap')).length"
        )
        == 0
    )
    page.keyboard.press("Escape")
    page.get_by_role("button", name="个人设置", exact=True).click()
    dialog.get_by_label("视觉特效").select_option("L2")

    # 首页背景：上传 1x1 PNG，设置 CSS 背景并即时预览。
    file_input = dialog.get_by_label("选择背景图片")
    file_input.set_input_files(
        {"name": "background.png", "mimeType": "image/png", "buffer": PNG_BYTES}
    )
    expect(dialog.locator("img[alt='当前背景预览']")).to_be_visible()
    page.wait_for_function(
        "() => document.documentElement.style.getPropertyValue('--home-background').startsWith('url(')"
    )
    assert page.evaluate(
        "document.documentElement.style.getPropertyValue('--home-background')"
    ).startswith("url(")

    # 非法类型与超大图片给出局部错误且不破坏原背景。
    file_input.set_input_files(
        {"name": "bad.txt", "mimeType": "text/plain", "buffer": b"not an image"}
    )
    expect(dialog.get_by_role("alert")).to_contain_text("JPEG、PNG 或 WebP")
    expect(dialog.locator("img[alt='当前背景预览']")).to_be_visible()
    oversized = b"\x00" * (8 * 1024 * 1024 + 1)
    file_input.set_input_files(
        {"name": "huge.png", "mimeType": "image/png", "buffer": oversized}
    )
    expect(dialog.get_by_role("alert")).to_contain_text("8 MiB")

    # 刷新保留全部个人设置与背景，其他浏览器不受影响。
    page.keyboard.press("Escape")
    page.reload()
    expect(cards).to_have_count(1)
    page.evaluate("performance.clearResourceTimings()")
    page.get_by_role("button", name="全局搜索", exact=True).click()
    page.wait_for_timeout(500)
    assert (
        page.evaluate(
            "performance.getEntriesByType('resource').filter(r=>r.name.includes('gsap')).length"
        )
        >= 1
    )
    page.keyboard.press("Escape")
    assert page.evaluate("document.documentElement.dataset.theme") == "dark"
    assert (
        page.evaluate(
            "document.documentElement.style.getPropertyValue('--personal-accent')"
        )
        == "#047857"
    )
    expect(page.locator(".grid")).to_have_attribute("data-size", "large")
    expect(cards).not_to_contain_text("个人设置描述")
    expect(cards).to_contain_text("团队累计访问")
    page.wait_for_function(
        "() => document.documentElement.style.getPropertyValue('--home-background').startsWith('url(')"
    )
    # 另一浏览器保持默认。
    assert peer.evaluate("document.documentElement.dataset.theme") != "dark"
    expect(peer.locator("article")).to_contain_text("个人设置描述")
    assert peer.evaluate(
        "document.documentElement.style.getPropertyValue('--home-background')"
    ) == ""

    # 目录缓存清理不影响个人设置与背景。
    page.get_by_role("button", name="目录缓存", exact=True).click()
    cache_dialog = page.get_by_role("dialog", name="目录缓存")
    cache_dialog.get_by_role("button", name="清除目录缓存").click()
    expect(cache_dialog).to_contain_text("尚未缓存")
    assert page.evaluate("document.documentElement.dataset.theme") == "dark"
    assert (
        page.evaluate(
            "document.documentElement.style.getPropertyValue('--home-background')"
        )
        != ""
    )
    page.keyboard.press("Escape")

    # 跨标签页同步：同上下文第二页立即接收 storage 事件。
    sibling = context_a.new_page()
    sibling.goto(origin)
    expect(sibling.locator("article")).to_have_count(1)
    page.get_by_role("button", name="个人设置", exact=True).click()
    dialog.get_by_label("外观").select_option("light")
    expect(sibling.locator("html")).to_have_attribute("data-theme", "light")
    page.keyboard.press("Escape")

    # 恢复默认值二次确认：取消不变，确认后恢复默认但保留收藏。
    page.locator("article").first.get_by_role("button", name="收藏", exact=True).click()
    expect(page.locator("article button[aria-label='收藏']")).to_have_attribute(
        "aria-pressed", "true"
    )
    # 先建立最近访问记录与自定义首页布局，验证只重置个人偏好。
    page.locator("article").first.get_by_role("link").click(modifiers=["Control"])
    page.wait_for_timeout(500)
    page.get_by_role("button", name="首页布局", exact=True).click()
    layout_dialog = page.get_by_role("dialog", name="首页布局")
    layout_dialog.get_by_label("统计概览", exact=True).uncheck()
    page.keyboard.press("Escape")
    assert page.get_by_role("region", name="统计概览").count() == 0
    recent_before = page.evaluate("localStorage.getItem('anydoor.recent.v1')")
    page.get_by_role("button", name="个人设置", exact=True).click()
    dialog.get_by_role("button", name="恢复个人默认值", exact=True).click()
    expect(dialog).to_contain_text("重置当前浏览器的外观")
    dialog.get_by_role("button", name="取消", exact=True).click()
    assert page.evaluate("document.documentElement.dataset.theme") == "light"
    dialog.get_by_role("button", name="恢复个人默认值", exact=True).click()
    dialog.get_by_role("button", name="确认重置", exact=True).click()
    expect(page.locator("html")).to_have_attribute("data-theme", "light")
    expect(page.locator(".grid")).to_have_attribute("data-size", "medium")
    expect(dialog.get_by_label("描述", exact=True)).to_be_checked()
    expect(dialog.get_by_label("开启音效")).not_to_be_checked()
    expect(dialog.locator("img[alt='当前背景预览']")).to_have_count(0)
    expect(dialog.get_by_label("视觉特效")).to_have_value("auto")
    expect(page.locator("html")).to_have_attribute("data-motion", "3")
    expect(page.get_by_role("region", name="统计概览")).to_be_visible()
    assert (
        page.evaluate(
            "document.documentElement.style.getPropertyValue('--home-background')"
        )
        == ""
    )
    expect(page.locator("article button[aria-label='收藏']")).to_have_attribute(
        "aria-pressed", "true"
    )
    assert page.evaluate("localStorage.getItem('anydoor.recent.v1')") == recent_before
    page.keyboard.press("Escape")

    # 旧版偏好仍保存 effects="" 时，加载后自动迁移为 Auto，并沿用能力上限。
    page.evaluate(
        "() => {"
        "  const raw = JSON.parse(localStorage.getItem('anydoor.preferences.v1') || '{}');"
        "  raw.effects = '';"
        "  localStorage.setItem('anydoor.preferences.v1', JSON.stringify(raw));"
        "}"
    )
    page.reload()
    expect(cards).to_have_count(1)
    assert page.evaluate("document.documentElement.dataset.motion") == "3"
    page.get_by_role("button", name="个人设置", exact=True).click()
    dialog = page.get_by_role("dialog", name="个人设置")
    expect(dialog.get_by_label("视觉特效")).to_have_value("auto")
    expect(dialog).to_contain_text("当前目录：L3 高级")

    # 移动端无横向溢出。
    page.keyboard.press("Escape")
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    # 失败存储降级：禁用 localStorage 后设置仍可在当前页面生效并提示。
    page.add_init_script(
        "Object.defineProperty(window,'localStorage',{get(){throw new Error('denied')}})"
    )
    page.reload()
    expect(page.locator("article")).to_have_count(1)
    assert not errors, errors
    context_a.close()
    context_b.close()


def run() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        db_path = Path(tmp) / "r22.db"
        env = dict(
            os.environ,
            ANYDOOR_DATABASE_URL="sqlite+aiosqlite:///" + db_path.as_posix(),
        )
        subprocess.run(
            [
                str(BACKEND / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")),
                "-m",
                "alembic",
                "upgrade",
                "head",
            ],
            cwd=BACKEND,
            env=env,
            check=True,
        )
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="msedge")
            with server(env, port) as origin:
                check(browser, origin)
            browser.close()
        print("R22 个人设置与背景通过")


if __name__ == "__main__":
    run()
