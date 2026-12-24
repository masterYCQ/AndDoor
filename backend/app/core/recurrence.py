"""按北京时间计算周期与漏跑补偿，供备份计划和通用任务计划复用。"""

from calendar import monthrange
from datetime import date, datetime, time, timedelta, timezone
from typing import Literal

from app.core.cron import next_cron

BUSINESS_ZONE = timezone(timedelta(hours=8))
Frequency = Literal["daily", "weekly", "monthly", "interval", "cron"]


def _scheduled_date(frequency: Frequency, day: date, weekday: int, month_day: int) -> bool:
    if frequency == "weekly":
        return day.isoweekday() == weekday
    if frequency == "monthly":
        return day.day == min(month_day, monthrange(day.year, day.month)[1])
    return True


def next_run(
    *,
    enabled: bool,
    frequency: Frequency,
    clock_time: str,
    weekday: int,
    month_day: int,
    interval_minutes: int,
    cron_expression: str,
    anchor: datetime | None,
    now: datetime,
) -> datetime | None:
    """返回下一个北京时间计划时刻，短月份使用该月最后一天。"""
    if not enabled:
        return None
    local = now.astimezone(BUSINESS_ZONE)
    if frequency == "cron":
        try:
            return next_cron(cron_expression, local)
        except ValueError:
            # 异环境还原的无效计划可打开并修改，但不自动执行。
            return None
    if frequency == "interval":
        if anchor is None:
            raise ValueError("固定间隔计划缺少起点")
        step = timedelta(minutes=interval_minutes)
        offset = max(1, (local - anchor) // step + 1)
        return (anchor + offset * step).astimezone(BUSINESS_ZONE)
    clock = time.fromisoformat(clock_time)
    first = local.date() + timedelta(days=clock <= local.time())
    for offset in range(31):
        day = first + timedelta(days=offset)
        if _scheduled_date(frequency, day, weekday, month_day):
            return datetime.combine(day, clock, BUSINESS_ZONE)
    raise RuntimeError("有效的周期计划应在一个月内再次执行")


def due_slot(
    *,
    enabled: bool,
    frequency: Frequency,
    clock_time: str,
    weekday: int,
    month_day: int,
    interval_minutes: int,
    cron_expression: str,
    anchor: datetime | None,
    catch_up_minutes: int,
    catch_up_since: datetime | None,
    now: datetime,
) -> datetime | None:
    """只补最近一个漏跑时刻，且不得早于当前补偿策略的生效时间。"""
    minute = now.astimezone(BUSINESS_ZONE).replace(second=0, microsecond=0)

    def calculate(after: datetime) -> datetime | None:
        return next_run(
            enabled=enabled,
            frequency=frequency,
            clock_time=clock_time,
            weekday=weekday,
            month_day=month_day,
            interval_minutes=interval_minutes,
            cron_expression=cron_expression,
            anchor=anchor,
            now=after,
        )

    if calculate(minute - timedelta(seconds=1)) == minute:
        return minute
    if not catch_up_minutes or catch_up_since is None:
        return None
    start = max(now - timedelta(minutes=catch_up_minutes), catch_up_since)
    slot = calculate(start - timedelta(microseconds=1))
    latest = None
    while slot is not None and slot < minute:
        latest = slot
        slot = calculate(slot)
    return latest
