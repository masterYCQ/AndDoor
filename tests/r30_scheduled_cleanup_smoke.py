"""R30 定期清理任务类型隔离浏览器验收：计划编辑、立即执行、保留边界、筛选与移动端。

只使用临时 SQLite、临时存储/备份目录、随机回环端口与虚构数据；不触碰工作库。
"""

from __future__ import annotations

import json
import os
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


def track(page: Page, errors: list[str]) -> None:
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda event: errors.append(event.text)
            if event.type == "error" and "503" not in event.text else None)
    page.set_default_timeout(12000)


def wait_for(predicate, timeout: float = 20.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(0.15)
    raise AssertionError(f"等待超时：{last}")


def insert_task(
    db_path: Path,
    *,
    kind: str,
    status: str,
    ended_at: str | None,
    created_at: str | None = None,
    origin: str = "manual",
) -> str:
    ident = str(uuid4())
    created = created_at or (ended_at or datetime.now(UTC).isoformat())
    succeeded = int(status == "succeeded")
    failed = int(status in ("failed", "partial"))
    with sqlite3.connect(db_path, timeout=10) as db:
        db.execute(
            "INSERT INTO tasks(id,kind,origin,status,version,created_at,ended_at,total,succeeded,failed) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (ident, kind, origin, status, 1, created, ended_at, 1, succeeded, failed),
        )
        db.execute(
            "INSERT INTO task_items(task_id,position,operation_id,site_id,site_version,status,message) "
            "VALUES(?,0,?,?,0,?,?)",
            (ident, str(uuid4()), str(uuid4()), "succeeded" if status == "succeeded" else "failed", "现有结果"),
        )
        db.execute(
            "INSERT INTO task_events(task_id,version,occurred_at,status,succeeded,failed) "
            "VALUES(?,1,?,?,?,?)",
            (ident, ended_at or created, status, succeeded, failed),
        )
        db.commit()
    return ident


def remaining_tasks(db_path: Path) -> set[str]:
    with sqlite3.connect(db_path, timeout=10) as db:
        return {row[0] for row in db.execute("SELECT id FROM tasks")}


def open_tasks(page: Page):
    page.get_by_role("button", name="任务中心", exact=False).first.click()
    dialog = page.get_by_role("dialog", name="任务中心")
    expect(dialog).to_be_visible()
    return dialog


def check(browser: Browser, origin: str, db_path: Path) -> None:
    errors: list[str] = []
    desktop = browser.new_context(viewport={"width": 1440, "height": 900}, accept_downloads=True)
    page = desktop.new_page()
    track(page, errors)
    page.goto(origin)
    expect(page.get_by_role("button", name="任务中心", exact=False).first).to_be_visible()

    # 1) 周期计划：任务类型含定期清理任务历史；保存、回显、持久化并具备立即执行与移除入口。
    dialog = open_tasks(page)
    schedules = dialog.locator("details.task-schedules")
    schedules.locator("summary").click()
    expect(schedules).to_contain_text("暂无定时任务计划")
    schedules.get_by_role("button", name="新增计划", exact=True).click()
    editor = schedules.locator(".schedule-editor")
    expect(editor).to_be_visible()
    kind_options = editor.get_by_label("任务类型").locator("option").all_inner_texts()
    assert "定期清理任务历史" in kind_options, kind_options
    editor.get_by_label("计划名称").fill("每日清理历史")
    editor.get_by_label("任务类型").select_option(value="cleanup")
    editor.get_by_label("运行周期").select_option(value="daily")
    editor.get_by_label("执行时间（北京时间）").fill("04:30")
    editor.get_by_label("启用此计划").check()
    expect(schedules).to_contain_text("定期清理任务历史")
    expect(schedules).to_contain_text("每天 04:30")
    schedules.get_by_role("button", name="保存任务计划…", exact=True).click()
    schedules.get_by_role("button", name="确认保存共享任务计划", exact=True).click()
    expect(schedules.get_by_role("status")).to_contain_text("共享任务计划已保存")
    status, plans = api(origin, "GET", "task-plans")
    assert status == 200, plans
    saved_plan = plans["data"]["items"][0]
    assert saved_plan["kind"] == "cleanup" and saved_plan["time"] == "04:30"
    assert saved_plan["next_run"].endswith("+08:00") and saved_plan["last_run"] is None

    # 2) 预置过期/近期/备份/恢复/在途任务，立即执行只清理 30 天前已结束普通任务与旧 cleanup 任务。
    now = datetime.now(UTC)
    old = (now - timedelta(days=40)).isoformat()
    recent = (now - timedelta(days=3)).isoformat()
    seeded = {
        "old_refresh": insert_task(db_path, kind="refresh", status="succeeded", ended_at=old),
        "old_thumb": insert_task(db_path, kind="thumbnails", status="failed", ended_at=old),
        "old_cleanup": insert_task(db_path, kind="cleanup", status="succeeded", ended_at=old),
        "recent_refresh": insert_task(db_path, kind="refresh", status="succeeded", ended_at=recent),
        "old_backup": insert_task(db_path, kind="backup", status="succeeded", ended_at=old),
        "old_restore": insert_task(db_path, kind="restore", status="succeeded", ended_at=old),
        "old_running": insert_task(
            db_path, kind="refresh", status="running", ended_at=None, created_at=old
        ),
    }
    with sqlite3.connect(db_path, timeout=10) as db:
        db.execute(
            "INSERT INTO backup_records(task_id,version,locked,name,note) VALUES(?,1,1,'保留备份','回归')",
            (seeded["old_backup"],),
        )
        db.commit()

    started = schedules.get_by_role("button", name="立即执行", exact=True).first
    started.click()
    center = page.get_by_role("dialog", name="任务中心")
    expect(center).to_be_visible()
    detail = center.get_by_label("任务详情")
    expect(detail).to_be_visible()
    expect(detail).to_contain_text("定期清理任务历史", timeout=12000)
    expect(detail).to_contain_text("过期任务历史已清理", timeout=15000)
    expect(detail).to_contain_text("过期任务历史清理")
    expect(detail).not_to_contain_text("等待中", timeout=15000)
    assert detail.get_by_role("button", name="沿用目标新建任务", exact=True).count() == 0
    # 等待真实执行结束并核对数据库边界。
    cleanup_id = detail.locator("code").first.inner_text().strip()
    assert len(cleanup_id) == 36, cleanup_id
    wait_for(
        lambda: api(origin, "GET", f"tasks/{cleanup_id}")[1]["data"]["status"] == "succeeded"
    )
    after_run = remaining_tasks(db_path)
    for key in ("old_refresh", "old_thumb", "old_cleanup"):
        assert seeded[key] not in after_run, key
    for key in ("recent_refresh", "old_backup", "old_restore", "old_running"):
        assert seeded[key] in after_run, key
    assert cleanup_id in after_run
    with sqlite3.connect(db_path, timeout=10) as db:
        assert db.execute("SELECT count(*) FROM backup_records").fetchone()[0] == 1

    # 导出任务结果 JSON 核验白名单，不含 payload 或目录路径。
    with page.expect_download() as json_download:
        detail.get_by_role("button", name="导出 JSON", exact=True).click()
    exported = json.loads(Path(json_download.value.path()).read_text(encoding="utf-8"))
    assert len(exported) == 1 and exported[0]["message"] == "过期任务历史已清理"
    assert "payload" not in exported[0] and str(db_path) not in json.dumps(exported, ensure_ascii=False)

    # 3) 周期计划“查看最近任务”回显状态；关闭重开任务中心，类型筛选仅命中 cleanup 任务。
    center.get_by_role("button", name="返回任务列表", exact=True).click()
    schedules = center.locator("details.task-schedules")
    if not schedules.get_attribute("open"):
        schedules.locator("summary").click()
    expect(schedules).to_contain_text("查看最近任务", timeout=15000)
    schedules.get_by_role("button", name="查看最近任务", exact=True).first.click()
    expect(center.get_by_label("任务详情")).to_contain_text("过期任务历史已清理")
    center.get_by_role("button", name="关闭", exact=True).click()
    expect(center).to_be_hidden()

    center = open_tasks(page)
    options = center.get_by_label("任务类型").locator("option").all_inner_texts()
    assert "定期清理任务历史" in options, options
    center.get_by_label("任务类型").select_option(value="cleanup")
    expect(center.locator("button.job")).to_have_count(1)
    expect(center.locator("button.job").first).to_contain_text("定期清理任务历史")
    expect(center.locator("button.job").first).to_contain_text("已完成")
    center.locator("button.job").first.click()
    expect(center.get_by_label("任务详情")).to_contain_text("过期任务历史已清理")
    expect(center.get_by_label("任务详情")).not_to_contain_text("沿用目标新建任务")
    center.get_by_role("button", name="返回任务列表", exact=True).click()
    center.get_by_label("任务类型").select_option(value="")
    expect(center.locator("button.job")).to_have_count(5)

    # 4) 手动历史清理确认文案涵盖“定期清理任务”，取消不提交，确认后清理早已结束的 cleanup 任务。
    cleanup = center.get_by_role("region", name="清理任务历史")
    old_cleanup_to_delete = insert_task(
        db_path,
        kind="cleanup",
        status="succeeded",
        ended_at="2026-12-01T00:00:00+00:00",
    )
    cleanup.get_by_label("清理该日之前已结束的普通任务").fill("2026-12-20")
    cleanup.get_by_role("button", name="清理历史…", exact=True).click()
    expect(cleanup).to_contain_text("刷新、封面、导入、完整性检查、缩略图重建和定期清理任务")
    expect(cleanup).to_contain_text("保留备份、恢复任务和操作审计")
    cleanup.get_by_role("button", name="取消", exact=True).click()
    expect(cleanup.get_by_role("button", name="清理历史…", exact=True)).to_be_visible()
    assert old_cleanup_to_delete in remaining_tasks(db_path)
    cleanup.get_by_role("button", name="清理历史…", exact=True).click()
    cleanup.get_by_role("button", name="确认清理历史", exact=True).click()
    expect(cleanup.get_by_role("status")).to_contain_text("已清理")
    assert old_cleanup_to_delete not in remaining_tasks(db_path)
    assert seeded["old_backup"] in remaining_tasks(db_path)
    assert seeded["old_restore"] in remaining_tasks(db_path)
    # 清理不删除已完成但未到截止日期的 cleanup 任务本身。
    assert cleanup_id in remaining_tasks(db_path)
    center.get_by_role("button", name="关闭", exact=True).click()
    expect(center).to_be_hidden()

    # 5) 任务完成通知：提交并跟踪新的清理计划立即执行，顶部出现“定期清理任务结束”提示。
    center = open_tasks(page)
    center.get_by_label("任务类型").select_option(value="")
    schedules = center.locator("details.task-schedules")
    if not schedules.get_attribute("open"):
        schedules.locator("summary").click()
    scheduled_run = schedules.get_by_role("button", name="立即执行", exact=True).first
    scheduled_run.click()
    center = page.get_by_role("dialog", name="任务中心")
    expect(center.get_by_label("任务详情")).to_contain_text("定期清理任务历史", timeout=12000)
    expect(center.get_by_label("任务详情")).to_contain_text("过期任务历史已清理", timeout=15000)
    center.get_by_role("button", name="关闭", exact=True).click()
    expect(center).to_be_hidden()
    notice = page.get_by_role("status").filter(has_text="任务结束")
    expect(notice.first).to_contain_text("定期清理任务结束：成功 1 项，失败 0 项", timeout=15000)
    page.get_by_role("button", name="知道了", exact=True).click()

    # 6) 390×844 移动端：周期计划编辑器、类型筛选、详情与清理确认区无横向溢出。
    mobile = browser.new_context(viewport={"width": 390, "height": 844})
    phone = mobile.new_page()
    track(phone, errors)
    phone.goto(origin)
    expect(phone.get_by_role("button", name="任务中心", exact=False).first).to_be_visible()
    phone_center = open_tasks(phone)
    phone_center.get_by_label("任务类型").select_option(value="cleanup")
    expect(phone_center.locator("button.job").first).to_be_visible()
    phone_center.locator("button.job").first.click()
    expect(phone_center.get_by_label("任务详情")).to_contain_text("过期任务历史已清理")
    assert phone.evaluate(
        "document.documentElement.scrollWidth - document.documentElement.clientWidth"
    ) <= 1
    overflow = phone_center.evaluate(
        "el => ({ scroll: el.scrollWidth, client: el.clientWidth })"
    )
    assert overflow["scroll"] <= overflow["client"] + 1, overflow
    phone_center.get_by_role("button", name="返回任务列表", exact=True).click()
    phone_schedules = phone_center.locator("details.task-schedules")
    if not phone_schedules.get_attribute("open"):
        phone_schedules.locator("summary").click()
    expect(phone_schedules).to_contain_text("定期清理任务历史")
    phone_schedules.get_by_role("button", name="编辑", exact=True).first.click()
    phone_editor = phone_schedules.locator(".schedule-editor")
    expect(phone_editor).to_be_visible()
    phone_kind_options = phone_editor.get_by_label("任务类型").locator("option").all_inner_texts()
    assert "定期清理任务历史" in phone_kind_options, phone_kind_options
    assert phone_editor.get_by_label("任务类型").input_value() == "cleanup"
    phone_editor.get_by_label("漏跑补偿窗口（分钟，0 为不补偿）").fill("10")
    assert phone.evaluate(
        "document.documentElement.scrollWidth - document.documentElement.clientWidth"
    ) <= 1
    phone_schedules.get_by_role("button", name="放弃未保存修改", exact=True).click()
    assert phone.evaluate(
        "document.documentElement.scrollWidth - document.documentElement.clientWidth"
    ) <= 1
    phone_center.get_by_role("button", name="关闭", exact=True).click()
    mobile.close()

    assert not errors, f"浏览器错误：{errors[:5]}"
    desktop.close()


def main() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        tmp_path = Path(tmp)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        db_path = tmp_path / "r30-scheduled-cleanup.db"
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
    print("R30 scheduled cleanup smoke passed")


if __name__ == "__main__":
    main()
