"""R01 单条重复入口与批量粘贴单项失败重试隔离浏览器验收。"""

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
from uuid import UUID, uuid4

from playwright.sync_api import Browser, Locator, Page, expect, sync_playwright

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
        with urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read())
    except HTTPError as error:
        return error.code, json.loads(error.read())


def catalog(origin: str) -> list[dict]:
    return api(origin, "GET", "catalog?page_size=200")[1]["data"]["items"]


def active(origin: str) -> list[dict]:
    return [row for row in catalog(origin) if not row["deleted_at"]]


def track(page, errors: list[str]) -> None:
    page.set_default_timeout(10000)
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on(
        "console",
        lambda event: errors.append(event.text)
        if event.type == "error"
        and all(code not in event.text for code in ("409", "404", "503", "ERR_FAILED"))
        else None,
    )


def create_fixture(origin: str) -> dict[str, str]:
    """预置原条目 A、另一站 B、额外观察站 C 和一个回收站条目。"""
    default = next(group["id"] for group in api(origin, "GET", "catalog")[1]["data"]["categories"] if group["builtin"])
    status, source = api(
        origin,
        "POST",
        "websites",
        {
            "url": "https://exists.example.com/docs",
            "name": "原条目",
            "description": "原描述保持",
            "owner": "原维护人",
            "contact": "old@example.com",
            "category_id": default,
        },
    )
    assert status == 201, source
    status, other = api(
        origin,
        "POST",
        "websites",
        {
            "url": "https://other.example.com/docs",
            "name": "另一站",
            "description": "另一站描述",
            "owner": "乙",
            "contact": "other@example.com",
            "category_id": default,
        },
    )
    assert status == 201, other
    status, watch = api(
        origin,
        "POST",
        "websites",
        {
            "url": "https://watch.example.com/track",
            "name": "观察站",
            "description": "观察站描述",
            "owner": "丙",
            "contact": "watch@example.com",
            "category_id": default,
        },
    )
    assert status == 201, watch
    status, trash = api(
        origin,
        "POST",
        "websites",
        {"url": "https://gone.example.com/docs", "name": "回收站站", "category_id": default},
    )
    assert status == 201, trash
    trash_id = trash["data"]["id"]
    status, _ = api(origin, "DELETE", f"websites/{trash_id}?version=1", None)
    assert status == 200
    return {
        "default": default,
        "source_id": source["data"]["id"],
        "other_id": other["data"]["id"],
        "watch_id": watch["data"]["id"],
        "trash_id": trash_id,
    }


def row_by_id(origin: str, identifier: str) -> dict:
    return next(row for row in catalog(origin) if row["id"] == identifier)


def test_add_duplicate_variants_and_edit_original(
    browser: Browser, origin: str, fixture: dict[str, str], errors: list[str]
) -> None:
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
    non_read_requests: list[str] = []
    page.on(
        "request",
        lambda request: non_read_requests.append(f"{request.method} {request.url}")
        if request.method not in ("GET", "POST")  # preview 是 POST，但写入另按 URL 核对
        else None,
    )
    writes: list[str] = []
    page.on(
        "request",
        lambda request: writes.append(f"{request.method} {request.url}")
        if request.method in ("POST", "PUT", "DELETE")
        and not request.url.endswith("/websites/preview")
        and not request.url.endswith("/visit")
        else None,
    )
    page.goto(origin)
    source_before = row_by_id(origin, fixture["source_id"])
    other_before = row_by_id(origin, fixture["other_id"])
    watch_before = row_by_id(origin, fixture["watch_id"])
    snapshot_before = active(origin)
    expect(page.locator("section.grid article")).to_have_count(len(snapshot_before))

    # 1) 三种等价写法：大写主机 + 显式 443、尾斜杠省略、显式端口 + 尾斜杠。
    variants = [
        "HTTPS://EXISTS.EXAMPLE.COM:443/docs",
        "https://exists.example.com:443/docs",
        "https://EXISTS.example.com:443/docs",
    ]
    for variant in variants:
        page.get_by_role("button", name="添加网站", exact=True).click()
        dialog = page.get_by_role("dialog", name="添加网站")
        expect(dialog).to_be_visible()
        dialog.get_by_label("网址", exact=True).fill(variant)
        dialog.get_by_label("网站名称").fill("新名称不应覆盖")
        dialog.get_by_label("描述", exact=True).fill("新描述不应覆盖")
        with page.expect_response(
            lambda response: response.request.method == "POST" and response.url.endswith("/api/v1/websites")
        ) as conflict:
            dialog.get_by_role("button", name="确认", exact=True).click()
        assert conflict.value.status == 409, conflict.value.text()
        assert conflict.value.json()["code"] == "WEBSITE_ALREADY_EXISTS"
        expect(dialog.get_by_role("alert")).to_contain_text("该网站已收录")
        entry = dialog.get_by_role("button", name="查看并编辑原条目", exact=True)
        expect(entry).to_be_visible()
        expect(entry).to_be_enabled()
        expect(dialog.get_by_role("button", name="前往回收站恢复", exact=True)).to_have_count(0)
        # 冲突后没有自动写入，目录与原条目字段完全不变。
        assert active(origin) == snapshot_before
        assert row_by_id(origin, fixture["source_id"]) == source_before
        dialog.get_by_role("button", name="关闭", exact=True).click()
        expect(dialog).to_be_hidden()

    # 2) 点击入口：打开“编辑网站”且为原条目，不新增、不覆盖；原条目三个非目标站保持原样。
    page.get_by_role("button", name="添加网站", exact=True).click()
    dialog = page.get_by_role("dialog", name="添加网站")
    dialog.get_by_label("网址", exact=True).fill("HTTPS://EXISTS.EXAMPLE.COM:443/docs")
    dialog.get_by_label("网站名称").fill("新名称不应覆盖")
    dialog.get_by_role("button", name="确认", exact=True).click()
    entry = dialog.get_by_role("button", name="查看并编辑原条目", exact=True)
    expect(entry).to_be_visible()
    with page.expect_request("**/api/v1/websites/preview") as preview_request:
        entry.click()
    assert preview_request.value.method == "POST"
    edit = page.get_by_role("dialog", name="编辑网站")
    expect(edit).to_be_visible()
    expect(dialog).to_be_hidden()
    expect(edit.get_by_label("网址", exact=True)).to_have_value("https://exists.example.com/docs")
    expect(edit.get_by_label("网站名称")).to_have_value("原条目")
    expect(edit.get_by_label("描述", exact=True)).to_have_value("原描述保持")
    expect(edit.get_by_label("维护人", exact=True)).to_have_value("原维护人")
    expect(edit.get_by_label("联系方式", exact=True)).to_have_value("old@example.com")
    expect(edit.get_by_role("button", name="查看并编辑原条目", exact=True)).to_have_count(0)
    expect(edit.get_by_role("button", name="前往回收站恢复", exact=True)).to_have_count(0)
    assert active(origin) == snapshot_before
    assert row_by_id(origin, fixture["source_id"]) == source_before

    # 3) 在原条目编辑表单中修改并保存成功：版本为当前原条目版本 + 1，仅原条目变化。
    edit.get_by_label("网站名称").fill("原条目已更新")
    edit.get_by_label("描述", exact=True).fill("原条目更新后的描述")
    with page.expect_response(
        lambda response: response.request.method == "PUT"
        and response.url.endswith(f"/api/v1/websites/{fixture['source_id']}")
    ) as saved:
        edit.get_by_role("button", name="确认", exact=True).click()
    assert saved.value.status == 200, saved.value.text()
    expect(edit).to_be_hidden()
    updated = row_by_id(origin, fixture["source_id"])
    assert updated["name"] == "原条目已更新"
    assert updated["description"] == "原条目更新后的描述"
    assert updated["version"] == source_before["version"] + 1
    assert row_by_id(origin, fixture["other_id"]) == other_before
    assert row_by_id(origin, fixture["watch_id"]) == watch_before
    assert len(active(origin)) == len(snapshot_before)
    expect(page.locator("section.grid article", has_text="原条目已更新")).to_be_visible()
    # 从页面确认保存请求只发出这一次 PUT。
    assert len([row for row in writes if row.startswith("PUT ")]) == 1, writes
    assert external == [], external
    assert not errors, errors[:5]
    context.close()


def test_error_code_exclusion_and_reset(
    browser: Browser, origin: str, fixture: dict[str, str], errors: list[str]
) -> None:
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    track(page, errors)
    page.goto(origin)
    source_before = row_by_id(origin, fixture["source_id"])
    watch_before = row_by_id(origin, fixture["watch_id"])
    # 添加页：已收录 → 只显示重复入口；改回收站 → 只显示回收站入口；再改已收录 → 重复入口回来。
    page.get_by_role("button", name="添加网站", exact=True).click()
    dialog = page.get_by_role("dialog", name="添加网站")
    dialog.get_by_label("网址", exact=True).fill("https://exists.example.com/docs")
    dialog.get_by_label("网站名称").fill("重复名称")
    dialog.get_by_role("button", name="确认", exact=True).click()
    expect(dialog.get_by_role("alert")).to_contain_text("该网站已收录")
    expect(dialog.get_by_role("button", name="查看并编辑原条目", exact=True)).to_be_visible()
    expect(dialog.get_by_role("button", name="前往回收站恢复", exact=True)).to_have_count(0)
    dialog.get_by_label("网址", exact=True).fill("https://gone.example.com/docs")
    dialog.get_by_role("button", name="确认", exact=True).click()
    expect(dialog.get_by_role("alert")).to_contain_text("网址在回收站中，请先恢复")
    expect(dialog.get_by_role("button", name="前往回收站恢复", exact=True)).to_be_visible()
    expect(dialog.get_by_role("button", name="查看并编辑原条目", exact=True)).to_have_count(0)
    # 重新打开表单：两类旧入口均不残留。
    dialog.get_by_role("button", name="关闭", exact=True).click()
    page.get_by_role("button", name="添加网站", exact=True).click()
    dialog = page.get_by_role("dialog", name="添加网站")
    expect(dialog.get_by_role("button", name="查看并编辑原条目", exact=True)).to_have_count(0)
    expect(dialog.get_by_role("button", name="前往回收站恢复", exact=True)).to_have_count(0)
    expect(dialog.get_by_role("alert")).to_have_count(0)
    # 成功后也不再残留：提交新网址并确认成功跳回目录。
    dialog.get_by_label("网址", exact=True).fill("https://fresh-listed.example.com")
    dialog.get_by_label("网站名称").fill("全新条目")
    dialog.get_by_role("button", name="确认", exact=True).click()
    expect(dialog).to_be_hidden()
    expect(page.locator("section.grid article", has_text="全新条目")).to_be_visible()
    expect(page.locator("section.grid article", has_text="全新条目")).to_have_count(1)
    page.get_by_role("button", name="添加网站", exact=True).click()
    dialog = page.get_by_role("dialog", name="添加网站")
    expect(dialog.get_by_role("button", name="查看并编辑原条目", exact=True)).to_have_count(0)
    dialog.get_by_role("button", name="关闭", exact=True).click()

    # 编辑页：把 C 改成 A 的网址 → 409 + 重复入口 → 点击切到 A（不是 C），C 未被改写。
    page.locator("section.grid article", has_text="观察站").get_by_role("button", name="编辑", exact=True).click()
    edit = page.get_by_role("dialog", name="编辑网站")
    edit.get_by_label("网址", exact=True).fill("https://exists.example.com/docs")
    edit.get_by_label("网站名称").fill("观察站不应被覆盖")
    with page.expect_response(
        lambda response: response.request.method == "PUT"
        and response.url.endswith(f"/api/v1/websites/{fixture['watch_id']}")
    ) as conflict:
        edit.get_by_role("button", name="确认", exact=True).click()
    assert conflict.value.status == 409
    assert conflict.value.json()["code"] == "WEBSITE_ALREADY_EXISTS"
    expect(edit.get_by_role("alert")).to_contain_text("该网站已收录")
    expect(edit.get_by_role("button", name="查看并编辑原条目", exact=True)).to_be_visible()
    expect(edit.get_by_role("button", name="前往回收站恢复", exact=True)).to_have_count(0)
    assert row_by_id(origin, fixture["watch_id"]) == watch_before
    assert row_by_id(origin, fixture["source_id"]) == source_before
    edit.get_by_role("button", name="查看并编辑原条目", exact=True).click()
    edit = page.get_by_role("dialog", name="编辑网站")
    expect(edit.get_by_label("网站名称")).to_have_value("原条目已更新")
    expect(edit.get_by_label("网址", exact=True)).to_have_value("https://exists.example.com/docs")
    expect(edit.get_by_role("button", name="查看并编辑原条目", exact=True)).to_have_count(0)
    # 点关闭不保存，A 与 C 均保持原值。
    edit.get_by_role("button", name="关闭", exact=True).click()
    assert row_by_id(origin, fixture["watch_id"]) == watch_before
    assert row_by_id(origin, fixture["source_id"]) == source_before

    # 编辑页：重新获取最新内容会清除重复入口并保留草稿。
    page.locator("section.grid article", has_text="观察站").get_by_role("button", name="编辑", exact=True).click()
    edit = page.get_by_role("dialog", name="编辑网站")
    edit.get_by_label("网址", exact=True).fill("https://exists.example.com/docs")
    edit.get_by_role("button", name="确认", exact=True).click()
    expect(edit.get_by_role("button", name="查看并编辑原条目", exact=True)).to_be_visible()
    edit.get_by_role("button", name="重新获取最新内容", exact=True).click()
    expect(edit.get_by_role("button", name="查看并编辑原条目", exact=True)).to_have_count(0)
    expect(edit.get_by_label("网址", exact=True)).to_have_value("https://exists.example.com/docs")
    expect(edit.get_by_role("alert")).to_have_count(0)
    # 合并草稿也会清除入口：先让草稿命中重复网址，再由他人更新观察站触发版本冲突。
    edit.get_by_label("网址", exact=True).fill("https://exists.example.com/docs")
    edit.get_by_role("button", name="确认", exact=True).click()
    expect(edit.get_by_role("button", name="查看并编辑原条目", exact=True)).to_be_visible()
    edit.get_by_label("网站名称").fill("观察站我的草稿")
    status, _ = api(
        origin,
        "PUT",
        f"websites/{fixture['watch_id']}",
        {**{k: watch_before[k] for k in ("url", "name", "description", "owner", "contact", "category_id")},
         "description": "另一成员更新", "version": watch_before["version"]},
    )
    assert status == 200
    edit.get_by_role("button", name="确认", exact=True).click()
    panel = edit.get_by_role("region", name="版本冲突")
    expect(panel).to_be_visible()
    expect(edit.get_by_role("button", name="查看并编辑原条目", exact=True)).to_have_count(0)
    panel.get_by_role("button", name="合并到草稿").click()
    expect(panel).to_have_count(0)
    expect(edit.get_by_role("button", name="查看并编辑原条目", exact=True)).to_have_count(0)
    edit.get_by_role("button", name="关闭", exact=True).click()
    # 恢复测试后状态，避免影响后续用例对 A 的版本预期。
    latest_watch = row_by_id(origin, fixture["watch_id"])
    assert latest_watch["url"] == watch_before["url"]
    assert not errors, errors[:5]
    context.close()


def test_original_moved_to_trash_or_missing_and_mobile(
    browser: Browser, origin: str, fixture: dict[str, str], errors: list[str]
) -> None:
    """提交后原条目被移入回收站时入口转回收站；删除原条目后入口清除；移动端无溢出。"""
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    track(page, errors)
    page.goto(origin)
    source_before = row_by_id(origin, fixture["source_id"])
    # 提交重复网址但不点击入口。
    page.get_by_role("button", name="添加网站", exact=True).click()
    dialog = page.get_by_role("dialog", name="添加网站")
    dialog.get_by_label("网址", exact=True).fill("https://exists.example.com/docs")
    dialog.get_by_label("网站名称").fill("等待定位")
    dialog.get_by_role("button", name="确认", exact=True).click()
    entry = dialog.get_by_role("button", name="查看并编辑原条目", exact=True)
    expect(entry).to_be_visible()
    # 另一成员把原条目移入回收站，再点入口：转为回收站提示与入口，不打开失效编辑。
    status, _ = api(origin, "DELETE", f"websites/{fixture['source_id']}?version={source_before['version']}", None)
    assert status == 200
    entry.click()
    expect(dialog.get_by_role("alert")).to_contain_text("网址已移入回收站，请先恢复")
    expect(dialog.get_by_role("button", name="前往回收站恢复", exact=True)).to_be_visible()
    expect(dialog.get_by_role("button", name="查看并编辑原条目", exact=True)).to_have_count(0)
    expect(page.get_by_role("dialog", name="编辑网站")).to_have_count(0)
    # 点击回收站入口：关闭弹窗并切换回收站，不自动恢复。
    dialog.get_by_role("button", name="前往回收站恢复", exact=True).click()
    expect(dialog).to_be_hidden()
    expect(page.get_by_role("button", name="回收站", exact=True)).to_have_attribute("aria-pressed", "true")
    assert row_by_id(origin, fixture["source_id"])["deleted_at"] is not None
    # 恢复原条目后再次提交并点击入口，可在移动视口打开编辑表单（无横向溢出）。
    moved = row_by_id(origin, fixture["source_id"])
    status, _ = api(origin, "POST", f"recycle-bin/{fixture['source_id']}/restore", {"version": moved["version"]})
    assert status == 200
    status, _ = api(
        origin,
        "POST",
        "websites",
        {"url": "https://exists.example.com/docs", "name": "重复探测"},
    )
    assert status == 409
    page.get_by_role("button", name="网站目录", exact=True).click()
    page.reload()
    expect(page.locator("section.grid article", has_text="原条目已更新")).to_be_visible()
    page.get_by_role("button", name="添加网站", exact=True).click()
    dialog = page.get_by_role("dialog", name="添加网站")
    dialog.get_by_label("网址", exact=True).fill("https://exists.example.com/docs")
    dialog.get_by_role("button", name="确认", exact=True).click()
    entry = dialog.get_by_role("button", name="查看并编辑原条目", exact=True)
    expect(entry).to_be_visible()
    entry.click()
    edit = page.get_by_role("dialog", name="编辑网站")
    expect(edit).to_be_visible()
    expect(edit.get_by_label("网站名称")).to_have_value("原条目已更新")
    edit.get_by_role("button", name="关闭", exact=True).click()

    # 移动端：重复入口不溢出，点击打开原条目编辑，且取消后不写入。
    mobile = browser.new_context(viewport={"width": 390, "height": 844})
    phone = mobile.new_page()
    track(phone, errors)
    phone.goto(origin)
    expect(phone.locator("section.grid article").first).to_be_visible()
    phone.get_by_role("button", name="添加网站", exact=True).click()
    mobile_dialog = phone.get_by_role("dialog", name="添加网站")
    mobile_dialog.get_by_label("网址", exact=True).fill("HTTPS://EXISTS.EXAMPLE.COM:443/docs")
    mobile_dialog.get_by_label("网站名称").fill("移动重复")
    mobile_dialog.get_by_role("button", name="确认", exact=True).click()
    mobile_entry = mobile_dialog.get_by_role("button", name="查看并编辑原条目", exact=True)
    expect(mobile_entry).to_be_visible()
    assert phone.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") <= 1
    mobile_entry.click()
    mobile_edit = phone.get_by_role("dialog", name="编辑网站")
    expect(mobile_edit).to_be_visible()
    expect(mobile_edit.get_by_label("网站名称")).to_have_value("原条目已更新")
    assert phone.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") <= 1
    mobile_before = row_by_id(origin, fixture["source_id"])
    mobile_edit.get_by_label("描述", exact=True).fill("移动端保存描述")
    with phone.expect_response(
        lambda response: response.request.method == "PUT"
        and response.url.endswith(f"/api/v1/websites/{fixture['source_id']}")
    ) as mobile_saved:
        mobile_edit.get_by_role("button", name="确认", exact=True).click()
    assert mobile_saved.value.status == 200, mobile_saved.value.text()
    expect(mobile_edit).to_be_hidden()
    mobile_after = row_by_id(origin, fixture["source_id"])
    assert mobile_after["name"] == "原条目已更新"
    assert mobile_after["description"] == "移动端保存描述"
    assert mobile_after["version"] == mobile_before["version"] + 1
    assert phone.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") <= 1
    assert not errors, errors[:5]
    mobile.close()
    context.close()


def test_original_missing_offline_and_preview_failure(
    browser: Browser, origin: str, fixture: dict[str, str], errors: list[str], db_path: Path
) -> None:
    """原条目被删除且目录已同步时清除入口；preview 失败保留提示并允许重试，不打开失效编辑。"""
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    track(page, errors)
    page.goto(origin)
    # 先删除观察站并让浏览器刷新到最新目录，确认本地目录中已不存在该条目。
    import sqlite3

    with sqlite3.connect(db_path) as db:
        db.execute("DELETE FROM websites WHERE id=?", (fixture["watch_id"],))
        db.commit()
    assert all(row["id"] != fixture["watch_id"] for row in catalog(origin))
    page.reload()
    expect(page.locator("section.grid article", has_text="观察站")).to_have_count(0)

    # preview 请求失败：保留提示并清除入口，不打开编辑；请求错误不泄漏到 unhandled。
    page.get_by_role("button", name="添加网站", exact=True).click()
    dialog = page.get_by_role("dialog", name="添加网站")
    dialog.get_by_label("网址", exact=True).fill("https://exists.example.com/docs")
    dialog.get_by_label("网站名称").fill("定位失败")
    dialog.get_by_role("button", name="确认", exact=True).click()
    entry = dialog.get_by_role("button", name="查看并编辑原条目", exact=True)
    expect(entry).to_be_visible()
    page.route("**/api/v1/websites/preview", lambda route: route.fulfill(status=503, json={"code": "SERVICE_UNAVAILABLE", "message": "预览服务暂不可用"}))
    entry.click()
    expect(dialog.get_by_role("alert")).to_contain_text("预览服务暂不可用")
    # preview 失败时 listedUrl 未清空（catch 只更新 problem），入口仍可重试；确认不打开失效编辑。
    expect(page.get_by_role("dialog", name="编辑网站")).to_have_count(0)
    page.unroute("**/api/v1/websites/preview")
    # 恢复正常后同入口可重试并打开原条目编辑。
    expect(dialog.get_by_role("button", name="查看并编辑原条目", exact=True)).to_be_visible()
    dialog.get_by_role("button", name="查看并编辑原条目", exact=True).click()
    edit = page.get_by_role("dialog", name="编辑网站")
    expect(edit).to_be_visible()
    expect(edit.get_by_label("网站名称")).to_have_value("原条目已更新")
    edit.get_by_role("button", name="关闭", exact=True).click()
    assert not errors, errors[:5]
    context.close()


def test_root_slash_variant(browser: Browser, origin: str, fixture: dict[str, str], errors: list[str]) -> None:
    """根路径末尾斜杠与默认端口等价写法应定位到原条目，不新增或覆盖。"""
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    track(page, errors)
    page.goto(origin)
    status, created = api(
        origin,
        "POST",
        "websites",
        {"url": "https://exists.example.com", "name": "根路径原条目", "category_id": fixture["default"]},
    )
    assert status == 201, created
    root_id = created["data"]["id"]
    root_before = row_by_id(origin, root_id)
    page.reload()
    expect(page.locator("section.grid article", has_text="根路径原条目")).to_be_visible()
    page.get_by_role("button", name="添加网站", exact=True).click()
    dialog = page.get_by_role("dialog", name="添加网站")
    dialog.get_by_label("网址", exact=True).fill("HTTPS://EXISTS.EXAMPLE.COM:443/")
    dialog.get_by_label("网站名称").fill("不应覆盖根路径")
    with page.expect_response(
        lambda response: response.request.method == "POST" and response.url.endswith("/api/v1/websites")
    ) as conflict:
        dialog.get_by_role("button", name="确认", exact=True).click()
    assert conflict.value.status == 409
    assert conflict.value.json()["code"] == "WEBSITE_ALREADY_EXISTS"
    expect(dialog.get_by_role("alert")).to_contain_text("该网站已收录")
    entry = dialog.get_by_role("button", name="查看并编辑原条目", exact=True)
    expect(entry).to_be_visible()
    entry.click()
    edit = page.get_by_role("dialog", name="编辑网站")
    expect(edit).to_be_visible()
    expect(edit.get_by_label("网站名称")).to_have_value("根路径原条目")
    expect(edit.get_by_label("网址", exact=True)).to_have_value("https://exists.example.com/")
    edit.get_by_role("button", name="关闭", exact=True).click()
    assert row_by_id(origin, root_id) == root_before
    assert not errors, errors[:5]
    context.close()


def test_stale_cache_missing_original(
    browser: Browser, origin: str, fixture: dict[str, str], errors: list[str], db_path: Path
) -> None:
    """本地仍保留原条目旧快照但服务端已物理删除：点击入口主动刷新目录且不打开失效编辑。"""
    import sqlite3

    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    track(page, errors)
    # 阻断 SSE 且不等待 30 秒轮询，确保本页仍展示服务端物理删除前的旧快照。
    page.route("**/api/v1/events", lambda route: route.abort())
    page.goto(origin)
    expect(page.locator("section.grid article", has_text="原条目已更新")).to_be_visible()
    page.get_by_role("button", name="添加网站", exact=True).click()
    dialog = page.get_by_role("dialog", name="添加网站")
    dialog.get_by_label("网址", exact=True).fill("https://exists.example.com/docs")
    dialog.get_by_label("网站名称").fill("陈旧缓存定位")
    dialog.get_by_role("button", name="确认", exact=True).click()
    entry = dialog.get_by_role("button", name="查看并编辑原条目", exact=True)
    expect(entry).to_be_visible()
    with sqlite3.connect(db_path) as db:
        db.execute("DELETE FROM websites WHERE id=?", (fixture["source_id"],))
        db.commit()
    # 页面缓存仍包含原条目；点击入口先经 preview 得到 ready，再刷新目录并清除入口。
    assert page.locator("section.grid article", has_text="原条目已更新").count() == 1
    with page.expect_response(
        lambda response: response.request.method == "GET"
        and "/api/v1/catalog?" in response.url
        and "page=1" in response.url
    ) as refreshed:
        entry.click()
    assert refreshed.value.status == 200
    expect(dialog.get_by_role("alert")).to_contain_text("原条目尚未同步，请稍后重试。")
    expect(dialog.get_by_role("button", name="查看并编辑原条目", exact=True)).to_have_count(0)
    expect(page.get_by_role("dialog", name="编辑网站")).to_have_count(0)
    expect(page.locator("section.grid article", has_text="原条目已更新")).to_have_count(0)
    page.unroute("**/api/v1/events")
    dialog.get_by_role("button", name="关闭", exact=True).click()
    assert all(row["id"] != fixture["source_id"] for row in catalog(origin))
    assert not errors, errors[:5]
    context.close()


BATCH_FAIL_URL = "https://fail-batch.example.com/"
BATCH_LOST_URL = "https://response-lost.example.com/"
BATCH_ABANDONED_URL = "https://abandoned-response.example.com/"
BATCH_MOBILE_FAIL_URL = "https://mobile-fail.example.com/"


def track_batch(page: Page, origin: str, monitor: dict) -> None:
    """记录站点创建请求，按场景选择无副作用 503 或真实落库后丢弃响应。"""
    unavailable = json.dumps(
        {
            "code": "SERVICE_UNAVAILABLE",
            "message": "服务暂不可用，请稍后重试",
            "data": None,
            "request_id": "probe",
        },
        ensure_ascii=False,
    )

    def record_posts(route) -> None:
        request = route.request
        assert request.method == "POST", request.method
        payload = json.loads(request.post_data or "{}")
        url = payload.get("url", "")
        if url == monitor.get("lost_url") and not monitor.get("lost_served"):
            monitor["lost_served"] = True
            response = route.fetch()
            monitor["lost_status"] = response.status
            monitor["lost_body"] = response.json()
            monitor["lost_key"] = request.headers.get("idempotency-key", "")
            monitor["all"].append(
                {
                    "url": url,
                    "key": monitor["lost_key"],
                    "category_id": payload.get("category_id", ""),
                }
            )
            route.fulfill(status=503, content_type="application/json", body=unavailable)
            return
        monitor["all"].append(
            {
                "url": url,
                "key": request.headers.get("idempotency-key", ""),
                "category_id": payload.get("category_id", ""),
            }
        )
        if url == monitor.get("synthetic_url") and not monitor.get("synthetic_served"):
            monitor["synthetic_served"] = True
            route.fulfill(status=503, content_type="application/json", body=unavailable)
            return
        route.continue_()

    page.route(origin + "/api/v1/websites", record_posts)


def watch_external(page: Page, origin: str) -> list[str]:
    external: list[str] = []
    page.on(
        "request",
        lambda request: external.append(request.url)
        if not request.url.startswith(origin) and not request.url.startswith(("data:", "blob:"))
        else None,
    )
    return external


def create_batch_fixture(origin: str) -> None:
    """预置已收录与回收站网址，用于批量粘贴混合批次。"""
    default = next(
        group["id"]
        for group in api(origin, "GET", "catalog")[1]["data"]["categories"]
        if group["builtin"]
    )
    for url, name in (
        ("https://listed-batch.example.com/", "已收录批次站"),
        ("https://trash-batch.example.com/", "回收站批次站"),
    ):
        status, created = api(
            origin,
            "POST",
            "websites",
            {"url": url, "name": name, "description": "既有描述", "category_id": default},
        )
        assert status == 201, created
        if "trash-batch" in url:
            status, _ = api(origin, "DELETE", f"websites/{created['data']['id']}?version=1", None)
            assert status == 200


def open_batch(page: Page) -> Locator:
    page.get_by_role("button", name="批量粘贴", exact=True).click()
    batch = page.get_by_role("dialog", name="批量粘贴")
    expect(batch).to_be_visible()
    return batch


def batch_row(batch: Locator, url: str) -> Locator:
    return batch.locator("section", has_text=url)


def wait_batch_status(batch: Locator, expected: str) -> str:
    summary = batch.locator("p[role='status']").first
    expect(summary).to_contain_text(expected, timeout=10000)
    return summary.inner_text()


def preview_batch(batch: Locator, text: str) -> None:
    batch.get_by_label("每行一个网址", exact=False).fill(text)
    batch.get_by_role("button", name="预览网址", exact=True).click()


def test_batch_partial_failure_retry_same_key(
    browser: Browser, origin: str, errors: list[str]
) -> None:
    """同步批量粘贴单项 503 后仅重试失败行、沿用幂等键并保留成功项。"""
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    track(page, errors)
    external = watch_external(page, origin)
    monitor = {"all": [], "synthetic_url": BATCH_FAIL_URL}
    track_batch(page, origin, monitor)
    page.goto(origin)
    expect(page.locator("section.grid article").first).to_be_visible()
    baseline = active(origin)
    batch = open_batch(page)
    preview_batch(
        batch,
        "https://ok-one.example.com\nhttps://fail-batch.example.com\nhttps://ok-two.example.com\n"
        "https://listed-batch.example.com/\nhttps://trash-batch.example.com/\n",
    )
    expect(batch.get_by_text("可导入", exact=True)).to_have_count(3)
    expect(batch.get_by_text("已收录", exact=True)).to_have_count(1)
    expect(batch.get_by_text("回收站中", exact=True)).to_have_count(1)
    expect(batch.get_by_text("同批重复", exact=True)).to_have_count(0)
    batch.get_by_role("button", name="确认导入 3 条", exact=True).click()
    assert wait_batch_status(batch, "跳过 2") == "成功 2 · 失败 1 · 跳过 2"
    assert len(monitor["all"]) == 3, monitor["all"]
    keys = {entry["url"]: entry["key"] for entry in monitor["all"]}
    assert all(UUID(key).version == 4 for key in keys.values()), keys
    assert len(set(keys.values())) == 3
    assert all(entry["category_id"] for entry in monitor["all"])
    fail_row = batch_row(batch, BATCH_FAIL_URL)
    expect(fail_row).to_contain_text("失败 服务暂不可用，请稍后重试")
    retry = fail_row.get_by_role("button", name="重试此项", exact=True)
    expect(retry).to_have_count(1)
    retry.click()
    assert wait_batch_status(batch, "失败 0") == "成功 3 · 失败 0 · 跳过 2"
    assert len(monitor["all"]) == 4, monitor["all"]
    assert monitor["all"][-1]["url"] == BATCH_FAIL_URL
    assert monitor["all"][-1]["key"] == keys[BATCH_FAIL_URL]
    expect(batch.get_by_role("button", name="重试此项", exact=True)).to_have_count(0)
    expect(batch.get_by_role("button", name="确认导入", exact=False)).to_have_count(0)
    after = active(origin)
    old_urls = {row["url"] for row in baseline}
    created = {row["url"]: row for row in after if row["url"] not in old_urls}
    assert len(after) == len(baseline) + 3
    assert set(created) == {
        "https://ok-one.example.com/",
        "https://fail-batch.example.com/",
        "https://ok-two.example.com/",
    }
    batch.get_by_role("button", name="关闭", exact=True).click()
    expect(batch).to_be_hidden()
    for host in ("ok-one.example.com", "fail-batch.example.com", "ok-two.example.com"):
        expect(page.locator("section.grid article", has_text=host)).to_have_count(1)
    page.reload()
    expect(page.locator("section.grid article").first).to_be_visible()
    for host in ("ok-one.example.com", "fail-batch.example.com", "ok-two.example.com"):
        expect(page.locator("section.grid article", has_text=host)).to_have_count(1)
    assert len(active(origin)) == len(after)

    # 再次预览混合批次：已收录与回收站条目均不可勾选；关闭不写入。
    batch = open_batch(page)
    preview_batch(
        batch,
        "https://listed-batch.example.com/\nhttps://fail-batch.example.com/episode-2\n"
        "https://trash-batch.example.com/\n",
    )
    expect(batch.get_by_text("已收录", exact=True)).to_have_count(1)
    expect(batch.get_by_text("回收站中", exact=True)).to_have_count(1)
    expect(batch.get_by_text("可导入", exact=True)).to_have_count(1)
    expect(batch.locator("input[type='checkbox']:checked")).to_have_count(1)
    batch.get_by_role("button", name="关闭", exact=True).click()
    assert len(active(origin)) == len(after)
    assert external == [], external
    assert not errors, errors[:5]
    context.close()


def test_batch_response_loss_and_retry_replay(
    browser: Browser, origin: str, errors: list[str]
) -> None:
    """服务端已写入但客户端收到 503：保留失败行，同键重试返回原记录且不重复。"""
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    track(page, errors)
    external = watch_external(page, origin)
    monitor = {"all": [], "lost_url": BATCH_LOST_URL}
    track_batch(page, origin, monitor)
    page.goto(origin)
    expect(page.locator("section.grid article").first).to_be_visible()
    baseline = active(origin)
    batch = open_batch(page)
    preview_batch(batch, f"{BATCH_LOST_URL}\nhttps://steady-batch.example.com/\n")
    expect(batch.get_by_text("可导入", exact=True)).to_have_count(2)
    batch.get_by_role("button", name="确认导入 2 条", exact=True).click()
    assert wait_batch_status(batch, "跳过 0") == "成功 1 · 失败 1 · 跳过 0"
    assert len(monitor["all"]) == 2, monitor["all"]
    assert monitor["lost_status"] == 201, monitor
    assert monitor["lost_body"]["code"] == "SUCCESS"
    lost_id = monitor["lost_body"]["data"]["id"]
    lost_key = monitor["lost_key"]
    assert monitor["all"][0]["url"] == BATCH_LOST_URL
    assert monitor["all"][0]["key"] == lost_key
    assert monitor["all"][0]["category_id"]
    persisted = row_by_id(origin, lost_id)
    assert persisted["url"] == BATCH_LOST_URL and persisted["deleted_at"] is None
    assert len(active(origin)) == len(baseline) + 2
    fail_row = batch_row(batch, BATCH_LOST_URL)
    expect(fail_row).to_contain_text("失败 服务暂不可用，请稍后重试")
    retry = fail_row.get_by_role("button", name="重试此项", exact=True)
    retry.click()
    assert wait_batch_status(batch, "失败 0") == "成功 2 · 失败 0 · 跳过 0"
    assert len(monitor["all"]) == 3, monitor["all"]
    assert monitor["all"][-1]["url"] == BATCH_LOST_URL
    assert monitor["all"][-1]["key"] == lost_key
    # 同键同内容重放复用首次写入的 ID，原记录及目录中该 URL 均仍唯一。
    assert row_by_id(origin, lost_id) == persisted
    assert sum(row["url"] == BATCH_LOST_URL for row in active(origin)) == 1
    expect(batch.get_by_role("button", name="重试此项", exact=True)).to_have_count(0)
    batch.get_by_role("button", name="关闭", exact=True).click()
    expect(page.locator("section.grid article", has_text="response-lost.example.com")).to_have_count(1)
    assert external == [], external
    assert not errors, errors[:5]
    context.close()


def test_batch_abandoned_failure_and_mobile_retry(
    browser: Browser, origin: str, errors: list[str]
) -> None:
    """未重试就关闭不会自动重放；重开预览显示已收录；手机可重试失败项。"""
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    track(page, errors)
    external = watch_external(page, origin)
    monitor = {"all": [], "lost_url": BATCH_ABANDONED_URL}
    track_batch(page, origin, monitor)
    page.goto(origin)
    expect(page.locator("section.grid article").first).to_be_visible()
    batch = open_batch(page)
    preview_batch(batch, f"{BATCH_ABANDONED_URL}\nhttps://abandoned-steady.example.com/\n")
    expect(batch.get_by_text("可导入", exact=True)).to_have_count(2)
    batch.get_by_role("button", name="确认导入 2 条", exact=True).click()
    assert wait_batch_status(batch, "跳过 0") == "成功 1 · 失败 1 · 跳过 0"
    assert monitor["lost_status"] == 201 and len(monitor["all"]) == 2
    lost_id = monitor["lost_body"]["data"]["id"]
    assert row_by_id(origin, lost_id)["url"] == BATCH_ABANDONED_URL
    batch.get_by_role("button", name="关闭", exact=True).click()
    batch = open_batch(page)
    expect(batch.get_by_label("每行一个网址", exact=False)).to_be_visible()
    expect(batch.get_by_role("button", name="重试此项", exact=True)).to_have_count(0)
    preview_batch(batch, BATCH_ABANDONED_URL)
    expect(batch.get_by_text("已收录", exact=True)).to_have_count(1)
    existing_checkbox = batch.locator("input[type='checkbox']")
    expect(existing_checkbox).to_have_count(1)
    expect(existing_checkbox).to_be_disabled()
    expect(existing_checkbox).not_to_be_checked()
    confirm = batch.get_by_role("button", name="确认导入 0 条", exact=True)
    expect(confirm).to_be_disabled()
    assert len(monitor["all"]) == 2
    assert sum(row["url"] == BATCH_ABANDONED_URL for row in active(origin)) == 1
    batch.get_by_role("button", name="关闭", exact=True).click()
    assert external == [], external
    context.close()

    mobile = browser.new_context(viewport={"width": 390, "height": 844})
    phone = mobile.new_page()
    track(phone, errors)
    phone_external = watch_external(phone, origin)
    mobile_monitor = {"all": [], "synthetic_url": BATCH_MOBILE_FAIL_URL}
    track_batch(phone, origin, mobile_monitor)
    phone.goto(origin)
    expect(phone.locator("section.grid article").first).to_be_visible()
    phone_batch = open_batch(phone)
    preview_batch(
        phone_batch,
        f"{BATCH_MOBILE_FAIL_URL}\nhttps://mobile-ok.example.com/\n",
    )
    expect(phone_batch.get_by_text("可导入", exact=True)).to_have_count(2)
    phone_batch.get_by_role("button", name="确认导入 2 条", exact=True).click()
    assert wait_batch_status(phone_batch, "跳过 0") == "成功 1 · 失败 1 · 跳过 0"
    assert len(mobile_monitor["all"]) == 2
    fail_row = batch_row(phone_batch, BATCH_MOBILE_FAIL_URL)
    retry = fail_row.get_by_role("button", name="重试此项", exact=True)
    expect(retry).to_be_visible()
    overflow = "document.documentElement.scrollWidth - document.documentElement.clientWidth"
    assert phone.evaluate(overflow) <= 1
    assert phone_batch.evaluate("el => el.scrollWidth - el.clientWidth") <= 1
    box = retry.bounding_box()
    assert box and box["x"] >= 0 and box["x"] + box["width"] <= 390, box
    first_key = next(entry["key"] for entry in mobile_monitor["all"] if entry["url"] == BATCH_MOBILE_FAIL_URL)
    retry.click()
    assert wait_batch_status(phone_batch, "失败 0") == "成功 2 · 失败 0 · 跳过 0"
    assert len(mobile_monitor["all"]) == 3
    assert mobile_monitor["all"][-1]["url"] == BATCH_MOBILE_FAIL_URL
    assert mobile_monitor["all"][-1]["key"] == first_key and first_key
    expect(phone_batch.get_by_role("button", name="重试此项", exact=True)).to_have_count(0)
    assert phone_batch.evaluate("el => el.scrollWidth - el.clientWidth") <= 1
    assert phone.evaluate(overflow) <= 1
    phone_batch.get_by_role("button", name="关闭", exact=True).click()
    expect(phone.locator("section.grid article", has_text="mobile-fail.example.com")).to_have_count(1)
    expect(phone.locator("section.grid article", has_text="mobile-ok.example.com")).to_have_count(1)
    phone.reload()
    expect(phone.locator("section.grid article").first).to_be_visible()
    expect(phone.locator("section.grid article", has_text="mobile-fail.example.com")).to_have_count(1)
    assert phone_external == [], phone_external
    assert not errors, errors[:5]
    mobile.close()


def main() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        tmp_path = Path(tmp)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        db_path = tmp_path / "r01-duplicate.db"
        env = dict(
            os.environ,
            ANYDOOR_DATABASE_URL="sqlite+aiosqlite:///" + db_path.as_posix(),
            ANYDOOR_STORAGE_ROOT=str(tmp_path / "files"),
            ANYDOOR_BACKUP_ROOT=str(tmp_path / "backups"),
            ANYDOOR_METADATA_HOSTS="",
        )
        (tmp_path / "files").mkdir()
        (tmp_path / "backups").mkdir()
        subprocess.run(
            [str(BACKEND / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")), "-m", "alembic", "upgrade", "head"],
            cwd=BACKEND,
            env=env,
            check=True,
        )
        with server(env, port) as origin:
            fixture = create_fixture(origin)
            create_batch_fixture(origin)
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="msedge")
                try:
                    errors: list[str] = []
                    test_add_duplicate_variants_and_edit_original(browser, origin, fixture, errors)
                    test_error_code_exclusion_and_reset(browser, origin, fixture, errors)
                    test_original_moved_to_trash_or_missing_and_mobile(browser, origin, fixture, errors)
                    test_original_missing_offline_and_preview_failure(browser, origin, fixture, errors, db_path)
                    test_root_slash_variant(browser, origin, fixture, errors)
                    test_stale_cache_missing_original(browser, origin, fixture, errors, db_path)
                    test_batch_partial_failure_retry_same_key(browser, origin, errors)
                    test_batch_response_loss_and_retry_replay(browser, origin, errors)
                    test_batch_abandoned_failure_and_mobile_retry(browser, origin, errors)
                finally:
                    browser.close()
    print("R01 duplicate entry smoke passed")


if __name__ == "__main__":
    main()
