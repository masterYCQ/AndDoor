"""图标解码与本地内容寻址存储，原始上传不落盘。"""

import asyncio
import os
import re
import shutil
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal, Protocol, TypedDict
from uuid import uuid4

from PIL import Image, ImageOps
from pydantic import DirectoryPath
from pydantic_settings import BaseSettings

from app.core.database import sessions
from app.repositories.files import registered
from app.schemas.icon import IconCrop
from app.services.errors import Conflict
from app.services.svg_icon import rasterize_svg_icon

MAX_INPUT = 4 * 1024 * 1024
MAX_PIXELS = 12_000_000
ICON_SIDE = 256
MAX_ICON = 512 * 1024
FILE_PREFIX = "/api/v1/files/"


class StorageSettings(BaseSettings):
    """文件根目录由部署环境明确提供，避免误写到另一实例。"""

    anydoor_backup_root: DirectoryPath | None = None
    anydoor_storage: Literal["local", "s3"] = "local"
    anydoor_storage_root: DirectoryPath | None = None


class Storage(Protocol):
    """存储实现按摘要读写，不接收客户端路径。"""

    def put(self, digest: str, content: bytes) -> bool: ...
    def read(self, digest: str, size: int) -> bytes: ...
    def discard_new(self, digest: str) -> None: ...


def available_bytes(storage: Storage) -> int | None:
    """仅查询本地存储卷。对象存储无通用配额接口，不能用本机磁盘代替。"""
    inner = getattr(storage, "current", storage)
    if not isinstance(inner, LocalStorage):
        return None
    try:
        return shutil.disk_usage(inner.root).free
    except OSError:
        return None


class StorageCheck(TypedDict):
    storage_type: str
    root_exists: bool
    layout_valid: bool
    readable: bool
    writable: bool
    cleanup: bool
    free: int | None


def _listable(path: Path) -> bool:
    try:
        with os.scandir(path) as entries:
            next(entries, None)
        return True
    except OSError:
        return False


def storage_self_check(storage: Storage) -> StorageCheck:
    """通过独立临时探针验证当前存储读写，失败只报告状态，不返回路径或系统错误。"""
    inner = getattr(storage, "current", storage)
    if not isinstance(inner, LocalStorage):
        probe = getattr(inner, "self_check", None)
        if callable(probe):
            try:
                report = probe()
                if isinstance(report, dict):
                    return report  # type: ignore[return-value]
            except (OSError, ValueError, RuntimeError):
                pass
        return {
            "storage_type": "remote",
            "root_exists": False,
            "layout_valid": False,
            "readable": False,
            "writable": False,
            "cleanup": True,
            "free": None,
        }
    root = inner.root
    exists = root.is_dir()
    objects = root / "objects"
    layout = exists and (not objects.exists() or objects.is_dir())
    readable = exists and _listable(root) and (not objects.is_dir() or _listable(objects))
    writable = False
    cleanup = True
    probe = root / f".anydoor-storage-check-{uuid4().hex}"
    expected = b"AnyDoor local storage probe"
    try:
        descriptor = os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as output:
            output.write(expected)
            output.flush()
            os.fsync(output.fileno())
        writable = probe.read_bytes() == expected
    except OSError:
        pass
    try:
        probe.unlink(missing_ok=True)
        cleanup = not probe.exists()
    except OSError:
        cleanup = False
    return {
        "storage_type": "local",
        "root_exists": exists,
        "layout_valid": layout,
        "readable": readable,
        "writable": writable,
        "cleanup": cleanup,
        "free": available_bytes(inner),
    }


class LocalStorage:
    """在同一目录原子发布已编码资源。"""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()

    def _path(self, digest: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("无效文件标识")
        path = self.root / "objects" / digest[:2] / digest
        if path.resolve() != path:
            raise ValueError("文件路径含链接")
        return path

    def read(self, digest: str, size: int) -> bytes:
        """有界读取并验证内容完整性。"""
        if not 0 < size <= MAX_ICON:
            raise ValueError("图标大小异常")
        with self._path(digest).open("rb") as source:
            content = source.read(size + 1)
        if len(content) != size or sha256(content).hexdigest() != digest:
            raise ValueError("文件校验失败")
        return content

    def put(self, digest: str, content: bytes) -> bool:
        """并发写入相同摘要时只允许相同内容，不覆盖异常文件。"""
        if sha256(content).hexdigest() != digest or not 0 < len(content) <= MAX_ICON:
            raise ValueError("图标校验失败")
        target = self._path(digest)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            self.read(digest, len(content))
            return False
        with NamedTemporaryFile(dir=target.parent, delete=False) as stream:
            temporary = Path(stream.name)
        try:
            with temporary.open("wb") as output:
                output.write(content)
                output.flush()
                os.fsync(output.fileno())
            try:
                os.link(temporary, target)
                return True
            except FileExistsError:
                self.read(digest, len(content))
                return False
        finally:
            temporary.unlink(missing_ok=True)

    def discard_new(self, digest: str) -> None:
        """只补偿本次新建且确认没有登记的对象。"""
        self._path(digest).unlink(missing_ok=True)

    def detach(self, digest: str) -> str | None:
        """把待清理对象移到同目录墓碑名，提交失败时可原样恢复；不存在返回 None。"""
        source = self._path(digest)
        token = f".purge-{digest}-{uuid4().hex}"
        tombstone = source.parent / token
        try:
            os.replace(source, tombstone)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise OSError("对象暂不可移走") from exc
        return str(tombstone.relative_to(self.root).as_posix())

    def reattach(self, digest: str, token: str) -> None:
        """事务回滚或复核失败时恢复已移走的对象。"""
        tombstone = self._token_path(token)
        if not tombstone.name.startswith(f".purge-{digest}-"):
            raise ValueError("墓碑标识无效")
        source = self._path(digest)
        source.parent.mkdir(parents=True, exist_ok=True)
        os.replace(tombstone, source)

    def purge_detached(self, token: str) -> int:
        """提交成功后彻底删除墓碑文件并返回释放字节数。"""
        try:
            tombstone = self._token_path(token)
            size = tombstone.stat().st_size
            tombstone.unlink()
        except (OSError, ValueError):
            return 0
        return size

    def _token_path(self, token: str) -> Path:
        if not token.startswith("objects/") or not token.split("/")[-1].startswith(".purge-"):
            raise ValueError("墓碑标识无效")
        target = (self.root / token).resolve()
        if not target.is_relative_to(self.root) or "/../" in token or "\\" in token:
            raise ValueError("墓碑标识无效")
        return target


def encode_icon(raw: bytes, crop: IconCrop | None = None) -> bytes:
    """将静态位图或受限 SVG 转成去除元数据的方形图标。"""
    crop = crop or IconCrop()
    try:
        if raw.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"<"):
            # SVG 仅在固定像素预算内本地重编码，不交给浏览器或外部渲染器。
            image = rasterize_svg_icon(raw, ICON_SIDE).convert("RGBA")
        else:
            with Image.open(BytesIO(raw), formats=["PNG", "JPEG", "WEBP", "ICO"]) as source:
                if source.width * source.height > MAX_PIXELS or getattr(
                    source, "is_animated", False
                ):
                    raise ValueError("图片超限或包含动画")
                image = ImageOps.exif_transpose(source).convert("RGBA")
        edge = min(image.size) * 100 / crop.zoom
        left = (image.width - edge) * crop.x / 100
        top = (image.height - edge) * crop.y / 100
        side = max(1, min(ICON_SIDE, round(edge)))
        box = (left, top, min(image.width, left + edge), min(image.height, top + edge))
        icon = image.resize((side, side), Image.Resampling.BICUBIC, box=box)
        icon.info.clear()
        output = BytesIO()
        icon.save(output, format="WEBP", lossless=True)
    except (
        OSError,
        ValueError,
        SyntaxError,
        Image.DecompressionBombError,
    ) as exc:
        raise Conflict("INVALID_ICON", "请选择有效的静态位图或受限 SVG 图标") from exc
    return output.getvalue()


COVER_SIDE = 1280


def encode_cover(raw: bytes) -> bytes:
    """仅接收客户端已裁切的静态图片，再次限制像素并剥离全部元数据。"""
    try:
        with Image.open(BytesIO(raw), formats=["WEBP", "PNG", "JPEG"]) as image:
            if max(image.size) > COVER_SIDE or getattr(image, "is_animated", False):
                raise ValueError("封面尺寸或帧数不符")
            frame = image.convert("RGB")
            frame.info.clear()
            for quality in (88, 76, 60):
                output = BytesIO()
                frame.save(output, format="WEBP", quality=quality)
                if output.tell() <= MAX_ICON:
                    return output.getvalue()
            raise ValueError("图片压缩后过大")
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise Conflict("INVALID_COVER", "封面无效或超过大小限制，请缩小图片") from exc


async def save_icon(
    storage: Storage,
    raw: bytes,
    site: str,
    version: int,
    key: str,
    publish_lock: asyncio.Lock,
    *,
    crop: IconCrop | None = None,
    cover_source: Literal["upload", "screenshot"] | None = None,
) -> str:
    """单进程内串行发布，避免失败补偿和另一个同内容上传交错。"""
    from app.services.catalog import write

    content = (
        await asyncio.to_thread(encode_cover, raw)
        if cover_source
        else await asyncio.to_thread(encode_icon, raw, crop)
    )
    digest = sha256(content).hexdigest()
    values = {"version": version, "digest": digest, "size": len(content)}
    if cover_source:
        values["cover_source"] = cover_source
    async with publish_lock:
        created = await asyncio.to_thread(storage.put, digest, content)
        try:
            return await write("cover_image" if cover_source else "icon", key, values, site)
        except Conflict:
            # 只在明确回滚后补偿，数据库提交状态未知时保留资源供核验。
            if created:
                async with sessions() as db:
                    retained = await registered(db, digest)
                if not retained:
                    await asyncio.to_thread(storage.discard_new, digest)
            raise
