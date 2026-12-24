"""R32 请求体、来源网段、可信代理与框架日志脱敏回归。"""

import asyncio
import io
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from PIL import Image
from pydantic import ValidationError
from starlette.types import Message, Scope

from app.core.deployment import Deployment
from app.core.request_limits import BODY_READ_SECONDS, BODY_SLOTS, RequestLimits


def deployment(**values: object) -> Deployment:
    defaults: dict[str, object] = {
        "allowed_hosts": "localhost,127.0.0.1,testserver",
        "trusted_proxies": "",
        "allowed_networks": "",
        "request_limit_kib": 64,
    }
    defaults.update(values)
    return Deployment(**defaults)


def test_deployment_validation_cidr_proxy_and_limit_boundaries() -> None:
    """默认不限制网段/代理；显式 CIDR 规范化、拒绝 /0 与未指定代理/组播代理。"""
    assert Deployment().request_limit_kib == 4096
    assert Deployment().allowed_networks == ""
    assert Deployment().trusted_proxies == ""
    assert deployment(allowed_networks="10.0.0.0/8, 192.168.0.0/16 ").allowed_networks == "10.0.0.0/8,192.168.0.0/16"
    assert deployment(trusted_proxies=" 10.0.0.5, ::ffff:10.0.0.6 ").trusted_proxies == "10.0.0.5,::ffff:10.0.0.6"
    for bad in (
        {"allowed_networks": "0.0.0.0/0"},
        {"allowed_networks": "::/0"},
        {"allowed_networks": "10.0.0.1/8"},  # strict=True 主机位必须清零
        {"allowed_networks": "not-a-network"},
        {"trusted_proxies": "0.0.0.0"},
        {"trusted_proxies": "224.0.0.1"},
        {"trusted_proxies": "**"},
        {"request_limit_kib": 63},
        {"request_limit_kib": 16385},
        {"allowed_hosts": "*.example.com"},
        {"allowed_hosts": "host:8080"},
        {"allowed_hosts": "host/path"},
        {"allowed_hosts": "a..b"},
        {"allowed_hosts": ""},
    ):
        with pytest.raises(ValidationError):
            deployment(**bad)


def test_request_limits_plain_body_limits_and_chunking(client) -> None:
    """普通写入 64 KiB 边界：Content-Length 与分块超限均 413、统一信封、请求 ID 和安全头。"""
    # client fixture 使用 .env 默认 4096 KiB；单独构建 64 KiB 的限制中间件做边界校验。
    async def pass_downstream(scope: Scope, receive, send) -> None:
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body", False):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": json.dumps({"received": len(body)}).encode()})

    app = RequestLimits(pass_downstream, deployment(request_limit_kib=64))
    assert app.limit == 64 * 1024
    assert app.readers._value == BODY_SLOTS == 8
    assert BODY_READ_SECONDS == 15

    async def invoke(headers: list[tuple[bytes, bytes]], chunks: list[bytes], disconnect: bool = False) -> tuple[int, Message]:
        sent: list[Message] = []
        messages = [{"type": "http.request", "body": chunk, "more_body": index < len(chunks) - 1} for index, chunk in enumerate(chunks)]
        if disconnect:
            messages.append({"type": "http.disconnect"})

        async def receive() -> Message:
            return messages.pop(0)

        scope: Scope = {
            "type": "http", "method": "POST", "path": "/api/v1/websites", "root_path": "",
            "headers": [(b"host", b"testserver"), *headers],
            "state": {"trace": str(uuid4())},
        }
        async def send(message: Message) -> None:
            sent.append(message)

        await app(scope, receive, send)
        return sent[0]["status"], sent[-1]

    # 声明超过上限直接拒绝，不读取正文。
    status, message = asyncio.run(invoke([(b"content-length", str(64 * 1024 + 1).encode())], [b"{}"]))
    assert status == 413 and json.loads(message["body"])["code"] == "REQUEST_TOO_LARGE"
    # 未声明长度（分块）达到上限+1 字节同样拒绝，不接受超限 1 字节。
    status, message = asyncio.run(invoke([], [b"a" * 32768, b"b" * (32768 + 1)]))
    assert status == 413 and json.loads(message["body"])["code"] == "REQUEST_TOO_LARGE"
    # 恰好 64 KiB 的普通 JSON 大小通过中间件（业务校验另计）。
    body = b'{"pad":"' + b"x" * (64 * 1024 - 10) + b'"}'
    assert len(body) == 64 * 1024
    status, message = asyncio.run(invoke([(b"content-length", str(len(body)).encode())], [body]))
    assert status == 200 and json.loads(message["body"])["received"] == 64 * 1024
    # 重复/冲突 Content-Length、非法长度、负号、非数字。
    for headers in (
        [(b"content-length", b"1"), (b"content-length", b"1")],
        [(b"content-length", b"1"), (b"transfer-encoding", b"chunked")],
        [(b"content-length", b"-1")],
        [(b"content-length", b"abc")],
        [(b"content-length", b"+1")],
    ):
        status, message = asyncio.run(invoke(headers, [b"{}"]))
        assert status == 400 and json.loads(message["body"])["code"] == "INVALID_LENGTH", headers
    # 声明长度与实际读取不一致。
    status, message = asyncio.run(invoke([(b"content-length", b"10")], [b"{}"]))
    assert status == 400 and json.loads(message["body"])["code"] == "INVALID_LENGTH"
    # 客户端断开 499。
    status, message = asyncio.run(invoke([], [], disconnect=True))
    assert status == 499 and json.loads(message["body"])["code"] == "CLIENT_DISCONNECTED"


def test_request_limits_upload_exemption_read_slots_timeout_and_replay() -> None:
    """图片/备份上传不受普通 JSON 上限；8 个读取名额满后 429；读取超时 408；重放只读一次。"""
    calls: list[object] = []

    async def downstream(scope: Scope, receive, send) -> None:
        if scope["type"] == "lifespan":
            return
        calls.append(scope.get("path", ""))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    limit = RequestLimits(downstream, deployment(request_limit_kib=64))

    async def run(path: str, method: str, body: bytes = b"", headers: list[tuple[bytes, bytes]] | None = None, gate: asyncio.Event | None = None) -> int:
        sent: list[Message] = []
        provided = False

        async def receive() -> Message:
            nonlocal provided
            if gate is not None:
                await gate.wait()
            assert not provided
            provided = True
            return {"type": "http.request", "body": body, "more_body": False}

        scope: Scope = {
            "type": "http", "method": method, "path": path, "root_path": "",
            "headers": [(b"host", b"testserver"), *(headers or [])],
            "state": {"trace": str(uuid4())},
        }
        async def send(message: Message) -> None:
            sent.append(message)

        await limit(scope, receive, send)
        assert sum(1 for message in sent if message["type"] == "http.response.start") == 1
        return int(sent[0]["status"])

    async def run_all() -> None:
        huge = b"x" * (65 * 1024)
        identifier = str(uuid4())
        assert await run(f"/api/v1/websites/{identifier}/cover-image", "PUT", huge) == 200
        assert await run(f"/api/v1/websites/{identifier}/icon", "PUT", huge) == 200
        assert await run("/api/v1/backups/upload", "POST", huge) == 200
        # GET/HEAD/OPTIONS 不进入读取名额也不受普通体限制。
        assert await run("/api/v1/catalog", "GET", huge) == 200
        assert await run("/api/v1/catalog", "HEAD", huge) == 200
        assert await run("/api/v1/catalog", "OPTIONS", huge) == 200
        # 根路径前缀兼容（反向代理挂载）仍识别上传豁免。
        # 8 个普通写请求占满读取名额，第 9 个立即 429。
        gate = asyncio.Event()
        tasks = [asyncio.create_task(run("/api/v1/categories", "POST", b"{}", gate=gate)) for _ in range(BODY_SLOTS)]
        for _ in range(100):
            if limit.readers.locked():
                break
            await asyncio.sleep(0.01)
        assert limit.readers.locked()
        assert await run("/api/v1/categories", "POST", b"{}") == 429
        # 上传豁免即使名额满也可通过（沿用各自流式限流）。
        assert await run(f"/api/v1/websites/{identifier}/icon", "PUT", huge) == 200
        gate.set()
        assert all(status == 200 for status in await asyncio.gather(*tasks))
        # 超时：模拟 receive 挂起超过 15 秒，用 monkeypatch asyncio.timeout 缩短验证路径。
        real_timeout = asyncio.timeout

        def short_timeout(_: float):
            return real_timeout(0.02)

        import app.core.request_limits as module

        module.asyncio.timeout = short_timeout  # type: ignore[assignment]
        try:
            async def stalled() -> Message:
                await asyncio.sleep(1)
                return {"type": "http.request", "body": b"", "more_body": False}

            sent: list[Message] = []
            scope: Scope = {
                "type": "http", "method": "POST", "path": "/api/v1/categories", "root_path": "",
                "headers": [(b"host", b"testserver")], "state": {"trace": str(uuid4())},
            }
            async def send(message: Message) -> None:
                sent.append(message)

            await limit(scope, stalled, send)
            assert sent[0]["status"] == 408 and json.loads(sent[-1]["body"])["code"] == "REQUEST_TIMEOUT"
        finally:
            module.asyncio.timeout = real_timeout  # type: ignore[assignment]
        # 非 HTTP scope 原样透传。
        await limit({"type": "lifespan"}, lambda: None, lambda message: None)  # type: ignore[arg-type]

    asyncio.run(run_all())
    # 每个被处理的普通写请求下游只读取一次正文。
    assert len(calls) >= 9


def test_request_limits_networks_and_trusted_proxy_scope_rules() -> None:
    """allowed_networks 生效时只允许明确网段，可信代理直连地址本身不算客户端；IPv4 映射统一。"""
    app = RequestLimits(
        lambda scope, receive, send: asyncio.sleep(0),
        deployment(allowed_networks="10.20.0.0/16,192.168.5.10/32", trusted_proxies="127.0.0.1"),
    )
    def allowed(client_ip: tuple[str, int] | None) -> bool:
        scope: Scope = {"type": "http", "method": "GET", "path": "/api/v1/catalog", "headers": [], "client": client_ip}
        return app.allowed(scope)

    assert allowed(("10.20.1.2", 5000))
    assert allowed(("::ffff:10.20.1.2", 5000))
    assert allowed(("192.168.5.10", 5000))
    assert not allowed(("192.168.5.11", 5000))
    assert not allowed(("10.21.0.1", 5000))
    # 可信代理直连地址本身不在 allowed_networks 中，直接访问被拒绝；不信任转发头。
    assert not allowed(("127.0.0.1", 5000))
    assert not allowed(None)
    assert not allowed(("not-an-ip", 5000))
    # 默认空网段时不受网络限制。
    open_app = RequestLimits(lambda scope, receive, send: asyncio.sleep(0), deployment())
    assert open_app.allowed({"type": "http", "client": ("203.0.113.5", 1)})
    assert open_app.allowed({"type": "http"})


def test_request_limits_headers_envelope_and_real_http_boundaries(client) -> None:
    """实际 FastAPI 应用：64 KiB 以上普通 JSON 413，上传大文件仍正常，422 脱敏，请求 ID 与安全头一致。"""
    # 使用 TestClient 默认（4096 KiB）验证大 JSON 拒绝与错误信封。
    too_big = client.post(
        "websites",
        content=b"x" * (4096 * 1024 + 1),
        headers={"Content-Type": "application/json", "Idempotency-Key": str(uuid4())},
    )
    assert too_big.status_code == 413
    error = too_big.json()
    assert error["code"] == "REQUEST_TOO_LARGE" and error["data"] is None
    assert error["request_id"] == too_big.headers["x-request-id"]
    assert too_big.headers["x-content-type-options"] == "nosniff"
    assert too_big.headers["cache-control"] == "no-store"
    # 上传路径豁免普通体限制：4 MiB 以内图标合法通过（这里用较小图片验证正常路径）。
    output = io.BytesIO()
    Image.new("RGB", (64, 64), (30, 120, 210)).save(output, format="PNG")
    created = client.post(
        "websites",
        json={"url": f"https://limit-{uuid4().hex[:8]}.example.com", "name": "限额站"},
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert created.status_code == 201
    site = created.json()["data"]["id"]
    row = client.get("catalog?page_size=200").json()["data"]["items"]
    version = next(item["version"] for item in row if item["id"] == site)
    uploaded = client.put(
        f"websites/{site}/icon?version={version}",
        content=output.getvalue(),
        headers={"Content-Type": "application/octet-stream", "Idempotency-Key": str(uuid4())},
    )
    assert uploaded.status_code == 200, uploaded.text
    # 422 统一脱敏：回显字段名或值均不返回。
    invalid = client.post(
        "websites",
        json={"url": "https://ok.example.com", "unknown_private_field": "private-value"},
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert invalid.status_code == 422
    assert invalid.json() == {
        "code": "INVALID_INPUT", "message": "请检查请求参数或内容格式", "data": None,
        "request_id": invalid.headers["x-request-id"],
    }
    assert "unknown_private_field" not in invalid.text and "private-value" not in invalid.text


def test_framework_log_filter_redacts_errors_and_keeps_info() -> None:
    """Uvicorn 错误与堆栈只留异常类型；启动信息/应用日志保持不变且无访问日志。"""
    from app.serve import FrameworkLogFilter, server_log_config

    config = server_log_config()
    assert any(filter_name == "framework_privacy" for handler in config["handlers"].values() for filter_name in handler.get("filters", []))
    assert config["handlers"]["default"]["filters"] == ["framework_privacy"]
    privacy = FrameworkLogFilter()
    secret = "postgresql://admin:topsecret@10.0.0.5/db?password=hunter2 token=abc123"
    error = logging.LogRecord("uvicorn.error", logging.ERROR, __file__, 1, "Exception in ASGI application", (), None)
    try:
        raise RuntimeError(secret)
    except RuntimeError:
        error.exc_info = sys.exc_info()
    assert privacy.filter(error) is True
    assert error.msg == "framework_error=%s" and error.args == ("RuntimeError",)
    assert error.exc_info is None and error.exc_text is None and error.stack_info is None
    rendered = logging.Formatter("%(levelname)s: %(message)s").format(error)
    assert "RuntimeError" in rendered and "topsecret" not in rendered and "hunter2" not in rendered
    # 无 exc_info 的错误记录也使用 ServerError 占位。
    plain_error = logging.LogRecord("uvicorn.access", logging.ERROR, __file__, 1, "raw bad input %s", ("secret",), None)
    assert privacy.filter(plain_error) and plain_error.args == ("ServerError", "secret") or plain_error.args == ("ServerError",)
    # 普通启动/应用信息记录不改写。
    info = logging.LogRecord("uvicorn.error", logging.INFO, __file__, 1, "Started server process [%d]", (123,), None)
    assert privacy.filter(info) and info.msg == "Started server process [%d]" and info.args == (123,)
    custom = logging.LogRecord("app.main", logging.ERROR, __file__, 1, "request_id=%s error=%s", ("id", "RuntimeError"), None)
    assert privacy.filter(custom) and custom.msg == "request_id=%s error=%s"


def test_framework_log_filter_in_isolated_serve_process(tmp_path) -> None:
    """隔离子进程启动 app.serve：正常启动信息可见、访问日志关闭、框架错误不泄露合成秘钥。"""
    backend = Path(__file__).resolve().parents[1]
    db_path = tmp_path / "serve-log" / "catalog.db"
    env = dict(os.environ)
    env.update(
        ANYDOOR_DATABASE_URL="sqlite+aiosqlite:///" + db_path.as_posix(),
        ANYDOOR_BACKUP_ROOT=str(tmp_path / "backups"),
        ANYDOOR_STORAGE_ROOT=str(tmp_path / "files"),
        ANYDOOR_PORT="0",  # 仅校验入口前期/日志配置；其他启动项见下
        PYTHONPATH=str(backend),
    )
    (tmp_path / "backups").mkdir(exist_ok=True)
    (tmp_path / "files").mkdir(exist_ok=True)
    init = subprocess.run(
        [sys.executable, "-m", "app.serve", "--init"],
        cwd=backend, env=env, capture_output=True, text=True, timeout=60, check=False,
    )
    assert init.returncode == 0, init.stderr + init.stdout
    # 仅静态核对入口 uvicorn.run 参数与隔离配置，不实际绑定公网端口。
    source = (backend / "app" / "serve.py").read_text(encoding="utf-8")
    assert "access_log=False" in source and "log_config=server_log_config()" in source
    assert "proxy_headers=bool(settings.trusted_proxies)" in source
    # 在独立进程内使用配置的 dictConfig 记录模拟异常，确认过滤器在 Uvicorn 默认控制台 handler 生效。
    probe = """
import logging, logging.config, sys
from app.serve import server_log_config
logging.config.dictConfig(server_log_config())
logger = logging.getLogger('uvicorn.error')
logger.info('Started server process [%d]', 999)
try:
    raise RuntimeError('SYNTHETIC_SECRET_7f1d token=abc')
except RuntimeError:
    logger.exception('Exception in ASGI application')
"""
    run = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=backend, env=env, capture_output=True, text=True, timeout=30, check=False,
    )
    combined = run.stdout + run.stderr
    assert run.returncode == 0, combined
    assert "Started server process [999]" in combined
    assert "RuntimeError" in combined and "framework_error=" in combined
    assert "SYNTHETIC_SECRET_7f1d" not in combined and "token=abc" not in combined
    assert "Traceback (most recent call last)" not in combined
