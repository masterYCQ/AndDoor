"""R26/R32：对已提交的网址做受限、无状态的元数据读取。"""

import asyncio
import base64
import ipaddress
import json
import re
import socket
from html.parser import HTMLParser
from io import BytesIO
from threading import BoundedSemaphore
from urllib.parse import SplitResult, quote, urljoin, urlsplit

import h11
from PIL import Image
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.services.svg_icon import rasterize_svg_icon

_PAGE_LIMIT = 512 * 1024
_ICON_LIMIT = 256 * 1024
_MANIFEST_LIMIT = 64 * 1024
_ASSET_SECONDS = 2
_MANIFEST_SECONDS = 0.75
_MAX_ICON_DECLARATIONS = 16
_MAX_ICON_READS = 3
_ICON_SIDE = 128
_SIZE = re.compile(r"([0-9]{1,4})[xX]([0-9]{1,4})")
_HEADER_LIMIT = 16384
_TIMEOUT = 8
_SLOTS = BoundedSemaphore(4)
_ERROR = "无法安全获取网站信息，请手动补充。"


class _Policy(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ANYDOOR_METADATA_")
    hosts: str = ""


def _origin(url: SplitResult) -> tuple[str, str, int]:
    host = url.hostname
    if (
        url.scheme not in ("http", "https")
        or not host
        or url.username is not None
        or "%" in host
        or "\\" in url.netloc
        or url.port == 0
    ):
        raise ValueError(_ERROR)
    return (
        url.scheme,
        host.encode("idna").decode("ascii").lower(),
        url.port or (443 if url.scheme == "https" else 80),
    )


async def _resolve(host: str, port: int) -> str:
    allowed = {item.strip().lower() for item in _Policy().hosts.split(",")}
    if host not in allowed or host in {"metadata.google.internal", "localhost"}:
        raise ValueError(_ERROR)
    answers = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    # 允许显式授权的内网服务；混合结果中出现特殊地址也整体拒绝。
    for *_, address in answers:
        ip = ipaddress.ip_address(str(address[0]))
        if (
            ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_unspecified
            or ip.is_reserved
            or str(ip) in {"100.100.100.200", "168.63.129.16", "fd00:ec2::254"}
            or (
                isinstance(ip, ipaddress.IPv6Address)
                and (ip.ipv4_mapped or ip.sixtofour or ip.teredo)
            )
            or (ip.version == 4 and ip.packed[0] == 0)
        ):
            raise ValueError(_ERROR)
    if not answers:
        raise ValueError(_ERROR)
    return str(answers[0][4][0])


async def _body(reader: asyncio.StreamReader, protocol: h11.Connection, limit: int) -> bytes:
    body = bytearray()
    remaining = limit + _HEADER_LIMIT
    while True:
        event = protocol.next_event()
        if event is h11.NEED_DATA:
            block = await reader.read(8192)
            remaining -= len(block)
            if remaining < 0:
                raise ValueError(_ERROR)
            protocol.receive_data(block)
        elif isinstance(event, h11.Response):
            headers = dict(event.headers)
            if (
                event.status_code != 200
                or b"content-encoding" in headers
                or int(headers.get(b"content-length", b"0")) > limit
            ):
                raise ValueError(_ERROR)
        elif isinstance(event, h11.Data):
            if len(body) + len(event.data) > limit:
                raise ValueError(_ERROR)
            body.extend(event.data)
        elif isinstance(event, h11.EndOfMessage):
            return bytes(body)
        else:
            raise ValueError(_ERROR)


async def _read(url: SplitResult, address: str, limit: int) -> bytes:
    scheme, host, port = _origin(url)
    secure = scheme == "https"
    authority = f"[{host}]" if ":" in host else host
    if url.port:
        authority += f":{port}"
    target = quote(url.path or "/", safe="/%:@!$&'()*+,;=-._~")
    if url.query:
        target += "?" + quote(url.query, safe="/%?:@!$&'()*+,;=-._~")
    protocol = h11.Connection(h11.CLIENT, max_incomplete_event_size=_HEADER_LIMIT)
    request = protocol.send(
        h11.Request(
            method="GET",
            target=target,
            headers=[("Host", authority), ("Connection", "close"), ("Accept-Encoding", "identity")],
        )
    )
    protocol.send(h11.EndOfMessage())
    # 固定已校验的数字地址，原主机仅用于 Host、SNI 和证书验证；不读取代理或认证配置。
    reader, writer = await asyncio.open_connection(
        address, port, ssl=secure, server_hostname=host if secure else None
    )
    try:
        writer.write(request or b"")
        await writer.drain()
        return await _body(reader, protocol, limit)
    finally:
        writer.close()


class _Head(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.site_name = ""
        self.og_description = ""
        self.title = ""
        self.in_title = False
        self.description = ""
        self.manifest = ""
        self.icons: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        fields = {key: value or "" for key, value in attrs}
        if tag == "title":
            self.in_title = True
        elif tag == "meta" and fields.get("property", "").lower() == "og:site_name":
            self.site_name = fields.get("content", "").strip()
        elif tag == "meta" and fields.get("property", "").lower() == "og:description":
            self.og_description = fields.get("content", "").strip()
        elif tag == "meta" and fields.get("name", "").lower() == "description":
            self.description = fields.get("content", "")
        elif tag == "link":
            rel = fields.get("rel", "").lower().split()
            href = fields.get("href", "").strip()
            if not href or len(href) > 4096:
                return
            if "manifest" in rel and not self.manifest:
                self.manifest = href
            if {"icon", "apple-touch-icon", "apple-touch-icon-precomposed"}.intersection(
                rel
            ) and len(self.icons) < _MAX_ICON_DECLARATIONS:
                self.icons.append((href, fields.get("sizes", "")))

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self.in_title = False

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title += data[: 160 - len(self.title)]


def _png(raw: bytes) -> str:
    if raw.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"<"):
        bitmap = rasterize_svg_icon(raw, _ICON_SIDE)
    else:
        with Image.open(BytesIO(raw), formats=["PNG", "JPEG", "ICO", "GIF", "WEBP"]) as image:
            if image.width * image.height > 1024 * 1024:
                raise ValueError(_ERROR)
            bitmap = image.convert("RGBA")
            bitmap.thumbnail((_ICON_SIDE, _ICON_SIDE))
    bitmap.info.clear()
    output = BytesIO()
    bitmap.save(output, format="PNG")
    return "data:image/png;base64," + base64.b64encode(output.getvalue()).decode("ascii")


def _asset_url(base: str, href: str) -> SplitResult | None:
    """附属资源必须留在原站点，使用同一次 DNS 校验的连接地址。"""
    if not href or len(href) > 4096:
        return None
    try:
        candidate = urlsplit(urljoin(base, href))._replace(fragment="")
        return candidate if _origin(candidate) == _origin(urlsplit(base)) else None
    except ValueError:
        return None


def _icon_rank(sizes: str) -> tuple[int, int]:
    """优先选足够清晰且接近使用尺寸的图片，其次选声明较大的小图。"""
    ranks = []
    for width, height in _SIZE.findall(sizes[:256]):
        side = min(int(width), int(height))
        if side:
            ranks.append((0, side - _ICON_SIDE) if side >= _ICON_SIDE else (1, _ICON_SIDE - side))
    return min(ranks, default=(2, 0))


async def _manifest(url: SplitResult, address: str) -> tuple[str, list[tuple[str, str]]]:
    """只读取清单的名称和前几个图标声明，忽略运行与导航配置。"""
    try:
        async with asyncio.timeout(_MANIFEST_SECONDS):
            document = json.loads(await _read(url, address, _MANIFEST_LIMIT))
    except (OSError, ValueError, RecursionError, h11.ProtocolError):
        return "", []
    if not isinstance(document, dict):
        return "", []
    name = document.get("name")
    icons = document.get("icons")
    declarations = []
    if isinstance(icons, list):
        for entry in icons[:_MAX_ICON_DECLARATIONS]:
            if isinstance(entry, dict) and isinstance(entry.get("src"), str):
                sizes = entry.get("sizes")
                declarations.append((entry["src"].strip(), sizes if isinstance(sizes, str) else ""))
    return (name.strip() if isinstance(name, str) else ""), declarations


async def _icons(candidates: dict[SplitResult, tuple[int, int]], address: str) -> str:
    for icon in sorted(candidates, key=candidates.__getitem__)[:_MAX_ICON_READS]:
        try:
            raw = await _read(icon, address, _ICON_LIMIT)
            return await asyncio.to_thread(_png, raw)
        except (
            OSError,
            ValueError,
            h11.ProtocolError,
            Image.DecompressionBombError,
            SyntaxError,
            EOFError,
        ):
            continue
    return ""


async def _fetch(url: str) -> dict[str, str]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _TIMEOUT - 0.05
    page = urlsplit(url)
    origin = _origin(page)
    address = await _resolve(origin[1], origin[2])
    raw = await _read(page, address, _PAGE_LIMIT)
    head = _Head()
    head.feed(raw.decode("utf-8", errors="replace"))
    head.close()
    candidates: dict[SplitResult, tuple[int, int]] = {}
    manifest_name = icon = ""
    if loop.time() < deadline:
        try:
            async with asyncio.timeout_at(min(deadline, loop.time() + _ASSET_SECONDS)):
                manifest_url = _asset_url(url, head.manifest)
                sources = [(url, head.icons)]
                if manifest_url is not None:
                    manifest_name, manifest_icons = await _manifest(manifest_url, address)
                    sources.append((manifest_url.geturl(), manifest_icons))
                for base, declarations in sources:
                    for href, sizes in declarations:
                        if (candidate := _asset_url(base, href)) is not None:
                            rank = _icon_rank(sizes)
                            candidates[candidate] = min(rank, candidates.get(candidate, rank))
                # 未声明图标时仍可读取站点惯用路径，继续沿用同源连接和候选数上限。
                favicon = page._replace(path="/favicon.ico", query="", fragment="")
                candidates.setdefault(favicon, (3, 0))
                icon = await _icons(candidates, address)
        except TimeoutError:
            # 附属资源用尽自己的时间预算时，仍可保存已解析的字段。
            icon = ""
    result = {
        "name": " ".join((head.site_name or manifest_name or head.title).split())[:160],
        "description": " ".join((head.og_description or head.description).split())[:2000],
        "icon": icon,
    }
    return {key: value for key, value in result.items() if value}


async def fetch_metadata(url: str) -> dict[str, str]:
    """获取调用方已入库的网站信息；无有效字段、超限或安全检查失败时抛出 ValueError。"""
    if not isinstance(url, str) or len(url) > 4096 or not _SLOTS.acquire(blocking=False):
        raise ValueError(_ERROR)
    try:
        async with asyncio.timeout(_TIMEOUT):
            result = await _fetch(url)
            if not result:
                raise ValueError(_ERROR)
            return result
    except (
        OSError,
        ValueError,
        h11.ProtocolError,
        Image.DecompressionBombError,
        SyntaxError,
        AssertionError,
        EOFError,
        OverflowError,
    ) as exc:
        raise ValueError(_ERROR) from exc
    finally:
        _SLOTS.release()
