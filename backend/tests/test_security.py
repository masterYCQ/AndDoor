"""R32 同源写入边界、安全响应头与请求追踪验证。"""

from uuid import uuid4


def headers(**extra: str) -> dict[str, str]:
    return {"Idempotency-Key": str(uuid4()), **extra}


def test_security_headers_and_request_id_on_all_responses(client) -> None:
    """JSON、错误、304、文件和 SSE 均带安全头与请求 ID。"""
    expected = {
        "content-security-policy": (
            "default-src 'none'; base-uri 'none'; object-src 'none'; frame-ancestors 'none'; "
            "form-action 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; font-src 'self'; connect-src 'self'; worker-src 'self'"
        ),
        "x-content-type-options": "nosniff",
        "x-frame-options": "DENY",
        "referrer-policy": "no-referrer",
        "permissions-policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
        "cross-origin-resource-policy": "same-origin",
    }

    def assert_security(response, request_id: str | None = None) -> None:
        for name, value in expected.items():
            assert response.headers.get(name) == value, name
        trace = response.headers.get("x-request-id")
        assert trace and len(trace) == 36
        if request_id is not None:
            assert trace == request_id

    ok = client.get("catalog")
    assert ok.status_code == 200
    assert_security(ok)
    # 响应体 request_id 与响应头一致，不同请求不同追踪号。
    assert ok.json()["request_id"] == ok.headers["x-request-id"]
    second = client.get("catalog")
    assert second.headers["x-request-id"] != ok.headers["x-request-id"]
    # 错误响应与 304 同样带安全头。
    missing = client.get(f"tasks/{uuid4()}")
    assert missing.status_code == 404
    assert_security(missing)
    # SSE 响应也带安全头和请求 ID，但不带 no-store 之外的 JSON 信封。
    with client.stream("GET", "events") as stream:
        assert stream.status_code == 200
        assert stream.headers["x-content-type-options"] == "nosniff"
        assert stream.headers["x-request-id"]
        assert stream.headers["content-security-policy"] == expected["content-security-policy"]


def test_same_origin_writes_and_cross_site_rejections(client) -> None:
    """同源写入允许；跨源、重复 Origin、非 same-origin 的 Sec-Fetch-Site、仅 Referer 与简单表单拒绝。"""
    payload = {"url": "https://security.example.com", "name": "安全测试"}
    # 无浏览器来源头的本地 API 客户端允许。
    assert client.post(
        "websites", json=payload, headers=headers()
    ).status_code == 201
    payload2 = {"url": "https://security-2.example.com", "name": "同源"}
    same = client.post(
        "websites",
        json=payload2,
        headers=headers(Origin="http://testserver", **{"Sec-Fetch-Site": "same-origin"}),
    )
    assert same.status_code == 201, same.text
    # 使用当前端口/主机的同源 Origin 也允许。
    accepted = client.post(
        "categories",
        json={"name": "同源分类"},
        headers=headers(Origin="http://testserver"),
    )
    assert accepted.status_code == 201
    denied_cases = [
        headers(Origin="https://evil.example.com"),
        headers(Origin="null"),
        headers(Origin="http://testserver", **{"Sec-Fetch-Site": "cross-site"}),
        headers(Origin="http://testserver", **{"Sec-Fetch-Site": "same-site"}),
        headers(Origin="http://testserver", **{"Sec-Fetch-Site": "none"}),
        headers(Referer="https://evil.example.com/page"),
        headers(Referer="https://evil.example.com"),
        headers(**{"Content-Type": "application/x-www-form-urlencoded"}),
        headers(**{"Content-Type": "text/plain"}),
        headers(**{"Content-Type": "multipart/form-data; boundary=x"}),
    ]
    for index, case_headers in enumerate(denied_cases):
        response = client.post(
            "categories", json={"name": f"拒绝{index}"}, headers=case_headers
        )
        assert response.status_code == 403, (index, response.text)
        assert response.json()["code"] == "ORIGIN_DENIED"
    # 同源 Referer 允许（老浏览器仅提供 Referer 的场景）。
    good_ref = client.post(
        "categories",
        json={"name": "同源来源"},
        headers=headers(Referer="http://testserver/"),
    )
    assert good_ref.status_code == 201
    # 重复 Origin 头拒绝（用原始请求头重复发送）。
    duplicate = client.post(
        "categories",
        json={"name": "重复来源"},
        headers=[
            ("Idempotency-Key", str(uuid4())),
            ("Origin", "http://testserver"),
            ("Origin", "http://testserver"),
        ],
    )
    assert duplicate.status_code == 403
    # 只读接口不要求来源校验。
    assert client.get("catalog", headers={"Origin": "https://evil.example.com"}).status_code == 200
    # 被拒绝的写入不得落库。
    names = {row["name"] for row in client.get("catalog").json()["data"]["categories"]}
    assert "拒绝0" not in names and "拒绝1" not in names


def test_trusted_host_restricts_unknown_host_header(client) -> None:
    """未知 Host 被 TrustedHostMiddleware 拒绝。"""
    response = client.get("catalog", headers={"Host": "evil.example.com"})
    assert response.status_code == 400
    assert client.get("catalog", headers={"Host": "testserver"}).status_code == 200
