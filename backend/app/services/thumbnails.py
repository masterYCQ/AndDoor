"""按摘要和展示尺寸缓存可重建的 WebP 缩略图。"""

import asyncio
from collections import OrderedDict
from io import BytesIO

from PIL import Image

from app.services.files import COVER_SIDE, Storage

CACHE_BYTES = 8 * 1024**2
MAX_ITEMS = 512
SIZES = (48, 96, 144, 480, 960)


def _resize(storage: Storage, digest: str, size: int, side: int) -> bytes:
    content = storage.read(digest, size)
    with Image.open(BytesIO(content), formats=["WEBP"]) as image:
        if getattr(image, "is_animated", False) or max(image.size) > COVER_SIDE:
            raise ValueError("上传图标不符合尺寸约束")
        if max(image.size) <= side:
            return content
        image.thumbnail((side, side), Image.Resampling.LANCZOS)
        with BytesIO() as output:
            image.save(output, format="WEBP", lossless=True)
            return output.getvalue()


class ThumbnailCache:
    """仅在应用事件循环中更新缓存，按固定数量的锁合并相同资源的并发请求。"""

    def __init__(self) -> None:
        self._entries: OrderedDict[tuple[str, int], bytes] = OrderedDict()
        self._bytes = 0
        self._generation = 0
        self._locks = [asyncio.Lock() for _ in range(16)]

    def clear(self) -> None:
        """只淘汰进程内副本，清理前发起的解码结果不回填新一代缓存。"""
        self._generation += 1
        self._entries.clear()
        self._bytes = 0

    def usage(self) -> dict[str, int]:
        """只返回数量和字节数，不暴露文件路径或摘要。"""
        return {"items": len(self._entries), "bytes": self._bytes, "limit": CACHE_BYTES}

    async def get(self, storage: Storage, digest: str, size: int, side: int) -> bytes:
        """调用方通过应用级文件并发限制控制解码线程数。"""
        if side not in SIZES:
            raise ValueError("不支持此缩略图尺寸")
        key = (digest, side)
        async with self._locks[hash(key) % len(self._locks)]:
            if key in self._entries:
                self._entries.move_to_end(key)
                return self._entries[key]
            generation = self._generation
            result = await asyncio.to_thread(_resize, storage, digest, size, side)
            if generation != self._generation:
                return result
            self._entries[key] = result
            self._bytes += len(result)
            self._trim()
            return result

    async def rebuild(
        self, storage: Storage, digest: str, size: int, sides: tuple[int, ...] = SIZES
    ) -> None:
        """按既有资源强制重建各展示尺寸，替换旧条目；清理后整次重建停止回填。"""
        if any(side not in SIZES for side in sides):
            raise ValueError("不支持此缩略图尺寸")
        # 以发起重建时的代次为准；清理发生在任意尺寸解码期间则立即停止，后续尺寸也不能再写入。
        generation = self._generation
        for side in sides:
            if generation != self._generation:
                return
            key = (digest, side)
            async with self._locks[hash(key) % len(self._locks)]:
                result = await asyncio.to_thread(_resize, storage, digest, size, side)
                if generation != self._generation:
                    return
                previous = self._entries.pop(key, None)
                if previous is not None:
                    self._bytes -= len(previous)
                self._entries[key] = result
                self._bytes += len(result)
                self._trim()

    def _trim(self) -> None:
        while self._bytes > CACHE_BYTES or len(self._entries) > MAX_ITEMS:
            self._bytes -= len(self._entries.popitem(last=False)[1])
