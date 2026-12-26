"""R18 网站排行浏览器验收：四周期热门、三类清单、行操作、局部重试与移动端。"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import sqlite3
import subprocess
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
RANKING_NAMES = {
    "today": "今日热站",
    "recent": "近七热站",
    "month": "近三十热站",
    "history": "长期热站",
    "oldest": "古老热站",
    "trash": "回收站热站",
}


def api(
    origin: str, method: str, path: str, payload: object | None = None
) -> tuple[int, dict]:
    """调用隔离后端并同时返回状态码与 JSON 响应，便于断言失败路径。"""
    body = None if payload is None else json.dumps(payload).encode()
    request = Request(
        origin + "/api/v1/" + path,
        data=body,
        method=method,
        headers={"Content-Type": "application/json", "Idempotency-Key": str(uuid4())},
    )
    try:
        with urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read())
    except HTTPError as error:
        return error.code, json.loads(error.read())


def create_site(
    origin: str, name: str, category: str, url: str | None = None
) -> str:
    """创建虚构站点并返回 UUIDv7 主键。"""
    status, created = api(
        origin,
        "POST",
        "websites",
        {
            "url": url or f"https://{uuid4().hex[:8]}.example.com",
            "name": name,
            "category_id": category,
            "owner": "排行维护人",
        },
    )
    assert status == 201, created
    identifier = created["data"]["id"]
    assert identifier[14] == "7", identifier
    return identifier


def seed(origin: str, db_path: Path) -> dict[str, str]:
    """预置跨周期访问、长期未访问、回收站与超过列表上限的未访问网站。"""
    status, catalog = api(origin, "GET", "catalog?page_size=200")
    assert status == 200, catalog
    category = next(group["id"] for group in catalog["data"]["categories"] if group["builtin"])
    ids: dict[str, str] = {}
    for key, name in RANKING_NAMES.items():
        ids[key] = create_site(origin, name, category)

    # 创建时间基线之后，再建 12 个在册未访问站，验证“最近新增/从未访问”的 10 项上限。
    # 其中“累计未访问A”稍后只保留累计访问次数，用于验证“从未访问”和长期未访问的边界。
    newest_ids = [create_site(origin, f"未访问站{index:02d}", category) for index in range(12)]
    ids["never_first"] = newest_ids[-1]
    ids["never_last"] = newest_ids[-11]
    ids["history_only"] = create_site(origin, "累计未访问A", category)
    ids["earliest"] = create_site(origin, "最早添加站", category)
    ids["victim"] = create_site(origin, "已删除最新站", category)

    status, trash = api(origin, "DELETE", f"websites/{ids['trash']}?version=1")
    assert status == 200, trash
    status, removed = api(origin, "DELETE", f"websites/{ids['victim']}?version=1")
    assert status == 200, removed

    now = datetime.now(UTC)
    current_hour = now.replace(minute=0, second=0, microsecond=0)
    old_hour = current_hour - timedelta(days=120)

    def uuid7_at(moment: datetime, suffix: int) -> str:
        timestamp = f"{int(moment.timestamp() * 1000):012x}"
        return f"{timestamp[:8]}-{timestamp[8:]}-7000-8000-{suffix:012x}"

    old_identifier = uuid7_at(now - timedelta(days=100), 900)
    old_trash_identifier = uuid7_at(now - timedelta(days=100), 901)
    now_iso = now.astimezone(UTC).isoformat()
    with sqlite3.connect(db_path, timeout=10) as db:
        # 直接按真实表结构预置 100 天前收录的从未访问站，覆盖收益、回收站排除和 UUIDv7 阈值。
        insert_sql = (
            "INSERT INTO websites("
            "id,url,url_key,name,description,owner,contact,category_id,version,deleted_at,"
            "position,pinned,updated_at,icon,cover,cover_image,cover_source,"
            "visit_count,last_visit,manual_name,manual_description,pinyin,initials"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
        )

        def insert_site(identifier: str, name: str, deleted_at: str | None) -> None:
            url = f"https://{identifier}.example.com/"
            db.execute(
                insert_sql,
                (
                    identifier,
                    url,
                    hashlib.sha256(url.encode("utf-8")).hexdigest(),
                    name,
                    "",
                    "排行维护人",
                    "",
                    category,
                    1,
                    deleted_at,
                    0,
                    0,
                    now_iso,
                    "",
                    "",
                    None,
                    None,
                    0,
                    "",
                    1,
                    1,
                    "",
                    "",
                ),
            )

        insert_site(old_identifier, "从未访问旧站", None)
        insert_site(old_trash_identifier, "回收站旧未访问站", now_iso)
        for key, hour, visits in (
            ("today", current_hour, 9),
            ("recent", current_hour - timedelta(days=2), 7),
            ("month", current_hour - timedelta(days=12), 6),
            ("history", old_hour, 8),
        ):
            db.execute(
                "INSERT INTO hourly_visits(site_id,hour,visits) VALUES(?,?,?)",
                (ids[key], hour.isoformat(), visits),
            )
            db.execute(
                "UPDATE websites SET visit_count=?,last_visit=? WHERE id=?",
                (visits, hour.isoformat(), ids[key]),
            )
        # 古老热站只保留 120 天前的最后访问；累计未访问A保留累计值但清空最后访问时间，
        # 用于核对长期未访问只认有效的最后访问时间、从未访问只认累计值。
        db.execute(
            "UPDATE websites SET visit_count=1,last_visit=? WHERE id=?",
            (old_hour.isoformat(), ids["oldest"]),
        )
        db.execute(
            "UPDATE websites SET visit_count=4,last_visit='' WHERE id=?",
            (ids["history_only"],),
        )
        # 回收站站即使保留高访问量也不得进入任何热门周期。
        db.execute(
            "INSERT INTO hourly_visits(site_id,hour,visits) VALUES(?,?,?)",
            (ids["trash"], current_hour.isoformat(), 99),
        )
        db.execute(
            "UPDATE websites SET visit_count=99,last_visit=? WHERE id=?",
            (current_hour.isoformat(), ids["trash"]),
        )
        db.commit()
    ids["never_old"] = old_identifier
    ids["never_old_trash"] = old_trash_identifier
    return ids


def configure_shared_settings(origin: str) -> dict:
    """调小热门上限与未访问阈值，验证页面读取共享设置而非写死数值。"""
    status, response = api(origin, "GET", "settings")
    assert status == 200, response
    current = response["data"]
    updated = {
        **current["settings"],
        "popular_limit": 3,
        "inactive_days": 90,
    }
    status, changed = api(
        origin,
        "PUT",
        "settings",
        {"version": current["version"], "settings": updated},
    )
    assert status == 200, changed
    return updated


def list_names(ranking, index: int) -> list[str]:
    """按 DOM 顺序返回指定 ol 内的网站名称。"""
    return ranking.locator("ol").nth(index).locator("li .rank-main a").all_inner_texts()


def wait_until(predicate, timeout: float = 10.0, message: str = ""):
    """轮询真实后端状态，避免依赖固定等待时间。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.1)
    raise AssertionError(message or "条件在超时前未满足")


def install_page_guards(page, origin: str) -> tuple[list[str], list[str]]:
    """记录页面错误与站外请求，允许 503 场景由调用方显式核对。"""
    errors: list[str] = []
    external: list[str] = []

    def on_pageerror(error) -> None:
        errors.append(f"pageerror: {error}")

    def on_console(event) -> None:
        text = event.text
        if event.type == "error" and "503" not in text and "Failed to load resource" not in text:
            errors.append(text)

    page.on("pageerror", on_pageerror)
    page.on("console", on_console)
    page.on(
        "request",
        lambda request: external.append(request.url)
        if not request.url.startswith(origin)
        and not request.url.startswith(("data:", "blob:"))
        else None,
    )
    return errors, external


def open_statistics(page, origin: str):
    """进入统计中心并返回“网站排行”区域定位器。"""
    page.goto(origin)
    expect(page.locator("article").first).to_be_visible(timeout=15000)
    page.get_by_role("button", name="统计中心", exact=True).click()
    center = page.get_by_role("region", name="统计中心")
    expect(center).to_be_visible(timeout=15000)
    ranking = center.get_by_role("region", name="网站排行")
    expect(ranking).to_be_visible(timeout=15000)
    return center, ranking


def desktop(browser, origin: str, ids: dict[str, str]) -> None:
    """桌面端核对四周期、四张清单、排序上限、六类操作与局部故障恢复。"""
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    errors, external = install_page_guards(page, origin)
    page.set_default_timeout(15000)
    center, ranking = open_statistics(page, origin)

    assert ranking.get_by_role("heading", name="网站排行", exact=True).is_visible()
    for heading in ("热门排行", "最近新增", "长期未访问", "从未访问"):
        expect(ranking.get_by_role("heading", name=heading, exact=True)).to_be_visible()

    period = ranking.get_by_label("排行周期")
    assert period.locator("option").all_inner_texts() == ["今日", "近 7 天", "近 30 天", "全部历史"]
    expect(period).to_have_value("7d")
    expect(ranking).to_contain_text("最多显示 3 名")
    popular = ranking.locator("ol").first
    expect(popular).to_contain_text(RANKING_NAMES["today"])
    expect(popular).to_contain_text(RANKING_NAMES["recent"])
    expect(popular.locator("li")).to_have_count(2)
    assert list_names(ranking, 0) == [RANKING_NAMES["today"], RANKING_NAMES["recent"]]
    first = popular.locator("li").first
    expect(first.locator(".rank-number")).to_have_text("1")
    expect(first).to_contain_text("9 次")
    expect(first).to_contain_text("最后访问")
    for absent in ("近三十热站", "长期热站", "回收站热站", "累计未访问A"):
        assert absent not in popular.inner_text()

    period.select_option("today")
    expect(popular.locator("li")).to_have_count(1)
    assert list_names(ranking, 0) == [RANKING_NAMES["today"]]
    period.select_option("30d")
    expect(ranking.locator("ol").first).to_contain_text(RANKING_NAMES["month"])
    expect(popular.locator("li")).to_have_count(3)
    assert list_names(ranking, 0) == [
        RANKING_NAMES["today"],
        RANKING_NAMES["recent"],
        RANKING_NAMES["month"],
    ]
    period.select_option("all")
    expect(popular).to_contain_text(RANKING_NAMES["history"])
    assert list_names(ranking, 0) == [
        RANKING_NAMES["today"],
        RANKING_NAMES["history"],
        RANKING_NAMES["recent"],
    ]
    period.select_option("7d")
    expect(popular).to_contain_text("近七热站")
    assert "长期热站" not in popular.inner_text()

    # 最近新增：在册网站中截取最新 10 个，最近创建且已删除的站和回收站站都不参与。
    recent = ranking.locator("ol").nth(1)
    expect(recent.locator("li")).to_have_count(10)
    recent_names = list_names(ranking, 1)
    assert recent_names[:3] == ["最早添加站", "累计未访问A", "未访问站11"], recent_names
    assert "未访问站04" in recent_names and "未访问站03" not in recent_names
    expect(recent.locator("li").first).to_contain_text("添加于")
    expect(recent.locator("li").first).to_contain_text("北京时间")
    assert RANKING_NAMES["trash"] not in recent.inner_text()
    assert "已删除最新站" not in recent.inner_text()

    # 长期未访问：已访问站按最后访问判定，从未访问站按 UUIDv7 收录时间判定。
    inactive = ranking.locator("ol").nth(2)
    expect(ranking).to_contain_text("距最后一次团队访问已满 90 天的在册网站，从未访问时从收录起算")
    expect(ranking).to_contain_text("共 3 个")
    expect(inactive.locator("li")).to_have_count(3)
    inactive_names = list_names(ranking, 2)
    assert set(inactive_names) == {
        "从未访问旧站",
        RANKING_NAMES["oldest"],
        RANKING_NAMES["history"],
    }, inactive_names
    assert "回收站旧未访问站" not in inactive_names
    assert "累计未访问A" not in inactive_names
    expect(ranking).to_contain_text("最后一次团队访问距今已满 90 天")
    visited_old_row = inactive.locator("li", has_text=RANKING_NAMES["oldest"])
    expect(visited_old_row).to_contain_text("最后一次团队访问距今已满 90 天")
    never_old_row = inactive.locator("li", has_text="从未访问旧站")
    expect(never_old_row).to_contain_text("尚无团队访问记录，收录已满 90 天")

    # 从未访问保留全部零访问在册站（含已进入长期未访问的 100 天前旧站），共 14 个，最新添加排最前。
    never = ranking.locator("ol").nth(3)
    expect(ranking).to_contain_text("尚无团队访问记录的在册网站，共 14 个，最多显示 10 个")
    expect(never.locator("li")).to_have_count(10)
    assert list_names(ranking, 3) == [
        "最早添加站",
        "未访问站11",
        "未访问站10",
        "未访问站09",
        "未访问站08",
        "未访问站07",
        "未访问站06",
        "未访问站05",
        "未访问站04",
        "未访问站03",
    ]
    expect(never.locator("li").first).to_contain_text("尚无团队访问记录")
    assert "从未访问旧站" not in list_names(ranking, 3)

    # 收藏：仅在个人浏览器存储中生效，切换“我的收藏”后保持，取消后恢复。
    favorite_button = first.get_by_role("button", name="收藏", exact=True)
    expect(favorite_button).to_have_attribute("aria-pressed", "false")
    favorite_button.click()
    cancel_button = first.get_by_role("button", name="取消收藏", exact=True)
    expect(cancel_button).to_have_attribute("aria-pressed", "true")
    favorites = page.evaluate("JSON.parse(localStorage.getItem('anydoor.favorites.v1') || '[]')")
    assert favorites == [ids["today"]], favorites
    page.get_by_role("button", name="我的收藏", exact=True).click()
    expect(page.locator("article")).to_have_count(1)
    expect(page.locator("article").first).to_contain_text(RANKING_NAMES["today"])
    page.get_by_role("button", name="统计中心", exact=True).click()
    center = page.get_by_role("region", name="统计中心")
    ranking = center.get_by_role("region", name="网站排行")
    first = ranking.locator("ol").first.locator("li").first
    expect(first.get_by_role("button", name="取消收藏", exact=True)).to_be_visible()
    first.get_by_role("button", name="取消收藏", exact=True).click()
    expect(first.get_by_role("button", name="收藏", exact=True)).to_be_visible()
    assert page.evaluate("JSON.parse(localStorage.getItem('anydoor.favorites.v1') || '[]')") == []

    # 查看单站统计：清除分类限制并选中该站，排行在当前单站筛选下仍保持可见。
    center.get_by_label("统计分类").select_option(index=1)
    first.get_by_role("button", name="查看单站统计", exact=True).click()
    expect(center.get_by_label("单站统计")).to_have_value(ids["today"])
    expect(center.get_by_label("统计分类")).to_have_value("")
    expect(center.get_by_role("region", name="网站排行")).to_be_visible()
    center.get_by_label("单站统计").select_option(value="")

    # 编辑：带出该站信息，关闭不保存，目录名称保持原值。
    first.get_by_role("button", name="编辑", exact=True).click()
    edit_dialog = page.get_by_role("dialog", name="编辑网站")
    expect(edit_dialog).to_be_visible()
    expect(edit_dialog.get_by_label("网站名称")).to_have_value(RANKING_NAMES["today"])
    expect(edit_dialog.get_by_label("网址")).to_have_value(
        next(item["url"] for item in api(origin, "GET", "catalog?page_size=200")[1]["data"]["items"]
             if item["id"] == ids["today"])
    )
    edit_dialog.get_by_label("网站名称").fill("不应保存的草稿")
    edit_dialog.get_by_role("button", name="关闭", exact=True).click()
    expect(edit_dialog).to_be_hidden()
    saved = next(item for item in api(origin, "GET", "catalog?page_size=200")[1]["data"]["items"]
                 if item["id"] == ids["today"])
    assert saved["name"] == RANKING_NAMES["today"] and saved["visit_count"] == 9

    # 查看详情：切回网站目录并打开该站详情，可进入访问统计页签。
    page.get_by_role("button", name="统计中心", exact=True).click()
    ranking = page.get_by_role("region", name="统计中心").get_by_role("region", name="网站排行")
    first = ranking.locator("ol").first.locator("li").first
    first.get_by_role("button", name="查看详情", exact=True).click()
    detail = page.get_by_role("dialog", name="查看详情")
    expect(detail).to_be_visible()
    expect(page.get_by_role("region", name="统计中心")).to_have_count(0)
    expect(detail.get_by_role("heading", name=RANKING_NAMES["today"], exact=True)).to_be_visible()
    detail.get_by_role("button", name="访问统计", exact=True).click()
    expect(detail.get_by_role("region", name="单站访问统计")).to_be_visible()
    detail.get_by_role("button", name="关闭", exact=True).click()
    expect(detail).to_be_hidden()

    # 直接打开：href/target/rel 正确；拦截默认导航后仍记录个人访问与团队计数。
    page.get_by_role("button", name="统计中心", exact=True).click()
    center = page.get_by_role("region", name="统计中心")
    ranking = center.get_by_role("region", name="网站排行")
    first = ranking.locator("ol").first.locator("li").first
    link = first.get_by_role("link", name=RANKING_NAMES["today"], exact=True)
    expected_url = next(item["url"] for item in api(origin, "GET", "catalog?page_size=200")[1]["data"]["items"]
                        if item["id"] == ids["today"])
    assert link.get_attribute("href") == expected_url
    assert link.get_attribute("target") == "_blank"
    assert "noopener" in (link.get_attribute("rel") or "")
    assert "noreferrer" in (link.get_attribute("rel") or "")
    page.evaluate(
        """() => {
            let settings = {}
            try { settings = JSON.parse(localStorage.getItem('anydoor.preferences.v1') || '{}') } catch {}
            localStorage.setItem('anydoor.preferences.v1', JSON.stringify({ ...settings, target: '_self' }))
        }"""
    )
    page.reload()
    expect(page.locator("article").first).to_be_visible()
    page.evaluate(
        """() => document.addEventListener('click', event => {
            if (event.target instanceof HTMLAnchorElement && event.target.target === '_self') event.preventDefault()
        }, true)"""
    )
    page.get_by_role("button", name="统计中心", exact=True).click()
    ranking = page.get_by_role("region", name="统计中心").get_by_role("region", name="网站排行")
    first = ranking.locator("ol").first.locator("li").first
    link = first.get_by_role("link", name=RANKING_NAMES["today"], exact=True)
    expect(link).to_have_attribute("target", "_self")
    link.click()
    page.wait_for_function(
        "(id) => (localStorage.getItem('anydoor.recent.v1') || '').includes(id)",
        arg=ids["today"],
    )
    wait_until(
        lambda: next(item["visit_count"] for item in api(origin, "GET", "catalog?page_size=200")[1]["data"]["items"]
                     if item["id"] == ids["today"]) > 9,
        message="直接打开后团队访问次数未更新",
    )
    recent_local = page.evaluate("JSON.parse(localStorage.getItem('anydoor.recent.v1') || '{}')")
    assert ids["today"] in recent_local, recent_local
    assert len(context.pages) == 1
    assert page.url.startswith(origin)

    # 热度部分失败：仅热门区显示重试，其余三张清单与趋势区不受影响。
    period = ranking.get_by_label("排行周期")
    failed_popular = {"used": False}

    def fail_popular(route) -> None:
        if "period=30d" in route.request.url and not failed_popular["used"]:
            failed_popular["used"] = True
            route.fulfill(status=503)
        else:
            route.continue_()

    page.route("**/websites/popular**", fail_popular)
    period.select_option("30d")
    expect(ranking.get_by_role("alert")).to_contain_text("重试热门排行")
    expect(ranking.locator("ol")).to_have_count(3)
    expect(ranking).to_contain_text("未访问站11")
    expect(ranking).to_contain_text("长期热站")
    page.unroute("**/websites/popular**", fail_popular)
    ranking.get_by_role("button", name="重试热门排行", exact=True).click()
    expect(ranking.get_by_role("alert")).to_have_count(0)
    expect(ranking.locator("ol")).to_have_count(4)
    expect(ranking.locator("ol").first).to_contain_text("近三十热站")

    # 迟到响应：7d 请求被挂起时切到 30d，旧响应返回后不得覆盖当前 30d 榜单。
    page.reload()
    expect(page.locator("article").first).to_be_visible()
    held: list = []
    cancelled: list[str] = []

    def hold_popular(route) -> None:
        if "period=7d" in route.request.url:
            held.append(route)
        else:
            route.continue_()

    page.route("**/websites/popular**", hold_popular)
    page.get_by_role("button", name="统计中心", exact=True).click()
    ranking = page.get_by_role("region", name="统计中心").get_by_role("region", name="网站排行")
    expect(ranking.get_by_role("status").filter(has_text="正在加载热门排行")).to_be_visible()
    page.wait_for_timeout(200)
    assert len(held) >= 1, held
    ranking.get_by_label("排行周期").select_option("30d")
    expect(ranking.locator("ol").first).to_contain_text("近三十热站")
    for route in held:
        try:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"data": {"period": "7d", "items": []}, "code": "SUCCESS"}),
            )
        except PlaywrightError as error:
            # 请求已被 AbortController 取消时路由可能不可再完成，这正是预期清理路径。
            cancelled.append(str(error))
    page.wait_for_timeout(350)
    expect(ranking.locator("ol").first).to_contain_text("近三十热站")
    expect(ranking.locator("ol").first).not_to_contain_text("长期热站")
    expect(ranking.locator("ol").first).to_contain_text("近七热站")
    page.unroute("**/websites/popular**", hold_popular)

    # 长期未访问局部失败：热门与其余清单仍正常，重试后恢复。
    page.reload()
    expect(page.locator("article").first).to_be_visible()
    failed_inactive = {"remaining": 2}

    def fail_inactive(route) -> None:
        if failed_inactive["remaining"] > 0:
            failed_inactive["remaining"] -= 1
            route.fulfill(status=503)
        else:
            route.continue_()

    page.route("**/statistics/inactive**", fail_inactive)
    page.get_by_role("button", name="统计中心", exact=True).click()
    center = page.get_by_role("region", name="统计中心")
    ranking = center.get_by_role("region", name="网站排行")
    expect(ranking.get_by_role("alert")).to_contain_text("重试长期未访问")
    expect(ranking.locator("ol")).to_have_count(3)
    expect(ranking.locator("ol").first).to_contain_text("近七热站")
    expect(ranking).to_contain_text("未访问站11")
    page.unroute("**/statistics/inactive**", fail_inactive)
    ranking.get_by_role("button", name="重试长期未访问", exact=True).click()
    expect(ranking.get_by_role("alert")).to_have_count(0)
    expect(ranking.locator("ol")).to_have_count(4)
    expect(ranking).to_contain_text("从未访问时从收录起算")
    expect(ranking.locator("ol").nth(2)).to_contain_text("长期热站")

    assert not errors, errors
    assert not external, external
    context.close()


def mobile(browser, origin: str) -> None:
    """390×844 视口无页面横向溢出，四张清单及行操作保持可见可操作。"""
    context = browser.new_context(viewport={"width": 390, "height": 844})
    page = context.new_page()
    errors, external = install_page_guards(page, origin)
    page.set_default_timeout(15000)
    _center, ranking = open_statistics(page, origin)
    expect(ranking.locator("ol").nth(0).locator("li").first).to_be_visible()
    expect(ranking.locator("ol").nth(3).locator("li").first).to_be_visible()
    row = ranking.locator("ol").nth(3).locator("li").first
    row.scroll_into_view_if_needed()
    for name in ("查看详情", "收藏", "编辑", "查看单站统计"):
        expect(row.get_by_role("button", name=name, exact=True)).to_be_visible()
    link = row.locator(".rank-main a")
    assert link.bounding_box()["width"] <= 390
    overflow = page.evaluate(
        "document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    assert overflow <= 1, overflow
    # 触控尺寸下收藏仍可操作并同步到个人信息。
    row.get_by_role("button", name="收藏", exact=True).click()
    expect(row.get_by_role("button", name="取消收藏", exact=True)).to_be_visible()
    assert page.evaluate("JSON.parse(localStorage.getItem('anydoor.favorites.v1') || '[]').length") == 1
    assert not errors, errors
    assert not external, external
    context.close()


def main() -> None:
    """启动隔离后端并执行桌面与移动端浏览器验证。"""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw, socket.socket() as sock:
        tmp = Path(raw)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        db_path = tmp / "ranking.db"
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
            cwd=BACKEND,
            env=env,
            check=True,
        )
        log = (tmp / "server.log").open("w", encoding="utf-8")
        process = subprocess.Popen(
            [
                str(BACKEND / ".venv" / "Scripts" / "python.exe"),
                "-m",
                "uvicorn",
                "app.main:app",
                "--port",
                str(port),
                "--no-access-log",
            ],
            cwd=BACKEND,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        origin = f"http://127.0.0.1:{port}"
        try:
            for _ in range(200):
                if process.poll() is not None:
                    raise RuntimeError("隔离服务提前退出")
                try:
                    with urlopen(origin + "/api/v1/catalog", timeout=1) as response:
                        if response.status == 200:
                            break
                except OSError:
                    time.sleep(0.1)
            else:
                raise TimeoutError("隔离服务启动超时")
            ids = seed(origin, db_path)
            configure_shared_settings(origin)
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="msedge")
                desktop(browser, origin, ids)
                mobile(browser, origin)
                browser.close()
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
            log.close()
        print("R18 网站排行 smoke passed")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"R18 SITE RANKING SMOKE FAILED: {type(error).__name__}: {error}")
        raise
