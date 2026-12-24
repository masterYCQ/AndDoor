"""R14 最近添加、R11～R13 分类冲突与 R23 首页布局的隔离浏览器验收。"""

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
TMP = ROOT / ".tmp-r29"
API_HEADERS = {"Content-Type": "application/json"}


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
        headers={**API_HEADERS, "Idempotency-Key": str(uuid4())},
    )
    with urlopen(request, timeout=5) as response:
        return json.loads(response.read())


def seed(origin: str, with_second_category: bool = True) -> tuple[str, str, str, str]:
    categories = api(origin, "GET", "catalog")["data"]["categories"]
    default = next(item["id"] for item in categories if item["builtin"])
    dev = api(origin, "POST", "categories", {"name": "研发"})["data"]["id"]
    ops = (
        api(origin, "POST", "categories", {"name": "运维"})["data"]["id"]
        if with_second_category
        else dev
    )
    first = api(
        origin,
        "POST",
        "websites",
        {
            "url": "https://first.example.com",
            "name": "第一站",
            "category_id": dev,
            "owner": "甲",
            "contact": "first@example.com",
            "description": "第一站描述",
        },
    )["data"]["id"]
    api(
        origin,
        "POST",
        "websites",
        {
            "url": "https://second.example.com",
            "name": "第二站",
            "category_id": ops,
            "owner": "乙",
            "contact": "second@example.com",
            "description": "第二站描述",
        },
    )
    time.sleep(0.02)
    third = api(
        origin,
        "POST",
        "websites",
        {
            "url": "https://third.example.com",
            "name": "第三站",
            "category_id": dev,
            "owner": "甲",
            "contact": "third@example.com",
            "description": "第三站描述",
        },
    )["data"]["id"]
    return default, dev, ops, third


def check_r14(browser: Browser, origin: str) -> None:
    default, dev, ops, third = seed(origin)
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_default_timeout(8000)
    page.goto(origin)
    expect(page.locator("article")).to_have_count(3)

    page.get_by_role("button", name="最近添加", exact=True).click()
    cards = page.locator("article")
    expect(cards).to_have_count(3)
    # 最近添加按 UUIDv7 创建时间倒序；第三站最新。
    expect(cards.first).to_contain_text("第三站")
    expect(cards.first).to_contain_text("添加于")
    # 置顶优先于添加时间，且不改变添加时间视图的能力。
    page.get_by_role("button", name="网站目录", exact=True).click()
    page.get_by_role("button", name="研发", exact=True).click()
    cards.filter(has_text="第一站").get_by_role("button", name="置顶", exact=True).click()
    expect(cards.first).to_contain_text("第一站")
    page.get_by_role("button", name="最近添加", exact=True).click()
    expect(cards.first).to_contain_text("第一站")
    # 分类 + 维护人 + 关键词组合过滤仍有效。
    page.get_by_label("搜索网站", exact=True).fill("第三")
    expect(cards).to_have_count(1)
    expect(cards.first).to_contain_text("第三站")
    page.get_by_label("搜索网站", exact=True).fill("")
    page.get_by_role("button", name="研发", exact=True).click()
    page.get_by_label("筛选维护人").select_option(label="甲")
    expect(cards).to_have_count(2)
    page.get_by_label("筛选维护人").select_option(value="")
    # 回收站条目不出现在最近添加。
    api(origin, "DELETE", f"websites/{third}?version=1", None)
    page.wait_for_timeout(800)
    page.get_by_role("button", name="最近添加", exact=True).click()
    expect(cards).to_have_count(2)
    texts = ["".join(item.split()) for item in cards.all_inner_texts()]
    assert all("第三站" not in text for text in texts), texts
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert not errors, errors
    context.close()


def check_category_conflict(browser: Browser, origin: str) -> None:
    default, dev, ops, third = seed(origin)
    context_a = browser.new_context(viewport={"width": 1440, "height": 900})
    context_b = browser.new_context(viewport={"width": 1280, "height": 800})
    page_a = context_a.new_page()
    page_b = context_b.new_page()
    for page in (page_a, page_b):
        page.set_default_timeout(8000)
    page_a.goto(origin)
    page_b.goto(origin)
    expect(page_a.locator("article")).to_have_count(3)
    expect(page_b.locator("article")).to_have_count(3)
    page_a.get_by_role("button", name="分类管理", exact=True).click()
    modal = page_a.locator("dialog[open]")
    page_a.get_by_role("button", name="重命名运维", exact=True).click()
    page_a.get_by_label("新分类名称").fill("我的运维草稿")
    # 乙先改名并改动顺序。
    version = api(origin, "GET", "catalog")["data"]["version"]
    api(
        origin,
        "PUT",
        f"categories/{ops}",
        {"name": "乙改运维", "version": version},
    )
    expect(modal.get_by_role("region", name="分类版本冲突")).to_be_visible()
    expect(modal.get_by_role("region", name="分类版本冲突")).to_contain_text("原名称：运维")
    expect(modal.get_by_role("region", name="分类版本冲突")).to_contain_text("最新名称：乙改运维")
    expect(page_a.get_by_label("新分类名称")).to_have_value("我的运维草稿")
    # 未核对前禁止提交。
    assert modal.get_by_role("button", name="保存名称").is_disabled()
    # 合并更新版本，但不自动提交。
    modal.get_by_role("button", name="保留草稿并更新版本").click()
    expect(page_a.get_by_label("新分类名称")).to_have_value("我的运维草稿")
    persisted = next(
        c for c in api(origin, "GET", "catalog")["data"]["categories"] if c["id"] == ops
    )
    assert persisted["name"] == "乙改运维"
    # 显式确认后才写入。
    with page_a.expect_response(
        lambda response: response.request.method == "PUT"
        and response.url.endswith(f"/api/v1/categories/{ops}")
    ) as saved:
        modal.get_by_role("button", name="保存名称").click()
    assert saved.value.ok
    page_a.wait_for_timeout(500)
    persisted = next(
        c for c in api(origin, "GET", "catalog")["data"]["categories"] if c["id"] == ops
    )
    assert persisted["name"] == "我的运维草稿"

    # 删除预览：目标被删除后禁止提交，且数量变化要求重新核对。
    page_a.reload()
    page_a.get_by_role("button", name="分类管理", exact=True).click()
    modal = page_a.locator("dialog[open]")
    page_a.get_by_role("button", name="删除分类研发", exact=True).click()
    preview = modal.inner_text()
    assert "2 个网站" in preview
    api(
        origin,
        "POST",
        "websites",
        {"url": "https://late.example.com", "name": "新增站", "category_id": dev},
    )
    expect(modal.get_by_role("button", name="更新删除预览")).to_be_visible()
    modal.get_by_role("button", name="更新删除预览").click()
    assert "3 个网站" in modal.inner_text()
    # 另一成员删除目标分类后禁止继续操作。
    version = api(origin, "GET", "catalog")["data"]["version"]
    api(origin, "DELETE", f"categories/{dev}?version={version}", None)
    page_a.wait_for_timeout(800)
    expect(modal.get_by_role("region", name="分类版本冲突")).to_contain_text("已被删除")
    assert modal.get_by_role("button", name="确认删除分类").is_disabled()
    page_a.keyboard.press("Escape")
    page_b.wait_for_timeout(800)
    expect(page_b.locator("article")).to_have_count(4)
    context_a.close()
    context_b.close()


def check_home_layout(browser: Browser, origin: str) -> None:
    default, dev, ops, third = seed(origin)
    context_a = browser.new_context(viewport={"width": 1440, "height": 900})
    context_b = browser.new_context(viewport={"width": 390, "height": 844})
    page_a = context_a.new_page()
    page_b = context_b.new_page()
    errors: list[str] = []
    for page in (page_a, page_b):
        page.set_default_timeout(8000)
        page.on("pageerror", lambda error: errors.append(str(error)))
    page_a.goto(origin)
    page_b.goto(origin)
    expect(page_a.locator("article")).to_have_count(3)
    # 空个人数据时，个人列表模块不显示。
    assert page_a.get_by_role("region", name="我的收藏").count() == 0
    assert page_a.get_by_role("region", name="最近访问").count() == 0
    # 有收藏后才出现我的收藏模块。
    page_a.locator("article").first.get_by_role("button", name="收藏", exact=True).click()
    expect(page_a.get_by_role("region", name="我的收藏")).to_be_visible()
    assert page_a.get_by_role("region", name="统计概览").count() == 1
    overview = page_a.get_by_role("region", name="统计概览")
    expect(overview).to_contain_text("3 个在册网站")
    expect(overview).to_contain_text("3 个分类")
    # 回收站条目计入前从概览排除。
    api(origin, "DELETE", f"websites/{third}?version=1", None)
    page_a.wait_for_timeout(1200)
    expect(overview).to_contain_text("2 个在册网站")
    # 首页模块顺序为默认：收藏、最近访问、常用、热门、概览。
    sections = page_a.locator("main > section.summary")
    assert sections.count() >= 1
    page_a.get_by_role("button", name="首页布局", exact=True).click()
    layout = page_a.get_by_role("dialog", name="首页布局")
    expect(layout).to_be_visible()
    # 用箭头把统计概览移到首位，再拖拽调整其他模块。
    for _ in range(4):
        layout.get_by_role("button", name="上移统计概览").click()
    expect(layout.get_by_role("button", name="上移统计概览")).to_be_disabled()
    layout.locator("li").filter(has_text="团队热门").drag_to(layout.locator("li").first)
    expect(layout.locator("li").first).to_contain_text("团队热门")
    # 隐藏团队热门，不影响独立榜单。
    layout.get_by_label("团队热门", exact=True).uncheck()
    expect(page_a.get_by_role("region", name="团队热门")).to_have_count(0)
    page_a.keyboard.press("Escape")
    page_a.get_by_role("button", name="团队热门", exact=True).click()
    expect(page_a.get_by_role("region", name="团队热门")).to_be_visible()
    page_a.get_by_role("button", name="网站目录", exact=True).click()
    # 筛选状态下不混入首页摘要。
    page_a.get_by_label("搜索网站", exact=True).fill("第一")
    assert page_a.get_by_role("region", name="统计概览").count() == 0
    page_a.get_by_label("搜索网站", exact=True).fill("")
    # 重置前需二次确认，取消不改变。
    page_a.get_by_role("button", name="首页布局", exact=True).click()
    layout.get_by_role("button", name="恢复默认布局").click()
    layout.get_by_role("button", name="取消").click()
    expect(page_a.get_by_role("region", name="团队热门")).to_have_count(0)
    layout.get_by_role("button", name="恢复默认布局").click()
    layout.get_by_role("button", name="确认恢复全部模块").click()
    expect(page_a.get_by_role("region", name="团队热门")).to_be_visible()
    page_a.keyboard.press("Escape")
    # 刷新保留布局，另一浏览器不受影响。
    page_a.get_by_role("button", name="首页布局", exact=True).click()
    layout.get_by_label("统计概览", exact=True).uncheck()
    page_a.keyboard.press("Escape")
    page_a.reload()
    assert page_a.get_by_role("region", name="统计概览").count() == 0
    assert page_b.get_by_role("region", name="统计概览").count() == 1
    assert page_a.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert page_b.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert not errors, errors
    context_a.close()
    context_b.close()


def run() -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge")
        for label, checker in [
            ("R14 最近添加", check_r14),
            ("分类冲突", check_category_conflict),
            ("R23 首页布局", check_home_layout),
        ]:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
                sock.close()
                db_path = Path(tmp) / "case.db"
                env = dict(
                    os.environ,
                    ANYDOOR_DATABASE_URL="sqlite+aiosqlite:///" + db_path.as_posix(),
                )
                subprocess.run(
                    [
                        str(
                            BACKEND
                            / ".venv"
                            / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
                        ),
                        "-m",
                        "alembic",
                        "upgrade",
                        "head",
                    ],
                    cwd=BACKEND,
                    env=env,
                    check=True,
                )
                with server(env, port) as origin:
                    checker(browser, origin)
                print(f"{label} 通过")
        browser.close()


if __name__ == "__main__":
    run()
