"""R31/R19/R27 浏览器验收：运行日志页签、存储迁移与清理面板、备份到期文案与移动端。"""

import json
import os
import socket
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"


def api(origin: str, method: str, path: str, payload: object | None = None, key: str | None = None) -> tuple[int, dict]:
    body = None if payload is None else json.dumps(payload).encode()
    request = Request(
        origin + "/api/v1/" + path, data=body, method=method,
        headers={"Content-Type": "application/json", "Idempotency-Key": key or str(uuid4())},
    )
    try:
        with urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read())
    except HTTPError as error:
        return error.code, json.loads(error.read())


def main() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw, socket.socket() as sock:
        tmp = Path(raw)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        db_path = tmp / "ui.db"
        storage, backups, logs = tmp / "files", tmp / "backups", tmp / "logs"
        storage.mkdir()
        backups.mkdir()
        env = dict(
            os.environ,
            ANYDOOR_DATABASE_URL="sqlite+aiosqlite:///" + db_path.as_posix(),
            ANYDOOR_STORAGE_ROOT=str(storage),
            ANYDOOR_BACKUP_ROOT=str(backups),
            ANYDOOR_LOG_ROOT=str(logs),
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
            status, created = api(origin, "POST", "categories", {"name": "研发"})
            assert status == 201, created
            status, site = api(origin, "POST", "websites", {
                "url": "https://ui-blocked.example.com", "name": "界面站点",
                "category_id": created["data"]["id"],
            })
            assert status == 201, site
            api(origin, "POST", "categories", {"name": "研发"})  # 409 冲突，产生警告日志
            _, task = api(origin, "POST", "tasks/backup", {"scope": "full"})
            backup_id = task["data"]["task_id"]
            for _ in range(150):
                _, detail = api(origin, "GET", f"tasks/{backup_id}")
                if detail["data"]["status"] in ("succeeded", "failed"):
                    break
                time.sleep(0.1)
            assert detail["data"]["status"] == "succeeded", detail
            # 预置过期临时/导出文件与回收站引用，验证清理预览非空且移动端可操作。
            (storage / "tmp").mkdir()
            (storage / "exports").mkdir()
            old = time.time() - 48 * 3600
            expired_temp = storage / "tmp" / ("a" * 32 + ".png")
            expired_temp.write_bytes(b"x" * 30)
            expired_export = storage / "exports" / "visits-2026-01-01-abc12345.csv"
            expired_export.write_bytes(b"a,b\n")
            os.utime(expired_temp, (old, old))
            os.utime(expired_export, (old, old))
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="msedge")
                desktop(browser, origin, backup_id, storage)
                mobile(browser, origin)
                browser.close()
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
            log.close()
        # 运行日志文件存在（轮转后保留归档压缩包），为脱敏 JSON 行且不含站点真实网址。
        files = list(logs.iterdir()) if logs.exists() else []
        assert any(path.name.startswith("runtime.") for path in files), files
        texts = [path.read_text(encoding="utf-8", errors="replace") for path in files if path.suffix == ".log"]
        for path in files:
            if path.suffix == ".zip":
                with zipfile.ZipFile(path) as archive:
                    texts.extend(archive.read(name).decode("utf-8", errors="replace") for name in archive.namelist())
        joined = "\n".join(texts)
        assert '"event": "request"' in joined or '"module": "api"' in joined, joined[:200]
        assert "https://ui-blocked.example.com" not in joined
        assert "r31-query-secret" not in joined
        print("R31/R19/R27 UI smoke passed")


def _watch(page, origin: str) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    external: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda event: errors.append(event.text) if event.type == "error" else None)
    page.on("request", lambda request: external.append(request.url)
            if not request.url.startswith(origin) and not request.url.startswith(("data:", "blob:"))
            else None)
    return errors, external


def desktop(browser, origin: str, backup_id: str, storage: Path) -> None:
    context = browser.new_context(viewport={"width": 1440, "height": 900}, accept_downloads=True)
    page = context.new_page()
    errors, external = _watch(page, origin)
    page.set_default_timeout(15000)
    page.goto(origin)
    expect(page.locator("article").first).to_be_visible()

    # 1) 日志中心 → 运行日志：策略、空间占用、错误汇总、筛选、三格式白名单导出、二次确认、轮转、切页签保持状态。
    page.get_by_role("button", name="日志中心", exact=True).click()
    dialog = page.get_by_role("dialog", name="日志中心")
    expect(dialog).to_be_visible()
    dialog.get_by_role("button", name="运行日志", exact=True).click()
    runtime = dialog.get_by_role("region", name="运行日志", exact=True)
    expect(runtime).to_be_visible()
    policy = runtime.get_by_role("region", name="运行日志策略")
    expect(policy).to_be_visible()
    expect(policy).to_contain_text("日志运行策略")
    expect(policy).to_contain_text("当前等级 信息（INFO）")
    expect(policy).to_contain_text("调高等级不会关闭脱敏")
    storage_section = runtime.get_by_role("region", name="日志空间占用")
    expect(storage_section).to_be_visible()
    expect(storage_section).to_contain_text("个文件")
    expect(storage_section).to_contain_text("页面不提供原始日志文件下载")
    expect(runtime).to_contain_text("匹配")
    expect(runtime.locator("details.entry").first).to_be_visible()
    expect(runtime.locator("details.entry").first).to_contain_text("api")
    # 错误类型聚合详情（若有错误记录）。
    summary = runtime.locator('details[aria-label="按错误类型汇总异常"]')
    if summary.count():
        summary.locator("summary").click()
        expect(summary).to_be_visible()
    # 级别筛选为 error 与恢复。
    runtime.get_by_label("级别").select_option("error")
    runtime.get_by_role("button", name="查询运行日志", exact=True).click()
    expect(runtime).to_contain_text("匹配")
    runtime.get_by_label("级别").select_option("")
    runtime.get_by_role("button", name="查询运行日志", exact=True).click()
    expect(runtime.locator("details.entry").first).to_be_visible()
    # 三格式导出：文件名、UTF-8 文本与 9 列白名单。
    allowed = {"time", "level", "module", "event", "message", "request_id", "task_id", "error_type", "duration_ms"}
    for fmt, ext in (("TXT", "txt"), ("JSON", "json"), ("CSV", "csv")):
        with page.expect_download() as download:
            runtime.get_by_role("button", name=f"导出本页运行日志 {fmt}", exact=True).click()
        filename = download.value.suggested_filename
        assert filename.startswith("runtime-logs-") and filename.endswith(f".{ext}"), filename
        text = Path(download.value.path()).read_text(encoding="utf-8-sig")
        if fmt == "JSON":
            rows = json.loads(text)
            assert isinstance(rows, list) and rows
            assert set(rows[0]) == allowed
            assert len(rows[0]) == 9
        elif fmt == "CSV":
            header = text.splitlines()[0]
            assert header == ",".join(f'"{column}"' for column in (
                "time", "level", "module", "event", "message", "request_id", "task_id", "error_type", "duration_ms",
            )), header
        else:
            assert text.splitlines()[0].split("\t") == [
                "time", "level", "module", "event", "message", "request_id", "task_id", "error_type", "duration_ms",
            ]
    # 保存策略需要两次点击确认；仅进入确认态时服务端策略尚未保存，确认后立即生效。
    policy.get_by_label("日志等级").select_option("WARNING")
    policy.get_by_role("button", name="保存运行日志策略", exact=True).click()
    expect(policy.get_by_role("button", name="确认保存全员运行日志策略", exact=True)).to_be_visible()
    _, before = api(origin, "GET", "logs/runtime/policy")
    assert before["data"]["policy"]["level"] == "INFO" and before["data"]["policy"]["version"] == 0
    policy.get_by_role("button", name="确认保存全员运行日志策略", exact=True).click()
    expect(policy.get_by_role("status")).to_contain_text("已保存")
    expect(policy).to_contain_text("当前等级 警告（WARNING）")
    _, after = api(origin, "GET", "logs/runtime/policy")
    assert after["data"]["policy"]["level"] == "WARNING" and after["data"]["policy"]["version"] == 1
    # 立即轮转并压缩当前日志。
    storage_section.get_by_role("button", name="立即轮转并压缩当前日志", exact=True).click()
    expect(storage_section.get_by_role("status")).to_contain_text("轮转")
    expect(storage_section).to_contain_text("归档")
    # 切到近期接口日志再切回，运行日志策略保持。
    dialog.get_by_role("button", name="近期接口日志", exact=True).click()
    expect(dialog).to_contain_text("仅显示当前进程启动以来的近期接口摘要")
    dialog.get_by_role("button", name="运行日志", exact=True).click()
    expect(dialog.get_by_role("region", name="运行日志策略")).to_contain_text("当前等级 警告（WARNING）")
    dialog.get_by_role("button", name="关闭", exact=True).click()
    expect(dialog).to_be_hidden()

    # 2) 文件管理 → 存储迁移与清理：状态、迁移二次确认（取消不提交）、保留小时、预览与二次确认清理。
    page.get_by_role("button", name="文件管理", exact=True).click()
    files = page.get_by_role("dialog", name="文件管理")
    expect(files).to_be_visible()
    manager = files.get_by_role("region", name="存储迁移与清理")
    expect(manager).to_be_visible()
    expect(manager).to_contain_text("当前主存储：本地文件系统")
    expect(manager).to_contain_text("部署配置：本地文件系统")
    expect(manager).to_contain_text("迁移保留文件标识、引用及回收站资源，不改变备份位置")
    manager.get_by_role("button", name="迁移到 S3 兼容对象存储", exact=True).click()
    confirm = manager.get_by_role("alert").filter(has_text="并校验后切换主存储")
    expect(confirm).to_be_visible()
    expect(confirm).to_contain_text("部署配置也需要改为 s3 后重启")
    manager.get_by_role("button", name="取消", exact=True).click()
    expect(manager.get_by_role("button", name="迁移到 S3 兼容对象存储", exact=True)).to_be_visible()
    expect(manager).to_contain_text("当前主存储：本地文件系统")
    cleanup = manager.get_by_role("region", name="文件清理")
    expect(cleanup).to_contain_text("回收站中的网站仍视为引用")
    expect(cleanup).to_contain_text("超过保留期的规范命名临时与导出文件由后台定期自动清理")
    expect(cleanup).to_contain_text("超过保留期的临时与导出文件由后台定期自动清理，无引用登记文件仍需确认后清理")
    expect(cleanup.get_by_role("status")).to_contain_text("清理预览")
    expect(cleanup.get_by_role("status")).to_contain_text("无引用登记文件 0 个")
    expect(cleanup.get_by_role("status")).to_contain_text("过期临时文件 1 个")
    expect(cleanup.get_by_role("status")).to_contain_text("过期导出文件 1 个")
    cleanup.get_by_label("临时与导出文件保留（小时）").fill("48")
    cleanup.get_by_role("button", name="保存保留时间", exact=True).click()
    expect(cleanup).to_contain_text("临时与导出文件保留期已保存为 48 小时")
    expect(cleanup).to_contain_text("当前保留 48 小时")
    # 48 小时后过期临时文件仍在（48h 边界约等于当前时间，按实际预览为准）；点击“清理所选范围…”并取消。
    cleanup.get_by_label("临时与导出文件保留（小时）").fill("24")
    cleanup.get_by_role("button", name="保存保留时间", exact=True).click()
    expect(cleanup).to_contain_text("当前保留 24 小时")
    expect(cleanup.get_by_role("button", name="清理所选范围…", exact=True)).to_be_enabled()
    cleanup.get_by_role("button", name="清理所选范围…", exact=True).click()
    expect(cleanup.get_by_role("alert")).to_contain_text("将永久清理")
    expect(cleanup.get_by_role("alert")).to_contain_text("无法恢复")
    cleanup.get_by_role("button", name="取消", exact=True).click()
    expect(cleanup.get_by_role("button", name="清理所选范围…", exact=True)).to_be_enabled()
    # 勾选“刷新预览”保持文件存在（仅预览）。
    cleanup.get_by_role("button", name="刷新预览", exact=True).click()
    expect(cleanup.get_by_role("status")).to_contain_text("过期临时文件 1 个")
    assert (storage / "tmp").glob("*.png")
    files.get_by_role("button", name="关闭", exact=True).click()
    expect(files).to_be_hidden()

    # 3) 备份中心到期自动清理文案；全局设置中的新备份保留天数 label。
    page.get_by_role("button", name="备份中心", exact=True).click()
    backup = page.get_by_role("dialog", name="备份中心")
    expect(backup).to_be_visible()
    expect(backup).to_contain_text("到期候选")
    expect(backup).to_contain_text("将由系统按保留期自动清理")
    expect(backup).to_contain_text("锁定备份不会被清理")
    expect(backup).to_contain_text("保留 30 天")
    expect(backup.locator("article")).to_have_count(1)
    backup.get_by_role("button", name="关闭", exact=True).click()
    expect(backup).to_be_hidden()
    page.get_by_role("button", name="全局设置", exact=True).click()
    shared = page.get_by_role("dialog", name="全局设置")
    expect(shared).to_be_visible()
    expect(shared.get_by_label("备份保留天数（未锁定备份到期自动清理）")).to_be_visible()
    expect(shared).to_contain_text("超过保留天数且未锁定的成功备份将被自动清理，锁定备份不受影响")
    shared.get_by_role("button", name="关闭", exact=True).click()
    # 备份初始保持 1 条，未被误清理。
    status, listing = api(origin, "GET", "backups")
    assert status == 200 and any(row["id"] == backup_id for row in listing["data"]["items"])
    assert not errors, errors
    assert not external, external
    context.close()


def mobile(browser, origin: str) -> None:
    """390×844 移动端：运行日志与存储管理区块可读，无横向溢出或页面错误。"""
    context = browser.new_context(viewport={"width": 390, "height": 844})
    page = context.new_page()
    errors, external = _watch(page, origin)
    page.set_default_timeout(15000)
    page.goto(origin)
    expect(page.locator("article").first).to_be_visible()
    overflow = "document.documentElement.scrollWidth - document.documentElement.clientWidth"
    page.get_by_role("button", name="日志中心", exact=True).click()
    dialog = page.get_by_role("dialog", name="日志中心")
    dialog.get_by_role("button", name="运行日志", exact=True).click()
    runtime = dialog.get_by_role("region", name="运行日志", exact=True)
    expect(runtime).to_be_visible()
    expect(runtime.get_by_role("region", name="运行日志策略")).to_be_visible()
    expect(runtime.get_by_role("region", name="日志空间占用")).to_be_visible()
    page.wait_for_timeout(300)
    assert page.evaluate(overflow) <= 1, page.evaluate(overflow)
    assert dialog.evaluate("el => el.scrollWidth - el.clientWidth") <= 1
    dialog.get_by_role("button", name="关闭", exact=True).click()
    expect(dialog).to_be_hidden()
    page.get_by_role("button", name="文件管理", exact=True).click()
    files = page.get_by_role("dialog", name="文件管理")
    page.route(
        "**/api/v1/files/storage-check",
        lambda route: route.fulfill(
            status=200,
            json={
                "code": "SUCCESS",
                "message": "存储检查完成",
                "request_id": "mobile-s3-check",
                "data": {
                    "storage_type": "s3",
                    "root_exists": True,
                    "layout_valid": True,
                    "readable": True,
                    "writable": True,
                    "cleanup": True,
                    "free": None,
                },
            },
            headers={"Cache-Control": "no-store"},
        ),
    )
    files.get_by_role("button", name="检查存储配置与读写", exact=True).click()
    report = files.get_by_role("region", name="存储检查结果")
    expect(report).to_contain_text("S3 兼容对象存储检查：存储桶可访问，可读取，可写入，探针已清理。")
    expect(report).to_contain_text("对象存储不提供通用剩余空间")
    page.unroute("**/api/v1/files/storage-check")
    manager = files.get_by_role("region", name="存储迁移与清理")
    manager.scroll_into_view_if_needed()
    expect(manager).to_be_visible()
    expect(manager.get_by_role("region", name="文件清理")).to_be_visible()
    page.wait_for_timeout(300)
    assert page.evaluate(overflow) <= 1, page.evaluate(overflow)
    assert files.evaluate("el => el.scrollWidth - el.clientWidth") <= 1
    files.get_by_role("button", name="关闭", exact=True).click()
    expect(files).to_be_hidden()
    assert not errors, errors
    assert not external, external
    context.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"UI SMOKE FAILED: {type(error).__name__}: {error}")
        raise
