"""R31 慢接口汇总隔离验收：真实路由注入延迟、日志中心区块与 10 列导出。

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

from playwright.sync_api import Browser, Page, expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
SLOW_THRESHOLD = 300
EXPORT_KEYS = {
    "time", "level", "module", "method", "route", "status", "code",
    "duration_ms", "request_id", "slow_queries",
}


@contextmanager
def server(env: dict[str, str], port: int, module: str):
    url = f"http://127.0.0.1:{port}"
    executable = BACKEND / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    process = subprocess.Popen(
        [str(executable), "-m", "uvicorn", f"{module}:app", "--port", str(port), "--no-access-log"],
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
                with urlopen(url + "/api/v1/logs/requests", timeout=1) as response:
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
) -> tuple[int, dict]:
    body = None if payload is None else json.dumps(payload).encode()
    request = Request(
        origin + "/api/v1/" + path,
        data=body,
        method=method,
        headers={"Content-Type": "application/json", "Idempotency-Key": str(uuid4())},
    )
    try:
        with urlopen(request, timeout=15) as response:
            return response.status, json.loads(response.read())
    except HTTPError as error:
        return error.code, json.loads(error.read())


def track(page: Page, errors: list[str]) -> None:
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_default_timeout(10000)


def check_payload_shape(data: dict) -> None:
    assert data["slow_request_ms"] == SLOW_THRESHOLD, data
    assert isinstance(data["slow_endpoints"], list) and len(data["slow_endpoints"]) <= 10
    for row in data["slow_endpoints"]:
        assert set(row) == {"method", "route", "count", "max_ms", "avg_ms"}, row
        assert row["count"] > 0 and row["max_ms"] >= SLOW_THRESHOLD
        assert isinstance(row["avg_ms"], int) and 0 <= row["avg_ms"] <= row["max_ms"]
        assert "?" not in row["route"] and "token" not in row["route"]
    assert all("r31-slow-secret" not in str(row) for row in data["slow_endpoints"])


def check_log_center(browser: Browser, origin: str) -> None:
    errors: list[str] = []
    desktop = browser.new_context(viewport={"width": 1440, "height": 900}, accept_downloads=True)
    page = desktop.new_page()
    track(page, errors)
    page.goto(origin)
    expect(page.locator("article, .empty, main")).to_be_visible()

    page.get_by_role("button", name="日志中心", exact=True).click()
    log_dialog = page.get_by_role("dialog", name="日志中心")
    expect(log_dialog).to_be_visible()
    log_dialog.get_by_role("button", name="近期接口日志", exact=True).click()

    # 首屏空闲状态下没有慢响应，必须不渲染“慢接口汇总”区块。
    expect(log_dialog).to_contain_text("最近 2000 条内匹配")
    expect(log_dialog.get_by_role("region", name="慢接口汇总")).to_have_count(0)
    expect(log_dialog.get_by_role("button", name="导出本页 JSON", exact=True)).to_be_enabled()

    # 经真实 HTTP 注入延迟：catalog 2 次，settings 1 次；均大于等于 300 ms。
    status, delayed = api(origin, "GET", "catalog?token=r31-slow-secret")
    assert status == 200, delayed
    status, catalog_again = api(origin, "GET", "catalog?token=r31-slow-secret")
    assert status == 200, catalog_again
    status, settings_delayed = api(origin, "GET", "settings?token=r31-slow-secret")
    assert status == 200, settings_delayed
    # 一个快速错误路由不应加入慢接口汇总。
    status, _ = api(origin, "GET", f"tasks/{uuid4()}")
    assert status == 404

    status, payload = api(origin, "GET", "logs/requests")
    assert status == 200, payload
    data = payload["data"]
    check_payload_shape(data)
    endpoints = {(row["method"], row["route"]): row for row in data["slow_endpoints"]}
    catalog = endpoints[("GET", "/api/v1/catalog")]
    settings = endpoints[("GET", "/api/v1/settings")]
    # 浏览器后台刷新也在调用同一真实路由，故只对新增次数下界与聚合不变量做断言。
    assert catalog["count"] >= 2 and catalog["max_ms"] >= SLOW_THRESHOLD
    assert catalog["avg_ms"] == sum(
        item["duration_ms"] for item in data["items"]
        if item["method"] == "GET" and item["route"] == "/api/v1/catalog" and item["duration_ms"] >= SLOW_THRESHOLD
    ) // catalog["count"]
    assert settings["count"] >= 1 and settings["max_ms"] >= SLOW_THRESHOLD
    assert ("GET", "/api/v1/tasks/{task_id}") not in endpoints
    assert all("r31-slow-secret" not in str(item) for item in data["items"])
    assert all(set(item) == {
        "sequence", "time", "request_id", "method", "route", "status", "code",
        "duration_ms", "level", "module", "slow_queries",
    } for item in data["items"])

    # 点击查询只读取日志本身；以紧邻刷新前的最新响应核对显示顺序与行文案。
    status, display_payload = api(origin, "GET", "logs/requests")
    assert status == 200, display_payload
    display_rows = display_payload["data"]["slow_endpoints"]
    assert len(display_rows) >= 2
    log_dialog.get_by_role("button", name="查询日志", exact=True).click()
    region = log_dialog.get_by_role("region", name="慢接口汇总")
    expect(region).to_be_visible()
    expect(region).to_contain_text("慢接口汇总（响应耗时 ≥ 300 ms，前十）")
    expected_lines = [
        f"{row['method']} {row['route']} · {row['count']} 次 · 最长 {row['max_ms']} ms · "
        f"平均 {row['avg_ms']} ms"
        for row in display_rows
    ]
    expect(region.locator("li")).to_have_count(len(expected_lines))
    assert region.locator("li").all_inner_texts() == expected_lines
    expected_catalog = next(line for line in expected_lines if "/api/v1/catalog ·" in line)
    expected_settings = next(line for row, line in zip(display_rows, expected_lines, strict=True)
                             if row["route"] == "/api/v1/settings")

    # 筛选按接口数据生效：keyword=settings 仅剩 settings 慢接口；清空恢复。
    keyword = log_dialog.get_by_role("searchbox", name="请求 ID、方法、路径模板、状态码或错误码")
    keyword.fill("settings")
    log_dialog.get_by_role("button", name="查询日志", exact=True).click()
    expect(region).to_contain_text(expected_settings)
    expect(region).not_to_contain_text("/api/v1/catalog")
    assert region.locator("li").all_inner_texts() == [expected_settings]
    keyword.fill("does_not_exist_slow_endpoint")
    log_dialog.get_by_role("button", name="查询日志", exact=True).click()
    expect(log_dialog).to_contain_text("匹配 0 条")
    expect(log_dialog.get_by_role("region", name="慢接口汇总")).to_have_count(0)
    for fmt in ("TXT", "JSON", "CSV"):
        expect(log_dialog.get_by_role("button", name=f"导出本页 {fmt}", exact=True)).to_be_disabled()
    keyword.fill("")
    log_dialog.get_by_role("button", name="查询日志", exact=True).click()
    expect(region).to_contain_text(expected_catalog)
    expect(region).to_contain_text(expected_settings)

    # 桌面导出仍仅含约定 10 列，不新增 slow_endpoints、slow_request_ms 或内部字段。
    for fmt in ("txt", "json", "csv"):
        with page.expect_download() as export_info:
            log_dialog.get_by_role("button", name=f"导出本页 {fmt.upper()}", exact=True).click()
        exported_text = Path(export_info.value.path()).read_text(encoding="utf-8-sig")
        assert "r31-slow-secret" not in exported_text
        assert "slow_endpoints" not in exported_text and "slow_request_ms" not in exported_text
        if fmt == "json":
            rows = json.loads(exported_text)
            assert rows and all(set(row) == EXPORT_KEYS for row in rows), rows
            assert all(row["duration_ms"] >= 0 for row in rows)
        else:
            lines = exported_text.splitlines()
            separator = "\t" if fmt == "txt" else ","
            assert lines[0].split(separator) == [
                "time", "level", "module", "method", "route", "status", "code",
                "duration_ms", "request_id", "slow_queries",
            ], lines[0]
            assert len(lines) >= 2

    assert not errors, f"浏览器错误：{errors[:5]}"
    desktop.close()

    # 移动端 390×844：慢接口区块可读、内容位于视口内，对话框与页面无横向溢出。
    mobile = browser.new_context(viewport={"width": 390, "height": 844})
    phone = mobile.new_page()
    track(phone, errors)
    phone.goto(origin)
    phone.get_by_role("button", name="日志中心", exact=True).click()
    phone_dialog = phone.get_by_role("dialog", name="日志中心")
    expect(phone_dialog).to_be_visible()
    phone_dialog.get_by_role("button", name="近期接口日志", exact=True).click()
    phone_region = phone_dialog.get_by_role("region", name="慢接口汇总")
    expect(phone_region).to_be_visible()
    status, mobile_payload = api(origin, "GET", "logs/requests")
    assert status == 200, mobile_payload
    mobile_rows = mobile_payload["data"]["slow_endpoints"]
    assert any(row["route"] == "/api/v1/catalog" for row in mobile_rows)
    assert any(row["route"] == "/api/v1/settings" for row in mobile_rows)
    for row in mobile_rows:
        expect(phone_region).to_contain_text(
            f"{row['method']} {row['route']} · {row['count']} 次 · 最长 {row['max_ms']} ms · "
            f"平均 {row['avg_ms']} ms"
        )
    metrics = phone.evaluate(
        """() => {
          const dialog = document.querySelector('dialog[open]');
          const region = dialog?.querySelector('.slow-endpoints');
          return {
            viewport: window.innerWidth,
            documentScroll: document.documentElement.scrollWidth,
            dialogScroll: dialog?.scrollWidth ?? 0,
            dialogClient: dialog?.clientWidth ?? 0,
            regionRight: region?.getBoundingClientRect().right ?? 9999,
          };
        }"""
    )
    assert metrics["documentScroll"] <= metrics["viewport"], metrics
    assert metrics["dialogScroll"] <= metrics["dialogClient"] + 1, metrics
    assert metrics["regionRight"] <= metrics["viewport"] + 1, metrics
    assert not errors, f"移动端浏览器错误：{errors[:5]}"
    mobile.close()


def check(browser: Browser, origin: str) -> None:
    check_log_center(browser, origin)


def main() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        tmp_path = Path(tmp)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        db_path = tmp_path / "r31-slow.db"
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
        # 临时启动模块只为真实路由注入 0.34s 延迟，不改动产品源码或默认运行环境。
        launcher = tmp_path / "r31_slow_server.py"
        launcher.write_text(
            "import asyncio\n"
            "from app.main import app\n"
            "\n"
            "async def _slow(original, *args, **kwargs):\n"
            "    await asyncio.sleep(0.34)\n"
            "    return await original(*args, **kwargs)\n"
            "\n"
            "for route in app.routes:\n"
            "    path = getattr(route, 'path', '')\n"
            "    methods = getattr(route, 'methods', ())\n"
            "    if 'GET' in methods and path in ('/api/v1/catalog', '/api/v1/settings'):\n"
            "        original = route.dependant.call\n"
            "        async def wrapped(*args, _original=original, **kwargs):\n"
            "            return await _slow(_original, *args, **kwargs)\n"
            "        route.dependant.call = wrapped\n",
            encoding="utf-8",
        )
        env["PYTHONPATH"] = str(BACKEND) + os.pathsep + str(tmp_path)
        with server(env, port, "r31_slow_server") as origin, sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="msedge")
            try:
                check(browser, origin)
            finally:
                browser.close()
    print("R31 slow endpoint smoke passed")


if __name__ == "__main__":
    main()
