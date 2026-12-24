"""R21 全局设置、独立版本、多窗口同步与访问间隔的隔离浏览器验收。"""

import json
import os
import socket
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.request import Request, urlopen
from uuid import uuid4

from playwright.sync_api import Browser, expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"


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
    for index in range(12):
        site = api(
            origin,
            "POST",
            "websites",
            {
                "url": f"https://r21-{index}.example.com",
                "name": f"设置站点{index}",
                "description": f"描述{index}",
                "owner": "维护人",
                "category_id": default,
            },
        )["data"]["id"]
        api(origin, "POST", f"websites/{site}/visit", None)
    return default, site


def check(browser: Browser, origin: str) -> None:
    default, site = seed(origin)
    primary = browser.new_context(viewport={"width": 1440, "height": 900})
    secondary = browser.new_context(viewport={"width": 390, "height": 844})
    page = primary.new_page()
    peer = secondary.new_page()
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
    page.goto(origin)
    peer.goto(origin)
    expect(page.locator("article").first).to_be_visible()
    expect(peer.locator("article").first).to_be_visible()
    expect(page.locator("header strong.brand")).to_have_text("AnyDoor")
    expect(page).to_have_title("任意门 · AnyDoor")
    assert page.locator(".site-footer").count() == 0

    # 初始热门默认前 10；保存前取消不改共享配置。
    page.get_by_role("button", name="全局设置", exact=True).click()
    dialog = page.get_by_role("dialog", name="全局设置")
    expect(dialog.get_by_label("中文名称")).to_have_value("任意门")
    expect(dialog.get_by_label("英文名称")).to_have_value("AnyDoor")
    expect(dialog.get_by_label("网站描述")).to_have_value("团队内部网站导航")
    expect(dialog.get_by_label("页脚信息")).to_have_value("")
    expect(dialog.get_by_label("团队热门数量")).to_have_value("10")
    expect(dialog.get_by_label("访问去重间隔（秒）")).to_have_value("30")
    expect(dialog.get_by_label("回收站保留天数")).to_have_value("7")
    dialog.get_by_label("中文名称").fill("取消的草稿")
    dialog.get_by_role("button", name="取消", exact=True).click()
    assert api(origin, "GET", "settings")["data"]["settings"]["name"] == "任意门"
    assert api(origin, "GET", "settings")["data"]["version"] == 1

    # 保存前展示全员影响预览，确认后才写入并同步到另一浏览器。
    page.get_by_role("button", name="全局设置", exact=True).click()
    dialog = page.get_by_role("dialog", name="全局设置")
    dialog.get_by_label("中文名称").fill("团队导航")
    dialog.get_by_label("英文名称").fill("TeamDoor")
    dialog.get_by_label("网站描述").fill("团队共享入口")
    dialog.get_by_label("页脚信息").fill("内部使用 · 2026")
    dialog.get_by_label("团队热门数量").fill("5")
    dialog.get_by_label("访问去重间隔（秒）").fill("5")
    dialog.get_by_role("button", name="保存设置", exact=True).click()
    preview = dialog.inner_text()
    assert "以下变更将影响所有成员" in preview
    assert "团队热门数量：10 → 5" in preview
    assert "访问去重间隔（秒）：30 → 5" in preview
    dialog.get_by_role("button", name="确认全员生效", exact=True).click()
    expect(page.locator("header strong.brand")).to_have_text("TeamDoor")
    expect(page).to_have_title("团队导航 · TeamDoor")
    expect(page.locator(".site-footer")).to_have_text("内部使用 · 2026")
    stored = api(origin, "GET", "settings")["data"]
    assert stored["version"] == 2
    assert stored["settings"]["name"] == "团队导航"
    assert stored["settings"]["popular_limit"] == 5

    # 另一浏览器无需刷新，通过 SSE 同步标题、品牌和页脚。
    expect(peer.locator("header strong.brand")).to_have_text("TeamDoor", timeout=8000)
    expect(peer).to_have_title("团队导航 · TeamDoor")
    expect(peer.locator(".site-footer")).to_have_text("内部使用 · 2026")
    # 首页团队热门最多 5 个，独立榜单标题也显示 5。
    popular = peer.get_by_role("region", name="团队热门")
    expect(popular.locator("li")).to_have_count(5)
    peer.get_by_role("button", name="团队热门", exact=True).click()
    expect(peer.locator("section[aria-label='团队热门'] b")).to_contain_text("前 5 名")
    assert peer.locator("section[aria-label='团队热门'] li").count() <= 5

    # 全局设置冲突：甲保留草稿，乙先保存，甲看到最新差异且不能覆盖。
    page.get_by_role("button", name="全局设置", exact=True).click()
    dialog = page.get_by_role("dialog", name="全局设置")
    expect(dialog.get_by_label("中文名称")).to_have_value("团队导航")
    dialog.get_by_label("中文名称").fill("甲的草稿")
    stored = api(origin, "GET", "settings")["data"]
    api(
        origin,
        "PUT",
        "settings",
        {
            "version": stored["version"],
            "settings": {**stored["settings"], "english_name": "PeerDoor"},
            "confirm_shorter_retention": False,
        },
    )
    conflict = dialog.get_by_role("region", name="全局设置版本冲突")
    expect(conflict).to_be_visible()
    expect(conflict).to_contain_text("其他成员已更新设置")
    expect(conflict).to_contain_text("英文名称：最新为 PeerDoor")
    expect(dialog.get_by_label("中文名称")).to_have_value("甲的草稿")
    expect(dialog.get_by_role("button", name="保存设置", exact=True)).to_be_disabled()
    conflict.get_by_role("button", name="放弃草稿并载入最新值").click()
    expect(dialog.get_by_label("英文名称")).to_have_value("PeerDoor")
    dialog.get_by_role("button", name="取消", exact=True).click()

    # 缩短回收站保留期必须额外确认。
    page.get_by_role("button", name="全局设置", exact=True).click()
    dialog = page.get_by_role("dialog", name="全局设置")
    dialog.get_by_label("回收站保留天数").fill("3")
    dialog.get_by_role("button", name="保存设置", exact=True).click()
    expect(dialog).to_contain_text("缩短保留期可能使回收站内的网站立即到期")
    confirm = dialog.get_by_role("button", name="确认全员生效", exact=True)
    expect(confirm).to_be_disabled()
    dialog.get_by_label("我了解缩短保留期", exact=False).check()
    expect(confirm).to_be_enabled()
    dialog.get_by_role("button", name="返回修改", exact=True).click()
    dialog.get_by_role("button", name="取消", exact=True).click()
    assert api(origin, "GET", "settings")["data"]["settings"]["retention_days"] == 7

    # 预览恢复默认值并提交；全局恢复默认不删除收藏与访问记录。
    page.locator("article").first.get_by_role("button", name="收藏", exact=True).click()
    recent_before = page.evaluate("localStorage.getItem('anydoor.recent.v1')")
    page.get_by_role("button", name="全局设置", exact=True).click()
    dialog = page.get_by_role("dialog", name="全局设置")
    dialog.get_by_role("button", name="预览恢复默认值", exact=True).click()
    expect(dialog).to_contain_text("团队热门数量：5 → 10")
    expect(dialog).to_contain_text("页脚信息：内部使用 · 2026 → （空）")
    dialog.get_by_role("button", name="确认全员生效", exact=True).click()
    expect(page.locator("header strong.brand")).to_have_text("AnyDoor")
    expect(page.locator(".site-footer")).to_have_count(0)
    assert api(origin, "GET", "settings")["data"]["settings"]["popular_limit"] == 10
    expect(page.locator("article button[aria-label='收藏']").first).to_have_attribute(
        "aria-pressed", "true"
    )
    assert page.evaluate("localStorage.getItem('anydoor.recent.v1')") == recent_before

    # 访问去重间隔生效：5 秒内连续打开同一网站只发送一次访问。
    stored = api(origin, "GET", "settings")["data"]
    api(
        origin,
        "PUT",
        "settings",
        {
            "version": stored["version"],
            "settings": {**stored["settings"], "visit_interval": 5},
            "confirm_shorter_retention": False,
        },
    )
    page.wait_for_timeout(1000)
    page.route("**/*.example.com/**", lambda route: route.fulfill(body="ok"))
    visits: list[str] = []
    page.on("request", lambda request: visits.append(request.url) if "/visit" in request.url else None)
    page.locator("article").first.get_by_role("link").first.click(modifiers=["Control"])
    page.wait_for_timeout(700)
    page.locator("article").first.get_by_role("link").first.click(modifiers=["Control"])
    page.wait_for_timeout(700)
    assert len(visits) == 1, visits

    # 移动端无横向溢出，设置对话框保持可操作。
    peer.set_viewport_size({"width": 390, "height": 844})
    assert peer.evaluate("document.documentElement.scrollWidth <= innerWidth")
    peer.get_by_role("button", name="全局设置", exact=True).click()
    peer_dialog = peer.get_by_role("dialog", name="全局设置")
    expect(peer_dialog).to_be_visible()
    assert peer_dialog.evaluate("el=>el.scrollWidth <= el.clientWidth")
    peer.keyboard.press("Escape")

    assert not errors, errors
    primary.close()
    secondary.close()


def run() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        db_path = Path(tmp) / "r21.db"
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
        print("R21 全局设置与同步通过")


if __name__ == "__main__":
    run()
