"""R08 单个添加与批量粘贴自动获取名称、描述和图标（隔离临时库 + 本地替身元数据 HTTP 服务）。"""

import io
import json
import os
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from PIL import Image
from playwright.sync_api import Browser, Page, expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
HOST_MAP = {"portal.test": "127.0.0.1", "slow.test": "127.0.0.1", "offline.test": "127.0.0.1"}


def png_bytes(size: tuple[int, int] = (32, 32), color: tuple[int, int, int] = (20, 120, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


ICON_PNG = png_bytes()
ICON_WIKI = png_bytes(color=(220, 110, 20))
DELAY_FLAG = {"slow": True}


class PageHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        route = self.path.split("?", 1)[0]
        if route == "/portal":
            body = (
                b"<html><head><meta property='og:site_name' content='Portal One'>"
                b"<meta name='description' content='Portal Desc'>"
                b"<link rel='icon' href='/icon.png'></head><body></body></html>"
            )
            kind, payload = "text/html; charset=utf-8", body
        elif route == "/wiki":
            body = (
                b"<html><head><title>Wiki Home</title>"
                b"<meta name='description' content='Wiki Desc'>"
                b"<link rel='icon' href='/wiki.png'></head></html>"
            )
            kind, payload = "text/html; charset=utf-8", body
        elif route == "/partial":
            payload = b"<html><head><title>Partial Name</title></head></html>"
            kind = "text/html; charset=utf-8"
        elif route == "/icon.png":
            kind, payload = "image/png", ICON_PNG
        elif route == "/wiki.png":
            kind, payload = "image/png", ICON_WIKI
        elif route == "/slow":
            if DELAY_FLAG["slow"]:
                time.sleep(2.0)
            payload = (
                b"<html><head><title>Slow Stale Title</title>"
                b"<meta name='description' content='Slow Stale Desc'></head></html>"
            )
            kind = "text/html; charset=utf-8"
        elif route == "/delayed-portal":
            if DELAY_FLAG["slow"]:
                time.sleep(2.0)
            payload = (
                b"<html><head><title>Delayed Old Title</title>"
                b"<meta name='description' content='Delayed Old Desc'></head></html>"
            )
            kind = "text/html; charset=utf-8"
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args: object) -> None:
        pass


@contextmanager
def metadata_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), PageHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


@contextmanager
def app_server(env: dict[str, str], port: int, tmp_path: Path):
    launcher = tmp_path / "r08_launcher.py"
    launcher.write_text(
        "\n".join(
            [
                "import sys",
                "from pathlib import Path",
                f"sys.path.insert(0, {str(BACKEND)!r})",
                "import uvicorn",
                "from app.services import metadata",
                f"_ALLOWED = {HOST_MAP!r}",
                "async def _fake_resolve(host: str, port: int) -> str:",
                "    if host in _ALLOWED:",
                "        return _ALLOWED[host]",
                "    raise ValueError(metadata._ERROR)",
                "metadata._resolve = _fake_resolve",
                "from app.main import app",
                "if __name__ == '__main__':",
                "    uvicorn.run(app, host='127.0.0.1', port=int(sys.argv[1]), access_log=False, log_level='warning')",
            ]
        ),
        encoding="utf-8",
    )
    executable = BACKEND / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    process = subprocess.Popen(
        [str(executable), str(launcher), str(port)],
        cwd=BACKEND,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(150):
            if process.poll() is not None:
                raise RuntimeError("服务提前退出")
            try:
                with __import__("urllib.request").request.urlopen(url + "/api/v1/catalog", timeout=1) as response:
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


def track(page: Page, errors: list[str]) -> None:
    page.set_default_timeout(10000)
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on(
        "console",
        lambda event: errors.append(event.text)
        if event.type == "error" and all(code not in event.text for code in ("409", "404", "503", "ERR_FAILED", "ERR_ABORTED"))
        else None,
    )


def db_rows(db_path: Path, names: tuple[str, ...]) -> dict[str, tuple]:
    with sqlite3.connect(db_path) as db:
        marks = ",".join("?" for _ in names)
        rows = db.execute(
            f"SELECT name, description, icon, manual_name, manual_description FROM websites WHERE name IN ({marks})",
            names,
        ).fetchall()
    return {row[0]: row for row in rows}


def path_url(raw: str, path: str, query: str = "") -> str:
    parts = urlsplit(raw)
    return urlunsplit((parts.scheme, parts.netloc, path, query, ""))


def test_single_add_flow(browser: Browser, origin: str, portal: str, partial: str, offline: str, slow: str, delayed: str, errors: list[str], db_path: Path) -> None:
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    track(page, errors)
    external: list[str] = []
    page.on(
        "request",
        lambda request: external.append(request.url)
        if not request.url.startswith(origin)
        and not request.url.startswith("data:")
        and not request.url.startswith("blob:")
        else None,
    )
    inspect_requests: list[str] = []
    inspect_aborted: list[str] = []
    page.on("request", lambda request: inspect_requests.append(request.url) if request.url.endswith("/websites/inspect") else None)
    page.on("requestfailed", lambda request: inspect_aborted.append(f"{request.url} {request.failure}")
            if request.url.endswith("/websites/inspect") else None)
    page.goto(origin)
    expect(page.locator("section.grid article")).to_have_count(0)

    # 1) 单个添加：400ms 防抖后自动填充名称、描述和图标预览，随后成员改名保存。
    page.get_by_role("button", name="添加网站", exact=True).click()
    dialog = page.get_by_role("dialog", name="添加网站")
    start = time.monotonic()
    dialog.get_by_label("网址", exact=True).fill(portal)
    expect(dialog.get_by_label("网站名称")).to_have_value("Portal One", timeout=10000)
    assert time.monotonic() - start >= 0.35
    expect(dialog.get_by_label("描述", exact=True)).to_have_value("Portal Desc")
    expect(dialog.get_by_alt_text("自动获取的网站图标")).to_be_visible()
    dialog.get_by_label("网站名称").fill("Portal 自定义")
    dialog.get_by_label("描述", exact=True).fill("成员自定义描述")
    dialog.get_by_role("button", name="确认", exact=True).click()
    expect(dialog).to_be_hidden()
    expect(page.locator("section.grid article", has_text="Portal 自定义")).to_be_visible()
    rows = db_rows(db_path, ("Portal 自定义",))
    row = rows["Portal 自定义"]
    assert row[1] == "成员自定义描述"
    assert row[2].startswith("data:image/png;base64,")
    assert (row[3], row[4]) == (1, 1)

    # 2) 切换网址时撤掉上一网址自动填入且未被改写的名称与描述，并取消前序请求。
    page.get_by_role("button", name="添加网站", exact=True).click()
    dialog = page.get_by_role("dialog", name="添加网站")
    dialog.get_by_label("网址", exact=True).fill(portal)
    expect(dialog.get_by_label("网站名称")).to_have_value("Portal One")
    dialog.get_by_label("网址", exact=True).fill(delayed)
    expect(dialog.get_by_label("网站名称")).to_have_value("")
    expect(dialog.get_by_label("描述", exact=True)).to_have_value("")
    expect(dialog.get_by_alt_text("自动获取的网站图标")).to_have_count(0)
    # 仅填名称时不覆盖成员手填内容；等待慢请求返回后仍保留手填值。
    dialog.get_by_label("网站名称").fill("成员先填名称")
    expect(dialog.get_by_label("网站名称")).to_have_value("成员先填名称")
    dialog.get_by_label("描述", exact=True).fill("成员先填描述")
    page.wait_for_timeout(2600)
    expect(dialog.get_by_label("网站名称")).to_have_value("成员先填名称")
    expect(dialog.get_by_label("描述", exact=True)).to_have_value("成员先填描述")
    dialog.get_by_role("button", name="关闭", exact=True).click()
    expect(dialog).to_be_hidden()

    # 3) 部分可用（仅名称）：描述留空仍可保存。
    page.get_by_role("button", name="添加网站", exact=True).click()
    dialog = page.get_by_role("dialog", name="添加网站")
    dialog.get_by_label("网址", exact=True).fill(partial)
    expect(dialog.get_by_label("网站名称")).to_have_value("Partial Name")
    expect(dialog.get_by_label("描述", exact=True)).to_have_value("")
    expect(dialog.locator("p", has_text="已自动生成网站图标")).to_have_count(1)
    expect(dialog.locator(".badge")).to_have_count(1)
    expect(dialog.locator(".badge")).to_have_attribute("data-fallback-icon", "initial")
    assert dialog.locator(".badge").inner_text().strip() == "P"
    assert dialog.get_by_alt_text("自动获取的网站图标").count() == 0
    dialog.get_by_role("button", name="确认", exact=True).click()
    expect(dialog).to_be_hidden()
    partial_row = db_rows(db_path, ("Partial Name",))["Partial Name"]
    assert partial_row[1] == "" and partial_row[2] == "" and (partial_row[3], partial_row[4]) == (0, 0)
    partial_card = page.locator("section.grid article", has_text="Partial Name")
    expect(partial_card.locator(".badge")).to_have_attribute("data-fallback-icon", "initial")
    assert partial_card.locator(".badge").inner_text().strip() == "P"
    assert partial_card.locator(".badge img").count() == 0

    # 4) 仅输入不可达网址：提示访问异常，名称回退为 IP/主机+端口，可手动补充后保存。
    page.get_by_role("button", name="添加网站", exact=True).click()
    dialog = page.get_by_role("dialog", name="添加网站")
    dialog.get_by_label("网址", exact=True).fill(offline)
    expect(dialog.get_by_role("status")).to_contain_text("访问异常，无法自动获取网站信息，可手动填写后保存。")
    fallback = offline.split("://", 1)[1].split("/", 1)[0]
    expect(dialog.get_by_label("网站名称")).to_have_value(fallback)
    expect(dialog.get_by_role("status")).to_contain_text("访问异常")
    expect(dialog.locator("p", has_text="已自动生成网站图标")).to_have_count(1)
    expect(dialog.locator(".badge")).to_have_count(1)
    assert dialog.locator(".badge").inner_text().strip() == "O"
    assert dialog.get_by_alt_text("自动获取的网站图标").count() == 0
    dialog.get_by_role("button", name="确认", exact=True).click()
    expect(dialog).to_be_hidden()
    offline_row = db_rows(db_path, (fallback,))[fallback]
    assert offline_row[1] == "" and offline_row[2] == "" and (offline_row[3], offline_row[4]) == (0, 0)
    offline_card = page.locator("section.grid article", has_text=fallback)
    expect(offline_card.locator(".badge")).to_have_attribute("data-fallback-icon", "initial")
    assert offline_card.locator(".badge").inner_text().strip() == "O"
    assert offline_card.locator(".badge img").count() == 0
    # 使用独立 IP:端口 测试解析回退（端口保留）。
    page.get_by_role("button", name="添加网站", exact=True).click()
    dialog = page.get_by_role("dialog", name="添加网站")
    dialog.get_by_label("网址", exact=True).fill("http://192.0.2.8:8443/")
    expect(dialog.get_by_label("网站名称")).to_have_value("192.0.2.8:8443")
    expect(dialog.get_by_role("status")).to_contain_text("访问异常")
    expect(dialog.locator("p", has_text="已自动生成网站图标")).to_have_count(1)
    expect(dialog.locator(".badge")).to_have_count(1)
    assert dialog.locator(".badge").inner_text().strip() == "1"
    dialog.get_by_role("button", name="关闭", exact=True).click()

    # 5) 关闭弹窗会取消尚未返回的 inspect 请求，不把旧结果写回。
    DELAY_FLAG["slow"] = True
    page.get_by_role("button", name="添加网站", exact=True).click()
    dialog = page.get_by_role("dialog", name="添加网站")
    aborted_before = len(inspect_aborted)
    dialog.get_by_label("网址", exact=True).fill(slow)
    with page.expect_request("**/api/v1/websites/inspect") as pending_request:
        page.wait_for_timeout(700)
    dialog.get_by_role("button", name="关闭", exact=True).click()
    expect(dialog).to_be_hidden()
    page.wait_for_timeout(300)
    assert pending_request.value.method == "POST"
    assert len(inspect_aborted) > aborted_before, inspect_aborted
    # 重新打开添加表单：不残留上次的慢请求结果或图标。
    page.get_by_role("button", name="添加网站", exact=True).click()
    dialog = page.get_by_role("dialog", name="添加网站")
    expect(dialog.get_by_label("网站名称")).to_have_value("")
    expect(dialog.get_by_label("描述", exact=True)).to_have_value("")
    expect(dialog.get_by_alt_text("自动获取的网站图标")).to_have_count(0)
    expect(dialog.locator("p", has_text="已自动生成网站图标")).to_have_count(0)
    expect(dialog.locator(".badge")).to_have_count(0)
    dialog.get_by_role("button", name="关闭", exact=True).click()
    DELAY_FLAG["slow"] = False

    # 6) 个人默认图标样式仅影响浏览器预览，不改写共享数据中的空 icon。
    page.get_by_role("button", name="个人设置", exact=True).click()
    settings = page.get_by_role("dialog", name="个人设置")
    settings.get_by_label("默认图标样式").select_option("gradient")
    settings.get_by_role("button", name="完成", exact=True).click()
    expect(settings).to_be_hidden()
    expect(partial_card.locator(".badge")).to_have_attribute("data-fallback-icon", "gradient")
    expect(offline_card.locator(".badge")).to_have_attribute("data-fallback-icon", "gradient")
    page.get_by_role("button", name="添加网站", exact=True).click()
    dialog = page.get_by_role("dialog", name="添加网站")
    dialog.get_by_label("网址", exact=True).fill("http://192.0.2.8:8443/health")
    expect(dialog.get_by_label("网站名称")).to_have_value("192.0.2.8:8443")
    expect(dialog.locator("p", has_text="已自动生成网站图标")).to_have_count(1)
    expect(dialog.locator(".badge")).to_have_attribute("data-fallback-icon", "gradient")
    assert dialog.locator(".badge").inner_text().strip() == "1"
    dialog.get_by_role("button", name="关闭", exact=True).click()
    expect(dialog).to_be_hidden()
    assert db_rows(db_path, ("Partial Name",))["Partial Name"][2] == ""
    assert db_rows(db_path, (fallback,))[fallback][2] == ""

    # 7) 编辑模式不触发 inspect；URL 输入不应产生额外元数据请求。
    request_count = len(inspect_requests)
    page.locator("section.grid article", has_text="Portal 自定义").get_by_role("button", name="编辑", exact=True).click()
    edit = page.get_by_role("dialog", name="编辑网站")
    expect(edit).to_be_visible()
    expect(edit.get_by_label("网站名称")).to_have_value("Portal 自定义")
    edit.get_by_role("button", name="关闭", exact=True).click()
    assert len(inspect_requests) == request_count

    assert external == [], external
    assert not errors, errors[:5]
    context.close()


def test_batch_flow(browser: Browser, origin: str, portal: str, offline: str, errors: list[str], db_path: Path) -> None:
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    track(page, errors)
    page.on("dialog", lambda dialog: dialog.accept())
    page.goto(origin)
    expect(page.locator("section.grid article")).to_have_count(3)
    # 新浏览器上下文默认使用首字样式；显式切到渐变首字验证预览与卡片跟随当前浏览器偏好。
    page.get_by_role("button", name="个人设置", exact=True).click()
    settings = page.get_by_role("dialog", name="个人设置")
    settings.get_by_label("默认图标样式").select_option("gradient")
    settings.get_by_role("button", name="完成", exact=True).click()
    expect(settings).to_be_hidden()
    page.get_by_role("button", name="批量粘贴", exact=True).click()
    batch = page.get_by_role("dialog", name="批量粘贴")
    expect(batch).to_be_visible()
    portal_wiki = path_url(portal, "/wiki")
    batch.get_by_label("每行一个网址", exact=False).fill(
        f"{portal}?fresh=batch\n{portal_wiki}\n{offline}?batch=1\nhttps://bad url"
    )
    batch.get_by_role("button", name="预览网址", exact=True).click()
    expect(batch.get_by_text("可导入", exact=False)).to_have_count(3)
    portal_row = batch.locator("section", has_text=portal)
    wiki_row = batch.locator("section", has_text=portal_wiki)
    offline_row = batch.locator("section", has_text=offline)
    expect(portal_row.get_by_label("网站名称")).to_have_value("Portal One")
    expect(wiki_row.get_by_label("网站名称")).to_have_value("Wiki Home")
    offline_fallback = f"offline.test:{offline.rsplit(':', 1)[1].split('/', 1)[0]}"
    expect(offline_row.get_by_label("网站名称")).to_have_value("")
    expect(offline_row.get_by_label("描述", exact=True)).to_have_value("")
    expect(portal_row.get_by_label("描述", exact=True)).to_have_value("Portal Desc")
    expect(wiki_row.get_by_label("描述", exact=True)).to_have_value("Wiki Desc")
    expect(batch.get_by_alt_text("自动获取的网站图标")).to_have_count(2)
    expect(offline_row.get_by_role("status")).to_contain_text("访问异常，可手动填写")
    expect(offline_row.locator(".badge")).to_have_count(1)
    assert offline_row.locator(".badge").inner_text().strip() == "O"
    # 无可用图标但成员已改写名称：生成预览按成员名称取字，而非旧自动名称。
    offline_row.get_by_label("网站名称").fill("离线站点")
    expect(offline_row.locator(".badge")).to_have_attribute("data-fallback-icon", "gradient")
    assert offline_row.locator(".badge").inner_text().strip() == "离"
    offline_row.get_by_label("网站名称").fill("")
    # 不可达条目由服务端在确认创建时回退为 host:port；手动改写名称后自动任务不覆盖成员输入。
    wiki_row.get_by_label("网站名称").fill("Wiki 手动")
    batch.get_by_role("button", name="确认导入 3 条", exact=True).click()
    result = batch.locator("p[role='status']").first
    expect(result).to_contain_text("成功 3 · 失败 0 · 跳过")
    batch.get_by_role("button", name="关闭", exact=True).click()
    expect(batch).to_be_hidden()
    expect(page.locator("section.grid article", has_text="Wiki 手动")).to_be_visible()
    portal_rows = [
        row
        for row in db_rows(db_path, ("Portal One", "Wiki 手动", offline_fallback)).values()
    ]
    assert len(portal_rows) == 3
    portal_auto = next(r for r in portal_rows if r[0] == "Portal One")
    assert portal_auto[1] == "Portal Desc" and portal_auto[2].startswith("data:image/png;base64,")
    offline_saved = next(r for r in portal_rows if r[0] == offline_fallback)
    assert offline_saved[2] == ""
    assert any((r[0], r[3], r[4]) == ("Wiki 手动", 1, 0) for r in portal_rows), portal_rows
    assert any(r[0] == offline_fallback and r[3] == 0 and r[4] == 0 for r in portal_rows), portal_rows
    saved_offline_card = page.locator("section.grid article", has_text=offline + "?batch=1")
    expect(saved_offline_card.locator(".badge")).to_have_attribute("data-fallback-icon", "gradient")
    assert saved_offline_card.locator(".badge").inner_text().strip() == "O"
    assert saved_offline_card.locator(".badge img").count() == 0

    # 后台导入：即使预览阶段给了空名称/描述，服务端仍会在执行时自动获取。
    page.get_by_role("button", name="批量粘贴", exact=True).click()
    batch = page.get_by_role("dialog", name="批量粘贴")
    bg_url = path_url(portal, "/partial", "bg=1")
    bg_new = path_url(portal, "/wiki", "bg=2")
    batch.get_by_label("每行一个网址", exact=False).fill(f"{bg_url}\n{bg_new}")
    batch.get_by_role("button", name="预览网址", exact=True).click()
    expect(batch.get_by_text("可导入", exact=False)).to_have_count(2)
    expect(batch.get_by_label("网站名称").first).to_have_value("Partial Name")
    expect(batch.locator("p", has_text="已自动生成网站图标")).to_have_count(1)
    expect(batch.get_by_alt_text("自动获取的网站图标")).to_have_count(1)
    batch.get_by_role("button", name="确认后台导入 2 条", exact=True).click()
    expect(batch).to_be_hidden()
    deadline = time.monotonic() + 10.0
    bg_rows: list[tuple] = []
    while time.monotonic() < deadline:
        with sqlite3.connect(db_path) as db:
            bg_rows = db.execute(
                "SELECT url, name, description, icon, manual_name, manual_description FROM websites WHERE url LIKE ? OR url LIKE ?",
                ("%bg=1", "%bg=2"),
            ).fetchall()
        if len(bg_rows) == 2:
            break
        time.sleep(0.2)
    assert len(bg_rows) == 2, bg_rows
    by_fragment = {row[0].split("bg=")[1]: row for row in bg_rows}
    assert by_fragment["1"][1] == "Partial Name"
    assert by_fragment["1"][3] == ""
    wiki_home = by_fragment["2"]
    assert wiki_home[1] == "Wiki Home"
    assert wiki_home[2] == "Wiki Desc" and wiki_home[3].startswith("data:image/png;base64,")
    assert (wiki_home[4], wiki_home[5]) == (0, 0)
    # 任务中心会由后台导入自动打开详情；若仍在列表则手动进入第一条导入任务。
    center = page.get_by_role("dialog", name="任务中心")
    if not center.is_visible():
        page.get_by_role("button", name="任务中心", exact=False).click()
    expect(center).to_be_visible()
    detail = center.get_by_role("region", name="任务详情")
    if not detail.is_visible():
        center.locator("button.job").first.click()
    expect(detail).to_contain_text("批量导入 · 已完成", timeout=10000)
    expect(detail).to_contain_text("成功 2")
    expect(detail).not_to_contain_text("payload")
    center.get_by_role("button", name="关闭", exact=True).click()
    assert not errors, errors[:5]
    context.close()


def test_mobile_auto_inspect(browser: Browser, origin: str, portal: str, offline: str, errors: list[str]) -> None:
    context = browser.new_context(viewport={"width": 390, "height": 844})
    page = context.new_page()
    track(page, errors)
    page.goto(origin)
    expect(page.locator("section.grid article").first).to_be_visible()
    page.get_by_role("button", name="添加网站", exact=True).click()
    dialog = page.get_by_role("dialog", name="添加网站")
    dialog.get_by_label("网址", exact=True).fill("http://192.0.2.8:8443/health")
    expect(dialog.get_by_label("网站名称")).to_have_value("192.0.2.8:8443")
    expect(dialog.locator("p", has_text="已自动生成网站图标")).to_have_count(1)
    expect(dialog.locator(".badge")).to_have_count(1)
    assert dialog.locator(".badge").inner_text().strip() == "1"
    assert page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") <= 1
    dialog.get_by_role("button", name="关闭", exact=True).click()
    page.get_by_role("button", name="批量粘贴", exact=True).click()
    batch = page.get_by_role("dialog", name="批量粘贴")
    batch.get_by_label("每行一个网址", exact=False).fill(
        f"{path_url(portal, '/partial', 'mobile=1')}\n{offline}?mobile=1"
    )
    batch.get_by_role("button", name="预览网址", exact=True).click()
    expect(batch.locator("p", has_text="已自动生成网站图标")).to_have_count(1)
    expect(batch.locator("p", has_text="访问异常，可手动填写")).to_have_count(1)
    assert batch.get_by_alt_text("自动获取的网站图标").count() == 0
    assert batch.locator(".badge").count() == 2
    assert page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") <= 1
    assert batch.evaluate("node => node.scrollWidth - node.clientWidth") <= 1
    batch.get_by_role("button", name="关闭", exact=True).click()
    assert not errors, errors[:5]
    context.close()


def wait_for_aborted(
    page: Page, failures: list[tuple[str, str]], fragment: str, before: int, timeout: float = 3.0
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if any(fragment in payload for _, payload in failures[before:]):
            return
        page.wait_for_timeout(50)
    raise AssertionError(f"未取消包含 {fragment} 的 inspect 请求：{failures[before:]}")


def wait_for_row(db_path: Path, fragment: str, timeout: float = 10.0) -> tuple | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with sqlite3.connect(db_path) as db:
            row = db.execute(
                "SELECT url, name, description, icon, manual_name, manual_description FROM websites WHERE url LIKE ?",
                (f"%{fragment}%",),
            ).fetchone()
        if row:
            return row
        time.sleep(0.15)
    return None


def test_batch_cancel_flow(browser: Browser, origin: str, slow: str, errors: list[str], db_path: Path) -> None:
    """批量粘贴在关闭、返回修改、同步确认和后台确认时都会取消在途自动获取。"""
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    track(page, errors)
    page.on("dialog", lambda dialog: dialog.accept())
    failures: list[tuple[str, str]] = []
    page.on(
        "requestfailed",
        lambda request: failures.append((request.url, request.post_data or ""))
        if request.url.endswith("/api/v1/websites/inspect")
        else None,
    )
    page.goto(origin)
    expect(page.locator("section.grid article").first).to_be_visible()
    DELAY_FLAG["slow"] = True

    def preview_slow() -> None:
        with page.expect_request(
            lambda request: request.url.endswith("/api/v1/websites/inspect")
            and "slow.test" in (request.post_data or "")
        ):
            batch.get_by_role("button", name="预览网址", exact=True).click()
        # 确认请求已进入传输后再触发取消，避免在浏览器尚未派发时误判为未取消。
        page.wait_for_timeout(250)

    try:
        # 1) 关闭对话框取消在途请求，不写入网站。
        page.get_by_role("button", name="批量粘贴", exact=True).click()
        batch = page.get_by_role("dialog", name="批量粘贴")
        batch.get_by_label("每行一个网址", exact=False).fill(path_url(slow, "/slow", "cancel=close"))
        before = len(failures)
        preview_slow()
        batch.get_by_role("button", name="关闭", exact=True).click()
        expect(batch).to_be_hidden()
        wait_for_aborted(page, failures, "cancel=close", before)
        assert wait_for_row(db_path, "cancel=close", timeout=0.5) is None

        # 2) 返回修改网址取消在途请求并回到输入步骤，旧结果不写回。
        page.get_by_role("button", name="批量粘贴", exact=True).click()
        batch = page.get_by_role("dialog", name="批量粘贴")
        batch.get_by_label("每行一个网址", exact=False).fill(path_url(slow, "/slow", "cancel=back"))
        before = len(failures)
        preview_slow()
        batch.get_by_role("button", name="返回修改网址", exact=True).click()
        expect(batch.get_by_label("每行一个网址", exact=False)).to_be_visible()
        wait_for_aborted(page, failures, "cancel=back", before)
        expect(batch.get_by_text("Slow Stale Title", exact=False)).to_have_count(0)
        assert wait_for_row(db_path, "cancel=back", timeout=0.5) is None
        batch.get_by_role("button", name="关闭", exact=True).click()
        expect(batch).to_be_hidden()

        # 3) 确认同步导入取消预览阶段请求，由服务端创建时自动补齐并保存。
        page.get_by_role("button", name="批量粘贴", exact=True).click()
        batch = page.get_by_role("dialog", name="批量粘贴")
        batch.get_by_label("每行一个网址", exact=False).fill(path_url(slow, "/slow", "cancel=submit"))
        before = len(failures)
        preview_slow()
        batch.get_by_role("button", name="确认导入 1 条", exact=True).click()
        wait_for_aborted(page, failures, "cancel=submit", before)
        expect(batch.locator("p[role='status']").first).to_contain_text("成功 1", timeout=10000)
        saved = wait_for_row(db_path, "cancel=submit")
        assert saved is not None and saved[1] == "Slow Stale Title" and (saved[4], saved[5]) == (0, 0)
        batch.get_by_role("button", name="关闭", exact=True).click()
        expect(batch).to_be_hidden()

        # 4) 确认后台导入立即取消预览请求并关闭弹窗，任务执行时再自动补齐。
        page.get_by_role("button", name="批量粘贴", exact=True).click()
        batch = page.get_by_role("dialog", name="批量粘贴")
        batch.get_by_label("每行一个网址", exact=False).fill(path_url(slow, "/slow", "cancel=bg"))
        before = len(failures)
        preview_slow()
        batch.get_by_role("button", name="确认后台导入 1 条", exact=True).click()
        expect(batch).to_be_hidden()
        wait_for_aborted(page, failures, "cancel=bg", before)
        worker_row = wait_for_row(db_path, "cancel=bg")
        assert worker_row is not None and worker_row[1] == "Slow Stale Title"
        assert (worker_row[4], worker_row[5]) == (0, 0)
        center = page.get_by_role("dialog", name="任务中心")
        if center.is_visible():
            center.get_by_role("button", name="关闭", exact=True).click()
        expect(center).to_be_hidden()
    finally:
        DELAY_FLAG["slow"] = False
    assert not errors, errors[:5]
    context.close()


def main() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, metadata_server() as meta_port:
        tmp_path = Path(tmp)
        db_path = tmp_path / "r08-auto.db"
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        env = dict(
            os.environ,
            ANYDOOR_DATABASE_URL="sqlite+aiosqlite:///" + db_path.as_posix(),
            ANYDOOR_STORAGE_ROOT=str(tmp_path / "files"),
            ANYDOOR_BACKUP_ROOT=str(tmp_path / "backups"),
            ANYDOOR_METADATA_HOSTS="portal.test,offline.test,slow.test",
        )
        (tmp_path / "files").mkdir()
        (tmp_path / "backups").mkdir()
        executable = BACKEND / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        subprocess.run([str(executable), "-m", "alembic", "upgrade", "head"], cwd=BACKEND, env=env, check=True)
        with app_server(env, port, tmp_path) as origin:
            portal = f"http://portal.test:{meta_port}/portal"
            partial = f"http://portal.test:{meta_port}/partial"
            offline = f"http://offline.test:{meta_port}/dead"
            slow = f"http://slow.test:{meta_port}/slow"
            delayed = f"http://slow.test:{meta_port}/delayed-portal"
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="msedge")
                try:
                    errors: list[str] = []
                    test_single_add_flow(browser, origin, portal, partial, offline, slow, delayed, errors, db_path)
                    test_batch_flow(browser, origin, portal, offline, errors, db_path)
                    test_batch_cancel_flow(browser, origin, slow, errors, db_path)
                    test_mobile_auto_inspect(browser, origin, portal, offline, errors)
                finally:
                    browser.close()
    print("R08 auto inspect smoke passed")


if __name__ == "__main__":
    main()
