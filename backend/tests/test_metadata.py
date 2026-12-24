"""R26/R32：仅替换 DNS 和传输，不建立真实连接。"""

import asyncio
import base64
import socket
from unittest.mock import AsyncMock, Mock

import pytest

from app.services.metadata import fetch_metadata

URL = "https://portal.example/page#private"
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    monkeypatch.setenv("ANYDOOR_METADATA_HOSTS", "portal.example")
    monkeypatch.setattr(socket, "getaddrinfo", Mock(side_effect=RuntimeError))
    monkeypatch.setattr(
        asyncio.BaseEventLoop,
        "getaddrinfo",
        AsyncMock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.5", 443))]),
    )
    connect = AsyncMock(side_effect=RuntimeError)
    monkeypatch.setattr(asyncio, "open_connection", connect)
    return connect


def response(
    body: bytes, headers: bytes = b"200 OK\r\nContent-Type: text/html"
) -> tuple[asyncio.StreamReader, Mock]:
    reader = Mock()
    reader.read = AsyncMock(side_effect=[b"HTTP/1.1 " + headers + b"\r\n\r\n" + body, b""])
    return reader, Mock(drain=AsyncMock(), wait_closed=AsyncMock())


def test_disabled_before_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANYDOOR_METADATA_HOSTS")
    with pytest.raises(ValueError, match="手动"):
        asyncio.run(fetch_metadata(URL))
    resolver = asyncio.BaseEventLoop.getaddrinfo
    assert isinstance(resolver, AsyncMock)
    resolver.assert_not_called()


@pytest.mark.parametrize(
    "url", ["file:///x", "https://bad.portal.example", "https://user:pass@portal.example"]
)
def test_requires_exact_allowed_host_without_credentials(url: str) -> None:
    with pytest.raises(ValueError, match="手动"):
        asyncio.run(fetch_metadata(url))


@pytest.mark.parametrize(
    "ip",
    ["169.254.169.254", "127.0.0.1", "::ffff:169.254.169.254", "fd00:ec2::254", "100.100.100.200"],
)
def test_rejects_mixed_dns_answers(ip: str) -> None:
    resolver = asyncio.BaseEventLoop.getaddrinfo
    assert isinstance(resolver, AsyncMock)
    resolver.return_value.append((0, 0, 0, "", (ip, 443)))
    with pytest.raises(ValueError, match="手动"):
        asyncio.run(fetch_metadata(URL))


def test_pins_address_preserves_tls_and_reencodes_icon(offline: AsyncMock) -> None:
    page = response(
        b'<script><title>fake</title></script><title>A &amp; B</title><meta name="description" content="  Hello  "><link rel="icon" href="/image.png">'
    )
    offline.side_effect = [page, response(PNG + b"secret", b"200 OK\r\nContent-Type: image/png")]
    result = asyncio.run(fetch_metadata(URL))
    icon = result.pop("icon")
    assert result == {"name": "A & B", "description": "Hello"}
    assert icon.startswith("data:image/png;base64,")
    assert b"secret" not in base64.b64decode(icon.split(",")[1])
    for call in offline.call_args_list:
        assert call.args == ("192.0.2.5", 443)
        assert call.kwargs["server_hostname"] == "portal.example"
    request = page[1].write.call_args.args[0]
    assert b"GET /page HTTP/1.1" in request and b"private" not in request


def test_ignores_external_icon_and_empty_fields(offline: AsyncMock) -> None:
    # ???????????????? apple-touch-icon?favicon.ico ?????? 404?
    offline.side_effect = [
        response(
            b'<title> </title><meta name=description content=OK><link rel=icon href="https://else.example/i">'
        ),
        response(b"", b"404 Not Found"),
        response(b"", b"404 Not Found"),
    ]
    assert asyncio.run(fetch_metadata(URL)) == {"description": "OK"}


@pytest.mark.parametrize(
    "headers",
    [
        b"302 Found\r\nLocation: https://else.example/",
        b"200 OK\r\nContent-Length: 99999999",
        b"200 OK\r\nContent-Encoding: gzip",
    ],
)
def test_rejects_redirect_and_unsafe_bodies(offline: AsyncMock, headers: bytes) -> None:
    offline.side_effect = [response(b"<title>secret</title>", headers)]
    with pytest.raises(ValueError, match="手动") as error:
        asyncio.run(fetch_metadata(URL))
    assert "secret" not in str(error.value)


def test_open_graph_survives_missing_icon(offline: AsyncMock) -> None:
    offline.side_effect = [
        response(b'<title>fallback</title><meta property="og:site_name" content="Portal"><meta property="og:description" content="Preferred"><meta name="description" content="other"><link rel="icon" href="/missing">'),
        response(b"", b"404 Not Found"),
        response(b"", b"404 Not Found"),
        response(b"", b"404 Not Found"),
    ]
    assert asyncio.run(fetch_metadata(URL)) == {"name": "Portal", "description": "Preferred"}


def test_invalid_icon_is_not_returned(offline: AsyncMock) -> None:
    # ???????????????????????????????
    offline.side_effect = [
        response(b"<title>Portal</title><link rel=icon href='/x'>"),
        response(b"<svg/>"),
        response(b"", b"404 Not Found"),
        response(b"", b"404 Not Found"),
    ]
    assert asyncio.run(fetch_metadata(URL)) == {"name": "Portal"}


def test_times_out_and_releases_slot(offline: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    started = time.monotonic()

    async def stalled(*args: object, **kwargs: object) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr("app.services.metadata._TIMEOUT", 0.01)
    offline.side_effect = stalled
    with pytest.raises(ValueError) as error:
        asyncio.run(asyncio.wait_for(fetch_metadata(URL), timeout=5))
    assert isinstance(error.value.__cause__, (TimeoutError, asyncio.TimeoutError))
    assert time.monotonic() - started < 4
    monkeypatch.setattr("app.services.metadata._TIMEOUT", 1)
    offline.side_effect = [
        response(b"<title>OK</title>"),
        response(b"", b"404 Not Found"),
        response(b"", b"404 Not Found"),
    ]
    assert asyncio.run(fetch_metadata(URL)) == {"name": "OK"}


def _ok_header(extra: bytes = b"") -> bytes:
    return b"200 OK\r\nContent-Type: text/html" + extra


def test_manifest_name_priority_auto_icon_candidates_and_rejection(offline: AsyncMock) -> None:
    """R08?og:site_name ????? Manifest name/title?????/??/?? favicon?"""
    sent: list[bytes] = []
    def pair(method: object, *args: object, **kwargs: object):
        reader, writer = method
        def record(data: bytes) -> None:
            sent.append(data)
        writer.write = record
        return reader, writer

    # Manifest name ?? og:site_name ??? title??????????
    offline.side_effect = [
        pair(response(b'<title>Title</title><link rel="manifest" href="/site.webmanifest"><link rel="icon" href="/declared.png">')),
        pair(response(b'{"name":"Manifest Name"}', b"200 OK\r\nContent-Type: application/manifest+json")),
        pair(response(PNG, b"200 OK\r\nContent-Type: image/png")),
    ]
    result = asyncio.run(fetch_metadata(URL))
    assert result["name"] == "Manifest Name" and result["icon"].startswith("data:image/png;base64,")
    assert any(b"GET /declared.png" in r for r in sent)
    sent.clear()
    # og:site_name ??? Manifest name?manifest ??????????
    offline.side_effect = [
        pair(response(b'<title>Title</title><meta property="og:site_name" content="OG Site"><link rel="manifest" href="/site.webmanifest"><link rel="icon" href="/declared.png">')),
        pair(response(b'{"name":"Manifest"}', b"200 OK\r\nContent-Type: application/manifest+json")),
        pair(response(PNG, b"200 OK\r\nContent-Type: image/png")),
    ]
    got = asyncio.run(fetch_metadata(URL))
    assert got["name"] == "OG Site" and got["icon"].startswith("data:image/png;base64,")
    # ?? JSON ??? name??? title?????????
    for manifest_body in (b"{bad json", b'{"name":" "}', b'{"short_name":"Short"}'):
        offline.side_effect = [
            pair(response(b'<title>Fallback</title><link rel="manifest" href="/site.webmanifest"><link rel="icon" href="/declared.png">')),
            pair(response(manifest_body, b"200 OK\r\nContent-Type: application/manifest+json")),
            pair(response(PNG, b"200 OK\r\nContent-Type: image/png")),
        ]
        got = asyncio.run(fetch_metadata(URL))
        assert got["name"] == "Fallback" and got["icon"].startswith("data:image/png;base64,")
    # ????????? OG ??????? /favicon.ico?404 ?????????
    sent.clear()
    offline.side_effect = [
        pair(response(b'<meta property="og:description" content="Desc"><meta name="description" content="Other">')),
        pair(response(b"", b"404 Not Found")),
    ]
    got = asyncio.run(fetch_metadata(URL))
    assert got == {"description": "Desc"}
    assert any(b"GET /favicon.ico" in r for r in sent)
    # ??????????????????????????????????
    sent.clear()
    offline.side_effect = [
        pair(response(b'<title>T</title><link rel="icon" href="/broken.png">')),
        pair(response(b"<svg/>", b"200 OK\r\nContent-Type: image/svg+xml")),
        pair(response(b"", b"404 Not Found")),
    ]
    got = asyncio.run(fetch_metadata(URL))
    assert got == {"name": "T"}
    assert sum(b"GET " in r for r in sent) == 3
    # ????? apple-touch-icon ???????URL ????????????
    sent.clear()
    offline.side_effect = [
        pair(response(b'<title>T</title><link rel="icon" href="/favicon.ico"><link rel="apple-touch-icon" href="/favicon.ico">')),
        pair(response(PNG, b"200 OK\r\nContent-Type: image/png")),
    ]
    got = asyncio.run(fetch_metadata(URL))
    assert got["icon"].startswith("data:image/png;base64,")
    sent.clear()
    offline.side_effect = [
        pair(response(b'<title>T</title><link rel="icon" href="/favicon.ico"><link rel="apple-touch-icon" href="/apple.png">')),
        pair(response(b"", b"404 Not Found")),
        pair(response(b"", b"404 Not Found")),
    ]
    got = asyncio.run(fetch_metadata(URL))
    assert got == {"name": "T"}
    assert any(b"GET /favicon.ico" in r for r in sent)
    assert any(b"GET /apple.png" in r for r in sent)
    # manifest ??????? favicon ??????????
    sent.clear()
    offline.side_effect = [
        pair(response(b'<title>T</title><link rel="manifest" href="/assets/site.webmanifest">')),
        pair(response(b'{"name":"N","icons":[{"src":"icon.png","sizes":"64x64"}]}', b"200 OK\r\nContent-Type: application/manifest+json")),
        pair(response(PNG, b"200 OK\r\nContent-Type: image/png")),
    ]
    got = asyncio.run(fetch_metadata(URL))
    assert got["name"] == "N" and got["icon"].startswith("data:image/png;base64,")
    assert any(b"GET /assets/icon.png" in r for r in sent)
    # ???? origin ???/???????????? favicon ???
    sent.clear()
    offline.side_effect = [
        pair(response(b'<title>Safe</title><link rel="manifest" href="https://else.example/m.json"><link rel="icon" href="https://else.example/i.png">')),
        pair(response(b"", b"404 Not Found")),
    ]
    got = asyncio.run(fetch_metadata(URL))
    assert got == {"name": "Safe"}
    assert all(b"else.example" not in r for r in sent)
    # ???????160???
    long_name = b"X" * 400
    offline.side_effect = [
        pair(response(b'<title>T</title><link rel="manifest" href="/m.json"><link rel="icon" href="/ok.png">')),
        pair(response(b'{"name":"' + long_name + b'"}', b"200 OK\r\nContent-Type: application/json")),
        pair(response(PNG, b"200 OK\r\nContent-Type: image/png")),
    ]
    got = asyncio.run(fetch_metadata(URL))
    assert len(got["name"]) == 160 and got["icon"].startswith("data:image/png;base64,")
