"""R30/R31 任务中心新增界面：任务策略、周期计划、备份记录/删除、存储与未引用图片、团队图标库、操作日志及中断任务。

只使用临时 SQLite、临时文件/备份目录与随机回环端口；所有测试数据均为虚构。
"""

from __future__ import annotations

import io
import json
import os
import re
import socket
import sqlite3
import subprocess
import tempfile
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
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
    headers: dict[str, str] | None = None,
    raw: bytes | None = None,
) -> tuple[int, dict]:
    body = raw if raw is not None else (None if payload is None else json.dumps(payload).encode())
    request = Request(
        origin + "/api/v1/" + path,
        data=body,
        method=method,
        headers={
            "Content-Type": "application/json",
            "Idempotency-Key": str(uuid4()),
            **(headers or {}),
        },
    )
    try:
        with urlopen(request, timeout=15) as response:
            return response.status, json.loads(response.read())
    except HTTPError as error:
        return error.code, json.loads(error.read())


def track(page: Page, errors: list[str]) -> None:
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_default_timeout(10000)


def image_bytes(color: tuple[int, int, int]) -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (72, 72), color).save(output, format="PNG")
    return output.getvalue()


def open_tasks(page: Page):
    page.get_by_role("button", name="任务中心", exact=False).first.click()
    dialog = page.get_by_role("dialog", name="任务中心")
    expect(dialog).to_be_visible()
    return dialog


def close_tasks(dialog) -> None:
    dialog.get_by_role("button", name="关闭", exact=True).click()
    expect(dialog).to_be_hidden()


def check(browser: Browser, origin: str, db_path: Path, tmp_path: Path) -> None:
    errors: list[str] = []
    desktop = browser.new_context(viewport={"width": 1440, "height": 900}, accept_downloads=True)
    page = desktop.new_page()
    track(page, errors)
    status, created = api(
        origin,
        "POST",
        "websites",
        {
            "url": "https://task-ui.example.com",
            "name": "任务界面站点",
            "description": "虚构回归目标",
        },
    )
    assert status == 201, created
    site_id = created["data"]["id"]
    page.goto(origin)
    expect(page.locator("article")).to_have_count(1)

    # 1) 任务执行策略：初次 GET 失败时不显示可编辑表单/保存入口，仅可重试；恢复后可保存。
    page.route("**/api/v1/task-policies", lambda route: route.fulfill(status=503, json={"code": "UNAVAILABLE", "message": "策略暂时不可用"}))
    dialog = open_tasks(page)
    policies = dialog.locator("details.task-policies")
    policies.locator("summary").click()
    expect(policies.get_by_role("alert")).to_contain_text("读取成功前不能修改共享策略")
    expect(policies.get_by_role("button", name="保存执行策略…", exact=True)).to_have_count(0)
    expect(policies.locator("input[type=number]")).to_have_count(0)
    # 重试仍失败也不显示表单。
    policies.get_by_role("button", name="重新读取执行策略", exact=True).click()
    expect(policies.get_by_role("alert")).to_contain_text("读取成功前不能修改共享策略")
    expect(policies.locator("input[type=number]")).to_have_count(0)
    page.unroute("**/api/v1/task-policies")
    policies.get_by_role("button", name="重新读取执行策略", exact=True).click()
    expect(policies.locator("input[type=number]")).to_have_count(12)
    refresh_inputs = policies.locator(".policy-row").first.locator("input")
    expect(refresh_inputs.nth(0)).to_have_value("1")
    # 越界输入禁用保存，并提示范围。
    refresh_inputs.nth(0).fill("5")
    expect(policies.get_by_role("alert")).to_contain_text("并发须为 1 至 4")
    expect(policies.get_by_role("button", name="保存执行策略…", exact=True)).to_be_disabled()
    refresh_inputs.nth(0).fill("2")
    refresh_inputs.nth(1).fill("30")
    refresh_inputs.nth(2).fill("1")
    expect(policies.get_by_role("button", name="保存执行策略…", exact=True)).to_be_enabled()
    policies.get_by_role("button", name="保存执行策略…", exact=True).click()
    confirm = policies.get_by_role("group", name="确认执行策略变更")
    expect(confirm).to_contain_text("版本 0")
    # 取消不落库。
    confirm.get_by_role("button", name="取消", exact=True).click()
    expect(policies.get_by_role("button", name="保存执行策略…", exact=True)).to_be_enabled()
    policies.get_by_role("button", name="保存执行策略…", exact=True).click()
    policies.get_by_role("button", name="确认保存执行策略", exact=True).click()
    expect(policies.get_by_role("status")).to_contain_text("执行策略已保存")
    _, saved_policies = api(origin, "GET", "task-policies")
    assert saved_policies["data"]["version"] == 1
    assert saved_policies["data"]["policies"]["refresh"] == {
        "concurrency": 2, "timeout_seconds": 30, "retries": 1
    }
    # 版本冲突：另一端更新后，保存失败保留草稿并显示服务器提示；重新读取可恢复。
    refresh_inputs = policies.locator(".policy-row").first.locator("input")
    refresh_inputs.nth(1).fill("40")
    _, other = api(origin, "GET", "task-policies")
    changed = dict(other["data"]["policies"])
    changed["cover"] = {"concurrency": 3, "timeout_seconds": 60, "retries": 2}
    assert api(origin, "PUT", "task-policies", {"version": other["data"]["version"], "policies": changed})[0] == 200
    policies.get_by_role("button", name="保存执行策略…", exact=True).click()
    policies.get_by_role("button", name="确认保存执行策略", exact=True).click()
    expect(policies.get_by_role("alert")).to_contain_text("当前草稿已保留")
    expect(refresh_inputs.nth(1)).to_have_value("40")
    policies.get_by_role("button", name="重新读取最新策略", exact=True).click()
    expect(refresh_inputs.nth(1)).to_have_value("30")
    assert api(origin, "GET", "task-policies")[1]["data"]["policies"]["cover"]["concurrency"] == 3
    policies.locator("summary").click()

    # 2) 通用定时任务计划：无计划空态 → 新增/编辑/脏检查保存确认 → 立即执行跳转任务。
    schedules = dialog.locator("details.task-schedules")
    schedules.locator("summary").click()
    expect(schedules).to_contain_text("暂无定时任务计划")
    schedules.get_by_role("button", name="新增计划", exact=True).click()
    editor = schedules.locator(".schedule-editor")
    expect(editor).to_be_visible()
    editor.get_by_label("计划名称").fill("夜间刷新")
    editor.get_by_label("任务类型").select_option(value="refresh")
    editor.get_by_label("运行周期").select_option(value="daily")
    editor.get_by_label("执行时间（北京时间）").fill("03:15")
    editor.get_by_label("启用此计划").check()
    expect(schedules).to_contain_text("每天 03:15")
    expect(schedules).to_contain_text("有未保存修改")
    # 空名称/非法间隔等显示字段错误且禁用保存；恢复有效值。
    editor.get_by_label("计划名称").fill("   ")
    expect(schedules.get_by_role("button", name="保存任务计划…", exact=True)).to_be_disabled()
    editor.get_by_label("计划名称").fill("夜间刷新")
    editor.get_by_label("运行周期").select_option(value="interval")
    editor.get_by_label("间隔分钟数（1 至 43200）").fill("0")
    expect(editor.get_by_role("alert")).to_contain_text("间隔分钟数须为 1 至 43200")
    editor.get_by_label("间隔分钟数（1 至 43200）").fill("60")
    editor.get_by_label("运行周期").select_option(value="cron")
    editor.get_by_label("Cron 表达式（分 时 日 月 星期，北京时间）").fill("0 3 * *")
    expect(editor.get_by_role("alert")).to_contain_text("五段")
    editor.get_by_label("运行周期").select_option(value="interval")
    editor.get_by_label("漏跑补偿窗口（分钟，0 为不补偿）").fill("15")
    schedules.get_by_role("button", name="保存任务计划…", exact=True).click()
    confirm = schedules.get_by_role("group", name="确认保存任务计划")
    expect(confirm).to_contain_text("共 1 项")
    confirm.get_by_role("button", name="取消", exact=True).click()
    expect(schedules.get_by_role("button", name="保存任务计划…", exact=True)).to_be_enabled()
    schedules.get_by_role("button", name="保存任务计划…", exact=True).click()
    schedules.get_by_role("button", name="确认保存共享任务计划", exact=True).click()
    expect(schedules.get_by_role("status")).to_contain_text("共享任务计划已保存")
    _, plans = api(origin, "GET", "task-plans")
    assert plans["data"]["version"] == 1 and len(plans["data"]["items"]) == 1
    plan_id = plans["data"]["items"][0]["id"]
    assert plans["data"]["items"][0]["catch_up_minutes"] == 15
    # 保存后编辑区保持展开；收拢再展开以模拟重新核对列表并定位编辑按钮。
    if schedules.get_by_role("button", name="编辑", exact=True).count() == 0:
        if schedules.get_by_role("button", name="收起编辑", exact=True).count():
            schedules.get_by_role("button", name="收起编辑", exact=True).click()
        schedules.get_by_role("button", name="编辑", exact=True).click()
    # 编辑修改名称，制造服务器版本漂移：保留草稿、展示最新值、放弃/读取最新可恢复。
    editor = schedules.locator(".schedule-editor")
    editor.get_by_label("计划名称").fill("草稿名称")
    _, current_plans = api(origin, "GET", "task-plans")
    external_plan = dict(current_plans["data"]["items"][0])
    external_plan["name"] = "外部更新名称"
    external_body = {
        "version": current_plans["data"]["version"],
        "plans": [{key: external_plan[key] for key in (
            "id", "name", "kind", "enabled", "time", "frequency", "weekday", "month_day",
            "interval_minutes", "cron_expression", "catch_up_minutes",
        )}],
    }
    status, external_saved = api(origin, "PUT", "task-plans", external_body)
    assert status == 200, external_saved
    schedules.get_by_role("button", name="保存任务计划…", exact=True).click()
    schedules.get_by_role("button", name="确认保存共享任务计划", exact=True).click()
    conflict = schedules.get_by_role("group", name="任务计划版本冲突")
    expect(conflict).to_be_visible()
    expect(conflict).to_contain_text("当前草稿已保留")
    expect(conflict).to_contain_text("外部更新名称")
    expect(editor.get_by_label("计划名称")).to_have_value("草稿名称")
    # 放弃草稿并采用最新共享值：本地草稿被替换，冲突解除。
    conflict.get_by_role("button", name="放弃计划草稿并采用最新值", exact=True).click()
    expect(schedules.get_by_role("status")).to_contain_text("已放弃计划草稿并采用最新共享版本")
    expect(schedules).to_contain_text("外部更新名称")
    # 再次编辑并制造冲突，验证保留草稿覆盖最新版本路径。
    if schedules.get_by_role("button", name="编辑", exact=True).count():
        schedules.get_by_role("button", name="编辑", exact=True).click()
    editor = schedules.locator(".schedule-editor")
    editor.get_by_label("计划名称").fill("覆盖草稿名称")
    _, drift_plans = api(origin, "GET", "task-plans")
    drift_plan = dict(drift_plans["data"]["items"][0])
    drift_plan["name"] = "第二次外部更新"
    drift_body = {
        "version": drift_plans["data"]["version"],
        "plans": [{key: drift_plan[key] for key in (
            "id", "name", "kind", "enabled", "time", "frequency", "weekday", "month_day",
            "interval_minutes", "cron_expression", "catch_up_minutes",
        )}],
    }
    assert api(origin, "PUT", "task-plans", drift_body)[0] == 200
    # 保存冲突后若最新读取失败，仍保留草稿并可重试读取；先验证成功读取后的覆盖。
    schedules.get_by_role("button", name="保存任务计划…", exact=True).click()
    schedules.get_by_role("button", name="确认保存共享任务计划", exact=True).click()
    conflict = schedules.get_by_role("group", name="任务计划版本冲突")
    expect(conflict).to_be_visible()
    expect(conflict).to_contain_text("第二次外部更新")
    expect(editor.get_by_label("计划名称")).to_have_value("覆盖草稿名称")
    # 保留草稿并覆盖最新版本：二次确认后保存，服务端落库草稿。
    schedules.get_by_role("button", name="保留草稿并覆盖最新版本…", exact=True).click()
    overwrite_confirm = schedules.get_by_role("group", name="确认保存任务计划")
    expect(overwrite_confirm).to_contain_text("整体替换")
    overwrite_confirm.get_by_role("button", name="确认保存共享任务计划", exact=True).click()
    expect(schedules.get_by_role("status")).to_contain_text("共享任务计划已保存")
    _, after_overwrite = api(origin, "GET", "task-plans")
    assert after_overwrite["data"]["items"][0]["name"] == "覆盖草稿名称"
    # 立即执行：创建真实任务并自动打开任务详情。
    schedules.get_by_role("button", name="立即执行", exact=True).click()
    detail = dialog.get_by_label("任务详情")
    expect(detail).to_be_visible()
    expect(detail).to_contain_text("网站信息刷新")
    # 后台任务对离线站点会失败，但已完成运行并写入最近任务。
    expect(detail).not_to_contain_text("等待中", timeout=15000)
    dialog.get_by_role("button", name="返回任务列表", exact=True).click()
    # 列表重新核对后最近任务已写入；若详情本次替换了自动刷新观察集合，则重新打开任务中心核对。
    schedules = dialog.locator("details.task-schedules")
    schedules.locator("summary").click()
    expect(schedules).to_contain_text("查看最近任务", timeout=15000)
    expect(schedules.get_by_role("button", name="查看最近任务", exact=True)).to_be_visible()
    close_tasks(dialog)

    # 3) 任务中心：interrupted 显示顶部提示，无重试/自动重放；移动端无横向溢出。
    status, accepted = api(
        origin,
        "POST",
        "tasks/import",
        {"items": [{"url": "https://interrupted-ui.example.com", "name": "中断项"}]},
    )
    assert status == 202, accepted
    interrupted_id = accepted["data"]["task_id"]
    deadline = time.time() + 15
    while time.time() < deadline:
        _, body = api(origin, "GET", f"tasks/{interrupted_id}")
        if body["data"]["status"] in {"succeeded", "partial", "failed"}:
            break
        time.sleep(0.05)
    with sqlite3.connect(db_path, timeout=10) as db:
        db.execute(
            "UPDATE tasks SET status='interrupted', failed=1, succeeded=0 WHERE id=?",
            (interrupted_id,),
        )
        db.execute(
            "UPDATE task_items SET status='failed', message='恢复中断，未自动重放' WHERE task_id=?",
            (interrupted_id,),
        )
        db.commit()
    dialog = open_tasks(page)
    dialog.get_by_role("combobox", name="任务状态", exact=True).select_option(label="已中断")
    expect(dialog.locator("button.job")).to_have_count(1)
    dialog.locator("button.job").first.click()
    detail = dialog.get_by_label("任务详情")
    expect(detail.get_by_role("alert")).to_contain_text("任务已中断，系统不会自动重新执行")
    # 当前实现允许成员核对后显式点击“仅重试失败项”；系统自身不自动重放，按钮必须可用且需成员主动触发。
    # 此处只验证显示提示与无自动重试行为，不替产品收紧或放宽重试规则。
    expect(detail.get_by_role("button", name="仅重试失败项", exact=True)).to_be_enabled()
    expect(detail.get_by_role("button", name="暂停", exact=True)).to_have_count(0)
    # 等待片刻确认没有自动生成新任务。
    _, before_count = api(origin, "GET", "tasks?kind=import&page_size=100")
    page.wait_for_timeout(500)
    _, after_count = api(origin, "GET", "tasks?kind=import&page_size=100")
    assert before_count["data"]["total"] == after_count["data"]["total"]
    close_tasks(dialog)

    # 移动端任务策略、计划与任务详情不横向溢出；键盘可收起/展开。
    mobile = browser.new_context(viewport={"width": 390, "height": 844})
    phone = mobile.new_page()
    track(phone, errors)
    phone.goto(origin)
    expect(phone.locator("article").first).to_be_visible()
    phone_dialog = open_tasks(phone)
    expect(phone_dialog.locator("details.task-policies")).to_be_visible()
    phone_dialog.locator("details.task-policies summary").focus()
    phone.keyboard.press("Enter")
    expect(phone_dialog.locator("details.task-policies")).to_have_attribute("open", "")
    assert phone.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") <= 1
    phone_dialog.locator("button.job").first.click()
    expect(phone_dialog.get_by_label("任务详情")).to_be_visible()
    assert phone.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") <= 1
    close_tasks(phone_dialog)
    mobile.close()

    # 4) 操作日志中文名称：task-policies、task-plans、task-plan-run 均可读。
    page.get_by_role("button", name="日志中心", exact=True).click()
    log_dialog = page.get_by_role("dialog", name="日志中心")
    expect(log_dialog).to_be_visible()
    log_dialog.get_by_role("button", name="共享操作记录", exact=True).click()
    records = log_dialog.get_by_role("region", name="共享操作记录")
    expect(records).to_contain_text("保存任务执行策略")
    expect(records).to_contain_text("保存定时任务计划")
    expect(records).to_contain_text("立即执行定时任务计划")
    log_dialog.get_by_role("button", name="关闭", exact=True).click()
    expect(log_dialog).to_be_hidden()

    # 5) 备份中心：锁定禁删提示、删除二次确认取消/确认、请求不明同幂等键重试并刷新。
    status, backup_accepted = api(origin, "POST", "tasks/backup", {"scope": "full"})
    assert status == 202, backup_accepted
    backup_id = backup_accepted["data"]["task_id"]
    deadline = time.time() + 20
    while time.time() < deadline:
        _, body = api(origin, "GET", f"tasks/{backup_id}")
        if body["data"]["status"] in {"succeeded", "failed"}:
            break
        time.sleep(0.05)
    assert body["data"]["status"] == "succeeded", body
    page.get_by_role("button", name="备份中心", exact=True).click()
    backup_dialog = page.get_by_role("dialog", name="备份中心")
    expect(backup_dialog).to_be_visible()
    row = backup_dialog.locator("article", has_text=backup_id)
    expect(row).to_contain_text("未锁定")
    # 锁定后按钮消失并显示解锁提示；解锁后恢复删除入口。
    row.get_by_role("button", name="编辑与锁定", exact=True).click()
    edit_form = backup_dialog.locator("form").filter(has_text="保存共享备份信息")
    expect(edit_form).to_have_count(1)
    editing = edit_form
    editing.get_by_label("名称").fill("回归备份")
    editing.get_by_label("锁定，免于到期清理").check()
    editing.get_by_role("button", name="保存共享备份信息", exact=True).click()
    locked_row = backup_dialog.locator("article", has_text=backup_id)
    expect(locked_row).to_contain_text("回归备份")
    expect(locked_row).to_contain_text("锁定中，解锁后可删除")
    expect(locked_row.get_by_role("button", name="删除备份", exact=True)).to_have_count(0)
    locked_row.get_by_role("button", name="编辑与锁定", exact=True).click()
    editing = backup_dialog.locator("form").filter(has_text="保存共享备份信息")
    editing.get_by_label("锁定，免于到期清理").uncheck()
    editing.get_by_role("button", name="保存共享备份信息", exact=True).click()
    row = backup_dialog.locator("article", has_text=backup_id)
    expect(row).to_contain_text("未锁定")
    row.get_by_role("button", name="删除备份", exact=True).click()
    warning = row.get_by_role("alert")
    expect(warning).to_contain_text("将永久删除")
    expect(warning).to_contain_text("无法恢复")
    warning.get_by_role("button", name="取消", exact=True).click()
    expect(row.get_by_role("alert")).to_have_count(0)
    # 首次 DELETE 在服务器已成功但客户端收到 503（模拟响应丢失）；同幂等键重试应成功。
    deletes: list[str] = []
    drop_once = {"value": True}
    def intercept(route):
        if route.request.method != "DELETE":
            route.continue_()
            return
        deletes.append(route.request.headers.get("idempotency-key", ""))
        if drop_once["value"]:
            drop_once["value"] = False
            route.fetch()
            route.fulfill(status=503, json={"code": "NETWORK_LOST", "message": "响应丢失"})
        else:
            route.continue_()
    page.route("**/api/v1/backups/*", intercept)
    row.get_by_role("button", name="删除备份", exact=True).click()
    row.get_by_role("button", name="确认永久删除", exact=True).click()
    expect(row.get_by_role("alert")).to_contain_text("响应丢失")
    expect(row.get_by_role("button", name="确认永久删除", exact=True)).to_be_enabled()
    row.get_by_role("button", name="确认永久删除", exact=True).click()
    expect(backup_dialog.locator("article", has_text=backup_id)).to_have_count(0)
    assert len(deletes) == 2 and deletes[0] and deletes[0] == deletes[1], deletes
    page.unroute("**/api/v1/backups/*", intercept)
    assert api(origin, "GET", f"tasks/{backup_id}")[0] == 404
    # 删除后记录出现在共享操作日志，名称为中文。
    backup_dialog.get_by_role("button", name="关闭", exact=True).click()
    expect(backup_dialog).to_be_hidden()
    page.get_by_role("button", name="日志中心", exact=True).click()
    log_dialog = page.get_by_role("dialog", name="日志中心")
    log_dialog.get_by_role("button", name="共享操作记录", exact=True).click()
    records = log_dialog.get_by_role("region", name="共享操作记录")
    expect(records).to_contain_text("删除备份")
    expect(records).to_contain_text("编辑备份记录")
    log_dialog.get_by_role("button", name="关闭", exact=True).click()
    expect(log_dialog).to_be_hidden()
    # 查看任务日志：从备份中心跳转任务并关闭弹窗后无残留 dialog。
    status, second_backup = api(origin, "POST", "tasks/backup", {"scope": "full"})
    assert status == 202
    second_id = second_backup["data"]["task_id"]
    deadline = time.time() + 20
    while time.time() < deadline:
        _, body = api(origin, "GET", f"tasks/{second_id}")
        if body["data"]["status"] in {"succeeded", "failed"}:
            break
        time.sleep(0.05)
    page.get_by_role("button", name="备份中心", exact=True).click()
    backup_dialog = page.get_by_role("dialog", name="备份中心")
    backup_dialog.locator("article", has_text=second_id).get_by_role("button", name="查看任务日志", exact=True).click()
    task_dialog = page.get_by_role("dialog", name="任务中心")
    expect(task_dialog.get_by_label("任务详情")).to_contain_text(second_id)
    expect(page.get_by_role("dialog")).to_have_count(1)
    close_tasks(task_dialog)

    # 6) 团队图标库与内置 8+7 图标、上传/取消/再次上传、CSP 无外部请求。
    external_requests: list[str] = []
    page.on("request", lambda request: external_requests.append(request.url) if not request.url.startswith(origin) and not request.url.startswith(("data:", "blob:")) else None)
    page.locator("article").first.get_by_role("button", name="查看详情", exact=True).click()
    detail_dialog = page.get_by_role("dialog")
    expect(detail_dialog).to_be_visible()
    icon_section = detail_dialog.get_by_role("region", name="手动图标")
    # 内置 8 通用 + 7 品牌均可键盘/按钮访问且有无障碍名称。
    icon_section.locator("details.library summary").click()
    expect(icon_section.get_by_role("group", name="通用图标").get_by_role("button")).to_have_count(8)
    expect(icon_section.get_by_role("group", name="品牌图标").get_by_role("button")).to_have_count(7)
    for label in ("网站", "开发者", "GitHub", "YouTube"):
        if label == "开发者":
            expect(icon_section.get_by_role("button", name="选择开发图标", exact=True)).to_be_visible()
        elif label == "网站":
            expect(icon_section.get_by_role("button", name="选择网站图标", exact=True)).to_be_visible()
        else:
            expect(icon_section.get_by_role("button", name=f"选择{label}图标", exact=True)).to_be_visible()
    # 选择内置图标后可取消并再次选择；不产生外部请求。
    icon_section.get_by_role("button", name="选择开发图标", exact=True).click()
    expect(icon_section.get_by_alt_text("图标裁剪预览")).to_be_visible()
    expect(icon_section.get_by_label("缩放 100%")).to_be_visible()
    icon_section.get_by_role("button", name="取消选择", exact=True).click()
    expect(icon_section.get_by_alt_text("图标裁剪预览")).to_have_count(0)
    icon_section.get_by_role("button", name="选择GitHub图标", exact=True).click()
    expect(icon_section.get_by_alt_text("图标裁剪预览")).to_be_visible()
    icon_section.get_by_role("button", name="恢复居中", exact=True).click()
    expect(icon_section.get_by_label("缩放 100%")).to_be_visible()
    # 演示图片加载失败：自定义图标上传成功、展示与刷新保留。
    icon_section.get_by_label("上传网站图标").set_input_files(
        {"name": "custom.png", "mimeType": "image/png", "buffer": image_bytes((20, 160, 90))}
    )
    expect(icon_section.get_by_alt_text("图标裁剪预览")).to_be_visible()
    # 切换内置图标以取消已选文件；再走自定义文件上传。
    icon_section.get_by_role("button", name="取消选择", exact=True).click()
    icon_section.get_by_label("上传网站图标").set_input_files(
        {"name": "custom.png", "mimeType": "image/png", "buffer": image_bytes((20, 160, 90))}
    )
    icon_section.get_by_role("button", name="确认替换图标", exact=True).click()
    expect(detail_dialog).to_be_hidden()
    page.reload()
    expect(page.locator("article img").first).to_be_visible()
    # 团队图标库：添加、展示、选用、取消删除确认、确认移除、错误恢复。
    page.locator("article").first.get_by_role("button", name="查看详情", exact=True).click()
    detail_dialog = page.get_by_role("dialog")
    library = detail_dialog.get_by_role("region", name="团队自定义图标库")
    expect(library).to_contain_text("团队图标库为空")
    library.get_by_label("图标名称").fill("回归团队图标")
    library.get_by_label("图标文件").set_input_files(
        {"name": "team.png", "mimeType": "image/png", "buffer": image_bytes((180, 80, 30))}
    )
    library.get_by_role("button", name="保存到团队图标库", exact=True).click()
    expect(library).to_contain_text("已保存到共享团队图标库")
    expect(library).to_contain_text("回归团队图标")
    # 服务端持久化：重新打开详情后仍存在且可读取 webp。
    detail_dialog.get_by_role("button", name="关闭", exact=True).click()
    page.locator("article").first.get_by_role("button", name="查看详情", exact=True).click()
    detail_dialog = page.get_by_role("dialog")
    library = detail_dialog.get_by_role("region", name="团队自定义图标库")
    expect(library).to_contain_text("回归团队图标")
    library.get_by_role("button", name="选用团队图标回归团队图标", exact=True).click()
    icon_section = detail_dialog.get_by_role("region", name="手动图标")
    expect(icon_section.get_by_alt_text("图标裁剪预览")).to_be_visible()
    icon_section.get_by_role("button", name="取消选择", exact=True).click()
    # 删除确认：取消保留；确认后移除并显示空态。
    confirm_events: list[bool] = []
    page.once("dialog", lambda confirm: (confirm_events.append(True), confirm.dismiss()))
    library.get_by_role("button", name="移除团队图标回归团队图标", exact=True).click()
    expect(library).to_contain_text("回归团队图标")
    page.once("dialog", lambda confirm: confirm.accept())
    library.get_by_role("button", name="移除团队图标回归团队图标", exact=True).click()
    expect(library).to_contain_text("团队图标库为空")
    assert confirm_events == [True]
    # 上传校验失败：非法 SVG 不提交，提示后仍可重试。
    library.get_by_label("图标名称").fill("坏图标")
    library.get_by_label("图标文件").set_input_files(
        {"name": "bad.svg", "mimeType": "image/svg+xml", "buffer": b"<svg xmlns='http://www.w3.org/2000/svg'>" + b" " * (65 * 1024)}
    )
    expect(library.get_by_role("alert")).to_contain_text("SVG")
    expect(library.get_by_role("button", name="保存到团队图标库", exact=True)).to_be_disabled()
    # 前端放行未超限的 SVG 后会由服务端受限解析拒绝，错误提示后可重新读取并保留可用状态。
    library.get_by_label("图标名称").fill("受限检测")
    library.get_by_label("图标文件").set_input_files(
        {"name": "bad.svg", "mimeType": "image/svg+xml", "buffer": b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>"}
    )
    library.get_by_role("button", name="保存到团队图标库", exact=True).click()
    expect(library.get_by_role("alert")).to_be_visible(timeout=10000)
    expect(library).to_contain_text("团队图标库为空")
    detail_dialog.get_by_role("button", name="关闭", exact=True).click()
    expect(detail_dialog).to_be_hidden()
    # 无外部请求（CSP/离线本地图标库均使用打包资源）。
    assert not external_requests, external_requests[:5]


    # 6b) R31 接口日志错误码：真实 409/422/404 写入摘要；日志中心按错误码汇总、检索，
    # TXT/JSON/CSV 导出含 code 且无敏感内容。
    first_category = api(origin, "POST", "categories", {"name": "日志错误码分类"})
    assert first_category[0] == 201, first_category[1]
    duplicate_category = api(origin, "POST", "categories", {"name": "日志错误码分类"})
    assert duplicate_category[0] == 409 and duplicate_category[1]["code"] == "CATEGORY_EXISTS", duplicate_category
    duplicate_again = api(origin, "POST", "categories", {"name": "日志错误码分类"})
    assert duplicate_again[0] == 409 and duplicate_again[1]["code"] == "CATEGORY_EXISTS", duplicate_again
    secret_value = "r31-secret-request-value"
    invalid_category = api(origin, "POST", "categories", {"name": secret_value, "private_extra": "r31-private-field"})
    assert invalid_category[0] == 422 and invalid_category[1]["code"] == "INVALID_INPUT", invalid_category
    assert secret_value not in json.dumps(invalid_category[1], ensure_ascii=False)
    assert "private_extra" not in json.dumps(invalid_category[1], ensure_ascii=False)
    missing_task_id = str(uuid4())
    missing_task = api(origin, "GET", f"tasks/{missing_task_id}")
    assert missing_task[0] == 404 and missing_task[1]["code"] == "TASK_NOT_FOUND", missing_task
    missing_with_secret = api(origin, "GET", f"tasks/{missing_task_id}?token=r31-query-secret")
    assert missing_with_secret[0] == 404 and missing_with_secret[1]["code"] == "TASK_NOT_FOUND", missing_with_secret
    extra_invalid = api(origin, "POST", "categories", {"name": "", "private_extra": "r31-private-field"})
    assert extra_invalid[0] == 422 and extra_invalid[1]["code"] == "INVALID_INPUT", extra_invalid
    status, before_logs = api(origin, "GET", "logs/requests?keyword=")
    assert status == 200, before_logs
    logs_data = before_logs["data"]
    entries = logs_data["items"]
    assert set(entries[0]) == {
        "sequence", "time", "request_id", "method", "route", "status", "code",
        "duration_ms", "level", "module", "slow_queries",
    }
    assert set(logs_data["errors"][0]) == {"method", "route", "status", "code", "count"}
    assert len(logs_data["errors"]) <= 10
    errors_by_key = {(row["method"], row["route"], row["status"], row["code"]): row["count"] for row in logs_data["errors"]}
    category_key = ("POST", "/api/v1/categories", 409, "CATEGORY_EXISTS")
    invalid_key = ("POST", "/api/v1/categories", 422, "INVALID_INPUT")
    missing_task_key = ("GET", "/api/v1/tasks/{task_id}", 404, "TASK_NOT_FOUND")
    assert errors_by_key.get(category_key, 0) >= 2
    assert errors_by_key.get(invalid_key, 0) >= 2
    assert errors_by_key.get(missing_task_key, 0) >= 1
    assert all(row["status"] >= 400 and re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", row["code"]) for row in logs_data["errors"])
    assert all(item["code"] == "" for item in entries if item["status"] < 400)
    serialized_logs = json.dumps(logs_data, ensure_ascii=False)
    assert secret_value not in serialized_logs and "r31-private-field" not in serialized_logs
    assert missing_task_id not in serialized_logs and "r31-query-secret" not in serialized_logs

    status, filtered_logs = api(origin, "GET", "logs/requests?keyword=category_exists")
    assert status == 200, filtered_logs
    category_total = filtered_logs["data"]["total"]
    assert category_total == errors_by_key[category_key] and category_total >= 2
    assert all(
        (row["method"], row["route"], row["status"], row["code"]) == category_key
        for row in filtered_logs["data"]["items"]
    )
    assert filtered_logs["data"]["errors"] == [{
        "method": "POST", "route": "/api/v1/categories", "status": 409, "code": "CATEGORY_EXISTS", "count": category_total,
    }]
    # 浏览器日志中心：汇总标题/文案、错误码筛选与明细摘要，导出 TXT/JSON/CSV 白名单含 code。
    page.get_by_role("button", name="日志中心", exact=True).click()
    log_dialog = page.get_by_role("dialog", name="日志中心")
    expect(log_dialog).to_be_visible()
    log_dialog.get_by_role("button", name="近期接口日志", exact=True).click()
    summary_title = log_dialog.locator("details summary", has_text="按接口、状态码和错误码汇总异常响应（前十）")
    expect(summary_title).to_be_visible()
    summary_title.click()
    expect(log_dialog).to_contain_text(f"409 CATEGORY_EXISTS · POST /api/v1/categories · {errors_by_key[category_key]} 次")
    expect(log_dialog).to_contain_text(f"422 INVALID_INPUT · POST /api/v1/categories · {errors_by_key[invalid_key]} 次")
    expect(log_dialog).to_contain_text(f"404 TASK_NOT_FOUND · GET /api/v1/tasks/{{task_id}} · {errors_by_key[missing_task_key]} 次")
    keyword_input = log_dialog.get_by_role("searchbox", name="请求 ID、方法、路径模板、状态码或错误码")
    keyword_input.fill("category_exists")
    log_dialog.get_by_role("button", name="查询日志", exact=True).click()
    expect(log_dialog).to_contain_text(f"匹配 {category_total} 条")
    expect(log_dialog).to_contain_text(f"409 CATEGORY_EXISTS · POST /api/v1/categories · {category_total} 次")
    details = log_dialog.locator("details:not(:has(summary:has-text('按接口、状态码和错误码汇总异常响应（前十）')))")
    summaries = details.locator("summary")
    expect(summaries).to_have_count(min(category_total, 40))
    assert all("警告 409 CATEGORY_EXISTS" in text for text in summaries.all_inner_texts())
    assert all("POST /api/v1/categories" in text for text in summaries.all_inner_texts())
    expect(log_dialog).not_to_contain_text("r31-secret-request-value")
    # 导出包含当前筛选的 code 列；TXT 为 BOM + 制表符分隔，CSV 为 BOM + 逗号，JSON 为白名单对象数组。
    for fmt in ("txt", "json", "csv"):
        with page.expect_download() as export_info:
            log_dialog.get_by_role("button", name=f"导出本页 {fmt.upper()}", exact=True).click()
        download = export_info.value
        exported_text = Path(download.path()).read_text(encoding="utf-8-sig")
        assert secret_value not in exported_text and "r31-private-field" not in exported_text
        assert missing_task_id not in exported_text and "r31-query-secret" not in exported_text
        if fmt == "json":
            rows = json.loads(exported_text)
            assert len(rows) == min(category_total, 40) and all(row["code"] == "CATEGORY_EXISTS" for row in rows)
            assert all(row["status"] == 409 and row["route"] == "/api/v1/categories" for row in rows)
            assert all(set(row) == {
                "time", "level", "module", "method", "route", "status", "code",
                "duration_ms", "request_id", "slow_queries",
            } for row in rows)
        else:
            lines = exported_text.splitlines()
            separator = "\t" if fmt == "txt" else ","
            assert lines[0].split(separator) == [
                "time", "level", "module", "method", "route", "status", "code",
                "duration_ms", "request_id", "slow_queries",
            ], lines[0]
            assert len(lines) == min(category_total, 40) + 1
            assert all("CATEGORY_EXISTS" in line for line in lines[1:])
    # 空结果筛选禁用导出；重置关键字回到全量接口摘要。
    keyword_input.fill("does_not_exist_code_never_recorded")
    log_dialog.get_by_role("button", name="查询日志", exact=True).click()
    expect(log_dialog).to_contain_text("匹配 0 条")
    expect(log_dialog).to_contain_text("当前页没有匹配的接口记录。")
    for fmt in ("TXT", "JSON", "CSV"):
        expect(log_dialog.get_by_role("button", name=f"导出本页 {fmt}", exact=True)).to_be_disabled()
    keyword_input.fill("")
    log_dialog.get_by_role("button", name="查询日志", exact=True).click()
    expect(log_dialog).to_contain_text(f"422 INVALID_INPUT · POST /api/v1/categories · {errors_by_key[invalid_key]} 次")
    expect(log_dialog.get_by_role("button", name="导出本页 TXT", exact=True)).to_be_enabled()
    log_dialog.get_by_role("button", name="关闭", exact=True).click()
    expect(log_dialog).to_be_hidden()

    # 6c) R31 模块归类：日志中心按模块筛选应命中补齐后的图标库、任务计划/策略与回收站接口，且不再落入“其他”。
    for path, expected_module in (
        ("icon-library", "files"),
        ("task-plans", "tasks"),
        ("task-policies", "tasks"),
        ("recycle-bin/expired", "catalog"),
    ):
        status, payload = api(origin, "GET", path)
        assert status == 200, (path, payload)
        _, module_logs = api(origin, "GET", f"logs/requests?module={expected_module}")
        assert any(item["route"] == f"/api/v1/{path}" and item["module"] == expected_module
                   for item in module_logs["data"]["items"]), (path, expected_module)
        _, other_logs = api(origin, "GET", "logs/requests?module=other")
        assert not any(item["route"] == f"/api/v1/{path}" for item in other_logs["data"]["items"]), path
    page.get_by_role("button", name="日志中心", exact=True).click()
    module_dialog = page.get_by_role("dialog", name="日志中心")
    expect(module_dialog).to_be_visible()
    module_dialog.get_by_role("button", name="近期接口日志", exact=True).click()
    module_select = module_dialog.get_by_role("combobox", name="模块", exact=True)
    expect(module_select).to_be_visible()
    for module, expected_routes in (
        ("files", ["/api/v1/icon-library"]),
        ("tasks", ["/api/v1/task-plans", "/api/v1/task-policies"]),
        ("catalog", ["/api/v1/recycle-bin/expired"]),
    ):
        status, expected_payload = api(origin, "GET", f"logs/requests?module={module}")
        assert status == 200, expected_payload
        expected_routes = [route for route in expected_routes if any(item["route"] == route for item in expected_payload["data"]["items"])]
        assert expected_routes, (module, expected_payload["data"]["items"])
        expected_total = expected_payload["data"]["total"]
        assert expected_payload["data"]["total"] >= len(expected_payload["data"]["items"])
        module_select.select_option(value=module)
        module_dialog.get_by_role("button", name="查询日志", exact=True).click()
        expect(module_dialog).to_contain_text(f"匹配 {expected_total} 条")
        for expected_route in expected_routes:
            expect(module_dialog).to_contain_text(f"GET {expected_route}")
        assert module_select.input_value() == module
    module_select.select_option(value="other")
    module_dialog.get_by_role("button", name="查询日志", exact=True).click()
    # 前端后台循环仍会请求 /api/v1/events，因此只为 other 等待本轮查询完成并核对不包含新归类路由。
    status, other_expected = api(origin, "GET", "logs/requests?module=other")
    assert status == 200, other_expected
    expect(module_dialog).to_contain_text(f"匹配 {other_expected['data']['total']} 条")
    expect(module_dialog).not_to_contain_text("/api/v1/icon-library")
    expect(module_dialog).not_to_contain_text("/api/v1/task-plans")
    expect(module_dialog).not_to_contain_text("/api/v1/task-policies")
    expect(module_dialog).not_to_contain_text("/api/v1/recycle-bin/expired")
    module_dialog.get_by_role("button", name="关闭", exact=True).click()
    expect(module_dialog).to_be_hidden()

    # 7) 文件管理：存储检查结果、未引用图片总量/翻页/重新引用减少。
    # 先上传一张封面随后解除引用，使其成为未引用图片；再登记一个 0 引用的模拟对象验证分页。
    for _ in range(22):
        with sqlite3.connect(db_path, timeout=10) as db:
            ident = str(uuid4())
            digest = uuid4().hex * 2
            db.execute(
                "INSERT INTO stored_files(id,digest,size,media_type,created_at) VALUES(?,?,?,?,?)",
                (ident, digest, 10, "image/webp", datetime.now(UTC).isoformat()),
            )
            db.commit()
    page.get_by_role("button", name="文件管理", exact=True).click()
    files_dialog = page.get_by_role("dialog", name="文件管理")
    expect(files_dialog).to_be_visible()
    # 存储检查：正常状态 + 无损清理探针 + 不含路径。
    files_dialog.get_by_role("button", name="检查存储配置与读写", exact=True).click()
    report = files_dialog.get_by_role("region", name="存储检查结果")
    expect(report).to_be_visible()
    expect(report).to_contain_text("本地存储检查：目录已就绪，结构正常，可读取，可写入，探针已清理")
    expect(report).to_contain_text("可用空间")
    report_blob = report.inner_text()
    assert str(tmp_path) not in report_blob
    # S3 主存储检查结果：健康与降级状态均由专用文案展示，不复用本地路径说明。
    s3_data = {
        "storage_type": "s3",
        "root_exists": True,
        "layout_valid": True,
        "readable": True,
        "writable": True,
        "cleanup": True,
        "free": None,
    }
    page.route(
        "**/api/v1/files/storage-check",
        lambda route: route.fulfill(
            status=200,
            json={"code": "SUCCESS", "message": "存储检查完成", "request_id": "s3-check", "data": s3_data},
            headers={"Cache-Control": "no-store"},
        ),
    )
    files_dialog.get_by_role("button", name="检查存储配置与读写", exact=True).click()
    expect(report).to_contain_text(
        "S3 兼容对象存储检查：存储桶可访问，可读取，可写入，探针已清理。"
    )
    expect(report).to_contain_text("对象存储不提供通用剩余空间")
    expect(report).not_to_contain_text("本地存储检查")
    page.unroute("**/api/v1/files/storage-check")
    s3_degraded = {
        **s3_data,
        "root_exists": False,
        "layout_valid": False,
        "readable": False,
        "writable": False,
        "cleanup": False,
    }
    page.route(
        "**/api/v1/files/storage-check",
        lambda route: route.fulfill(
            status=200,
            json={"code": "SUCCESS", "message": "存储检查完成", "request_id": "s3-broken", "data": s3_degraded},
            headers={"Cache-Control": "no-store"},
        ),
    )
    files_dialog.get_by_role("button", name="检查存储配置与读写", exact=True).click()
    expect(report).to_contain_text(
        "S3 兼容对象存储检查：存储桶不可访问，不可读取，不可写入，探针清理失败，请人工核对存储桶。"
    )
    expect(report).not_to_contain_text("本地存储检查")
    page.unroute("**/api/v1/files/storage-check")
    # 存储检查失败可重试。
    page.route("**/api/v1/files/storage-check", lambda route: route.fulfill(status=503, json={"code": "UNAVAILABLE", "message": "存储检查暂不可用"}))
    files_dialog.get_by_role("button", name="检查存储配置与读写", exact=True).click()
    expect(files_dialog.get_by_role("alert")).to_contain_text("存储检查暂不可用")
    page.unroute("**/api/v1/files/storage-check")
    files_dialog.get_by_role("button", name="重试存储检查", exact=True).click()
    expect(files_dialog.get_by_role("region", name="存储检查结果")).to_be_visible()
    # 未引用清单：总量不随游标变化；翻页后重新引用项减少。
    unused = files_dialog.get_by_role("region", name="未引用图片")
    files_dialog.get_by_role("button", name="预览未引用图片", exact=True).click()
    expect(unused).to_contain_text("当前未引用")
    def unused_total(text: str) -> int:
        match = re.search(r"当前未引用\s*([\d,]+)\s*个", text)
        assert match, text
        return int(match.group(1).replace(",", ""))
    total_text = unused.inner_text()
    total_before = unused_total(total_text)
    first_ids = unused.locator("code").all_inner_texts()
    assert len(first_ids) == 20
    unused.get_by_role("button", name="下一页", exact=True).click()
    expect(unused.locator("code")).not_to_have_count(20)
    expect(unused).to_contain_text(f"当前未引用 {total_before:,} 个")
    # 重新引用第二页出现的一个对象，刷新清单后总量减少 1。
    second_ids = unused.locator("code").all_inner_texts()
    assert second_ids
    reattached = second_ids[0]
    with sqlite3.connect(db_path, timeout=10) as db:
        db.execute("UPDATE websites SET icon=? WHERE id=?", ("/api/v1/files/" + reattached, site_id))
        db.commit()
    unused.get_by_role("button", name="上一页", exact=True).click()
    # 上一页回到第一页，再次展开列表刷新（组件加载时重新查询）。
    files_dialog.get_by_role("button", name="收起清单", exact=True).click()
    files_dialog.get_by_role("button", name="预览未引用图片", exact=True).click()
    expect(unused).to_contain_text("当前未引用")
    expect(unused).to_contain_text(f"当前未引用 {total_before - 1:,} 个")
    # 通过重新读取占用刷新文件管理；未引用总数减少 1。
    files_dialog.get_by_role("button", name="刷新占用", exact=True).click()
    expect(files_dialog).to_contain_text(f"未引用 {total_before - 1} 个")
    assert reattached not in first_ids
    files_dialog.get_by_role("button", name="关闭", exact=True).click()
    expect(files_dialog).to_be_hidden()
    # 图标库移除后再回到详情，状态可恢复（无残留弹窗）。
    assert page.get_by_role("dialog").count() == 0
    assert not errors, f"浏览器错误: {errors[:5]}"
    desktop.close()


def main() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        tmp_path = Path(tmp)
        db_path = tmp_path / "task-ui.db"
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
        with server(env, port) as origin:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="msedge")
                try:
                    check(browser, origin, db_path, tmp_path)
                finally:
                    browser.close()
    print("R30 task UI smoke passed")


if __name__ == "__main__":
    main()
