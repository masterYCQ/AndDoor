"""R29 SSE 实时同步、断线补偿与单站编辑冲突保护的隔离浏览器验收。"""

import json
import os
import socket
import sqlite3
import subprocess
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.request import urlopen
from uuid import uuid4

from playwright.sync_api import Browser, Page, expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
API_HEADERS = {"Content-Type": "application/json"}
CATALOG_STATE_PATTERN = "**/api/v1/catalog/state"
SYNC_DEGRADED_TEXT = "实时同步暂不可用，正在定期检查目录"


@contextmanager
def server(env: dict[str, str], port: int):
    url = f"http://127.0.0.1:{port}"
    executable = BACKEND / ".venv" / (
        "Scripts/python.exe" if os.name == "nt" else "bin/python"
    )
    process = subprocess.Popen(
        [str(executable), "-m", "uvicorn", "app.main:app", "--port", str(port), "--no-access-log"],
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
    request = (
        origin
        + "/api/v1/"
        + path
    )
    import urllib.request

    req = urllib.request.Request(
        request,
        data=body,
        method=method,
        headers={**API_HEADERS, "Idempotency-Key": str(uuid4())},
    )
    with urllib.request.urlopen(req, timeout=5) as response:
        return json.loads(response.read())


def seed(origin: str) -> tuple[str, str, str]:
    groups = api(origin, "GET", "catalog")["data"]["categories"]
    default = next(group["id"] for group in groups if group["builtin"])
    created = api(origin, "POST", "categories", {"name": "研发"})
    dev = created["data"]["id"]
    site = api(
        origin,
        "POST",
        "websites",
        {
            "url": "https://r29.example.com",
            "name": "原网站",
            "description": "初始描述",
            "owner": "甲",
            "contact": "old@example.com",
            "category_id": dev,
        },
    )["data"]["id"]
    return default, dev, site


def track(page: Page, errors: list[str]) -> None:
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on(
        "console",
        lambda event: errors.append(event.text)
        if event.type == "error"
        and "ERR_INTERNET_DISCONNECTED" not in event.text
        and "status of 409" not in event.text
        and "ERR_FAILED" not in event.text
        else None,
    )
    page.set_default_timeout(8000)


def open_edit(page: Page) -> None:
    page.locator("article").first.get_by_role("button", name="编辑", exact=True).click()
    expect(page.get_by_label("网站名称")).to_be_visible()


def edit_field(page: Page, name: str):
    return page.get_by_role("dialog", name="编辑网站").get_by_label(name, exact=True)


def expect_sync_ready(page: Page) -> None:
    expect(page.locator("article").first).to_be_visible()


def expect_sync_degraded(page: Page) -> None:
    expect(page.get_by_text(SYNC_DEGRADED_TEXT)).to_be_visible(timeout=10000)


def check(browser: Browser, origin: str, db_path: Path) -> None:
    errors: list[str] = []
    context_a = browser.new_context(viewport={"width": 1440, "height": 900})
    context_b = browser.new_context(viewport={"width": 390, "height": 844})
    page_a = context_a.new_page()
    page_b = context_b.new_page()
    track(page_a, errors)
    track(page_b, errors)

    default, dev, site = seed(origin)

    # 1. SSE 主动发现：甲修改名称及分类，乙不聚焦也能同步，搜索词和筛选保留。
    page_b.goto(origin)
    expect(page_b.locator("article")).to_have_count(1)
    page_b.get_by_label("搜索网站", exact=True).fill("网站")
    expect(page_b.locator("article")).to_have_count(1)
    api(origin, "PUT", f"websites/{site}", {
        "url": "https://r29.example.com",
        "name": "新网站",
        "description": "甲改描述",
        "owner": "甲",
        "contact": "new@example.com",
        "category_id": default,
        "version": 1,
    })
    # 搜索词保留，结果和计数随新目录重算。
    expect(page_b.get_by_label("搜索网站", exact=True)).to_have_value("网站")
    expect(page_b.locator("article")).to_contain_text("新网站", timeout=10000)
    expect(page_b.locator("h1 sup")).to_have_text("1")
    expect(page_b.locator("article")).to_contain_text("未分类")

    # 2. 断线轮询补偿：阻断 SSE 后修改目录，应通过 30 秒轮询补上。
    page_b.get_by_label("搜索网站", exact=True).fill("")
    page_b.route("**/api/v1/events", lambda route: route.abort())
    page_b.reload()
    expect(page_b.locator("article")).to_have_count(1)
    expect(page_b.get_by_text(SYNC_DEGRADED_TEXT)).to_be_visible()
    api(origin, "PUT", f"websites/{site}", {
        "url": "https://r29.example.com",
        "name": "轮询更新",
        "description": "甲改描述",
        "owner": "甲",
        "contact": "new@example.com",
        "category_id": default,
        "version": 2,
    })
    expect(page_b.locator("article")).to_contain_text("轮询更新", timeout=35000)
    page_b.unroute("**/api/v1/events")
    page_b.reload()
    expect(page_b.locator("article")).to_contain_text("轮询更新")

    # 3. 两人单方改不同字段自动纳入预览，合并到草稿不写库且需再次确认。
    # 先让目录与实时同步稳定，再由外部写入触发一次摘要核对失败；
    # 此时仅阻断 catalog/state，保存请求仍可发出，从而稳定命中 409 补查。
    page_a.goto(origin)
    expect_sync_ready(page_a)
    open_edit(page_a)
    edit_field(page_a, "描述").fill("我的描述")
    page_a.route(CATALOG_STATE_PATTERN, lambda route: route.abort())
    # 乙先修改维护人与描述，制造同字段与不同字段两类差异。
    api(origin, "PUT", f"websites/{site}", {
        "url": "https://r29.example.com",
        "name": "轮询更新",
        "description": "乙改描述",
        "owner": "乙",
        "contact": "new@example.com",
        "category_id": default,
        "version": 3,
    })
    expect_sync_degraded(page_a)
    # 编辑草稿不被 SSE 覆盖。
    expect(edit_field(page_a, "描述")).to_have_value("我的描述")
    page_a.unroute(CATALOG_STATE_PATTERN)
    with page_a.expect_response(
        lambda response: response.request.method == "PUT"
        and response.url.endswith(f"/api/v1/websites/{site}")
    ) as conflict:
        page_a.get_by_role("button", name="确认", exact=True).click()
    assert conflict.value.status == 409, conflict.value.text()
    assert conflict.value.json()["code"] == "VERSION_CONFLICT"
    # 409 后自动补查最新内容，展示冲突面板。
    panel = page_a.get_by_role("region", name="版本冲突")
    expect(panel).to_be_visible()
    expect(panel).to_contain_text("我的草稿：我的描述")
    expect(panel).to_contain_text("最新内容：乙改描述")
    expect(panel).to_contain_text("我的草稿：甲")
    expect(panel).to_contain_text("最新内容：乙")
    # 同字段必须显式选择；未选时合并按钮禁用。
    assert panel.get_by_role("button", name="合并到草稿").is_disabled()
    panel.get_by_role("button", name="保留我的").click()
    expect(panel.get_by_role("button", name="合并到草稿")).to_be_enabled()
    # 合并到草稿只改前端，不写库。
    panel.get_by_role("button", name="合并到草稿").click()
    expect(panel).to_have_count(0)
    # 仍未保存：直接读取库中值。
    persisted = next(
        row for row in api(origin, "GET", "catalog")["data"]["items"] if row["id"] == site
    )
    assert persisted["description"] == "乙改描述"
    assert persisted["owner"] == "乙"
    expect(edit_field(page_a, "描述")).to_have_value("我的描述")
    # 乙单方修改的维护人字段自动纳入合并预览。
    expect(edit_field(page_a, "维护人")).to_have_value("乙")
    # 再提交时才真正写入，以合并后的最新版本为基线。
    with page_a.expect_response(
        lambda response: response.request.method == "PUT"
        and response.url.endswith(f"/api/v1/websites/{site}")
    ) as saved:
        page_a.get_by_role("button", name="确认", exact=True).click()
    assert saved.value.ok
    expect(page_a.locator("article")).to_contain_text("我的描述", timeout=10000)
    persisted = next(
        row for row in api(origin, "GET", "catalog")["data"]["items"] if row["id"] == site
    )
    assert persisted["description"] == "我的描述"
    assert persisted["owner"] == "乙"
    assert persisted["version"] == 5

    # 4. 选择采用最新，并验证再冲突时可重新选择。
    page_a.reload()
    expect_sync_ready(page_a)
    expect(page_a.locator("article")).to_contain_text("我的描述")
    open_edit(page_a)
    edit_field(page_a, "描述").fill("我的第二稿")
    page_a.route(CATALOG_STATE_PATTERN, lambda route: route.abort())
    api(origin, "PUT", f"websites/{site}", {
        "url": "https://r29.example.com",
        "name": "轮询更新",
        "description": "乙第二稿",
        "owner": "甲",
        "contact": "new@example.com",
        "category_id": default,
        "version": 5,
    })
    expect_sync_degraded(page_a)
    page_a.unroute(CATALOG_STATE_PATTERN)
    with page_a.expect_response(
        lambda response: response.request.method == "PUT"
        and response.url.endswith(f"/api/v1/websites/{site}")
    ) as conflict:
        page_a.get_by_role("button", name="确认", exact=True).click()
    assert conflict.value.status == 409, conflict.value.text()
    assert conflict.value.json()["code"] == "VERSION_CONFLICT"
    panel = page_a.get_by_role("region", name="版本冲突")
    expect(panel).to_be_visible()
    # 重新获取最新内容：再次冲突后旧选择不能残留。
    page_a.route(CATALOG_STATE_PATTERN, lambda route: route.abort())
    api(origin, "PUT", f"websites/{site}", {
        "url": "https://r29.example.com",
        "name": "轮询更新",
        "description": "乙第三稿",
        "owner": "甲",
        "contact": "new@example.com",
        "category_id": default,
        "version": 6,
    })
    expect_sync_degraded(page_a)
    page_a.unroute(CATALOG_STATE_PATTERN)
    page_a.get_by_role("button", name="重新获取最新内容").click()
    expect(panel).to_be_visible()
    expect(panel).to_contain_text("最新内容：乙第三稿")
    expect(panel).to_contain_text("版本 5 → 7")
    panel.get_by_role("button", name="采用最新").click()
    panel.get_by_role("button", name="合并到草稿").click()
    expect(edit_field(page_a, "描述")).to_have_value("乙第三稿")
    with page_a.expect_response(
        lambda response: response.request.method == "PUT"
        and response.url.endswith(f"/api/v1/websites/{site}")
    ) as saved:
        page_a.get_by_role("button", name="确认", exact=True).click()
    assert saved.value.ok
    expect(page_a.locator("article")).to_contain_text("乙第三稿", timeout=10000)
    persisted = next(
        row for row in api(origin, "GET", "catalog")["data"]["items"] if row["id"] == site
    )
    assert persisted["description"] == "乙第三稿"
    assert persisted["version"] == 8

    # 5. 删除阻止保存：草稿打开期间网站被移入回收站。
    page_a.reload()
    expect_sync_ready(page_a)
    expect(page_a.locator("article")).to_contain_text("乙第三稿")
    open_edit(page_a)
    edit_field(page_a, "网站名称").fill("不应保存")
    page_a.route(CATALOG_STATE_PATTERN, lambda route: route.abort())
    api(origin, "DELETE", f"websites/{site}?version=8", None)
    expect_sync_degraded(page_a)
    page_a.unroute(CATALOG_STATE_PATTERN)
    with page_a.expect_response(
        lambda response: response.request.method == "PUT"
        and response.url.endswith(f"/api/v1/websites/{site}")
    ) as conflict:
        page_a.get_by_role("button", name="确认", exact=True).click()
    assert conflict.value.status == 409, conflict.value.text()
    assert conflict.value.json()["code"] == "VERSION_CONFLICT"
    expect(page_a.get_by_role("dialog")).to_contain_text("已移入回收站或不存在")
    assert page_a.get_by_role("button", name="确认", exact=True).is_disabled()
    # 确认数据库仍为软删除且未覆盖内容。
    persisted = next(
        row for row in api(origin, "GET", "catalog")["data"]["items"] if row["id"] == site
    )
    assert persisted["deleted_at"]
    assert persisted["name"] == "轮询更新"

    # 6. 离线阻止保存。
    api(origin, "POST", f"recycle-bin/{site}/restore", {"version": 9})
    page_a.reload()
    expect_sync_ready(page_a)
    expect(page_a.locator("article")).to_contain_text("乙第三稿")
    open_edit(page_a)
    edit_field(page_a, "网站名称").fill("离线草稿")
    context_a.set_offline(True)
    page_a.wait_for_function("() => navigator.onLine === false")
    expect(page_a.get_by_text("网络已断开，联网后将重新同步")).to_be_visible()
    edit_dialog = page_a.get_by_role("dialog", name="编辑网站")
    expect(edit_dialog).to_contain_text("目录尚未联网核对，草稿已保留，暂不能保存。")
    expect(edit_dialog.get_by_role("button", name="确认", exact=True)).to_be_disabled()
    # 离线期间草稿保留且不会发出保存请求。
    expect(edit_field(page_a, "网站名称")).to_have_value("离线草稿")
    # 联网后必须等目录摘要核对成功，才解除冻结。
    context_a.set_offline(False)
    page_a.wait_for_function("() => navigator.onLine === true")
    expect(edit_dialog).not_to_contain_text("目录尚未联网核对", timeout=8000)
    expect(edit_dialog.get_by_role("button", name="确认", exact=True)).to_be_enabled()

    # 7. 联网但摘要核对失败时仍保持冻结；手动重试成功后恢复。
    context_a.set_offline(True)
    page_a.wait_for_function("() => navigator.onLine === false")
    expect(edit_dialog).to_contain_text("目录尚未联网核对")
    page_a.route(CATALOG_STATE_PATTERN, lambda route: route.abort())
    context_a.set_offline(False)
    page_a.wait_for_function("() => navigator.onLine === true")
    expect_sync_degraded(page_a)
    expect(edit_dialog).to_be_visible()
    expect(edit_dialog.get_by_role("button", name="确认", exact=True)).to_be_disabled()
    expect(edit_field(page_a, "网站名称")).to_have_value("离线草稿")
    page_a.unroute(CATALOG_STATE_PATTERN)
    edit_dialog.get_by_role("button", name="重新获取最新内容", exact=True).click()
    expect(edit_dialog).not_to_contain_text("目录尚未联网核对", timeout=8000)
    expect(edit_dialog.get_by_role("button", name="确认", exact=True)).to_be_enabled()
    # 最终确认保存成功。
    with page_a.expect_response(
        lambda response: response.request.method == "PUT"
        and response.url.endswith(f"/api/v1/websites/{site}")
    ) as saved:
        edit_dialog.get_by_role("button", name="确认", exact=True).click()
    assert saved.value.ok
    expect(page_a.locator("article")).to_contain_text("离线草稿", timeout=10000)
    context_a.set_offline(False)

    assert page_a.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert page_b.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert not errors, errors
    context_a.close()
    context_b.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp, socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        db_path = Path(tmp) / "r29.db"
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
                check(browser, origin, db_path)
            browser.close()
        print("R29 SSE, reconciliation and conflict scenario passed")
