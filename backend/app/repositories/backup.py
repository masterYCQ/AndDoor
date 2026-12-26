"""仅导出明确列出的共享业务数据，排除操作键、任务输入和部署参数。"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import String, cast, literal, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import sessions
from app.repositories.catalog import categories, hours, sites
from app.repositories.files import files
from app.repositories.icon_library import LIBRARY_KEY, library_file_ids, parse_library
from app.repositories.recycle import archive, expired
from app.repositories.settings import settings

TABLES = (categories, sites, hours, archive, expired, settings)
BATCH = 128
# 每次结构迁移后核对共享备份表是否变化，并显式扩展可读取的旧包版本。
BACKUP_REVISIONS = (
    "0008", "0009", "0010", "0011", "0012", "0013", "0014", "0015", "0016", "0017", "0018",
)
# 0012 起备份记录手动封面，0018 起备份记录写入时持久化的拼音检索键；后续新版本自动继承。
COVER_BACKUP_REVISIONS = BACKUP_REVISIONS[4:]
PHONETIC_BACKUP_REVISIONS = BACKUP_REVISIONS[10:]
CURRENT_BACKUP_REVISION = BACKUP_REVISIONS[-1]


@asynccontextmanager
async def snapshot() -> AsyncIterator[tuple[AsyncSession, str]]:
    """显式开启一致性读快照，SQLite 默认模式下 SELECT 不会自动 BEGIN。"""
    async with sessions() as db:
        dialect = db.get_bind().dialect.name
        if dialect == "sqlite":
            await db.execute(text("BEGIN"))
        elif dialect == "postgresql":
            await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        else:
            raise RuntimeError("数据库不支持逻辑快照")
        revision = (await db.execute(text("SELECT version_num FROM alembic_version"))).scalar_one()
        if revision != CURRENT_BACKUP_REVISION:
            raise RuntimeError("数据库版本与备份格式不匹配")
        yield db, str(revision)


async def batches(db: AsyncSession, table: Any) -> AsyncIterator[list[dict[str, Any]]]:
    """流式获取共享记录，资源包含网站、回收站及团队图标库的引用。"""
    query = select(table)
    if table is files:
        site_refs = (literal("/api/v1/files/") + cast(files.c.id, String)).in_(
            select(sites.c.icon).union_all(select(sites.c.cover_image))
        )
        library = (
            (await db.execute(select(settings).where(settings.c.key == LIBRARY_KEY)))
            .mappings()
            .first()
        )
        if library is None:
            query = query.where(site_refs)
        else:
            document = parse_library(int(library["version"]), str(library["payload"]))
            identifiers = sorted(library_file_ids(document))
            query = query.where(or_(site_refs, files.c.id.in_(identifiers)))
    rows = await db.stream(query.execution_options(yield_per=BATCH))
    try:
        async for part in rows.mappings().partitions(BATCH):
            yield [dict(row) for row in part]
    finally:
        await rows.close()
