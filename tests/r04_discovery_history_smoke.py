"""R04 发现历史隔离浏览器验收：提交、历史批次/详情、导出三格式、失败修正重试与响应式。

只使用临时 SQLite、临时存储/备份目录与随机回环端口；所有测试数据均为虚构。
"""

from __future__ import annotations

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
from zipfile import ZipFile

from playwright.sync_api import Browser, Page, expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"


@contextmanager
def server(env: dict[str, str], port: int):
    url = f"http://127.0.0.1:{port}"
    executable = BACKEND / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    process = subprocess.Popen(
        [str(executable), "-m", "uvicorn", "app.main:app", "--port", str(port), "--no-access-log"],
        cwd=BACKEND,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(180):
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
    headers = {"Content-Type": "application/json"}
    if key is not None:
        headers["Idempotency-Key"] = key
    request = Request(origin + "/api/v1/" + path, data=body, method=method, headers=headers)
    try:
        with urlopen(request, timeout=15) as response:
            return response.status, json.loads(response.read())
    except HTTPError as error:
        return error.code, json.loads(error.read())


def catalog_state(origin: str) -> tuple[list[dict], int]:
    status, payload = api(origin, "GET", "catalog?page_size=200")
    assert status == 200, payload
    status, state = api(origin, "GET", "catalog/state")
    assert status == 200, state
    return payload["data"]["items"], state["data"]["version"]


def wait_for(predicate, timeout: float = 20.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(0.15)
    raise AssertionError(f"等待超时：{last}")


def track(page: Page, errors: list[str]) -> None:
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_default_timeout(12000)


def xlsx_sheet(path: Path) -> str:
    with ZipFile(path) as archive:
        return archive.read("xl/worksheets/sheet1.xml").decode("utf-8")


def check(browser: Browser, origin: str, db_path: Path) -> None:
    errors: list[str] = []
    context = browser.new_context(viewport={"width": 1440, "height": 900}, accept_downloads=True)
    page = context.new_page()
    track(page, errors)

    # 预置分类与已收录站点，用于发现结果和未勾选历史快照。
    status, created = api(origin, "POST", "categories", {"name": "研发"}, str(uuid4()))
    assert status == 201, created
    dev = created["data"]["id"]
    status, existing = api(
        origin, "POST", "websites",
        {"url": "https://exists-history.example.com", "name": "已有站点", "category_id": dev},
        str(uuid4()),
    )
    assert status == 201, existing
    page.goto(origin)
    expect(page.locator("article").first).to_be_visible()
    expect(page.get_by_role("button", name="发现历史", exact=True)).to_be_enabled()

    # 初始空态。
    page.get_by_role("button", name="发现历史", exact=True).click()
    history = page.get_by_role("dialog", name="发现历史")
    expect(history).to_be_visible()
    expect(history).to_contain_text("暂无发现历史。确认收录后将在此记录批次与处理结果。")
    history.get_by_role("button", name="关闭", exact=True).click()
    expect(history).to_be_hidden()

    # 通过发现结果界面提交 3 条：2 条未收录勾选、1 条已收录未勾选；其中名称含公式前缀。
    page.get_by_role("button", name="发现结果", exact=True).click()
    discovery = page.get_by_role("dialog", name="发现结果")
    expect(discovery).to_be_visible()
    discovery.locator("textarea").fill(
        "https://alpha-history.example.com\t=甲站点\t内部工具\n"
        "https://beta-history.example.com\t乙站点\t代码托管\n"
        "https://exists-history.example.com\t已有站点\t\n"
    )
    discovery.get_by_role("button", name="识别并核对清单", exact=True).click()
    expect(discovery).to_contain_text("显示 3 / 3 条")
    result_rows = discovery.locator("article")
    expect(result_rows).to_have_count(3)
    submitted_boxes = result_rows.locator('input[type="checkbox"]')
    submitted_boxes.nth(0).check()
    submitted_boxes.nth(1).check()
    expect(submitted_boxes.nth(2)).to_be_disabled()
    expect(submitted_boxes.nth(2)).not_to_be_checked()
    discovery.get_by_label("网站名称").first.fill("=甲站点")
    discovery.get_by_label("确认分类").first.select_option(dev)
    expect(discovery).to_contain_text("已选 2 条")
    discovery.get_by_role("button", name="确认收录全部 2 个勾选项", exact=True).click()
    expect(discovery).to_be_hidden(timeout=20000)
    center = page.get_by_role("dialog", name="任务中心")
    if center.is_visible():
        center.get_by_role("button", name="关闭", exact=True).click()
        expect(center).to_be_hidden()
    wait_for(lambda: all(
        any(site["url"] == f"https://{slug}-history.example.com/" for site in catalog_state(origin)[0])
        for slug in ("alpha", "beta")
    ))
    # 发现结果提交后，页面上的“发现历史”应同步刷新出批次。
    page.get_by_role("button", name="发现历史", exact=True).click()
    history = page.get_by_role("dialog", name="发现历史")
    expect(history).to_be_visible()
    expect(history).to_contain_text("共 1 个批次")
    job = history.locator("button.job").first
    expect(job).to_contain_text("已提交 2 / 3 条")
    expect(job).to_contain_text("成功 2 · 失败 0")
    job.click()
    detail = history.get_by_label("批次详情")
    expect(detail).to_be_visible()
    table = history.get_by_label("批次快照与处理结果")
    expect(table).to_contain_text("https://alpha-history.example.com/")
    expect(table).to_contain_text("=甲站点")
    expect(table).to_contain_text("https://exists-history.example.com/")
    expect(table).to_contain_text("已收录")
    wait_for(lambda: all("成功" in text for text in history.get_by_label("批次快照与处理结果").inner_text().splitlines() if "alpha-history" in text or "beta-history" in text))
    before_items, before_version = catalog_state(origin)
    status, export_batch = api(origin, "GET", "discovery-history")
    assert status == 200, export_batch
    batch_id = export_batch["data"]["items"][0]["id"]

    # 三格式导出内容一致、CSV 公式防护、Excel 为合法单页工作簿，导出不修改目录。
    with page.expect_download() as download_info:
        history.get_by_role("button", name="导出批次 JSON", exact=True).click()
    exported_json_path = Path(download_info.value.path())
    assert download_info.value.suggested_filename == f"discovery-history-{batch_id}.json"
    exported = json.loads(exported_json_path.read_text(encoding="utf-8"))
    assert len(exported) == 3
    alpha = next(row for row in exported if row["url"] == "https://alpha-history.example.com/")
    assert alpha["name"] == "=甲站点"
    assert alpha["category"] == "研发"
    assert alpha["status"] == "ready" and alpha["selected"] is True
    assert alpha["result_status"] == "succeeded" and alpha["result_message"] == "导入成功"
    exists_row = next(row for row in exported if row["url"] == "https://exists-history.example.com/")
    assert exists_row["status"] == "exists" and exists_row["selected"] is False
    assert exists_row["result_status"] == "" and exists_row["result_message"] == ""
    assert all(set(row) == {
        "url", "name", "description", "type", "category", "status", "reason",
        "selected", "result_status", "result_message",
    } for row in exported)

    with page.expect_download() as csv_info:
        history.get_by_role("button", name="导出批次 CSV", exact=True).click()
    csv_path = Path(csv_info.value.path())
    assert csv_info.value.suggested_filename == f"discovery-history-{batch_id}.csv"
    assert csv_path.read_bytes()[:3] == b"\xef\xbb\xbf"
    csv_text = csv_path.read_text(encoding="utf-8-sig")
    lines = csv_text.splitlines()
    assert lines[0] == "网址,名称,描述,类型,分类,状态,依据,已提交,处理状态,处理结果"
    assert len(lines) == 4
    alpha_line = next(line for line in lines if "alpha-history" in line)
    assert "\"'=甲站点\"" in alpha_line or "\"'" in alpha_line and "'=甲站点" in alpha_line, alpha_line
    assert "\"是\"" in alpha_line and "\"succeeded\"" in alpha_line

    with page.expect_download() as xlsx_info:
        history.get_by_role("button", name="导出批次 Excel", exact=True).click()
    xlsx_path = Path(xlsx_info.value.path())
    assert xlsx_info.value.suggested_filename == f"discovery-history-{batch_id}.xlsx"
    assert xlsx_path.read_bytes()[:2] == b"PK"
    sheet_xml = xlsx_sheet(xlsx_path)
    assert "网址" in sheet_xml and "处理结果" in sheet_xml
    assert "=甲站点" in sheet_xml
    assert "导入成功" in sheet_xml
    after_items, after_version = catalog_state(origin)
    assert after_items == before_items and after_version == before_version
    history.get_by_role("button", name="关闭", exact=True).click()
    expect(history).to_be_hidden()

    # 通过 API 制造部分成功批次：第二项指向不存在的分类，使该项确定失败；历史详情可见“部分成功”和“分类已失效”。
    missing = str(uuid4())
    status, submitted = api(
        origin, "POST", "tasks/import",
        {
            "items": [
                {
                    "url": "https://gamma-history.example.com", "name": "成功丙", "description": "描述丙",
                    "category_id": dev, "owner": "发现维护人", "contact": "demo@example.com",
                },
                {
                    "url": "https://delta-history.example.com", "name": "待修正站点", "description": "描述丁",
                    "category_id": missing, "owner": "发现维护人", "contact": "demo@example.com",
                },
            ],
            "discovery": {
                "rows": [
                    {
                        "url": "https://gamma-history.example.com", "name": "成功丙", "description": "描述丙",
                        "type": "开发协作", "category_id": dev, "category": "研发", "status": "ready",
                        "reason": "内置产品识别 · 开发协作", "owner": "发现维护人",
                        "contact": "demo@example.com", "selected": True,
                    },
                    {
                        "url": "https://delta-history.example.com", "name": "待修正站点", "description": "描述丁",
                        "type": "其他网站", "category_id": missing, "category": "已失效分类",
                        "status": "ready", "reason": "按名称推荐", "owner": "发现维护人",
                        "contact": "demo@example.com", "selected": True,
                    },
                ],
            },
        },
        str(uuid4()),
    )
    assert status == 202, submitted
    fail_task = submitted["data"]["task_id"]
    wait_for(lambda: api(origin, "GET", f"tasks/{fail_task}")[1]["data"]["ended_at"] or False)
    status, task_state = api(origin, "GET", f"tasks/{fail_task}")
    assert task_state["data"]["status"] == "partial", task_state

    page.get_by_role("button", name="发现历史", exact=True).click()
    history = page.get_by_role("dialog", name="发现历史")
    expect(history).to_be_visible()
    expect(history).to_contain_text("共 2 个批次")
    history.locator("button.job").first.click()
    detail = history.get_by_label("批次详情")
    expect(detail).to_contain_text("部分成功")
    expect(detail).to_contain_text("分类已失效")
    retry_region = history.get_by_role("region", name="修正并重试失败项")
    expect(retry_region).to_contain_text("仅重试失败的 1 条")
    retry_region.get_by_label("修正名称").fill("修正后丁站点")
    retry_region.get_by_label("修正分类").select_option(dev)
    retry_region.get_by_label("修正维护人").fill("修正维护人")
    retry_region.get_by_role("button", name="仅重试这 1 条失败项", exact=True).click()
    expect(detail.get_by_role("status")).to_contain_text("已提交 1 条失败项重试，任务中心可查看结果。")
    wait_for(lambda: any(
        site["url"] == "https://delta-history.example.com/" and site["name"] == "修正后丁站点"
        and site["category_id"] == dev and site["owner"] == "修正维护人"
        for site in catalog_state(origin)[0]
    ))
    # “查看任务”打开任务中心并定位重试任务。
    detail.get_by_role("button", name="查看任务", exact=True).click()
    expect(history).to_be_hidden()
    tasks_dialog = page.get_by_role("dialog", name="任务中心")
    expect(tasks_dialog).to_be_visible()
    expect(tasks_dialog).to_contain_text("修正后丁站点")
    tasks_dialog.get_by_role("button", name="关闭", exact=True).click()
    expect(tasks_dialog).to_be_hidden()

    # 返回列表显示子批次“失败项重试 / 成功 1 · 失败 0”，原批次快照仍为失败。
    page.get_by_role("button", name="发现历史", exact=True).click()
    history = page.get_by_role("dialog", name="发现历史")
    expect(history).to_be_visible()
    expect(history).to_contain_text("共 3 个批次")
    child_job = history.locator("button.job").first
    expect(child_job).to_contain_text("失败项重试")
    expect(child_job).to_contain_text("成功 1 · 失败 0")
    parent_job = history.locator("button.job").nth(1)
    expect(parent_job).to_contain_text("成功 1 · 失败 1")
    parent_job.click()
    with page.expect_download() as parent_info:
        history.get_by_role("button", name="导出批次 JSON", exact=True).click()
    parent_export = json.loads(Path(parent_info.value.path()).read_text(encoding="utf-8"))
    delta = next(row for row in parent_export if row["url"] == "https://delta-history.example.com/")
    assert delta["name"] == "待修正站点" and delta["result_status"] == "failed"

    # 分页入口与刷新列表可见。
    history.get_by_role("button", name="返回历史列表", exact=True).click()
    history.get_by_role("button", name="刷新列表", exact=True).click()
    expect(history).to_contain_text("共 3 个批次")
    history.get_by_role("button", name="关闭", exact=True).click()
    expect(history).to_be_hidden()

    # 390×844 移动端：列表与详情可见、无页面或对话框横向溢出。
    mobile = browser.new_context(viewport={"width": 390, "height": 844}, accept_downloads=True)
    phone = mobile.new_page()
    track(phone, errors)
    phone.goto(origin)
    expect(phone.locator("article").first).to_be_visible()
    phone.get_by_role("button", name="发现历史", exact=True).click()
    phone_history = phone.get_by_role("dialog", name="发现历史")
    expect(phone_history).to_be_visible()
    expect(phone_history).to_contain_text("共 3 个批次")
    phone_history.locator("button.job").nth(1).click()
    expect(phone_history.get_by_label("批次详情")).to_be_visible()
    expect(phone_history).to_contain_text("分类已失效")
    metrics = phone.evaluate(
        """() => {
          const dialog = document.querySelector('dialog[open]');
          return {
            viewport: window.innerWidth,
            documentScroll: document.documentElement.scrollWidth,
            dialogScroll: dialog?.scrollWidth ?? 0,
            dialogClient: dialog?.clientWidth ?? 0,
          };
        }"""
    )
    assert metrics["documentScroll"] <= metrics["viewport"], metrics
    assert metrics["dialogScroll"] <= metrics["dialogClient"] + 1, metrics
    phone_history.get_by_role("button", name="关闭", exact=True).click()
    expect(phone_history).to_be_hidden()
    # 确认数据库里发现历史与任务记录留存（隔离库）。
    import sqlite3

    with sqlite3.connect(db_path, timeout=10) as db:
        assert db.execute("SELECT count(*) FROM discovery_batches").fetchone() == (3,)
        assert db.execute("SELECT count(*) FROM tasks").fetchone()[0] >= 3
    assert not errors, f"浏览器错误：{errors[:5]}"
    mobile.close()
    context.close()


def main() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        tmp_path = Path(tmp)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        db_path = tmp_path / "r04-discovery-history.db"
        storage = tmp_path / "files"
        backups = tmp_path / "backups"
        storage.mkdir()
        backups.mkdir()
        env = dict(
            os.environ,
            ANYDOOR_DATABASE_URL="sqlite+aiosqlite:///" + db_path.as_posix(),
            ANYDOOR_METADATA_HOSTS="",
            ANYDOOR_STORAGE_ROOT=str(storage),
            ANYDOOR_BACKUP_ROOT=str(backups),
        )
        executable = BACKEND / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        subprocess.run(
            [str(executable), "-m", "alembic", "upgrade", "head"],
            cwd=BACKEND,
            env=env,
            check=True,
        )
        with server(env, port) as origin, sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="msedge")
            try:
                check(browser, origin, db_path)
            finally:
                browser.close()
    print("R04 discovery history smoke passed")


if __name__ == "__main__":
    main()
