"""R27/R08 缩略图缓存、按需重建与图标取景回归。"""

import asyncio
import io
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from PIL import Image
from pydantic import ValidationError


def headers(key: str | None = None) -> dict[str, str]:
    return {"Idempotency-Key": key or str(uuid4())}


def image_bytes(
    width: int = 80,
    height: int = 80,
    color: tuple[int, int, int] = (20, 140, 220),
    *,
    orientation: int | None = None,
    fmt: str = "PNG",
    left: tuple[int, int, int] | None = None,
) -> bytes:
    output = io.BytesIO()
    image = Image.new("RGB", (width, height), color)
    if left is not None:
        # 左半区域用不同颜色，验证水平取景和缩放效果。
        for x in range(width // 2):
            for y in range(height):
                image.putpixel((x, y), left)
    if fmt == "JPEG":
        exif = Image.Exif()
        if orientation is not None:
            exif[0x0112] = orientation
        image.save(output, format="JPEG", quality=95, exif=exif)
    else:
        image.save(output, format=fmt)
    return output.getvalue()


def create_site(client, name: str) -> tuple[str, int]:
    response = client.post(
        "websites",
        json={"url": f"https://{name}.example.com", "name": name},
        headers=headers(),
    )
    assert response.status_code == 201, response.text
    site_id = response.json()["data"]["id"]
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    return site_id, next(row["version"] for row in rows if row["id"] == site_id)


def upload(client, site_id: str, version: int, raw: bytes, *, key: str | None = None, **crop: object):
    query = "&".join([f"version={version}"] + [f"{name}={value}" for name, value in crop.items()])
    return client.put(
        f"websites/{site_id}/icon?{query}",
        content=raw,
        headers={**headers(key), "Content-Type": "application/octet-stream"},
    )


def icon_path(client, site_id: str) -> str:
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    return next(row["icon"] for row in rows if row["id"] == site_id).removeprefix("/api/v1/")


def test_thumbnail_sizes_etag_validation_and_corrupt_source(client, tmp_path, monkeypatch) -> None:
    """48/96/144 独立 ETag 和 304；非法尺寸拒绝；损坏原图返回 503。"""
    storage_root = tmp_path / "files"
    storage_root.mkdir()
    monkeypatch.setenv("ANYDOOR_STORAGE_ROOT", str(storage_root))
    site_id, version = create_site(client, "thumb-sizes")
    assert upload(client, site_id, version, image_bytes(300, 300, (9, 90, 190))).status_code == 200
    path = icon_path(client, site_id)
    original = client.get(path)
    assert original.status_code == 200
    original_etag = original.headers["etag"]
    etags = {}
    side_order = (48, 96, 144)
    for index, side in enumerate(side_order):
        response = client.get(f"{path}?side={side}")
        assert response.status_code == 200, response.text
        assert response.headers["content-type"] == "image/webp"
        with Image.open(io.BytesIO(response.content)) as thumb:
            assert max(thumb.size) <= side
            assert thumb.width == thumb.height
        etags[side] = response.headers["etag"]
        assert etags[side] != original_etag
        cached = client.get(f"{path}?side={side}", headers={"If-None-Match": etags[side]})
        assert cached.status_code == 304 and cached.content == b""
        # 错配已取得的另一尺寸 ETag 不应命中 304。
        if index:
            other = side_order[index - 1]
            assert client.get(
                f"{path}?side={side}", headers={"If-None-Match": etags[other]}
            ).status_code == 200
    assert len(set(etags.values()) | {original_etag}) == 4
    # 非允许尺寸、负数与字符串拒绝。
    for invalid in ("47", "49", "0", "999", "abc"):
        response = client.get(f"{path}?side={invalid}")
        assert response.status_code == 422
        assert response.json()["code"] in {"INVALID_SIZE", "INVALID_INPUT"}
    # 共享占用接口报告缓存条目数与上限。
    usage = client.get("files/usage").json()["data"]["thumbnails"]
    assert usage["items"] == 3 and usage["bytes"] > 0 and usage["limit"] == 8 * 1024**2
    # 损坏原图：原图与缩略图读取 503（或清理后 503），不泄露路径。
    stored = list((storage_root / "objects").rglob("*"))
    object_file = next(item for item in stored if item.is_file())
    object_file.write_bytes(b"corrupt")
    broken = client.get(path)
    assert broken.status_code == 503 and broken.json()["code"] == "FILE_UNAVAILABLE"
    assert str(tmp_path) not in broken.text
    client.delete("cache/thumbnails")
    broken_thumb = client.get(f"{path}?side=48")
    assert broken_thumb.status_code == 503


def test_thumbnail_replacement_reference_and_clear_generation(client, tmp_path, monkeypatch) -> None:
    """替换引用后旧 ETag 失效；清缓存仅清内存、二次重建得到新内容并保留原图。"""
    storage_root = tmp_path / "files"
    storage_root.mkdir()
    monkeypatch.setenv("ANYDOOR_STORAGE_ROOT", str(storage_root))
    a, va = create_site(client, "thumb-a")
    b, vb = create_site(client, "thumb-b")
    first = image_bytes(240, 240, (220, 20, 20))
    second = image_bytes(240, 240, (20, 220, 20))
    assert upload(client, a, va, first).status_code == 200
    assert upload(client, b, vb, first).status_code == 200
    path = icon_path(client, a)
    old = client.get(f"{path}?side=48")
    old_etag = old.headers["etag"]
    # 同图共享缓存：只缓存一个条目。
    assert client.get(f"{icon_path(client, b)}?side=48").status_code == 200
    assert client.get("files/usage").json()["data"]["thumbnails"]["items"] == 1
    # 替换 A 的图标：新网站引用新摘要，旧路径仍为 B 保留并可读取。
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    current = next(row["version"] for row in rows if row["id"] == a)
    assert upload(client, a, current, second).status_code == 200
    new_path = icon_path(client, a)
    assert new_path != path
    new = client.get(f"{new_path}?side=48")
    assert new.status_code == 200 and new.headers["etag"] != old_etag
    assert new.content != old.content
    still_old = client.get(f"{path}?side=48")
    assert still_old.status_code == 200 and still_old.headers["etag"] == old_etag
    # 清缓存接口幂等：清两次均成功，清后 usage 为 0，原图仍可读，后续自动重建。
    for _ in range(2):
        cleared = client.delete("cache/thumbnails")
        assert cleared.status_code == 200 and cleared.json()["code"] == "SUCCESS"
    assert client.get("files/usage").json()["data"]["thumbnails"] == {
        "items": 0,
        "bytes": 0,
        "limit": 8 * 1024**2,
    }
    assert client.get(new_path).status_code == 200
    rebuilt = client.get(f"{new_path}?side=96")
    assert rebuilt.status_code == 200 and rebuilt.content != new.content
    assert client.get("files/usage").json()["data"]["thumbnails"]["items"] == 1


def test_thumbnail_cache_lru_limits_generation_concurrency(monkeypatch) -> None:
    """8 MiB 与 512 项双重上限、LRU 淘汰、并发合并和 clear 后旧解码不回填。"""
    from app.services import thumbnails as module
    from app.services.files import LocalStorage

    puts = {}

    class MemoryStorage:
        def read(self, digest: str, size: int) -> bytes:
            return puts[digest][:size]

        def put(self, digest: str, data: bytes) -> bool:
            puts[digest] = data
            return True

        def discard_new(self, digest: str) -> None:
            puts.pop(digest, None)

    storage = MemoryStorage()
    cache = module.ThumbnailCache()

    async def run() -> None:
        # 512 项上限：使用小体积假负载直接写入读取路径。
        original_resize = module._resize
        calls = 0

        def tiny_resize(store, digest, size, side):
            nonlocal calls
            calls += 1
            return b"x" * 10

        monkeypatch.setattr(module, "_resize", tiny_resize)
        for index in range(515):
            await cache.get(storage, f"{index:064x}", 10, 48)
        usage = cache.usage()
        assert usage["items"] == 512 and usage["bytes"] == 5120
        assert (f"{0:064x}", 48) not in cache._entries
        assert (f"{514:064x}", 48) in cache._entries
        # LRU：访问旧项后淘汰新项。
        cache.clear()
        for index in range(512):
            await cache.get(storage, f"{index:064x}", 10, 48)
        await cache.get(storage, f"{0:064x}", 10, 48)
        await cache.get(storage, f"{999:064x}", 10, 48)
        assert (f"{0:064x}", 48) in cache._entries
        assert (f"{999:064x}", 48) in cache._entries
        assert (f"{1:064x}", 48) not in cache._entries
        # 字节上限：每项 300 KiB，27 项超过 8 MiB，上限内只保留 27。
        cache.clear()
        monkeypatch.setattr(module, "_resize", lambda store, digest, size, side: b"y" * (300 * 1024))
        for index in range(30):
            await cache.get(storage, f"{index:064x}", 10, 48)
        usage = cache.usage()
        assert usage["bytes"] <= module.CACHE_BYTES
        assert usage["items"] == module.CACHE_BYTES // (300 * 1024)
        # 并发合并：同一资源同尺寸只解码一次。
        cache.clear()
        monkeypatch.setattr(module, "_resize", tiny_resize)
        calls = 0
        results = await asyncio.gather(
            *[cache.get(storage, "a" * 64, 10, 48) for _ in range(8)]
        )
        assert all(result == b"x" * 10 for result in results)
        assert calls == 1 and cache.usage()["items"] == 1
        # clear 在途：开始解码后清除，结果仍返回但不回填新一代缓存。
        cache.clear()
        started = asyncio.Event()
        release = asyncio.Event()

        def slow_resize(store, digest, size, side):
            return b"z" * 20

        async def instrumented(store, digest, size, side):
            started.set()
            await release.wait()
            return b"z" * 20

        async def slow_get():
            return await cache.get(storage, "b" * 64, 10, 48)

        # 用线程内事件阻塞实际解码，验证 generation 比较路径。
        import threading

        thread_started = threading.Event()
        thread_release = threading.Event()

        def blocking_resize(store, digest, size, side):
            thread_started.set()
            thread_release.wait(2)
            return b"z" * 20

        monkeypatch.setattr(module, "_resize", blocking_resize)
        task = asyncio.create_task(slow_get())
        await asyncio.to_thread(thread_started.wait, 2)
        cache.clear()
        thread_release.set()
        result = await task
        assert result == b"z" * 20
        assert cache.usage()["items"] == 0
        # 非法尺寸在进入锁与线程前即拒绝。
        with pytest.raises(ValueError):
            await cache.get(storage, "c" * 64, 10, 50)
        # 非动画、尺寸超 256 的 WebP 源可安全缩至请求尺寸并返回。
        monkeypatch.setattr(module, "_resize", original_resize)
        big = io.BytesIO()
        Image.new("RGB", (300, 300), (1, 2, 3)).save(big, format="WEBP")
        puts["d" * 64] = big.getvalue()
        resized = await cache.get(storage, "d" * 64, len(big.getvalue()), 48)
        with Image.open(io.BytesIO(resized)) as image:
            assert image.size == (48, 48)

    asyncio.run(run())
    assert LocalStorage is not None


def test_icon_crop_center_edges_zoom_exif_and_retry(client, tmp_path, monkeypatch) -> None:
    """x/y/zoom 取景作用于 EXIF 后像素；边缘/缩放结果不同；越界 422；同键重试与参数变化。"""
    storage_root = tmp_path / "files"
    storage_root.mkdir()
    monkeypatch.setenv("ANYDOOR_STORAGE_ROOT", str(storage_root))
    site_id, version = create_site(client, "crop-site")
    # 左侧红色、右侧蓝色的横图：默认居中会同时取到两色，x=0 取左侧红，x=100 取右侧蓝。
    horizontal = image_bytes(300, 120, (0, 0, 220), left=(220, 0, 0))
    default = upload(client, site_id, version, horizontal)
    assert default.status_code == 200, default.text
    def center_pixel(path: str) -> tuple[int, int, int]:
        raw = client.get(path + "?side=144").content
        with Image.open(io.BytesIO(raw)) as image:
            pixel = image.convert("RGB").getpixel((image.width // 2, image.height // 2))
            return tuple(int(value) for value in pixel)

    # 默认居中：中心在红蓝交界附近；单独取左/右边缘得到明显不同的颜色。
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    current = next(row["version"] for row in rows if row["id"] == site_id)
    left = upload(client, site_id, current, horizontal, x=0, y=50, zoom=100)
    assert left.status_code == 200
    left_color = center_pixel(icon_path(client, site_id))
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    current = next(row["version"] for row in rows if row["id"] == site_id)
    right = upload(client, site_id, current, horizontal, x=100, y=50, zoom=100)
    assert right.status_code == 200
    right_color = center_pixel(icon_path(client, site_id))
    assert left_color[0] > left_color[2] and right_color[2] > right_color[0]
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    current = next(row["version"] for row in rows if row["id"] == site_id)
    zoomed = upload(client, site_id, current, horizontal, x=0, y=50, zoom=200)
    assert zoomed.status_code == 200
    zoomed_color = center_pixel(icon_path(client, site_id))
    assert zoomed_color[0] > zoomed_color[2]
    # 竖图 y 边缘：顶部绿色、底部红色。
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    current = next(row["version"] for row in rows if row["id"] == site_id)
    # 手动构造顶部绿色、底部红色的竖图。
    image = Image.new("RGB", (120, 300), (220, 0, 0))
    for x in range(120):
        for y in range(150):
            image.putpixel((x, y), (0, 220, 0))
    out = io.BytesIO()
    image.save(out, format="PNG")
    top = upload(client, site_id, current, out.getvalue(), x=50, y=0, zoom=100)
    assert top.status_code == 200
    top_color = center_pixel(icon_path(client, site_id))
    assert top_color[1] > top_color[0]
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    current = next(row["version"] for row in rows if row["id"] == site_id)
    bottom = upload(client, site_id, current, out.getvalue(), x=50, y=100, zoom=100)
    assert bottom.status_code == 200
    bottom_color = center_pixel(icon_path(client, site_id))
    assert bottom_color[0] > bottom_color[1]
    # EXIF 方向 6（旋转 90°）后取景：先校正再裁切。
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    current = next(row["version"] for row in rows if row["id"] == site_id)
    exif_image = Image.new("RGB", (300, 120), (0, 0, 220))
    for x in range(150):
        for y in range(120):
            exif_image.putpixel((x, y), (220, 0, 0))
    exif_buf = io.BytesIO()
    exif = Image.Exif()
    exif[0x0112] = 6
    exif_image.save(exif_buf, format="JPEG", quality=95, exif=exif)
    rotated = upload(client, site_id, current, exif_buf.getvalue(), x=50, y=0, zoom=100)
    assert rotated.status_code == 200
    rotated_color = center_pixel(icon_path(client, site_id))
    # EXIF 旋转后顶边对应原图左侧（红色）。
    assert rotated_color[0] > rotated_color[2]
    # 越界参数 422 且不更新图标或版本。
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    current = next(row["version"] for row in rows if row["id"] == site_id)
    before_icon = next(row["icon"] for row in rows if row["id"] == site_id)
    for bad in ({"x": -1}, {"x": 101}, {"y": -1}, {"y": 101}, {"zoom": 99}, {"zoom": 401}):
        response = upload(client, site_id, current, image_bytes(100, 100), **bad)
        assert response.status_code == 422, (bad, response.text)
    # 同键相同参数重试幂等，不同参数同键冲突。
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    current = next(row["version"] for row in rows if row["id"] == site_id)
    key = str(uuid4())
    # 非均匀内容确保不同取景产生不同摘要，才能验证同键不同参数冲突。
    img = image_bytes(150, 150, (10, 200, 30), left=(200, 10, 30))
    first_version = current
    first = upload(client, site_id, first_version, img, key=key, x=20, y=40, zoom=150)
    assert first.status_code == 200, first.text
    # 同键同版本同参数重放复用原响应，不重复写入（浏览器超时重试保持旧版本）。
    replay = upload(client, site_id, first_version, img, key=key, x=20, y=40, zoom=150)
    assert replay.status_code == 200 and replay.json()["data"]["id"] == site_id
    conflict = upload(client, site_id, first_version, img, key=key, x=30, y=40, zoom=150)
    assert conflict.status_code == 409
    assert before_icon != next(
        row["icon"] for row in client.get("catalog?page_size=200").json()["data"]["items"]
        if row["id"] == site_id
    )


def test_s3_environment_injection_and_missing_config_failure(tmp_path) -> None:
    """S3 环境变量只进入 S3Settings，缺参/缺 SDK 明确失败且不回退本地。"""
    from app.services.s3_storage import S3Settings, S3Storage

    base = {
        "ANYDOOR_S3_ENDPOINT": "https://s3.example.com",
        "ANYDOOR_S3_BUCKET": "anydoor-bucket",
        "ANYDOOR_S3_ACCESS_KEY": "test-access",
        "ANYDOOR_S3_SECRET_KEY": "test-secret",
    }
    saved = {key: os.environ.get(key) for key in base}
    try:
        os.environ.update(base)
        settings = S3Settings()
        assert str(settings.endpoint) == "https://s3.example.com/"
        assert settings.bucket == "anydoor-bucket"
        assert settings.access_key.get_secret_value() == "test-access"
        assert "test-secret" not in repr(settings)
        # 缺 bucket 等必填参数直接验证失败。
        os.environ.pop("ANYDOOR_S3_BUCKET")
        with pytest.raises(ValidationError):
            S3Settings()
        os.environ["ANYDOOR_S3_BUCKET"] = "anydoor-bucket"
        # 非 HTTPS/带路径/带凭据拒绝。
        for endpoint in ("http://s3.example.com", "https://u:p@s3.example.com", "https://s3.example.com/path"):
            os.environ["ANYDOOR_S3_ENDPOINT"] = endpoint
            with pytest.raises(ValidationError):
                S3Settings()
        os.environ["ANYDOOR_S3_ENDPOINT"] = "https://s3.example.com"
        # 当前环境未安装 boto3：初始化必须报 RuntimeError，不回退本地。
        try:
            import boto3  # noqa: F401
        except ImportError:
            with pytest.raises(RuntimeError, match="boto3"):
                S3Storage(settings)
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    assert tmp_path.exists()


def test_serve_init_rejects_existing_old_and_replays(tmp_path) -> None:
    """部署入口只初始化全新 SQLite；重复初始化、旧库和部分迁移不自动重放。"""
    backend = Path(__file__).resolve().parents[1]
    # 使用子进程隔离导入的 engine 单例，随机独立目录。
    db_path = tmp_path / "fresh" / "catalog.db"
    env = dict(os.environ)
    env.update(
        ANYDOOR_DATABASE_URL="sqlite+aiosqlite:///" + db_path.as_posix(),
        ANYDOOR_BACKUP_ROOT=str(tmp_path / "backups"),
        ANYDOOR_STORAGE_ROOT=str(tmp_path / "files"),
        PYTHONPATH=str(backend),
    )
    (tmp_path / "backups").mkdir(exist_ok=True)
    (tmp_path / "files").mkdir(exist_ok=True)
    first = subprocess.run(
        [sys.executable, "-m", "app.serve", "--init"],
        cwd=backend,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert first.returncode == 0, first.stderr + first.stdout
    assert db_path.is_file()
    second = subprocess.run(
        [sys.executable, "-m", "app.serve", "--init"],
        cwd=backend,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert second.returncode != 0
    assert "已存在" in (second.stderr + second.stdout)
    # 损坏/旧版本库：正常启动（非 --init）不得自动迁移。
    import sqlite3
    with sqlite3.connect(db_path) as db:
        db.execute("UPDATE alembic_version SET version_num='0009'")
    old = subprocess.run(
        [sys.executable, "-m", "app.serve"],
        cwd=backend,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert old.returncode != 0
    assert "版本不匹配" in (old.stderr + old.stdout)
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == ("0009",)
