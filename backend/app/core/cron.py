"""解析五段 Cron 表达式；部署环境有 APScheduler 3.x 时复用，否则使用标准库实现。"""

from datetime import date, datetime, timedelta
from functools import lru_cache
from importlib import import_module
from typing import Any

DAYS = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")
MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
MAX_YEAR_SPAN = 8


@lru_cache(maxsize=1)
def _trigger_type() -> Any:
    try:
        trigger = getattr(import_module("apscheduler.triggers.cron"), "CronTrigger", None)
    except ImportError:
        return None
    return trigger if callable(getattr(trigger, "get_next_fire_time", None)) else None


def cron_available() -> bool:
    """内置解析器始终可用，确保未获准安装可选调度组件时不丢失 Cron 能力。"""
    return True


def _weekday(value: str) -> int:
    if value in DAYS:
        return DAYS.index(value)
    if value in "01234567" and len(value) == 1:
        return int(value)
    raise ValueError("无效的 Cron 星期")


def _weekdays(raw: str) -> str:
    """Cron 星期以周日为 0 或 7，转换成 APScheduler 的星期名称。"""
    if raw == "*":
        return raw
    days: set[int] = set()
    for item in raw.lower().split(","):
        span, separator, stride = item.partition("/")
        if separator and (
            not stride.isascii() or not stride.isdigit() or int(stride) not in range(1, 8)
        ):
            raise ValueError("无效的 Cron 星期步长")
        step = int(stride) if separator else 1
        first, bound, last = span.partition("-")
        if span == "*":
            start, end = 0, 6
        else:
            start = _weekday(first)
            end = _weekday(last) if bound else 7 if separator else start
        if end < start:
            raise ValueError("无效的 Cron 星期范围")
        days.update(day % 7 for day in range(start, end + 1, step))
    return ",".join(DAYS[day] for day in sorted(days))


@lru_cache(maxsize=32)
def _triggers(expression: str, year: int, zone: Any) -> tuple[Any, ...]:
    trigger = _trigger_type()
    if trigger is None:
        return ()
    minute, hour, day, month, weekday = expression.lower().split()
    dow = _weekdays(weekday)
    fields = {
        "minute": minute,
        "hour": hour,
        "month": month,
        "second": "0",
        "year": f"{year}-{min(year + MAX_YEAR_SPAN, 9999)}",
        "timezone": zone,
    }
    # Cron 的日期和星期均受限时，匹配其中任一条件。
    if day != "*" and weekday != "*":
        return trigger(day=day, **fields), trigger(day_of_week=dow, **fields)
    return (trigger(day=day, day_of_week=dow, **fields),)


def _atom(token: str, minimum: int, maximum: int, names: tuple[str, ...]) -> int:
    lowered = token.lower()
    if lowered in names:
        return names.index(lowered) + minimum
    if not lowered.isascii() or not lowered.isdigit():
        raise ValueError("Cron 字段包含无效值")
    value = int(lowered)
    if value < minimum or value > maximum:
        raise ValueError("Cron 字段取值超出范围")
    return value


def _expand(raw: str, minimum: int, maximum: int, names: tuple[str, ...] = ()) -> frozenset[int]:
    """展开单个字段的列表、范围与步长；保留步长从字段起点到上限推进的语义。"""
    if not raw:
        raise ValueError("Cron 字段不能为空")
    values: set[int] = set()
    for item in raw.split(","):
        if not item:
            raise ValueError("Cron 列表不能包含空项")
        span, separator, stride = item.partition("/")
        if separator and ("/" in stride or not stride.isascii() or not stride.isdigit()):
            raise ValueError("Cron 步长必须为正整数")
        step = int(stride) if separator else 1
        if step <= 0:
            raise ValueError("Cron 步长必须大于零")
        if "-" in span:
            first, _, last = span.partition("-")
            if not first or not last or "-" in last:
                raise ValueError("Cron 范围格式无效")
            start = _atom(first, minimum, maximum, names)
            end = _atom(last, minimum, maximum, names)
            if end < start:
                raise ValueError("Cron 范围起点不能晚于终点")
        elif span == "*":
            start, end = minimum, maximum
        else:
            start = _atom(span, minimum, maximum, names)
            end = maximum if separator else start
        values.update(range(start, end + 1, step))
    return frozenset(values)


@lru_cache(maxsize=128)
def _parsed(expression: str) -> tuple[frozenset[int], ...]:
    fields = expression.lower().split()
    if len(fields) != 5:
        raise ValueError("Cron 表达式必须包含五段")
    minute, hour, day, month, weekday = fields
    weekdays = _expand(weekday, 0, 7, DAYS)
    # 星期 7 与 0 都表示周日；其余字段按各自合法区间校验。
    mapped_days = frozenset(0 if value == 7 else value for value in weekdays)
    return (
        _expand(minute, 0, 59),
        _expand(hour, 0, 23),
        _expand(day, 1, 31),
        _expand(month, 1, 12, MONTHS),
        mapped_days,
    )


def _matches_day(
    day: date, month_day: frozenset[int], weekdays: frozenset[int], *, union: bool
) -> bool:
    day_match = day.day in month_day
    weekday_match = (day.weekday() + 1) % 7 in weekdays
    if union:
        return day_match or weekday_match
    return day_match and weekday_match


def _next_builtin(expression: str, after: datetime) -> datetime | None:
    minute, hour, month_day, month, weekdays = _parsed(expression)
    fields = expression.split()
    union = fields[2] != "*" and fields[4] != "*"
    zone = after.tzinfo
    last_year = min(after.year + MAX_YEAR_SPAN, 9999)
    last_date = date(last_year, 12, 31)
    current = after.date()
    while current <= last_date:
        if current.month in month and _matches_day(current, month_day, weekdays, union=union):
            for hour_value in sorted(hour):
                for minute_value in sorted(minute):
                    candidate = datetime(
                        current.year,
                        current.month,
                        current.day,
                        hour_value,
                        minute_value,
                        tzinfo=zone,
                    )
                    if candidate >= after:
                        return candidate
        current += timedelta(days=1)
    return None


def next_cron(expression: str, now: datetime) -> datetime | None:
    """严格在给定时刻之后寻找最近一次执行时间。"""
    after = now + timedelta(microseconds=1)
    if _trigger_type() is None:
        return _next_builtin(expression, after)
    due = (
        trigger.get_next_fire_time(None, after)
        for trigger in _triggers(expression, after.year, after.tzinfo)
    )
    match = min((slot for slot in due if slot is not None), default=None)
    return match if isinstance(match, datetime) else None
