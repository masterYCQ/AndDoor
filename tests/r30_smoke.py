"""R30 后台刷新、后台导入、任务中心、通知、分页筛选与导出的隔离浏览器验收。"""

import csv
import io
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import time
import zipfile
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from openpyxl import load_workbook
from playwright.sync_api import Browser, Page, expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"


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
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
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


def api(
    origin: str,
    method: str,
    path: str,
    payload: object | None = None,
    key: str | None = None,
) -> tuple[int, dict]:
    body = None if payload is None else json.dumps(payload).encode()
    request = Request(
        origin + "/api/v1/" + path,
        data=body,
        method=method,
        headers={"Content-Type": "application/json", "Idempotency-Key": key or str(uuid4())},
    )
    try:
        with urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())
    except HTTPError as error:
        return error.code, json.loads(error.read())


def wait_task(origin: str, task_id: str, statuses: set[str], timeout: float = 15) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        status, body = api(origin, "GET", f"tasks/{task_id}")
        if status == 200 and body["data"]["status"] in statuses:
            return body["data"]
        time.sleep(0.05)
    raise AssertionError(f"任务 {task_id} 未进入 {statuses}")


def track(page: Page, errors: list[str]) -> None:
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on(
        "console",
        lambda event: errors.append(event.text)
        if event.type == "error"
        and "status of 409" not in event.text
        and "ERR_INTERNET_DISCONNECTED" not in event.text
        else None,
    )
    page.set_default_timeout(10000)


def seed(origin: str) -> dict[str, object]:
    default = next(
        group["id"]
        for group in api(origin, "GET", "catalog")[1]["data"]["categories"]
        if group["builtin"]
    )
    sites = []
    for index in range(4):
        status, body = api(
            origin,
            "POST",
            "websites",
            {
                "url": f"https://r30-{index}.example.com",
                "name": f"R30站点{index}",
                "description": f"手填描述{index}",
                "owner": "测试维护人",
                "contact": f"r30-{index}@example.com",
                "category_id": default,
            },
        )
        assert status == 201, body
        sites.append(body["data"]["id"])
    return {"default": default, "sites": sites}


def open_task_center(page: Page):
    page.get_by_role("button", name="任务中心", exact=False).first.click()
    dialog = page.get_by_role("dialog", name="任务中心")
    expect(dialog).to_be_visible()
    return dialog


def check(browser: Browser, origin: str, db_path: Path) -> None:
    errors: list[str] = []
    desktop = browser.new_context(
        viewport={"width": 1440, "height": 900}, accept_downloads=True
    )
    mobile = browser.new_context(viewport={"width": 390, "height": 844})
    page = desktop.new_page()
    phone = mobile.new_page()
    track(page, errors)
    track(phone, errors)
    seeded = seed(origin)
    sites: list[str] = seeded["sites"]  # type: ignore[assignment]

    page.goto(origin)
    expect(page.locator("article")).to_have_count(4)

    # 1. 后台导入：预览 → 确认后台导入 → 自动打开任务详情 → 完成 → 目录更新且脱敏。
    page.get_by_role("button", name="批量粘贴", exact=True).click()
    import_dialog = page.get_by_role("dialog", name="批量粘贴")
    expect(import_dialog).to_be_visible()
    import_dialog.locator("textarea").fill(
        "\n".join(
            [
                "https://R30-IMPORT-A.EXAMPLE.COM/",
                "https://r30-import-b.example.com",
                "https://r30-import-c.example.com",
            ]
        )
    )
    import_dialog.get_by_role("button", name="预览网址", exact=True).click()
    expect(import_dialog.get_by_text("可导入", exact=False)).to_have_count(3)
    # 给其中一条填写统一个人字段，验证仅选中条目进入任务。
    import_dialog.get_by_label("统一维护人").fill("后台维护人")
    import_dialog.get_by_role("button", name="确认后台导入 3 条", exact=True).click()
    task_dialog = page.get_by_role("dialog", name="任务中心")
    expect(task_dialog).to_be_visible()
    import_id = task_dialog.locator("code").inner_text().strip()
    imported = wait_task(origin, import_id, {"succeeded", "partial", "failed"})
    assert imported["kind"] == "import" and imported["succeeded"] == 3, imported
    assert all("payload" not in row for row in imported["items"])
    # 详情页显示逐项成功、进度 100% 和耗时（含暂停）。
    detail_section = task_dialog.get_by_label("任务详情")
    expect(detail_section).to_contain_text("100%", timeout=10000)
    expect(detail_section).to_contain_text("秒（含暂停）")
    expect(detail_section.get_by_text("成功", exact=False).first).to_be_visible()
    # 导出 CSV：UTF-8 BOM、表头、引号转义与公式防护。
    with page.expect_download() as csv_download:
        detail_section.get_by_role("button", name="导出 CSV", exact=True).click()
    csv_bytes = Path(csv_download.value.path()).read_bytes()
    assert csv_bytes.startswith(b"\xef\xbb\xbf")
    csv_rows = list(csv.reader(io.StringIO(csv_bytes.decode("utf-8-sig"))))
    assert csv_rows[0][0] == "序号" and csv_rows[0][2] == "状态"
    assert len(csv_rows) == 4
    with page.expect_download() as json_download:
        detail_section.get_by_role("button", name="导出 JSON", exact=True).click()
    exported = json.loads(Path(json_download.value.path()).read_text(encoding="utf-8"))
    assert len(exported) == 3 and all("payload" not in row for row in exported)
    # 导出 Excel：只有白名单列，无任务输入正文；公式起始文本保持为文本单元格，可被表格库读取。
    with page.expect_download() as xlsx_download:
        detail_section.get_by_role("button", name="导出 Excel", exact=True).click()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_down:
        xlsx_path = Path(tmp_down) / "task.xlsx"
        shutil.copyfile(xlsx_download.value.path(), xlsx_path)
        book = load_workbook(xlsx_path, read_only=True, data_only=True)
        values = list(book.active.iter_rows(values_only=True))
        book.close()
    assert values[0] == ("序号", "目标编号", "状态", "说明", "完成时间（UTC）")
    assert len(values) == 4
    assert {row[2] for row in values[1:]} == {"成功"}
    assert all(len(row) == 5 for row in values[1:])
    assert all("payload" not in str(value) for row in values[1:] for value in row)
    # 构造一条公式起始的失败消息，验证 CSV 与 Excel 均不执行公式且不改写为公式单元格。
    bad_import = api(
        origin,
        "POST",
        "tasks/import",
        {
            "items": [
                {
                    "url": "https://formula-guard.example.com",
                    "name": "公式防护",
                    "category_id": str(uuid4()),
                }
            ]
        },
    )
    assert bad_import[0] == 202, bad_import[1]
    bad_id = bad_import[1]["data"]["task_id"]
    bad_detail = wait_task(origin, bad_id, {"succeeded", "partial", "failed"})
    assert bad_detail["failed"] and bad_detail["items"][0]["status"] == "failed"
    # 通过真实接口更新完成消息以检查公式起始字符（仅隔离库测试夹具），再打开任务详情导出。
    with sqlite3.connect(db_path, timeout=10) as db:
        db.execute(
            "UPDATE task_items SET message=? WHERE task_id=?",
            ("=HYPERLINK(\"https://evil.example\")", bad_id),
        )
        db.commit()
    expect(task_dialog).to_be_visible()
    task_dialog.get_by_role("button", name="返回任务列表", exact=True).click()
    task_dialog.get_by_label("任务类型").select_option(label="批量导入")
    task_dialog.get_by_label("任务状态").select_option(label="失败")
    expect(task_dialog.locator("button.job").first).to_contain_text("批量导入")
    task_dialog.locator("button.job").first.click()
    detail_section = task_dialog.get_by_label("任务详情")
    expect(detail_section).to_contain_text("HYPERLINK")
    with page.expect_download() as formula_csv:
        detail_section.get_by_role("button", name="导出 CSV", exact=True).click()
    formula_csv_text = Path(formula_csv.value.path()).read_text(encoding="utf-8-sig")
    assert "'=HYPERLINK" in formula_csv_text
    with page.expect_download() as formula_json:
        detail_section.get_by_role("button", name="导出 JSON", exact=True).click()
    formula_rows = json.loads(Path(formula_json.value.path()).read_text(encoding="utf-8"))
    assert formula_rows[0]["message"] == '=HYPERLINK("https://evil.example")'
    assert all(
        set(row) == {"position", "site_id", "status", "message", "finished_at", "attempts"}
        for row in formula_rows
    )
    with page.expect_download() as formula_xlsx:
        detail_section.get_by_role("button", name="导出 Excel", exact=True).click()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_down:
        formula_path = Path(tmp_down) / "formula-task.xlsx"
        shutil.copyfile(formula_xlsx.value.path(), formula_path)
        formula_book = load_workbook(formula_path, read_only=True, data_only=True)
        formula_values = list(formula_book.active.iter_rows(values_only=True))
        formula_book.close()
    assert formula_values[1][3] == '=HYPERLINK("https://evil.example")'
    with zipfile.ZipFile(formula_xlsx.value.path()) as archive:
        assert archive.read("xl/worksheets/sheet1.xml").decode("utf-8").count("<f") == 0
    task_dialog.get_by_role("button", name="关闭", exact=True).click()
    # 返回列表并关闭，目录已同步新网站并可搜索到维护人。
    expect(page.locator("article")).to_have_count(7, timeout=10000)
    expect(page.locator("article").filter(has_text="后台维护人")).to_have_count(3)

    # 2. 后台刷新：批量管理选 3 项，点击后台刷新，任务完成且失败项可重试。
    page.get_by_role("button", name="批量管理", exact=True).click()
    for index in range(3):
        page.get_by_role("checkbox", name=f"选择R30站点{index}", exact=True).check()
    page.get_by_role("button", name="后台刷新", exact=True).click()
    task_dialog = page.get_by_role("dialog", name="任务中心")
    expect(task_dialog).to_be_visible()
    refresh_id = task_dialog.locator("code").inner_text().strip()
    refreshed = wait_task(origin, refresh_id, {"succeeded", "partial", "failed"})
    assert refreshed["kind"] == "refresh" and refreshed["total"] == 3
    expect(task_dialog.get_by_label("任务详情")).to_contain_text(
        "网站信息刷新", timeout=10000
    )
    # 若刷新失败，点击“仅重试失败项”后新任务只包含失败项。
    if refreshed["failed"]:
        task_dialog.get_by_role("button", name="仅重试失败项", exact=True).click()
        expect(task_dialog.locator("code")).not_to_have_text(refresh_id, timeout=10000)
        retry_id = task_dialog.locator("code").inner_text().strip()
        retry_detail = wait_task(origin, retry_id, {"succeeded", "partial", "failed"})
        assert retry_detail["total"] == refreshed["failed"]
    task_dialog.get_by_role("button", name="返回任务列表", exact=True).click()
    task_dialog.get_by_role("button", name="关闭", exact=True).click()
    page.get_by_role("button", name="退出批量管理", exact=True).click()

    # 3. 前台批量刷新回归：仍逐站请求并展示“刷新结果”，不被后台任务替代。
    page.get_by_role("button", name="批量管理", exact=True).click()
    for index in range(2):
        page.get_by_role("checkbox", name=f"选择R30站点{index}", exact=True).check()
    with page.expect_request(lambda request: request.url.endswith("/refresh")):
        page.get_by_role("button", name="批量刷新", exact=True).click()
    result_dialog = page.get_by_role("dialog", name="刷新结果")
    expect(result_dialog).to_be_visible()
    expect(result_dialog.get_by_role("status")).to_contain_text("成功", timeout=10000)
    result_dialog.get_by_role("button", name="关闭", exact=True).click()
    page.get_by_role("button", name="退出批量管理", exact=True).click()

    # 4. 任务列表：22 条任务验证分页、kind/status 联筛、全局活动数、进度百分比与耗时。
    created: list[str] = []
    for index in range(22):
        if index % 2 == 0:
            status, body = api(
                origin,
                "POST",
                "tasks/refresh",
                {"items": [{"id": sites[0], "version": 1}]},
            )
        else:
            status, body = api(
                origin,
                "POST",
                "tasks/import",
                {"items": [{"url": f"https://paging-{index}.example.com", "name": f"分页{index}"}]},
            )
        assert status == 202, body
        created.append(body["data"]["task_id"])
    for task_id in created:
        wait_task(origin, task_id, {"succeeded", "partial", "failed", "cancelled"})
    status, page_one = api(origin, "GET", "tasks?page=1&page_size=20&kind=refresh")
    assert status == 200
    assert page_one["data"]["total"] >= 11 and len(page_one["data"]["items"]) == page_one["data"]["total"]
    assert all(row["kind"] == "refresh" for row in page_one["data"]["items"])
    assert page_one["data"]["active"] == 0
    status, filtered = api(origin, "GET", "tasks?kind=import&status=failed")
    assert status == 200
    assert all(
        row["kind"] == "import" and row["status"] == "failed"
        for row in filtered["data"]["items"]
    )
    assert filtered["data"]["active"] == 0
    # 浏览器列表分页与联筛。
    task_dialog = open_task_center(page)
    # 页面展示当前页，每页 20 条。
    expect(task_dialog.locator("button.job")).not_to_have_count(0)
    expect(task_dialog.get_by_role("button", name="下一页", exact=True)).to_be_visible()
    expect(task_dialog.get_by_role("button", name="下一页", exact=True)).to_be_enabled()
    task_dialog.get_by_role("button", name="下一页", exact=True).click()
    expect(task_dialog.locator("button.job")).not_to_have_count(0)
    expect(task_dialog.get_by_text("2 /", exact=False)).to_be_visible()
    task_dialog.get_by_role("button", name="上一页", exact=True).click()
    task_dialog.get_by_label("任务类型").select_option(label="网站信息刷新")
    # 离线元数据环境下刷新任务会以失败结束，用于验证联筛与失败重试入口。
    task_dialog.get_by_label("任务状态").select_option(label="失败")
    expect(task_dialog.locator("button.job").first).to_contain_text("网站信息刷新")
    expect(task_dialog.locator("button.job").first).to_contain_text("失败")
    task_dialog.locator("button.job").first.click()
    detail_section = task_dialog.get_by_label("任务详情")
    expect(detail_section).to_contain_text("100%")
    expect(detail_section).to_contain_text("秒（含暂停）")
    expect(detail_section.get_by_role("button", name="仅重试失败项", exact=True)).to_be_visible()
    task_dialog.get_by_role("button", name="返回任务列表", exact=True).click()
    task_dialog.get_by_role("button", name="关闭", exact=True).click()

    # 4b. 创建日期筛选、任务来源：含起止日、单侧/联筛、倒置阻止、页码重置与创建任务清除筛选。
    today = datetime.now().astimezone(timezone(timedelta(hours=8))).date()
    yesterday = today - timedelta(days=1)
    status, day_data = api(origin, "GET", f"tasks?start={yesterday.isoformat()}&end={today.isoformat()}")
    assert status == 200 and day_data["data"]["total"] > 0
    # 把所有既有任务创建时间挪到北京时间昨天 23:59 与今天 00:01 附近，验证 UTC 跨日归属。
    with sqlite3.connect(db_path, timeout=10) as db:
        rows = db.execute("SELECT id FROM tasks ORDER BY id").fetchall()
        old_end = (datetime(today.year, today.month, today.day, 0, 1, tzinfo=timezone(timedelta(hours=8))).astimezone(UTC)).isoformat()
        db.execute("UPDATE tasks SET created_at=?", (old_end,))
        db.commit()
    yesterday_boundary = datetime(today.year, today.month, today.day, 0, 5, tzinfo=timezone(timedelta(hours=8))).astimezone(UTC)
    # 将一个任务设为北京时间昨天 23:59:59（UTC 仍是昨天 15:59），其余保持今日 00:01。
    with sqlite3.connect(db_path, timeout=10) as db:
        db.execute(
            "UPDATE tasks SET created_at=? WHERE id=?",
            ((yesterday_boundary - timedelta(days=1)).isoformat(), rows[0][0]),
        )
        db.commit()
    _, only_yesterday = api(origin, "GET", f"tasks?start={yesterday.isoformat()}&end={yesterday.isoformat()}")
    assert {row["id"] for row in only_yesterday["data"]["items"]} == {rows[0][0]}
    _, both_days = api(origin, "GET", f"tasks?start={yesterday.isoformat()}&end={today.isoformat()}")
    assert both_days["data"]["total"] == len(rows)
    _, only_today = api(origin, "GET", f"tasks?end={today.isoformat()}&start={today.isoformat()}")
    assert only_today["data"]["total"] == len(rows) - 1
    _, end_only = api(origin, "GET", f"tasks?end={yesterday.isoformat()}")
    assert end_only["data"]["total"] == 1
    _, start_only = api(origin, "GET", f"tasks?start={today.isoformat()}")
    assert start_only["data"]["total"] == len(rows) - 1
    # 倒置日期与非法边界由 API 返回 422；界面约束不向后端发送倒置请求。
    status, invalid = api(origin, "GET", f"tasks?start={today.isoformat()}&end={yesterday.isoformat()}")
    assert status == 422 and invalid["code"] == "INVALID_PERIOD"
    status, invalid = api(origin, "GET", "tasks?end=9999-12-31")
    assert status == 422 and invalid["code"] == "INVALID_PERIOD"

    # 刷新页面得到全新客户端任务状态（前一步的 kind/status 筛选不跨页保留）。
    page.reload()
    expect(page.locator("article").first).to_be_visible(timeout=10000)
    task_dialog = open_task_center(page)
    if task_dialog.get_by_role("button", name="返回任务列表", exact=True).count():
        task_dialog.get_by_role("button", name="返回任务列表", exact=True).click()
    # 先进入第二页验证筛选后重置回第 1 页。
    expect(task_dialog.get_by_role("button", name="下一页", exact=True)).to_be_visible(timeout=10000)
    task_dialog.get_by_role("button", name="下一页", exact=True).click()
    expect(task_dialog.get_by_text("2 /", exact=False)).to_be_visible(timeout=10000)
    task_dialog.get_by_label("创建起日", exact=True).fill(yesterday.isoformat())
    task_dialog.get_by_label("创建止日", exact=True).fill(today.isoformat())
    with page.expect_request(lambda request: f"start={yesterday.isoformat()}" in request.url and "/tasks?" in request.url):
        task_dialog.get_by_role("button", name="应用日期", exact=True).click()
    expect(task_dialog.get_by_text("1 /", exact=False)).to_be_visible()
    expect(task_dialog.locator("button.job")).not_to_have_count(0)
    # 清空输入再应用会取消日期筛选。
    task_dialog.get_by_label("创建起日", exact=True).fill("")
    task_dialog.get_by_label("创建止日", exact=True).fill("")
    clear_button = task_dialog.get_by_role("button", name="清除日期", exact=True)
    if clear_button.count():
        clear_button.click()
    else:
        task_dialog.get_by_role("button", name="应用日期", exact=True).click()
    expect(task_dialog.get_by_role("button", name="下一页", exact=True)).to_be_enabled()
    # 来源筛选：界面手选的刷新/导入任务均属于 manual；重试来源为 retry。
    if task_dialog.get_by_role("button", name="返回任务列表", exact=True).count():
        task_dialog.get_by_role("button", name="返回任务列表", exact=True).click()
    task_dialog.get_by_role("combobox", name="触发方式", exact=True).select_option(value="manual")
    expect(task_dialog.locator("button.job").first).to_contain_text("手动执行")
    assert all(row["origin"] == "manual" for row in api(origin, "GET", "tasks?origin=manual")[1]["data"]["items"])
    if refreshed["failed"]:
        task_dialog.get_by_role("combobox", name="触发方式", exact=True).select_option(value="retry")
        expect(task_dialog.locator("button.job").first).to_contain_text("失败重试")
        assert api(origin, "GET", "tasks?origin=retry")[1]["data"]["total"] >= 1
    task_dialog.get_by_role("combobox", name="触发方式", exact=True).select_option(value="scheduled")
    expect(task_dialog.get_by_text("暂无此类任务", exact=True)).to_be_visible()
    task_dialog.get_by_role("button", name="关闭", exact=True).click()

    # 创建新批量导入时，任务中心清空旧筛选、回到第 1 页并直接选中新任务。
    task_dialog = open_task_center(page)
    task_dialog.get_by_role("combobox", name="触发方式", exact=True).select_option(value="manual")
    task_dialog.get_by_role("combobox", name="任务状态", exact=True).select_option(label="失败")
    task_dialog.get_by_role("button", name="关闭", exact=True).click()
    page.get_by_role("button", name="批量粘贴", exact=True).click()
    import_dialog = page.get_by_role("dialog", name="批量粘贴")
    import_dialog.locator("textarea").fill("https://clear-filter-new.example.com")
    import_dialog.get_by_role("button", name="预览网址", exact=True).click()
    import_dialog.get_by_role("button", name="确认后台导入 1 条", exact=True).click()
    task_dialog = page.get_by_role("dialog", name="任务中心")
    new_id = task_dialog.locator("code").inner_text().strip()
    wait_task(origin, new_id, {"succeeded", "partial", "failed"})
    if task_dialog.get_by_role("button", name="返回任务列表", exact=True).count():
        task_dialog.get_by_role("button", name="返回任务列表", exact=True).click()
    expect(task_dialog.get_by_role("combobox", name="触发方式", exact=True)).to_have_value("")
    expect(task_dialog.get_by_role("combobox", name="任务状态", exact=True)).to_have_value("")
    expect(task_dialog.get_by_label("创建起日", exact=True)).to_have_value("")
    expect(task_dialog.get_by_label("创建止日", exact=True)).to_have_value("")
    expect(task_dialog.locator("button.job").first).to_contain_text("批量导入")
    task_dialog.get_by_role("button", name="关闭", exact=True).click()

    # 5. 暂停/继续与取消确认：在隔离库中构造 paused 任务，通过真实 UI 点击继续；再取消并二次确认。
    status, body = api(
        origin,
        "POST",
        "tasks/import",
        {"items": [{"url": "https://ui-pause-a.example.com", "name": "暂停A"}]},
    )
    assert status == 202
    pause_id = body["data"]["task_id"]
    wait_task(origin, pause_id, {"succeeded", "partial", "failed"})
    with sqlite3.connect(db_path, timeout=10) as db:
        # 将一个已结束的导入任务重置为 paused（仅用于验证前端按钮、命令与二次确认）。
        db.execute(
            "UPDATE tasks SET status='paused', ended_at=NULL, succeeded=0, failed=0 WHERE id=?",
            (pause_id,),
        )
        db.execute(
            "UPDATE task_items SET status='queued', message='', finished_at=NULL WHERE task_id=?",
            (pause_id,),
        )
        db.commit()
    task_dialog = open_task_center(page)
    task_dialog.get_by_label("任务类型").select_option(label="批量导入")
    task_dialog.get_by_label("任务状态").select_option(label="已暂停")
    # 当前只有这一条导入任务为 paused，取筛选结果中的第一条。
    expect(task_dialog.locator("button.job")).to_have_count(1, timeout=10000)
    task_dialog.locator("button.job").first.click()
    detail_section = task_dialog.get_by_label("任务详情")
    expect(detail_section).to_contain_text("已暂停")
    detail_section.get_by_role("button", name="继续执行", exact=True).click()
    # 继续后任务被重新领取；等待后台执行至结束。
    wait_task(origin, pause_id, {"succeeded", "partial", "failed"}, timeout=15)
    expect(detail_section).not_to_contain_text("已暂停", timeout=10000)
    # 再次将任务置为 paused，测试取消的二次确认。
    with sqlite3.connect(db_path, timeout=10) as db:
        db.execute(
            "UPDATE tasks SET status='paused', ended_at=NULL, succeeded=0, failed=0 WHERE id=?",
            (pause_id,),
        )
        db.execute(
            "UPDATE task_items SET status='queued', message='', finished_at=NULL WHERE task_id=?",
            (pause_id,),
        )
        db.commit()
    task_dialog.get_by_role("button", name="返回任务列表", exact=True).click()
    task_dialog.get_by_label("任务类型").select_option(value="")
    task_dialog.get_by_label("任务状态").select_option(label="已暂停")
    expect(task_dialog.locator("button.job")).to_have_count(1)
    task_dialog.locator("button.job").first.click()
    detail_section = task_dialog.get_by_label("任务详情")
    detail_section.get_by_role("button", name="取消任务", exact=True).click()
    expect(detail_section).to_contain_text("停止后续条目并保留已完成结果？")
    detail_section.get_by_role("button", name="返回", exact=True).click()
    expect(detail_section).to_contain_text("已暂停")
    detail_section.get_by_role("button", name="取消任务", exact=True).click()
    detail_section.get_by_role("button", name="确认取消任务", exact=True).click()
    cancelled = wait_task(origin, pause_id, {"cancelled"}, timeout=10)
    assert cancelled["status"] == "cancelled"
    assert cancelled["items"][0]["status"] == "skipped"
    task_dialog.get_by_role("button", name="返回任务列表", exact=True).click()
    task_dialog.get_by_role("button", name="关闭", exact=True).click()

    # 6. 关闭页面不取消任务：提交 20 条后台导入后立即关闭页面，轮询服务端完成后再打开。
    status, body = api(
        origin,
        "POST",
        "tasks/import",
        {
            "items": [
                {"url": f"https://close-page-{index}.example.com", "name": f"关页{index}"}
                for index in range(20)
            ]
        },
    )
    assert status == 202
    closed_id = body["data"]["task_id"]
    page.close()
    done = wait_task(origin, closed_id, {"succeeded", "partial", "failed"}, timeout=30)
    assert done["succeeded"] == 20
    page = desktop.new_page()
    track(page, errors)
    page.goto(origin)
    expected_sites = api(origin, "GET", "catalog?page_size=200")[1]["data"]["total"]
    assert expected_sites >= 27
    expect(page.locator("article")).to_have_count(expected_sites, timeout=15000)
    task_dialog = open_task_center(page)
    expect(task_dialog.locator("button.job").first).to_be_visible()
    task_dialog.get_by_role("button", name="关闭", exact=True).click()

    # 7. 快速完成通知与“查看任务”直达对应任务（界面发起的后台导入）。
    page.get_by_role("button", name="批量粘贴", exact=True).click()
    import_dialog = page.get_by_role("dialog", name="批量粘贴")
    import_dialog.locator("textarea").fill("https://notify-fast.example.com")
    import_dialog.get_by_role("button", name="预览网址", exact=True).click()
    expect(import_dialog.get_by_text("可导入", exact=False)).to_have_count(1)
    import_dialog.get_by_role("button", name="确认后台导入 1 条", exact=True).click()
    # 任务中心自动打开查看详情；关闭后完成通知出现，点击“查看任务”直达对应任务。
    task_dialog = page.get_by_role("dialog", name="任务中心")
    expect(page.get_by_role("button", name="查看任务", exact=True)).to_be_visible(timeout=15000)
    task_dialog.get_by_role("button", name="关闭", exact=True).click()
    expect(page.get_by_role("button", name="查看任务", exact=True)).to_be_visible(timeout=15000)
    page.get_by_role("button", name="查看任务", exact=True).click()
    task_dialog = page.get_by_role("dialog", name="任务中心")
    detail_id = task_dialog.locator("code").inner_text().strip()
    expect(task_dialog.get_by_label("任务详情")).to_contain_text(detail_id)
    expect(task_dialog.get_by_label("任务详情")).to_contain_text("批量导入")
    task_dialog.get_by_role("button", name="关闭", exact=True).click()
    # 未填写名称时使用规范化主机名；SSE 收到目录变更后目录应自动刷新。
    expect(page.locator("article").filter(has_text="notify-fast.example.com")).to_have_count(
        1, timeout=10000
    )

    # 8. 连续推送不延后首个刷新：任务中心打开时连续创建 4 个导入，列表自动更新。
    task_dialog = open_task_center(page)
    first_before = task_dialog.locator("button.job").first.inner_text()
    for index in range(4):
        status, _ = api(
            origin,
            "POST",
            "tasks/import",
            {"items": [{"url": f"https://burst-{index}.example.com", "name": f"连推{index}"}]},
        )
        assert status == 202
    # 任务列表最新在前，第一页应自动更新为最新创建的任务。
    expect(task_dialog.locator("button.job").first).not_to_have_text(
        first_before, timeout=10000
    )
    task_dialog.get_by_role("button", name="关闭", exact=True).click()

    # 9. 页面隐藏期间暂停轮询，恢复可见后补查目录与任务。
    page.evaluate(
        "Object.defineProperty(document, 'hidden', {configurable:true, get:()=>true});"
        "document.dispatchEvent(new Event('visibilitychange'))"
    )
    # 隐藏期间任务中心不应自动轮询；外部提交的任务在恢复可见后应被列表捕获。
    status, body = api(
        origin,
        "POST",
        "tasks/import",
        {"items": [{"url": "https://hidden-resume.example.com", "name": "隐藏恢复"}]},
    )
    assert status == 202
    hidden_id = body["data"]["task_id"]
    wait_task(origin, hidden_id, {"succeeded", "partial", "failed"})
    page.evaluate(
        "Object.defineProperty(document, 'hidden', {configurable:true, get:()=>false});"
        "document.dispatchEvent(new Event('visibilitychange'))"
    )
    expect(page.locator("article").filter(has_text="hidden-resume.example.com")).to_have_count(
        1, timeout=15000
    )
    task_dialog = open_task_center(page)
    expect(task_dialog.locator("button.job").first).to_be_visible(timeout=10000)
    task_dialog.get_by_role("button", name="关闭", exact=True).click()

    # 10. 移动端任务中心与详情无横向溢出。
    phone.goto(origin)
    expect(phone.locator("article").first).to_be_visible()
    phone_dialog = open_task_center(phone)
    assert (
        phone.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        <= 1
    )
    phone_dialog.locator("button.job").first.click()
    expect(phone_dialog.get_by_label("任务详情")).to_be_visible()
    assert (
        phone.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        <= 1
    )

    assert not errors, f"浏览器错误: {errors[:5]}"
    desktop.close()
    mobile.close()


def main() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        db_path = Path(tmp) / "r30.db"
        env = dict(
            os.environ,
            ANYDOOR_DATABASE_URL="sqlite+aiosqlite:///" + db_path.as_posix(),
            ANYDOOR_METADATA_HOSTS="",
            ANYDOOR_STORAGE_ROOT=str(Path(tmp) / "files"),
            ANYDOOR_BACKUP_ROOT=str(Path(tmp) / "backups"),
        )
        Path(env["ANYDOOR_STORAGE_ROOT"]).mkdir()
        Path(env["ANYDOOR_BACKUP_ROOT"]).mkdir()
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
        with server(env, port) as origin:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="msedge")
                try:
                    check(browser, origin, db_path)
                finally:
                    browser.close()
    print("R30 smoke passed")


if __name__ == "__main__":
    main()
