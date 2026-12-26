"""R18 统计中心、北京时间自然日、归档总量与日排行回归。"""

import sqlite3
from datetime import UTC, datetime, timedelta
from uuid import uuid4


def headers() -> dict[str, str]:
    return {"Idempotency-Key": str(uuid4())}


def create_site(client, url: str, name: str, category_id: str | None = None) -> str:
    payload: dict[str, object] = {"url": url, "name": name}
    if category_id:
        payload["category_id"] = category_id
    response = client.post("websites", json=payload, headers=headers())
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"]


def insert_hours(db_path, rows: list[tuple[str, str, int]]) -> None:
    with sqlite3.connect(db_path) as db:
        db.executemany(
            "INSERT INTO hourly_visits(site_id,hour,visits) VALUES(?,?,?)",
            rows,
        )


def set_last_visit(db_path, site_id: str, value: str) -> None:
    with sqlite3.connect(db_path) as db:
        db.execute("UPDATE websites SET last_visit=? WHERE id=?", (value, site_id))


def test_overview_uses_beijing_day_and_includes_archived_total(
    client, tmp_path, monkeypatch
) -> None:
    """北京时间 00:00 切分自然日，全站累计同时包含回收站与归档数据。"""
    from app.services import management

    fixed = datetime(2026, 12, 18, 16, 30, tzinfo=UTC)  # 北京时间 2026-12-19 00:30
    monkeypatch.setattr(management, "ranking_now", lambda: fixed)
    default = client.get("catalog").json()["data"]["categories"][0]["id"]
    active = create_site(client, "https://active.example.com", "在册", default)
    archived = create_site(client, "https://archived.example.com", "归档", default)
    db_path = tmp_path / "test.db"
    insert_hours(
        db_path,
        [
            # 在册网站：覆盖今天、昨天、7 天、30 天、全部和结束边界。
            (active, "2026-12-18T16:00:00+00:00", 2),  # 12-19 00:00 北京
            (active, "2026-12-19T15:00:00+00:00", 3),  # 12-19 23:00 北京
            (active, "2026-12-18T15:00:00+00:00", 5),  # 12-18 23:00 北京
            (active, "2026-12-12T16:00:00+00:00", 7),  # 12-13 00:00 北京
            (active, "2026-12-12T15:00:00+00:00", 11),  # 12-12 23:00 北京
            (active, "2026-11-19T15:00:00+00:00", 13),  # 11-19 23:00 北京
            (active, "2026-12-19T16:00:00+00:00", 1000),  # 12-20 00:00 边界
        ],
    )
    # 模拟到期清理：小时数据移入归档表，网站正文删除。
    with sqlite3.connect(db_path) as db:
        db.execute("INSERT INTO expired_sites(id) VALUES(?)", (archived,))
        db.executemany(
            "INSERT INTO archived_visits(site_id,hour,visits) VALUES(?,?,?)",
            [
                (archived, "2026-12-18T17:00:00+00:00", 17),  # 12-19 01:00 北京
                (archived, "2026-12-18T04:00:00+00:00", 19),  # 12-18 12:00 北京
                (archived, "2026-11-19T02:00:00+00:00", 23),  # 11-19 10:00 北京
            ],
        )
        db.execute("DELETE FROM websites WHERE id=?", (archived,))
    result = client.get("statistics/overview")
    assert result.status_code == 200
    assert result.json()["data"] == {
        "day": "2026-12-19",
        "total": 100,
        "today": 22,
        "yesterday": 24,
        "week": 53,
        "month": 64,
    }
    assert set(result.json()["data"]) == {
        "day",
        "today",
        "yesterday",
        "week",
        "month",
        "total",
    }


def test_trend_previous_period_heat_zero_baseline_and_limits(
    client, tmp_path, monkeypatch
) -> None:
    """相邻周期、星期小时矩阵、零基期与 366 天范围校验。"""
    from app.services import management

    fixed = datetime(2026, 12, 18, 16, 30, tzinfo=UTC)
    monkeypatch.setattr(management, "ranking_now", lambda: fixed)
    categories = client.get("catalog").json()["data"]["categories"]
    default = next(group["id"] for group in categories if group["builtin"])
    dev = client.post("categories", json={"name": "研发"}, headers=headers()).json()["data"]["id"]
    a = create_site(client, "https://a.example.com", "甲", dev)
    b = create_site(client, "https://b.example.com", "乙", default)
    deleted = create_site(client, "https://deleted.example.com", "已删除", default)
    archived = create_site(client, "https://archived2.example.com", "已归档", default)
    db_path = tmp_path / "test.db"
    insert_hours(
        db_path,
        [
            (a, "2026-12-16T01:00:00+00:00", 6),  # 12-16 09:00 北京，上期第 1 天
            (a, "2026-12-17T15:00:00+00:00", 2),  # 12-17 23:00 北京，上期第 2 天
            (b, "2026-12-17T15:00:00+00:00", 4),  # 12-17 23:00 北京，上期第 2 天
            (a, "2026-12-17T16:00:00+00:00", 3),  # 12-18 00:00 北京，本期第 1 天
            (a, "2026-12-18T02:00:00+00:00", 8),  # 12-18 10:00 北京，本期第 1 天
            (b, "2026-12-19T07:00:00+00:00", 12),  # 12-19 15:00 北京，本期第 2 天
            (deleted, "2026-12-18T02:00:00+00:00", 99),  # 12-18 10:00 北京
        ],
    )
    with sqlite3.connect(db_path) as db:
        db.execute("INSERT INTO expired_sites(id) VALUES(?)", (archived,))
        db.execute(
            "INSERT INTO archived_visits(site_id,hour,visits) VALUES(?,?,?)",
            (archived, "2026-12-18T17:00:00+00:00", 50),  # 12-19 01:00 北京
        )
        db.execute("DELETE FROM websites WHERE id=?", (archived,))
    deleted_version = next(
        row["version"]
        for row in client.get("catalog").json()["data"]["items"]
        if row["id"] == deleted
    )
    assert client.delete(
        f"websites/{deleted}?version={deleted_version}", headers=headers()
    ).status_code == 200

    def trend(query: str = "") -> dict:
        response = client.get(f"statistics/trend?start=2026-12-18&end=2026-12-19{query}")
        assert response.status_code == 200, response.text
        return response.json()["data"]

    all_sites = trend()
    assert all_sites["daily"] == [110, 62]  # 已删除与归档计入全站
    assert all_sites["previous"] == [6, 6]
    assert sum(sum(row) for row in all_sites["heat"]) == 172
    assert all_sites["heat"][4][0] == 3  # 2026-12-18 周五 00 时
    assert all_sites["heat"][4][10] == 107
    assert all_sites["heat"][5][1] == 50  # 2026-12-19 周六 01 时
    assert all_sites["heat"][5][15] == 12

    by_category = trend(f"&category={dev}")
    assert by_category["daily"] == [11, 0]
    assert by_category["previous"] == [6, 2]
    assert sum(sum(row) for row in by_category["heat"]) == 11
    assert by_category["heat"][4][0] == 3 and by_category["heat"][4][10] == 8

    by_website = trend(f"&website={a}")
    assert by_website["daily"] == [11, 0]
    assert by_website["previous"] == [6, 2]
    zero_site = create_site(client, "https://zero.example.com", "零基期", dev)
    zero = trend(f"&website={zero_site}")
    assert zero["daily"] == [0, 0] and zero["previous"] == [0, 0]
    assert sum(sum(row) for row in zero["heat"]) == 0

    # 闰年 366 天、平年 365 天和范围异常。
    for year, length in ((2024, 366), (2023, 365)):
        response = client.get(f"statistics/trend?start={year}-01-01&end={year}-12-31")
        assert response.status_code == 200
        assert len(response.json()["data"]["daily"]) == length
    assert client.get(
        "statistics/trend?start=2025-12-19&end=2026-12-19"
    ).status_code == 200
    for query in (
        "start=2025-12-18&end=2026-12-19",
        "start=2026-12-19&end=2026-12-20",
        "start=2026-12-20&end=2026-12-19",
        "start=1969-12-31&end=2026-12-19",
    ):
        response = client.get("statistics/trend?" + query)
        assert response.status_code == 422
        assert response.json()["code"] == "INVALID_PERIOD"
    # 非日期格式由请求模型校验拒绝。
    malformed = client.get("statistics/trend?start=bad&end=2026-12-19")
    assert malformed.status_code == 422
    assert malformed.json()["code"] == "INVALID_INPUT"
    assert client.get("statistics/trend?start=2026-12-19&end=2026-12-19").status_code == 200
    assert client.get("statistics/trend").status_code == 422


def test_day_ranking_beijing_boundaries_filters_deleted_and_archived(
    client, tmp_path
) -> None:
    """日历钻取按北京自然日 0～23 时统计，排除删除与归档网站。"""
    categories = client.get("catalog").json()["data"]["categories"]
    default = next(group["id"] for group in categories if group["builtin"])
    dev = client.post("categories", json={"name": "研发"}, headers=headers()).json()["data"]["id"]
    normal = create_site(client, "https://normal.example.com", "普通", default)
    dev_site = create_site(client, "https://dev.example.com", "研发站", dev)
    deleted = create_site(client, "https://deleted-day.example.com", "删除站", default)
    archived = create_site(client, "https://archived-day.example.com", "归档站", default)
    leap = create_site(client, "https://leap.example.com", "闰日站", dev)
    db_path = tmp_path / "test.db"
    insert_hours(
        db_path,
        [
            (normal, "2026-12-09T15:00:00+00:00", 100),  # 12-09 23:00 北京，前一日
            (normal, "2026-12-09T16:00:00+00:00", 3),  # 12-10 00:00 北京
            (normal, "2026-12-10T15:00:00+00:00", 4),  # 12-10 23:00 北京
            (normal, "2026-12-10T16:00:00+00:00", 100),  # 12-11 00:00 北京，后一日
            (dev_site, "2026-12-10T02:00:00+00:00", 9),  # 12-10 10:00 北京
            (deleted, "2026-12-10T02:00:00+00:00", 50),
            (leap, "2024-02-29T04:00:00+00:00", 4),  # 2024-02-29 12:00 北京
        ],
    )
    set_last_visit(db_path, normal, "2026-12-10T15:00:00+00:00")
    set_last_visit(db_path, dev_site, "2026-12-10T02:00:00+00:00")
    with sqlite3.connect(db_path) as db:
        db.execute("INSERT INTO expired_sites(id) VALUES(?)", (archived,))
        db.execute(
            "INSERT INTO archived_visits(site_id,hour,visits) VALUES(?,?,?)",
            (archived, "2026-12-10T02:00:00+00:00", 80),
        )
        db.execute("DELETE FROM websites WHERE id=?", (archived,))
    deleted_version = next(
        row["version"]
        for row in client.get("catalog").json()["data"]["items"]
        if row["id"] == deleted
    )
    assert client.delete(
        f"websites/{deleted}?version={deleted_version}", headers=headers()
    ).status_code == 200

    def ranking(day: str = "2026-12-10", query: str = "") -> list[dict]:
        response = client.get(f"statistics/day-ranking?day={day}{query}")
        assert response.status_code == 200, response.text
        return response.json()["data"]["items"]

    items = ranking(query=f"&website={normal}")
    assert [(item["id"], item["visits"]) for item in items] == [(normal, 7)]
    items = ranking()
    assert [(item["id"], item["visits"]) for item in items] == [
        (dev_site, 9),
        (normal, 7),
    ]
    assert ranking(query=f"&category={dev}") == [
        {"id": dev_site, "visits": 9, "last_visit": "2026-12-10T02:00:00+00:00"}
    ]
    assert ranking(query=f"&category={default}")[0]["id"] == normal
    assert len(ranking(query=f"&category={default}")) == 1
    leap_items = ranking("2024-02-29")
    assert [(item["id"], item["visits"]) for item in leap_items] == [(leap, 4)]
    assert client.get("statistics/day-ranking?day=1969-12-31").status_code == 422
    assert client.get("statistics/day-ranking?day=2024-02-30").status_code == 422
    assert client.get(f"statistics/day-ranking?day=2026-12-10&website={uuid4()}").json()[
        "data"
    ]["items"] == []
    assert client.get("statistics/day-ranking?day=2026-12-10&website=bad").status_code == 422


def test_day_ranking_limit_and_tie_ordering(client, tmp_path) -> None:
    """日排行最多 10 条，同次数按最后访问时间降序。"""
    default = client.get("catalog").json()["data"]["categories"][0]["id"]
    ids = [create_site(client, f"https://rank{i}.example.com", f"排行{i}", default) for i in range(12)]
    with sqlite3.connect(tmp_path / "test.db") as db:
        for index, site in enumerate(ids):
            db.execute(
                "INSERT INTO hourly_visits(site_id,hour,visits) VALUES(?,?,?)",
                (site, "2026-12-07T02:00:00+00:00", 20 - index),
            )
            db.execute(
                "UPDATE websites SET last_visit=? WHERE id=?",
                (f"2026-12-07T{index % 10:02d}:00:00+00:00", site),
            )
    ranked = client.get("statistics/day-ranking?day=2026-12-07").json()["data"]["items"]
    assert len(ranked) == 10
    assert [row["visits"] for row in ranked] == [20, 19, 18, 17, 16, 15, 14, 13, 12, 11]

    old = create_site(client, "https://tie-old.example.com", "旧", default)
    new = create_site(client, "https://tie-new.example.com", "新", default)
    with sqlite3.connect(tmp_path / "test.db") as db:
        for site, last in (
            (old, "2026-12-06T01:00:00+00:00"),
            (new, "2026-12-06T02:00:00+00:00"),
        ):
            db.execute(
                "INSERT INTO hourly_visits(site_id,hour,visits) VALUES(?,?,?)",
                (site, "2026-12-06T02:00:00+00:00", 5),
            )
            db.execute("UPDATE websites SET last_visit=? WHERE id=?", (last, site))
    ties = client.get("statistics/day-ranking?day=2026-12-06").json()["data"]["items"]
    assert [row["id"] for row in ties] == [new, old]


def test_trend_growth_ranking_order_ties_zero_baseline_and_filters(
    client, tmp_path, monkeypatch
) -> None:
    """增长最快前 10 按正增量、当前量、ID 排序；零基期可用但不参与负增量或删除项。"""
    from app.services import management

    fixed = datetime(2026, 12, 18, 16, 30, tzinfo=UTC)
    monkeypatch.setattr(management, "ranking_now", lambda: fixed)
    categories = client.get("catalog").json()["data"]["categories"]
    default = next(group["id"] for group in categories if group["builtin"])
    dev = client.post("categories", json={"name": "研发"}, headers=headers()).json()["data"]["id"]

    # high 增长 9（上期 1，本期 10）；tie_a/tie_b 增长 8（上期 2，本期 10）；
    # tie_current 增长 4（上期 2，本期 6）；zero_base 增长 3（上期 0，本期 3）。
    high = create_site(client, "https://growth-high.example.com", "高增长", dev)
    tie_current = create_site(client, "https://growth-tie-current.example.com", "并列当期", dev)
    tie_id_a = create_site(client, "https://growth-tie-a.example.com", "并列A", default)
    tie_id_b = create_site(client, "https://growth-tie-b.example.com", "并列B", default)
    zero_base = create_site(client, "https://growth-zero.example.com", "零基期", default)
    negative = create_site(client, "https://growth-negative.example.com", "负增长", default)
    deleted = create_site(client, "https://growth-deleted.example.com", "已删除", dev)
    archived = create_site(client, "https://growth-archived.example.com", "已归档", default)

    db_path = tmp_path / "test.db"
    insert_hours(
        db_path,
        [
            # 本期 2026-12-18 ~ 12-19，上期 2026-12-16 ~ 12-17（北京时间）。
            (tie_id_a, "2026-12-17T01:00:00+00:00", 2),
            (tie_id_a, "2026-12-18T01:00:00+00:00", 10),
            (tie_id_b, "2026-12-17T01:00:00+00:00", 2),
            (tie_id_b, "2026-12-18T01:00:00+00:00", 10),
            (high, "2026-12-17T01:00:00+00:00", 1),
            (high, "2026-12-18T01:00:00+00:00", 10),
            (tie_current, "2026-12-17T01:00:00+00:00", 2),
            (tie_current, "2026-12-18T01:00:00+00:00", 6),
            # 零基期：上期 0，本期 3，应出现在增长排行中。
            (zero_base, "2026-12-18T02:00:00+00:00", 3),
            # 负增长：上期 10，本期 4，排除。
            (negative, "2026-12-17T02:00:00+00:00", 10),
            (negative, "2026-12-18T02:00:00+00:00", 4),
            # 删除项正增长最多也不得出现。
            (deleted, "2026-12-18T03:00:00+00:00", 99),
        ],
    )
    with sqlite3.connect(db_path) as db:
        db.execute("INSERT INTO expired_sites(id) VALUES(?)", (archived,))
        db.execute(
            "INSERT INTO archived_visits(site_id,hour,visits) VALUES(?,?,?)",
            (archived, "2026-12-18T04:00:00+00:00", 50),
        )
        db.execute("DELETE FROM websites WHERE id=?", (archived,))
    deleted_version = next(
        row["version"]
        for row in client.get("catalog?page_size=200").json()["data"]["items"]
        if row["id"] == deleted
    )
    assert client.delete(
        f"websites/{deleted}?version={deleted_version}", headers=headers()
    ).status_code == 200

    def trend(query: str = "") -> dict:
        response = client.get(f"statistics/trend?start=2026-12-18&end=2026-12-19{query}")
        assert response.status_code == 200, response.text
        return response.json()["data"]

    # 默认与 growth=false 均不返回增长数组，保持旧趋势兼容。
    assert "growth" not in trend()
    assert "growth" not in trend("&growth=false")
    assert "growth" not in trend(f"&website={high}")
    assert "growth" not in trend(f"&website={high}&growth=true")

    all_sites = trend("&growth=true")
    assert "growth" in all_sites
    growth = all_sites["growth"]
    assert len(growth) <= 10
    assert all(set(row) == {"id", "current", "previous"} for row in growth)
    assert all(row["current"] > row["previous"] for row in growth)
    # 正增量降序：high 增长 9；tie_a/tie_b 增长 8 且当前量相同按 ID 升序；
    # 再按当前量 6 > 3 排列 tie_current 与 zero_base。
    assert [row["id"] for row in growth] == [high, tie_id_a, tie_id_b, tie_current, zero_base]
    assert growth[0] == {"id": high, "current": 10, "previous": 1}
    assert growth[4] == {"id": zero_base, "current": 3, "previous": 0}

    # 分类筛选只返回该分类正常网站。
    dev_growth = trend(f"&growth=true&category={dev}")["growth"]
    assert [row["id"] for row in dev_growth] == [high, tie_current]
    default_growth = trend(f"&growth=true&category={default}")["growth"]
    assert [row["id"] for row in default_growth] == [tie_id_a, tie_id_b, zero_base]
    assert deleted not in {row["id"] for row in default_growth}
    assert archived not in {row["id"] for row in default_growth}

    # 增长排行最多 10 项：再创建 8 个增长站后应截断为 10。
    for index in range(8):
        site_id = create_site(
            client, f"https://growth-extra-{index}.example.com", f"额外{index}", default
        )
        insert_hours(db_path, [(site_id, "2026-12-18T05:00:00+00:00", 20 + index)])
    capped = trend("&growth=true")["growth"]
    assert len(capped) == 10
    assert capped[0]["current"] >= capped[-1]["current"]


def test_trend_growth_zero_baseline_with_no_previous_data(
    client, tmp_path, monkeypatch
) -> None:
    """所有网站均为零基期时，仍按当前量降序、ID 升序返回正增长项。"""
    from app.services import management

    fixed = datetime(2026, 12, 18, 16, 30, tzinfo=UTC)
    monkeypatch.setattr(management, "ranking_now", lambda: fixed)
    default = client.get("catalog").json()["data"]["categories"][0]["id"]
    first = create_site(client, "https://zero-a.example.com", "零一", default)
    second = create_site(client, "https://zero-b.example.com", "零二", default)
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.executemany(
            "INSERT INTO hourly_visits(site_id,hour,visits) VALUES(?,?,?)",
            [
                (first, "2026-12-18T01:00:00+00:00", 5),
                (second, "2026-12-18T01:00:00+00:00", 5),
                (second, "2026-12-17T01:00:00+00:00", 0),
            ],
        )
    result = client.get("statistics/trend?start=2026-12-18&end=2026-12-19&growth=true")
    assert result.status_code == 200
    growth = result.json()["data"]["growth"]
    assert [(row["id"], row["current"], row["previous"]) for row in growth] == sorted(
        [(first, 5, 0), (second, 5, 0)]
    )


def test_single_site_statistics_periods_zero_baseline_hours_rank_and_removed(
    client, tmp_path, monkeypatch
) -> None:
    """Single-site statistics: today/7/30, zero baseline, 24h sum, tie rank and removed 404."""
    from app.services import management

    fixed = datetime(2026, 12, 18, 16, 30, tzinfo=UTC)  # 2026-12-19 00:30 Asia/Shanghai
    monkeypatch.setattr(management, "ranking_now", lambda: fixed)
    categories = client.get("catalog").json()["data"]["categories"]
    default = next(group["id"] for group in categories if group["builtin"])
    target = create_site(client, "https://site-stat.example.com", "target", default)
    other = create_site(client, "https://site-other.example.com", "other", default)
    zero = create_site(client, "https://site-zero.example.com", "zero", default)
    removed = create_site(client, "https://site-removed.example.com", "removed", default)
    db_path = tmp_path / "test.db"

    insert_hours(
        db_path,
        [
            (target, "2026-12-18T16:00:00+00:00", 4),
            (target, "2026-12-18T20:00:00+00:00", 6),
            (target, "2026-12-15T02:00:00+00:00", 5),
            (target, "2026-11-25T03:00:00+00:00", 9),
            (target, "2026-11-30T17:00:00+00:00", 7),
            (target, "2026-11-18T16:00:00+00:00", 50),
            (other, "2026-12-18T17:00:00+00:00", 99),
            (removed, "2026-12-18T18:00:00+00:00", 77),
        ],
    )
    with sqlite3.connect(db_path) as db:
        db.executemany(
            "UPDATE websites SET visit_count=?, last_visit=? WHERE id=?",
            [
                (10, "2026-12-19T00:30:00+00:00", target),
                (10, "2026-12-19T00:20:00+00:00", other),
                (0, "", zero),
            ],
        )
    target_response = client.get(f"statistics/websites/{target}")
    assert target_response.status_code == 200, target_response.text
    data = target_response.json()["data"]
    assert set(data) == {
        "id", "total", "last", "rank", "start", "end", "daily", "previous", "heat",
    }
    assert data["id"] == target
    assert data["start"] == "2026-11-20" and data["end"] == "2026-12-19"
    assert data["total"] == 10 and data["last"] == "2026-12-19T00:30:00+00:00"
    assert data["heat"][5][0] == 4 and data["heat"][5][4] == 6
    assert sum(sum(row) for row in data["heat"]) == sum(data["daily"]) == 31
    daily, previous = data["daily"], data["previous"]
    assert daily[-1] == 10 and daily[-2] == 0
    assert sum(daily[-1:]) == 10
    assert sum(daily[-7:]) == 15 and sum(previous[-7:]) == 50
    assert sum(previous) == 50
    assert daily[0:5] == [0] * 5 and daily[5] == 9

    other_response = client.get(f"statistics/websites/{other}").json()["data"]
    assert other_response["total"] == 10 and other_response["rank"] == 2
    assert data["rank"] == 1
    zero_response = client.get(f"statistics/websites/{zero}").json()["data"]
    assert zero_response["total"] == 0 and zero_response["last"] is None and zero_response["rank"] is None
    assert zero_response["daily"] == [0] * 30 and zero_response["previous"] == [0] * 30

    version = next(
        row["version"]
        for row in client.get("catalog?page_size=200").json()["data"]["items"]
        if row["id"] == removed
    )
    assert client.delete(f"websites/{removed}?version={version}", headers=headers()).status_code == 200
    assert client.get(f"statistics/websites/{removed}").status_code == 404
    missing = client.get(f"statistics/websites/{uuid4()}")
    assert missing.status_code == 404 and missing.json()["code"] == "WEBSITE_MISSING"
    assert client.get("statistics/websites/not-a-uuid").status_code == 422
    assert "traceback" not in missing.text.lower() and "sqlite" not in missing.text.lower()


def test_category_analysis_current_attribution_zero_fill_ties_and_period_validation(
    client, tmp_path, monkeypatch
) -> None:
    """Category analysis follows current category, zero-fills, ties and period validation."""
    from app.services import management

    fixed = datetime(2026, 12, 18, 16, 30, tzinfo=UTC)  # 2026-12-19 00:30 Asia/Shanghai
    monkeypatch.setattr(management, "ranking_now", lambda: fixed)
    groups = client.get("catalog").json()["data"]["categories"]
    default = next(group["id"] for group in groups if group["builtin"])
    dev = client.post("categories", json={"name": "DevCat"}, headers=headers()).json()["data"]["id"]
    admin = client.post("categories", json={"name": "AdminCat"}, headers=headers()).json()["data"]["id"]
    empty = client.post("categories", json={"name": "EmptyCat"}, headers=headers()).json()["data"]["id"]

    moved = create_site(client, "https://cat-moved.example.com", "moved", default)
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    moved_row = next(row for row in rows if row["id"] == moved)
    edit = client.put(
        f"websites/{moved}",
        json={
            "url": moved_row["url"],
            "name": moved_row["name"],
            "description": moved_row["description"],
            "owner": moved_row["owner"],
            "contact": moved_row["contact"],
            "category_id": dev,
            "version": moved_row["version"],
        },
        headers=headers(),
    )
    assert edit.status_code == 200, edit.text
    moved_row["version"] += 1
    edit = client.put(
        f"websites/{moved}",
        json={
            "url": moved_row["url"],
            "name": moved_row["name"],
            "description": moved_row["description"],
            "owner": moved_row["owner"],
            "contact": moved_row["contact"],
            "category_id": admin,
            "version": moved_row["version"],
        },
        headers=headers(),
    )
    assert edit.status_code == 200, edit.text

    a = create_site(client, "https://cat-a.example.com", "cat-a", dev)
    b = create_site(client, "https://cat-b.example.com", "cat-b", dev)
    c = create_site(client, "https://cat-c.example.com", "cat-c", dev)
    x = create_site(client, "https://cat-x.example.com", "cat-x", admin)
    y = create_site(client, "https://cat-y.example.com", "cat-y", admin)
    deleted = create_site(client, "https://cat-deleted.example.com", "deleted", dev)
    archived = create_site(client, "https://cat-archived.example.com", "archived", default)
    db_path = tmp_path / "test.db"

    insert_hours(
        db_path,
        [
            (moved, "2026-12-18T01:00:00+00:00", 10),
            (moved, "2026-12-16T01:00:00+00:00", 4),
            (a, "2026-12-18T02:00:00+00:00", 10),
            (b, "2026-12-18T03:00:00+00:00", 10),
            (c, "2026-12-19T04:00:00+00:00", 5),
            (x, "2026-12-18T05:00:00+00:00", 10),
            (y, "2026-12-19T06:00:00+00:00", 10),
            (a, "2026-12-16T02:00:00+00:00", 6),
            (b, "2026-12-16T03:00:00+00:00", 6),
            (x, "2026-12-16T04:00:00+00:00", 8),
            (deleted, "2026-12-18T07:00:00+00:00", 99),
        ],
    )
    with sqlite3.connect(db_path) as db:
        db.execute("INSERT INTO expired_sites(id) VALUES(?)", (archived,))
        db.execute(
            "INSERT INTO archived_visits(site_id,hour,visits) VALUES(?,?,?)",
            (archived, "2026-12-18T08:00:00+00:00", 88),
        )
        db.execute("DELETE FROM websites WHERE id=?", (archived,))
    deleted_version = next(
        row["version"]
        for row in client.get("catalog?page_size=200").json()["data"]["items"]
        if row["id"] == deleted
    )
    assert client.delete(
        f"websites/{deleted}?version={deleted_version}", headers=headers()
    ).status_code == 200

    response = client.get("statistics/categories?start=2026-12-18&end=2026-12-19")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["start"] == "2026-12-18" and data["end"] == "2026-12-19"
    items = {row["id"]: row for row in data["items"]}
    assert empty not in items and default not in items
    assert set(items) == {dev, admin}
    assert items[dev] == {"id": dev, "visits": 25, "previous": 12, "leader": a, "top": 10}
    assert items[admin] == {
        "id": admin,
        "visits": 30,
        "previous": 12,
        "leader": min(moved, x, y),
        "top": 10,
    }

    for group in (dev, admin, empty):
        trend = client.get(
            "statistics/trend?start=2026-12-18&end=2026-12-19&category=" + group
        )
        assert trend.status_code == 200
        values = trend.json()["data"]["daily"]
        assert len(values) == 2
        assert sum(values) == (items[group]["visits"] if group in items else 0)

    for query in (
        "start=2025-12-18&end=2026-12-19",
        "start=2026-12-19&end=2026-12-20",
        "start=2026-12-20&end=2026-12-19",
        "start=1969-12-31&end=2026-12-19",
    ):
        bad = client.get("statistics/categories?" + query)
        assert bad.status_code == 422 and bad.json()["code"] == "INVALID_PERIOD"
    assert client.get("statistics/categories?start=bad&end=2026-12-19").status_code == 422
    assert client.get("statistics/categories?start=2026-12-19").status_code == 422
    assert client.get("statistics/categories?start=2024-02-29&end=2024-02-29").json()["data"]["items"] == []
    assert client.get("statistics/categories?start=2026-12-19&end=2026-12-19").status_code == 200


def _uuid7_at(moment: datetime, suffix: int) -> str:
    """按毫秒时间生成与生产 UUID v7 同格式的主键，便于测试收录时间边界。"""
    timestamp = f"{int(moment.timestamp() * 1000):012x}"
    return f"{timestamp[:8]}-{timestamp[8:]}-7000-8000-{suffix:012x}"


def test_inactive_sites_threshold_boundaries_never_visited_trash_and_settings(
    client, tmp_path, monkeypatch
) -> None:
    """长期未访问按最后访问或从未访问的收录时间判定，排除回收站与未知主键。"""
    from app.services import management

    now = datetime(2026, 12, 19, 2, 30, tzinfo=UTC)
    monkeypatch.setattr(management, "ranking_now", lambda: now)
    default = client.get("catalog").json()["data"]["categories"][0]["id"]
    created: dict[str, str] = {}
    nine_days = now - timedelta(days=90)
    one_day = now - timedelta(days=1)
    identifiers = {
        "exact90": _uuid7_at(nine_days, 1),
        "over89": _uuid7_at(nine_days + timedelta(milliseconds=1), 2),
        "older": _uuid7_at(nine_days - timedelta(days=30), 3),
        "never_old": _uuid7_at(nine_days - timedelta(milliseconds=1), 4),
        "never_exact": _uuid7_at(nine_days, 5),
        "never_new": _uuid7_at(nine_days + timedelta(milliseconds=1), 6),
        "never_missing_last": _uuid7_at(nine_days, 7),
        "never_legacy_id": "00000000-0000-4000-8000-000000000008",
        "never_trashed": _uuid7_at(nine_days - timedelta(days=1), 9),
        "never_restore_old": _uuid7_at(nine_days - timedelta(days=2), 10),
        "trashed": _uuid7_at(nine_days - timedelta(days=30), 11),
        "exact1": _uuid7_at(one_day, 12),
    }
    # 生产目录通过新增接口生成 UUIDv7；这里按已知秒点创建后再替换主键，模拟历史录入时刻。
    for name, identifier in identifiers.items():
        created[name] = create_site(
            client, f"https://inactive-{name}.example.com", name, default
        )
    db_path = tmp_path / "test.db"
    exact90 = nine_days.isoformat()
    almost90 = (nine_days + timedelta(seconds=1)).isoformat()
    exact1 = one_day.isoformat()
    with sqlite3.connect(db_path) as db:
        # 先解除外键约束，统一替换为可控 UUIDv7 主键并保留关联分类和访问统计。
        db.execute("PRAGMA foreign_keys=OFF")
        for name, identifier in identifiers.items():
            db.execute(
                "UPDATE websites SET id=? WHERE id=?",
                (identifier, created[name]),
            )
        db.execute("PRAGMA foreign_keys=ON")
        db.executemany(
            "UPDATE websites SET visit_count=?, last_visit=? WHERE id=?",
            [
                (1, exact90, identifiers["exact90"]),
                (1, almost90, identifiers["over89"]),
                (3, "2026-01-01T00:00:00+00:00", identifiers["older"]),
                (1, "2026-01-02T00:00:00+00:00", identifiers["trashed"]),
                (1, exact1, identifiers["exact1"]),
            ],
        )
    deleted = client.delete(
        f"websites/{identifiers['trashed']}?version=1", headers=headers()
    )
    assert deleted.status_code == 200, deleted.text
    deleted_restorable = client.delete(
        f"websites/{identifiers['never_restore_old']}?version=1", headers=headers()
    )
    assert deleted_restorable.status_code == 200, deleted_restorable.text
    deleted_never = client.delete(
        f"websites/{identifiers['never_trashed']}?version=1", headers=headers()
    )
    assert deleted_never.status_code == 200, deleted_never.text
    restorable = next(
        item
        for item in client.get("catalog?page_size=200").json()["data"]["items"]
        if item["id"] == identifiers["never_restore_old"]
    )
    restored = client.post(
        f"recycle-bin/{identifiers['never_restore_old']}/restore",
        json={"version": restorable["version"]},
        headers=headers(),
    )
    assert restored.status_code == 200, restored.text
    assert restored.json()["data"]["id"] == identifiers["never_restore_old"]
    restored_row = next(
        item
        for item in client.get("catalog?page_size=200").json()["data"]["items"]
        if item["id"] == identifiers["never_restore_old"]
    )
    assert restored_row["deleted_at"] is None and restored_row["visit_count"] == 0

    report = client.get("statistics/inactive")
    assert report.status_code == 200, report.text
    data = report.json()["data"]
    assert data["version"] == 1 and data["days"] == 90
    assert set(data["ids"]) == {
        identifiers["older"],
        identifiers["exact90"],
        identifiers["never_old"],
        identifiers["never_exact"],
        identifiers["never_missing_last"],
        identifiers["never_restore_old"],
    }
    never_expect = {
        identifiers["never_old"],
        identifiers["never_exact"],
        identifiers["never_missing_last"],
        identifiers["never_restore_old"],
    }
    assert [identifier for identifier in data["ids"] if identifier in never_expect] == sorted(
        never_expect, key=lambda identifier: (identifier[:13], identifier)
    )
    for absent in (
        "over89",
        "never_new",
        "never_legacy_id",
        "never_trashed",
        "trashed",
    ):
        assert identifiers[absent] not in data["ids"], absent

    settings = client.get("settings").json()["data"]
    assert settings["settings"]["inactive_days"] == 90
    assert settings["defaults"]["inactive_days"] == 90
    saved = client.put(
        "settings",
        json={
            "version": settings["version"],
            "settings": {**settings["settings"], "inactive_days": 1},
        },
        headers=headers(),
    )
    assert saved.status_code == 200, saved.text
    changed = client.get("statistics/inactive").json()["data"]
    assert changed["version"] == 2 and changed["days"] == 1
    # 阈值改为 1 天后，稍晚于 90 天的站点同样进入清单，而不足 1 天的从未访问站仍排除。
    assert set(changed["ids"]) == {
        identifiers["older"],
        identifiers["exact90"],
        identifiers["over89"],
        identifiers["never_old"],
        identifiers["never_exact"],
        identifiers["never_new"],
        identifiers["never_missing_last"],
        identifiers["never_restore_old"],
        identifiers["exact1"],
    }
    assert len(changed["ids"]) == 9
    assert identifiers["never_legacy_id"] not in changed["ids"]
    assert identifiers["never_trashed"] not in changed["ids"]

    old_payload = {k: v for k, v in settings["settings"].items() if k != "inactive_days"}
    old_payload["name"] = "keep-threshold"
    old_saved = client.put(
        "settings",
        json={"version": 2, "settings": old_payload},
        headers=headers(),
    )
    assert old_saved.status_code == 200, old_saved.text
    preserved = client.get("statistics/inactive").json()["data"]
    assert preserved["days"] == 1 and preserved["version"] == 3

    for bad_days in (0, 3651):
        bad = client.put(
            "settings",
            json={
                "version": 3,
                "settings": {**old_payload, "inactive_days": bad_days},
            },
            headers=headers(),
        )
        assert bad.status_code == 422
    large = client.put(
        "settings",
        json={
            "version": 3,
            "settings": {**old_payload, "inactive_days": 3650},
        },
        headers=headers(),
    )
    assert large.status_code == 200, large.text
    assert client.get("statistics/inactive").json()["data"]["ids"] == []


def test_trend_hourly_cross_day_zero_fill_daily_sum_and_archived_filters(
    client, tmp_path, monkeypatch
) -> None:
    """hourly=true 仅按需返回北京时间跨日序列，与每日合计一致并含归档。"""
    from app.services import management

    fixed = datetime(2026, 12, 18, 16, 30, tzinfo=UTC)
    monkeypatch.setattr(management, "ranking_now", lambda: fixed)
    groups = client.get("catalog").json()["data"]["categories"]
    default = next(group["id"] for group in groups if group["builtin"])
    dev = client.post("categories", json={"name": "小时研发"}, headers=headers()).json()["data"]["id"]
    normal = create_site(client, "https://hourly.example.com", "小时", default)
    target = create_site(client, "https://hourly-dev.example.com", "研发小时", dev)
    archived = create_site(client, "https://hourly-archived.example.com", "归档", default)
    deleted = create_site(client, "https://hourly-deleted.example.com", "已删", dev)
    db_path = tmp_path / "test.db"
    insert_hours(
        db_path,
        [
            # 北京时间 12-17 23:00（上期），UTC 15:00
            (normal, "2026-12-17T15:00:00+00:00", 5),
            # 北京时间 12-18 00:00（本期首小时），UTC 12-17 16:00
            (normal, "2026-12-17T16:00:00+00:00", 7),
            # 12-18 23:00，UTC 15:00
            (target, "2026-12-18T15:00:00+00:00", 9),
            # 12-19 00:00，不得落入 12-18
            (target, "2026-12-18T16:00:00+00:00", 11),
            (deleted, "2026-12-17T16:00:00+00:00", 99),
        ],
    )
    with sqlite3.connect(db_path) as db:
        db.execute("INSERT INTO expired_sites(id) VALUES(?)", (archived,))
        db.execute(
            "INSERT INTO archived_visits(site_id,hour,visits) VALUES(?,?,?)",
            (archived, "2026-12-18T16:00:00+00:00", 13),  # 北京时间 12-19 00:00
        )
        db.execute("DELETE FROM websites WHERE id=?", (archived,))
    version = next(
        row["version"]
        for row in client.get("catalog?page_size=200").json()["data"]["items"]
        if row["id"] == deleted
    )
    assert client.delete(f"websites/{deleted}?version={version}", headers=headers()).status_code == 200

    default_trend = client.get("statistics/trend?start=2026-12-18&end=2026-12-19").json()["data"]
    assert "hourly" not in default_trend and "previous_hourly" not in default_trend
    hourly = client.get(
        "statistics/trend?start=2026-12-18&end=2026-12-19&hourly=true"
    ).json()["data"]
    assert len(hourly["hourly"]) == 48 and len(hourly["previous_hourly"]) == 48
    # 本期第 1 天 00:00 = 7 + 已删除 99 = 106；第 1 天 23:00 = 9；第 2 天 00:00 = 11 + 归档 13。
    assert hourly["hourly"][0] == 106 and hourly["hourly"][23] == 9 and hourly["hourly"][24] == 24
    assert sum(hourly["hourly"][:24]) == hourly["daily"][0] == 115
    assert sum(hourly["hourly"][24:]) == hourly["daily"][1] == 24
    assert sum(hourly["hourly"]) == sum(hourly["daily"]) == 139
    # 上期 12-16 至 12-17：最后一天 23:00（索引 47）= 5。
    assert hourly["previous_hourly"][47] == 5
    assert sum(hourly["previous_hourly"][:24]) == hourly["previous"][0] == 0
    assert sum(hourly["previous_hourly"][24:]) == hourly["previous"][1] == 5

    # 分类/单站只计当前正常网站，排除已删除与归档。
    dev_trend = client.get(
        f"statistics/trend?start=2026-12-18&end=2026-12-19&hourly=true&category={dev}"
    ).json()["data"]
    assert dev_trend["hourly"][23] == 9 and dev_trend["hourly"][24] == 11
    assert sum(dev_trend["hourly"]) == 20
    site_trend = client.get(
        f"statistics/trend?start=2026-12-18&end=2026-12-19&hourly=true&website={normal}"
    ).json()["data"]
    assert site_trend["hourly"][0] == 7 and sum(site_trend["hourly"]) == 7

    # 366 天返回 8784 个小时槽，零补齐且范围校验复用日趋势。
    leap = client.get(
        "statistics/trend?start=2024-01-01&end=2024-12-31&hourly=true"
    ).json()["data"]
    assert len(leap["hourly"]) == 366 * 24 == 8784
    assert len(leap["previous_hourly"]) == 8784
    assert client.get(
        "statistics/trend?start=2025-12-18&end=2026-12-19&hourly=true"
    ).status_code == 422


def test_all_history_start_archived_filters_hourly_limit_and_cursor_release(client, tmp_path, monkeypatch) -> None:
    """all_history 以实际首个访问日起算、空数据当天；跨 512 批读取后连接仍可用。"""
    from datetime import timedelta

    from sqlalchemy import text

    from app.core import database
    from app.repositories.statistics import hourly_totals
    from app.services import management

    monkeypatch.setattr(management, "ranking_now", lambda: datetime(2026, 12, 21, 4, 0, tzinfo=UTC))
    default = client.get("catalog").json()["data"]["categories"][0]["id"]
    dev = client.post("categories", json={"name": "历史研发"}, headers=headers()).json()["data"]["id"]
    active = create_site(client, "https://history-active.example.com", "历史在册", default)
    other = create_site(client, "https://history-dev.example.com", "历史研发站", dev)
    deleted = create_site(client, "https://history-deleted.example.com", "历史删除", dev)
    db_path = tmp_path / "test.db"
    rows: list[tuple[str, str, int]] = []
    start_utc = datetime(2024, 2, 29, 0, 0, tzinfo=UTC)
    expected_active = expected_other = expected_deleted = 0
    for index in range(540):
        stamp = (start_utc + timedelta(hours=index)).isoformat()
        rows.append((active, stamp, index % 7 + 1))
        expected_active += index % 7 + 1
        if index % 9 == 0:
            rows.append((other, stamp, 2))
            expected_other += 2
    # ? 530 ??????????????????????????????
    rows.append((deleted, (start_utc + timedelta(hours=530)).isoformat(), 41))
    expected_deleted = 41
    insert_hours(db_path, rows)
    with sqlite3.connect(db_path) as db:
        db.execute("UPDATE websites SET deleted_at='2026-12-20T00:00:00+00:00' WHERE id=?", (deleted,))
    result = client.get("statistics/trend?start=2026-01-01&end=2026-12-21&all_history=true").json()
    assert result["code"] == "SUCCESS", result
    data = result["data"]
    assert data["start"] == "2024-02-29" and data["end"] == "2026-12-21"
    expected_len = (datetime(2026, 12, 21).date() - datetime(2024, 2, 29).date()).days + 1
    assert len(data["daily"]) == expected_len == 1027 and len(data["previous"]) == 1027
    assert sum(data["daily"]) == expected_active + expected_other + expected_deleted
    assert sum(sum(week) for week in data["heat"]) == sum(data["daily"])
    # 分类与单站仅当前正常网站（归档/已删不计）。
    dev_data = client.get(f"statistics/trend?start=2026-01-01&end=2026-12-21&all_history=true&category={dev}").json()["data"]
    assert dev_data["start"] == "2024-02-29" and sum(dev_data["daily"]) == expected_other
    site_data = client.get(f"statistics/trend?start=2026-01-01&end=2026-12-21&all_history=true&website={active}").json()["data"]
    assert site_data["start"] == "2024-02-29" and sum(site_data["daily"]) == expected_active
    # growth：全部历史 + 增长排行仍按有效窗口返回列表；单站不返回 growth。
    growth_data = client.get("statistics/trend?start=2026-01-01&end=2026-12-21&all_history=true&growth=true").json()["data"]
    assert isinstance(growth_data["growth"], list) and "growth" not in site_data
    # 超过 366 天要求 hourly 时 422；366 天内（闰年）仍允许 8784 槽。
    too_wide = client.get("statistics/trend?start=2026-01-01&end=2026-12-21&all_history=true&hourly=true")
    assert too_wide.status_code == 422 and too_wide.json()["code"] == "INVALID_PERIOD"
    leap = client.get("statistics/trend?start=2024-01-01&end=2024-12-31&all_history=true&hourly=true").json()["data"]
    # ??????????????????????????? 2024-02-29????????????
    assert len(leap["hourly"]) == len(leap["previous_hourly"]) and len(leap["hourly"]) % 24 == 0 and len(leap["hourly"]) > 24
    # 空数据：起点回落为 end 当天，仅 1 项全零；hourly 允许 24 槽。
    empty_category = client.post("categories", json={"name": "空历史"}, headers=headers()).json()["data"]["id"]
    blank = client.get(f"statistics/trend?start=2026-01-01&end=2026-12-21&all_history=true&category={empty_category}").json()["data"]
    assert blank["start"] == "2026-12-21" and blank["daily"] == [0] and blank["previous"] == [0]
    blank_hourly = client.get(f"statistics/trend?start=2026-01-01&end=2026-12-21&all_history=true&hourly=true&category={empty_category}").json()["data"]
    assert len(blank_hourly["hourly"]) == 24 and set(blank_hourly["hourly"]) == {0}
    # 直接验证仓储分批游标：部分消费后 close，同一会话仍可查询并再次完整读取 540 小时。
    seen: list[str] = []

    async def stream_and_reuse() -> None:
        async with database.sessions() as db:
            stream = hourly_totals(db, "2024-02-28T16:00:00+00:00", (start_utc + timedelta(hours=552)).isoformat(), None, None)
            first = await stream.__anext__()
            seen.append(first[0])
            await stream.aclose()
            assert await db.scalar(text("SELECT 1")) == 1
            full = [item async for item in hourly_totals(db, "2024-02-28T16:00:00+00:00", (start_utc + timedelta(hours=552)).isoformat(), None, None)]
            assert len(full) == 540
            assert await db.scalar(text("SELECT 2")) == 2

    client.portal.call(stream_and_reuse)
    assert len(seen) == 1
    # 后续连接可以继续正常写入。
    assert client.post("categories", json={"name": "流式之后"}, headers=headers()).status_code == 201
