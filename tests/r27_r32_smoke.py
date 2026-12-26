"""R27 图标/文件/备份与 R32 同源安全、CSP 隔离浏览器验收。"""

import io
import json
import os
import socket
import sqlite3
import subprocess
import http.client
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from PIL import Image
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
        with urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())
    except HTTPError as error:
        return error.code, json.loads(error.read())


def image_bytes(width: int = 80, height: int = 80, color: tuple[int, int, int] = (30, 120, 210)) -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (width, height), color).save(output, format="PNG")
    return output.getvalue()


def wait_task(origin: str, task_id: str, timeout: float = 15) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        status, body = api(origin, "GET", f"tasks/{task_id}")
        if status == 200 and body["data"]["status"] in {"succeeded", "partial", "failed", "cancelled"}:
            return body["data"]
        time.sleep(0.05)
    raise AssertionError(f"任务 {task_id} 未完成")


def check_api_security(origin: str) -> None:
    """R32：安全响应头、请求 ID、跨源/重复 Origin/简单表单拒绝。"""
    with urlopen(origin + "/api/v1/catalog", timeout=5) as response:
        headers = response.headers
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert headers["X-Frame-Options"] == "DENY"
        assert headers["Referrer-Policy"] == "no-referrer"
        assert headers["Cross-Origin-Resource-Policy"] == "same-origin"
        assert headers["Permissions-Policy"] == "camera=(), microphone=(), geolocation=(), payment=(), usb=()"
        assert headers["Content-Security-Policy"].startswith("default-src 'none'")
        request_id = headers["X-Request-ID"]
        assert len(request_id) == 36
        assert json.loads(response.read())["request_id"] == request_id

    origin_header = {"Origin": "https://evil.example.com"}
    status, body = api(origin, "POST", "categories", {"name": "跨源拒绝"}, origin_header)
    assert status == 403 and body["code"] == "ORIGIN_DENIED"
    status, _ = api(
        origin,
        "POST",
        "categories",
        {"name": "跨站简单表单"},
        {"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert status == 403
    # 重复 Origin 拒绝（原始 HTTP 头）。
    parsed = origin.removeprefix("http://")
    host, _, port_text = parsed.partition(":")
    connection = http.client.HTTPConnection(host, int(port_text), timeout=5)
    body = json.dumps({"name": "重复来源"}).encode()
    connection.putrequest("POST", "/api/v1/categories", skip_host=True)
    connection.putheader("Host", parsed)
    connection.putheader("Connection", "close")
    connection.putheader("Content-Type", "application/json")
    connection.putheader("Content-Length", str(len(body)))
    connection.putheader("Idempotency-Key", str(uuid4()))
    connection.putheader("Origin", origin)
    connection.putheader("Origin", origin)
    connection.endheaders(body)
    response = connection.getresponse()
    assert response.status in (400, 403), response.read()
    connection.close()


def track(page: Page, errors: list[str]) -> None:
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on(
        "console",
        lambda event: errors.append(event.text)
        if event.type == "error" and "status of 409" not in event.text
        else None,
    )
    page.set_default_timeout(10000)


def check_browser(browser: Browser, origin: str, tmp_path: Path) -> None:
    errors: list[str] = []
    context = browser.new_context(viewport={"width": 1440, "height": 900}, accept_downloads=True)
    page = context.new_page()
    track(page, errors)
    mobile = browser.new_context(viewport={"width": 390, "height": 844})
    phone = mobile.new_page()
    track(phone, errors)
    # 预置两个站点。
    for index in range(2):
        status, _ = api(
            origin,
            "POST",
            "websites",
            {
                "url": f"https://r27-{index}.example.com",
                "name": f"R27站点{index}",
                "description": f"描述{index}",
            },
        )
        assert status == 201
    page.goto(origin)
    expect(page.locator("article")).to_have_count(2)
    # R32：CSP 下页面、搜索 Worker、SSE、主题切换、样式均正常且无 CSP 控制台错误。
    assert page.evaluate("typeof Worker") == "function"
    page.get_by_label("搜索网站", exact=True).fill("r27")
    expect(page.locator("article")).to_have_count(2)
    page.get_by_label("搜索网站", exact=True).fill("")
    page.get_by_role("button", name="个人设置", exact=True).click()
    personal = page.get_by_role("dialog", name="个人设置")
    expect(personal).to_be_visible()
    personal.get_by_label("外观").select_option("dark")
    expect(page.locator("html")).to_have_attribute("data-theme", "dark")
    personal.get_by_role("button", name="完成", exact=True).click()
    # 上传背景图：CSP 允许 data/blob 图片；恢复默认背景。
    page.get_by_role("button", name="个人设置", exact=True).click()
    bg_file = tmp_path / "bg.png"
    bg_file.write_bytes(image_bytes(120, 80, (10, 90, 150)))
    personal.get_by_label("选择背景图片").set_input_files(bg_file)
    expect(personal.get_by_alt_text("当前背景预览")).to_be_visible(timeout=10000)
    personal.get_by_role("button", name="恢复默认背景", exact=True).click()
    personal.get_by_role("button", name="完成", exact=True).click()

    # R27：详情预览并确认替换图标。
    page.locator("article").first.get_by_role("button", name="查看详情", exact=True).click()
    detail_dialog = page.get_by_role("dialog")
    expect(detail_dialog).to_be_visible()
    icon_file = tmp_path / "icon.png"
    icon_file.write_bytes(image_bytes(160, 120, (220, 50, 40)))
    detail_dialog.get_by_label("上传网站图标").set_input_files(icon_file)
    expect(detail_dialog.get_by_alt_text("图标裁剪预览")).to_be_visible()
    detail_dialog.get_by_role("button", name="确认替换图标", exact=True).click()
    expect(detail_dialog).to_be_hidden(timeout=10000)
    expect(page.locator("article img").first).to_be_visible()
    # 关闭详情后重新打开，图标仍保留。
    article = page.locator("article").first
    article.get_by_role("button", name="查看详情", exact=True).click()
    detail_dialog = page.get_by_role("dialog")
    expect(detail_dialog.get_by_label("手动图标")).to_be_visible()
    detail_dialog.get_by_role("button", name="关闭", exact=True).click()

    # 文件管理：占用统计、同图多站、完整性检查。
    page.locator("article").nth(1).get_by_role("button", name="查看详情", exact=True).click()
    detail_dialog = page.get_by_role("dialog")
    detail_dialog.get_by_label("上传网站图标").set_input_files(icon_file)
    detail_dialog.get_by_role("button", name="确认替换图标", exact=True).click()
    expect(detail_dialog).to_be_hidden(timeout=10000)
    page.get_by_role("button", name="文件管理", exact=True).click()
    file_dialog = page.get_by_role("dialog", name="文件管理")
    expect(file_dialog).to_be_visible()
    expect(file_dialog).to_contain_text("1 个文件", timeout=10000)
    expect(file_dialog).to_contain_text("被引用 2 次")
    expect(file_dialog).to_contain_text("去重节省")
    # 存储卷容量与缩略图缓存：读取缩略图后缓存计数增加；二次确认清缓存、取消无请求、确认后按需重建。
    expect(file_dialog).to_contain_text("存储卷可用空间", timeout=10000)
    assert "未知" not in file_dialog.inner_text() or "字节" in file_dialog.inner_text()
    expect(file_dialog).to_contain_text("服务端缩略图缓存", timeout=10000)
    icon_urls = page.locator("article img:not([src^='data:'])").evaluate_all(
        "els => els.map(el => ({src: el.currentSrc || el.src, srcset: el.getAttribute('srcset'), loading: el.getAttribute('loading')}))"
    )
    assert icon_urls and all("/files/" in item["src"] or "/files/" in (item["srcset"] or "") for item in icon_urls)
    assert all(item["srcset"] and "side=144" in item["srcset"] and item["loading"] == "lazy" for item in icon_urls)
    page.wait_for_timeout(500)
    with page.expect_request(lambda request: request.url.endswith("/files/usage")) as usage_before:
        file_dialog.get_by_role("button", name="刷新占用", exact=True).click()
    usage_text = file_dialog.inner_text()
    assert "服务端缩略图缓存" in usage_text
    # 已显示图标请求 48/96/144 中的尺寸，占用返回字节数与限额。
    cache_before = api(origin, "GET", "files/usage")[1]["data"]["thumbnails"]
    assert cache_before["items"] >= 1 and cache_before["bytes"] > 0 and cache_before["limit"] == 8 * 1024**2
    # 打开“按需重建缩略图”二次确认，先取消，不发送 DELETE。
    delete_requests: list[str] = []
    page.on("request", lambda request: delete_requests.append(request.url) if request.method == "DELETE" and "cache/thumbnails" in request.url else None)
    rebuild_button = file_dialog.get_by_role("button", name="按需重建缩略图", exact=True)
    if rebuild_button.is_enabled():
        rebuild_button.click()
        expect(file_dialog).to_contain_text("清除全员共用的服务端缩略图缓存", timeout=10000)
        file_dialog.get_by_role("button", name="取消", exact=True).click()
        page.wait_for_timeout(200)
        assert delete_requests == []
        # 再次打开并确认：清空内存副本，原图与站点链接不变，后续读取按需重建。
        originals_before = api(origin, "GET", "catalog?page_size=200")[1]["data"]
        file_dialog.get_by_role("button", name="按需重建缩略图", exact=True).click()
        with page.expect_response(lambda response: "cache/thumbnails" in response.url and response.request.method == "DELETE") as cleared_resp:
            file_dialog.get_by_role("button", name="确认清除缩略图缓存", exact=True).click()
        assert cleared_resp.value.status == 200
        expect(file_dialog).to_contain_text("已清除服务端缩略图缓存", timeout=10000)
        assert api(origin, "GET", "catalog?page_size=200")[1]["data"] == originals_before
        assert api(origin, "GET", "files/usage")[1]["data"]["thumbnails"]["items"] == 0
    # 清空后不刷新页面：让浏览器读取新尺寸/不带缓存的缩略图，服务端按需重建。
    file_dialog.get_by_role("button", name="关闭", exact=True).click()
    site_icon_url = page.locator("article img").first.get_attribute("src") or ""
    assert "side=48" in site_icon_url
    page.evaluate(
        "async (url) => { const r = await fetch(url + '&nocache=' + Date.now(), {cache: 'reload'}); await r.arrayBuffer(); }",
        site_icon_url,
    )
    page.wait_for_timeout(200)
    assert api(origin, "GET", "files/usage")[1]["data"]["thumbnails"]["items"] >= 1
    page.get_by_role("button", name="文件管理", exact=True).click()
    file_dialog = page.get_by_role("dialog", name="文件管理")
    expect(file_dialog).to_be_visible()
    file_dialog.get_by_role("button", name="后台检查第 1 批", exact=True).click()
    task_dialog = page.get_by_role("dialog", name="任务中心")
    expect(task_dialog).to_be_visible()
    task_id = task_dialog.locator("code").inner_text().strip()
    result = wait_task(origin, task_id)
    assert result["kind"] == "integrity" and result["succeeded"] == 1
    task_dialog.get_by_role("button", name="关闭", exact=True).click()
    if file_dialog.is_visible():
        file_dialog.get_by_role("button", name="关闭", exact=True).click()
    # R30/R27：文件管理新增缩略图重建区块；按批次提交真实 thumbnails 任务并进入详情。
    page.get_by_role("button", name="文件管理", exact=True).click()
    file_dialog = page.get_by_role("dialog", name="文件管理")
    expect(file_dialog).to_be_visible()
    rebuild_section = file_dialog.get_by_role("heading", name="缩略图重建", exact=True)
    expect(rebuild_section).to_be_visible()
    expect(file_dialog).to_contain_text("原图、共享引用与文件登记保持不变")
    expect(file_dialog.get_by_role("button", name="后台检查第 1 批", exact=True)).to_be_enabled()
    thumbnail_button = file_dialog.get_by_role("button", name="后台重建第 1 批缩略图", exact=True)
    expect(thumbnail_button).to_be_enabled()
    before_thumbnail_catalog = api(origin, "GET", "catalog?page_size=200")[1]["data"]
    thumbnail_button.click()
    task_dialog = page.get_by_role("dialog", name="任务中心")
    expect(task_dialog).to_be_visible()
    thumbnail_id = task_dialog.locator("code").inner_text().strip()
    thumbnail_result = wait_task(origin, thumbnail_id)
    assert thumbnail_result["kind"] == "thumbnails" and thumbnail_result["succeeded"] == 1
    assert thumbnail_result["items"][0]["message"] == "缩略图已重建"
    expect(task_dialog.get_by_label("任务详情")).to_contain_text("缩略图重建")
    expect(task_dialog.get_by_label("任务详情")).to_contain_text("缩略图已重建")
    assert api(origin, "GET", "catalog?page_size=200")[1]["data"] == before_thumbnail_catalog
    usage_after_rebuild = api(origin, "GET", "files/usage")[1]["data"]
    assert usage_after_rebuild["objects"] == 1 and usage_after_rebuild["thumbnails"]["items"] >= 5
    task_dialog.get_by_role("button", name="关闭", exact=True).click()
    if file_dialog.is_visible():
        file_dialog.get_by_role("button", name="关闭", exact=True).click()

    # 备份：任务中心创建共享备份，备份中心下载并预览恢复。
    page.get_by_role("button", name="任务中心", exact=True).click()
    task_dialog = page.get_by_role("dialog", name="任务中心")
    expect(task_dialog).to_be_visible()
    task_dialog.get_by_role("button", name="创建共享备份", exact=True).click()
    backup_id = task_dialog.locator("code").inner_text().strip()
    backup_detail = wait_task(origin, backup_id, timeout=30)
    assert backup_detail["kind"] == "backup" and backup_detail["status"] == "succeeded"
    task_dialog.get_by_role("button", name="关闭", exact=True).click()
    page.get_by_role("button", name="备份中心", exact=True).click()
    backup_dialog = page.get_by_role("dialog", name="备份中心")
    expect(backup_dialog).to_be_visible()
    expect(backup_dialog).to_contain_text("保留", timeout=10000)
    expect(backup_dialog.locator("article")).to_have_count(1)
    # 统计与来源：已登记 1 份、最近结果成功、成功率 100.0%（1 / 1），生成行显示手动执行与耗时。
    expect(backup_dialog).to_contain_text("已登记 1 份备份", timeout=10000)
    expect(backup_dialog).to_contain_text("最近生成结果 成功")
    expect(backup_dialog).to_contain_text("生成成功率 100.0%（1 / 1）")
    expect(backup_dialog.locator("article").first).to_contain_text("手动执行")
    expect(backup_dialog.locator("article").first).to_contain_text("耗时")
    # 按需盘点全部备份空间：点击后仅在登记 ZIP 统计，未校验内容，含缺失计数和可用空间。
    backup_usage = backup_dialog.get_by_role("region", name="备份空间")
    expect(backup_usage).to_be_visible()
    backup_usage.get_by_role("button", name="盘点全部备份空间", exact=True).click()
    expect(backup_usage.get_by_role("status")).to_contain_text("上次盘点的 1 份 ZIP 共", timeout=10000)
    expect(backup_usage.get_by_role("status")).to_contain_text("另有 0 份文件不可用")
    expect(backup_usage.get_by_role("status")).to_contain_text("备份卷可用空间")
    # 独立“校验文件完整性”按钮：返回格式、版本、计数摘要，不改变目录。
    catalog_before_verify = api(origin, "GET", "catalog?page_size=200")[1]["data"]
    verify_region = backup_dialog.locator("article").first
    verify_region.get_by_role("button", name="校验文件完整性", exact=True).click()
    integrity_status = verify_region.get_by_role("status")
    expect(integrity_status).to_contain_text("校验通过", timeout=10000)
    expect(integrity_status).to_contain_text("数据库版本 00")
    expect(integrity_status).to_contain_text("网站 2")
    expect(integrity_status).to_contain_text("文件 1")
    assert api(origin, "GET", "catalog?page_size=200")[1]["data"] == catalog_before_verify
    # 不存在的备份校验返回 409 BACKUP_INVALID，不泄露内部路径。
    missing_status, missing_body = api(origin, "GET", f"backups/{uuid4()}/verification")
    assert missing_status == 409 and missing_body["code"] == "BACKUP_INVALID"
    # 编辑名称并锁定。
    backup_dialog.get_by_role("button", name="编辑与锁定", exact=True).click()
    backup_dialog.get_by_label("名称").fill("上线前备份")
    backup_dialog.get_by_text("锁定，免于到期清理").click()
    backup_dialog.get_by_role("button", name="保存共享备份信息", exact=True).click()
    expect(backup_dialog).to_contain_text("上线前备份", timeout=10000)
    expect(backup_dialog).to_contain_text("已锁定")
    # 备份计划只读展示与保留天数修改（从全局设置中打开时使用可编辑表单）。
    expect(backup_dialog.get_by_role("region", name="自动备份计划")).to_contain_text("每天")
    plan_status, plan_before = api(origin, "GET", "backup-plan")
    assert plan_status == 200 and plan_before["data"]["retention_days"] == 30
    # 下载 ZIP。
    with page.expect_download() as download_info:
        backup_dialog.get_by_role("link", name="下载 ZIP", exact=False).click()
    downloaded = Path(download_info.value.path())
    assert downloaded.read_bytes()[:2] == b"PK"
    backup_zip = tmp_path / "downloaded-backup.zip"
    backup_zip.write_bytes(downloaded.read_bytes())
    before_upload = api(origin, "GET", "catalog?page_size=200")[1]["data"]
    before_backup_count = api(origin, "GET", "backups")[1]["data"]["items"]
    # 上传备份 ZIP：错误扩展名本地拒绝；合法 ZIP 上传并校验，不自动恢复；支持停止等待后核对清单。
    backup_upload = backup_dialog.locator("details", has=page.locator("summary", has_text="上传备份 ZIP"))
    backup_upload.locator("summary").click()
    wrong_file = tmp_path / "wrong.txt"
    wrong_file.write_text("not a zip", encoding="utf-8")
    backup_upload.get_by_label("选择备份 ZIP").set_input_files(wrong_file)
    expect(backup_upload).to_contain_text("请选择不超过 128 MiB 的非空 ZIP 文件")
    # 先注入延迟响应，上传后点击停止等待，提示服务端可能已完成登记，目录不变。
    upload_started: list = []
    release_upload: list = []

    def delay_upload(route):
        upload_started.append(route)
        release_upload.append(route)

    page.route("**/backups/upload", delay_upload, times=1)
    backup_upload.get_by_label("选择备份 ZIP").set_input_files(backup_zip)
    backup_upload.get_by_role("button", name="上传并校验", exact=True).click()
    expect(backup_upload.locator('progress[aria-label="上传进度"]')).to_be_visible(timeout=10000)
    backup_upload.get_by_role("button", name="停止等待", exact=True).click()
    expect(backup_upload).to_contain_text("已停止等待，请核对清单")
    assert api(origin, "GET", "catalog?page_size=200")[1]["data"] == before_upload
    # 释放挂起请求（浏览器已 abort，服务端可能已登记或失败），清单可重新核对。
    for route in release_upload:
        try:
            route.continue_()
        except Exception:
            pass
    page.unroute("**/backups/upload", delay_upload)
    backup_dialog.get_by_role("button", name="重新核对清单", exact=True).click()
    expect(backup_dialog).to_contain_text("保留 30 天", timeout=10000)
    # 正常上传同一备份包：新任务、默认锁定、不自动恢复，且下载字节与上传包一致。
    backup_upload.get_by_label("选择备份 ZIP").set_input_files(backup_zip)
    backup_upload.get_by_role("button", name="上传并校验", exact=True).click()
    expect(backup_upload.get_by_role("status")).to_contain_text("校验通过，备份已锁定", timeout=30000)
    expect(backup_dialog.locator("article")).to_have_count(2, timeout=10000)
    assert api(origin, "GET", "catalog?page_size=200")[1]["data"] == before_upload
    after_upload = api(origin, "GET", "backups")[1]["data"]["items"]
    assert len(after_upload) == len(before_backup_count) + 1
    uploaded_row = next(row for row in after_upload if row["id"] not in {b["id"] for b in before_backup_count})
    assert uploaded_row["locked"] is True and uploaded_row["name"] == "上传备份"
    upload_task_id = uploaded_row["id"]
    task_detail = wait_task(origin, upload_task_id)
    assert task_detail["kind"] == "backup" and task_detail["status"] == "succeeded"
    assert "尚未恢复" in task_detail["items"][0]["message"]
    with page.expect_download() as uploaded_download:
        backup_dialog.locator("article", has_text=uploaded_row["id"]).get_by_role("link", name="下载 ZIP").click()
    assert Path(uploaded_download.value.path()).read_bytes() == backup_zip.read_bytes()
    # 在全局设置中把保留天数改为 45，清单联动显示 45 天，已有 ZIP 不被删除。
    backup_dialog.get_by_role("button", name="关闭", exact=True).click()
    page.get_by_role("button", name="全局设置", exact=True).click()
    settings_dialog = page.get_by_role("dialog", name="全局设置")
    expect(settings_dialog).to_be_visible()
    settings_dialog.get_by_label("备份保留天数（未锁定备份到期自动清理）").fill("45")
    settings_dialog.get_by_role("button", name="保存备份计划", exact=True).click()
    settings_dialog.get_by_role("button", name="确认变更全员备份计划", exact=True).click()
    page.wait_for_timeout(800)
    assert api(origin, "GET", "backup-plan")[1]["data"]["retention_days"] == 45
    expect(settings_dialog).to_be_visible()
    settings_dialog.get_by_role("button", name="关闭", exact=True).click()
    page.get_by_role("button", name="备份中心", exact=True).click()
    backup_dialog = page.get_by_role("dialog", name="备份中心")
    expect(backup_dialog).to_contain_text("保留 45 天", timeout=10000)
    expect(backup_dialog).to_contain_text("将由系统按保留期自动清理")
    assert backup_zip.is_file() and backup_zip.stat().st_size > 0
    # 校验并预览网站差异。
    backup_dialog.locator("article", has_text="上线前备份").get_by_role(
        "button", name="校验并预览网站差异", exact=True
    ).click()
    preview = backup_dialog.get_by_role("region", name="恢复网站差异预览")
    expect(preview).to_be_visible()
    expect(preview).to_contain_text("当前 2 个网站", timeout=10000)
    expect(preview).to_contain_text("备份 2 个网站")
    expect(preview).to_contain_text("恢复空间预估", timeout=10000)
    expect(preview).to_contain_text("备份内全部逻辑数据为")
    expect(preview).to_contain_text("保护性备份估计峰值")
    expect(preview).to_contain_text("文件存储卷可用空间")
    preview.get_by_label("比较方式").select_option("full")
    expect(preview).to_contain_text("全量恢复会覆盖团队共享数据", timeout=10000)
    expect(preview).to_contain_text("保护性备份估计峰值", timeout=10000)
    preview.get_by_label("比较内容").select_option(label="分类")
    expect(preview).to_contain_text("分类差异预览", timeout=10000)
    preview.get_by_label("比较内容").select_option(label="图标与封面")
    expect(preview).to_contain_text("图标与封面差异预览", timeout=10000)
    backup_dialog.get_by_role("button", name="关闭", exact=True).click()

    # R08 图标取景：横图裁剪预览，调整缩放/位置、恢复居中，再确认上传。
    page.locator("article").first.get_by_role("button", name="查看详情", exact=True).click()
    detail_dialog = page.get_by_role("dialog")
    expect(detail_dialog.get_by_label("手动图标")).to_be_visible()
    wide_icon = tmp_path / "wide-icon.png"
    wide_icon.write_bytes(image_bytes(240, 120, (200, 40, 40)))
    detail_dialog.get_by_label("上传网站图标").set_input_files(wide_icon)
    expect(detail_dialog.get_by_alt_text("图标裁剪预览")).to_be_visible(timeout=10000)
    zoom = detail_dialog.get_by_label("缩放 100%")
    expect(zoom).to_be_visible()
    zoom.fill("200")
    expect(detail_dialog).to_contain_text("缩放 200%")
    detail_dialog.get_by_label("水平 50%").fill("0")
    expect(detail_dialog).to_contain_text("水平 0%")
    detail_dialog.get_by_role("button", name="恢复居中", exact=True).click()
    expect(detail_dialog).to_contain_text("缩放 100%")
    detail_dialog.get_by_role("button", name="确认替换图标", exact=True).click()
    expect(detail_dialog).to_be_hidden(timeout=10000)
    expect(page.locator("article img").first).to_be_visible()

    # 移动端：详情与文件管理无横向溢出。
    phone.goto(origin)
    expect(phone.locator("article").first).to_be_visible()
    phone.get_by_role("button", name="文件管理", exact=True).click()
    mobile_file = phone.get_by_role("dialog", name="文件管理")
    expect(mobile_file).to_be_visible()
    assert phone.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") <= 1
    mobile_file.get_by_role("button", name="关闭", exact=True).click()

    # 页面不应出现 CSP/脚本错误。
    assert not errors, f"浏览器错误: {errors[:5]}"
    context.close()
    mobile.close()


def main() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        tmp_path = Path(tmp)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        db_path = tmp_path / "r27r32.db"
        storage = tmp_path / "files"
        backups = tmp_path / "backups"
        storage.mkdir()
        backups.mkdir()
        env = dict(
            os.environ,
            ANYDOOR_DATABASE_URL="sqlite+aiosqlite:///" + db_path.as_posix(),
            ANYDOOR_STORAGE_ROOT=str(storage),
            ANYDOOR_BACKUP_ROOT=str(backups),
            ANYDOOR_METADATA_HOSTS="",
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
        with server(env, port) as origin:
            check_api_security(origin)
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="msedge")
                try:
                    check_browser(browser, origin, tmp_path)
                finally:
                    browser.close()
    print("R27/R32 smoke passed")


if __name__ == "__main__":
    main()
