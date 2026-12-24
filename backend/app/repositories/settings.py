from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.catalog import relation
from app.schemas.settings import SiteSettings

settings = relation("shared_settings", "key version payload")
SITE_KEY = "site"


async def settings_version(db: AsyncSession) -> int:
    """只读取独立版本供缓存校验，不解析正文。"""
    value = await db.scalar(select(settings.c.version).where(settings.c.key == SITE_KEY))
    if value is None:
        raise RuntimeError("站点设置缺失")
    return int(value)


async def site_settings(db: AsyncSession) -> tuple[int, SiteSettings]:
    """读取并校验唯一设置记录，缺失或损坏时不得静默回退清理期限。"""
    row = (await db.execute(select(settings).where(settings.c.key == SITE_KEY))).one()
    return int(row.version), SiteSettings.model_validate_json(row.payload)


async def replace_settings(db: AsyncSession, version: int, value: SiteSettings) -> bool:
    """条件更新与目录版本、幂等记录共用事务。"""
    result = await db.scalar(
        update(settings)
        .where(settings.c.key == SITE_KEY, settings.c.version == version)
        .values(version=version + 1, payload=value.model_dump_json())
        .returning(settings.c.version)
    )
    return result is not None
