from typing import Any

from sqlalchemy import delete, insert, select
from sqlalchemy.ext.asyncio import AsyncSession
from uuid6 import uuid7

from app.repositories.catalog import relation

files = relation("stored_files", "id digest size media_type created_at")


async def verification_ids(db: AsyncSession, page: int, size: int) -> list[str]:
    """在持有目录锁时冻结这一批文件编号。"""
    rows = await db.scalars(
        select(files.c.id)
        .where(files.c.media_type == "image/webp")
        .order_by(files.c.id)
        .offset((page - 1) * size)
        .limit(size)
    )
    return [str(identifier) for identifier in rows]


async def registered(db: AsyncSession, digest: str) -> bool:
    """失败补偿前确认没有历史记录仍需要该文件。"""
    return await db.scalar(select(files.c.id).where(files.c.digest == digest)) is not None


async def digests_in_use(db: AsyncSession, digests: set[str]) -> set[str]:
    """一次查询返回仍被任何文件登记占用的摘要，供清理复核。"""
    if not digests:
        return set()
    rows = await db.scalars(select(files.c.digest).where(files.c.digest.in_(sorted(digests))))
    return {str(value) for value in rows}


async def register_icon(db: AsyncSession, digest: str, size: int, stamp: str) -> str:
    """持有目录写锁时复用摘要相同的资源，随网站修改一同提交。"""
    known = await db.scalar(select(files.c.id).where(files.c.digest == digest))
    if known:
        return str(known)
    identifier = str(uuid7())
    await db.execute(
        insert(files).values(
            id=identifier, digest=digest, size=size, media_type="image/webp", created_at=stamp
        )
    )
    return identifier


async def file_info(db: AsyncSession, identifier: str) -> dict[str, Any] | None:
    """按公开资源编号读取元信息。"""
    row = (await db.execute(select(files).where(files.c.id == identifier))).mappings().first()
    return dict(row) if row else None


async def delete_rows(db: AsyncSession, identifiers: list[str]) -> None:
    """调用方确认无引用并移走对象后删除文件登记。"""
    if identifiers:
        await db.execute(delete(files).where(files.c.id.in_(identifiers)))


async def file_rows(db: AsyncSession, identifiers: list[str]) -> list[dict[str, Any]]:
    """批量读取文件编号、摘要和大小，供迁移复制与校验。"""
    if not identifiers:
        return []
    rows = (await db.execute(select(files.c.id, files.c.digest, files.c.size).where(files.c.id.in_(identifiers)))).mappings().all()
    return [dict(row) for row in rows]


async def all_file_rows(db: AsyncSession) -> list[dict[str, Any]]:
    """按稳定顺序读取全部登记文件，用于迁移冻结清单与切换前核对。"""
    rows = (
        await db.execute(
            select(files.c.id, files.c.digest, files.c.size).order_by(files.c.id)
        )
    ).mappings().all()
    return [dict(row) for row in rows]
