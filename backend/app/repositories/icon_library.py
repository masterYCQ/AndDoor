"""读取与替换共享团队图标库目录，文件本体仍由 stored_files 管理。"""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.settings import settings
from app.schemas.icon import TeamIcon, TeamIcons

LIBRARY_KEY = "team-icon-library"


def parse_library(version: int, payload: str) -> TeamIcons:
    """核验目录版本并按规范 UUID 校验其引用的文件编号。"""
    document = TeamIcons.model_validate_json(payload)
    if document.version != version:
        raise ValueError("团队图标库版本不一致")
    if any(
        item.id != str(UUID(item.id)) or item.file_id != str(UUID(item.file_id))
        for item in document.entries
    ):
        raise ValueError("团队图标库编号格式不规范")
    identifiers = {item.id for item in document.entries}
    if len(identifiers) != len(document.entries):
        raise ValueError("团队图标库条目重复")
    names = {item.name.casefold() for item in document.entries}
    if len(names) != len(document.entries):
        raise ValueError("团队图标库名称重复")
    return document


def library_file_ids(document: TeamIcons) -> set[str]:
    """返回目录引用的规范文件编号，供备份选择和恢复核对使用。"""
    return {str(UUID(item.file_id)) for item in document.entries}


async def read_library(db: AsyncSession) -> TeamIcons:
    row = (await db.execute(select(settings).where(settings.c.key == LIBRARY_KEY))).one_or_none()
    if row is None:
        return TeamIcons(version=0)
    return parse_library(int(row.version), str(row.payload))


async def store_entries(db: AsyncSession, version: int, entries: list[TeamIcon]) -> TeamIcons:
    updated = TeamIcons(version=version + 1, entries=entries)
    if version == 0:
        await db.execute(
            insert(settings).values(
                key=LIBRARY_KEY, version=updated.version, payload=updated.model_dump_json()
            )
        )
        return updated
    result = await db.scalar(
        update(settings)
        .where(settings.c.key == LIBRARY_KEY, settings.c.version == version)
        .values(version=updated.version, payload=updated.model_dump_json())
        .returning(settings.c.version)
    )
    if result is None:
        raise RuntimeError("团队图标库版本在写锁内发生意外变化")
    return updated


def entry(identifier: str, name: str, file_id: str) -> TeamIcon:
    return TeamIcon(
        id=identifier,
        name=name,
        file_id=file_id,
        created_at=datetime.now(UTC).isoformat(),
    )
