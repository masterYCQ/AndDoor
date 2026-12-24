"""R01/R04/R07 发现结果与单条录入的回收站恢复入口隔离浏览器验收。"""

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


def deleted_ids(origin: str) -> set[str]:
    return {row["id"] for row in catalog(origin) if row["deleted_at"]}


def track(page, errors: list[str]) -> None:
    page.set_default_timeout(10000)
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on(
        "console",
        lambda event: errors.append(event.text)
        if event.type == "error" and all(code not in event.text for code in ("409", "404"))
        else None,
    )


def create_trash_fixture(origin: str) -> dict[str, str]:
    """在隔离库预置回收站、已收录和未收录三态，以及单条录入用回收站条目。"""
    default = next(group["id"] for group in api(origin, "GET", "catalog")[1]["data"]["categories"] if group["builtin"])
    status, created = api(
        origin,
        "POST",
        "websites",
        {"url": "https://trash-discovery.example.com/path", "name": "发现回收站站", "category_id": default},
    )
    assert status == 201, created
    trash_id = created["data"]["id"]
    status, deleted = api(origin, "DELETE", f"websites/{trash_id}?version=1", None)
    assert status == 200, deleted
    status, alive = api(
        origin,
        "POST",
        "websites",
        {"url": "https://exists-discovery.example.com", "name": "已收录站", "category_id": default},
    )
    assert status == 201, alive
    status, form_trash = api(
        origin,
        "POST",
        "websites",
        {"url": "https://trash-form.example.com/docs", "name": "表单回收站站", "category_id": default},
    )
    assert status == 201, form_trash
    form_id = form_trash["data"]["id"]
    status, _ = api(origin, "DELETE", f"websites/{form_id}?version=1", None)
    assert status == 200
    status, recheck_trash = api(
        origin,
        "POST",
        "websites",
        {"url": "https://trash-recheck.example.com", "name": "重判回收站站", "category_id": default},
    )
    assert status == 201, recheck_trash
    recheck_id = recheck_trash["data"]["id"]
    status, _ = api(origin, "DELETE", f"websites/{recheck_id}?version=1", None)
    assert status == 200
    return {
        "trash_id": trash_id,
        "form_trash_id": form_id,
        "alive_id": alive["data"]["id"],
        "recheck_id": recheck_id,
    }


def test_discovery_trash_entry(browser: Browser, origin: str, fixture: dict[str, str], errors: list[str]) -> None:
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    track(page, errors)
    external: list[str] = []
    page.on("request", lambda request: external.append(request.url) if not request.url.startswith(origin) and not request.url.startswith("data:") and not request.url.startswith("blob:") else None)
    page.goto(origin)
    # 记录调用前目录与回收站快照；后续用例可能已恢复一个站，不能写死初始卡片数。
    active_before = [row for row in catalog(origin) if not row["deleted_at"]]
    expect(page.locator("section.grid article")).to_have_count(len(active_before))
    page.get_by_role("button", name="发现结果", exact=True).click()
    dialog = page.get_by_role("dialog", name="发现结果")
    expect(dialog).to_be_visible()
    # 3 条：未收录、已收录、回收站；同时验证回收站条目不可勾选、不计入勾选数量。
    dialog.locator("textarea").fill(
        "\n".join(
            [
                "https://ready-discovery.example.com",
                "https://exists-discovery.example.com",
                "https://trash-discovery.example.com/path",
            ]
        )
    )
    dialog.get_by_role("button", name="识别并核对清单", exact=True).click()
    expect(dialog).to_contain_text("显示 3 / 3 条", timeout=10000)
    trash_checkbox = dialog.get_by_role("checkbox", name="https://trash-discovery.example.com/path")
    expect(trash_checkbox).to_be_disabled()
    expect(trash_checkbox).not_to_be_checked()
    expect(dialog.get_by_role("checkbox", name="https://exists-discovery.example.com")).to_be_disabled()
    # 只勾选未收录项，确认数量不包含回收站/已收录。
    dialog.get_by_role("checkbox", name="https://ready-discovery.example.com").check()
    expect(dialog).to_contain_text("已选 1 条")
    expect(dialog.get_by_role("button", name="确认收录全部 1 个勾选项", exact=True)).to_be_enabled()
    # 筛选“回收站中”：只保留回收站条目，入口按钮出现；取消勾选/勾选可见未收录项均不能选中它。
    dialog.get_by_label("收录状态", exact=True).select_option(label="回收站中")
    expect(dialog).to_contain_text("显示 1 / 3 条")
    expect(dialog.locator("article")).to_have_count(1)
    entry = dialog.get_by_role("button", name="查看回收站并恢复", exact=True)
    expect(entry).to_be_visible()
    expect(entry).to_be_enabled()
    dialog.get_by_role("button", name="勾选可见未收录项", exact=True).click()
    expect(trash_checkbox).not_to_be_checked()
    expect(dialog).to_contain_text("已选 1 条")
    before = catalog(origin)
    trash_before = deleted_ids(origin)
    # 点击入口：发现弹窗关闭并切换回收站，共享数据不自动恢复。
    entry.click()
    expect(dialog).to_be_hidden()
    expect(page.get_by_role("button", name="回收站", exact=True)).to_have_attribute("aria-pressed", "true")
    expect(page.locator("section.grid article")).to_have_count(len(trash_before))
    expect(page.locator("section.grid article", has_text="发现回收站站")).to_be_visible()
    assert catalog(origin) == before
    assert fixture["trash_id"] in deleted_ids(origin)
    # 回收站页仍提供正常恢复入口；确认后目录恢复、无站外请求。
    page.locator("section.grid article", has_text="发现回收站站").get_by_role("button", name="恢复", exact=True).click()
    page.get_by_role("dialog", name="恢复网站").get_by_role("button", name="确认", exact=True).click()
    expect(page.get_by_role("button", name="网站目录", exact=True)).to_have_attribute("aria-pressed", "true")
    assert fixture["trash_id"] not in deleted_ids(origin)
    expect(page.locator("section.grid article", has_text="发现回收站站")).to_be_visible()
    assert external == [], external
    assert not errors, errors[:5]
    context.close()


def test_discovery_mobile_trash_entry(browser: Browser, origin: str, fixture: dict[str, str], errors: list[str]) -> None:
    """移动端回收站入口可访问且无横向溢出，点击仅切页不恢复。"""
    context = browser.new_context(viewport={"width": 390, "height": 844})
    page = context.new_page()
    track(page, errors)
    page.goto(origin)
    # 发现结果保留上次 rows 时只核对当前；先关闭再重新打开以触发重新判重。
    page.get_by_role("button", name="发现结果", exact=True).click()
    dialog = page.get_by_role("dialog", name="发现结果")
    expect(dialog).to_be_visible()
    if dialog.get_by_label("收录状态", exact=True).count():
        dialog.get_by_label("收录状态", exact=True).select_option(label="回收站中")
        expect(dialog.get_by_role("button", name="查看回收站并恢复", exact=True)).to_be_visible(timeout=10000)
    else:
        dialog.locator("textarea").fill("https://trash-discovery.example.com/path")
        dialog.get_by_role("button", name="识别并核对清单", exact=True).click()
        expect(dialog.get_by_role("button", name="查看回收站并恢复", exact=True)).to_be_visible(timeout=10000)
    assert page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") <= 1
    before = deleted_ids(origin)
    dialog.get_by_role("button", name="查看回收站并恢复", exact=True).click()
    expect(dialog).to_be_hidden()
    expect(page.get_by_role("button", name="回收站", exact=True)).to_have_attribute("aria-pressed", "true")
    assert deleted_ids(origin) == before
    assert page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") <= 1
    assert not errors, errors[:5]
    context.close()


def discovery_state_after_restore(browser: Browser, origin: str, fixture: dict[str, str], errors: list[str]) -> None:
    """恢复后重新判重从“回收站中”转为“已收录”，入口按钮消失且不会自动勾选。"""
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    track(page, errors)
    page.goto(origin)
    page.get_by_role("button", name="发现结果", exact=True).click()
    dialog = page.get_by_role("dialog", name="发现结果")
    if dialog.get_by_role("button", name="返回原始清单", exact=True).count():
        dialog.get_by_role("button", name="返回原始清单", exact=True).click()
    dialog.locator("textarea").fill("https://trash-recheck.example.com")
    dialog.get_by_role("button", name="识别并核对清单", exact=True).click()
    expect(dialog).to_contain_text("回收站中", timeout=10000)
    expect(dialog.get_by_role("button", name="查看回收站并恢复", exact=True)).to_be_visible()
    # 通过独立 API 恢复同一网址，再在发现结果里“重新判重”。
    target = next(row for row in catalog(origin) if row["url"] == "https://trash-recheck.example.com/")
    status, _ = api(origin, "POST", f"recycle-bin/{target['id']}/restore", {"version": target["version"]})
    assert status == 200
    dialog.get_by_role("button", name="重新判重", exact=True).click()
    expect(dialog.get_by_role("button", name="查看回收站并恢复", exact=True)).to_have_count(0)
    expect(dialog.locator("article")).to_contain_text("已收录", timeout=10000)
    expect(dialog.locator("article")).not_to_contain_text("回收站中")
    checkbox = dialog.get_by_role("checkbox", name="https://trash-recheck.example.com/")
    expect(checkbox).to_be_disabled()
    expect(checkbox).not_to_be_checked()
    expect(dialog).to_contain_text("已选 0 条")
    # 清理该发现结果弹窗状态，不影响后续用例。
    dialog.get_by_role("button", name="关闭", exact=True).click()
    assert not errors, errors[:5]
    context.close()


def test_single_form_recycle_conflict_and_reset(browser: Browser, origin: str, fixture: dict[str, str], errors: list[str]) -> None:
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    track(page, errors)
    external: list[str] = []
    page.on("request", lambda request: external.append(request.url) if not request.url.startswith(origin) and not request.url.startswith("data:") and not request.url.startswith("blob:") else None)
    page.goto(origin)
    # 此时重判回收站已恢复且发现回收站站已恢复，正常目录为 3 张卡片（原 1 + 冲突后新站稍后创建前）。
    expect(page.locator("section.grid article")).to_have_count(3)
    trash_before = deleted_ids(origin)
    normal_before = [row for row in catalog(origin) if not row["deleted_at"]]

    # 1) 单条添加提交回收站已有网址：显示“前往回收站恢复”，不自动恢复、不新增。
    page.get_by_role("button", name="添加网站", exact=True).click()
    dialog = page.get_by_role("dialog", name="添加网站")
    expect(dialog).to_be_visible()
    dialog.get_by_label("网址", exact=True).fill("https://trash-form.example.com/docs")
    dialog.get_by_label("网站名称").fill("尝试重复添加")
    with page.expect_response(lambda response: response.request.method == "POST" and response.url.endswith("/api/v1/websites")) as conflict:
        dialog.get_by_role("button", name="确认", exact=True).click()
    assert conflict.value.status == 409
    assert conflict.value.json()["code"] == "WEBSITE_IN_RECYCLE_BIN"
    expect(dialog.get_by_role("alert")).to_contain_text("网址在回收站中，请先恢复")
    recover = dialog.get_by_role("button", name="前往回收站恢复", exact=True)
    expect(recover).to_be_visible()
    expect(recover).to_be_enabled()
    assert deleted_ids(origin) == trash_before
    assert [row for row in catalog(origin) if not row["deleted_at"]] == normal_before
    # 同一表单改为已收录的正常网址：提交返回 WEBSITE_ALREADY_EXISTS，旧回收站入口按结果清除。
    dialog.get_by_label("网址", exact=True).fill("https://exists-discovery.example.com")
    with page.expect_response(lambda response: response.request.method == "POST" and response.url.endswith("/api/v1/websites")) as duplicate:
        dialog.get_by_role("button", name="确认", exact=True).click()
    assert duplicate.value.status == 409
    assert duplicate.value.json()["code"] == "WEBSITE_ALREADY_EXISTS"
    expect(dialog.get_by_role("alert")).to_contain_text("该网站已收录")
    expect(dialog.get_by_role("button", name="前往回收站恢复", exact=True)).to_have_count(0)
    # 再改回回收站网址：入口随新的结果重新出现，仍未写库。
    dialog.get_by_label("网址", exact=True).fill("https://trash-form.example.com/docs")
    dialog.get_by_role("button", name="确认", exact=True).click()
    recover = dialog.get_by_role("button", name="前往回收站恢复", exact=True)
    expect(recover).to_be_visible()
    assert deleted_ids(origin) == trash_before
    assert [row for row in catalog(origin) if not row["deleted_at"]] == normal_before
    # 点击前确认不会自动跳转或残留旧入口：等待短暂时间、按钮仍在且当前仍在添加弹窗。
    page.wait_for_timeout(300)
    expect(dialog).to_be_visible()
    # 点击“前往回收站恢复”：关闭表单并切换到回收站，不自动恢复。
    recover.click()
    expect(dialog).to_be_hidden()
    expect(page.get_by_role("button", name="回收站", exact=True)).to_have_attribute("aria-pressed", "true")
    expect(page.locator("section.grid article", has_text="表单回收站站")).to_be_visible()
    assert deleted_ids(origin) == trash_before
    assert [row for row in catalog(origin) if not row["deleted_at"]] == normal_before

    # 2) 重新打开添加网站：上次 recycledConflict 不残留（没有旧“前往回收站恢复”按钮）。
    page.get_by_role("button", name="添加网站", exact=True).click()
    dialog = page.get_by_role("dialog", name="添加网站")
    expect(dialog).to_be_visible()
    expect(dialog.get_by_role("button", name="前往回收站恢复", exact=True)).to_have_count(0)
    # 3) 再次提交同一回收站网址后，改填一个从未存在的新网址再提交：成功后跳目录且无旧入口。
    dialog.get_by_label("网址", exact=True).fill("https://trash-form.example.com/docs")
    dialog.get_by_role("button", name="确认", exact=True).click()
    expect(dialog.get_by_role("button", name="前往回收站恢复", exact=True)).to_be_visible()
    dialog.get_by_label("网址", exact=True).fill("https://fresh-after-conflict.example.com")
    dialog.get_by_label("网站名称").fill("冲突后新站")
    with page.expect_response(lambda response: response.request.method == "POST" and response.url.endswith("/api/v1/websites")) as created:
        dialog.get_by_role("button", name="确认", exact=True).click()
    assert created.value.status == 201
    expect(dialog).to_be_hidden()
    expect(page.get_by_role("button", name="网站目录", exact=True)).to_have_attribute("aria-pressed", "true")
    expect(page.locator("section.grid article", has_text="冲突后新站")).to_be_visible()
    assert fixture["form_trash_id"] in deleted_ids(origin)
    # 新打开表单仍无旧入口。
    page.get_by_role("button", name="添加网站", exact=True).click()
    dialog = page.get_by_role("dialog", name="添加网站")
    expect(dialog.get_by_role("button", name="前往回收站恢复", exact=True)).to_have_count(0)
    dialog.get_by_role("button", name="关闭", exact=True).click()

    # 4) 编辑网站改为回收站已有网址：提交显示入口；点击“重新获取最新内容”后入口清除并保留草稿。
    target = next(row for row in catalog(origin) if row["name"] == "冲突后新站" and not row["deleted_at"])
    page.locator("section.grid article", has_text="冲突后新站").get_by_role("button", name="编辑", exact=True).click()
    edit = page.get_by_role("dialog", name="编辑网站")
    expect(edit).to_be_visible()
    edit.get_by_label("网址", exact=True).fill("https://trash-form.example.com/docs")
    with page.expect_response(lambda response: response.request.method == "PUT" and response.url.endswith(f"/api/v1/websites/{target['id']}")) as url_conflict:
        edit.get_by_role("button", name="确认", exact=True).click()
    assert url_conflict.value.status == 409
    assert url_conflict.value.json()["code"] == "WEBSITE_IN_RECYCLE_BIN"
    expect(edit.get_by_role("alert")).to_contain_text("网址在回收站中，请先恢复")
    expect(edit.get_by_role("button", name="前往回收站恢复", exact=True)).to_be_visible()
    expect(edit.get_by_role("button", name="重新获取最新内容", exact=True)).to_be_visible()
    # 核对最新内容：刷新成功清除旧入口，不清空草稿，网站未被改写。
    edit.get_by_role("button", name="重新获取最新内容", exact=True).click()
    expect(edit.get_by_role("button", name="前往回收站恢复", exact=True)).to_have_count(0)
    expect(edit.get_by_role("alert")).to_have_count(0)
    expect(edit.get_by_label("网址", exact=True)).to_have_value("https://trash-form.example.com/docs")
    unchanged = next(row for row in catalog(origin) if row["id"] == target["id"])
    assert unchanged["url"] == target["url"] and unchanged["deleted_at"] is None
    # 再提交回收站网址重现入口，点击后关闭编辑并切换回收站，不自动恢复。
    edit.get_by_role("button", name="确认", exact=True).click()
    recover_edit = edit.get_by_role("button", name="前往回收站恢复", exact=True)
    expect(recover_edit).to_be_visible()
    recover_edit.click()
    expect(edit).to_be_hidden()
    expect(page.get_by_role("button", name="回收站", exact=True)).to_have_attribute("aria-pressed", "true")
    assert fixture["form_trash_id"] in deleted_ids(origin)
    assert next(row for row in catalog(origin) if row["id"] == target["id"])["deleted_at"] is None
    page.get_by_role("button", name="网站目录", exact=True).click()
    expect(page.locator("section.grid article", has_text="冲突后新站")).to_be_visible()

    # 5) 编辑期间另一成员把站移入回收站：保存被编辑冲突阻止，草稿保留，不显示可用的恢复跳转。
    page.locator("section.grid article", has_text="冲突后新站").get_by_role("button", name="编辑", exact=True).click()
    edit = page.get_by_role("dialog", name="编辑网站")
    expect(edit).to_be_visible()
    edit.get_by_label("网站名称").fill("草稿待保存")
    status, _ = api(origin, "DELETE", f"websites/{target['id']}?version={target['version']}", None)
    assert status == 200
    with page.expect_response(lambda response: response.request.method == "PUT" and response.url.endswith(f"/api/v1/websites/{target['id']}")) as moved:
        edit.get_by_role("button", name="确认", exact=True).click()
    assert moved.value.status == 409
    expect(edit).to_contain_text("该网站已移入回收站或不存在。草稿已保留，不能覆盖已删除的网站。")
    # 这种情况下编辑冲突面板是“已移入回收站”，不展示 recycledConflict 入口；确认禁用且草稿未写。
    expect(edit.get_by_role("button", name="确认", exact=True)).to_be_disabled()
    expect(edit.get_by_role("button", name="前往回收站恢复", exact=True)).to_have_count(0)
    assert next(row for row in catalog(origin) if row["id"] == target["id"])["deleted_at"]
    assert next(row for row in catalog(origin) if row["id"] == target["id"])["name"] == "冲突后新站"
    # 恢复网站后手动重新获取最新内容/重新打开表单，不应残留旧冲突入口。
    status, _ = api(origin, "POST", f"recycle-bin/{target['id']}/restore", {"version": target["version"] + 1})
    assert status == 200
    edit.get_by_role("button", name="关闭", exact=True).click()
    page.get_by_role("button", name="网站目录", exact=True).click()
    page.reload()
    expect(page.locator("section.grid article", has_text="冲突后新站")).to_be_visible()
    page.get_by_role("button", name="添加网站", exact=True).click()
    dialog = page.get_by_role("dialog", name="添加网站")
    expect(dialog.get_by_role("button", name="前往回收站恢复", exact=True)).to_have_count(0)
    dialog.get_by_role("button", name="关闭", exact=True).click()
    assert external == [], external
    assert not errors, errors[:5]
    context.close()


def main() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        tmp_path = Path(tmp)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        db_path = tmp_path / "r04-recycle.db"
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
            fixture = create_trash_fixture(origin)
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="msedge")
                try:
                    errors: list[str] = []
                    test_discovery_mobile_trash_entry(browser, origin, fixture, errors)
                    discovery_state_after_restore(browser, origin, fixture, errors)
                    test_discovery_trash_entry(browser, origin, fixture, errors)
                    test_single_form_recycle_conflict_and_reset(browser, origin, fixture, errors)
                finally:
                    browser.close()
    print("R04/R01 recycle entry smoke passed")


if __name__ == "__main__":
    main()
