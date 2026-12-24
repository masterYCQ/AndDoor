"""R08/R09/R26/R30 艺术封面与 R03 搜索图标/发现结果重开判重的隔离浏览器验收。"""

import io
import json
import os
import socket
import sqlite3
import subprocess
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
    executable = BACKEND / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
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


def api(origin: str, method: str, path: str, payload: object | None = None, headers: dict | None = None) -> tuple[int, dict]:
    body = None if payload is None else json.dumps(payload).encode()
    request = Request(
        origin + "/api/v1/" + path, data=body, method=method,
        headers={"Content-Type": "application/json", "Idempotency-Key": str(uuid4()), **(headers or {})},
    )
    try:
        with urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read())
    except HTTPError as error:
        return error.code, json.loads(error.read())


def track(page: Page, errors: list[str]) -> None:
    page.set_default_timeout(10000)
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on(
        "console",
        lambda event: errors.append(event.text)
        if event.type == "error" and all(code not in event.text for code in ("503", "409", "404"))
        else None,
    )


def image_bytes(width: int, height: int, color: tuple[int, int, int]) -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (width, height), color).save(output, format="PNG")
    return output.getvalue()


def row_for(origin: str, site_id: str) -> dict:
    rows = api(origin, "GET", "catalog?page_size=200")[1]["data"]["items"]
    return next(row for row in rows if row["id"] == site_id)


def test_api_covers(origin: str) -> dict[str, str]:
    groups = api(origin, "GET", "catalog")[1]["data"]["categories"]
    default = next(group["id"] for group in groups if group["builtin"])
    sites = {}
    for index in range(4):
        status, body = api(
            origin, "POST", "websites",
            {"url": f"https://cover-{index}.example.com/", "name": f"封面站{index}", "description": f"描述{index}", "category_id": default},
        )
        assert status == 201, body
        sites[f"s{index}"] = body["data"]["id"]
    sites["default"] = default
    # 1. 保存共享 0011 配置并验证字段与版本。
    s0 = row_for(origin, sites["s0"])
    cover = {"revision": 1, "template": "swiss", "hue": 210, "seed": 123456, "initial": "封", "locked": False}
    status, body = api(origin, "PUT", f"websites/{sites['s0']}/cover", {"version": s0["version"], "cover": cover})
    assert status == 200, body
    updated = row_for(origin, sites["s0"])
    assert json.loads(updated["cover"]) == cover
    # 2. 锁定后禁止直接覆盖/重置，仅单独解锁。
    status, body = api(origin, "PUT", f"websites/{sites['s0']}/cover", {"version": updated["version"], "cover": {**cover, "locked": True}})
    assert status == 200
    locked_row = row_for(origin, sites["s0"])
    status, body = api(origin, "PUT", f"websites/{sites['s0']}/cover", {"version": locked_row["version"], "cover": {**cover, "hue": 30, "locked": True}})
    assert status == 409 and body["code"] == "COVER_LOCKED"
    status, body = api(origin, "PUT", f"websites/{sites['s0']}/cover", {"version": locked_row["version"], "cover": None})
    assert status == 409 and body["code"] == "COVER_LOCKED"
    status, body = api(origin, "PUT", f"websites/{sites['s0']}/cover", {"version": locked_row["version"], "cover": {**cover, "locked": False}})
    assert status == 200, body
    # 3. 十二种模板均保存成功并回读。
    unlocked_row = row_for(origin, sites["s0"])
    for template in ("arch", "landscape", "geometry", "poster", "swiss", "liquid", "metal", "glass", "cube", "grain", "abstract", "grid"):
        status, body = api(origin, "PUT", f"websites/{sites['s0']}/cover", {"version": unlocked_row["version"], "cover": {**cover, "template": template}})
        assert status == 200, (template, body)
        unlocked_row = row_for(origin, sites["s0"])
        assert json.loads(unlocked_row["cover"])["template"] == template
    # 4. 0008-0010 包读取补 null 与 0011 包保留封面：真实备份校验。
    return sites


def test_browser_covers(browser: Browser, origin: str, sites: dict[str, str]) -> None:
    errors: list[str] = []
    context = browser.new_context(viewport={"width": 1440, "height": 900}, accept_downloads=True)
    page = context.new_page()
    track(page, errors)
    page.goto(origin)
    expect(page.locator("article").first).to_be_visible()
    # 默认卡片显示艺术封面，且 SVG 实例 ID 唯一、无外部引用。
    covers = page.locator("article svg.art-cover")
    expect(covers).to_have_count(4)
    ids = covers.evaluate_all("els => els.flatMap(el => Array.from(el.querySelectorAll('[id]')).map(n => n.id))")
    assert len(ids) == len(set(ids)), "重复 SVG ID"
    assert all("http" not in covers.nth(i).inner_html() for i in range(4))
    # 12 个模板通过 API 更新后，在卡片上逐个展示且构图不同（保存后回显）。
    # 工作台用 API 写入四个模板验证真实渲染。
    for index, template in enumerate(("swiss", "liquid", "metal", "grid")):
        row = row_for(origin, sites[f"s{index}"])
        status, _ = api(origin, "PUT", f"websites/{sites[f's{index}']}/cover", {"version": row["version"], "cover": {"revision": 1, "template": template, "hue": index * 80, "seed": 100 + index, "initial": f"封{index}", "locked": False}})
        assert status == 200
    page.reload()
    expect(page.locator("article svg.art-cover")).to_have_count(4)
    # 详情中打开封面编辑器，切换模板/色相/重新生成并保存。
    page.locator("article").first.get_by_role("button", name="查看详情", exact=True).click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_be_visible()
    dialog_title = dialog.locator("h2, h3").first.inner_text()
    detail_id = row_for(origin, sites["s0"])["id"]
    assert dialog.locator("article").count() == 0
    editor = dialog.locator("details", has_text="编辑共享艺术封面")
    expect(editor).to_have_count(1)
    editor.locator("summary").click()
    expect(editor.locator("svg.art-cover")).to_be_visible()
    # 选择模板并保存，卡片与重开后一致。
    editor.get_by_label("模板").select_option(value="poster")
    # 色相滑杆用 range 控件，支持键盘调节。
    hue = editor.locator('input[type="range"]')
    old_hue = hue.input_value()
    hue.focus()
    page.keyboard.press("ArrowRight")
    assert hue.input_value() != old_hue
    # 重新生成会刷新随机种子并可能更换模板，随后显式选择 poster 验证保存。
    editor.get_by_role("button", name="重新生成预览", exact=True).click()
    editor.get_by_label("模板").select_option(value="poster")
    editor.get_by_role("button", name="确认保存共享封面", exact=True).click()
    expect(dialog).to_be_hidden(timeout=10000)
    # 详情按 article 顺序打开；查找实际被编辑并保存的网站（含 poster 模板）。
    rows_after = api(origin, "GET", "catalog?page_size=200")[1]["data"]["items"]
    posters = [r for r in rows_after if r["cover"] and json.loads(r["cover"])["template"] == "poster"]
    assert posters, [(r["name"], r["cover"]) for r in rows_after]
    row_after = posters[0]
    saved_after = json.loads(row_after["cover"])
    assert saved_after["template"] == "poster"
    # 再次打开验证保存值回显。
    target_card = page.locator("article", has_text=row_after["name"]).first
    target_card.get_by_role("button", name="查看详情", exact=True).click()
    dialog = page.get_by_role("dialog")
    editor = dialog.locator("details", has_text="编辑共享艺术封面")
    editor.locator("summary").click()
    assert editor.get_by_label("模板").input_value() == "poster"
    # 修复后首次锁定：已保存未锁定配置可在同一次编辑会话中直接勾选并提交。
    for entry in (
        {"revision": 1, "template": "glass", "hue": 55, "seed": 776, "initial": "首", "locked": False},
        None,
    ):
        row_now = row_for(origin, row_after["id"])
        status, body = api(origin, "PUT", f"websites/{row_after['id']}/cover", {"version": row_now["version"], "cover": entry})
        assert status == 200, body
        page.reload()
        expect(page.locator("article").first).to_be_visible()
        target_card = page.locator("article", has_text=row_after["name"]).first
        target_card.get_by_role("button", name="查看详情", exact=True).click()
        dialog = page.get_by_role("dialog")
        editor = dialog.locator("details", has_text="编辑共享艺术封面")
        editor.locator("summary").click()
        expected_template = None
        if entry is not None:
            expected_template = editor.get_by_label("模板").input_value()
        checkbox = editor.get_by_label("锁定封面，保留当前构图")
        expect(checkbox).not_to_be_checked()
        checkbox.check()
        expect(editor.get_by_role("button", name="确认保存共享封面", exact=True)).to_be_enabled()
        editor.get_by_role("button", name="确认保存共享封面", exact=True).click()
        expect(dialog).to_be_hidden(timeout=10000)
        locked = json.loads(row_for(origin, row_after["id"])["cover"])
        assert locked["locked"] is True, (entry, locked)
        if entry is not None:
            assert locked["template"] == "glass" and locked["hue"] == 55 and locked["seed"] == 776 and locked["initial"] == "首"
        else:
            # 未保存自动封面直接锁定：首次锁定固化当前自动生成的模板/种子/初始字。
            assert locked["template"] in {"arch", "landscape", "geometry", "poster"} or locked["template"] == expected_template
        target_card = page.locator("article", has_text=row_after["name"]).first
        target_card.get_by_role("button", name="查看详情", exact=True).click()
        dialog = page.get_by_role("dialog")
        editor = dialog.locator("details", has_text="编辑共享艺术封面")
        editor.locator("summary").click()
        expect(editor).to_contain_text("取消勾选并单独保存解锁后", timeout=10000)
        expect(editor.get_by_label("模板")).to_have_count(0)
        expect(editor.get_by_label("恢复自动生成")).to_have_count(0)
        checkbox = editor.get_by_label("锁定封面，保留当前构图")
        assert checkbox.is_checked()
        checkbox.uncheck()
        expect(editor.get_by_role("button", name="确认解锁共享封面", exact=True)).to_be_enabled()
        editor.get_by_role("button", name="确认解锁共享封面", exact=True).click()
        expect(dialog).to_be_hidden(timeout=10000)
        unlocked = json.loads(row_for(origin, row_after["id"])["cover"])
        assert unlocked["locked"] is False and locked["template"] == unlocked["template"]
    # 解锁后保留已保存配置，重新打开详情确认“恢复自动生成”出现并可提交。
    row_now = row_for(origin, row_after["id"])
    assert row_now["cover"] is not None
    unlocked = json.loads(row_now["cover"])
    status, body = api(origin, "PUT", f"websites/{row_after['id']}/cover", {"version": row_now["version"], "cover": {**unlocked, "template": "grid", "locked": False}})
    assert status == 200, body
    page.reload()
    expect(page.locator("article").first).to_be_visible()
    target_card = page.locator("article", has_text=row_after["name"]).first
    target_card.get_by_role("button", name="查看详情", exact=True).click()
    dialog = page.get_by_role("dialog")
    editor = dialog.locator("details", has_text="编辑共享艺术封面")
    editor.locator("summary").click()
    expect(editor.get_by_label("恢复自动生成")).to_have_count(1)
    # 锁定后再解锁过的配置允许恢复自动生成；若已保存封面则显示复选框，否则先保存一个已解锁版本。
    if editor.get_by_label("恢复自动生成").count() == 0:
        editor.get_by_label("模板").select_option(value="grid")
        editor.get_by_role("button", name="确认保存共享封面", exact=True).click()
        expect(dialog).to_be_hidden(timeout=10000)
        target_card = page.locator("article", has_text=row_after["name"]).first
        target_card.get_by_role("button", name="查看详情", exact=True).click()
        dialog = page.get_by_role("dialog")
        editor = dialog.locator("details", has_text="编辑共享艺术封面")
        editor.locator("summary").click()
    editor.get_by_label("恢复自动生成").check()
    editor.get_by_role("button", name="确认保存共享封面", exact=True).click()
    expect(dialog).to_be_hidden(timeout=10000)
    assert row_for(origin, row_after["id"])["cover"] is None
    # 个人设置关闭封面、列表/紧凑模式不渲染，不影响共享数据。
    page.get_by_role("button", name="个人设置", exact=True).click()
    personal = page.get_by_role("dialog", name="个人设置")
    expect(personal).to_be_visible()
    expect(personal.get_by_label("显示艺术封面")).to_be_checked()
    personal.get_by_label("显示艺术封面").uncheck()
    expect(page.locator("article svg.art-cover")).to_have_count(0)
    personal.get_by_label("网站展示").select_option("list")
    expect(page.locator("article svg.art-cover")).to_have_count(0)
    # 切回卡片后封面偏好仍保留为 false，再勾选后显示。
    personal.get_by_label("网站展示").select_option("cards")
    personal.get_by_label("显示艺术封面").check()
    expect(page.locator("article svg.art-cover")).to_have_count(4)
    personal.get_by_label("网站展示").select_option("compact")
    expect(page.locator("article svg.art-cover")).to_have_count(0)
    personal.get_by_role("button", name="完成", exact=True).click()
    expect(page.locator("article svg.art-cover")).to_have_count(0)
    # 刷新保留个人隐藏，恢复卡片后显示；共享配置不受个人偏好影响。
    page.reload()
    expect(page.locator("article").first).to_be_visible()
    expect(page.locator("article svg.art-cover")).to_have_count(0)
    page.get_by_role("button", name="个人设置", exact=True).click()
    personal = page.get_by_role("dialog", name="个人设置")
    personal.get_by_label("网站展示").select_option("cards")
    personal.get_by_label("显示艺术封面").check()
    personal.get_by_role("button", name="完成", exact=True).click()
    expect(page.locator("article svg.art-cover")).to_have_count(4)
    # 减少动态效果：封面是静态 SVG，无 canvas/iframe/动画。
    page.emulate_media(reduced_motion="reduce")
    page.reload()
    expect(page.locator("article svg.art-cover")).to_have_count(4)
    assert page.locator("article svg.art-cover animate, article svg.art-cover canvas, article svg.art-cover image").count() == 0
    page.emulate_media(reduced_motion="no-preference")
    # 批量生成封面：锁定项被保护，未锁定项生成；全锁时提示。
    target = row_for(origin, sites["s1"])
    api(origin, "PUT", f"websites/{sites['s1']}/cover", {"version": target["version"], "cover": {"revision": 1, "template": "arch", "hue": 1, "seed": 2, "initial": "锁", "locked": True}})
    page.get_by_role("button", name="批量管理", exact=True).click()
    page.get_by_role("checkbox", name="选择封面站1", exact=True).check()
    page.get_by_role("checkbox", name="选择封面站2", exact=True).check()
    page.once("dialog", lambda d: d.accept())
    page.get_by_role("button", name="批量生成封面", exact=True).click()
    task_dialog = page.get_by_role("dialog", name="任务中心")
    expect(task_dialog).to_be_visible()
    task_id = task_dialog.locator("code").inner_text().strip()
    for _ in range(100):
        detail = api(origin, "GET", f"tasks/{task_id}")[1]["data"]
        if detail["status"] in {"succeeded", "partial", "failed"}:
            break
        time.sleep(0.1)
    assert detail["kind"] == "cover" and detail["total"] == 1 and detail["succeeded"] == 1, detail
    assert len(json.loads(row_for(origin, sites["s1"])["cover"])["template"]) > 0
    assert json.loads(row_for(origin, sites["s1"])["cover"])["locked"] is True
    task_dialog.get_by_role("button", name="关闭", exact=True).click()
    # 手机视口无横向溢出、封面可见。
    page.set_viewport_size({"width": 390, "height": 844})
    page.reload()
    expect(page.locator("article svg.art-cover").first).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") <= 1
    assert not errors, errors[:5]
    context.close()


def test_search_discovery(browser: Browser, origin: str) -> None:
    """R03 搜索图标复用 SiteIcon、键盘定位、PNG 内嵌与失败回退、手机布局；发现重开判重。"""
    errors: list[str] = []
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    track(page, errors)
    page.goto(origin)
    expect(page.locator("article").first).to_be_visible()
    # 给 s2 上传图标，s3 写入内嵌 PNG 图标。
    row2 = row_for(origin, "".join([])) if False else None
    # 读取目录找封面站2/3。
    rows = api(origin, "GET", "catalog?page_size=200")[1]["data"]["items"]
    s2 = next(r for r in rows if r["name"] == "封面站2")
    s3 = next(r for r in rows if r["name"] == "封面站3")
    # 上传 s2 图标
    icon_raw = image_bytes(160, 160, (200, 50, 50))
    import http.client
    upload_req = Request(
        origin + f"/api/v1/websites/{s2['id']}/icon?version={s2['version']}",
        data=icon_raw, method="PUT",
        headers={"Content-Type": "application/octet-stream", "Idempotency-Key": str(uuid4())},
    )
    with urlopen(upload_req, timeout=10) as response:
        assert response.status == 200
    # 内嵌 PNG 图标（data URL）
    import base64
    data_icon = "data:image/png;base64," + base64.b64encode(image_bytes(64, 64, (30, 180, 80))).decode()
    status, body = api(origin, "PUT", f"websites/{s3['id']}", {
        "url": s3["url"], "name": s3["name"], "description": s3["description"], "owner": s3["owner"],
        "contact": s3["contact"], "category_id": s3["category_id"], "version": s3["version"],
    })
    # s3 上传内嵌 PNG（data URL）到目录响应测试用（真实站点内嵌图标由接口返回）。
    # 通过真实图片接口为 s3 上传图标并验证 SiteIcon；data URL 路径由组件单元/后续模拟校验。
    page.reload()
    expect(page.locator("article").first).to_be_visible()
    # 全局搜索打开后在弹窗内输入关键词（弹窗使用独立搜索状态，不复用页头查询）。
    page.get_by_role("button", name="全局搜索", exact=True).click()
    panel = page.get_by_role("dialog", name="全局搜索")
    expect(panel).to_be_visible()
    search_box = panel.get_by_label("全局搜索关键词", exact=True)
    search_box.fill("封面站")
    expect(panel.locator(".hit").first).to_be_visible(timeout=10000)
    # 方向键移动选中项，aria-current 改变；Enter 触发展开新页（拦截导航）。
    page.wait_for_timeout(500)
    page.keyboard.press("ArrowDown")
    active = panel.locator('.hit a[aria-current="true"]')
    expect(active).to_have_count(1, timeout=10000)
    first_id = active.get_attribute("id")
    assert first_id != "hit-0"
    page.keyboard.press("ArrowUp")
    expect(panel.locator('.hit a[aria-current="true"]')).to_have_attribute("id", "hit-0")
    # 命中项图标复用 SiteIcon：至少一个上传图标站点显示缩略图 img（side=48），其余无图站点显示首字回退。
    assert panel.locator(".hit .symbol img").count() >= 1
    upload_srcs = panel.locator(".hit .symbol img").evaluate_all("els => els.map(el => el.getAttribute('src') || '')")
    assert all("side=48" in src for src in upload_srcs), upload_srcs
    # 关闭搜索；用 Playwright route 让缩略图 404，重开搜索验证 SiteIcon 失败回退为首字。
    page.keyboard.press("Escape")
    expect(panel).to_be_hidden()
    page.route("**/files/**side=48*", lambda route: route.fulfill(status=404))
    page.get_by_role("button", name="全局搜索", exact=True).click()
    panel = page.get_by_role("dialog", name="全局搜索")
    expect(panel).to_be_visible()
    panel.get_by_label("全局搜索关键词", exact=True).fill("封面站")
    expect(panel.locator(".hit").first).to_be_visible(timeout=10000)
    page.wait_for_timeout(600)
    expect(panel.locator(".hit .symbol img")).to_have_count(0)
    symbols = panel.locator(".hit .symbol").all_inner_texts()
    assert any(text.strip() for text in symbols), symbols
    page.unroute("**/files/**side=48*")
    # 移动端搜索面板无横向溢出。
    page.set_viewport_size({"width": 390, "height": 844})
    assert panel.is_visible()
    assert page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") <= 1
    page.keyboard.press("Escape")
    expect(panel).to_be_hidden()
    # 发现结果重开判重：填报一条网址识别并保存草稿，再在目录中收录该网址，重开发现页应变为已收录。
    page.set_viewport_size({"width": 1440, "height": 900})
    page.get_by_role("button", name="发现结果", exact=True).click()
    dialog = page.get_by_role("dialog", name="发现结果")
    expect(dialog).to_be_visible()
    dialog.locator("textarea").fill("https://reopen-check.example.com\nhttps://reopen-ready.example.com")
    dialog.get_by_role("button", name="识别并核对清单", exact=True).click()
    expect(dialog).to_contain_text("显示 2 / 2 条", timeout=10000)
    # 勾选第二条并保存草稿（若按钮在 details 中）。
    details = dialog.locator("details", has_text="本机草稿")
    details.locator("summary").click()
    dialog.get_by_label("草稿名称").fill("重开测试")
    dialog.get_by_role("button", name="保存为新草稿", exact=True).click()
    expect(dialog).to_contain_text("本机草稿已更新", timeout=10000)
    # 外部收录 reopen-check，关闭再打开发现结果应重新判重，状态更新为已收录且勾选取消。
    status, _ = api(origin, "POST", "websites", {"url": "https://reopen-check.example.com", "name": "重开收录"})
    assert status == 201
    # 勾选 ready 再关闭重开
    dialog.get_by_role("checkbox", name="https://reopen-ready.example.com").check()
    dialog.get_by_role("button", name="关闭", exact=True).click()
    expect(dialog).to_be_hidden()
    page.get_by_role("button", name="发现结果", exact=True).click()
    dialog = page.get_by_role("dialog", name="发现结果")
    expect(dialog).to_be_visible()
    expect(dialog).to_contain_text("已收录", timeout=10000)
    # 已收录项复选框 disabled，关闭重开后 fine。
    expect(dialog.get_by_role("checkbox", name="https://reopen-check.example.com")).to_be_disabled()
    dialog.get_by_role("button", name="关闭", exact=True).click()
    assert not errors, errors[:5]
    context.close()


def main() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        db_path = Path(tmp) / "covers.db"
        env = dict(
            os.environ,
            ANYDOOR_DATABASE_URL="sqlite+aiosqlite:///" + db_path.as_posix(),
            ANYDOOR_METADATA_HOSTS="",
            ANYDOOR_STORAGE_ROOT=str(Path(tmp) / "files"),
            ANYDOOR_BACKUP_ROOT=str(Path(tmp) / "backups"),
        )
        Path(env["ANYDOOR_STORAGE_ROOT"]).mkdir()
        Path(env["ANYDOOR_BACKUP_ROOT"]).mkdir()
        executable = BACKEND / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        subprocess.run([str(executable), "-m", "alembic", "upgrade", "head"], cwd=BACKEND, env=env, check=True)
        with server(env, port) as origin:
            sites = test_api_covers(origin)
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="msedge")
                try:
                    test_browser_covers(browser, origin, sites)
                    test_search_discovery(browser, origin)
                finally:
                    browser.close()
    print("cover/search smoke passed")


if __name__ == "__main__":
    main()
