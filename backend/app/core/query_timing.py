"""每个请求归集脱敏的数据库执行耗时，不保存 SQL 或绑定参数。"""

from contextvars import ContextVar
from time import monotonic_ns
from typing import Any, Literal, TypedDict

SLOW_QUERY_MS = 100
QueryKind = Literal["select", "insert", "update", "delete", "other"]


class QueryTiming(TypedDict):
    """同类慢查询的次数和最长耗时。"""

    count: int
    max_ms: int


QueryTimings = dict[QueryKind, QueryTiming]
active_queries: ContextVar[QueryTimings | None] = ContextVar("active_queries", default=None)


def before_cursor_execute(
    _connection: Any,
    _cursor: Any,
    _statement: str,
    _parameters: Any,
    context: Any,
    _executemany: bool,
) -> None:
    """只对受追踪上下文内的游标执行计时。"""
    if context is not None and active_queries.get() is not None:
        context.anydoor_started_ns = monotonic_ns()


def after_cursor_execute(
    _connection: Any,
    _cursor: Any,
    _statement: str,
    _parameters: Any,
    context: Any,
    _executemany: bool,
) -> None:
    """分类依据编译后的操作属性，透传的文本语句统一归入其他。"""
    timings = active_queries.get()
    started = getattr(context, "anydoor_started_ns", None)
    if timings is None or started is None:
        return
    duration = (monotonic_ns() - started) // 1_000_000
    if duration < SLOW_QUERY_MS:
        return
    compiler = context.compiled
    kind: QueryKind = "other"
    if context.isinsert:
        kind = "insert"
    elif context.isupdate:
        kind = "update"
    elif context.isdelete:
        kind = "delete"
    elif compiler is not None and getattr(compiler.statement, "is_select", False):
        kind = "select"
    entry = timings.setdefault(kind, {"count": 0, "max_ms": 0})
    entry["count"] += 1
    entry["max_ms"] = max(entry["max_ms"], duration)
