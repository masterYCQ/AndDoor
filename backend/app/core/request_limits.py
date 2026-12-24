"""在 FastAPI 聚合请求体前限制普通写入，文件上传沿用各自的流式限制。"""

import asyncio
import re
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.deployment import Deployment

IMAGE_UPLOAD = re.compile(
    r"/api/v1/websites/[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}"
    r"[0-9a-fA-F]{12}/(?:cover-image|icon)"
)
BODY_READ_SECONDS = 15
BODY_SLOTS = 8


class BodyRejected(Exception):
    """请求体读取失败，异常参数仅包含预设的响应内容。"""


class RequestLimits:
    """并发限制覆盖缓冲区从读取到交给业务处理的生命周期。"""

    def __init__(self, app: ASGIApp, settings: Deployment) -> None:
        self.app = app
        self.readers = asyncio.Semaphore(BODY_SLOTS)
        self.limit = settings.request_limit_kib * 1024
        self.networks = tuple(
            ip_network(net) for net in settings.allowed_networks.split(",") if net
        )
        self.proxies = {self.address(host) for host in settings.trusted_proxies.split(",") if host}

    @staticmethod
    def address(host: str) -> IPv6Address | IPv4Address:
        """将 IPv4 映射地址统一为 IPv4 后再核对网段。"""
        address = ip_address(host)
        if isinstance(address, IPv6Address) and address.ipv4_mapped:
            return address.ipv4_mapped
        return address

    def allowed(self, scope: Scope) -> bool:
        """仅使用服务器核验后的地址，代理地址本身不能代表客户端。"""
        if not self.networks:
            return True
        client = scope.get("client")
        if not client:
            return False
        try:
            address = self.address(client[0])
        except ValueError:
            return False
        return address not in self.proxies and any(address in network for network in self.networks)

    async def read_body(self, receive: Receive, declared: int | None) -> bytes:
        """读取到明确结束后再将请求交给业务处理。"""
        if declared is not None and declared > self.limit:
            raise BodyRejected(413, "REQUEST_TOO_LARGE", "请求内容超过部署限制")
        body = bytearray()
        while True:
            chunk = await receive()
            if chunk["type"] == "http.disconnect":
                raise BodyRejected(499, "CLIENT_DISCONNECTED", "客户端已断开")
            block = chunk.get("body", b"")
            if len(body) + len(block) > self.limit:
                raise BodyRejected(413, "REQUEST_TOO_LARGE", "请求内容超过部署限制")
            body.extend(block)
            if not chunk.get("more_body", False):
                break
        if declared is not None and declared != len(body):
            raise BodyRejected(400, "INVALID_LENGTH", "请求长度不一致")
        return bytes(body)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def reject(status: int, code: str, message: str) -> None:
            scope.setdefault("state", {})["log_code"] = code
            result = JSONResponse(
                {
                    "code": code,
                    "message": message,
                    "data": None,
                    "request_id": scope["state"]["trace"],
                },
                status_code=status,
                headers={"Cache-Control": "no-store"},
            )
            await result(scope, receive, send)

        if not self.allowed(scope):
            await reject(403, "NETWORK_DENIED", "访问来源不在允许范围内")
            return
        method = scope["method"]
        if method in ("GET", "HEAD", "OPTIONS"):
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        lengths = headers.getlist("content-length")
        if lengths and (
            len(lengths) != 1
            or "transfer-encoding" in headers
            or not re.fullmatch(r"[0-9]{1,18}", lengths[0])
        ):
            await reject(400, "INVALID_LENGTH", "请求长度无效")
            return
        path = scope["path"]
        root = scope.get("root_path", "").rstrip("/")
        if root and path.startswith(root + "/"):
            path = path[len(root) :]
        if (method == "POST" and path == "/api/v1/backups/upload") or (
            method == "PUT" and IMAGE_UPLOAD.fullmatch(path)
        ):
            await self.app(scope, receive, send)
            return
        if self.readers.locked():
            await reject(429, "REQUEST_BUSY", "请求处理繁忙，请稍后重试")
            return
        async with self.readers:
            try:
                async with asyncio.timeout(BODY_READ_SECONDS):
                    body: bytes | None = await self.read_body(
                        receive, int(lengths[0]) if lengths else None
                    )
            except TimeoutError:
                await reject(408, "REQUEST_TIMEOUT", "读取请求内容超时")
                return
            except BodyRejected as exc:
                await reject(*exc.args)
                return

            async def replay() -> Message:
                nonlocal body
                if body is None:
                    return await receive()
                content, body = body, None
                return {"type": "http.request", "body": content, "more_body": False}

            await self.app(scope, replay, send)
