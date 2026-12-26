import json
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import bindparam, delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from uuid6 import uuid7

from app.core.database import sessions
from app.core.request_log import current_request_id
from app.repositories.backup_plan import store_plan
from app.repositories.catalog import advance, categories, operations, sites, state
from app.repositories.files import register_icon
from app.repositories.icon_library import entry as library_entry
from app.repositories.icon_library import read_library, store_entries
from app.repositories.operation_audit import record_operation
from app.repositories.runtime_log import store_config as store_runtime_log
from app.repositories.settings import replace_settings, site_settings
from app.repositories.task_policy import store_policies
from app.schemas.backup_plan import BackupPlan
from app.schemas.cover import TEMPLATES, GeneratedCover
from app.schemas.runtime_log import RuntimeLogConfig
from app.schemas.settings import SettingsUpdate, SiteSettings
from app.schemas.tasks import TaskPolicies
from app.services.errors import Conflict
from app.services.events import catalog_events
from app.services.files import FILE_PREFIX
from app.services.management import batch_update, record_visit, reorder
from app.services.phonetics import search_keys
from app.services.recycle import cutoff


async def preview(urls: list[str]) -> list[dict[str, str]]:
    """只读预览，最终收录仍由写入事务重新判重。"""
    from app.services.address import normalize_url

    rows: list[dict[str, str]] = []
    pending: dict[str, dict[str, str]] = {}
    for raw in urls:
        try:
            url = normalize_url(raw)
        except ValueError:
            rows.append({"url": raw, "status": "invalid"})
            continue
        key = sha256(url.encode()).hexdigest()
        row = {"url": url, "status": "duplicate" if key in pending else "ready"}
        rows.append(row)
        pending.setdefault(key, row)
    async with sessions() as db:
        result = await db.execute(select(sites).where(sites.c.url_key.in_(list(pending))))
        for item in result.mappings():
            row = pending[item["url_key"]]
            row["status"] = "trash" if item["deleted_at"] else "exists"
    return rows


async def refresh_fields(target: str, version: int) -> dict[str, str]:
    """先读后释放会话，外部请求完成后再通过版本条件写入。"""
    from app.services.metadata import fetch_metadata

    async with sessions() as db:
        row = (
            (
                await db.execute(
                    select(sites).where(
                        sites.c.id == target,
                        sites.c.version == version,
                        sites.c.deleted_at.is_(None),
                    )
                )
            )
            .mappings()
            .first()
        )
    if not row:
        raise Conflict("VERSION_CONFLICT", "网站已变化，请刷新目录")
    try:
        metadata = await fetch_metadata(row["url"])
    except ValueError as exc:
        raise Conflict("REFRESH_FAILED", str(exc)) from exc
    fields = {
        k: v
        for k, v in metadata.items()
        if k in ("name", "description", "icon")
        and v
        and not row.get("manual_" + k)
        and not (k == "icon" and (row["icon"] or "").startswith(FILE_PREFIX))
    }
    return fields


async def change_category(
    db: AsyncSession, action: str, target: str, values: dict[str, Any]
) -> None:
    """目录版本行已加写锁并递增，旧预览不能删除刚有新网站加入的分类。"""
    if action != "category" and await db.scalar(select(state.c.version)) != values["version"] + 1:
        raise Conflict("VERSION_CONFLICT", "共享目录已变化，请刷新后重新确认")
    if action == "category_order":
        ids = values["ids"]
        existing = set((await db.scalars(select(categories.c.id))).all())
        if len(ids) != len(existing) or set(ids) != existing:
            raise Conflict("INVALID_ORDER", "排序必须完整包含每个分类且不能重复")
        await db.execute(
            update(categories)
            .where(categories.c.id == bindparam("group_id"))
            .values(position=bindparam("rank_value")),
            [{"group_id": key, "rank_value": i} for i, key in enumerate(ids)],
        )
        return
    match = categories.c.id == target
    if action != "category":
        builtin = await db.scalar(select(categories.c.builtin).where(match))
        if builtin is None or builtin:
            raise Conflict("CATEGORY_PROTECTED", "分类不存在或为内置分类")
    if action == "category_delete":
        default = await db.scalar(select(categories.c.id).where(categories.c.builtin == 1))
        if not default:
            raise Conflict("DEFAULT_MISSING", "缺少内置未分类，操作已取消")
        await db.execute(
            update(sites)
            .where(sites.c.category_id == target)
            .values(category_id=default, version=sites.c.version + 1)
        )
        # 移除分类时保留规则内容，禁用受影响的规则并将目标改为未分类。
        revision, policy = await site_settings(db)
        affected = [rule for rule in policy.classification_rules if rule.category_id == target]
        if affected:
            for rule in affected:
                rule.enabled = False
                rule.category_id = str(default)
            if not await replace_settings(db, revision, policy):
                raise Conflict("VERSION_CONFLICT", "分类规则已变化，请重新核对")
        await db.execute(delete(categories).where(match))
        return
    name = values["name"]
    if await db.scalar(select(categories.c.id).where(categories.c.name == name, ~match)):
        raise Conflict("CATEGORY_EXISTS", "分类名称已存在")
    if action == "category":
        position = await db.scalar(select(func.max(categories.c.position)))
        await db.execute(
            insert(categories).values(id=target, name=name, position=(position or 0) + 1)
        )
    else:
        await db.execute(update(categories).where(match).values(name=name))


async def _ensure_identity(
    db: AsyncSession, url: str, url_key: str, category_id: Any, exclude: str = ""
) -> None:
    """核对分类及网址冲突；新建前预检与事务内最终写入共用同一判定。"""
    if not await db.scalar(select(categories.c.id).where(categories.c.id == category_id)):
        raise Conflict("CATEGORY_MISSING", "分类已失效，请重新选择")
    query = select(sites).where(sites.c.url_key == url_key)
    if exclude:
        query = query.where(sites.c.id != exclude)
    same = (await db.execute(query)).mappings().first()
    if not same:
        return
    if same["url"] != url:
        raise Conflict("HASH_COLLISION", "地址摘要冲突")
    if same["deleted_at"]:
        raise Conflict("WEBSITE_IN_RECYCLE_BIN", "网址在回收站中，请先恢复")
    raise Conflict("WEBSITE_ALREADY_EXISTS", "该网站已收录")


async def persist(db: AsyncSession, action: str, target: str, values: dict[str, Any]) -> None:
    if action in ("icon-library-add", "icon-library-delete"):
        current = await read_library(db)
        if action == "icon-library-delete":
            if not any(item.id == target for item in current.entries):
                raise Conflict("ICON_LIBRARY_MISSING", "团队图标不存在或已移除")
            remaining = [item for item in current.entries if item.id != target]
            await store_entries(db, current.version, remaining)
            return
        candidate = library_entry(target, values["name"], target)
        if any(item.name.casefold() == candidate.name.casefold() for item in current.entries):
            raise Conflict("ICON_LIBRARY_EXISTS", "团队图标库已有同名图标")
        if len(current.entries) >= 200:
            raise Conflict("ICON_LIBRARY_FULL", "团队图标库最多保存 200 个图标")
        file_id = await register_icon(db, values["digest"], values["size"], candidate.created_at)
        await store_entries(
            db,
            current.version,
            [*current.entries, library_entry(target, candidate.name, file_id)],
        )
        return
    if action == "task-policies":
        if not await store_policies(db, TaskPolicies.model_validate(values)):
            raise Conflict("VERSION_CONFLICT", "执行策略已变化，请核对后重新保存")
        return
    if action == "backup-plan":
        if not await store_plan(db, BackupPlan.model_validate(values)):
            raise Conflict("VERSION_CONFLICT", "备份计划已变化，请核对后重新保存")
        return
    if action == "runtime-log":
        if not await store_runtime_log(db, RuntimeLogConfig.model_validate(values)):
            raise Conflict("VERSION_CONFLICT", "运行日志策略已变化，请核对后重新保存")
        return
    if action == "settings":
        change = SettingsUpdate.model_validate(values)
        revision, existing = await site_settings(db)
        if change.version != revision:
            raise Conflict("VERSION_CONFLICT", "全局设置已更新，请核对最新设置")
        # 合并旧客户端省略的字段后重新校验，避免嵌套分类规则停留在字典形态。
        change.settings = SiteSettings.model_validate(
            {**existing.model_dump(), **change.settings.model_dump(exclude_unset=True)}
        )
        targets = {rule.category_id for rule in change.settings.classification_rules}
        if targets:
            available = await db.scalars(
                select(categories.c.id).where(categories.c.id.in_(targets))
            )
            if targets.difference(available):
                raise Conflict("CATEGORY_MISSING", "规则目标分类不存在，请重新选择")
        if (
            change.settings.retention_days < existing.retention_days
            and not change.confirm_shorter_retention
        ):
            raise Conflict("RETENTION_CONFIRMATION", "缩短回收站保留期前需确认自动清理影响")
        if not await replace_settings(db, revision, change.settings):
            raise Conflict("VERSION_CONFLICT", "全局设置已更新，请核对最新设置")
        return
    if action == "order":
        await reorder(db, values)
        return
    if action == "batch":
        await batch_update(db, values)
        return
    if action == "visit":
        await record_visit(db, target)
        return
    if action.startswith("category"):
        await change_category(db, action, target, values)
        return
    values["updated_at"] = datetime.now(UTC).isoformat()
    if action in ("cover", "generate_cover", "cover_image"):
        row = (
            await db.execute(
                select(sites.c.name, sites.c.cover, sites.c.cover_image).where(
                    sites.c.id == target,
                    sites.c.version == values["version"],
                    sites.c.deleted_at.is_(None),
                )
            )
        ).first()
        if not row:
            raise Conflict("VERSION_CONFLICT", "网站已变化或已移除")
        if row.cover_image and action != "cover_image":
            if action != "cover" or values.get("cover") is not None:
                raise Conflict("COVER_LOCKED", "请先恢复默认封面")
            values.update(cover_image=None, cover_source=None)
        previous = GeneratedCover.model_validate_json(row.cover) if row.cover else None
        if previous and previous.locked:
            # 解锁本身是独立的版本化操作，不能与覆盖或重置合并提交。
            unlocked = previous.model_copy(update={"locked": False})
            if action != "cover" or values.get("cover") != unlocked.model_dump_json():
                raise Conflict("COVER_LOCKED", "请先单独解锁并保存封面")
        if action == "generate_cover":
            seed = values.pop("seed")
            values["cover"] = GeneratedCover(
                revision=1,
                seed=seed,
                hue=seed % 360,
                locked=False,
                template=TEMPLATES[(seed >> 9) % len(TEMPLATES)],
                initial=(row.name.strip() or "门")[0].upper(),
            ).model_dump_json()
    if action in ("icon", "cover_image"):
        identifier = await register_icon(
            db, values.pop("digest"), values.pop("size"), values["updated_at"]
        )
        values[action] = FILE_PREFIX + identifier
        if action == "cover_image":
            values["cover"] = None
    if action in ("create", "edit"):
        url = values["url"]
        old = None
        if action == "edit":
            old = (await db.execute(select(sites).where(sites.c.id == target))).mappings().first()
            # 先报告版本冲突，避免旧草稿的分类或网址错误遮蔽最新内容。最终写入仍检查版本。
            if not old or old["deleted_at"] is not None or old["version"] != values["version"]:
                raise Conflict("VERSION_CONFLICT", "网站已变化，请核对最新内容后再保存")
            if old["category_id"] != values["category_id"]:
                values["position"] = 0
            if old and old["url"] != url and not (old["icon"] or "").startswith(FILE_PREFIX):
                values["icon"] = ""
        for field in ("name", "description"):
            # 新建时来源由 auto_fill 按提交前是否填写标记，一旦自动补充不应视为手动。
            if "manual_" + field in values:
                continue
            if not old or old[field] != values[field]:
                values["manual_" + field] = int(bool(values[field]))
        values["url_key"] = sha256(url.encode()).hexdigest()
        values["name"] = values["name"] or urlsplit(url).netloc
        # 名称落库时同步生成拼音全拼与首字母，读取目录不再逐行计算。
        values["pinyin"], values["initials"] = search_keys(values["name"])
        await _ensure_identity(
            db, url, values["url_key"], values["category_id"], "" if action == "create" else target
        )
        if action == "create":
            await db.execute(insert(sites).values(id=target, **values))
            return
    if action == "refresh" and "name" in values:
        # 刷新只覆盖非手动来源的字段，名称变化时重算检索键。
        values["pinyin"], values["initials"] = search_keys(str(values["name"]))
    version = values.pop("version")
    active = sites.c.deleted_at.is_(None)
    if action == "delete":
        values["deleted_at"] = datetime.now(UTC).isoformat()
    elif action == "restore":
        _, policy = await site_settings(db)
        active = sites.c.deleted_at > cutoff(datetime.now(UTC), policy.retention_days)
        values["deleted_at"] = None
    statement = update(sites).where(sites.c.id == target, sites.c.version == version, active)
    result = await db.scalar(statement.values(**values, version=version + 1).returning(sites.c.id))
    if not result:
        raise Conflict("VERSION_CONFLICT", "记录已变化或不存在，请刷新后核对")


async def inspect_url(url: str) -> dict[str, Any]:
    """只读获取待录入网址的名称、描述和图标，不写入目录。"""
    from app.services.metadata import fetch_metadata

    try:
        metadata = await fetch_metadata(url)
    except ValueError:
        return {"url": url, "available": False, "name": "", "description": "", "icon": ""}
    return {
        "url": url,
        "available": True,
        "name": metadata.get("name", ""),
        "description": metadata.get("description", ""),
        "icon": metadata.get("icon", ""),
    }


async def auto_fill(values: dict[str, Any]) -> dict[str, Any]:
    """新建时补充空白的名称和描述并附带自动图标。

    只有成员提交的值与自动获取结果（获取失败时以主机名回退）不同才视为手动来源，
    这样界面自动填充后提交、或访问异常时回退的主机名，仍可被后续刷新更新。
    """
    from app.services.metadata import fetch_metadata

    try:
        metadata = await fetch_metadata(values["url"])
    except ValueError:
        metadata = {}
    fallback = urlsplit(values["url"]).netloc
    enriched = {**values}
    for field in ("name", "description"):
        value = values.get(field, "")
        fetched = metadata.get(field, "")
        if fetched:
            manual = bool(value) and value != fetched
        elif field == "name":
            manual = bool(value) and value != fallback
        else:
            manual = bool(value)
        enriched["manual_" + field] = int(manual)
        if not value and fetched:
            enriched[field] = fetched
    if metadata.get("icon"):
        enriched["icon"] = metadata["icon"]
    return enriched


async def write(
    action: str,
    key: str,
    values: dict[str, Any],
    target: str = "",
    *,
    task_id: str | None = None,
) -> str:
    """同一次提交复用业务结果，失败时版本与数据同时回滚。"""
    fingerprint = sha256(json.dumps([action, target, values], sort_keys=True).encode()).hexdigest()
    if action in ("refresh", "create"):
        async with sessions() as reader:
            known = await reader.scalar(
                select(operations.c.fingerprint).where(operations.c.key_id == key)
            )
        if not known:
            if action == "refresh":
                values = {**values, **await refresh_fields(target, values["version"])}
            else:
                # 已收录、回收站中或分类失效时先拒绝，避免为必然失败的提交发起外部获取。
                url_key = sha256(values["url"].encode()).hexdigest()
                async with sessions() as db:
                    await _ensure_identity(db, values["url"], url_key, values["category_id"])
                values = await auto_fill(values)
    async with sessions.begin() as db:
        if action == "visit":
            await db.execute(update(state).where(state.c.id == 1).values(version=state.c.version))
        else:
            await advance(db)
        previous = (
            (await db.execute(select(operations).where(operations.c.key_id == key)))
            .mappings()
            .first()
        )
        if previous:
            if previous["fingerprint"] != fingerprint:
                raise Conflict("IDEMPOTENCY_CONFLICT", "同一请求标识对应了不同内容")
            await db.rollback()
            return str(previous["result_id"])
        target = target or str(uuid7())
        await persist(db, action, target, values)
        await db.execute(
            insert(operations).values(key_id=key, fingerprint=fingerprint, result_id=target)
        )
        await record_operation(
            db, action, target, request_id=current_request_id.get(), task_id=task_id
        )
    # 离开事务上下文后才允许其他浏览器重新读取；幂等重放已提前返回。
    catalog_events.publish()
    return target
