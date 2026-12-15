import re
from ipaddress import IPv6Address
from urllib.parse import urlsplit, urlunsplit


def normalize_url(raw: str) -> str:
    """统一网址判重键，保留路径大小写、查询串和片段。"""
    value = raw.strip()
    if not value or re.search(r"[\s\x00-\x1f\x7f\\]", value):
        raise ValueError("网址不能为空或包含空格及控制字符")
    parsed = urlsplit(value if "://" in value else "http://" + value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or "@" in parsed.netloc:
        raise ValueError("仅允许不带凭据的 HTTP 或 HTTPS 网址")
    host = parsed.hostname.encode("idna").decode("ascii").lower()
    if ":" in host:
        if "%" in host or not parsed.netloc.endswith(("]", f":{parsed.port}")):
            raise ValueError("无效的 IPv6 地址")
        host = f"[{IPv6Address(host)}]"
    elif not re.fullmatch(r"[a-z0-9._-]+", host) or not host.strip("."):
        raise ValueError("无效的主机名")
    port = parsed.port
    if port == 0 or parsed.netloc.endswith(":"):
        raise ValueError("端口无效")
    if port and port != (443 if parsed.scheme == "https" else 80):
        host += f":{port}"
    return urlunsplit((parsed.scheme, host, parsed.path or "/", parsed.query, parsed.fragment))
