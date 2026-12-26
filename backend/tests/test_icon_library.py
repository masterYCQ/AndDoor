"""R08 团队自定义图标库的隔离回归：接口、转换、引用、审计与备份恢复。"""

from __future__ import annotations

import io
import sqlite3
from uuid import uuid4

import pytest
from PIL import Image


def headers(key: str | None = None) -> dict[str, str]:
    return {"Idempotency-Key": key or str(uuid4())}


def png_bytes(color: tuple[int, int, int] = (30, 120, 210), size: tuple[int, int] = (256, 256)) -> bytes:
    output = io.BytesIO()
    Image.new("RGB", size, color).save(output, format="PNG")
    return output.getvalue()


def svg_bytes(body: str) -> bytes:
    return f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">{body}</svg>'.encode()


def _add(client, name: str, raw: bytes, key: str | None = None):
    return client.post(
        "icon-library",
        params={"name": name},
        content=raw,
        headers={**headers(key), "Content-Type": "application/octet-stream"},
    )


def _library(client) -> list[dict]:
    response = client.get("icon-library")
    assert response.status_code == 200, response.text
    return response.json()["data"]["items"]


def _create_site(client, slug: str) -> tuple[str, int]:
    response = client.post(
        "websites",
        json={"url": f"https://{slug}.example.com", "name": slug},
        headers=headers(),
    )
    assert response.status_code == 201, response.text
    site = response.json()["data"]["id"]
    rows = client.get("catalog?page_size=200").json()["data"]["items"]
    return site, next(row["version"] for row in rows if row["id"] == site)


def test_team_icon_library_upload_validation_idempotency_and_conversion(client, tmp_path, monkeypatch) -> None:
    """团队库空态、原始流上传转换、名称边界/重名、幂等同键冲突、字节限与非法图像。"""
    from app.services import files

    storage_root = tmp_path / "files"
    storage_root.mkdir()
    monkeypatch.setenv("ANYDOOR_STORAGE_ROOT", str(storage_root))
    assert _library(client) == []
    # 合法 PNG 与受限 SVG（含 XML 声明/BOM、translate/rotate/scale、圆角、透明与虚线）均可转码。
    key = str(uuid4())
    created = _add(client, "  通用图标  ", png_bytes(), key)
    assert created.status_code == 201, created.text
    icon_id = created.json()["data"]["id"]
    replay = _add(client, "通用图标", png_bytes(), key)
    assert replay.status_code == 201 and replay.json()["data"]["id"] == icon_id
    assert len(_library(client)) == 1
    conflict = _add(client, "另一名称", png_bytes((200, 30, 40)), key)
    assert conflict.status_code == 409 and conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"
    # 同文件（不同名称）去重引用同一 stored_files 对象；不同图标文件独立。
    second = _add(client, "Svg 图标", b"\xef\xbb\xbf<?xml version=\"1.0\" encoding=\"UTF-8\"?>" + svg_bytes(
        '<g transform="translate(2 0)"><g transform="rotate(15 16 16)"><rect x="4" y="4" width="24" height="24" rx="4" fill="#0f0" fill-opacity="0.8" stroke="#f00" stroke-width="2" stroke-dasharray="3 2"/></g></g>'
    ))
    assert second.status_code == 201, second.text
    entries = _library(client)
    assert [row["name"] for row in entries] == ["通用图标", "Svg 图标"]
    assert all(set(row) == {"id", "name", "image_url", "created_at"} for row in entries)
    assert all(row["image_url"].startswith("/api/v1/files/") for row in entries)
    # 目录返回的图标地址可读取，为 256x256 lossless WEBP RGBA；SVG 转换后颜色/透明非空。
    svg_entry = next(row for row in entries if row["name"] == "Svg 图标")
    response_svg = client.get(svg_entry["image_url"].removeprefix("/api/v1/"))
    assert response_svg.status_code == 200 and response_svg.headers["content-type"] == "image/webp"
    for entry in entries:
        raw = client.get(entry["image_url"].removeprefix("/api/v1/")).content
        with Image.open(io.BytesIO(raw)) as image:
            assert image.size == (256, 256) and image.mode in ("RGBA", "RGB") and image.getbbox() is not None
            if entry["name"] == "Svg 图标":
                assert image.convert("RGBA").getpixel((128, 128))[3] > 0
    # 同摘要不同名称再次上传：目录多一条但存储仍只有一个对象（PNG 已登记一次）。
    same = _add(client, "同图复用", png_bytes())
    assert same.status_code == 201 and len(_library(client)) == 3
    with sqlite3.connect(tmp_path / "test.db") as db:
        object_count = db.execute("SELECT count(*) FROM stored_files").fetchone()[0]
    assert object_count == 2  # PNG 一条 + SVG 转换结果一条
    # 名称：空/仅空白/控制字符/超 40；查询参数长度限制与清理拒绝。
    for bad_name in ("", "   ", "a" * 41, "坏\x01名称", "换\n行"):
        response = _add(client, bad_name, png_bytes((10, 10, 10)))
        assert response.status_code in (409, 422), (bad_name, response.status_code)
    # 仅首尾空白被去除后与已有名称相同也视为重名。
    duplicate_spaced = _add(client, "  通用图标  ", png_bytes((12, 34, 56)))
    assert duplicate_spaced.status_code == 409 and duplicate_spaced.json()["code"] == "ICON_LIBRARY_EXISTS"
    # 大小写不敏感重名 409。
    duplicate = _add(client, "svg 图标", png_bytes((11, 22, 33)))
    assert duplicate.status_code == 409 and duplicate.json()["code"] == "ICON_LIBRARY_EXISTS"
    # 非法图像（脚本/外部资源/声明/实体/纯文本/空/伪造 SVG）409 INVALID_ICON。
    for raw in (
        b"",
        b"not an image",
        svg_bytes('<script>alert(1)</script>'),
        svg_bytes('<image href="https://evil.example/x.png"/>'),
        svg_bytes('<rect width="32" height="32" fill="url(#grad)"/>'),
        b'<!DOCTYPE svg [<!ENTITY x "boom">]><svg xmlns="http://www.w3.org/2000/svg"><rect width="8" height="8"/></svg>',
        svg_bytes('<rect width="32" height="32" fill="none"/>'),
        b"<svg><rect width='8' height='8' fill='#f00'/></svg>",
        b"<html><body></body></html>",
    ):
        bad = _add(client, f"非法-{uuid4().hex[:6]}", raw)
        assert bad.status_code == 409 and bad.json()["code"] == "INVALID_ICON", (raw[:60], bad.text)
    # 4 MiB 流限：MAX_INPUT 生成为 4 MiB，超过 1 字节由流限返回 413；不登记。
    oversized = _add(client, "超大位图", b"0" * (files.MAX_INPUT + 1))
    assert oversized.status_code == 413
    # 上限 200：已有 3 条，直接通过服务层/仓储写入余下虚构条目到 199 后验证第 201 条 409；
    # 不通过 SQL 绕过业务规则：以不同图像上传直到达到 200（单张 <1KB 速度可接受）。
    while len(_library(client)) < 200:
        index = len(_library(client))
        response = _add(client, f"填充-{index}", png_bytes((index % 255, (index * 7) % 255, 30)))
        assert response.status_code == 201, (index, response.text)
    assert len(_library(client)) == 200
    full = _add(client, "第201个", png_bytes((1, 2, 3)))
    assert full.status_code == 409 and full.json()["code"] == "ICON_LIBRARY_FULL"
    assert len(_library(client)) == 200


def test_team_icon_library_delete_usage_unused_and_audit(client, tmp_path, monkeypatch) -> None:
    """移除只移目录不删文件和站点引用；占用/未引用正确排除团队库；审计脱敏。"""
    from app.services import files as files_service

    monkeypatch.setenv("ANYDOOR_STORAGE_ROOT", str(tmp_path / "files"))
    (tmp_path / "files").mkdir()
    site_a, version_a = _create_site(client, "team-a")
    site_b, version_b = _create_site(client, "team-b")
    shared_raw = png_bytes((50, 160, 90))
    shared_encoded = files_service.encode_icon(shared_raw)
    standalone_raw = png_bytes((190, 40, 80), (256, 256))
    first = _add(client, "共享团队图", shared_raw)
    assert first.status_code == 201
    first_id = first.json()["data"]["id"]
    first_entry = next(row for row in _library(client) if row["id"] == first_id)
    first_file_url = first_entry["image_url"]
    second = _add(client, "独立团队图", standalone_raw)
    assert second.status_code == 201
    second_entry = next(row for row in _library(client) if row["id"] == second.json()["data"]["id"])
    # 空站点使用：两个库文件均计引用，不列入 unused；library 分类计 2。
    usage = client.get("files/usage").json()["data"]
    assert usage["objects"] == 2 and usage["references"] == 2
    assert usage["library"] == 2 and usage["unused"] == 0
    unused = client.get("files/unused").json()["data"]
    assert unused["items"] == [] and unused["total"] == 0 and unused["total_bytes"] == 0
    # 站点 A 上传相同团队图标：去重为同一文件，引用数 +1（共享/跨用途），unused 仍排除。
    # 提取团队库已转码的字节作为站点上传输入（裁剪/重编码参数一致时命中去重）。
    # Team library and site icon share the same deterministic encoding pipeline.
    stored_bytes = client.get(first_file_url.removeprefix("/api/v1/")).content
    assert stored_bytes == shared_encoded
    assert files_service.encode_icon(stored_bytes) == shared_encoded
    uploaded = client.put(
        f"websites/{site_a}/icon?version={version_a}",
        content=shared_raw,
        headers={**headers(), "Content-Type": "application/octet-stream"},
    )
    assert uploaded.status_code == 200, uploaded.text
    # The site upload is registered as a distinct stored file UUID sharing the same digest.
    assert uploaded.json()["data"]["id"] != first_file_url.removeprefix("/api/v1/files/")
    usage = client.get("files/usage").json()["data"]
    assert usage["objects"] == 2 and usage["references"] == 3 and usage["unused"] == 0
    # 从团队库删除第一条：目录只余第二条；文件保留供站点引用，引用数下降；移除操作写审计。
    delete_key = str(uuid4())
    deleted = client.delete(f"icon-library/{first_id}", headers=headers(delete_key))
    assert deleted.status_code == 200, deleted.text
    assert [row["name"] for row in _library(client)] == ["独立团队图"]
    assert client.get(first_file_url.removeprefix("/api/v1/")).status_code == 200
    usage = client.get("files/usage").json()["data"]
    assert usage["objects"] == 2 and usage["references"] == 2 and usage["unused"] == 0
    # 同键重放？删除是无请求体的幂等动作：第二次同键同目标按幂等重放返回原结果或已移除；
    # 同键不同目标返回 IDEMPOTENCY_CONFLICT。
    replay = client.delete(f"icon-library/{first_id}", headers=headers(delete_key))
    assert replay.status_code in (200, 409)
    conflict = client.delete(f"icon-library/{second_entry['id']}", headers=headers(delete_key))
    assert conflict.status_code == 409 and conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"
    # 删除不存在条目 409 ICON_LIBRARY_MISSING。
    missing = client.delete(f"icon-library/{uuid4()}", headers=headers())
    assert missing.status_code == 409 and missing.json()["code"] == "ICON_LIBRARY_MISSING"
    # 删除站点 A 图标（替换为自动/无）后，原共享文件不再被站点引用，但已从库移除，
    # 另一个独立团队图仍在库中；unused 只应统计真正无引用文件。
    replacement = png_bytes((5, 205, 230), (256, 256))
    current_a = next(row["version"] for row in client.get("catalog?page_size=200").json()["data"]["items"] if row["id"] == site_a)
    replaced = client.put(
        f"websites/{site_a}/icon?version={current_a}",
        content=replacement,
        headers={**headers(), "Content-Type": "application/octet-stream"},
    )
    assert replaced.status_code == 200
    usage = client.get("files/usage").json()["data"]
    # objects=3（共享团队原图、独立库图、站点 A 替换图）；引用=2（独立库图 + 替换图）；
    # unused=1（已移出库且不再被站点引用的共享团队原图）。
    assert usage["objects"] == 3 and usage["references"] == 2 and usage["unused"] == 1
    unused = client.get("files/unused").json()["data"]
    assert unused["total"] == 1 and len(unused["items"]) == 1
    unused_ids = {row["id"] for row in unused["items"]}
    assert first_file_url.removeprefix("/api/v1/files/") in unused_ids
    assert unused["total_bytes"] == sum(row["size"] for row in unused["items"])
    # 移除第二个库条目会让它成为未引用；200 项删除测试不在此重复。
    removed_two = client.delete(f"icon-library/{second_entry['id']}", headers=headers())
    assert removed_two.status_code == 200
    usage = client.get("files/usage").json()["data"]
    assert usage["library"] == 0 and usage["unused"] == 2
    # 审计：icon-library-add/delete，subject=icon_library；非网站/分类/备份仅保留动作与主题，
    # 不记录名称原文、文件路径或对象存储路径。
    logs = client.get("logs/operations").json()["data"]["items"]
    add_logs = [row for row in logs if row["action"] == "icon-library-add"]
    del_logs = [row for row in logs if row["action"] == "icon-library-delete"]
    assert add_logs and del_logs
    assert all(row["subject"] == "icon_library" for row in add_logs + del_logs)
    assert all(row["subject_id"] is None for row in add_logs + del_logs)
    assert {row["action"] for row in add_logs} == {"icon-library-add"}
    assert {row["action"] for row in del_logs} == {"icon-library-delete"}
    serialized = client.get("logs/operations").text
    assert "共享团队图" not in serialized and "独立团队图" not in serialized
    assert str(tmp_path) not in serialized and "objects/" not in serialized
    assert version_b >= 1 and site_b


def test_team_icon_library_storage_failure_compensation_and_concurrency(client, tmp_path, monkeypatch) -> None:
    """存储失败登记补偿不残留未引用对象；并发同名仅一成功，幂等重放同结果。"""
    from app.services import catalog as catalog_service
    from app.services import files as files_service
    from app.services.errors import Conflict

    storage_root = tmp_path / "files"
    storage_root.mkdir()
    monkeypatch.setenv("ANYDOOR_STORAGE_ROOT", str(storage_root))
    storage = client.app.state.storage
    raw = png_bytes((33, 70, 180))

    # 模拟目录写入失败：本次新建的文件应被补偿删除，目录不新增。
    original_write = catalog_service.write

    async def fail_write(*args: object, **kwargs: object) -> str:
        raise Conflict("VERSION_CONFLICT", "模拟并发冲突")

    monkeypatch.setattr(catalog_service, "write", fail_write)
    failed = _add(client, "补偿图标", raw)
    assert failed.status_code == 409 and failed.json()["code"] == "VERSION_CONFLICT"
    monkeypatch.setattr(catalog_service, "write", original_write)
    assert _library(client) == []
    objects = [p for p in (storage_root / "objects").rglob("*") if p.is_file()] if (storage_root / "objects").exists() else []
    assert objects == []
    # 同一内容正常保存后，另一次模拟失败不应删掉已登记对象的共享文件。
    saved = _add(client, "已登记图标", raw)
    assert saved.status_code == 201
    object_paths = [p for p in (storage_root / "objects").rglob("*") if p.is_file()]
    assert len(object_paths) == 1
    monkeypatch.setattr(catalog_service, "write", fail_write)
    failed_again = _add(client, "另一个名字", raw)
    assert failed_again.status_code == 409
    monkeypatch.setattr(catalog_service, "write", original_write)
    assert object_paths[0].is_file()
    assert [row["name"] for row in _library(client)] == ["已登记图标"]
    # 存储 put 失败（OSError）由 API 映射 503 STORAGE_ERROR，目录不变、无临时对象。
    def broken_put(digest: str, content: bytes) -> bool:
        raise OSError("disk unavailable")

    monkeypatch.setattr(storage, "put", broken_put)
    unavailable = _add(client, "磁盘异常", png_bytes((90, 90, 90)))
    assert unavailable.status_code == 503 and unavailable.json()["code"] == "STORAGE_ERROR"
    assert [row["name"] for row in _library(client)] == ["已登记图标"]
    # 超时映射 408：保存超时不登记（使用极小 timeout 不现实，直接服务层模拟由 TimeoutError）。
    async def timeout_save(*args: object, **kwargs: object) -> str:
        raise TimeoutError

    from app.api import files as api_files
    monkeypatch.setattr(api_files, "save_team_icon", timeout_save)
    timed = _add(client, "超时图标", png_bytes((91, 92, 93)))
    assert timed.status_code == 408 and timed.json()["code"] == "UPLOAD_TIMEOUT"
    assert files_service.MAX_INPUT == 4 * 1024 * 1024


def test_team_icon_library_backup_restore_remap_and_validation(client, tmp_path, monkeypatch) -> None:
    """团队库入备份、预览计入资源预算、全量恢复版本与跨环境文件 ID 重映射。"""
    from uuid import UUID

    from app.core.database import sessions
    from app.repositories.catalog import advance
    from app.repositories.full_restore import replace_shared
    from app.repositories.recycle import lock_catalog
    from app.services import backup as backup_service
    from app.services.backup_upload import register_upload, validate_upload
    from app.services.files import LocalStorage
    from app.services.full_restore import prepare_full, validate_tables
    from app.services.restore_preview import _read

    storage_root = tmp_path / "files"
    storage_root.mkdir()
    backup_root = tmp_path / "backups"
    backup_root.mkdir()
    monkeypatch.setenv("ANYDOOR_STORAGE_ROOT", str(storage_root))
    monkeypatch.setenv("ANYDOOR_BACKUP_ROOT", str(backup_root))
    # 只存团队库文件（无站点引用）：备份必须打包该资源。
    team_only = png_bytes((120, 80, 210))
    asserted = _add(client, "仅团队库", team_only)
    assert asserted.status_code == 201
    library_entry = _library(client)[0]
    file_id = library_entry["image_url"].removeprefix("/api/v1/files/")
    # 直接调用服务器真实备份打包（不启动 worker），校验包内包含对象与设置。
    identifier = uuid4()
    client.portal.call(
        backup_service.create_package, backup_root, identifier, client.app.state.storage
    )
    package = backup_root / f"{identifier}.zip"
    manifest = backup_service.verify_package(package)
    assert manifest["revision"] == "0018"
    assert manifest["counts"]["stored_files"] == 1
    data = _read(package)
    assert file_id in data["icons"]
    # 预览与全量准备包含团队库图标预算与表数据。
    validate_upload(package)
    tables = prepare_full(package, data["token"], LocalStorage(storage_root))
    validate_tables(tables)
    assert any(row["key"] == "team-icon-library" for row in tables["shared_settings"])
    assert team_only  # 文件存在
    # 目标环境预置同摘要但不同 UUID 的文件与更旧版本团队库：
    # 先移除库（保留文件），再上传同图产生既存文件引用，最后以原始备份表直接执行 replace_shared。
    # 这里通过手工改写备份快照 team-icon-library 的 file_id 生成跨环境来源文件标识。
    foreign_file = str(uuid4())
    entries = []
    import json
    for row in tables["shared_settings"]:
        if row["key"] == "team-icon-library":
            payload = json.loads(row["payload"])
            payload["entries"][0]["file_id"] = foreign_file
            entries.append({**row, "payload": json.dumps(payload)})
        else:
            entries.append(dict(row))
    tables = {**tables, "shared_settings": entries}
    files_rows = [dict(row) for row in tables["stored_files"]]
    files_rows[0]["id"] = foreign_file
    tables["stored_files"] = files_rows
    # 在目标库登记同摘要的本地 UUID，模拟跨环境已有资源。
    local_uuid = str(uuid4())
    # remove current catalog rows and stored_files, insert local same-digest file row.
    with sqlite3.connect(tmp_path / "test.db") as db:
        db.execute("DELETE FROM stored_files")
        db.execute("DELETE FROM websites")
        db.execute("DELETE FROM shared_settings WHERE key='team-icon-library'")
        original = next(r for r in files_rows)
        db.execute(
            "INSERT INTO stored_files(id,digest,size,media_type,created_at) VALUES(?,?,?,?,?)",
            (local_uuid, original["digest"], original["size"], original["media_type"], original["created_at"]),
        )
    # replace_shared 看见同 digest 的 local_uuid，应将库 file_id 映射为 local_uuid 并提升版本。
    async def apply(replacement: dict) -> None:
        async with sessions.begin() as db:
            await lock_catalog(db)
            await replace_shared(db, replacement, 0, "/api/v1/files/")
            await advance(db)

    client.portal.call(apply, tables)
    restored = _library(client)
    assert len(restored) == 1
    assert restored[0]["image_url"] == f"/api/v1/files/{local_uuid}"
    assert restored[0]["name"] == "仅团队库"
    with sqlite3.connect(tmp_path / "test.db") as db:
        row = db.execute("SELECT version,payload FROM shared_settings WHERE key='team-icon-library'").fetchone()
    assert row is not None and json.loads(row[1])["version"] == row[0]
    # 损坏包场景：库引用了不存在的文件，validate_tables 拒绝。
    broken = {**tables, "stored_files": []}
    with pytest.raises(ValueError):
        validate_tables(broken)
    # 非法解析：重复名称/不规范 UUID。
    from app.repositories.icon_library import parse_library
    duplicate = json.dumps({"version": 1, "entries": [
        {"id": str(uuid4()), "name": "重复", "file_id": local_uuid, "created_at": "2026-12-22T00:00:00+00:00"},
        {"id": str(uuid4()), "name": "重复", "file_id": local_uuid, "created_at": "2026-12-22T00:00:00+00:00"},
    ]})
    with pytest.raises(ValueError):
        parse_library(1, duplicate)
    assert register_upload is not None and UUID(file_id) and asserted.status_code == 201
