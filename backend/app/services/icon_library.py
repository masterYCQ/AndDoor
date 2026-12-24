"""共享团队图标库的目录读取与安全保存，复用图标文件去重及写锁补偿。"""

import asyncio
from hashlib import sha256
from typing import Any

from app.core.database import sessions
from app.repositories.files import registered
from app.repositories.icon_library import read_library
from app.services.errors import Conflict
from app.services.files import FILE_PREFIX, Storage, encode_icon


def clean_name(value: str) -> str:
    """与目录模型一致地去除首尾空白并拒绝控制字符。"""
    name = value.strip()
    if not name or len(name) > 40 or any(ord(character) < 32 for character in name):
        raise Conflict("INVALID_ICON_NAME", "图标名称须为 1 至 40 个字符且不含控制字符")
    return name


async def catalog_entries() -> list[dict[str, Any]]:
    """只公开库条目编号、名称和同源只读图标地址。"""
    async with sessions() as db:
        document = await read_library(db)
    return [
        {
            "id": item.id,
            "name": item.name,
            "image_url": f"{FILE_PREFIX}{item.file_id}",
            "created_at": item.created_at,
        }
        for item in document.entries
    ]


async def save_team_icon(
    storage: Storage,
    raw: bytes,
    name: str,
    key: str,
    publish_lock: asyncio.Lock,
) -> str:
    """保存图标本体后再幂等登记目录，失败时仅补偿本次新建且无登记的对象。"""
    from app.services.catalog import write

    normalized = clean_name(name)
    content = await asyncio.to_thread(encode_icon, raw)
    digest = sha256(content).hexdigest()
    values = {"name": normalized, "digest": digest, "size": len(content)}
    async with publish_lock:
        created = await asyncio.to_thread(storage.put, digest, content)
        try:
            return await write("icon-library-add", key, values)
        except Conflict:
            if created:
                async with sessions() as db:
                    retained = await registered(db, digest)
                if not retained:
                    await asyncio.to_thread(storage.discard_new, digest)
            raise
