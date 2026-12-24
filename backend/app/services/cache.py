import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from time import monotonic
from typing import Any, Literal, TypeVar, cast

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.catalog import catalog, category_rows, directory_version
from app.repositories.settings import settings_version, site_settings
from app.schemas.settings import SiteSettings

CATEGORY_SECONDS = 1800
SETTINGS_SECONDS = 1800
OVERVIEW_SECONDS = 300
POPULAR_SECONDS = 60
Slot = Literal["categories", "settings", "overview", "today", "7d", "30d", "all"]
Rows = list[dict[str, Any]]
Value = TypeVar("Value")

_TTL_SECONDS: dict[Slot, int] = {
    "categories": CATEGORY_SECONDS,
    "settings": SETTINGS_SECONDS,
    "overview": OVERVIEW_SECONDS,
    "today": POPULAR_SECONDS,
    "7d": POPULAR_SECONDS,
    "30d": POPULAR_SECONDS,
    "all": POPULAR_SECONDS,
}


@dataclass(frozen=True)
class Entry:
    """版本签名仅用于复用验证，过期按单调时钟计算。"""

    signature: tuple[object, ...]
    deadline: float
    value: object


class BusinessCache:
    """单进程固定槽位，清除时切断在途读取的回填。"""

    def __init__(self) -> None:
        self._entries: dict[Slot, Entry] = {}

    async def read(
        self,
        slot: Slot,
        signature: tuple[object, ...],
        load: Callable[[], Awaitable[Value]],
    ) -> Value:
        entries = self._entries
        current = entries.get(slot)
        if current and current.signature == signature and current.deadline > monotonic():
            # 槽位固定且读取前核对签名，缓存值类型与调用方槽位类型一致。
            return cast(Value, current.value)
        value = await load()
        # 清理会替换整个字典；旧查询和已被并发更新的槽都不再回填。
        if entries is self._entries and entries.get(slot) is current:
            entries[slot] = Entry(signature, monotonic() + _TTL_SECONDS[slot], value)
        return value

    def clear(self) -> None:
        """仅释放可重建的分类、全局设置、统计概览和榜单。"""
        self._entries = {}

    def status(self) -> dict[str, int]:
        """估计未过期内容的 JSON 字节数，不代表进程实际内存。"""
        now = monotonic()
        active = [entry.value for entry in self._entries.values() if entry.deadline > now]
        return {
            "entries": len(active),
            "bytes": sum(len(_json_bytes(value)) for value in active),
        }


def _json_bytes(value: object) -> bytes:
    """共享设置为模型对象，按 JSON 模式序列化估算占用。"""
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    return json.dumps(value, ensure_ascii=False).encode()


async def directory_page(
    db: AsyncSession, cache: BusinessCache, page: int, size: int, deleted_only: bool
) -> dict[str, Any]:
    """分类按目录版本复用，网站和回收站始终直接查询数据库。"""
    version = await directory_version(db)
    groups = await cache.read("categories", (version,), lambda: category_rows(db))
    result = await catalog(db, page, size, deleted_only)
    return {**result, "version": version, "categories": groups}


async def cached_settings(db: AsyncSession, cache: BusinessCache) -> tuple[int, SiteSettings]:
    """全局设置按独立版本复用；写入路径仍直接读取最新记录并校验版本。"""
    version = await settings_version(db)
    value = await cache.read("settings", (version,), lambda: _load_settings(db))
    return version, value


async def _load_settings(db: AsyncSession) -> SiteSettings:
    _, value = await site_settings(db)
    return value
