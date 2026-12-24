"""R04 发现结果手动新建一级分类的隔离浏览器验收。"""

import json
import os
import socket
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from playwright.sync_api import Browser, expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"


def api(
    origin: str,
    method: str,
    path: str,
    payload: object | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    body = None if payload is None else json.dumps(payload).encode()
    request = Request(
        origin + "/api/v1/" + path,
        data=body,
        method=method,
        headers={"Content-Type": "application/json", "Idempotency-Key": str(uuid4()), **(headers or {})},
    )
    try:
        with urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read())
    except HTTPError as error:
        return error.code, json.loads(error.read())


def catalog(origin: str) -> dict:
    return api(origin, "GET", "catalog?page_size=200")[1]["data"]


@contextmanager
def start_server(env: dict[str, str], port: int, tmp_path: Path):
    launcher = tmp_path / "r04_category_launcher.py"
    launcher.write_text(
        "\n".join(
            [
                "import sys",
                f"sys.path.insert(0, {str(BACKEND)!r})",
                "import uvicorn",
                "from app.main import app",
                "if __name__ == '__main__':",
                "    uvicorn.run(app, host='127.0.0.1', port=int(sys.argv[1]), access_log=False, log_level='warning')",
            ]
        ),
        encoding="utf-8",
    )
    python = BACKEND / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    process = subprocess.Popen(
        [str(python), str(launcher), str(port)],
        cwd=BACKEND,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    origin = f"http://127.0.0.1:{port}"
    try:
        for _ in range(150):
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
        yield origin
    finally:
        process.terminate()
        process.wait(timeout=10)


def track(page, errors: list[str]) -> None:
    page.set_default_timeout(10000)
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on(
        "console",
        lambda event: errors.append(event.text)
        if event.type == "error" and all(code not in event.text for code in ("409", "404", "503"))
        else None,
    )


def open_discovery(page, text: str):
    page.get_by_role("button", name="发现结果", exact=True).click()
    dialog = page.get_by_role("dialog", name="发现结果")
    expect(dialog).to_be_visible()
    if dialog.get_by_role("button", name="返回原始清单", exact=True).count():
        dialog.get_by_role("button", name="返回原始清单", exact=True).click()
        expect(dialog.locator("textarea")).to_be_visible()
    # 旧组件可能保留上次 rows 并直接显示结果页；只有文本框或结果页出现后继续。
    if dialog.locator("textarea").count():
        dialog.locator("textarea").fill(text)
        dialog.get_by_role("button", name="识别并核对清单", exact=True).click()
    else:
        expect(dialog.get_by_role("button", name="重新判重", exact=True)).to_be_visible()
    expect(dialog.locator("article").first).to_be_visible(timeout=10000)
    return dialog


def new_panel(dialog):
    details = dialog.locator("details").filter(has_text="没有合适的现有分类")
    if not details.evaluate("element => element.open"):
        details.locator("summary").click()
    return details


def names(origin: str) -> list[str]:
    return [row["name"] for row in catalog(origin)["categories"]]


def test_discovery_category_flow(browser: Browser, origin: str, errors: list[str]) -> None:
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
    requests: list[dict] = []
    page.on(
        "request",
        lambda request: requests.append(
            {
                "method": request.method,
                "url": request.url,
                "key": request.headers.get("idempotency-key"),
                "body": request.post_data,
            }
        )
        if request.url.endswith("/api/v1/categories")
        else None,
    )
    page.goto(origin)
    expect(page.get_by_role("button", name="发现结果", exact=True)).to_be_visible()
    default_id = next(row["id"] for row in catalog(origin)["categories"] if row["builtin"])
    before = catalog(origin)

    # 1) 仅识别、不点击“新建分类”时不会新增分类；推荐仍为未分类。
    dialog = open_discovery(
        page,
        "https://ops.example.com\t运维站点\t内网工具\n"
        "https://ops2.example.com\t运维站点二\t内部系统\n"
        "https://docs.example.com\t知识库站点\t团队文档",
    )
    expect(dialog).to_contain_text("显示 3 / 3 条")
    for index in range(3):
        article = dialog.locator("article").nth(index)
        expect(article).to_contain_text("未收录")
        expect(article).to_contain_text("依据不足，建议未分类")
        expect(article.locator('select[aria-label="确认分类"]')).to_have_value(default_id)
    assert requests == []
    assert catalog(origin) == before

    # 2) 展开面板不填写时按钮禁用；取消关闭后再次打开，新建分类输入已重置且旧 rows 保留。
    rows = dialog.locator("article")
    panel = new_panel(dialog)
    expect(panel).to_be_visible()
    button = panel.get_by_role("button", name="新建分类", exact=True)
    expect(button).to_be_disabled()
    panel.get_by_label("新建分类名称").fill("仅取消分类")
    dialog.get_by_role("button", name="关闭", exact=True).click()
    expect(dialog).to_be_hidden()
    assert requests == []
    assert catalog(origin) == before

    # 重新打开：组件保留上次 3 条 rows，但新建分类输入/提示已重置，不残留未提交名称。
    page.get_by_role("button", name="发现结果", exact=True).click()
    expect(dialog).to_be_visible()
    expect(dialog.locator("article")).to_have_count(3)
    panel = new_panel(dialog)
    expect(panel.get_by_label("新建分类名称")).to_have_value("")
    expect(panel.get_by_role("status")).to_have_count(0)
    expect(panel.get_by_role("alert")).to_have_count(0)
    rows = dialog.locator("article")

    # 3) 勾选前两项后新建分类，不自动改未勾选第三项；新建后自动设为统一分类。
    rows.nth(0).locator('input[type="checkbox"]').check()
    rows.nth(1).locator('input[type="checkbox"]').check()
    expect(dialog).to_contain_text("已选 2 条")
    panel.get_by_label("新建分类名称").fill("运维内网")
    panel.get_by_role("button", name="新建分类", exact=True).click()
    expect(panel.get_by_role("status")).to_contain_text("已新建一级分类「运维内网」，已选为统一分类。")
    created_at = catalog(origin)
    created = next((row for row in created_at["categories"] if row["name"] == "运维内网"), None)
    assert created is not None and created["builtin"] == 0
    created_id = created["id"]
    assert len(requests) == 1
    assert requests[0]["method"] == "POST" and json.loads(requests[0]["body"] or "{}") == {"name": "运维内网"}
    assert requests[0]["key"]
    assert panel.get_by_label("新建分类名称").input_value() == ""
    # 新分类出现在各“确认分类”与统一分类下拉中，且尚未自动改动任何行的分类。
    expect(rows.nth(0).locator('select[aria-label="确认分类"]')).to_have_value(default_id)
    expect(rows.nth(1).locator('select[aria-label="确认分类"]')).to_have_value(default_id)
    expect(rows.nth(2).locator('select[aria-label="确认分类"]')).to_have_value(default_id)
    batch_panel = dialog.locator("details").filter(has_text="批量设置已选项")
    if not batch_panel.evaluate("element => element.open"):
        batch_panel.locator("summary").click()
    expect(dialog.get_by_label("统一分类")).to_have_value(created_id)
    assert "运维内网" in dialog.get_by_label("统一分类").locator("option").all_inner_texts()
    # 仅点击“应用到全部勾选项”后改选中项；未勾选的第三行保持原分类。
    dialog.get_by_role("button", name="应用到全部勾选项", exact=True).click()
    expect(rows.nth(0).locator('select[aria-label="确认分类"]')).to_have_value(created_id)
    expect(rows.nth(1).locator('select[aria-label="确认分类"]')).to_have_value(created_id)
    expect(rows.nth(2).locator('select[aria-label="确认分类"]')).to_have_value(default_id)
    expect(rows.nth(0)).to_contain_text("手动批量指定")
    assert catalog(origin) == created_at

    # 同浏览器其他成员视图通过刷新可见（新上下文 + 新页面）。
    other = browser.new_context(viewport={"width": 1440, "height": 900})
    other_page = other.new_page()
    track(other_page, errors)
    other_page.goto(origin)
    expect(other_page.get_by_role("button", name="发现结果", exact=True)).to_be_visible()
    expect(other_page.get_by_role("button", name="运维内网", exact=True)).to_be_visible()
    other.close()

    # 4) 真实写入后确认收录：仅勾选项落入新分类，未勾选第三项仍为未分类。
    dialog.get_by_role("button", name="确认收录全部 2 个勾选项", exact=True).click()
    expect(dialog).to_be_hidden(timeout=10000)
    center = page.get_by_role("dialog", name="任务中心")
    if center.is_visible():
        center.get_by_role("button", name="关闭", exact=True).click()
        expect(center).to_be_hidden()
    deadline = time.monotonic() + 10
    saved: dict[str, dict] = {}
    while time.monotonic() < deadline:
        rows_db = catalog(origin)["items"]
        saved = {row["url"]: row for row in rows_db if row["url"] in ("https://ops.example.com/", "https://ops2.example.com/")}
        if len(saved) == 2:
            break
        page.wait_for_timeout(150)
    assert len(saved) == 2
    assert all(row["category_id"] == created_id for row in saved.values())
    assert all(row["url"] != "https://docs.example.com/" for row in catalog(origin)["items"])
    assert names(origin).count("运维内网") == 1

    # 5) 重名提示保留输入且不新增同名分类；输入已有内置“未分类”也按重名处理。
    page.get_by_role("button", name="发现结果", exact=True).click()
    expect(dialog).to_be_visible()
    if dialog.get_by_role("button", name="返回原始清单", exact=True).count():
        dialog.get_by_role("button", name="返回原始清单", exact=True).click()
    expect(dialog.locator("textarea")).to_be_visible()
    dialog.locator("textarea").fill("https://duplicate.example.com\t重名测试站点\t")
    dialog.get_by_role("button", name="识别并核对清单", exact=True).click()
    expect(dialog.locator("article").first).to_contain_text("https://duplicate.example.com/")
    panel = new_panel(dialog)
    panel.get_by_label("新建分类名称").fill("运维内网")
    panel.get_by_role("button", name="新建分类", exact=True).click()
    expect(panel.get_by_role("alert")).to_contain_text("分类名称已存在")
    expect(panel.get_by_label("新建分类名称")).to_have_value("运维内网")
    assert names(origin).count("运维内网") == 1
    panel.get_by_label("新建分类名称").fill("未分类")
    panel.get_by_role("button", name="新建分类", exact=True).click()
    expect(panel.get_by_role("alert")).to_contain_text("分类名称已存在")
    assert names(origin).count("未分类") == 1
    panel.get_by_label("新建分类名称").fill("")

    # 6) 返回原始清单后输入新网址；展开面板填写但不提交，点返回或关闭都不新增分类。
    dialog.get_by_role("button", name="返回原始清单", exact=True).click()
    expect(dialog.locator("textarea")).to_be_visible()
    dialog.locator("textarea").fill("https://cancel.example.com\t取消站点\t")
    dialog.get_by_role("button", name="识别并核对清单", exact=True).click()
    expect(dialog.locator("article").first).to_contain_text("https://cancel.example.com/")
    panel = new_panel(dialog)
    expect(panel.get_by_label("新建分类名称")).to_have_value("")
    panel.get_by_label("新建分类名称").fill("返回原始清单分类")
    dialog.get_by_role("button", name="返回原始清单", exact=True).click()
    expect(dialog.locator("textarea")).to_be_visible()
    assert len(requests) == 3
    assert "返回原始清单分类" not in names(origin)
    dialog.get_by_role("button", name="关闭", exact=True).click()
    expect(dialog).to_be_hidden()

    # 7) 503 失败保留输入与同一幂等键；名称变化才换键；成功后自动选中新分类。
    page.get_by_role("button", name="发现结果", exact=True).click()
    expect(dialog).to_be_visible()
    expect(dialog.locator("textarea")).to_be_visible()
    dialog.locator("textarea").fill("https://retry.example.com\t重试站点\t")
    dialog.get_by_role("button", name="识别并核对清单", exact=True).click()
    expect(dialog.locator("article").first).to_contain_text("https://retry.example.com/")
    panel = new_panel(dialog)
    panel.get_by_label("新建分类名称").fill("服务恢复分类")
    block_once = {"pending": True}

    def intercept_category(route):
        if route.request.method == "POST" and block_once["pending"]:
            block_once["pending"] = False
            route.fulfill(
                status=503,
                content_type="application/json",
                body=json.dumps({"code": "SERVICE_UNAVAILABLE", "message": "服务暂不可用，请稍后重试", "data": None, "request_id": "probe"}),
            )
        else:
            route.continue_()

    page.route("**/api/v1/categories", intercept_category)
    try:
        with page.expect_request("**/api/v1/categories") as first_request:
            panel.get_by_role("button", name="新建分类", exact=True).click()
        expect(panel.get_by_role("alert")).to_be_visible()
        expect(panel.get_by_label("新建分类名称")).to_have_value("服务恢复分类")
        first_key = first_request.value.headers.get("idempotency-key")
        assert first_key
        # 直接重试：同一名称两次请求复用同一幂等键。
        with page.expect_request("**/api/v1/categories") as retry_request:
            panel.get_by_role("button", name="新建分类", exact=True).click()
        assert retry_request.value.headers.get("idempotency-key") == first_key
        expect(panel.get_by_role("status")).to_contain_text("已新建一级分类「服务恢复分类」，已选为统一分类。")
        assert names(origin).count("服务恢复分类") == 1
        # 新名称换用新幂等键。
        panel.get_by_label("新建分类名称").fill("新键分类")
        with page.expect_request("**/api/v1/categories") as new_name_request:
            panel.get_by_role("button", name="新建分类", exact=True).click()
        assert new_name_request.value.headers.get("idempotency-key") != first_key
        expect(panel.get_by_role("status")).to_contain_text("已新建一级分类「新键分类」，已选为统一分类。")
    finally:
        page.unroute("**/api/v1/categories", intercept_category)

    # 8) 写入已成功但客户端收到 503：保留同一幂等键重试，复用同一分类 ID，不产生同名第二条。
    dialog.get_by_role("button", name="关闭", exact=True).click()
    dialog = open_discovery(page, "https://lost.example.com\t响应丢失站点\t")
    panel = new_panel(dialog)
    panel.get_by_label("新建分类名称").fill("响应丢失分类")
    lost_once = {"pending": True}
    lost_keys: list[str] = []

    def lose_first_response(route):
        if route.request.method == "POST" and lost_once["pending"]:
            lost_once["pending"] = False
            lost_keys.append(route.request.headers.get("idempotency-key") or "")
            route.fetch()
            route.fulfill(status=503, content_type="application/json", body='{"code":"SERVICE_UNAVAILABLE","message":"服务暂不可用，请稍后重试","data":null,"request_id":"probe"}')
        else:
            lost_keys.append(route.request.headers.get("idempotency-key") or "")
            route.continue_()

    page.route("**/api/v1/categories", lose_first_response)
    try:
        panel.get_by_role("button", name="新建分类", exact=True).click()
        expect(panel.get_by_role("alert")).to_be_visible()
        assert names(origin).count("响应丢失分类") == 1
        panel.get_by_role("button", name="新建分类", exact=True).click()
        expect(panel.get_by_role("status")).to_contain_text("已新建一级分类「响应丢失分类」，已选为统一分类。")
        assert len(lost_keys) == 2 and lost_keys[0] == lost_keys[1] and lost_keys[0]
        assert names(origin).count("响应丢失分类") == 1
    finally:
        page.unroute("**/api/v1/categories", lose_first_response)
        dialog.get_by_role("button", name="关闭", exact=True).click()

    assert external == [], external
    assert not errors, errors[:5]
    context.close()


def test_discovery_category_mobile_and_unclassified_default(browser: Browser, origin: str, errors: list[str]) -> None:
    # 1) 已有分类或明确操作下仍可选择「未分类」，不强制新建分类。
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    track(page, errors)
    page.goto(origin)
    dialog = open_discovery(page, "https://none.example.com\t无分类站点\t")
    row = dialog.locator("article").first
    row.locator('input[type="checkbox"]').check()
    expect(row.locator('select[aria-label="确认分类"]')).to_have_value(
        next(group["id"] for group in catalog(origin)["categories"] if group["builtin"])
    )
    dialog.get_by_role("button", name="关闭", exact=True).click()
    expect(dialog).to_be_hidden()
    context.close()

    # 2) 390×844：面板可展开、输入可用、点击新建后自动选中且无横向溢出。
    mobile = browser.new_context(viewport={"width": 390, "height": 844})
    page = mobile.new_page()
    track(page, errors)
    page.goto(origin)
    dialog = open_discovery(page, "https://mobile.example.com\t移动端站点\t内网工具")
    panel = new_panel(dialog)
    expect(panel).to_be_visible()
    field = panel.get_by_label("新建分类名称")
    expect(field).to_be_visible()
    expect(field).to_be_enabled()
    field.fill("移动端分类")
    assert dialog.locator("article").first.locator('input[type="checkbox"]').is_checked() is False
    dialog.locator("article").first.locator('input[type="checkbox"]').check()
    panel.get_by_role("button", name="新建分类", exact=True).click()
    expect(panel.get_by_role("status")).to_contain_text("已新建一级分类「移动端分类」，已选为统一分类。")
    assert "移动端分类" in names(origin)
    assert page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") <= 1
    assert dialog.evaluate("node => node.scrollWidth - node.clientWidth") <= 1
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    dialog.get_by_role("button", name="关闭", exact=True).click()
    assert not errors, errors[:5]
    mobile.close()


def main() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        tmp_path = Path(tmp)
        db_path = tmp_path / "r04-category.db"
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        env = dict(
            os.environ,
            ANYDOOR_DATABASE_URL="sqlite+aiosqlite:///" + db_path.as_posix(),
            ANYDOOR_STORAGE_ROOT=str(tmp_path / "files"),
            ANYDOOR_BACKUP_ROOT=str(tmp_path / "backups"),
            ANYDOOR_METADATA_HOSTS="",
        )
        (tmp_path / "files").mkdir()
        (tmp_path / "backups").mkdir()
        python = BACKEND / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        subprocess.run([str(python), "-m", "alembic", "upgrade", "head"], cwd=BACKEND, env=env, check=True)
        with start_server(env, port, tmp_path) as origin:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="msedge")
                try:
                    errors: list[str] = []
                    test_discovery_category_flow(browser, origin, errors)
                    test_discovery_category_mobile_and_unclassified_default(browser, origin, errors)
                finally:
                    browser.close()
    print("R04 discovery category smoke passed")


if __name__ == "__main__":
    main()
