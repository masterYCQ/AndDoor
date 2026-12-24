"""资源占用以唯一对象计费，引用次数另计。"""

from collections.abc import Collection
from typing import Any

from sqlalchemy import String, case, cast, func, literal, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import Subquery

from app.repositories.catalog import sites
from app.repositories.files import files


def _image_links(prefix: str) -> Subquery:
    """图标和封面均计入引用，保留回收站网站。"""
    return (
        select(sites.c.icon, sites.c.deleted_at, literal("icon").label("purpose"))
        .where(sites.c.icon.like(prefix + "%"))
        .union_all(
            select(sites.c.cover_image, sites.c.deleted_at, sites.c.cover_source).where(
                sites.c.cover_image.is_not(None)
            )
        )
        .subquery()
    )


def unused_conditions(prefix: str, library_ids: Collection[str]) -> list[Any]:
    """与未引用清单共用引用判定：在册、回收站与团队图标库均视为引用。"""
    links = _image_links(prefix)
    path = literal(prefix) + cast(files.c.id, String)
    conditions: list[Any] = [
        files.c.media_type == "image/webp",
        path.not_in(select(links.c.icon)),
    ]
    if library_ids:
        conditions.append(files.c.id.not_in(list(library_ids)))
    return conditions


async def unreferenced_totals(
    db: AsyncSession, prefix: str, *, library_ids: Collection[str] = ()
) -> tuple[int, int]:
    """汇总当前全部未引用文件的数量与字节数，不受分页限制。"""
    conditions = unused_conditions(prefix, library_ids)
    total, total_bytes = (
        await db.execute(
            select(func.count(), func.coalesce(func.sum(files.c.size), 0)).where(*conditions)
        )
    ).one()
    return int(total), int(total_bytes)


async def unreferenced_by_ids(
    db: AsyncSession, prefix: str, identifiers: Collection[str], *, library_ids: Collection[str] = ()
) -> set[str]:
    """在写锁内核对指定编号是否仍无引用，返回仍未引用集合。"""
    if not identifiers:
        return set()
    conditions = [*unused_conditions(prefix, library_ids), files.c.id.in_(list(identifiers))]
    rows = await db.scalars(select(files.c.id).where(*conditions))
    return {str(value) for value in rows}


async def unreferenced_files(
    db: AsyncSession, prefix: str, limit: int, *, library_ids: Collection[str] = ()
) -> list[dict[str, Any]]:
    """按编号顺序返回当前无任何引用的登记文件，供清理在写锁内逐批复核。"""
    conditions = unused_conditions(prefix, library_ids)
    rows = (
        await db.execute(
            select(files.c.id, files.c.digest, files.c.size)
            .where(*conditions)
            .order_by(files.c.id)
            .limit(limit)
        )
    ).mappings().all()
    return [dict(row) for row in rows]


async def unused_images(
    db: AsyncSession,
    prefix: str,
    after: str | None,
    limit: int,
    *,
    library_ids: Collection[str] = (),
) -> dict[str, Any]:
    """按文件编号游标读取当前未引用项，团队库条目同样视为引用。"""
    links = _image_links(prefix)
    path = literal(prefix) + cast(files.c.id, String)
    conditions = [
        files.c.media_type == "image/webp",
        path.not_in(select(links.c.icon)),
    ]
    if library_ids:
        conditions.append(files.c.id.not_in(list(library_ids)))
    # 汇总是整张表的当前未引用总量，不受分页游标限制，供清理前预览占用。
    total, total_bytes = (
        await db.execute(
            select(
                func.count(),
                func.coalesce(func.sum(files.c.size), 0),
            ).where(*conditions)
        )
    ).one()
    query = (
        select(files.c.id, files.c.size).where(*conditions).order_by(files.c.id).limit(limit + 1)
    )
    if after is not None:
        query = query.where(files.c.id > after)
    rows = (await db.execute(query)).mappings().all()
    return {
        "items": [dict(row) for row in rows[:limit]],
        "more": len(rows) > limit,
        "total": int(total),
        "total_bytes": int(total_bytes),
    }


async def icon_usage(
    db: AsyncSession,
    prefix: str,
    limit: int,
    *,
    library_ids: Collection[str] = (),
) -> dict[str, Any]:
    """按文件聚合站点与团队库引用，窗口汇总在排行截断前计算。"""
    links = _image_links(prefix)
    site_select = select(
        links.c.icon,
        func.count().label("refs"),
        func.count(links.c.deleted_at).label("trash"),
        # 同一对象跨用途复用时单列，确保各用途占用之和等于总量。
        case(
            (func.min(links.c.purpose) == func.max(links.c.purpose), func.min(links.c.purpose)),
            else_="shared",
        ).label("purpose"),
    ).group_by(links.c.icon)
    if library_ids:
        selects = [
            select(literal(identifier, String).label("file_id")) for identifier in library_ids
        ]
        library_rows = selects[0].union_all(*selects[1:])
        library_source = library_rows.subquery()
        library_refs = select(
            (literal(prefix) + library_source.c.file_id).label("icon"),
            func.count().label("refs"),
            literal(0).label("trash"),
            literal("library").label("purpose"),
        ).group_by(library_source.c.file_id)
        combined = union_all(site_select, library_refs).subquery()
        refs = (
            select(
                combined.c.icon,
                func.sum(combined.c.refs).label("refs"),
                func.sum(combined.c.trash).label("trash"),
                case(
                    (
                        func.min(combined.c.purpose) == func.max(combined.c.purpose),
                        func.min(combined.c.purpose),
                    ),
                    else_="shared",
                ).label("purpose"),
            )
            .group_by(combined.c.icon)
            .subquery()
        )
    else:
        refs = site_select.subquery()
    count = func.coalesce(refs.c.refs, 0)
    trash = func.coalesce(refs.c.trash, 0)
    size = files.c.size
    # 一个文件可能被正常网站和回收站共用，只有全部引用均在回收站才算独占。
    measures = {
        "objects": literal(1),
        "bytes": size,
        "references": count,
        "trash_references": trash,
        "trash_bytes": case(((count > 0) & (count == trash), size), else_=0),
        "unused_bytes": case((count == 0, size), else_=0),
        "unused": case((count == 0, 1), else_=0),
        "saved_bytes": case((count > 1, (count - 1) * size), else_=0),
    }
    for purpose in ("icon", "upload", "screenshot", "library", "shared"):
        matches = refs.c.purpose == purpose
        measures[purpose] = case((matches, 1), else_=0)
        measures[f"{purpose}_bytes"] = case((matches, size), else_=0)
    query = (
        select(
            files.c.id,
            size,
            count.label("refs"),
            trash.label("trash"),
            *(func.sum(expr).over().label(name) for name, expr in measures.items()),
        )
        .select_from(files)
        .outerjoin(refs, refs.c.icon == literal(prefix) + cast(files.c.id, String))
        .where(files.c.media_type == "image/webp")
        .order_by(size.desc(), files.c.id)
        .limit(limit)
    )
    rows = (await db.execute(query)).mappings().all()
    return {
        **{name: int(rows[0][name]) if rows else 0 for name in measures},
        "largest": [{key: row[key] for key in ("id", "size", "refs", "trash")} for row in rows],
    }
