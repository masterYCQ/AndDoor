"""保存按任务类型划分的执行时限与安全自动重试策略。"""

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.settings import settings
from app.schemas.tasks import POLICY_KINDS, TaskKindPolicy, TaskPolicies

POLICY_KEY = "task-policies"
DEFAULT_TIMEOUT_SECONDS = 45


def default_policies() -> dict[str, dict[str, int]]:
    """未配置时逐类串行、不自动重试，超时只覆盖明确允许的目录任务。"""
    return {
        kind: {"concurrency": 1, "timeout_seconds": DEFAULT_TIMEOUT_SECONDS, "retries": 0}
        for kind in POLICY_KINDS
    }


async def read_policies(db: AsyncSession) -> TaskPolicies:
    row = (await db.execute(select(settings).where(settings.c.key == POLICY_KEY))).one_or_none()
    if row is None:
        return TaskPolicies(
            version=0,
            policies={
                kind: TaskKindPolicy(**values) for kind, values in default_policies().items()
            },
        )
    document = TaskPolicies.model_validate_json(row.payload)
    if document.version != row.version:
        raise ValueError("任务执行策略版本不一致")
    return document


async def store_policies(db: AsyncSession, change: TaskPolicies) -> TaskPolicies | None:
    """仅在版本匹配时替换整个文档，由服务层在目录写锁内调用。"""
    current = await read_policies(db)
    if current.version != change.version:
        return None
    updated = TaskPolicies(version=change.version + 1, policies=change.policies)
    if change.version == 0:
        await db.execute(
            insert(settings).values(
                key=POLICY_KEY, version=updated.version, payload=updated.model_dump_json()
            )
        )
        return updated
    result = await db.scalar(
        update(settings)
        .where(settings.c.key == POLICY_KEY, settings.c.version == change.version)
        .values(version=updated.version, payload=updated.model_dump_json())
        .returning(settings.c.version)
    )
    return updated if result is not None else None
