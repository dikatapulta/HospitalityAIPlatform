"""Рабочее время отдела (spec 0098 §8, §10) — без базы: норма первого ответа, «клиент молчит»,
«пришёл в нерабочее время», ожидание в рабочих часах.

Рабочее время — `TenantConfig.sales.working_hours` по поясу отеля: дни недели ISO и часы
«с — до». Запрос, пришедший вне рабочего времени, помечен, и норма для него идёт с начала
ближайшего рабочего дня. Праздников отдел не задаёт — только дни недели (§10).
Все моменты на входе и выходе — UTC-aware (FOUNDATION §9).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Final

from hospitality.platform.sales_config import SalesWorkingHours

# Страховка от бесконечного цикла: норма больше года рабочих дней не бывает (le=2880 минут).
_MAX_DAYS: Final = 400


def _at(day: date, moment: time, zone: tzinfo) -> datetime:
    return datetime.combine(day, moment, tzinfo=zone).astimezone(UTC)


def _window(day: date, hours: SalesWorkingHours, zone: tzinfo) -> tuple[datetime, datetime] | None:
    """Рабочие часы дня отеля в UTC; выходной — None."""
    if day.isoweekday() not in hours.weekdays:
        return None
    return _at(day, hours.start_time, zone), _at(day, hours.end_time, zone)


def is_off_hours(moment: datetime, hours: SalesWorkingHours, zone: tzinfo) -> bool:
    """Момент вне рабочего времени отдела — метка «нерабочее время» (§8)."""
    window = _window(moment.astimezone(zone).date(), hours, zone)
    return window is None or not window[0] <= moment < window[1]


def working_deadline(
    start: datetime, minutes: int, hours: SalesWorkingHours, zone: tzinfo
) -> datetime:
    """Момент, когда от `start` пройдёт `minutes` рабочих минут: вне рабочего времени отсчёт
    начинается с ближайшего рабочего часа."""
    left = timedelta(minutes=minutes)
    cursor = start.astimezone(UTC)
    day = start.astimezone(zone).date()
    for _ in range(_MAX_DAYS):
        window = _window(day, hours, zone)
        if window is not None and cursor < window[1]:
            begin = max(cursor, window[0])
            available = window[1] - begin
            if left <= available:
                return begin + left
            left -= available
        day += timedelta(days=1)
        cursor = max(cursor, _at(day, time(0), zone))
    return cursor


def working_seconds(start: datetime, end: datetime, hours: SalesWorkingHours, zone: tzinfo) -> int:
    """Сколько рабочих секунд между двумя моментами — «ждёт 3 рабочих ч», метрика первого
    ответа. Конец раньше начала — 0."""
    if end <= start:
        return 0
    total = timedelta()
    day = start.astimezone(zone).date()
    last = end.astimezone(zone).date()
    while day <= last:
        window = _window(day, hours, zone)
        if window is not None:
            begin, finish = max(start, window[0]), min(end, window[1])
            if finish > begin:
                total += finish - begin
        day += timedelta(days=1)
    return int(total.total_seconds())


def working_day_start(day: date, hours: SalesWorkingHours, zone: tzinfo) -> datetime:
    """Начало рабочего дня `day`, а выходной — начало следующего рабочего дня: срок задачи
    «на этот день» (договор кончается, закрыть расчёт)."""
    for _ in range(_MAX_DAYS):
        window = _window(day, hours, zone)
        if window is not None:
            return window[0]
        day += timedelta(days=1)
    return _at(day, hours.start_time, zone)


def working_day_before(day: date, hours: SalesWorkingHours, zone: tzinfo) -> datetime:
    """Начало последнего рабочего дня до `day` — срок задачи «за день до срока группы»: срок
    в понедельник — задача в пятницу утром."""
    previous = day - timedelta(days=1)
    for _ in range(7):
        window = _window(previous, hours, zone)
        if window is not None:
            return window[0]
        previous -= timedelta(days=1)
    return _at(day - timedelta(days=1), hours.start_time, zone)


def after_working_days(
    moment: datetime, days: int, hours: SalesWorkingHours, zone: tzinfo
) -> datetime:
    """Начало `days`-го рабочего дня после дня `moment` — «клиент молчит 3 рабочих дня»:
    предложение ушло во вторник — задача в пятницу утром."""
    day = moment.astimezone(zone).date()
    counted = 0
    for _ in range(_MAX_DAYS):
        day += timedelta(days=1)
        if day.isoweekday() in hours.weekdays:
            counted += 1
            if counted >= days:
                break
    return working_day_start(day, hours, zone)


def day_end(day: date, zone: tzinfo) -> datetime:
    """Конец дня отеля (полночь следующего) в UTC: «на сегодня» — срок до него."""
    return _at(day + timedelta(days=1), time(0), zone)
