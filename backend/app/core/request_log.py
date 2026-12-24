"""仅保留本进程近期的脱敏接口摘要，独立于业务事务和持久化任务日志。"""

import re
from collections import Counter, deque
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel, Field

from app.core.query_timing import SLOW_QUERY_MS, QueryTimings

CAPACITY = 2000
PAGE_SIZE = 40
# 接口响应耗时达到该阈值即计入慢接口汇总；仅统计耗时摘要，不保存请求内容。
SLOW_REQUEST_MS = 300
BUSINESS_ZONE = timezone(timedelta(hours=8))
# 仅接受稳定的大写错误码，拒绝把任意响应正文写入日志摘要。
ERROR_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
current_request_id: ContextVar[str | None] = ContextVar("request_id", default=None)


class LogFilter(BaseModel):
    """筛选参数不进入接口日志。"""

    before: int | None = Field(default=None, ge=1)
    start: date | None = None
    end: date | None = None
    level: Literal["info", "warning", "error"] | None = None
    module: Literal["tasks", "backups", "files", "statistics", "catalog", "other"] | None = None
    keyword: str = Field(default="", max_length=100)
    minimum_ms: int = Field(default=0, ge=0, le=86400000)
    slow_only: bool = False


@dataclass(frozen=True, slots=True)
class Entry:
    """白名单记录，不接收 URL、请求头、参数或错误正文。"""

    sequence: int
    time: str
    request_id: str
    method: str
    route: str
    status: int
    code: str
    duration_ms: int
    level: str
    module: str
    slow_queries: QueryTimings


def _module(path: str) -> str:
    resource = path.removeprefix("/api/v1/").partition("/")[0]
    if resource in ("backups", "backup-plan"):
        return "backups"
    if resource in ("files", "storage", "cache", "icon-library") or path.endswith(("/icon", "/cover-image")):
        return "files"
    if resource in ("tasks", "task-plans", "task-policies"):
        return "tasks"
    if resource == "statistics":
        return "statistics"
    if resource in (
        "categories", "websites", "catalog", "settings", "search", "recycle-bin", "discovery-history",
    ):
        return "catalog"
    return "other"


class _SlowEndpoints:
    """按方法和路由模板聚合慢响应，只保存次数与耗时摘要。"""

    def __init__(self) -> None:
        self._rows: dict[tuple[str, str], list[int]] = {}

    def add(self, method: str, route: str, elapsed: int) -> None:
        row = self._rows.setdefault((method, route), [0, 0, 0])
        row[0] += 1
        row[1] += elapsed
        row[2] = max(row[2], elapsed)

    def top(self) -> list[dict[str, object]]:
        """按最长耗时降序返回前十，同值依次比较累计耗时、次数和接口名。"""
        ordered = sorted(
            self._rows.items(),
            key=lambda item: (-item[1][2], -item[1][1], -item[1][0], item[0]),
        )
        return [
            {
                "method": method,
                "route": route,
                "count": count,
                "max_ms": longest,
                "avg_ms": total // count,
            }
            for (method, route), (count, total, longest) in ordered[:10]
        ]


class RequestLog:
    """由单进程事件循环维护，固定容量避免日志查询无限占用内存。"""

    def __init__(self) -> None:
        self.entries: deque[Entry] = deque(maxlen=CAPACITY)
        self.sequence = 0

    def append(
        self,
        trace: str,
        method: str,
        template: str,
        status: int,
        elapsed: int,
        queries: QueryTimings,
        code: str = "",
    ) -> None:
        """只接受路由器声明的 API 模板，未知方法归入固定占位符。"""
        if not template.startswith("/api/v1/") or template.startswith("/api/v1/logs/"):
            return
        if method not in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}:
            method = "OTHER"
        level = "error" if status >= 500 else "warning" if status >= 400 else "info"
        self.sequence += 1
        self.entries.appendleft(
            Entry(
                sequence=self.sequence,
                time=datetime.now(UTC).isoformat(),
                request_id=trace,
                method=method,
                route=template,
                status=status,
                code=code if isinstance(code, str) and ERROR_CODE.fullmatch(code) else "",
                duration_ms=elapsed,
                level=level,
                module=_module(template),
                slow_queries={kind: timing.copy() for kind, timing in queries.items()},
            )
        )

    def page(self, filters: LogFilter) -> dict[str, object]:
        """筛选后聚合相同错误响应和慢接口，游标只限制明细页。"""
        rows: list[dict[str, object]] = []
        counts: Counter[tuple[str, str, int, str]] = Counter()
        slow = _SlowEndpoints()
        keyword = filters.keyword.strip().casefold()
        total = 0
        for entry in self.entries:
            if filters.level and filters.level != entry.level:
                continue
            if filters.module and filters.module != entry.module:
                continue
            if entry.duration_ms < filters.minimum_ms or (
                filters.slow_only and not entry.slow_queries
            ):
                continue
            if filters.start or filters.end:
                day = datetime.fromisoformat(entry.time).astimezone(BUSINESS_ZONE).date()
                if (filters.start and day < filters.start) or (filters.end and day > filters.end):
                    continue
            if (
                keyword
                and keyword
                not in f"{entry.method} {entry.route} {entry.status} {entry.code} "
                f"{entry.request_id}".casefold()
            ):
                continue
            total += 1
            if entry.status >= 400:
                counts[(entry.method, entry.route, entry.status, entry.code)] += 1
            if entry.duration_ms >= SLOW_REQUEST_MS:
                slow.add(entry.method, entry.route, entry.duration_ms)
            if len(rows) <= PAGE_SIZE and (
                filters.before is None or entry.sequence < filters.before
            ):
                rows.append(asdict(entry))
        return {
            "items": rows[:PAGE_SIZE],
            "more": len(rows) > PAGE_SIZE,
            "total": total,
            "capacity": CAPACITY,
            "slow_query_ms": SLOW_QUERY_MS,
            "slow_request_ms": SLOW_REQUEST_MS,
            "slow_endpoints": slow.top(),
            "errors": [
                {
                    "method": method,
                    "route": path,
                    "status": status,
                    "code": code,
                    "count": count,
                }
                for (method, path, status, code), count in counts.most_common(10)
            ],
        }
