"""Рабочее время отдела (spec 0098 §8, §10; #1514): норма первого ответа, «клиент молчит»,
нерабочее время, ожидание в рабочих секундах — без базы. Неделя 14–20.12.2026: пн — 14-е."""

from __future__ import annotations

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from hospitality.modules.sales.working_time import (
    after_working_days,
    day_end,
    is_off_hours,
    working_day_before,
    working_day_start,
    working_deadline,
    working_seconds,
)
from hospitality.platform.sales_config import SalesWorkingHours

ZONE = ZoneInfo("Asia/Almaty")
HOURS = SalesWorkingHours()  # пн–пт, 10:00–19:00


def local(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=ZONE).astimezone(UTC)


def test_deadline_counts_only_working_minutes() -> None:
    # Пн 18:00 + 2 рабочих часа: час в понедельник, час во вторник.
    assert working_deadline(local(14, 18), 120, HOURS, ZONE) == local(15, 11)
    # Пятница вечером и суббота — отсчёт с понедельника 10:00.
    assert working_deadline(local(18, 20), 120, HOURS, ZONE) == local(21, 12)
    assert working_deadline(local(19, 9), 120, HOURS, ZONE) == local(21, 12)
    # Внутри дня — просто сложение.
    assert working_deadline(local(16, 10, 30), 60, HOURS, ZONE) == local(16, 11, 30)


def test_off_hours_and_waiting_seconds() -> None:
    assert is_off_hours(local(19, 12), HOURS, ZONE)  # суббота
    assert is_off_hours(local(14, 9, 59), HOURS, ZONE)
    assert not is_off_hours(local(14, 10), HOURS, ZONE)
    assert is_off_hours(local(14, 19), HOURS, ZONE)
    # Пт 18:00 → пн 11:00: час пятницы и час понедельника.
    assert working_seconds(local(18, 18), local(21, 11), HOURS, ZONE) == 7200
    assert working_seconds(local(21, 11), local(18, 18), HOURS, ZONE) == 0


def test_silence_counts_working_days_and_day_start_skips_weekend() -> None:
    # Предложение ушло во вторник — «клиент молчит» в пятницу утром.
    assert after_working_days(local(15, 15), 3, HOURS, ZONE) == local(18, 10)
    # В четверг — пт, пн, вт: во вторник.
    assert after_working_days(local(17, 15), 3, HOURS, ZONE) == local(22, 10)
    assert working_day_start(date(2026, 12, 19), HOURS, ZONE) == local(21, 10)
    assert day_end(date(2026, 12, 18), ZONE) == local(19, 0)


def test_working_day_before_a_group_deadline_skips_weekend() -> None:
    # Срок группы в понедельник — задача в пятницу утром; во вторник — в понедельник.
    assert working_day_before(date(2026, 12, 21), HOURS, ZONE) == local(18, 10)
    assert working_day_before(date(2026, 12, 15), HOURS, ZONE) == local(14, 10)


def test_custom_week_without_weekends() -> None:
    every_day = SalesWorkingHours(weekdays=(1, 2, 3, 4, 5, 6, 7), start="09:00", end="18:00")
    assert not is_off_hours(local(19, 12), every_day, ZONE)
    assert working_deadline(local(19, 17), 120, every_day, ZONE) == local(20, 10)
