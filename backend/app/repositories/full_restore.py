"""全量替换仅涉及共享目录，不恢复任务、操作幂等键和本机备份管理状态。"""

import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.backup_plan import PLAN_KEY
from app.repositories.catalog import categories, hours, sites
from app.repositories.files import files
from app.repositories.icon_library import LIBRARY_KEY, parse_library
from app.repositories.recycle import archive, expired
from app.repositories.settings import settings
from app.repositories.task_plans import PLANS_KEY
from app.repositories.task_policy import POLICY_KEY
from app.schemas.icon import TeamIcons
from app.schemas.task_plan import StoredTaskPlans
from app.schemas.tasks import TaskPolicies


async def replace_shared(
    db: AsyncSession, tables: dict[str, list[dict[str, Any]]], version: int, file_prefix: str
) -> None:
    """调用方持有写锁。保留旧文件登记，解除引用后再按文件生命周期处理。"""
    versions = {
        row.id: row.version for row in await db.execute(select(sites.c.id, sites.c.version))
    }
    revisions = {
        row.key: row.version for row in await db.execute(select(settings.c.key, settings.c.version))
    }
    registered = {
        row.id: row.digest for row in await db.execute(select(files.c.id, files.c.digest))
    }
    by_digest = {digest: key for key, digest in registered.items()}
    additions = []
    references: dict[str, str] = {}
    for row in tables[files.name]:
        identifier, digest = row["id"], row["digest"]
        if registered.get(identifier, digest) != digest:
            raise ValueError("资源编号与当前文件不匹配")
        # 跨环境可能为同一内容分配了不同编号，优先复用本机的不可变资源地址。
        existing = by_digest.get(digest)
        if existing is not None:
            references[file_prefix + identifier] = file_prefix + existing
        else:
            additions.append(row)
            by_digest[digest] = identifier
    if additions:
        await db.execute(insert(files), additions)
    for row in tables[sites.name]:
        for field in ("icon", "cover_image"):
            row[field] = references.get(row[field], row[field])
        row["version"] = max(version, versions.get(row["id"], 0), row["version"]) + 1
    for row in tables[settings.name]:
        previous = int(row["version"])
        new_version = max(version, revisions.get(row["key"], 0), previous) + 1
        row["version"] = new_version
        if row["key"] == PLAN_KEY:
            plan = json.loads(row["payload"])
            if plan.get("enabled") and plan.get("catch_up_minutes"):
                plan["catch_up_since"] = datetime.now(UTC).isoformat()
            row["payload"] = json.dumps({**plan, "version": new_version})
        elif row["key"] == LIBRARY_KEY:
            library = parse_library(previous, str(row["payload"]))
            entries = [
                item.model_copy(
                    update={
                        "file_id": references.get(
                            file_prefix + item.file_id, file_prefix + item.file_id
                        ).removeprefix(file_prefix)
                    }
                )
                for item in library.entries
            ]
            row["payload"] = TeamIcons(version=new_version, entries=entries).model_dump_json()
        elif row["key"] == POLICY_KEY:
            execution = TaskPolicies.model_validate_json(row["payload"])
            if execution.version != previous:
                raise ValueError("任务执行策略版本异常")
            row["payload"] = execution.model_copy(update={"version": new_version}).model_dump_json()
        elif row["key"] == PLANS_KEY:
            schedules = StoredTaskPlans.model_validate_json(row["payload"])
            if schedules.version != previous:
                raise ValueError("任务计划版本异常")
            cutoff = datetime.now(UTC)
            # 恢复后从当前时刻重新计算补偿窗口，避免补跑备份环境中的旧时刻。
            plans = [
                plan.model_copy(update={"catch_up_since": cutoff})
                if plan.enabled and plan.catch_up_minutes
                else plan
                for plan in schedules.plans
            ]
            row["payload"] = StoredTaskPlans(version=new_version, plans=plans).model_dump_json()
    for table in (hours, archive, expired, sites, categories, settings):
        await db.execute(delete(table))
    for table in (categories, sites, hours, expired, archive, settings):
        rows = tables[table.name]
        for offset in range(0, len(rows), 100):
            await db.execute(insert(table), rows[offset : offset + 100])
