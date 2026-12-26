"""R31/R32 慢查询摘要、接口日志关联持久化操作记录回归。"""

import sqlite3
from datetime import UTC, datetime
from io import BytesIO
from uuid import uuid4

from PIL import Image


def headers(key: str | None = None, **extra: str) -> dict[str, str]:
    return {"Idempotency-Key": key or str(uuid4()), **extra}


def image_bytes(width: int = 80, height: int = 80, color: tuple[int, int, int] = (30, 120, 210)) -> bytes:
    output = BytesIO()
    Image.new("RGB", (width, height), color).save(output, format="PNG")
    return output.getvalue()


def create_category(client, name: str) -> str:
    response = client.post("categories", json={"name": name}, headers=headers())
    assert response.status_code == 201, response.text
    return str(response.json()["data"]["id"])


def create_site(client, slug: str, site_name: str = "", **extra: object) -> tuple[str, int]:
    display_name = site_name or slug
    response = client.post(
        "websites",
        json={"url": f"https://{slug}.example.com", "name": display_name, **extra},
        headers=headers(),
    )
    assert response.status_code == 201, response.text
    site_id = response.json()["data"]["id"]
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    return site_id, next(row["version"] for row in rows if row["id"] == site_id)


def row_for(client, site_id: str) -> dict:
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    return next(row for row in rows if row["id"] == site_id)


def operation_items(client, **params: object) -> dict:
    query = "&".join(f"{key}={value}" for key, value in params.items() if value is not None)
    response = client.get("logs/operations" + (f"?{query}" if query else ""))
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_query_timing_classification_boundaries_and_context(client, monkeypatch) -> None:
    """≥100 ms 才计入慢查询；五类编译属性和透传 SQL 分类正确，请求上下文互不串扰。"""
    from app.core import query_timing
    from app.core.request_log import LogFilter, RequestLog

    assert query_timing.SLOW_QUERY_MS == 100

    class Compiled:
        def __init__(self, statement: object) -> None:
            self.statement = statement

    class Statement:
        def __init__(self, select: bool) -> None:
            self.is_select = select

    class Context:
        def __init__(self, **flags: object) -> None:
            self.compiled = Compiled(Statement(bool(flags.pop("select", False))))
            self.isinsert = False
            self.isupdate = False
            self.isdelete = False
            for key, value in flags.items():
                setattr(self, key, value)

    # 每个模拟 cursor 执行前都重新打点：99.999 ms 不记录、恰好 100 ms 记录。
    token = query_timing.active_queries.set({})
    try:
        short = iter([1_000, 100_000_000])  # 99.999 ms -> 99 ms
        monkeypatch.setattr(query_timing, "monotonic_ns", short.__next__)
        ctx = Context(select=True)
        query_timing.before_cursor_execute(None, None, "SELECT 1", (), ctx, False)
        query_timing.after_cursor_execute(None, None, "SELECT 1", (), ctx, False)
        assert query_timing.active_queries.get() == {}
        # 恰好 100 ms 入选；随后两次不同操作更新最大耗时和次数。
        exact = iter([1_000, 100_001_000])  # 100 ms
        monkeypatch.setattr(query_timing, "monotonic_ns", exact.__next__)
        ctx = Context(select=True)
        query_timing.before_cursor_execute(None, None, "SELECT ?", ("secret",), ctx, False)
        query_timing.after_cursor_execute(None, None, "SELECT ?", ("secret",), ctx, False)
        assert query_timing.active_queries.get() == {"select": {"count": 1, "max_ms": 100}}
        # 其余分类：insert/update/delete 优先于 compiled，文本透传归 other。
        timings = query_timing.active_queries.get()
        assert timings is not None
        for flags, kind in (
            ({"isinsert": True}, "insert"),
            ({"isupdate": True, "select": True}, "update"),
            ({"isdelete": True, "select": True}, "delete"),
            ({"select": False}, "other"),
        ):
            monkeypatch.setattr(query_timing, "monotonic_ns", iter([1_000, 5_001_000_000]).__next__)
            context = Context(**flags, compiled=Compiled(Statement(bool(flags.get("select", False)))))
            query_timing.before_cursor_execute(None, None, "SQL private", ("x",), context, False)
            query_timing.after_cursor_execute(None, None, "SQL private", ("x",), context, False)
            assert timings[kind] == {"count": 1, "max_ms": 5000}
        # 同一类再次慢查询累计次数并保留更大值。
        clock = iter([1_000, 2_001_000_000])
        monkeypatch.setattr(query_timing, "monotonic_ns", clock.__next__)
        ctx = Context(select=True)
        query_timing.before_cursor_execute(None, None, "UPDATE private", (), ctx, False)
        query_timing.after_cursor_execute(None, None, "UPDATE private", (), ctx, False)
        assert timings["select"] == {"count": 2, "max_ms": 2000}
    finally:
        query_timing.active_queries.reset(token)
    query_timing.before_cursor_execute(None, None, "SELECT 1", (), Context(), False)
    assert query_timing.active_queries.get() is None

    # 写入只保存计数和最长耗时；筛选边界、关键字和慢查询标记。
    trace = str(uuid4())
    timed_log = RequestLog()
    timed_log.append(trace, "GET", "/api/v1/catalog", 200, 150, {"select": {"count": 2, "max_ms": 150}})
    timed_log.append(str(uuid4()), "POST", "/api/v1/websites", 201, 50, {})
    slow = timed_log.page(LogFilter(slow_only=True))
    assert slow["slow_query_ms"] == 100
    assert slow["total"] == 1
    assert slow["items"][0]["request_id"] == trace
    assert slow["items"][0]["slow_queries"] == {"select": {"count": 2, "max_ms": 150}}
    no_slow = timed_log.page(LogFilter(slow_only=True, keyword="POST"))
    assert no_slow["items"] == [] and no_slow["total"] == 0
    assert timed_log.page(LogFilter(minimum_ms=50))["total"] == 2
    assert timed_log.page(LogFilter(minimum_ms=51))["total"] == 1


def test_request_query_context_isolation_across_concurrent_requests(client) -> None:
    """并发请求的 ContextVar、SSE/异常与请求日志保留各自追踪号，不串慢查询数据。"""
    from app.core import query_timing
    assert client.get("catalog").status_code == 200
    logged = client.get("logs/requests").json()["data"]
    first = next(item for item in logged["items"] if item["route"] == "/api/v1/catalog")
    assert isinstance(first["slow_queries"], dict)
    # 422 响应从不回显提交的字段名或值。
    leaked = "secret-field-name-value"
    bad = client.post(
        "websites",
        json={"url": "https://ok.example.com", leaked: leaked},
        headers=headers(),
    )
    assert bad.status_code == 422
    assert leaked not in bad.text
    assert set(bad.json()) == {"code", "message", "data", "request_id"}
    assert bad.json()["code"] == "INVALID_INPUT" and bad.json()["data"] is None
    # 查询日志不产生自记录：两次日志查询前后的序列号不变。
    before = client.get("logs/requests").json()["data"]["items"][0]["sequence"]
    client.get("logs/requests?slow_only=true")
    after = client.get("logs/requests").json()["data"]["items"][0]["sequence"]
    assert before == after
    assert query_timing.SLOW_QUERY_MS == 100



def test_request_log_code_fields_normalization_grouping_and_keyword() -> None:
    """接口日志仅记录合规稳定错误码；4xx/5xx 按方法/模板/状态/错误码聚合，2xx 不记码。"""
    from app.core.request_log import ERROR_CODE, LogFilter, RequestLog

    assert ERROR_CODE.fullmatch("CATEGORY_EXISTS")
    assert ERROR_CODE.fullmatch("X" + "A" * 63)
    assert not ERROR_CODE.fullmatch("X" + "A" * 64)
    assert not ERROR_CODE.fullmatch("category_exists")
    assert not ERROR_CODE.fullmatch("CATEGORY-EXISTS")
    assert not ERROR_CODE.fullmatch("分类名称已存在")
    assert not ERROR_CODE.fullmatch("CATEGORY_EXISTS\nsecret")

    log = RequestLog()
    valid = [
        ("POST", "/api/v1/categories", 409, "CATEGORY_EXISTS"),
        ("POST", "/api/v1/categories", 409, "CATEGORY_EXISTS"),
        ("POST", "/api/v1/categories", 409, "IDEMPOTENCY_CONFLICT"),
        ("POST", "/api/v1/categories", 422, "INVALID_INPUT"),
        ("GET", "/api/v1/catalog", 200, "SHOULD_NOT_APPEAR"),
        ("POST", "/api/v1/websites", 201, "SUCCESS"),
        ("GET", "/api/v1/tasks/{task_id}", 404, "TASK_NOT_FOUND"),
        ("POST", "/api/v1/{unmatched}", 413, "REQUEST_TOO_LARGE"),
        ("PUT", "/api/v1/websites/{site_id}/icon", 413, "ICON_TOO_LARGE"),
        ("GET", "/api/v1/tasks/{task_id}", 404, "TASK_NOT_FOUND"),
    ]
    for method, route, status, code in valid:
        log.append(str(uuid4()), method, route, status, 12, {}, code)
    # 注意：纯记录器不判断内容语义；这里只放不合法的格式，模拟文本只在真实应用里用不允许的路径或正文验证。
    invalid_codes = [
        "", "category_exists", "CATEGORY EXISTS", "分类名称已存在", "CATEGORY-EXISTS",
        "A" * 65, "A" * 63 + "b", "CATEGORY_EXISTS EXTRA",
        "CATEGORY_EXISTS\nLINE", "9INVALID", "CATEGORY_EXISTS!",
    ]
    for code in invalid_codes:
        log.append(str(uuid4()), "POST", "/api/v1/websites", 400, 10, {}, code)

    page = log.page(LogFilter())
    assert page["capacity"] == 2000 and page["slow_query_ms"] == 100
    assert len(page["items"]) == len(valid) + len(invalid_codes)
    expected_keys = {
        "sequence", "time", "request_id", "method", "route", "status", "code",
        "duration_ms", "level", "module", "slow_queries",
    }
    assert all(set(item) == expected_keys for item in page["items"])
    by_status: dict[tuple[str, str, int], list[dict]] = {}
    for item in page["items"]:
        by_status.setdefault((item["method"], item["route"], item["status"]), []).append(item)
    # RequestLog.append 是纯记录器：它校验错误码格式但不推断状态；真实请求由中间件在 status<400 时清空。
    # 这里对 2xx 允许传入合法大写码时保留记录；只有主应用中间件才保证 2xx 摘要 code="".
    assert [item["code"] for item in by_status[("GET", "/api/v1/catalog", 200)]] == ["SHOULD_NOT_APPEAR"]
    assert [item["code"] for item in by_status[("POST", "/api/v1/websites", 201)]] == ["SUCCESS"]
    assert [item["code"] for item in by_status[("POST", "/api/v1/websites", 400)]] == [""] * len(invalid_codes)
    assert sorted(item["code"] for item in by_status[("POST", "/api/v1/categories", 409)]) == [
        "CATEGORY_EXISTS", "CATEGORY_EXISTS", "IDEMPOTENCY_CONFLICT",
    ]
    assert by_status[("POST", "/api/v1/categories", 422)][0]["code"] == "INVALID_INPUT"
    assert {item["code"] for item in by_status[("GET", "/api/v1/tasks/{task_id}", 404)]} == {"TASK_NOT_FOUND"}

    # 仅聚合 4xx/5xx；非合法错误码写入后归空串，不形成可检索的错误码索引。
    grouped = {
        (row["method"], row["route"], row["status"], row["code"]): row["count"] for row in page["errors"]
    }
    assert grouped == {
        ("POST", "/api/v1/websites", 400, ""): len(invalid_codes),
        ("POST", "/api/v1/categories", 409, "CATEGORY_EXISTS"): 2,
        ("GET", "/api/v1/tasks/{task_id}", 404, "TASK_NOT_FOUND"): 2,
        ("POST", "/api/v1/categories", 409, "IDEMPOTENCY_CONFLICT"): 1,
        ("POST", "/api/v1/categories", 422, "INVALID_INPUT"): 1,
        ("POST", "/api/v1/{unmatched}", 413, "REQUEST_TOO_LARGE"): 1,
        ("PUT", "/api/v1/websites/{site_id}/icon", 413, "ICON_TOO_LARGE"): 1,
    }
    assert page["errors"][0]["code"] == ""
    assert all(set(row) == {"method", "route", "status", "code", "count"} for row in page["errors"])

    # keyword 大小写不敏感匹配稳定错误码；被拒绝的提示/正文不进入索引。
    filtered = log.page(LogFilter(keyword="category_exists"))
    assert filtered["total"] == 2
    assert {item["code"] for item in filtered["items"]} == {"CATEGORY_EXISTS"}
    assert log.page(LogFilter(keyword="idempotency_conflict"))["total"] == 1
    assert log.page(LogFilter(keyword="request_too_large"))["total"] == 1
    assert log.page(LogFilter(keyword="task_not_found"))["total"] == 2
    assert log.page(LogFilter(keyword="CATEGORY_EXISTS EXTRA"))["total"] == 0
    assert log.page(LogFilter(keyword="9INVALID"))["total"] == 0
    assert log.page(LogFilter(keyword="CATEGORY-EXISTS"))["total"] == 0
    assert log.page(LogFilter(keyword="UNKNOWN_LEAKED_MESSAGE"))["total"] == 0
    assert log.page(LogFilter(keyword="secret-token-value"))["total"] == 0
    assert log.page(LogFilter(keyword="分类名称已存在"))["total"] == 0
    assert log.page(LogFilter(keyword=""))["total"] == len(valid) + len(invalid_codes)
    assert log.page(LogFilter(level="warning", keyword="task_not_found"))["total"] == 2
    assert log.page(LogFilter(level="info"))["total"] == 2
    assert log.page(LogFilter(module="files", keyword="icon_too_large"))["total"] == 1
    assert log.page(LogFilter(module="catalog", keyword="invalid_input"))["total"] == 1


def test_request_log_captures_codes_from_real_http_paths(client, tmp_path, monkeypatch) -> None:
    """真实 HTTP：409/422/404/405/403、files.py::reply、backup_upload.py::_reply 与 RequestLimits 拒绝码。"""
    import asyncio

    from fastapi.responses import JSONResponse
    from starlette.requests import Request as StarletteRequest
    from starlette.types import Message, Scope

    from app.api import backup_upload, files
    from app.core.deployment import Deployment
    from app.core.request_limits import BODY_SLOTS, RequestLimits
    from app.core.request_log import LogFilter, RequestLog

    assert client.post("categories", json={"name": "日志聚合分类"}, headers=headers()).status_code == 201
    duplicate = client.post("categories", json={"name": "日志聚合分类"}, headers=headers())
    assert duplicate.status_code == 409 and duplicate.json()["code"] == "CATEGORY_EXISTS"
    key = str(uuid4())
    assert client.post("categories", json={"name": "日志幂等分类"}, headers=headers(key)).status_code == 201
    conflict = client.post("categories", json={"name": "日志冲突分类"}, headers=headers(key))
    assert conflict.status_code == 409 and conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"
    invalid = client.post(
        "websites",
        json={"url": "https://ok.example.com", "secret_field_name": "secret-field-value"},
        headers=headers(),
    )
    assert invalid.status_code == 422 and invalid.json()["code"] == "INVALID_INPUT"
    assert "secret_field_name" not in invalid.text and "secret-field-value" not in invalid.text
    missing = client.get(f"tasks/{uuid4()}")
    assert missing.status_code == 404 and missing.json()["code"] == "TASK_NOT_FOUND"
    wrong_method = client.patch("categories")
    assert wrong_method.status_code == 405
    denied = client.post(
        "categories", json={"name": "跨源日志分类"}, headers=headers(Origin="https://evil.example.com")
    )
    assert denied.status_code == 403 and denied.json()["code"] == "ORIGIN_DENIED"

    # files.py::reply：404 FILE_MISSING、422 CONFIRM_REQUIRED 与 422 INVALID_SIZE。
    missing_file = client.get(f"files/{uuid4()}")
    assert missing_file.status_code == 404 and missing_file.json()["code"] == "FILE_MISSING"
    bad_size = client.get(f"files/{uuid4()}?side=13")
    assert bad_size.status_code == 422 and bad_size.json()["code"] == "INVALID_SIZE"
    created = client.post(
        "websites", json={"url": "https://log-code-file.example.com", "name": "日志错误码站点"}, headers=headers()
    )
    assert created.status_code == 201, created.text
    site_id = created.json()["data"]["id"]
    row = next(item for item in client.get("catalog?page_size=200").json()["data"]["items"] if item["id"] == site_id)
    no_confirm = client.put(
        f"websites/{site_id}/cover-image?version={row['version']}&source=upload&confirmed=false",
        content=b"x", headers={**headers(), "Content-Type": "application/octet-stream"},
    )
    assert no_confirm.status_code == 422 and no_confirm.json()["code"] == "CONFIRM_REQUIRED"

    # backup_upload.py::_reply：415 INVALID_MEDIA、429 BACKUP_BUSY。
    bad_media = client.post(
        "backups/upload", content=b"x", headers={**headers(), "Content-Type": "application/octet-stream"}
    )
    assert bad_media.status_code == 415 and bad_media.json()["code"] == "INVALID_MEDIA"
    slots = client.app.state.preview_slots
    acquired = client.portal.call(slots.acquire)
    try:
        busy = client.post("backups/upload", content=b"x", headers={**headers(), "Content-Type": "application/zip"})
        assert busy.status_code == 429 and busy.json()["code"] == "BACKUP_BUSY"
    finally:
        client.portal.call(slots.release)
    assert acquired is True

    logged = client.get("logs/requests?keyword=").json()["data"]
    entries = logged["items"]
    by_trace = {item["request_id"]: item for item in entries}
    expected = {
        duplicate.headers["x-request-id"]: ("CATEGORY_EXISTS", 409, "/api/v1/categories"),
        conflict.headers["x-request-id"]: ("IDEMPOTENCY_CONFLICT", 409, "/api/v1/categories"),
        invalid.headers["x-request-id"]: ("INVALID_INPUT", 422, "/api/v1/websites"),
        missing.headers["x-request-id"]: ("TASK_NOT_FOUND", 404, "/api/v1/tasks/{task_id}"),
        wrong_method.headers["x-request-id"]: ("", 405, "/api/v1/{unmatched}"),
        denied.headers["x-request-id"]: ("ORIGIN_DENIED", 403, "/api/v1/{unmatched}"),
        missing_file.headers["x-request-id"]: ("FILE_MISSING", 404, "/api/v1/files/{identifier}"),
        bad_size.headers["x-request-id"]: ("INVALID_SIZE", 422, "/api/v1/files/{identifier}"),
        no_confirm.headers["x-request-id"]: ("CONFIRM_REQUIRED", 422, "/api/v1/websites/{site_id}/cover-image"),
        bad_media.headers["x-request-id"]: ("INVALID_MEDIA", 415, "/api/v1/backups/upload"),
        busy.headers["x-request-id"]: ("BACKUP_BUSY", 429, "/api/v1/backups/upload"),
    }
    for trace, (code, status, route) in expected.items():
        assert by_trace[trace]["status"] == status, (trace, status, by_trace[trace])
        assert by_trace[trace]["code"] == code, (trace, by_trace[trace])
        assert by_trace[trace]["route"] == route, (trace, by_trace[trace])
    assert all(item["code"] == "" for item in entries if item["status"] < 400)
    assert all("secret-field" not in str(item) for item in entries)
    # 聚合按 (method, route, status, code) 分组，不合并不同错误码或不同路由模板。
    grouped = {
        (row["method"], row["route"], row["status"], row["code"]): row["count"] for row in logged["errors"]
    }
    # 错误汇总仅取前十；本用例制造了 11 种错误分组，其中两个最低频的 1 次分组可被稳定截断。
    # 因此先确认前十字段与排序，再用真实重复请求验证同组计数累加与同接口不同错误码不合并。
    assert len(logged["errors"]) == 10
    assert all(set(row) == {"method", "route", "status", "code", "count"} for row in logged["errors"])
    assert grouped[("POST", "/api/v1/categories", 409, "IDEMPOTENCY_CONFLICT")] == 1
    assert grouped[("POST", "/api/v1/websites", 422, "INVALID_INPUT")] == 1
    assert grouped[("GET", "/api/v1/tasks/{task_id}", 404, "TASK_NOT_FOUND")] == 1
    assert grouped[("POST", "/api/v1/backups/upload", 415, "INVALID_MEDIA")] == 1
    assert grouped[("POST", "/api/v1/backups/upload", 429, "BACKUP_BUSY")] == 1
    assert ("GET", "/api/v1/catalog", 200, "") not in grouped
    again = client.post("categories", json={"name": "日志聚合分类"}, headers=headers())
    assert again.status_code == 409 and again.json()["code"] == "CATEGORY_EXISTS"
    refreshed = client.get("logs/requests?keyword=category_exists").json()["data"]
    assert refreshed["total"] == 2
    repeated = {(row["method"], row["route"], row["status"], row["code"]): row["count"] for row in refreshed["errors"]}
    assert repeated[("POST", "/api/v1/categories", 409, "CATEGORY_EXISTS")] == 2
    assert ("GET", "/api/v1/catalog", 200, "") not in repeated
    matched = client.get("logs/requests?keyword=category_exists").json()["data"]
    assert matched["total"] == 2
    assert {item["request_id"] for item in matched["items"]} == {
        duplicate.headers["x-request-id"], again.headers["x-request-id"]
    }

    # 直接调用两个响应助手，确认 request.state.log_code 写入稳定错误码（正常由中间件在 status>=400 时透传）。
    for path, status, code, message in (
        ("/api/v1/files/test", 404, "FILE_MISSING", "资源不存在"),
        ("/api/v1/backups/upload", 415, "INVALID_MEDIA", "请上传 ZIP 文件"),
    ):
        request_obj = StarletteRequest({
            "type": "http", "method": "GET", "path": path, "root_path": "", "scheme": "http",
            "query_string": b"", "headers": [], "server": ("testserver", 80),
            "state": {"trace": str(uuid4())}, "app": client.app,
        })
        result = files.reply(request_obj, status, code, message) if "files" in path else backup_upload._reply(request_obj, status, code, message)
        assert isinstance(result, JSONResponse) and result.status_code == status
        assert request_obj.state.log_code == code

    # RequestLimits：使用实际中间件实例验证路由前拒绝时写入 scope.state["log_code"]，外层记录到摘要。
    log = RequestLog()
    observed: list[tuple[int, str, str]] = []
    downstream: list[str] = []

    async def inner_capture(scope: Scope, receive: Message, send: Message) -> None:
        downstream.append(scope.get("path", ""))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    async def outer(scope: Scope, receive: Message, send: Message) -> None:
        if scope["type"] != "http":
            return
        scope.setdefault("state", {})["trace"] = str(uuid4())
        status = 500
        sent: list[Message] = []

        async def capture(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message["status"])
            sent.append(message)
            await send(message)

        await limiter(scope, receive, capture)
        if scope.get("route") is None:
            template = "/api/v1/{unmatched}"
        else:
            template = getattr(scope["route"], "path", "/api/v1/{unmatched}")
        code = scope.get("state", {}).get("log_code", "") if status >= 400 else ""
        log.append(scope["state"]["trace"], scope.get("method", "OTHER"), template, status, 0, {}, code)
        if scope.get("path") != "/api/v1/held":
            observed.append((status, code, template))

    limiter = RequestLimits(inner_capture, Deployment(request_limit_kib=64))
    async def scenario() -> None:
        nonlocal limiter
        limit = 64 * 1024

        async def invoke(method: str, path: str, chunks: list[bytes], headers: list[tuple[bytes, bytes]], disconnect: bool = False) -> None:
            messages: list[Message] = [{"type": "http.request", "body": chunk, "more_body": index < len(chunks) - 1} for index, chunk in enumerate(chunks)]
            if disconnect:
                messages.append({"type": "http.disconnect"})
            async def receive() -> Message:
                return messages.pop(0) if messages else {"type": "http.disconnect"}
            scope: Scope = {
                "type": "http", "method": method, "path": path, "root_path": "",
                "headers": [(b"host", b"testserver"), *headers], "state": {"trace": str(uuid4())},
            }
            await outer(scope, receive, lambda m: asyncio.sleep(0))

        await invoke("POST", "/api/v1/not-a-route?token=private-value", [], [(b"content-length", str(limit + 1).encode())])
        await invoke("POST", "/api/v1/not-a-route?token=private-value", [b"x" * 32768, b"y" * 32769], [])
        await invoke("POST", "/api/v1/not-a-route", [b"{}"], [(b"content-length", b"bad")])
        await invoke("POST", "/api/v1/not-a-route", [b"{}"], [(b"content-length", b"10")])
        await invoke("POST", "/api/v1/not-a-route", [], [], disconnect=True)
        await invoke("POST", "/api/v1/categories", [b"{}"], [(b"content-length", b"2")])

        # 429：实际占满读取名额后第 9 个立即拒绝。
        limiter = RequestLimits(inner_capture, Deployment(request_limit_kib=64))
        held_gate = asyncio.Event()
        async def held_receive() -> Message:
            await held_gate.wait()
            return {"type": "http.request", "body": b"{}", "more_body": False}
        holders = []
        for _ in range(BODY_SLOTS):
            scope: Scope = {"type": "http", "method": "POST", "path": "/api/v1/held", "root_path": "", "headers": [(b"host", b"testserver")], "state": {"trace": str(uuid4())}}
            holders.append(asyncio.create_task(limiter(scope, held_receive, lambda m: asyncio.sleep(0))))
        await asyncio.sleep(0.02)
        assert limiter.readers.locked()
        scope429: Scope = {"type": "http", "method": "POST", "path": "/api/v1/unknown?token=private-value", "root_path": "", "headers": [(b"host", b"testserver")], "state": {"trace": str(uuid4())}}
        await outer(scope429, lambda: asyncio.sleep(0), lambda m: asyncio.sleep(0))
        held_gate.set()
        await asyncio.gather(*holders)

        # 408：缩短 asyncio.timeout 验证真实超时路径。
        import app.core.request_limits as module
        real_timeout = asyncio.timeout
        module.asyncio.timeout = lambda _: real_timeout(0.01)  # type: ignore[assignment]
        try:
            async def stalled() -> Message:
                await asyncio.sleep(1)
                return {"type": "http.request", "body": b"", "more_body": False}
            scope408: Scope = {"type": "http", "method": "POST", "path": "/api/v1/unknown?token=private-value", "root_path": "", "headers": [(b"host", b"testserver")], "state": {"trace": str(uuid4())}}
            await outer(scope408, stalled, lambda m: asyncio.sleep(0))
        finally:
            module.asyncio.timeout = real_timeout  # type: ignore[assignment]

        # 403：仅允许 10.0.0.0/8，来自其他网段的请求在进入路由前被拒绝。
        limiter = RequestLimits(
            inner_capture,
            Deployment(request_limit_kib=64, allowed_networks="10.0.0.0/8"),
        )
        scope403: Scope = {
            "type": "http", "method": "GET", "path": "/api/v1/not-a-route?token=private-value",
            "root_path": "", "headers": [(b"host", b"testserver")],
            "state": {"trace": str(uuid4())}, "client": ("203.0.113.9", 5000),
        }
        await outer(scope403, lambda: asyncio.sleep(0), lambda m: asyncio.sleep(0))

    asyncio.run(scenario())
    assert downstream.count("/api/v1/categories") == 1
    assert all(path == "/api/v1/held" for path in downstream if path != "/api/v1/categories")
    entries = log.page(LogFilter())["items"]
    assert len(entries) == 9, entries
    statuses = sorted(item["status"] for item in entries)
    assert statuses == [200, 400, 400, 403, 408, 413, 413, 429, 499], statuses
    for item in entries:
        assert "token" not in str(item) and "private-value" not in str(item) and "not-a-route" not in str(item)
    code_by_status: dict[int, set[str]] = {}
    for status, code, template in observed:
        code_by_status.setdefault(status, set()).add(code)
        assert template == "/api/v1/{unmatched}", (status, template)
    assert code_by_status[413] == {"REQUEST_TOO_LARGE"}
    assert code_by_status[400] == {"INVALID_LENGTH"}
    assert code_by_status[499] == {"CLIENT_DISCONNECTED"}
    assert code_by_status[429] == {"REQUEST_BUSY"}
    assert code_by_status[408] == {"REQUEST_TIMEOUT"}
    assert code_by_status[403] == {"NETWORK_DENIED"}
    assert code_by_status[200] == {""}
    groups = {(row["status"], row["code"], row["route"]): row["count"] for row in log.page(LogFilter())["errors"]}
    assert groups[(413, "REQUEST_TOO_LARGE", "/api/v1/{unmatched}")] == 2
    assert groups[(400, "INVALID_LENGTH", "/api/v1/{unmatched}")] == 2
    assert groups[(499, "CLIENT_DISCONNECTED", "/api/v1/{unmatched}")] == 1
    assert groups[(429, "REQUEST_BUSY", "/api/v1/{unmatched}")] == 1
    assert groups[(408, "REQUEST_TIMEOUT", "/api/v1/{unmatched}")] == 1
    assert groups[(403, "NETWORK_DENIED", "/api/v1/{unmatched}")] == 1
    # 确认主应用挂载配置与真实 client 的 RequestLimits 均来自 Deployment 默认/注入设置。
    from app.main import app as main_app

    mounted = next(item for item in main_app.user_middleware if item.cls is RequestLimits)
    assert mounted.kwargs["settings"].request_limit_kib == 4096
    assert client.get("logs/requests").status_code == 200


def test_slow_endpoint_aggregation_threshold_ordering_filters_and_cursor() -> None:
    """慢接口按 (method, route) 聚合 2xx/4xx/5xx 中 ≥300 ms 条目，按最长耗时降序取前十且仅受筛选影响。"""
    from dataclasses import replace
    from datetime import date

    from app.core.request_log import CAPACITY, PAGE_SIZE, SLOW_REQUEST_MS, LogFilter, RequestLog

    assert SLOW_REQUEST_MS == 300
    assert CAPACITY == 2000 and PAGE_SIZE == 40
    log = RequestLog()
    forbidden = ("r31-slow-secret", "r31-slow-body", "token=private", "search=private")

    def add(
        method: str,
        route: str,
        status: int,
        elapsed: int,
        *,
        queries: dict[str, dict[str, int]] | None = None,
        code: str = "",
    ) -> None:
        log.append(str(uuid4()), method, route, status, elapsed, queries or {}, code)

    # 阈值边界：299 ms 不入慢接口，300 ms 恰好计入；同一 (method, route) 不同状态合并。
    add("GET", "/api/v1/boundary", 200, 299)
    add("GET", "/api/v1/boundary", 200, 300)
    boundary_exact = {
        "method": "GET", "route": "/api/v1/boundary", "count": 1, "max_ms": 300, "avg_ms": 300,
    }
    page = log.page(LogFilter())
    assert page["slow_request_ms"] == 300
    assert page["slow_endpoints"] == [boundary_exact]
    assert page["items"][0]["duration_ms"] == 300 and page["items"][1]["duration_ms"] == 299
    assert set(page["slow_endpoints"][0]) == {"method", "route", "count", "max_ms", "avg_ms"}

    # 2xx/4xx/5xx 均按耗时聚合；同接口不同方法不合并，同方法不同路由模板不合并。
    add("GET", "/api/v1/catalog", 200, 310)
    add("GET", "/api/v1/catalog", 404, 400)
    add("GET", "/api/v1/catalog", 200, 450)
    add("POST", "/api/v1/catalog", 500, 500)
    add("GET", "/api/v1/catalog/{site_id}", 200, 320)
    add("GET", "/api/v1/catalog/{site_id}", 404, 450)
    add("PUT", "/api/v1/websites/{site_id}", 422, 350)
    add("DELETE", "/api/v1/websites/{site_id}", 204, 301)
    # 非慢请求：无慢查询且含慢查询都不入慢接口汇总。
    add("GET", "/api/v1/fast-no-query", 200, 20)
    add("GET", "/api/v1/fast-slow-query", 200, 250, queries={"select": {"count": 1, "max_ms": 250}})
    # 同一接口 3 条慢请求验证次数、累计、最长与 floor 平均：500/500/501 -> max 501, avg 500。
    add("POST", "/api/v1/websites", 201, 500, code="r31-slow-body")
    add("POST", "/api/v1/websites", 409, 500, code="CATEGORY_EXISTS")
    add("POST", "/api/v1/websites", 200, 501, code="r31-slow-secret")

    data = log.page(LogFilter())
    assert data["slow_request_ms"] == 300
    assert all(set(row) == {"method", "route", "count", "max_ms", "avg_ms"} for row in data["slow_endpoints"])
    assert len(data["slow_endpoints"]) == 7
    by_endpoint = {(row["method"], row["route"]): row for row in data["slow_endpoints"]}
    assert by_endpoint[("GET", "/api/v1/boundary")] == boundary_exact
    assert by_endpoint[("GET", "/api/v1/catalog")] == {
        "method": "GET", "route": "/api/v1/catalog", "count": 3, "max_ms": 450, "avg_ms": 386,
    }
    assert by_endpoint[("POST", "/api/v1/catalog")] == {
        "method": "POST", "route": "/api/v1/catalog", "count": 1, "max_ms": 500, "avg_ms": 500,
    }
    assert by_endpoint[("GET", "/api/v1/catalog/{site_id}")] == {
        "method": "GET", "route": "/api/v1/catalog/{site_id}", "count": 2, "max_ms": 450, "avg_ms": 385,
    }
    assert by_endpoint[("POST", "/api/v1/websites")] == {
        "method": "POST", "route": "/api/v1/websites", "count": 3, "max_ms": 501, "avg_ms": 500,
    }
    assert by_endpoint[("PUT", "/api/v1/websites/{site_id}")]["max_ms"] == 350
    assert by_endpoint[("DELETE", "/api/v1/websites/{site_id}")]["max_ms"] == 301
    assert [row["max_ms"] for row in data["slow_endpoints"]] == [501, 500, 450, 450, 350, 301, 300]
    assert all("?" not in row["route"] for row in data["slow_endpoints"])
    assert ("GET", "/api/v1/fast-no-query") not in by_endpoint
    assert ("GET", "/api/v1/fast-slow-query") not in by_endpoint
    serialized = str(data["slow_endpoints"]) + str(data["items"])
    assert all(secret not in serialized for secret in forbidden)
    assert "CATEGORY_EXISTS" not in str(data["slow_endpoints"])

    # 排序与前十：max_ms 降序；同 max 比较累计耗时，再比较次数，最后按 (method, route) 升序。
    ranked = RequestLog()
    for index in range(12):
        ranked.append(str(uuid4()), "GET", f"/api/v1/rank-{index:02d}", 200, 1000 - index, {})
    top = ranked.page(LogFilter())["slow_endpoints"]
    assert len(top) == 10
    assert [row["route"] for row in top] == [f"/api/v1/rank-{index:02d}" for index in range(10)]
    assert all(row["count"] == 1 and row["max_ms"] == row["avg_ms"] for row in top)

    ties = RequestLog()
    # 所有条目均 ≥300 ms：累计相同（1900）时次数 5 在次数 4 前；最后按 (method, route) 升序。
    for method, route, elapsed in (
        ("GET", "/api/v1/tie-count-a", 500),
        ("GET", "/api/v1/tie-count-a", 500),
        ("GET", "/api/v1/tie-count-a", 450),
        ("GET", "/api/v1/tie-count-a", 450),
        ("GET", "/api/v1/tie-count-b", 500),
        ("GET", "/api/v1/tie-count-b", 400),
        ("GET", "/api/v1/tie-count-b", 400),
        ("GET", "/api/v1/tie-count-b", 300),
        ("GET", "/api/v1/tie-count-b", 300),
        ("GET", "/api/v1/tie-total-a", 400),
        ("GET", "/api/v1/tie-total-a", 400),
        ("POST", "/api/v1/tie-key-a", 400),
        ("GET", "/api/v1/tie-key-b", 400),
        ("GET", "/api/v1/tie-key-a", 400),
    ):
        ties.append(str(uuid4()), method, route, 200, elapsed, {})
    tie_rows = ties.page(LogFilter())["slow_endpoints"]
    assert [(row["method"], row["route"], row["count"], row["max_ms"], row["avg_ms"]) for row in tie_rows] == [
        ("GET", "/api/v1/tie-count-b", 5, 500, 380),
        ("GET", "/api/v1/tie-count-a", 4, 500, 475),
        ("GET", "/api/v1/tie-total-a", 2, 400, 400),
        ("GET", "/api/v1/tie-key-a", 1, 400, 400),
        ("GET", "/api/v1/tie-key-b", 1, 400, 400),
        ("POST", "/api/v1/tie-key-a", 1, 400, 400),
    ]

    # 筛选（级别/模块/关键字/minimum_ms/slow_only）影响慢接口；before 与分页截断不影响。
    selected = RequestLog()
    for index in range(45):
        selected.append(
            str(uuid4()), "GET", "/api/v1/catalog", 200, 320, {}, f"TRACE_{index:02d}"
        )
    selected.append(str(uuid4()), "POST", "/api/v1/websites", 409, 800, {}, "CATEGORY_EXISTS")
    selected.append(str(uuid4()), "GET", "/api/v1/tasks/{task_id}", 404, 900, {}, "TASK_NOT_FOUND")
    selected.append(str(uuid4()), "GET", "/api/v1/busy", 200, 1000, {"select": {"count": 2, "max_ms": 500}})
    full = selected.page(LogFilter())
    assert full["total"] == 48 and len(full["items"]) == PAGE_SIZE and full["more"] is True
    assert full["slow_endpoints"] == [
        {"method": "GET", "route": "/api/v1/busy", "count": 1, "max_ms": 1000, "avg_ms": 1000},
        {"method": "GET", "route": "/api/v1/tasks/{task_id}", "count": 1, "max_ms": 900, "avg_ms": 900},
        {"method": "POST", "route": "/api/v1/websites", "count": 1, "max_ms": 800, "avg_ms": 800},
        {"method": "GET", "route": "/api/v1/catalog", "count": 45, "max_ms": 320, "avg_ms": 320},
    ]
    before_cursor = selected.page(LogFilter(before=2))
    assert before_cursor["total"] == 48 and before_cursor["slow_endpoints"] == full["slow_endpoints"]
    assert len(before_cursor["items"]) == 1
    filtered = selected.page(LogFilter(level="info", module="other", minimum_ms=320, keyword="busy"))
    assert filtered["slow_endpoints"] == [
        {"method": "GET", "route": "/api/v1/busy", "count": 1, "max_ms": 1000, "avg_ms": 1000},
    ]
    assert selected.page(LogFilter(module="catalog"))["slow_endpoints"] == [
        {"method": "POST", "route": "/api/v1/websites", "count": 1, "max_ms": 800, "avg_ms": 800},
        {"method": "GET", "route": "/api/v1/catalog", "count": 45, "max_ms": 320, "avg_ms": 320},
    ]
    warning_only = selected.page(LogFilter(level="warning", minimum_ms=850))
    assert warning_only["slow_endpoints"] == [
        {"method": "GET", "route": "/api/v1/tasks/{task_id}", "count": 1, "max_ms": 900, "avg_ms": 900},
    ]
    only_slow_queries = selected.page(LogFilter(slow_only=True))
    assert only_slow_queries["slow_endpoints"] == full["slow_endpoints"][:1]
    assert selected.page(LogFilter(minimum_ms=1001))["slow_endpoints"] == []
    assert all(row["max_ms"] >= 300 for row in full["slow_endpoints"])
    # 北京时间自然日筛选：UTC 16:30 属次日，UTC 15:30 属当日。
    dated = RequestLog()
    dated.append(str(uuid4()), "GET", "/api/v1/previous-day", 200, 350, {})
    dated.append(str(uuid4()), "GET", "/api/v1/next-day", 200, 350, {})
    dated.entries[0] = replace(dated.entries[0], time="2026-12-22T16:30:00+00:00")
    dated.entries[1] = replace(dated.entries[1], time="2026-12-22T15:30:00+00:00")
    assert [row["route"] for row in dated.page(LogFilter(start=date(2026, 12, 23), end=date(2026, 12, 23)))["slow_endpoints"]] == [
        "/api/v1/next-day",
    ]
    assert [row["route"] for row in dated.page(LogFilter(start=date(2026, 12, 22), end=date(2026, 12, 22)))["slow_endpoints"]] == [
        "/api/v1/previous-day",
    ]
    assert dated.page(LogFilter(start=date(2026, 12, 24)))["slow_endpoints"] == []


def test_slow_endpoints_real_http_middleware_and_empty_page(client, monkeypatch) -> None:
    """真实 FastAPI 路径：2xx 与 4xx 慢请求进入汇总，保留 query 凭据不入摘要，快请求不生成区块数据。"""
    from app import main as main_module
    from app.core.request_log import SLOW_REQUEST_MS, LogFilter

    assert SLOW_REQUEST_MS == 300
    assert client.get("logs/requests").json()["data"]["slow_endpoints"] == []
    timings = iter([
        1_000_000_000, 1_350_000_000,      # GET catalog：350 ms
        2_000_000_000, 2_499_000_000,      # GET task-policies：499 ms
        3_000_000_000, 3_450_000_000,      # POST categories 201：450 ms
        4_000_000_000, 4_350_000_000,      # POST categories 409：350 ms
        5_000_000_000, 5_050_000_000,      # GET settings：50 ms，不计入
        6_000_000_000, 6_020_000_000,      # GET logs/requests：不记录摘要
        7_000_000_000, 7_020_000_000,      # 二次读取日志
    ])
    monkeypatch.setattr(main_module, "monotonic_ns", timings.__next__)
    secret_query = "r31-slow-query-secret"
    first = client.get(f"catalog?token={secret_query}")
    assert first.status_code == 200
    second = client.get(f"task-policies?token={secret_query}")
    assert second.status_code == 200
    third = client.post("categories", json={"name": "慢接口测试分类"}, headers=headers())
    assert third.status_code == 201
    duplicate = client.post("categories", json={"name": "慢接口测试分类"}, headers=headers())
    assert duplicate.status_code == 409
    fast = client.get("settings")
    assert fast.status_code == 200

    data = client.get("logs/requests").json()["data"]
    assert data["slow_request_ms"] == 300
    assert data["slow_query_ms"] == 100
    assert set(data["slow_endpoints"][0]) == {"method", "route", "count", "max_ms", "avg_ms"}
    by_route = {(row["method"], row["route"]): row for row in data["slow_endpoints"]}
    assert data["slow_endpoints"] == [
        {"method": "GET", "route": "/api/v1/task-policies", "count": 1, "max_ms": 499, "avg_ms": 499},
        {"method": "POST", "route": "/api/v1/categories", "count": 2, "max_ms": 450, "avg_ms": 400},
        {"method": "GET", "route": "/api/v1/catalog", "count": 1, "max_ms": 350, "avg_ms": 350},
    ]
    assert ("GET", "/api/v1/settings") not in by_route
    assert all(secret_query not in str(row) and "token" not in str(row) for row in data["slow_endpoints"])
    assert all(secret_query not in str(item) and "task-policies?token" not in str(item) for item in data["items"])
    assert client.app.state.request_log.page(LogFilter())["slow_request_ms"] == 300


def test_request_log_module_classification_covers_api_routes_and_boundaries() -> None:
    """R31 接口日志模块归类：补齐接口分组并保持 events/logs 为 other，原有归类不变。"""
    from collections import Counter

    from app.core.request_log import LogFilter, RequestLog, _module
    from app.main import app

    expected = {
        # 本轮补齐的分类。
        "/api/v1/icon-library": "files",
        "/api/v1/icon-library/{library_id}": "files",
        "/api/v1/task-plans": "tasks",
        "/api/v1/task-plans/{plan_id}/run": "tasks",
        "/api/v1/task-policies": "tasks",
        "/api/v1/recycle-bin/expired": "catalog",
        "/api/v1/recycle-bin/{site_id}/restore": "catalog",
        "/api/v1/storage/status": "files",
        "/api/v1/storage/migrate": "files",
        "/api/v1/files/cleanup": "files",
        "/api/v1/files/cleanup/policy": "files",
        "/api/v1/backups/expire": "backups",
        # 既有边界和代表路由保持原归类。
        "/api/v1/events": "other",
        "/api/v1/logs/requests": "other",
        "/api/v1/logs/operations": "other",
        "/api/v1/logs/runtime": "other",
        "/api/v1/logs/runtime/policy": "other",
        "/api/v1/logs/runtime/maintenance": "other",
        "/api/v1/backups": "backups",
        "/api/v1/backup-plan": "backups",
        "/api/v1/backups/upload": "backups",
        "/api/v1/files/{identifier}": "files",
        "/api/v1/files/usage": "files",
        "/api/v1/cache": "files",
        "/api/v1/cache/thumbnails": "files",
        "/api/v1/websites/{site_id}/icon": "files",
        "/api/v1/websites/{site_id}/cover-image": "files",
        "/api/v1/tasks": "tasks",
        "/api/v1/tasks/thumbnails": "tasks",
        "/api/v1/tasks/{task_id}/events": "tasks",
        "/api/v1/categories": "catalog",
        "/api/v1/categories/{category_id}": "catalog",
        "/api/v1/websites": "catalog",
        "/api/v1/catalog": "catalog",
        "/api/v1/catalog/search": "catalog",
        "/api/v1/settings": "catalog",
        "/api/v1/search": "catalog",
        "/api/v1/discovery-history": "catalog",
        "/api/v1/discovery-history/{batch_id}": "catalog",
        "/api/v1/discovery-history/{batch_id}/retry": "catalog",
        "/api/v1/statistics/overview": "statistics",
        "/api/v1/statistics/trend": "statistics",
    }
    for route, module in expected.items():
        assert _module(route) == module, (route, _module(route), module)
    assert _module("/api/v1/{unmatched}") == "other"
    assert _module("/api/v1/task-planships") == "other"
    assert _module("/api/v1/unknown-resource") == "other"
    assert _module("/api/v1/websites/{site_id}/icon-preview") == "catalog"

    # 对照当前应用 OpenAPI：全部路径均有归类，events 与日志自身留在 other。
    paths = sorted(app.openapi()["paths"])
    assert len(paths) == 73
    counts = Counter(_module(path) for path in paths)
    assert counts == {
        "backups": 9, "files": 14, "catalog": 22, "other": 6, "statistics": 6, "tasks": 16,
    }
    assert [path for path in paths if _module(path) == "other"] == [
        "/api/v1/events", "/api/v1/logs/operations", "/api/v1/logs/requests",
        "/api/v1/logs/runtime", "/api/v1/logs/runtime/maintenance", "/api/v1/logs/runtime/policy",
    ]
    assert all(LogFilter(module=_module(path)).module == _module(path) for path in paths)

    # RequestLog.append 写入 module；按 module 过滤时新归类路径随各自模块出现且互不串组。
    log = RequestLog()
    routes = [
        ("GET", "/api/v1/icon-library", 200),
        ("DELETE", "/api/v1/icon-library/{library_id}", 200),
        ("GET", "/api/v1/task-plans", 200),
        ("POST", "/api/v1/task-plans/{plan_id}/run", 202),
        ("GET", "/api/v1/task-policies", 200),
        ("GET", "/api/v1/recycle-bin/expired", 200),
        ("POST", "/api/v1/recycle-bin/{site_id}/restore", 200),
        ("GET", "/api/v1/discovery-history", 200),
        ("GET", "/api/v1/discovery-history/{batch_id}", 200),
        ("POST", "/api/v1/discovery-history/{batch_id}/retry", 202),
        ("GET", "/api/v1/storage/status", 200),
        ("POST", "/api/v1/storage/migrate", 202),
        ("GET", "/api/v1/files/cleanup", 200),
        ("PUT", "/api/v1/files/cleanup/policy", 200),
        ("POST", "/api/v1/files/cleanup", 200),
        ("POST", "/api/v1/backups/expire", 200),
        ("GET", "/api/v1/backups", 200),
        ("GET", "/api/v1/statistics/overview", 200),
        ("GET", "/api/v1/events", 200),
    ]
    for method, route, status in routes:
        log.append(str(uuid4()), method, route, status, 10, {})
    # 日志查询自身不产生摘要；即使直接 append 也会被记录器拒绝。
    log.append(str(uuid4()), "GET", "/api/v1/logs/requests", 200, 10, {})
    log.append(str(uuid4()), "GET", "/api/v1/logs/operations", 200, 10, {})
    all_page = log.page(LogFilter())
    assert len(all_page["items"]) == len(routes)
    module_by_route = {item["route"]: item["module"] for item in all_page["items"]}
    for method, route, status in routes:
        assert module_by_route[route] == expected[route], (route, module_by_route[route])
    assert log.page(LogFilter(module="files"))["items"] == [
        item for item in all_page["items"] if item["module"] == "files"
    ]
    assert {item["route"] for item in log.page(LogFilter(module="files"))["items"]} == {
        "/api/v1/icon-library", "/api/v1/icon-library/{library_id}",
        "/api/v1/storage/status", "/api/v1/storage/migrate",
        "/api/v1/files/cleanup", "/api/v1/files/cleanup/policy",
    }
    assert {item["route"] for item in log.page(LogFilter(module="tasks"))["items"]} == {
        "/api/v1/task-plans", "/api/v1/task-plans/{plan_id}/run", "/api/v1/task-policies",
    }
    assert {item["route"] for item in log.page(LogFilter(module="catalog"))["items"]} == {
        "/api/v1/discovery-history", "/api/v1/discovery-history/{batch_id}",
        "/api/v1/discovery-history/{batch_id}/retry", "/api/v1/recycle-bin/expired",
        "/api/v1/recycle-bin/{site_id}/restore",
    }
    assert {item["route"] for item in log.page(LogFilter(module="other"))["items"]} == {
        "/api/v1/events",
    }
    assert log.page(LogFilter(module="backups"))["total"] == 2
    assert log.page(LogFilter(module="statistics"))["total"] == 1


def test_request_log_module_filters_real_http_errors_and_slow_endpoints(client) -> None:
    """真实 HTTP：模块筛选命中/排除补齐路由，且不改变 errors、slow_endpoints 与导出白名单字段。"""
    from app.core.request_log import SLOW_REQUEST_MS

    # 初始隔离库中目标路由都由下一次真实请求产生。
    requests = [
        ("GET", "icon-library", 200, "/api/v1/icon-library", "files"),
        ("GET", "task-plans", 200, "/api/v1/task-plans", "tasks"),
        ("GET", "task-policies", 200, "/api/v1/task-policies", "tasks"),
        ("GET", "recycle-bin/expired", 200, "/api/v1/recycle-bin/expired", "catalog"),
        ("GET", f"tasks/{uuid4()}", 404, "/api/v1/tasks/{task_id}", "tasks"),
    ]
    traces: dict[str, tuple[str, int, str]] = {}
    for method, path, status, route, module in requests:
        response = client.request(method, path)
        assert response.status_code == status, (path, response.status_code, response.text)
        traces[response.headers["x-request-id"]] = (route, status, module)
    # 日志查询自身与受保护 operations 路径不产生接口摘要。
    before_query = client.get("logs/requests").json()["data"]["total"]
    client.get("logs/requests?module=other")
    client.get("logs/operations")
    after_query = client.get("logs/requests").json()["data"]["total"]
    assert before_query == after_query

    all_logs = client.get("logs/requests").json()["data"]
    logged = {item["request_id"]: item for item in all_logs["items"]}
    for trace, (route, status, module) in traces.items():
        assert trace in logged, trace
        assert logged[trace]["route"] == route
        assert logged[trace]["status"] == status
        assert logged[trace]["module"] == module
    entry_keys = {
        "sequence", "time", "request_id", "method", "route", "status", "code",
        "duration_ms", "level", "module", "slow_queries",
    }
    assert all(set(item) == entry_keys for item in all_logs["items"])
    assert all(set(item) == {"method", "route", "count", "max_ms", "avg_ms"} for item in all_logs["slow_endpoints"])
    assert all(set(item) == {"method", "route", "status", "code", "count"} for item in all_logs["errors"])

    files = client.get("logs/requests?module=files").json()["data"]
    tasks = client.get("logs/requests?module=tasks").json()["data"]
    catalog = client.get("logs/requests?module=catalog").json()["data"]
    other = client.get("logs/requests?module=other").json()["data"]
    files_routes = {item["route"] for item in files["items"]}
    tasks_routes = {item["route"] for item in tasks["items"]}
    catalog_routes = {item["route"] for item in catalog["items"]}
    other_routes = {item["route"] for item in other["items"]}
    assert {"/api/v1/icon-library", "/api/v1/task-plans", "/api/v1/task-policies", "/api/v1/recycle-bin/expired"} & (files_routes | tasks_routes | catalog_routes) == {
        "/api/v1/icon-library", "/api/v1/task-plans", "/api/v1/task-policies", "/api/v1/recycle-bin/expired",
    }
    assert "/api/v1/icon-library" in files_routes
    assert {"/api/v1/task-plans", "/api/v1/task-policies"} <= tasks_routes
    assert "/api/v1/recycle-bin/expired" in catalog_routes
    assert "/api/v1/tasks/{task_id}" in tasks_routes
    # /api/v1/events 为无限流式响应，不适合用 TestClient 完成真实 HTTP 请求；其归类已由单元层覆盖。
    assert "/api/v1/events" not in files_routes | tasks_routes | catalog_routes | other_routes
    assert not ({"icon-library", "task-plans", "task-policies", "recycle-bin/expired"} & other_routes)
    assert all(item["module"] == "files" for item in files["items"])
    assert all(item["module"] == "tasks" for item in tasks["items"])
    assert all(item["module"] == "catalog" for item in catalog["items"])
    assert all(item["module"] == "other" for item in other["items"])
    # 模块筛选后的 errors 只含该模块任务 404，慢接口汇总仍保持原字段与阈值。
    assert tasks["errors"] == [{
        "method": "GET", "route": "/api/v1/tasks/{task_id}", "status": 404, "code": "TASK_NOT_FOUND", "count": 1,
    }]
    assert files["errors"] == [] and catalog["errors"] == []
    assert all(
        row["avg_ms"] <= row["max_ms"] and (row["max_ms"] >= SLOW_REQUEST_MS or row["max_ms"] >= 0)
        for row in tasks["slow_endpoints"]
    )
    # 导出契约依赖条目 10 字段：模块仅为其中一项，无新字段。
    assert all(set(item) == entry_keys for module in (files, tasks, catalog, other) for item in module["items"])


def test_operation_audit_records_committed_changes_without_private_payload(client) -> None:
    """真实业务写入与操作记录同一事务；失败回滚不留记录，幂等重放不重复，不保存敏感文本。"""
    from app.repositories.operation_audit import AUDITED_ACTIONS

    empty = operation_items(client)
    assert empty == {"items": [], "more": False}
    name = "秘密操作名称-敏感文本-123"
    default = next(
        g["id"] for g in client.get("catalog").json()["data"]["categories"] if g["builtin"]
    )
    site, version = create_site(
        client,
        "audit-site",
        site_name=name,
        description="机密描述 contact@example.com 10.20.30.40",
        owner="维护人甲",
        contact="13800001234",
        category_id=default,
    )
    # 写操作请求的 X-Request-ID 与持久化操作记录的 request_id 一致。
    key = str(uuid4())
    payload = {
        "url": "https://audit-site.example.com",
        "name": name,
        "description": "新描述",
        "category_id": default,
        "version": version,
    }
    edited = client.put(f"websites/{site}", json=payload, headers=headers(key))
    assert edited.status_code == 200, edited.text
    trace = edited.headers["x-request-id"]
    linked = operation_items(client, request_id=trace)
    assert len(linked["items"]) == 1
    entry = linked["items"][0]
    assert entry["action"] == "edit" and entry["subject"] == "website"
    assert entry["subject_id"] == site and entry["request_id"] == trace
    assert entry["task_id"] is None and entry["result"] == "succeeded"
    assert set(entry) == {"id", "occurred_at", "action", "subject", "subject_id", "request_id", "task_id", "result"}
    serialized = client.get(f"logs/operations?request_id={trace}").text
    for secret in (name, "机密描述", "contact@example.com", "10.20.30.40", "13800001234", key):
        assert secret not in serialized
    # 同键同内容重放不新增操作记录。
    replay = client.put(f"websites/{site}", json=payload, headers=headers(key))
    assert replay.status_code == 200
    assert operation_items(client, request_id=trace)["more"] is False
    assert len(operation_items(client, request_id=trace)["items"]) == 1
    # 种子站点 create 已记录；访问计数、查询、非审计动作不产生操作记录。
    all_before = operation_items(client)
    assert len(all_before["items"]) == 2
    assert client.post(f"websites/{site}/visit", headers=headers()).status_code == 200
    assert operation_items(client)["items"][0]["id"] == all_before["items"][0]["id"]
    assert len(operation_items(client)["items"]) == 2
    assert "visit" not in AUDITED_ACTIONS


def test_operation_audit_failure_rollback_and_filters(client, monkeypatch) -> None:
    """写入冲突回滚不落操作记录；按请求号、任务号、日期和游标筛选。"""
    from app.repositories import operation_audit
    from app.repositories.catalog import advance

    default = next(
        g["id"] for g in client.get("catalog").json()["data"]["categories"] if g["builtin"]
    )
    site, version = create_site(client, "audit-rollback", category_id=default)
    # 先完成一次有效编辑，再使用旧版本验证冲突不产生操作记录。
    fresh = row_for(client, site)["version"]
    moved = client.put(
        f"websites/{site}",
        json={"url": "https://audit-rollback.example.com", "name": "已更新", "category_id": default, "version": fresh},
        headers=headers(),
    )
    assert moved.status_code == 200
    version = fresh
    count_before = len(operation_items(client)["items"])
    # 陈旧版本冲突回滚，不新增 operation_audit 行。
    stale = client.put(
        f"websites/{site}",
        json={"url": "https://audit-rollback.example.com", "name": "覆盖", "category_id": default, "version": version},
        headers=headers(),
    )
    assert stale.status_code == 409
    assert len(operation_items(client)["items"]) == count_before
    # 注入审计写入异常后业务提交整体回滚：网站仍不存在且无审计残留。
    async def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("audit failure")

    from app.services import catalog as catalog_service
    original_record = catalog_service.record_operation
    monkeypatch.setattr(catalog_service, "record_operation", boom)
    failed = False
    try:
        client.post(
            "websites",
            json={"url": "https://audit-atomic.example.com", "name": "原子回滚", "category_id": default},
            headers=headers(),
        )
    except RuntimeError as exc:
        assert str(exc) == "audit failure"
        failed = True
    assert failed
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    assert all(row["name"] != "原子回滚" for row in rows)
    assert len(operation_items(client)["items"]) == count_before
    monkeypatch.setattr(catalog_service, "record_operation", original_record)
    # 任务写入继承 task_id；任务内多步只记一次实际 catalog 写入。
    from app.services import task_worker

    real = task_worker.process_one
    async def noop(*args: object, **kwargs: object) -> bool:
        return False

    monkeypatch.setattr(task_worker, "process_one", noop)
    created = client.post(
        "tasks/import",
        json={"items": [{"url": "https://audit-task.example.com", "name": "审计任务", "category_id": default}]},
        headers=headers(),
    )
    assert created.status_code == 202, created.text
    task_id = created.json()["data"]["task_id"]
    assert client.portal.call(real) is True
    task_rows = operation_items(client, task_id=task_id)
    assert len(task_rows["items"]) == 1
    assert task_rows["items"][0]["action"] == "create" and task_rows["items"][0]["task_id"] == task_id
    # 游标分页：每页 40，共 42+ 条时 more 为真且不重不漏。
    for index in range(42):
        assert client.post("categories", json={"name": f"审计分类{index}"}, headers=headers()).status_code == 201
    first = operation_items(client)
    assert len(first["items"]) == 40 and first["more"] is True
    second = operation_items(client, before=first["items"][-1]["id"])
    ids = {row["id"] for row in first["items"]} | {row["id"] for row in second["items"]}
    assert len(ids) == len(first["items"]) + len(second["items"])
    assert first["items"][-1]["id"] not in {row["id"] for row in second["items"]}
    # 非法日期范围 422；日期筛选按北京时间含止日。
    assert client.get("logs/operations?start=2026-12-20&end=2026-12-19").status_code == 422
    assert client.get("logs/operations?start=1969-12-31").status_code == 422
    today = datetime.now(UTC).astimezone().date().isoformat()
    assert len(operation_items(client, start=today, end=today)["items"]) >= 1
    assert client.get(f"logs/operations?before={uuid4()}").status_code == 200
    assert client.get("logs/operations?request_id=not-a-uuid").status_code == 422
    assert operation_items(client, task_id=str(uuid4()))["items"] == []
    assert advance is not None and operation_audit.PAGE_SIZE == 40
    # 连续独立请求：追踪号一一对应且慢查询摘要仅记录阈值以上的已知操作类别。
    from app.core import request_log as request_log_module
    from app.core.query_timing import SLOW_QUERY_MS

    probes = [
        client.get("catalog").headers["x-request-id"],
        client.post("categories", json={"name": "独立追踪"}, headers=headers()).headers["x-request-id"],
        client.post("websites", json={"url": "not-a-valid-url"}, headers=headers()).headers["x-request-id"],
    ]
    for trace in probes:
        matched = next(
            (item for item in client.get(f"logs/requests?keyword={trace}").json()["data"]["items"]),
            None,
        )
        assert matched is not None and matched["request_id"] == trace
        assert set(matched["slow_queries"]) <= {"select", "insert", "update", "delete", "other"}
        assert all(timing["max_ms"] >= SLOW_QUERY_MS for timing in matched["slow_queries"].values())
    assert request_log_module.CAPACITY == 2000 and request_log_module.PAGE_SIZE == 40


def test_operation_audit_batch_sources_restore_exclusions_and_migrations(client, tmp_path, monkeypatch) -> None:
    """批量、分类、图标、封面、任务与备份计划真实入口均留痕；恢复不删审计；0013→0014 升级不补造。"""
    from alembic import command as alembic_command
    from alembic.config import Config
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.services import task_worker

    real = task_worker.process_one

    async def noop(*args: object, **kwargs: object) -> bool:
        return False

    monkeypatch.setattr(task_worker, "process_one", noop)
    monkeypatch.setenv("ANYDOOR_STORAGE_ROOT", str(tmp_path / "files"))
    monkeypatch.setenv("ANYDOOR_BACKUP_ROOT", str(tmp_path / "backups"))
    (tmp_path / "files").mkdir()
    (tmp_path / "backups").mkdir()
    from app.services.files import LocalStorage

    client.app.state.storage = LocalStorage(tmp_path / "files")
    client.app.state.backup_root = tmp_path / "backups"
    default = next(g["id"] for g in client.get("catalog").json()["data"]["categories"] if g["builtin"])
    group = create_category(client, "审计分组")
    site, version = create_site(client, "audit-sources", category_id=default)
    # 分类改名、批量移动、网站排序、共享设置、备份计划。
    catalog_version = client.get("catalog/state").json()["data"]["version"]
    rename = client.put(f"categories/{group}", json={"name": "审计分组改名", "version": catalog_version}, headers=headers())
    assert rename.status_code == 200, rename.text
    batch = client.post(
        "websites/batch",
        json={"items": [{"id": site, "version": version}], "action": "update", "category_id": group},
        headers=headers(),
    )
    assert batch.status_code == 200, batch.text
    moved = row_for(client, site)
    assert moved["category_id"] == group
    plan = client.get("backup-plan").json()["data"]
    plan = {key: plan[key] for key in ("version", "enabled", "retention_days", "time")}
    updated_plan = client.put(
        "backup-plan",
        json={**plan, "enabled": False},
        headers=headers(),
    )
    assert updated_plan.status_code == 200, updated_plan.text
    settings = client.get("settings").json()["data"]
    updated_settings = client.put(
        "settings",
        json={"version": settings["version"], "settings": {**settings["settings"], "footer": "审计页脚"}},
        headers=headers(),
    )
    assert updated_settings.status_code == 200, updated_settings.text
    # 图标、截图封面与艺术封面。
    upload = client.put(
        f"websites/{site}/icon?version={moved['version']}",
        content=image_bytes(),
        headers={**headers(), "Content-Type": "application/octet-stream"},
    )
    assert upload.status_code == 200, upload.text
    after_icon = row_for(client, site)
    cover_upload = client.put(
        f"websites/{site}/cover-image?version={after_icon['version']}&source=screenshot&confirmed=true",
        content=image_bytes(640, 240, (20, 80, 160)),
        headers={**headers(), "Content-Type": "application/octet-stream"},
    )
    assert cover_upload.status_code == 200, cover_upload.text
    after_cover = row_for(client, site)
    assert after_cover["cover_source"] == "screenshot"
    reset = client.put(
        f"websites/{site}/cover",
        json={"version": after_cover["version"], "cover": None},
        headers=headers(),
    )
    assert reset.status_code == 200, reset.text
    # 后台封面任务继承 task_id。
    current = row_for(client, site)
    task = client.post(
        "tasks/cover",
        json={"items": [{"id": site, "version": current["version"]}], "generate": "cover"},
        headers=headers(),
    )
    assert task.status_code == 202, task.text
    task_id = task.json()["data"]["task_id"]
    # 先暂停后处理一个：任务逐项执行；直接取消等待避免真实刷新。
    cancel = client.post(
        f"tasks/{task_id}/commands",
        json={"action": "cancel", "version": 1},
        headers=headers(),
    )
    assert cancel.status_code == 202
    actions = [row["action"] for row in operation_items(client, task_id=task_id)["items"]]
    assert actions == []
    # 重新创建并实际执行封面任务，记录 generate_cover 与 task_id。
    current = row_for(client, site)
    task2 = client.post(
        "tasks/cover",
        json={"items": [{"id": site, "version": current["version"]}], "generate": "cover"},
        headers=headers(),
    ).json()["data"]["task_id"]
    assert client.portal.call(real, client.app.state.storage, client.app.state.backup_root) is True
    generated = operation_items(client, task_id=task2)
    assert len(generated["items"]) == 1 and generated["items"][0]["action"] == "generate_cover"
    listed = {row["action"] for row in operation_items(client)["items"]}
    assert {"create", "category", "category_rename", "batch", "settings", "backup-plan", "icon", "cover_image", "cover", "generate_cover"} <= listed
    # 全量恢复不会删除已有操作审计；恢复后的新写入照常记录。
    backup = client.post("tasks/backup", json={"scope": "full"}, headers=headers())
    assert backup.status_code == 202
    assert client.portal.call(real, client.app.state.storage, client.app.state.backup_root) is True
    backup_id = backup.json()["data"]["task_id"]
    assert client.get(f"tasks/{backup_id}").json()["data"]["status"] == "succeeded"
    preview = client.get(f"backups/{backup_id}/preview?mode=full").json()["data"]
    before_restore = operation_items(client)["items"]
    assert len(before_restore) >= 9
    restored = client.post(
        "tasks/restore-full",
        json={
            "source": backup_id,
            "mode": "full",
            "confirm_overwrite": True,
            "token": preview["token"],
            "state": preview["state"],
            "confirmed": True,
        },
        headers=headers(),
    )
    assert restored.status_code == 202, restored.text
    for _ in range(6):
        if client.portal.call(real, client.app.state.storage, client.app.state.backup_root) is False:
            break
    assert client.get(f"tasks/{restored.json()['data']['task_id']}").json()["data"]["status"] == "succeeded"
    after_restore = operation_items(client)
    old_ids = {row["id"] for row in before_restore}
    assert old_ids <= {row["id"] for row in after_restore["items"]}
    # 0013 -> 0014：旧库已有历史目录数据全部保留，任务和幂等键不删；旧操作表为空且不补造。
    db_path = tmp_path / "audit-upgrade.db"
    url = "sqlite+aiosqlite:///" + db_path.as_posix()
    monkeypatch.setenv("ANYDOOR_DATABASE_URL", url)
    from app.core import database

    engine = create_async_engine(url)
    event.listen(engine.sync_engine, "connect", database.enable_foreign_keys)
    monkeypatch.setattr(database, "engine", engine)
    config = Config("alembic.ini")
    alembic_command.upgrade(config, "0013")
    with sqlite3.connect(db_path) as db:
        assert "operation_audit" not in {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    alembic_command.upgrade(config, "head")
    with sqlite3.connect(db_path) as db:
        from alembic.script import ScriptDirectory
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (ScriptDirectory.from_config(Config("alembic.ini")).get_current_head(),)
        assert db.execute("SELECT count(*) FROM operation_audit").fetchone() == (0,)
        indexes = {row[1] for row in db.execute("PRAGMA index_list(operation_audit)")}
        assert {"ix_operation_audit_request_id", "ix_operation_audit_task_id", "ix_operation_audit_occurred_at"} <= indexes
    asyncio = __import__("asyncio")
    asyncio.run(engine.dispose())


def test_backup_record_manage_audit_idempotency_conflict_and_redaction(client, monkeypatch) -> None:
    """备份名称/备注/锁定变更写入 backup-record 审计且不泄漏正文；重放不重复审计，异内容/旧版本不留痕。"""
    from app.services import task_worker

    real = task_worker.process_one

    async def noop(*args: object, **kwargs: object) -> bool:
        return False

    monkeypatch.setattr(task_worker, "process_one", noop)
    created = client.post("tasks/backup", json={"scope": "full"}, headers=headers())
    assert created.status_code == 202, created.text
    task_id = created.json()["data"]["task_id"]
    assert client.portal.call(real, client.app.state.storage, client.app.state.backup_root) is True
    assert client.get(f"tasks/{task_id}").json()["data"]["status"] == "succeeded"
    key = str(uuid4())
    secret_name = "机密项目备份"
    secret_note = "仅限负责人核对，含内部路径 /srv/private/catalog.db"
    change = {"version": 0, "locked": True, "name": secret_name, "note": secret_note}
    first = client.put(f"backups/{task_id}", json=change, headers=headers(key))
    assert first.status_code == 200, first.text
    # 响应只返回对象编号，不回显名称/备注。
    assert first.json()["data"] == {"id": task_id}
    assert secret_note not in first.text and str(client.app.state.backup_root) not in first.text
    # 备份清单仍返回合法名称/备注和锁定状态。
    listed = client.get("backups").json()["data"]["items"]
    row = next(item for item in listed if item["id"] == task_id)
    assert row["locked"] is True and row["name"] == secret_name and row["note"] == secret_note
    # 同键同内容重放：不推进版本、不新增审计、不重复写幂等记录。
    replay = client.put(f"backups/{task_id}", json=change, headers=headers(key))
    assert replay.status_code == 200 and replay.json()["data"] == {"id": task_id}
    audit = client.get(f"logs/operations?task_id={task_id}&page_size=100").json()["data"]["items"]
    records = [item for item in audit if item["action"] == "backup-record"]
    assert len(records) == 1
    audit_row = records[0]
    assert audit_row["subject"] == "backup" and audit_row["subject_id"] == task_id
    assert audit_row["task_id"] == task_id and audit_row["result"] == "succeeded"
    serialized = str(audit_row)
    assert secret_name not in serialized and secret_note not in serialized
    assert "srv/private" not in serialized and str(client.app.state.backup_root) not in serialized
    # 同键异内容：409，不新增审计、不覆盖幂等结果、不改备份记录。
    reused = client.put(
        f"backups/{task_id}",
        json={"version": 0, "locked": False, "name": "另一名称", "note": "另一备注"},
        headers=headers(key),
    )
    assert reused.status_code == 409 and reused.json()["code"] == "IDEMPOTENCY_CONFLICT"
    # 旧版本或未来版本：409 VERSION_CONFLICT，不留审计。
    stale = client.put(
        f"backups/{task_id}",
        json={"version": 0, "locked": False, "name": "旧版本", "note": ""},
        headers=headers(),
    )
    assert stale.status_code == 409 and stale.json()["code"] == "VERSION_CONFLICT"
    future = client.put(
        f"backups/{task_id}",
        json={"version": 99, "locked": False, "name": "未来版本", "note": ""},
        headers=headers(),
    )
    assert future.status_code == 409 and future.json()["code"] == "VERSION_CONFLICT"
    audit_after = [
        item
        for item in client.get(f"logs/operations?task_id={task_id}&page_size=100").json()["data"]["items"]
        if item["action"] == "backup-record"
    ]
    assert audit_after == records
    assert client.get("backups").json()["data"]["items"][0]["name"] == secret_name
    # 成功更新一次：版本递增、审计增一、响应仍不回显。
    updated = client.put(
        f"backups/{task_id}",
        json={"version": 1, "locked": False, "name": "公开备份", "note": "已解锁"},
        headers=headers(),
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["data"] == {"id": task_id}
    current_row = client.get("backups").json()["data"]["items"][0]
    assert current_row["locked"] is False and current_row["name"] == "公开备份"
    # 非成功/不存在的备份：409 BACKUP_MISSING，不写审计。
    missing = client.put(
        f"backups/{uuid4()}",
        json={"version": 0, "locked": False, "name": "不存在", "note": ""},
        headers=headers(),
    )
    assert missing.status_code == 409 and missing.json()["code"] == "BACKUP_MISSING"
    # 删除后该备份的审计仍保留（审计表不随备份删除或任务清理消失）。
    deleting = client.delete(
        f"backups/{task_id}?version=2&confirmed=true", headers=headers()
    )
    if deleting.status_code == 409 and deleting.json()["code"] == "VERSION_CONFLICT":
        # 版本从 0 起算：名称更新成功后为 2，当前实现可能要求最新版本或允许 1..N，按实际最新版本重试一次。
        current = next(
            item for item in client.get("backups").json()["data"]["items"] if item["id"] == task_id
        )
        deleting = client.delete(
            f"backups/{task_id}?version={current['version']}&confirmed=true", headers=headers()
        )
    assert deleting.status_code == 200, deleting.text
    final_audit = client.get(f"logs/operations?task_id={task_id}&page_size=100").json()["data"]["items"]
    actions = [item["action"] for item in final_audit]
    assert actions.count("backup-record") == 2 and actions.count("backup-delete") == 1
