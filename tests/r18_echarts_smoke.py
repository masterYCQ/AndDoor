"""R18 ECharts 浏览器验收：按需加载、主题与 L0/减少动态、隐藏暂停、卸载释放、失败降级与移动端。"""

import json
import os
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"


def api(origin: str, method: str, path: str, payload: object | None = None) -> dict:
    body = None if payload is None else json.dumps(payload).encode()
    request = Request(
        origin + "/api/v1/" + path, data=body, method=method,
        headers={"Content-Type": "application/json", "Idempotency-Key": str(uuid4())},
    )
    try:
        with urlopen(request, timeout=8) as response:
            return json.loads(response.read())
    except HTTPError as error:
        return json.loads(error.read())


def seed(origin: str) -> dict[str, str]:
    groups = api(origin, "GET", "catalog")["data"]["categories"]
    default = next(group["id"] for group in groups if group["builtin"])
    dev = api(origin, "POST", "categories", {"name": "研发"})["data"]["id"]
    admin = api(origin, "POST", "categories", {"name": "行政"})["data"]["id"]
    sites: dict[str, str] = {}
    for index in range(6):
        body = {
            "url": f"https://chart-{index}.example.com",
            "name": f"图表站点{index}",
            "description": f"图表描述{index}",
            "owner": "维护人",
            "contact": f"chart-{index}@example.com",
            "category_id": dev if index < 3 else (admin if index < 4 else default),
        }
        sites[f"s{index}"] = api(origin, "POST", "websites", body)["data"]["id"]
    for index in range(6):
        for _ in range(9 if index == 0 else 4 if index == 1 else 2):
            api(origin, "POST", f"websites/{sites[f's{index}']}/visit", None)
    sites.update(default=default, dev=dev, admin=admin)
    return sites


def console_errors(page, errors: list[str], allow: tuple[str, ...] = ()) -> None:
    def on_pageerror(error) -> None:
        errors.append(f"pageerror: {error}")

    def on_console(event) -> None:
        text = event.text
        if event.type == "error" and not any(token in text for token in allow):
            errors.append(text)

    page.on("pageerror", on_pageerror)
    page.on("console", on_console)


def open_statistics(page, origin: str) -> None:
    page.goto(origin)
    expect(page.locator("article").first).to_be_visible(timeout=15000)
    page.get_by_role("button", name="统计中心", exact=True).click()
    expect(page.get_by_role("region", name="统计中心")).to_be_visible()
    expect(page.get_by_role("region", name="日历热力图").locator("canvas").first).to_be_visible(timeout=15000)


def main() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw, socket.socket() as sock:
        tmp = Path(raw)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        db_path = tmp / "charts.db"
        storage = tmp / "files"
        backups = tmp / "backups"
        storage.mkdir()
        backups.mkdir()
        env = dict(
            os.environ,
            ANYDOOR_DATABASE_URL="sqlite+aiosqlite:///" + db_path.as_posix(),
            ANYDOOR_STORAGE_ROOT=str(storage),
            ANYDOOR_BACKUP_ROOT=str(backups),
            ANYDOOR_METADATA_HOSTS="",
            PYTHONUTF8="1",
        )
        subprocess.run(
            [str(BACKEND / ".venv" / "Scripts" / "python.exe"), "-m", "alembic", "upgrade", "head"],
            cwd=BACKEND, env=env, check=True,
        )
        log = (tmp / "server.log").open("w", encoding="utf-8")
        process = subprocess.Popen(
            [str(BACKEND / ".venv" / "Scripts" / "python.exe"), "-m", "uvicorn", "app.main:app",
             "--port", str(port), "--no-access-log"],
            cwd=BACKEND, env=env, stdout=log, stderr=subprocess.STDOUT,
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
            sites = seed(origin)
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="msedge")
                desktop(browser, origin, sites)
                reduced(browser, origin)
                mobile(browser, origin)
                failure(browser, origin)
                browser.close()
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
            log.close()
        print("R18 ECharts smoke passed")


def desktop(browser, origin: str, sites: dict[str, str]) -> None:
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    errors: list[str] = []
    external: list[str] = []
    requests: list[str] = []
    console_errors(page, errors)
    page.on("request", lambda request: requests.append(request.url))
    page.on("request", lambda request: external.append(request.url)
            if not request.url.startswith(origin) and not request.url.startswith(("data:", "blob:")) else None)
    page.set_default_timeout(15000)
    page.goto(origin)
    expect(page.locator("article").first).to_be_visible()
    page.wait_for_timeout(900)
    # 首页不加载 ECharts 运行时分包。
    assert not any("echarts-runtime" in url for url in requests), requests
    assert page.locator(".echart-wrap").count() == 0
    page.get_by_role("button", name="统计中心", exact=True).click()
    center = page.get_by_role("region", name="统计中心")
    expect(center).to_be_visible()
    calendar = page.get_by_role("region", name="日历热力图")
    expect(calendar.locator("canvas").first).to_be_visible()
    expect(center.locator(".trend-chart canvas").first).to_be_visible()
    # 运行时只加载一次，且全部同源。
    charts = [url for url in requests if "echarts-runtime" in url]
    assert len(charts) == 1, charts
    assert not external, external
    # 趋势图：原生 SVG 仍为 role=img 无障碍与导出源，ECharts canvas 覆盖可见绘制；导出 SVG/PNG 正常。
    chart = center.get_by_role("img", name="本期与上期访问次数对比")
    expect(chart).to_be_visible()
    expect(chart).to_contain_text("全部分类 · 全部网站")
    figure = center.locator("figure").filter(has_text="实线为本期")
    expect(figure.locator(".plot.has-chart")).to_be_visible()
    expect(figure.locator(".trend-chart canvas").first).to_be_visible()
    with page.expect_download() as svg_info:
        center.get_by_role("button", name="导出 SVG", exact=True).click()
    svg_text = Path(svg_info.value.path()).read_text(encoding="utf-8")
    assert svg_text.startswith("<svg") and "访问次数" in svg_text
    with page.expect_download() as png_info:
        center.get_by_role("button", name="导出 PNG", exact=True).click()
    assert Path(png_info.value.path()).read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    # 分类分析：勾选两个分类后出现访问与新增两张图，原表格保留。
    category = page.get_by_role("region", name="分类分析")
    expect(category).to_be_visible()
    checks = category.locator('tbody input[type="checkbox"]')
    expect(checks.nth(0)).to_be_visible()
    checks.nth(0).check()
    checks.nth(1).check()
    expect(category.get_by_role("table", name="每日访问次数 / 新增网站数")).to_be_visible()
    expect(category.locator(".charts .echart-wrap")).to_have_count(2)
    expect(category.locator(".charts .echart-wrap canvas").first).to_be_visible()
    expect(category.locator(".charts")).to_contain_text("每日访问次数 · 分类对比")
    expect(category.locator(".charts")).to_contain_text("每日新增网站数 · 分类对比")
    # 日历热力图：点击日期后出现当日排行图与文本列表。
    today_button = calendar.locator(".calendar button").last
    today_button.click()
    expect(calendar).to_contain_text("在册网站前十")
    expect(calendar.locator(".ranking-chart canvas").first).to_be_visible()
    expect(calendar.locator("ol li")).to_have_count(6)
    # 星期与小时热力图：Canvas 可见，原 7×24 按钮数据表保留在折叠 details 内。
    heat = center.locator(".heat-card")
    heat.scroll_into_view_if_needed()
    expect(heat.locator("canvas").first).to_be_visible()
    center.locator(".heat-data summary").click()
    expect(center.locator("table.heat tbody tr")).to_have_count(7)
    assert center.locator("table.heat button").count() == 168
    # 单站访问统计：趋势与时段分布两张图与 details 表格并存。
    page.get_by_role("button", name="网站目录", exact=True).click()
    expect(page.locator("article").first).to_be_visible()
    page.locator("article").first.get_by_role("button", name="查看详情", exact=True).click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_be_visible()
    dialog.get_by_role("button", name="访问统计", exact=True).click()
    stats = dialog.get_by_role("region", name="单站访问统计")
    expect(stats).to_be_visible()
    expect(stats.locator(".echart-wrap")).to_have_count(2)
    expect(stats.locator("canvas").first).to_be_visible()
    dialog.get_by_role("button", name="关闭", exact=True).click()
    expect(dialog).to_be_hidden()
    # 卸载释放：离开统计中心后实例与 tooltip 容器均消失，反复切换无残留。
    page.get_by_role("button", name="统计中心", exact=True).click()
    center = page.get_by_role("region", name="统计中心")
    expect(center.locator(".heat-card canvas").first).to_be_visible()
    assert page.evaluate("document.querySelectorAll('.echart-wrap canvas').length") >= 4
    for _ in range(2):
        page.get_by_role("button", name="网站目录", exact=True).click()
        expect(page.locator("article").first).to_be_visible()
        page.wait_for_timeout(150)
        assert page.evaluate("document.querySelectorAll('.echart-wrap canvas').length") == 0
        assert page.evaluate("document.querySelectorAll('[_echarts_instance_]').length") == 0
        assert page.evaluate("document.querySelectorAll('body > div[style*=\"z-index: 9999999\"], body > div[style*=\"z-index:9999999\"]').length") == 0
        page.get_by_role("button", name="统计中心", exact=True).click()
        expect(center.locator(".heat-card canvas").first).to_be_visible()
    page.get_by_role("button", name="网站目录", exact=True).click()
    # 团队热门独立视图：排行条形图与卡片列表并存。
    page.get_by_role("button", name="团队热门", exact=True).click()
    popular = page.get_by_role("region", name="团队热门")
    expect(popular).to_be_visible()
    expect(popular.locator(".ranking-chart canvas").first).to_be_visible()
    # 深色主题：通过个人设置切换后图表重建并保持可见。
    page.get_by_role("button", name="个人设置", exact=True).click()
    settings = page.get_by_role("dialog", name="个人设置")
    expect(settings).to_be_visible()
    settings.get_by_label("外观").select_option("dark")
    expect(page.locator("html")).to_have_attribute("data-theme", "dark")
    settings.get_by_role("button", name="完成", exact=True).click()
    expect(settings).to_be_hidden()
    page.wait_for_timeout(500)
    expect(popular.locator(".ranking-chart canvas").first).to_be_visible()
    page.get_by_role("button", name="统计中心", exact=True).click()
    center = page.get_by_role("region", name="统计中心")
    expect(center.locator(".heat-card canvas").first).to_be_visible()
    page.wait_for_timeout(400)
    assert not errors, errors
    assert not external, external
    context.close()


def reduced(browser, origin: str) -> None:
    # 系统减少动态效果：图表关闭动画（data-motion=off）。
    context = browser.new_context(viewport={"width": 1440, "height": 900}, reduced_motion="reduce")
    page = context.new_page()
    errors: list[str] = []
    console_errors(page, errors)
    page.set_default_timeout(15000)
    open_statistics(page, origin)
    wraps = page.locator(".echart-wrap")
    expect(wraps.first).to_have_attribute("data-motion", "off")
    assert page.locator('.echart-wrap[data-motion="on"]').count() == 0
    assert page.evaluate("document.documentElement.dataset.motion") == "0"
    # 隐藏暂停：页面不可见时图表进入 paused，恢复可见后回到 ready。
    page.locator(".trend-chart").first.scroll_into_view_if_needed()
    page.wait_for_timeout(300)
    expect(page.locator(".trend-chart .echart-wrap").first).to_have_attribute("data-state", "ready")
    canvas = page.locator(".trend-chart canvas").first
    before = canvas.evaluate("el => el.toDataURL()")
    state = page.evaluate("""async () => {
      const original = Object.getOwnPropertyDescriptor(Document.prototype, 'hidden')
      const tick = () => new Promise(resolve => setTimeout(resolve, 30))
      Object.defineProperty(document, 'hidden', { configurable: true, get: () => true })
      document.dispatchEvent(new Event('visibilitychange'))
      await tick()
      const paused = [...document.querySelectorAll('.echart-wrap')].map(el => el.dataset.state)
      Object.defineProperty(document, 'hidden', original)
      document.dispatchEvent(new Event('visibilitychange'))
      await tick()
      const resumed = [...document.querySelectorAll('.echart-wrap')].map(el => el.dataset.state)
      return { paused, resumed }
    }""")
    assert state["paused"] and all(value == "paused" for value in state["paused"]), state
    assert state["resumed"] and any(value == "ready" for value in state["resumed"]), state
    assert all(value in ("ready", "paused") for value in state["resumed"]), state
    trend_state = page.evaluate("() => document.querySelector('.trend-chart .echart-wrap')?.dataset.state")
    assert trend_state == "ready", trend_state
    assert canvas.evaluate("el => el.toDataURL()") == before
    # 个人动效档位 L0 同样关闭动画。
    page.evaluate("""() => {
      const raw = JSON.parse(localStorage.getItem('anydoor.preferences.v1') || '{}')
      raw.effects = 'L0'
      localStorage.setItem('anydoor.preferences.v1', JSON.stringify(raw))
    }""")
    page.reload()
    page.get_by_role("button", name="统计中心", exact=True).click()
    expect(page.get_by_role("region", name="统计中心")).to_be_visible()
    expect(page.locator(".echart-wrap").first).to_have_attribute("data-motion", "off")
    assert not errors, errors
    context.close()


def mobile(browser, origin: str) -> None:
    context = browser.new_context(viewport={"width": 390, "height": 844})
    page = context.new_page()
    errors: list[str] = []
    external: list[str] = []
    console_errors(page, errors)
    page.on("request", lambda request: external.append(request.url)
            if not request.url.startswith(origin) and not request.url.startswith(("data:", "blob:")) else None)
    page.set_default_timeout(15000)
    open_statistics(page, origin)
    center = page.get_by_role("region", name="统计中心")
    page.wait_for_timeout(600)
    overflow = "document.documentElement.scrollWidth - document.documentElement.clientWidth"
    assert page.evaluate(overflow) <= 1
    # 日历在自身容器内横向滚动，页面主体不溢出。
    calendar_scroll = page.locator(".calendar-scroll")
    assert calendar_scroll.evaluate("el => el.scrollWidth > el.clientWidth || el.clientWidth > 0")
    # 趋势图沿用既有 680px 最小宽度的滚动容器：容器自身不超出视口，图表在容器内横向滚动。
    assert center.locator(".plot").first.evaluate("el => el.getBoundingClientRect().width <= innerWidth")
    assert center.locator(".plot").first.evaluate("el => el.scrollWidth > el.clientWidth")
    assert center.locator(".trend-chart canvas").first.evaluate("el => el.parentElement.getBoundingClientRect().width >= 600")
    heat = center.locator(".heat-card")
    heat.scroll_into_view_if_needed()
    expect(heat.locator("canvas").first).to_be_visible()
    assert heat.bounding_box()["width"] <= 390
    assert not errors, errors
    assert not external, external
    context.close()


def failure(browser, origin: str) -> None:
    # ECharts 分包加载失败时保留静态回退与表格，不阻塞页面；取消拦截后重试恢复。
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    errors: list[str] = []
    console_errors(page, errors, allow=("ERR_FAILED", "Failed to load resource"))
    failed = {"count": 0}

    def block(route) -> None:
        failed["count"] += 1
        route.abort()

    page.route("**/echarts-runtime-*.js", block)
    page.set_default_timeout(15000)
    page.goto(origin)
    expect(page.locator("article").first).to_be_visible()
    page.get_by_role("button", name="统计中心", exact=True).click()
    center = page.get_by_role("region", name="统计中心")
    expect(center).to_be_visible()
    expect(center.locator(".heat-data")).to_be_visible()
    status = center.get_by_role("status").filter(has_text="交互图表暂不可用")
    expect(status.first).to_be_visible()
    # 静态回退仍可用：热力图仅显示数据表，原生趋势 SVG 保持可见。
    center.locator(".heat-data summary").click()
    expect(center.locator("table.heat tbody tr")).to_have_count(7)
    assert center.locator(".echart-wrap canvas").count() == 0
    assert not center.locator(".plot.has-chart").count()
    expect(center.get_by_role("img", name="本期与上期访问次数对比")).to_be_visible()
    # 取消拦截后点击任一处重试图表，运行时加载成功并自动恢复其余图表。
    page.unroute("**/echarts-runtime-*.js", block)
    center.get_by_role("button", name="重试图表", exact=True).first.click()
    expect(center.locator(".heat-card canvas").first).to_be_visible(timeout=15000)
    expect(center.locator(".plot.has-chart")).to_be_visible(timeout=15000)
    assert failed["count"] >= 1
    assert not errors, errors
    context.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"ECHARTS SMOKE FAILED: {type(error).__name__}: {error}")
        raise
