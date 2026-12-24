"""同源部署的浏览器访问边界。"""

from starlette.datastructures import Headers

# Vue 动态主题及热力图使用内联样式，脚本与 Worker 只允许随部署包提供的资源。
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; base-uri 'none'; object-src 'none'; frame-ancestors 'none'; "
        "form-action 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; font-src 'self'; connect-src 'self'; worker-src 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
    "Cross-Origin-Resource-Policy": "same-origin",
}


def trusted_write(headers: Headers, scheme: str) -> bool:
    """拒绝歧义来源与跨站表单；允许无浏览器来源头的本地 API 客户端。"""
    hosts = headers.getlist("host")
    origins = headers.getlist("origin")
    contexts = headers.getlist("sec-fetch-site")
    if len(hosts) != 1 or len(origins) > 1 or len(contexts) > 1:
        return False
    if contexts and contexts[0] != "same-origin":
        return False
    host = hosts[0].lower()
    default_port = ":443" if scheme == "https" else ":80"
    expected = f"{scheme}://{host.removesuffix(default_port)}"
    if origins:
        return origins[0].lower() in (expected, f"{scheme}://{host}")
    # 老浏览器可能只提供 Referer。缺少来源时禁止简单表单绕过跨域预检。
    refs = headers.getlist("referer")
    if refs:
        return len(refs) == 1 and refs[0].lower().startswith(expected + "/")
    media = headers.get("content-type", "").partition(";")[0].strip().lower()
    return media not in {"application/x-www-form-urlencoded", "text/plain", "multipart/form-data"}
