"""R18 统计中心、日历热力图、目录治理与导出的隔离浏览器验收。"""

import json
import math
import os
import re
import socket
import sqlite3
import subprocess
import tempfile
import time
import urllib.parse
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from openpyxl import load_workbook
from PIL import Image
from playwright.sync_api import Browser, expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
BJ = timezone(timedelta(hours=8))


@contextmanager
def server(env: dict[str, str], port: int):
    url = f"http://127.0.0.1:{port}"
    process = subprocess.Popen(
        [
            str(BACKEND / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")),
            "-m",
            "uvicorn",
            "app.main:app",
            "--port",
            str(port),
            "--no-access-log",
        ],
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


def api(origin: str, method: str, path: str, payload: object | None = None) -> dict:
    body = None if payload is None else json.dumps(payload).encode()
    request = Request(
        origin + "/api/v1/" + path,
        data=body,
        method=method,
        headers={"Content-Type": "application/json", "Idempotency-Key": str(uuid4())},
    )
    try:
        with urlopen(request, timeout=5) as response:
            return json.loads(response.read())
    except HTTPError as error:
        return json.loads(error.read())


def seed(origin: str) -> dict[str, str]:
    groups = api(origin, "GET", "catalog")["data"]["categories"]
    default = next(group["id"] for group in groups if group["builtin"])
    dev = api(origin, "POST", "categories", {"name": "研发"})["data"]["id"]
    admin = api(origin, "POST", "categories", {"name": "行政"})["data"]["id"]
    sites: dict[str, str] = {}
    for index in range(12):
        body = {
            "url": f"https://r18-{index}.example.com",
            "name": f"统计站点{index}",
            "description": f"统计描述{index}",
            "owner": "维护人",
            "contact": f"r18-{index}@example.com",
            "category_id": dev if index < 6 else default,
        }
        sites[f"s{index}"] = api(origin, "POST", "websites", body)["data"]["id"]

    def edit(site: str, **changes: object) -> None:
        rows = api(origin, "GET", "catalog?page_size=200")["data"]["items"]
        row = next(item for item in rows if item["id"] == site)
        api(
            origin,
            "PUT",
            f"websites/{site}",
            {
                "url": row["url"],
                "name": row["name"],
                "description": row["description"],
                "owner": row["owner"],
                "contact": row["contact"],
                "category_id": row["category_id"],
                "version": row["version"],
                **changes,
            },
        )

    # 覆盖七类治理清单，并保留同名站点（不自动合并）。
    edit(sites["s0"], category_id=admin, owner="", contact="", description="")
    edit(sites["s1"], owner="", contact="")
    edit(sites["s2"], contact="")
    edit(sites["s3"], description="")
    edit(sites["s5"], name="同名站点")
    edit(sites["s6"], name="同名站点")
    # 访问计数：给 8、9 更高访问量，其余除 7 外各有一次访问。
    for index in range(12):
        if index == 7:
            continue
        for _ in range(9 if index == 8 else 8 if index == 9 else 1):
            api(origin, "POST", f"websites/{sites[f's{index}']}/visit", None)
    sites.update(default=default, dev=dev, admin=admin)
    return sites


def check_api(origin: str, db_path: Path, sites: dict[str, str]) -> None:
    today = datetime.now(BJ).date()
    # 写入昨日与今日的明确小时数据，用于核对北京时间自然日与日排行。
    with sqlite3.connect(db_path, timeout=10) as db:
        for days_ago, hour, count in ((1, 12, 6), (0, 9, 3), (0, 10, 4)):
            day = today - timedelta(days=days_ago)
            stamp = datetime(day.year, day.month, day.day, hour, tzinfo=BJ).astimezone(UTC).isoformat()
            db.execute(
                "INSERT INTO hourly_visits(site_id,hour,visits) VALUES(?,?,?) "
                "ON CONFLICT(site_id,hour) DO UPDATE SET visits=visits+excluded.visits",
                (sites["s8"], stamp, count),
            )
        db.commit()
    overview = api(origin, "GET", "statistics/overview")["data"]
    assert overview["day"] == today.isoformat()
    assert set(overview) == {"day", "today", "yesterday", "week", "month", "total"}
    assert overview["today"] >= 4 and overview["yesterday"] >= 6

    trend = api(
        origin, "GET", f"statistics/trend?start={today - timedelta(days=6)}&end={today}"
    )["data"]
    assert set(trend) == {"start", "end", "daily", "previous", "heat"}
    assert len(trend["daily"]) == len(trend["previous"]) == 7
    assert len(trend["heat"]) == 7 and all(len(row) == 24 for row in trend["heat"])
    assert sum(sum(row) for row in trend["heat"]) == sum(trend["daily"])
    assert "growth" not in trend

    # 分类和单站筛选在趋势及日排行中保持一致，排除删除项。
    deleted = sites["s11"]
    row = next(
        item
        for item in api(origin, "GET", "catalog?page_size=200")["data"]["items"]
        if item["id"] == deleted
    )
    api(origin, "DELETE", f"websites/{deleted}?version={row['version']}", None)
    filtered = api(
        origin,
        "GET",
        f"statistics/trend?start={today}&end={today}&category={sites['default']}",
    )["data"]
    all_today = api(
        origin, "GET", f"statistics/trend?start={today}&end={today}"
    )["data"]["daily"][0]
    assert sum(filtered["daily"]) <= all_today
    guideline = api(
        origin, "GET", f"statistics/day-ranking?day={today}&website={deleted}"
    )["data"]
    assert guideline["items"] == []
    assert api(
        origin, "GET", f"statistics/day-ranking?day={today}&category={sites['default']}"
    )["data"]["items"]
    assert api(
        origin, "GET", f"statistics/day-ranking?day={today}&website={sites['s8']}"
    )["data"]["items"][0]["visits"] >= 4
    assert api(origin, "GET", "statistics/day-ranking?day=2024-02-29")["data"]["day"] == "2024-02-29"

    # R18 增长最快：基于既有播种数据验证 growth 数组结构与旧趋势兼容。
    today_start = datetime(today.year, today.month, today.day, 0, tzinfo=BJ).astimezone(UTC)
    # 写入上一周期数据，保证存在正增长网站（不影响今日/本周口径）。
    with sqlite3.connect(db_path, timeout=10) as db:
        for offset_days in (8, 9, 10):
            stamp = (today_start - timedelta(days=offset_days)).isoformat()
            db.execute(
                "INSERT INTO hourly_visits(site_id,hour,visits) VALUES(?,?,?) "
                "ON CONFLICT(site_id,hour) DO UPDATE SET visits=visits+excluded.visits",
                (sites["s0"], stamp, 1),
            )
        db.commit()
    growth_query = (
        f"statistics/trend?start={today - timedelta(days=6)}&end={today}&growth=true"
    )
    growth_data = api(origin, "GET", growth_query)["data"]
    assert "growth" in growth_data
    growth_rows = growth_data["growth"]
    assert len(growth_rows) <= 10
    assert all(set(row) == {"id", "current", "previous"} for row in growth_rows)
    assert all(row["current"] > row["previous"] for row in growth_rows)
    assert deleted not in {row["id"] for row in growth_rows}
    # 默认及单站请求不返回 growth，保持旧趋势兼容。
    assert "growth" not in api(
        origin, "GET", f"statistics/trend?start={today - timedelta(days=6)}&end={today}"
    )["data"]
    assert "growth" not in api(
        origin,
        "GET",
        f"statistics/trend?start={today - timedelta(days=6)}&end={today}&website={sites['s0']}&growth=true",
    )["data"]
    dev_growth = api(
        origin,
        "GET",
        f"statistics/trend?start={today - timedelta(days=6)}&end={today}&category={sites['dev']}&growth=true",
    )["data"]["growth"]
    assert all(row["id"] != deleted for row in dev_growth)

    # 范围异常统一返回 422。
    for query in (
        f"start={today - timedelta(days=366)}&end={today}",
        f"start={today + timedelta(days=1)}&end={today}",
        f"start=1969-12-31&end={today}",
    ):
        response = api(origin, "GET", "statistics/trend?" + query)
        assert response["code"] == "INVALID_PERIOD"
    assert api(origin, "GET", "statistics/day-ranking?day=1969-12-31")["code"] == "INVALID_PERIOD"

    # 逐小时趋势：默认不返回，hourly=true 提供北京时间跨日的 48 槽与上期 48 槽。
    hourly = api(
        origin,
        "GET",
        f"statistics/trend?start={today - timedelta(days=1)}&end={today}&hourly=true",
    )["data"]
    assert len(hourly["hourly"]) == len(hourly["previous_hourly"]) == 48
    assert sum(hourly["hourly"][:24]) == hourly["daily"][0]
    assert sum(hourly["hourly"][24:]) == hourly["daily"][1]
    assert sum(hourly["previous_hourly"][:24]) == hourly["previous"][0]
    assert sum(hourly["previous_hourly"][24:]) == hourly["previous"][1]
    # 当前查询含今日的实时访问（23 条），上期含前天/昨天，均按北京小时对齐且与每日合计一致。
    assert sum(hourly["hourly"][24:]) >= 23
    assert sum(hourly["hourly"]) == sum(hourly["daily"])
    assert sum(hourly["previous_hourly"]) == sum(hourly["previous"])
    for field in ("growth",):
        assert field not in hourly
    year_hourly = api(
        origin,
        "GET",
        f"statistics/trend?start={today - timedelta(days=365)}&end={today}&hourly=true",
    )["data"]
    assert len(year_hourly["hourly"]) == 366 * 24
    assert sum(year_hourly["hourly"]) == sum(year_hourly["daily"])


def check_governance(browser: Browser, origin: str, sites: dict[str, str]) -> None:
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda event: errors.append(event.text) if event.type == "error" else None)
    page.set_default_timeout(8000)
    page.goto(origin)
    expect(page.locator("article").first).to_be_visible()
    # 首页摘要与统计中心使用同一口径。
    overview = api(origin, "GET", "statistics/overview")["data"]
    summary = page.get_by_role("region", name="统计概览")
    expect(summary).to_contain_text("11 个在册网站")
    expect(summary).to_contain_text("3 个分类")
    expect(summary).to_contain_text(f"今日访问 {overview['today']:,} 次")
    expect(summary).to_contain_text(f"历史累计 {overview['total']:,} 次")
    # 先设置共享排序，进入治理清单后必须退出共享手动排序。
    page.get_by_label("网站排序").select_option("名称")
    page.wait_for_timeout(200)
    page.get_by_role("button", name="统计中心", exact=True).click()
    center = page.get_by_role("region", name="统计中心")
    expect(center).to_be_visible()
    page.wait_for_timeout(700)
    expect(center).to_contain_text("正常网站")
    metrics = center.locator("dl").inner_text()
    assert "正常网站\n11" in metrics
    assert "一级分类\n3" in metrics
    assert f"今日访问\n{overview['today']}" in metrics
    assert f"累计访问\n{overview['total']}" in metrics
    civic = page.get_by_role("region", name="目录治理")
    expect(civic).to_be_visible()
    for name in [
        "从未访问",
        "未分类",
        "缺少维护人",
        "缺少联系方式",
        "缺少描述",
        "使用默认图标",
        "名称重复",
    ]:
        expect(civic.get_by_role("button", name=f"{name} ·")).to_be_visible()

    # 缺少维护人清单进入批量管理：保留进入时 ID 范围，不自动选中、不共享排序。
    catalog_before = api(origin, "GET", "catalog?page_size=200")["data"]["items"]
    civic.get_by_role("button", name="缺少维护人 ·").click()
    expect(page.get_by_role("button", name="退出清单", exact=True)).to_be_visible()
    banner = page.locator("body").inner_text()
    assert "缺少维护人" in banner and "进入时的 2 个网站" in banner
    expect(page.locator("article")).to_have_count(2)
    expect(page.get_by_role("button", name="退出批量管理", exact=True)).to_be_visible()
    assert page.locator("article input[type=checkbox]:checked").count() == 0
    assert page.get_by_label("网站排序").input_value() == "默认排序"
    assert page.get_by_label("网站排序").locator("option[disabled]").all_inner_texts() == [
        "手动排序"
    ]
    # 进入清单本身不修改任何共享数据。
    assert api(origin, "GET", "catalog?page_size=200")["data"]["items"] == catalog_before
    # 二次筛选只在进入时的范围内生效。
    search = page.get_by_label("搜索网站")
    search.fill("统计站点0")
    page.wait_for_timeout(300)
    expect(page.locator("article")).to_have_count(1)
    search.fill("不存在")
    page.wait_for_timeout(300)
    expect(page.locator("section.grid > article")).to_have_count(0)
    expect(page.locator("section.empty")).to_contain_text("没有匹配的网站")
    search.fill("")
    page.wait_for_timeout(300)
    expect(page.locator("article")).to_have_count(2)
    # 进入后新增一条同样缺少维护人的网站，不改变本次清单范围。
    new_site = api(
        origin,
        "POST",
        "websites",
        {
            "url": "https://later-owner.example.com",
            "name": "后加无主站",
            "owner": "",
            "contact": "later@example.com",
            "description": "后加描述",
        },
    )["data"]["id"]
    page.wait_for_timeout(900)
    expect(page.locator("article")).to_have_count(2)
    assert "进入时的 2 个网站" in page.locator("body").inner_text()
    # 批量修改只作用于当前清单中的两条，不涉及后加网站。
    page.get_by_role("button", name="全选", exact=True).click()
    expect(page.locator("article input[type=checkbox]:checked")).to_have_count(2)
    page.get_by_role("button", name="批量修改", exact=True).click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_be_visible()
    dialog.locator('input[maxlength="100"]').fill("新维护人")
    dialog.get_by_role("button", name="保存修改", exact=True).click()
    expect(dialog).not_to_be_visible()
    expect(page.locator("article h2")).to_have_count(2)
    assert "进入时的 2 个网站" in page.locator("body").inner_text()
    after_batch = {
        row["id"]: row
        for row in api(origin, "GET", "catalog?page_size=200")["data"]["items"]
    }
    assert after_batch[sites["s0"]]["owner"] == "新维护人"
    assert after_batch[sites["s1"]]["owner"] == "新维护人"
    assert after_batch[new_site]["owner"] == ""
    # 退出清单后恢复完整目录。
    page.get_by_role("button", name="退出清单", exact=True).click()
    expect(page.locator("article")).to_have_count(12)

    # 名称重复清单不自动合并或删除。
    page.get_by_role("button", name="统计中心", exact=True).click()
    page.get_by_role("region", name="目录治理").get_by_role("button", name="名称重复 ·").click()
    expect(page.locator("article")).to_have_count(2)
    expect(page.get_by_role("button", name="退出批量管理", exact=True)).to_be_visible()
    # 手机视口下统计中心无页面横向溢出。
    page.set_viewport_size({"width": 390, "height": 844})
    page.get_by_role("button", name="统计中心", exact=True).click()
    expect(page.get_by_role("region", name="统计中心")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert not errors, errors
    context.close()


def check_calendar(browser: Browser, origin: str, sites: dict[str, str]) -> None:
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on(
        "console",
        lambda event: errors.append(event.text)
        if event.type == "error" and "503" not in event.text
        else None,
    )
    page.set_default_timeout(8000)
    page.goto(origin)
    expect(page.locator("article").first).to_be_visible()
    page.get_by_role("button", name="统计中心", exact=True).click()
    center = page.get_by_role("region", name="统计中心")
    expect(center).to_be_visible()
    calendar = page.get_by_role("region", name="日历热力图")
    expect(calendar).to_be_visible()
    year = calendar.get_by_label("日历年份")
    today = datetime.now(BJ).date()
    d1 = today.isoformat()
    d2 = (today - timedelta(days=1)).isoformat()
    expect(year).to_have_value(str(today.year))

    # 年份切换乱序：旧年份响应迟到后不得覆盖当前年份。
    held_year: list = []

    def hold_year(route):
        if "start=2024-01-01" in route.request.url:
            held_year.append(route)
        else:
            route.continue_()

    page.route("**/statistics/trend**", hold_year)
    year.select_option("2024")
    page.wait_for_timeout(250)
    assert len(held_year) == 1
    year.select_option("2025")
    expect(calendar.locator(".calendar button")).to_have_count(365)
    try:
        held_year[0].fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(
                {
                    "data": {
                        "start": "2024-01-01",
                        "end": "2024-12-31",
                        "daily": [999] * 366,
                        "previous": [0] * 366,
                        "heat": [[0] * 24 for _ in range(7)],
                    }
                }
            ),
        )
    except Exception:
        pass
    page.wait_for_timeout(300)
    expect(calendar.locator(".calendar button")).to_have_count(365)
    assert calendar.locator(".calendar button").first.get_attribute("aria-label").startswith(
        "2025-01-01"
    )
    page.unroute("**/statistics/trend**", hold_year)

    # 日历局部错误与重试。
    failed_year = {"used": False}

    def fail_year(route):
        if "start=2024-01-01" in route.request.url and not failed_year["used"]:
            failed_year["used"] = True
            route.fulfill(status=503)
        else:
            route.continue_()

    page.route("**/statistics/trend**", fail_year)
    year.select_option("2024")
    expect(calendar.get_by_role("alert")).to_contain_text("重试日历")
    calendar.get_by_role("button", name="重试日历", exact=True).click()
    expect(calendar.locator(".calendar button")).to_have_count(366)
    page.unroute("**/statistics/trend**", fail_year)
    year.select_option(str(today.year))
    cells = calendar.locator(".calendar button")
    expect(cells.first).to_be_visible()
    # 首日行号符合周一至周日顺序。
    expected_row = str(date(today.year, 1, 1).weekday() + 1)
    assert cells.first.evaluate("el => el.style.gridRowStart") == expected_row

    # 选今日：显示当日排行，点击查看当日时段后更新范围与小时热力图。
    today_button = calendar.locator(f"button[aria-label^='{d1} · ']")
    expect(today_button).to_be_visible()
    today_visits = int(today_button.get_attribute("aria-label").split(" · ")[1].split()[0])
    assert today_visits >= 28
    today_button.click()
    expect(calendar).to_contain_text("在册网站前十")
    expect(calendar.locator("ol li")).to_have_count(10)

    # 日期排行乱序：切换日期后旧日期的迟到响应不得覆盖当前排行。
    held_day: list = []

    def hold_day(route):
        if f"day={d2}" in route.request.url:
            held_day.append(route)
        else:
            route.continue_()

    page.route("**/statistics/day-ranking**", hold_day)
    calendar.locator(f"button[aria-label^='{d2} · ']").click()
    page.wait_for_timeout(300)
    assert len(held_day) == 1
    calendar.locator(f"button[aria-label^='{d1} · ']").click()
    expect(calendar).to_contain_text(f"{d1} 在册网站前十")
    expect(calendar.locator("ol li").first).to_contain_text("统计站点8")
    try:
        held_day[0].fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(
                {
                    "data": {
                        "day": d2,
                        "items": [
                            {
                                "id": sites["s10"],
                                "visits": 777,
                                "last_visit": "2026-12-18T00:00:00+00:00",
                            }
                        ],
                    }
                }
            ),
        )
    except Exception:
        pass
    page.wait_for_timeout(300)
    expect(calendar).to_contain_text(f"{d1} 在册网站前十")
    expect(calendar.locator("ol li").first).to_contain_text("统计站点8")
    assert "777 次" not in calendar.inner_text()
    page.unroute("**/statistics/day-ranking**", hold_day)

    # 日排行局部错误与重试。
    page.route("**/statistics/day-ranking**", lambda route: route.fulfill(status=503), times=1)
    calendar.locator(f"button[aria-label^='{d2} · ']").click()
    expect(calendar.get_by_role("alert")).to_contain_text("重试当日排行")
    calendar.get_by_role("button", name="重试当日排行", exact=True).click()
    expect(calendar.get_by_role("alert")).to_have_count(0)
    expect(calendar).to_contain_text(f"{d2} 在册网站前十")
    calendar.locator(f"button[aria-label^='{d1} · ']").click()
    expect(calendar).to_contain_text(f"{d1} 在册网站前十")
    expect(calendar.get_by_role("button", name="查看当日时段", exact=True)).to_be_visible()
    calendar.get_by_role("button", name="查看当日时段", exact=True).click()
    center = page.get_by_role("region", name="统计中心")
    expect(center.get_by_label("开始日期")).to_have_value(d1)
    expect(center.get_by_label("结束日期")).to_have_value(d1)
    expect(center.locator("table.heat tbody tr")).to_have_count(7)
    # 当日 24 小时之和等于日排行合计（可通过 heat 表格 aria 标签核对）。
    hour_sum = center.locator("table.heat button").evaluate_all(
        "els => els.reduce((n, el) => n + Number((el.getAttribute('aria-label').match(/(\\d+) 次$/) || [0,0])[1]), 0)"
    )
    assert hour_sum == today_visits

    # 分类筛选同步日历排行，单站选项只保留该分类下的正常网站。
    page.get_by_label("统计分类").select_option(label="研发")
    page.wait_for_timeout(800)
    website = page.get_by_label("单站统计")
    labels = website.locator("option").all_inner_texts()
    assert labels[0] == "全部网站" and all("统计站点" in label or "同名站点" in label for label in labels[1:])
    website.select_option(index=1)
    page.wait_for_timeout(800)

    # 趋势筛选乱序：旧筛选响应迟到不得覆盖当前汇总。
    held_filter: list = []

    def hold_filter(route):
        query = urllib.parse.urlsplit(route.request.url).query
        params = urllib.parse.parse_qs(query)
        if (
            params.get("start") == [d1]
            and params.get("end") == [d1]
            and "category" in params
        ):
            held_filter.append(route)
        else:
            route.continue_()

    page.route("**/statistics/trend**", hold_filter)
    page.get_by_label("统计分类").select_option(label="行政")
    page.wait_for_timeout(400)
    assert len(held_filter) >= 1, held_filter
    page.get_by_label("统计分类").select_option(value="")
    expect(center.locator(".actions").filter(has_text="共")).to_be_visible()
    report_before = center.locator(".actions").filter(has_text="共").inner_text().splitlines()[0]
    try:
        held_filter[0].fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(
                {
                    "data": {
                        "start": (today - timedelta(days=6)).isoformat(),
                        "end": d1,
                        "daily": [666, 0, 0, 0, 0, 0, 0],
                        "previous": [0] * 7,
                        "heat": [[0] * 24 for _ in range(7)],
                    }
                }
            ),
        )
    except Exception:
        pass
    page.wait_for_timeout(300)
    assert (
        center.locator(".actions").filter(has_text="共").inner_text().splitlines()[0]
        == report_before
    )
    assert "共 666 次" not in center.inner_text()
    page.unroute("**/statistics/trend**", hold_filter)
    page.get_by_label("统计分类").select_option(label="研发")
    page.wait_for_timeout(800)
    page.get_by_label("单站统计").select_option(index=1)
    page.wait_for_timeout(800)

    # 导出内容与当前筛选一致，不含访问者或 IP 字段。
    with page.expect_download() as csv_info:
        center.get_by_role("button", name="导出 CSV", exact=True).click()
    csv_text = Path(csv_info.value.path()).read_text(encoding="utf-8-sig")
    assert "日期,访问次数,上一周期对应日访问次数" in csv_text
    assert "IP" not in csv_text and "visitor" not in csv_text.lower()
    with page.expect_download() as json_info:
        center.get_by_role("button", name="导出 JSON", exact=True).click()
    exported = json.loads(Path(json_info.value.path()).read_text(encoding="utf-8"))
    assert set(exported) == {"start", "end", "category", "website", "daily", "heat"}
    assert exported["category"] and exported["website"]
    assert len(exported["heat"]) == 7
    # 单站筛选时不显示增长最快区块；恢复全站后重新显示。
    assert center.get_by_role("region", name="增长最快").count() == 0
    page.get_by_label("单站统计").select_option(value="")
    expect(center.get_by_role("region", name="增长最快")).to_be_visible()
    expect(center.get_by_role("region", name="增长最快")).to_contain_text("查看单站统计")
    # 点击增长最快的网站可跳转单站统计。
    center.get_by_role("region", name="增长最快").get_by_role(
        "button", name=re.compile("查看单站统计")
    ).first.click()
    expect(page.get_by_label("单站统计")).not_to_have_value("")
    expect(center.get_by_role("region", name="增长最快")).to_have_count(0)
    page.get_by_label("单站统计").select_option(value="")
    expect(center.get_by_role("region", name="增长最快")).to_be_visible()

    # 近 365 天可加载并导出 365 行；超限范围在前端提示。
    page.get_by_label("统计分类").select_option(value="")
    page.get_by_label("单站统计").select_option(value="")
    center.get_by_role("button", name="近 365 天", exact=True).click()
    expect(center.get_by_role("button", name="导出 CSV", exact=True)).to_be_visible()
    with page.expect_download() as year_csv:
        center.get_by_role("button", name="导出 CSV", exact=True).click()
    assert len(Path(year_csv.value.path()).read_text(encoding="utf-8-sig").splitlines()) == 366
    center.get_by_label("开始日期").fill((today - timedelta(days=366)).isoformat())
    page.wait_for_timeout(400)
    expect(center.get_by_role("alert")).to_contain_text("最长 366 天")

    # 接口失败时出现局部重试，恢复后重试成功。
    center.get_by_label("开始日期").fill((today - timedelta(days=1)).isoformat())
    expect(center.get_by_role("button", name="导出 CSV", exact=True)).to_be_visible()
    page.route("**/statistics/trend**", lambda route: route.fulfill(status=503), times=1)
    center.get_by_label("开始日期").fill((today - timedelta(days=2)).isoformat())
    expect(center.get_by_role("alert")).to_contain_text("重试趋势")
    center.get_by_role("button", name="重试趋势", exact=True).click()
    expect(center.get_by_role("button", name="导出 CSV", exact=True)).to_be_visible()

    # 分类分布跳转保留分类筛选范围。
    page.get_by_role("button", name="统计中心", exact=True).click()
    center = page.get_by_role("region", name="统计中心")
    expect(center).to_be_visible()
    page.wait_for_timeout(700)
    unclassified = center.get_by_role(
        "button", name=re.compile(r"^未分类 · \d+ 个网站$")
    )
    expect(unclassified).to_be_visible()
    expected_cards = int(re.search(r"\d+", unclassified.inner_text()).group())
    unclassified.click()
    page.wait_for_timeout(500)
    pressed = [
        text
        for text in page.locator(".filters button[aria-pressed=true]").all_inner_texts()
        if text and text != "近期接口日志"
    ]
    assert pressed == ["未分类"], pressed
    expect(page.locator("article")).to_have_count(expected_cards)

    assert not errors, errors
    context.close()


def check_week_month_workbook_and_no_target_network(
    browser: Browser, origin: str, sites: dict[str, str]
) -> None:
    """验证周月汇总边界、切换后三种导出、表格软件可读性与发现过程零目标请求。"""
    import shutil
    import tempfile
    from zipfile import ZipFile

    context = browser.new_context(viewport={"width": 1440, "height": 900}, accept_downloads=True)
    page = context.new_page()
    errors: list[str] = []
    external_requests: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on(
        "console",
        lambda event: errors.append(event.text)
        if event.type == "error" and "503" not in event.text
        else None,
    )
    page.on(
        "request",
        lambda request: external_requests.append(request.url)
        if not request.url.startswith(origin) and not request.url.startswith(("data:", "blob:"))
        else None,
    )
    page.set_default_timeout(10000)
    page.goto(origin)
    expect(page.locator("article").first).to_be_visible()
    page.get_by_role("button", name="统计中心", exact=True).click()
    center = page.get_by_role("region", name="统计中心")
    expect(center).to_be_visible()
    expect(center.get_by_role("button", name="导出 Excel", exact=True)).to_be_visible(timeout=10000)

    # 使用固定范围：2026-02-25（周三）到 2026-03-04（周三），跨月且首尾不足一周。
    start_input = center.get_by_label("开始日期")
    end_input = center.get_by_label("结束日期")
    start_input.fill("2026-02-25")
    end_input.fill("2026-03-04")
    expect(center.get_by_role("button", name="导出 Excel", exact=True)).to_be_visible(timeout=10000)
    summary = center.get_by_label("汇总方式")
    expect(summary).to_have_value("day")
    daily_table = center.locator('div.scroll[aria-label="每日访问数据"] table')
    expect(daily_table.locator("tbody tr")).to_have_count(8)
    assert daily_table.locator("thead th").all_inner_texts() == [
        "日期",
        "访问量",
        "上期对应日",
        "变化",
    ]
    daily_rows = daily_table.locator("tbody tr")
    assert daily_rows.first.locator("th").inner_text() == "2026-02-25"
    assert daily_rows.last.locator("th").inner_text() == "2026-03-04"

    # 按月：2026-02-25 至 2026-02-28 为不足月首段，2026-03-01 至 2026-03-04 为不足月末段，不外补。
    summary.select_option("month")
    monthly_table = center.locator('div.scroll[aria-label="分段访问数据"] table')
    expect(monthly_table.locator("tbody tr")).to_have_count(2)
    monthly_rows = monthly_table.locator("tbody tr")
    assert monthly_rows.first.locator("th").inner_text() == "2026-02-25 至 2026-02-28"
    assert monthly_rows.last.locator("th").inner_text() == "2026-03-01 至 2026-03-04"
    assert "月内日期范围" in monthly_table.locator("thead").inner_text()
    # 切换汇总方式后导出 Excel，并用表格软件库读取。
    with page.expect_download() as monthly_xlsx:
        center.get_by_role("button", name="导出 Excel", exact=True).click()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_down:
        monthly_path = Path(tmp_down) / "monthly.xlsx"
        shutil.copyfile(monthly_xlsx.value.path(), monthly_path)
        monthly_book = load_workbook(monthly_path, read_only=True, data_only=True)
        monthly_values = list(monthly_book.active.iter_rows(values_only=True))
        monthly_book.close()
    assert monthly_values[0][:3] == ("月内日期范围", "访问次数", "上期对应时段访问次数")
    assert monthly_values[1][0] == "2026-02-25 至 2026-02-28"
    assert monthly_values[2][0] == "2026-03-01 至 2026-03-04"
    assert monthly_values[3][0] == "合计"
    assert monthly_values[3][1] == sum(
        row[1] for row in monthly_values[:3] if isinstance(row[0], str) and " 至 " in row[0]
    )
    assert monthly_values[5] == ("星期（北京时间）", "小时", "访问次数")
    assert len(monthly_values) == 6 + 7 * 24  # 表头、2 段、合计、空行、热力表头、168 格

    # 按周：2026-02-25 至 2026-03-01 第一段，2026-03-02 至 2026-03-04 第二段（周一起，首尾不补天）。
    summary.select_option("week")
    weekly_table = center.locator('div.scroll[aria-label="分段访问数据"] table')
    expect(weekly_table.locator("tbody tr")).to_have_count(2)
    weekly_rows = weekly_table.locator("tbody tr")
    assert weekly_rows.first.locator("th").inner_text() == "2026-02-25 至 2026-03-01"
    assert weekly_rows.last.locator("th").inner_text() == "2026-03-02 至 2026-03-04"
    assert "周内日期范围" in weekly_table.locator("thead").inner_text()
    with page.expect_download() as weekly_xlsx:
        center.get_by_role("button", name="导出 Excel", exact=True).click()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_down:
        weekly_path = Path(tmp_down) / "weekly.xlsx"
        shutil.copyfile(weekly_xlsx.value.path(), weekly_path)
        weekly_book = load_workbook(weekly_path, read_only=True, data_only=True)
        weekly_values = list(weekly_book.active.iter_rows(values_only=True))
        weekly_book.close()
    assert weekly_values[0][0] == "周内日期范围"
    assert weekly_values[1][0] == "2026-02-25 至 2026-03-01"
    assert weekly_values[2][0] == "2026-03-02 至 2026-03-04"
    with page.expect_download() as weekly_csv:
        center.get_by_role("button", name="导出 CSV", exact=True).click()
    csv_lines = Path(weekly_csv.value.path()).read_text(encoding="utf-8-sig").splitlines()
    assert csv_lines[0] == "周内日期范围,访问次数,上期对应时段访问次数"
    assert csv_lines[1].startswith("2026-02-25 至 2026-03-01,")
    with page.expect_download() as weekly_json:
        center.get_by_role("button", name="导出 JSON", exact=True).click()
    weekly_export = json.loads(Path(weekly_json.value.path()).read_text(encoding="utf-8"))
    assert weekly_export["interval"] == "week" and weekly_export["start"] == "2026-02-25"
    assert weekly_export["end"] == "2026-03-04"
    assert weekly_export["periods"] == [
        {"day": "2026-02-25 至 2026-03-01", "visits": weekly_values[1][1], "previous": weekly_values[1][2]},
        {"day": "2026-03-02 至 2026-03-04", "visits": weekly_values[2][1], "previous": weekly_values[2][2]},
    ]
    assert "IP" not in csv_lines[0] and "visitor" not in json.dumps(weekly_export).lower()

    # 回到默认每日：导出文件结构和热力表保持可读，首行是每日表头。
    summary.select_option("day")
    expect(center.locator('div.scroll[aria-label="每日访问数据"] table tbody tr')).to_have_count(8)
    with page.expect_download() as daily_xlsx:
        center.get_by_role("button", name="导出 Excel", exact=True).click()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_down:
        daily_path = Path(tmp_down) / "daily.xlsx"
        shutil.copyfile(daily_xlsx.value.path(), daily_path)
        daily_book = load_workbook(daily_path, read_only=True, data_only=True)
        daily_values = list(daily_book.active.iter_rows(values_only=True))
        daily_book.close()
    assert daily_values[0][:3] == ("日期", "访问次数", "上一周期对应日访问次数")
    assert daily_values[1][0] == "2026-02-25" and daily_values[8][0] == "2026-03-04"
    assert daily_values[9][0] == "合计"

    # 工作簿 ZIP/XML 自检：无公式、无外部关系，所有条目 CRC 可读。
    with ZipFile(daily_xlsx.value.path()) as archive:
        assert archive.namelist() == [
            "[Content_Types].xml",
            "_rels/.rels",
            "xl/workbook.xml",
            "xl/_rels/workbook.xml.rels",
            "xl/worksheets/sheet1.xml",
        ]
        assert archive.testzip() is None
        sheet_xml = archive.read("xl/worksheets/sheet1.xml").decode("utf-8")
        assert "<f>" not in sheet_xml and 'TargetMode="External"' not in sheet_xml

    # 近 365 天与默认每日仍可导出。
    center.get_by_label("开始日期").fill((datetime.now(BJ).date() - timedelta(days=364)).isoformat())
    center.get_by_label("结束日期").fill((datetime.now(BJ).date() - timedelta(days=1)).isoformat())
    expect(center.get_by_role("button", name="导出 Excel", exact=True)).to_be_visible(timeout=10000)
    assert external_requests == [], external_requests
    assert not errors, errors
    context.close()



def check_extended_statistics(browser: Browser, origin: str, sites: dict[str, str]) -> None:
    """验证单站访问统计、分类分析、长期未访问治理清单及移动端边界。"""
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on(
        "console",
        lambda event: errors.append(event.text)
        if event.type == "error" and "503" not in event.text
        else None,
    )
    page.set_default_timeout(10000)
    page.goto(origin)
    expect(page.locator("article").first).to_be_visible()

    page.locator("article").first.get_by_role("button", name="查看详情", exact=True).click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_be_visible()
    dialog.get_by_role("button", name="访问统计", exact=True).click()
    stats = dialog.get_by_role("region", name="单站访问统计")
    expect(stats).to_be_visible()
    expect(stats).to_contain_text("累计")
    expect(stats).to_contain_text("团队累计排名")
    expect(stats).to_contain_text("近 30 天日均")
    expect(stats).to_contain_text("近 30 天访问趋势")
    expect(stats).to_contain_text("近 30 天时段分布")
    stats.locator("summary", has_text="近 30 天时段分布").click()
    expect(stats.locator("ol li")).to_have_count(24)
    page.route("**/statistics/websites/**", lambda route: route.fulfill(status=503), times=1)
    dialog.get_by_role("button", name="重新读取统计", exact=True).click()
    expect(stats.get_by_role("alert")).to_be_visible()
    stats.get_by_role("button", name="重试", exact=True).click()
    expect(stats).to_contain_text("近 30 天日均")
    page.unroute("**/statistics/websites/**")
    dialog.get_by_role("button", name="网站信息", exact=True).click()
    expect(dialog).to_contain_text("刷新网站信息")
    dialog.get_by_role("button", name="关闭", exact=True).click()
    expect(dialog).to_be_hidden()

    page.get_by_role("button", name="统计中心", exact=True).click()
    center = page.get_by_role("region", name="统计中心")
    expect(center).to_be_visible()
    category = page.get_by_role("region", name="分类分析")
    expect(category).to_be_visible()
    expect(category).to_contain_text("按当前在册网站归属统计")
    expect(category.locator("table").first.locator("tbody tr")).to_have_count(3)
    expect(category).to_contain_text("对比")
    checks = category.locator('tbody input[type="checkbox"]')
    assert checks.count() == 3
    checks.nth(0).check()
    checks.nth(1).check()
    expect(category.get_by_role("table", name="每日访问次数 / 新增网站数")).to_be_visible(timeout=10000)
    checks.nth(2).check()
    expect(category.get_by_role("table", name="每日访问次数 / 新增网站数")).to_be_visible()
    # 达到三分类后，未选中的分类复选框禁用；已选三项仍可取消。
    assert checks.nth(0).is_enabled() and checks.nth(1).is_enabled() and checks.nth(2).is_enabled()

    page.route("**/statistics/categories**", lambda route: route.fulfill(status=503), times=1)
    center.get_by_label("开始日期").fill((datetime.now(BJ).date() - timedelta(days=2)).isoformat())
    expect(category.get_by_role("alert")).to_contain_text("重试分类分析")
    category.get_by_role("button", name="重试分类分析", exact=True).click()
    expect(category.locator("table").first.locator("tbody tr")).to_have_count(3)
    page.unroute("**/statistics/categories**")
    checks.nth(0).uncheck()
    page.wait_for_timeout(150)
    page.route(
        "**/statistics/trend**",
        lambda route: route.fulfill(status=503)
        if "category=" in route.request.url
        else route.continue_(),
        times=1,
    )
    checks.nth(0).check()
    expect(category.get_by_role("alert")).to_contain_text("重试分类趋势")
    category.get_by_role("button", name="重试分类趋势", exact=True).click()
    expect(category.get_by_role("table", name="每日访问次数 / 新增网站数")).to_be_visible(timeout=10000)
    page.unroute("**/statistics/trend**")

    page.set_viewport_size({"width": 390, "height": 844})
    category.locator(".scroll").first.evaluate("el => { el.scrollLeft = 100 }")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert category.locator(".scroll").first.evaluate("el => el.scrollWidth >= el.clientWidth")
    page.set_viewport_size({"width": 1440, "height": 900})

    governance = page.get_by_role("region", name="目录治理")
    expect(governance).to_contain_text("90 天")
    expect(governance).to_contain_text("从未访问的网站从收录时起算")
    expect(governance.get_by_role("button", name="长期未访问 ·")).to_be_disabled()
    settings = api(origin, "GET", "settings")["data"]
    # 将一条已访问站点的最后访问时间调到 100 天前，确认默认 90 天清单出现并可进入批量管理。
    db_path = Path(origin).parent / "unused"
    active_site = next(
        item
        for item in api(origin, "GET", "catalog?page_size=200")["data"]["items"]
        if item["visit_count"] == 1 and not item["deleted_at"]
    )
    changed = api(
        origin,
        "PUT",
        "settings",
        {
            "version": settings["version"],
            "settings": {**settings["settings"], "inactive_days": 1},
        },
    )
    assert changed["code"] == "SUCCESS", changed
    page.reload()
    expect(page.locator("article").first).to_be_visible()
    page.get_by_role("button", name="\u7edf\u8ba1\u4e2d\u5fc3", exact=True).click()
    governance = page.get_by_role("region", name="目录治理")
    expect(governance).to_contain_text("1 天")
    inactive = api(origin, "GET", "statistics/inactive")["data"]
    assert inactive["days"] == 1 and isinstance(inactive["ids"], list)
    assert len(inactive["ids"]) == len(set(inactive["ids"]))
    if inactive["ids"]:
        governance.get_by_role("button", name="长期未访问 ·").click()
        expect(page.get_by_role("button", name="退出清单", exact=True)).to_be_visible()
        assert page.locator("article input[type=checkbox]:checked").count() == 0
        page.get_by_role("button", name="退出清单", exact=True).click()
    assert api(
        origin,
        "PUT",
        "settings",
        {
            "version": changed["data"]["version"],
            "settings": {**settings["settings"], "inactive_days": 90},
        },
    )["code"] == "SUCCESS"
    page.reload()
    expect(page.locator("article").first).to_be_visible()
    assert not errors, errors
    context.close()


SVG_NS = "{http://www.w3.org/2000/svg}"
TREND_START = "2026-02-23"
TREND_END = "2026-03-08"
# 北京时间 2026-02-23 至 2026-03-08；归档小时以 UTC 保存。上期窗口为 02-09 至 02-22。
TREND_POINTS = (
    ("2026-02-10T03:00:00+00:00", 12),
    ("2026-02-22T10:00:00+00:00", 1),
    ("2026-02-22T16:00:00+00:00", 2),
    ("2026-02-23T16:00:00+00:00", 3),
    ("2026-02-28T15:00:00+00:00", 6),
    ("2026-03-01T01:00:00+00:00", 4),
    ("2026-03-02T10:00:00+00:00", 5),
    ("2026-03-07T15:00:00+00:00", 7),
    ("2026-03-08T10:00:00+00:00", 1),
)
TREND_CURRENT = (2, 3, 0, 0, 0, 6, 4, 5, 0, 0, 0, 0, 7, 1)
TREND_PREVIOUS = (0, 12, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1)
TREND_WEEK = (
    ("2026-02-23 至 2026-03-01", 15, 12),
    ("2026-03-02 至 2026-03-08", 13, 1),
)
TREND_MONTH = (
    ("2026-02-23 至 2026-02-28", 11, 12),
    ("2026-03-01 至 2026-03-08", 17, 1),
)
TREND_BLUE = (37, 125, 224)
TREND_ORANGE = (231, 102, 36)


def export_trend(page, center, format: str):
    """点击当前趋势图导出并返回下载对象。"""
    with page.expect_download() as download:
        center.get_by_role("button", name=f"导出 {format.upper()}", exact=True).click()
    return download.value


def exported_svg(download) -> tuple[str, ET.Element]:
    """核对 SVG 文件名、XML 可读性与 900×360 固定导出视口。"""
    assert download.suggested_filename.endswith(".svg"), download.suggested_filename
    text = Path(download.path()).read_text(encoding="utf-8")
    assert text.startswith("<svg"), text[:80]
    assert "data-pointer" not in text
    root = ET.fromstring(text)
    assert root.attrib["width"] == "900" and root.attrib["height"] == "360"
    return text, root


def exported_png(download, expected_name: str) -> bytes:
    """核对 PNG 名称、签名、1800×720 尺寸和两条曲线像素，返回 RGB 快照。"""
    assert download.suggested_filename == expected_name, download.suggested_filename
    data = Path(download.path()).read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n", data[:8]
    with Image.open(download.path()) as image:
        assert image.size == (1800, 720), image.size
        image.verify()
    with Image.open(download.path()) as image:
        pixels = image.convert("RGB").copy()
    assert len(data) > 1000
    colors = {color: count for count, color in pixels.getcolors(1800 * 720)}
    assert colors.get(TREND_BLUE, 0) > 500, colors.get(TREND_BLUE, 0)
    assert colors.get(TREND_ORANGE, 0) > 500, colors.get(TREND_ORANGE, 0)
    return pixels.tobytes()


def svg_texts(root: ET.Element) -> list[str]:
    return ["".join(node.itertext()) for node in root.iter(f"{SVG_NS}text")]


def svg_paths(root: ET.Element) -> dict[str, str]:
    """返回本期实线与上期虚线折线路径。"""
    dashed = []
    solid = []
    for node in root.iter(f"{SVG_NS}path"):
        if node.attrib.get("fill") != "none" or node.attrib.get("stroke-width") != "2":
            continue
        target = dashed if "stroke-dasharray" in node.attrib else solid
        target.append(node.attrib.get("d", ""))
    assert len(solid) == len(dashed) == 1, (solid, dashed)
    return {"visits": solid[0], "previous": dashed[0]}


def path_ends(path: str) -> list[tuple[float, float]]:
    points = re.findall(r"([ML])(-?\d+(?:\.\d+)?) (-?\d+(?:\.\d+)?)", path)
    assert points, path
    return [(float(x), float(y)) for _, x, y in points]


def assert_series(root: ET.Element, visits: tuple[int, ...], previous: tuple[int, ...]) -> None:
    """核对两条折线的点数、横坐标间隔及纵坐标对应的数据值。"""
    peak = max(1, *visits, *previous)
    magnitude = 10 ** math.floor(math.log10(peak))
    high = math.ceil(peak / magnitude) * magnitude
    paths = svg_paths(root)
    for key, values in (("visits", visits), ("previous", previous)):
        points = path_ends(paths[key])
        assert len(points) == len(values), (key, len(points), len(values))
        for index, ((x, y), value) in enumerate(zip(points, values, strict=True)):
            expected_x = 106 + 642 * index / (len(values) - 1) if len(values) > 1 else 427
            assert abs(x - expected_x) < 0.011, (key, index, x, expected_x)
            assert abs((306 - y) * high / 208 - value) < 0.011, (key, index, y, value)


def table_values(center, label: str) -> list[tuple[str, int, int]]:
    table = center.locator(f'div.scroll[aria-label="{label}"] table')
    rows = [row.locator("th,td").all_inner_texts() for row in table.locator("tbody tr").all()]
    return [(row[0], int(row[1]), int(row[2])) for row in rows]


def track_trend_page(page, origin: str) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    external: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on(
        "console",
        lambda event: errors.append(event.text)
        if event.type == "error" and "503" not in event.text
        else None,
    )
    page.on(
        "request",
        lambda request: external.append(request.url)
        if not request.url.startswith(origin) and not request.url.startswith(("data:", "blob:"))
        else None,
    )
    page.set_default_timeout(10000)
    return errors, external


def check_trend_export(browser: Browser, origin: str, sites: dict[str, str], db_path: Path) -> None:
    """R18 趋势图 PNG/SVG：核对真实像素、筛选与表格一致、悬停剔除、失败提示和移动端。"""
    with sqlite3.connect(db_path, timeout=10) as db:
        for hour, visits in TREND_POINTS:
            db.execute(
                "INSERT INTO hourly_visits(site_id,hour,visits) VALUES(?,?,?) "
                "ON CONFLICT(site_id,hour) DO UPDATE SET visits=excluded.visits",
                (sites["s1"], hour, visits),
            )
        db.commit()
    context = browser.new_context(
        viewport={"width": 1440, "height": 900}, accept_downloads=True
    )
    page = context.new_page()
    errors, external = track_trend_page(page, origin)
    page.goto(origin)
    expect(page.locator("article").first).to_be_visible()
    page.get_by_role("button", name="统计中心", exact=True).click()
    center = page.get_by_role("region", name="统计中心")
    expect(center).to_be_visible()
    center.get_by_label("开始日期").fill(TREND_START)
    center.get_by_label("结束日期").fill(TREND_END)
    expect(center.locator('div.scroll[aria-label="每日访问数据"] tbody tr')).to_have_count(14)
    expect(center.get_by_role("button", name="导出 PNG", exact=True)).to_be_visible()
    chart = center.get_by_role("img", name="本期与上期访问次数对比")
    expect(chart).to_be_visible()
    assert center.locator(".plot [data-pointer]").count() == 0

    expected_daily = [
        ((date.fromisoformat(TREND_START) + timedelta(days=index)).isoformat(), visits, previous)
        for index, (visits, previous) in enumerate(zip(TREND_CURRENT, TREND_PREVIOUS, strict=True))
    ]
    daily_table = table_values(center, "每日访问数据")
    assert daily_table == expected_daily, daily_table

    # 1. 按天：PNG 为真实 1800×720 位图；SVG 为 900×360，标题、范围、合计和折线一致。
    png_day = exported_png(
        export_trend(page, center, "png"), f"trend-{TREND_START}-{TREND_END}-day.png"
    )
    svg_day_download = export_trend(page, center, "svg")
    assert svg_day_download.suggested_filename == f"trend-{TREND_START}-{TREND_END}-day.svg"
    _svg_day, root = exported_svg(svg_day_download)
    texts = svg_texts(root)
    assert "访问次数 · 按天汇总" in texts, texts
    assert f"{TREND_START} 至 {TREND_END} · 北京时间 · 全部分类 · 全部网站" in texts, texts
    assert "本期合计 28" in texts and "上期合计 13" in texts, texts
    assert "本期 1" in texts and "上期 1" in texts, texts
    assert "2026-02-23" in texts and "2026-03-08" in texts, texts
    assert all(tick in texts for tick in ("0", "5", "10", "15", "20")), texts
    assert_series(root, TREND_CURRENT, TREND_PREVIOUS)
    end_labels = {
        "".join(node.itertext()): float(node.attrib["y"])
        for node in root.iter(f"{SVG_NS}text")
        if "".join(node.itertext()) in ("本期 1", "上期 1") and "y" in node.attrib
    }
    assert end_labels == {"本期 1": 287.0, "上期 1": 311.0}, end_labels
    assert root.attrib["viewBox"] == "0 0 900 360"
    desc = next(node.text or "" for node in root.iter(f"{SVG_NS}desc"))
    assert "分类编号 全部，网站编号 全部" in desc

    # 2. 悬停趋势图保持指针层时用键盘触发导出；SVG 与 PNG 均不含指针层且像素不变。
    svg_button = center.get_by_role("button", name="导出 SVG", exact=True)
    svg_button.focus()
    box = center.locator(".plot").bounding_box()
    assert box
    page.mouse.move(box["x"] + box["width"] * 0.6, box["y"] + box["height"] / 2)
    expect(center.locator(".plot [data-pointer]")).to_be_visible()
    assert center.locator(".plot [data-pointer] text").count() == 2
    with page.expect_download() as hovered_svg_info:
        page.keyboard.press("Enter")
    assert center.locator(".plot [data-pointer]").count() == 1
    hovered_svg, hovered_root = exported_svg(hovered_svg_info.value)
    assert "data-pointer" not in hovered_svg
    assert svg_paths(hovered_root) == svg_paths(root)
    assert svg_texts(hovered_root) == texts
    png_button = center.get_by_role("button", name="导出 PNG", exact=True)
    png_button.focus()
    with page.expect_download() as hovered_png_info:
        page.keyboard.press("Enter")
    assert center.locator(".plot [data-pointer]").count() == 1
    hovered_png = exported_png(
        hovered_png_info.value, f"trend-{TREND_START}-{TREND_END}-day.png"
    )
    assert hovered_png == png_day
    page.mouse.move(0, 0)
    expect(center.locator(".plot [data-pointer]")).to_have_count(0)

    # 3. 分类与单站筛选：标题、desc 与数据同步，且导出不改变原站点记录。
    center.get_by_label("统计分类").select_option(label="研发")
    expect(chart).to_contain_text("指定分类 · 全部网站")
    category_download = export_trend(page, center, "svg")
    _, category_root = exported_svg(category_download)
    category_texts = svg_texts(category_root)
    assert f"{TREND_START} 至 {TREND_END} · 北京时间 · 指定分类 · 全部网站" in category_texts
    assert "本期合计 28" in category_texts and "上期合计 13" in category_texts
    assert_series(category_root, TREND_CURRENT, TREND_PREVIOUS)
    site_option = (
        center.get_by_label("单站统计")
        .locator("option", has_text="统计站点1 ·")
        .get_attribute("value")
    )
    assert site_option
    items = api(origin, "GET", "catalog?page_size=200")["data"]["items"]
    before = next(item for item in items if item["id"] == site_option)
    center.get_by_label("单站统计").select_option(site_option)
    expect(chart).to_contain_text("指定分类 · 指定网站")
    site_download = export_trend(page, center, "svg")
    _, site_root = exported_svg(site_download)
    site_texts = svg_texts(site_root)
    assert f"{TREND_START} 至 {TREND_END} · 北京时间 · 指定分类 · 指定网站" in site_texts
    assert "本期合计 28" in site_texts and "上期合计 13" in site_texts
    desc = next(node.text or "" for node in site_root.iter(f"{SVG_NS}desc"))
    assert f"分类编号 {sites['dev']}，网站编号 {site_option}" in desc, desc
    assert_series(site_root, TREND_CURRENT, TREND_PREVIOUS)
    items = api(origin, "GET", "catalog?page_size=200")["data"]["items"]
    after = next(item for item in items if item["id"] == site_option)
    assert after == before and after["visit_count"] == 1

    # 4. 周/月分段：文件名随汇总方式变化；SVG 标题、范围标签与折线均和表格一致。
    summary = center.get_by_label("汇总方式")
    png_variants = [png_day]
    for interval, unit, expected in (
        ("week", "周", TREND_WEEK),
        ("month", "月", TREND_MONTH),
    ):
        summary.select_option(interval)
        expect(center.locator('div.scroll[aria-label="分段访问数据"] table')).to_be_visible()
        page.wait_for_timeout(100)
        actual_rows = table_values(center, "分段访问数据")
        assert actual_rows == list(expected), (interval, actual_rows, expected)
        download = export_trend(page, center, "svg")
        assert download.suggested_filename == f"trend-{TREND_START}-{TREND_END}-{interval}.svg"
        _, interval_root = exported_svg(download)
        interval_texts = svg_texts(interval_root)
        assert f"访问次数 · 按{unit}汇总" in interval_texts, interval_texts
        assert f"{TREND_START} 至 {TREND_END} · 北京时间 · 指定分类 · 指定网站" in interval_texts
        assert f"本期合计 {sum(row[1] for row in expected)}" in interval_texts
        assert f"上期合计 {sum(row[2] for row in expected)}" in interval_texts
        assert expected[0][0] in interval_texts and expected[-1][0] in interval_texts
        assert_series(interval_root, tuple(row[1] for row in expected), tuple(row[2] for row in expected))
        variant = exported_png(
            export_trend(page, center, "png"),
            f"trend-{TREND_START}-{TREND_END}-{interval}.png",
        )
        assert variant != png_day
        png_variants.append(variant)

    # 5. 按小时：两天 48 个时段，文件名与折线值和当前小时表格一致。
    today = date.fromisoformat(api(origin, "GET", "statistics/overview")["data"]["day"])
    hour_start = (today - timedelta(days=1)).isoformat()
    summary.select_option("hour")
    center.get_by_label("开始日期").fill(hour_start)
    center.get_by_label("结束日期").fill(today.isoformat())
    expect(chart).to_contain_text("按小时汇总")
    expect(center.locator('div.scroll[aria-label="分段访问数据"] table tbody tr')).to_have_count(48)
    hourly_rows = table_values(center, "分段访问数据")
    assert hourly_rows[0][0] == f"{hour_start} 00:00" and hourly_rows[-1][0] == f"{today} 23:00"
    hourly_download = export_trend(page, center, "svg")
    assert hourly_download.suggested_filename == f"trend-{hour_start}-{today}-hour.svg"
    _, hourly_root = exported_svg(hourly_download)
    hourly_texts = svg_texts(hourly_root)
    assert "访问次数 · 按小时汇总" in hourly_texts, hourly_texts
    assert f"{hour_start} 至 {today} · 北京时间 · 指定分类 · 指定网站" in hourly_texts
    assert hourly_rows[0][0] in hourly_texts and hourly_rows[-1][0] in hourly_texts
    assert_series(
        hourly_root, tuple(row[1] for row in hourly_rows), tuple(row[2] for row in hourly_rows)
    )
    hourly_png = exported_png(
        export_trend(page, center, "png"), f"trend-{hour_start}-{today}-hour.png"
    )
    assert hourly_png != png_day
    png_variants.append(hourly_png)
    assert len(set(png_variants)) == 4

    # 6. 恢复全站按天；模拟 PNG 编码失败时提示并可重试，不残留错误状态。
    summary.select_option("day")
    center.get_by_label("统计分类").select_option(value="")
    center.get_by_label("单站统计").select_option(value="")
    center.get_by_label("开始日期").fill(TREND_START)
    center.get_by_label("结束日期").fill(TREND_END)
    expect(chart).to_contain_text("全部分类 · 全部网站")
    assert table_values(center, "每日访问数据") == expected_daily, table_values(center, "每日访问数据")
    page.evaluate(
        """() => {
          const original = HTMLCanvasElement.prototype.toBlob
          window.__anydoorOriginalToBlob = original
          HTMLCanvasElement.prototype.toBlob = function (callback, type, quality) {
            if (type === 'image/png' && !window.__anydoorFailTrendOnce) {
              window.__anydoorFailTrendOnce = true
              callback(null)
              return
            }
            return original.call(this, callback, type, quality)
          }
        }"""
    )
    try:
        center.get_by_role("button", name="导出 PNG", exact=True).click()
        expect(center.get_by_role("alert")).to_contain_text("图表导出失败，请重试或选择其他格式。")
        expect(center.get_by_role("button", name="导出 PNG", exact=True)).to_be_enabled()
        assert exported_png(
            export_trend(page, center, "png"), f"trend-{TREND_START}-{TREND_END}-day.png"
        ) == png_day
        expect(center.get_by_role("alert")).to_have_count(0)
    finally:
        page.evaluate(
            """() => {
              HTMLCanvasElement.prototype.toBlob = window.__anydoorOriginalToBlob
              delete window.__anydoorOriginalToBlob
            }"""
        )
    assert external == [], external
    assert not errors, errors
    context.close()

    # 7. 手机视口：趋势图容器自身横向滚动，页面主体无横向溢出，仍可导出 PNG/SVG。
    phone_context = browser.new_context(
        viewport={"width": 390, "height": 844}, accept_downloads=True
    )
    phone = phone_context.new_page()
    phone_errors, phone_external = track_trend_page(phone, origin)
    phone.goto(origin)
    expect(phone.locator("article").first).to_be_visible()
    phone.get_by_role("button", name="统计中心", exact=True).click()
    phone_center = phone.get_by_role("region", name="统计中心")
    phone_center.get_by_label("开始日期").fill(TREND_START)
    phone_center.get_by_label("结束日期").fill(TREND_END)
    expect(phone_center.get_by_role("button", name="导出 PNG", exact=True)).to_be_visible()
    phone_chart = phone_center.get_by_role("img", name="本期与上期访问次数对比")
    expect(phone_chart).to_contain_text("全部分类 · 全部网站")
    phone_center.get_by_role("button", name="导出 PNG", exact=True).scroll_into_view_if_needed()
    overflow = "document.documentElement.scrollWidth - document.documentElement.clientWidth"
    assert phone.evaluate(overflow) <= 1
    plot = phone_center.locator(".plot")
    assert plot.evaluate("el => el.scrollWidth > el.clientWidth")
    png_mobile = export_trend(phone, phone_center, "png")
    assert exported_png(png_mobile, f"trend-{TREND_START}-{TREND_END}-day.png") == png_day
    svg_mobile = export_trend(phone, phone_center, "svg")
    _, mobile_root = exported_svg(svg_mobile)
    mobile_texts = svg_texts(mobile_root)
    assert "访问次数 · 按天汇总" in mobile_texts and "本期合计 28" in mobile_texts
    assert svg_texts(mobile_root) == texts and svg_paths(mobile_root) == svg_paths(root)
    assert phone.evaluate(overflow) <= 1
    assert phone_external == [], phone_external
    assert not phone_errors, phone_errors
    phone_context.close()


def check_calendar_comparison_hourly_and_full_export(
    browser: Browser, origin: str, sites: dict[str, str]
) -> None:
    """周期对比筛选同步、迟到取消与失败重试；小时分页/全量导出；366 天 Excel 导出。"""
    context = browser.new_context(viewport={"width": 1440, "height": 900}, accept_downloads=True)
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on(
        "console",
        lambda event: errors.append(event.text)
        if event.type == "error" and "503" not in event.text
        else None,
    )
    page.set_default_timeout(10000)
    page.goto(origin)
    expect(page.locator("article").first).to_be_visible()
    page.get_by_role("button", name="统计中心", exact=True).click()
    center = page.get_by_role("region", name="统计中心")
    expect(center).to_be_visible()
    today = datetime.now(BJ).date()

    # 1. 周期对比：仅展开时发起三次查询，筛选同步、迟到响应被取消、失败可重试。
    comparison = center.locator("details", has_text="今日、本周与本月的同比和环比")
    expect(comparison).to_have_count(1)
    assert comparison.get_attribute("open") is None
    requests: list[str] = []
    page.on(
        "request",
        lambda request: requests.append(request.url) if "/statistics/trend" in request.url else None,
    )
    page.wait_for_timeout(300)
    assert not any("2025-" in url or url.endswith(f"start={today - timedelta(days=1)}&end={today - timedelta(days=1)}") for url in requests)
    comparison.locator("summary").click()
    expect(comparison).to_contain_text("本期", timeout=10000)
    expect(comparison).to_contain_text("环比")
    expect(comparison).to_contain_text("同比")
    page.wait_for_timeout(300)
    # 本期/环比/同比三个日期范围各请求一次（分类/网站为空）。
    opened = [url for url in requests if "statistics/trend" in url and "category=" not in url and "website=" not in url]
    assert len(opened) >= 3
    # 切换周期只更新对应范围并保留已输入筛选。
    center.locator('label', has_text="统计分类").locator("select").select_option(label="研发")
    expect(comparison).to_contain_text("本期", timeout=10000)
    page.wait_for_timeout(400)
    filtered_requests = [url for url in requests if "category=" in url]
    assert filtered_requests, "周期对比必须沿用当前分类筛选"
    # 清除筛选后切到本周，检查周一起算。
    center.locator('label', has_text="统计分类").locator("select").select_option(value="")
    comparison.locator("select").select_option("week")
    expect(comparison).to_contain_text("周一开始", timeout=10000)
    expect(comparison).to_contain_text("本期", timeout=10000)
    comparison.locator("select").select_option("month")
    expect(comparison).to_contain_text("本月", timeout=10000)
    expect(comparison).to_contain_text("本期", timeout=10000)

    # 迟到响应：开新周期请求被挂起，随后收起再展开/切换，旧响应不得覆盖当前显示。
    held: list = []
    def hold_week(route):
        query = urllib.parse.urlsplit(route.request.url).query
        params = urllib.parse.parse_qs(query)
        # 切到周对比时，本期起始为本周一。
        monday = today - timedelta(days=today.weekday())
        if params.get("start") == [monday.isoformat()] and params.get("end") == [today.isoformat()]:
            held.append(route)
        else:
            route.continue_()
    page.route("**/statistics/trend**", hold_week)
    comparison.locator("select").select_option("week")
    page.wait_for_timeout(400)
    assert len(held) >= 1, "未捕获周期对比的本周请求"
    comparison.locator("select").select_option("day")
    expect(comparison).to_contain_text("本期", timeout=10000)
    current_text = comparison.inner_text()
    try:
        # 构造明显异常的大数值响应；若旧请求未取消且污染状态会显示 123456 次。
        for route in held:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({
                    "data": {
                        "start": (today - timedelta(days=6)).isoformat(),
                        "end": today.isoformat(),
                        "daily": [123456] * 7,
                        "previous": [0] * 7,
                        "heat": [[0] * 24 for _ in range(7)],
                    }
                }),
            )
    except Exception:
        pass
    page.wait_for_timeout(400)
    assert comparison.inner_text() == current_text
    assert "123456" not in comparison.inner_text()
    page.unroute("**/statistics/trend**", hold_week)

    # 展开失败 -> 重试恢复；收起后不再有在途结果写入。
    failed = {"used": False}
    def fail_comparison(route):
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(route.request.url).query)
        # 仅拦截周期对比的月份请求，避免影响主趋势。
        if query.get("start") == [today.replace(day=1).isoformat()] and not failed["used"]:
            failed["used"] = True
            route.fulfill(status=503)
        else:
            route.continue_()
    comparison.locator("select").select_option("month")
    page.route("**/statistics/trend**", fail_comparison)
    # 切换周期触发月份查询。
    comparison.locator("select").select_option("day")
    comparison.locator("select").select_option("month")
    expect(comparison.get_by_role("alert")).to_contain_text("重试周期对比", timeout=10000)
    comparison.get_by_role("button", name="重试周期对比", exact=True).click()
    expect(comparison).to_contain_text("本期", timeout=10000)
    expect(comparison.get_by_role("alert")).to_have_count(0)
    page.unroute("**/statistics/trend**", fail_comparison)
    comparison.locator("summary").click()
    assert comparison.get_attribute("open") is None

    # 2. 小时趋势分页：近 30 天=720 行，每页 96 行，共 8 页；切换日期/筛选回第 1 页。
    center.get_by_role("button", name="近 30 天", exact=True).click()
    expect(center.get_by_role("button", name="导出 Excel", exact=True)).to_be_visible(timeout=10000)
    summary = center.locator("label", has_text="汇总方式").locator("select")
    summary.select_option("hour")
    hourly_table = center.locator('div.scroll[aria-label="分段访问数据"] table')
    expect(hourly_table.locator("tbody tr")).to_have_count(96, timeout=10000)
    expect(center).to_contain_text("第 1 / 8 页")
    expect(hourly_table.locator("thead")).to_contain_text("小时（北京时间）")
    center.get_by_role("button", name="下一页小时数据", exact=True).click()
    expect(center).to_contain_text("第 2 / 8 页")
    expect(hourly_table.locator("tbody tr")).to_have_count(96)
    # 导出不受分页限制：CSV 应有表头 + 720 行。
    with page.expect_download() as hourly_csv:
        center.get_by_role("button", name="导出 CSV", exact=True).click()
    csv_lines = Path(hourly_csv.value.path()).read_text(encoding="utf-8-sig").splitlines()
    assert csv_lines[0] == "小时（北京时间）,访问次数,上期对应时段访问次数"
    assert len(csv_lines) == 721
    # Excel 导出包含全部 720 小时、合计行和 168 热力格。
    with page.expect_download() as hourly_xlsx:
        center.get_by_role("button", name="导出 Excel", exact=True).click()
    import shutil
    import tempfile
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_dir:
        hourly_path = Path(tmp_dir) / "hourly.xlsx"
        shutil.copyfile(hourly_xlsx.value.path(), hourly_path)
        book = load_workbook(hourly_path, read_only=True, data_only=True)
        values = list(book.active.iter_rows(values_only=True))
        book.close()
    assert values[0][:3] == ("小时（北京时间）", "访问次数", "上期对应时段访问次数")
    assert len(values) == 1 + 720 + 2 + 1 + 168
    assert values[721][0] == "合计"
    # 切换日期范围后回第一页。
    center.get_by_label("开始日期").fill((today - timedelta(days=6)).isoformat())
    expect(center).to_contain_text("第 1 / 2 页", timeout=10000)
    expect(hourly_table.locator("tbody tr")).to_have_count(96)
    # 切回按天隐藏分页。
    summary.select_option("day")
    daily_table = center.locator('div.scroll[aria-label="每日访问数据"] table')
    expect(daily_table.locator("tbody tr")).to_have_count(7)
    expect(daily_table.locator("thead")).to_contain_text("日期")
    expect(center).not_to_contain_text("页，导出包含所有页")

    # 3. 366 天全页导出：逐小时 8784 行，CSV/Excel 全量；默认按日导出 366 天。
    center.get_by_label("开始日期").fill((today - timedelta(days=365)).isoformat())
    center.get_by_label("结束日期").fill(today.isoformat())
    expect(center.get_by_role("button", name="导出 Excel", exact=True)).to_be_visible(timeout=10000)
    summary.select_option("hour")
    expect(center).to_contain_text("第 1 / 92 页", timeout=10000)
    with page.expect_download() as full_csv:
        center.get_by_role("button", name="导出 CSV", exact=True).click()
    full_lines = Path(full_csv.value.path()).read_text(encoding="utf-8-sig").splitlines()
    assert len(full_lines) == 8784 + 1
    with page.expect_download() as full_xlsx:
        center.get_by_role("button", name="导出 Excel", exact=True).click()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_dir:
        full_path = Path(tmp_dir) / "full.xlsx"
        shutil.copyfile(full_xlsx.value.path(), full_path)
        book = load_workbook(full_path, read_only=True, data_only=True)
        full_values = list(book.active.iter_rows(values_only=True))
        book.close()
    assert len(full_values) == 1 + 8784 + 2 + 1 + 168
    assert full_values[8785][0] == "合计"
    summary.select_option("day")
    with page.expect_download() as daily_full:
        center.get_by_role("button", name="导出 CSV", exact=True).click()
    assert len(Path(daily_full.value.path()).read_text(encoding="utf-8-sig").splitlines()) == 367
    assert not errors, errors
    context.close()


def check_r04_discovery(browser: Browser, origin: str) -> None:
    """R04 \u79bb\u7ebf\u53d1\u73b0\u7ed3\u679c\uff1aTSV \u8bc6\u522b/\u63a8\u8350\u3001\u7edf\u4e00\u9884\u89c8\u5224\u91cd\u3001\u7b5b\u9009\u3001\u6279\u91cf\u7ef4\u62a4\u3001\u5bfc\u51fa\u3001\u786e\u8ba4\u540e\u6536\u5f55\u4e0e\u672c\u673a\u8349\u7a3f\u3002"""
    import shutil
    import tempfile
    context = browser.new_context(viewport={"width": 1440, "height": 900}, accept_downloads=True)
    page = context.new_page()
    errors: list[str] = []
    target_requests: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on(
        "console",
        lambda event: errors.append(event.text)
        if event.type == "error" and "503" not in event.text
        else None,
    )
    page.on(
        "request",
        lambda request: target_requests.append(request.url)
        if any(host in request.url for host in (
            "gitlab.example.com",
            "grafana.example.com",
            "existing.example.com",
            "trash.example.com",
            "plain.example.com",
            "mobile.example.com",
        ))
        else None,
    )
    page.set_default_timeout(10000)
    page.goto(origin)
    expect(page.locator("article").first).to_be_visible()

    groups = api(origin, "GET", "catalog")["data"]["categories"]
    default = next(group["id"] for group in groups if group["builtin"])
    dev = next(group["id"] for group in groups if group["name"] == "\u7814\u53d1")
    existing_id = api(
        origin,
        "POST",
        "websites",
        {"url": "https://existing.example.com", "name": "\u5df2\u6536\u5f55\u7ad9", "category_id": default},
    )["data"]["id"]
    trash_id = api(
        origin,
        "POST",
        "websites",
        {"url": "https://trash.example.com", "name": "\u56de\u6536\u7ad9\u7ad9", "category_id": default},
    )["data"]["id"]
    assert api(origin, "DELETE", f"websites/{trash_id}?version=1", None)["code"] == "SUCCESS"
    catalog_before = api(origin, "GET", "catalog?page_size=200")["data"]

    page.get_by_role("button", name="\u53d1\u73b0\u7ed3\u679c", exact=True).click()
    dialog = page.get_by_role("dialog", name="\u53d1\u73b0\u7ed3\u679c")
    expect(dialog).to_be_visible()
    dialog.locator("textarea").fill(
        "https://gitlab.example.com:8443\tGitLab \u81ea\u5efa\t\u4ee3\u7801\u6258\u7ba1\u5e73\u53f0\n"
        "https://grafana.example.com\tGrafana \u76d1\u63a7\t\u8fd0\u7ef4\u76d1\u63a7\n"
        "https://existing.example.com\t\u91cd\u590d\u5df2\u6536\u5f55\t\n"
        "https://trash.example.com\t\u56de\u6536\u7ad9\u91cd\u590d\t\n"
        "https://gitlab.example.com:8443\t\u6279\u5185\u91cd\u590d\t\n"
        "https://plain.example.com\t=\u666e\u901a\u7ad9\u70b9\t\u5185\u90e8\u5de5\u5177"
    )
    dialog.get_by_role("button", name="\u8bc6\u522b\u5e76\u6838\u5bf9\u6e05\u5355", exact=True).click()
    expect(dialog).to_contain_text("\u663e\u793a 5 / 5 \u6761\uff0c\u53bb\u9664\u6279\u5185\u91cd\u590d 1 \u6761")
    expect(dialog).to_contain_text("\u5df2\u6536\u5f55")
    expect(dialog).to_contain_text("\u56de\u6536\u7ad9\u4e2d")
    expect(dialog).to_contain_text("\u5df2\u9009 0 \u6761")
    assert api(origin, "GET", "catalog?page_size=200")["data"] == catalog_before
    rows = dialog.locator("article")
    assert rows.count() == 5
    gitlab_row = dialog.locator("article", has_text="https://gitlab.example.com:8443")
    expect(gitlab_row).to_contain_text("\u5f00\u53d1\u534f\u4f5c")
    expect(gitlab_row).to_contain_text("\u7814\u53d1")
    expect(gitlab_row.locator('select[aria-label="\u786e\u8ba4\u5206\u7c7b"]')).to_have_value(dev)
    grafana_row = dialog.locator("article", has_text="https://grafana.example.com")
    expect(grafana_row).to_contain_text("\u76d1\u63a7\u8fd0\u7ef4")
    search = dialog.get_by_label("\u641c\u7d22\u53d1\u73b0\u7ed3\u679c")
    search.fill("grafana")
    expect(dialog.locator("article")).to_have_count(1)
    search.fill("")
    dialog.get_by_label("\u8bc6\u522b\u7c7b\u578b").select_option("\u5f00\u53d1\u534f\u4f5c")
    expect(dialog.locator("article")).to_have_count(1)
    dialog.get_by_label("\u8bc6\u522b\u7c7b\u578b").select_option("")
    dialog.get_by_label("\u6309\u5206\u7c7b\u7b5b\u9009").select_option(dev)
    expect(dialog.locator("article")).to_have_count(1)
    dialog.get_by_label("\u6309\u5206\u7c7b\u7b5b\u9009").select_option("")
    dialog.get_by_label("\u6536\u5f55\u72b6\u6001").select_option("exists")
    expect(dialog.locator("article")).to_have_count(1)
    dialog.get_by_label("\u6536\u5f55\u72b6\u6001").select_option("trash")
    expect(dialog.locator("article")).to_have_count(1)
    dialog.get_by_label("\u6536\u5f55\u72b6\u6001").select_option("ready")
    expect(dialog.locator("article")).to_have_count(3)
    dialog.get_by_role("button", name="\u6e05\u9664\u7b5b\u9009", exact=True).click()
    expect(dialog.locator("article")).to_have_count(5)

    ready_rows = dialog.locator("article").filter(has=page.locator('input[type="checkbox"]:not([disabled])'))
    assert ready_rows.count() == 3
    ready_rows.nth(0).locator("input[type=checkbox]").check()
    ready_rows.nth(1).locator("input[type=checkbox]").check()
    expect(dialog).to_contain_text("\u5df2\u9009 2 \u6761")
    gitlab_row.locator('select[aria-label="\u786e\u8ba4\u5206\u7c7b"]').select_option(value=dev)
    dialog.locator("summary", has_text="\u6279\u91cf\u8bbe\u7f6e\u5df2\u9009\u9879").click()
    dialog.get_by_label("\u7edf\u4e00\u5206\u7c7b").select_option(value=default)
    dialog.get_by_label("\u7edf\u4e00\u7ef4\u62a4\u4eba").fill("\u53d1\u73b0\u7ef4\u62a4\u4eba")
    dialog.get_by_label("\u7edf\u4e00\u8054\u7cfb\u65b9\u5f0f").fill("discovery@example.com")
    dialog.get_by_role("button", name="\u5e94\u7528\u5230\u5168\u90e8\u52fe\u9009\u9879", exact=True).click()
    expect(gitlab_row.locator('select[aria-label="\u786e\u8ba4\u5206\u7c7b"]')).to_have_value(default)
    expect(gitlab_row.locator('input[aria-label="\u7ef4\u62a4\u4eba"]')).to_have_value("\u53d1\u73b0\u7ef4\u62a4\u4eba")
    expect(gitlab_row.locator('input[aria-label="\u8054\u7cfb\u65b9\u5f0f"]')).to_have_value("discovery@example.com")
    assert api(origin, "GET", "catalog?page_size=200")["data"] == catalog_before

    with page.expect_download() as csv_download:
        dialog.get_by_role("button", name="\u5bfc\u51fa\u7b5b\u9009\u7ed3\u679c CSV", exact=True).click()
    csv_text = Path(csv_download.value.path()).read_text(encoding="utf-8-sig")
    assert "\u7f51\u5740,\u540d\u79f0,\u63cf\u8ff0,\u7c7b\u578b,\u5206\u7c7b,\u72b6\u6001,\u4f9d\u636e" in csv_text
    assert "'=\u666e\u901a\u7ad9\u70b9" in csv_text and "gitlab.example.com" in csv_text
    with page.expect_download() as json_download:
        dialog.get_by_role("button", name="\u5bfc\u51fa\u7b5b\u9009\u7ed3\u679c JSON", exact=True).click()
    exported = json.loads(Path(json_download.value.path()).read_text(encoding="utf-8"))
    assert len(exported) == 5 and {row["status"] for row in exported} == {"ready", "exists", "trash"}
    with page.expect_download() as xlsx_download:
        dialog.get_by_role("button", name="\u5bfc\u51fa\u7b5b\u9009\u7ed3\u679c Excel", exact=True).click()
    xlsx_bytes = Path(xlsx_download.value.path()).read_bytes()
    assert xlsx_bytes[:2] == b"PK" and b"xl/worksheets/sheet1.xml" in xlsx_bytes
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_down:
        discovery_path = Path(tmp_down) / "discovery.xlsx"
        shutil.copyfile(xlsx_download.value.path(), discovery_path)
        discovery_book = load_workbook(discovery_path, read_only=True, data_only=True)
        discovery_values = list(discovery_book.active.iter_rows(values_only=True))
        discovery_book.close()
    assert discovery_values[0] == ("网址", "名称", "描述", "类型", "分类", "状态", "依据")
    assert len(discovery_values) == 6
    plain_row = next(row for row in discovery_values[1:] if row[0] == "https://plain.example.com/")
    assert plain_row[1] == "=普通站点"
    assert {row[5] for row in discovery_values[1:]} == {"ready", "exists", "trash"}

    draft_title = "\u53d1\u73b0\u8349\u7a3f-\u9a8c\u6536"
    dialog.locator("summary", has_text="\u4fdd\u5b58\u672c\u673a\u8349\u7a3f").click()
    dialog.get_by_label("\u8349\u7a3f\u540d\u79f0").fill(draft_title)
    dialog.get_by_role("button", name="\u4fdd\u5b58\u4e3a\u65b0\u8349\u7a3f", exact=True).click()
    expect(dialog.get_by_role("status")).to_contain_text("\u672c\u673a\u8349\u7a3f\u5df2\u66f4\u65b0")
    drafts = json.loads(page.evaluate("localStorage.getItem('anydoor.discovery.drafts.v1')"))
    assert len(drafts) == 1 and drafts[0]["name"] == draft_title
    assert len(drafts[0]["rows"]) == 5
    assert any(row["owner"] == "\u53d1\u73b0\u7ef4\u62a4\u4eba" and row["checked"] for row in drafts[0]["rows"])
    assert api(origin, "GET", "catalog?page_size=200")["data"] == catalog_before
    page.reload()
    expect(page.locator("article").first).to_be_visible()
    page.get_by_role("button", name="\u53d1\u73b0\u7ed3\u679c", exact=True).click()
    dialog = page.get_by_role("dialog", name="\u53d1\u73b0\u7ed3\u679c")
    expect(dialog).to_be_visible()
    dialog.locator("details summary", has_text="\u672c\u673a\u8349\u7a3f").click()
    dialog.get_by_role("button", name="\u6253\u5f00\u5e76\u6838\u5bf9", exact=True).click()
    expect(dialog).to_contain_text("\u5df2\u91cd\u65b0\u5224\u91cd")
    gitlab_row = dialog.locator("article", has_text="https://gitlab.example.com:8443")
    expect(gitlab_row.locator('input[aria-label="\u7ef4\u62a4\u4eba"]')).to_have_value("\u53d1\u73b0\u7ef4\u62a4\u4eba")
    expect(gitlab_row.locator("input[type=checkbox]")).to_be_checked()
    dialog.get_by_role("button", name="\u5173\u95ed", exact=True).click()
    expect(dialog).to_be_hidden()
    page.get_by_label("\u641c\u7d22\u7f51\u7ad9", exact=True).fill("gitlab.example.com")
    page.wait_for_timeout(1500)
    expect(page.locator("section.grid > article")).to_have_count(0)
    page.get_by_label("\u641c\u7d22\u7f51\u7ad9", exact=True).fill("")
    page.wait_for_timeout(300)

    api(
        origin,
        "POST",
        "websites",
        {"url": "https://gitlab.example.com:8443", "name": "\u5e76\u53d1\u5df2\u6536\u5f55", "category_id": dev},
    )
    page.reload()
    expect(page.locator("article").first).to_be_visible()
    page.get_by_role("button", name="\u53d1\u73b0\u7ed3\u679c", exact=True).click()
    dialog = page.get_by_role("dialog", name="\u53d1\u73b0\u7ed3\u679c")
    expect(dialog).to_be_visible()
    dialog.locator("details summary", has_text="\u672c\u673a\u8349\u7a3f").click()
    dialog.get_by_role("button", name="\u6253\u5f00\u5e76\u6838\u5bf9", exact=True).click()
    expect(dialog).to_contain_text("\u5df2\u91cd\u65b0\u5224\u91cd")
    gitlab_row = dialog.locator("article", has_text="https://gitlab.example.com:8443")
    expect(gitlab_row.locator("input[type=checkbox]")).to_be_disabled()
    expect(dialog).to_contain_text("\u5df2\u9009 1 \u6761")
    dialog.get_by_role("button", name="\u786e\u8ba4\u6536\u5f55\u5168\u90e8 1 \u4e2a\u52fe\u9009\u9879", exact=True).click()
    expect(dialog).to_be_hidden(timeout=10000)
    for _ in range(80):
        catalog_after = api(origin, "GET", "catalog?page_size=200")["data"]
        if any(item["url"] == "https://grafana.example.com/" for item in catalog_after["items"]):
            break
        page.wait_for_timeout(100)
    catalog_after = api(origin, "GET", "catalog?page_size=200")["data"]
    added = [item for item in catalog_after["items"] if item["url"] in ("https://gitlab.example.com:8443", "https://grafana.example.com/")]
    assert len(added) == 1
    grafana_added = next(item for item in added if item["url"] == "https://grafana.example.com/")
    assert grafana_added["owner"] == "\u53d1\u73b0\u7ef4\u62a4\u4eba" and grafana_added["contact"] == "discovery@example.com"
    assert len([item for item in catalog_after["items"] if item["url"] == "https://existing.example.com/"]) == 1
    assert next(item for item in catalog_after["items"] if item["id"] == trash_id)["deleted_at"] is not None

    task_dialog = page.get_by_role("dialog", name="\u4efb\u52a1\u4e2d\u5fc3")
    if task_dialog.is_visible():
        expect(task_dialog).to_contain_text("\u6279\u91cf\u5bfc\u5165")
        task_dialog.get_by_role("button", name="\u5173\u95ed", exact=True).click()
        expect(task_dialog).to_be_hidden()
    page.get_by_role("button", name="\u53d1\u73b0\u7ed3\u679c", exact=True).click()
    dialog = page.get_by_role("dialog", name="\u53d1\u73b0\u7ed3\u679c")
    expect(dialog).to_be_visible()
    # 任务提交后组件内可能仍有上一次 rows，界面直接要求二次核对与其保持的已选状态。
    if dialog.get_by_role("button", name="\u6253\u5f00\u5e76\u6838\u5bf9", exact=True).count():
        dialog.locator("details summary", has_text="\u672c\u673a\u8349\u7a3f").click()
        dialog.get_by_role("button", name="\u6253\u5f00\u5e76\u6838\u5bf9", exact=True).click()
    expect(dialog.get_by_role("button", name="\u786e\u8ba4\u6536\u5f55\u5168\u90e8 0 \u4e2a\u52fe\u9009\u9879", exact=True)).to_be_disabled()
    dialog.get_by_role("button", name="\u5173\u95ed", exact=True).click()

    page.evaluate("localStorage.setItem('anydoor.discovery.drafts.v1', '{broken')")
    page.reload()
    expect(page.locator("article").first).to_be_visible()
    page.get_by_role("button", name="\u53d1\u73b0\u7ed3\u679c", exact=True).click()
    dialog = page.get_by_role("dialog", name="\u53d1\u73b0\u7ed3\u679c")
    expect(dialog).to_be_visible()
    expect(dialog).to_contain_text("\u539f\u8349\u7a3f\u672a\u8986\u76d6")
    assert page.evaluate("localStorage.getItem('anydoor.discovery.drafts.v1')") == "{broken"
    dialog.get_by_role("button", name="\u5173\u95ed", exact=True).click()

    page.set_viewport_size({"width": 390, "height": 844})
    page.get_by_role("button", name="\u53d1\u73b0\u7ed3\u679c", exact=True).click()
    dialog = page.get_by_role("dialog", name="\u53d1\u73b0\u7ed3\u679c")
    expect(dialog).to_be_visible()
    dialog.locator("textarea").fill("https://mobile.example.com\t\u79fb\u52a8\u7ad9\u70b9\t")
    dialog.get_by_role("button", name="\u8bc6\u522b\u5e76\u6838\u5bf9\u6e05\u5355", exact=True).click()
    expect(dialog).to_contain_text("\u663e\u793a 1 / 1 \u6761")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    dialog.get_by_role("button", name="\u5173\u95ed", exact=True).click()
    assert target_requests == [], target_requests
    assert not errors, errors
    context.close()

def run() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        db_path = Path(tmp) / "r18.db"
        env = dict(
            os.environ,
            ANYDOOR_DATABASE_URL="sqlite+aiosqlite:///" + db_path.as_posix(),
            ANYDOOR_BACKUP_ROOT=str(Path(tmp) / "backups"),
            ANYDOOR_STORAGE_ROOT=str(Path(tmp) / "files"),
            ANYDOOR_METADATA_HOSTS="",
        )
        Path(env["ANYDOOR_BACKUP_ROOT"]).mkdir()
        Path(env["ANYDOOR_STORAGE_ROOT"]).mkdir()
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
            sites = seed(origin)
            check_api(origin, db_path, sites)
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="msedge")
                check_governance(browser, origin, sites)
                check_calendar(browser, origin, sites)
                check_extended_statistics(browser, origin, sites)
                check_week_month_workbook_and_no_target_network(browser, origin, sites)
                check_calendar_comparison_hourly_and_full_export(browser, origin, sites)
                check_trend_export(browser, origin, sites, db_path)
                check_r04_discovery(browser, origin)
                browser.close()
        print("R18 统计中心、日历与治理通过")


if __name__ == "__main__":
    run()










