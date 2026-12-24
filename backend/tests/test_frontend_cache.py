"""R28 前端部署静态 HTTP 缓存的隔离验证。"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.frontend_assets import IMMUTABLE_ASSET_CACHE, VITE_ASSET_NAME, FrontendAssets


def test_frontend_assets_entry_revalidation_and_fingerprinted_immutable(tmp_path: Path) -> None:
    """入口 no-cache 可 304；Vite 指纹资源一年 immutable，普通资源变更后重验证。"""
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><html><body>AnyDoor</body></html>", encoding="utf-8")
    asset = dist / "assets" / "index-DWxaaump.js"
    asset.write_text("console.log('v1')", encoding="utf-8")
    plain = dist / "favicon.ico"
    plain.write_bytes(b"icon-v1")
    other = dist / "assets" / "logo.png"
    other.write_bytes(b"logo-v1")
    # 仅 assets/<name>-8chars.ext 为指纹命名。
    assert VITE_ASSET_NAME.fullmatch("index-DWxaaump.js")
    assert not VITE_ASSET_NAME.fullmatch("logo.png")
    assert not VITE_ASSET_NAME.fullmatch("index-short.js")
    app = FastAPI()
    app.mount("/", FrontendAssets(directory=dist, html=True))
    with TestClient(app, base_url="http://testserver") as client:
        # 根入口与 /index.html 都返回 no-cache，且带 ETag。
        for path in ("/", "/index.html"):
            response = client.get(path)
            assert response.status_code == 200, (path, response.text)
            assert response.headers["cache-control"] == "no-cache"
            assert response.headers["etag"]
            assert response.headers["content-type"].startswith("text/html")
            conditional = client.get(path, headers={"If-None-Match": response.headers["etag"]})
            assert conditional.status_code == 304
            assert conditional.headers["cache-control"] == "no-cache"
            assert conditional.headers["etag"] == response.headers["etag"]
            assert conditional.content == b""
        # 缺口令资源返回 no-cache；变更后 ETag 变化；304 保留策略。
        for path in ("/favicon.ico", "/assets/logo.png"):
            first = client.get(path)
            assert first.status_code == 200
            assert first.headers["cache-control"] == "no-cache"
            cached = client.get(path, headers={"If-None-Match": first.headers["etag"]})
            assert cached.status_code == 304 and cached.headers["cache-control"] == "no-cache"
            (dist / path.lstrip("/")).write_bytes(b"changed-content")
            changed = client.get(path, headers={"If-None-Match": first.headers["etag"]})
            assert changed.status_code == 200 and changed.content == b"changed-content"
            assert changed.headers["etag"] != first.headers["etag"]
            assert changed.headers["cache-control"] == "no-cache"
        # 指纹资源一年 immutable，304 仍保留同策略与 ETag。
        first = client.get("/assets/index-DWxaaump.js")
        assert first.status_code == 200
        assert first.headers["cache-control"] == IMMUTABLE_ASSET_CACHE
        assert "max-age=31536000" in first.headers["cache-control"] and "immutable" in first.headers["cache-control"]
        cached = client.get("/assets/index-DWxaaump.js", headers={"If-None-Match": first.headers["etag"]})
        assert cached.status_code == 304 and cached.headers["cache-control"] == IMMUTABLE_ASSET_CACHE
        # HEAD 与 GET 同策略，无正文。
        head = client.head("/assets/index-DWxaaump.js")
        assert head.status_code == 200 and head.content == b""
        assert head.headers["cache-control"] == IMMUTABLE_ASSET_CACHE
        head_entry = client.head("/")
        assert head_entry.status_code == 200 and head_entry.headers["cache-control"] == "no-cache"
        # 指纹资源文件内容变化也不改变缓存策略；路径穿越/缺失不返回 200。
        asset.write_text("console.log('v2')", encoding="utf-8")
        changed_asset = client.get("/assets/index-DWxaaump.js")
        assert changed_asset.status_code == 200 and changed_asset.text == "console.log('v2')"
        assert changed_asset.headers["cache-control"] == IMMUTABLE_ASSET_CACHE
        assert client.get("/assets/missing-DWxaaump.js").status_code == 404
        assert client.get("/not-found").status_code == 404


def test_frontend_assets_serves_entry_and_keeps_missing_paths_404(tmp_path: Path) -> None:
    """未使用 SPA history 路由时只提供入口与显式产物，缺失路径和资源保持 404。"""
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html>SPA</html>", encoding="utf-8")
    app = FastAPI()
    app.mount("/", FrontendAssets(directory=dist, html=True))
    with TestClient(app, base_url="http://testserver") as client:
        entry = client.get("/")
        assert entry.status_code == 200 and "SPA" in entry.text
        assert entry.headers["cache-control"] == "no-cache"
        explicit = client.get("/index.html")
        assert explicit.status_code == 200 and "SPA" in explicit.text
        assert explicit.headers["cache-control"] == "no-cache"
        unknown_html = client.get("/settings", headers={"Accept": "text/html"})
        assert unknown_html.status_code == 404
        missing_asset = client.get("/assets/not-there-abcdefgh.js", headers={"Accept": "*/*"})
        assert missing_asset.status_code == 404
        missing_plain = client.get("/missing.txt", headers={"Accept": "text/plain"})
        assert missing_plain.status_code == 404
