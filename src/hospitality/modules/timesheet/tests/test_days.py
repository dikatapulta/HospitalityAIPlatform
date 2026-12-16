"""Графики и дни табеля в БД (spec 0096 §4–§5, §10): пересчёт после пачки, сопоставления
и назначения, повтор без изменений, изоляция отелей, баланс сверхурочных."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError
from sqlalchemy import update

from hospitality.modules.timesheet import api as timesheet_api
from hospitality.modules.timesheet import days as days_module
from hospitality.modules.timesheet.models import TimesheetDay
from hospitality.modules.timesheet.tests.conftest import Hotel, TerminalJournal
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.timesheet_config import TimesheetConfig
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.ports.time_clock import ClockDirection, ClockPunch
from hospitality.shared.tenancy import tenant_context

ZONE = ZoneInfo("Asia/Almaty")
MONDAY = date(2026, 11, 2)
FIVE_DAYS = timesheet_api.ScheduleFields(
    name="Пятидневка 9–18",
    kind=timesheet_api.ScheduleKind.WEEKLY,
    days=(timesheet_api.ShiftSpec(start=time(9), end=time(18)),) * 5 + (None, None),
)
Kind = timesheet_api.DeviationKind


def at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), tzinfo=ZONE).astimezone(UTC)


def punch(moment: datetime, number: str = "17") -> ClockPunch:
    return ClockPunch(
        terminal_key="entrance",
        clock_user_id=number,
        punched_at=moment,
        direction=ClockDirection.UNKNOWN,
    )


async def configure(hotel: Hotel, **fields: Any) -> None:
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            hotel.tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
                timesheet_enabled=True,
                **fields,
            ),
        )


async def worker(hotel: Hotel, number: str = "17", schedule: bool = True) -> uuid.UUID:
    """Работник с номером в терминале и пятидневкой с прошлой недели; вернуть его id."""
    with tenant_context(hotel.tenant_id):
        employee = await timesheet_api.add_employee(
            timesheet_api.EmployeeCreate(personnel_number=f"T{number}", full_name="Работник")
        )
        await timesheet_api.map_clock_id(number, employee.id, actor_user_id=hotel.member_id)
        if schedule:
            created = await timesheet_api.create_schedule(FIVE_DAYS, actor_user_id=None)
            await timesheet_api.assign_schedule(
                timesheet_api.AssignmentCreate(
                    employee_id=employee.id,
                    schedule_id=created.id,
                    valid_from=MONDAY - timedelta(days=7),
                ),
                actor_user_id=hotel.member_id,
            )
    return employee.id


async def week(hotel: Hotel) -> dict[date, timesheet_api.DayRead]:
    with tenant_context(hotel.tenant_id):
        found = await timesheet_api.list_days(MONDAY, MONDAY + timedelta(days=6))
    return {day.work_date: day for day in found}


async def test_sync_counts_days_of_mapped_worker(
    hotel: Hotel, fake_time_clock: TerminalJournal
) -> None:
    await worker(hotel)
    fake_time_clock.publish(
        hotel.tenant_id,
        [punch(at(MONDAY, 8, 55)), punch(at(MONDAY, 18, 2)), punch(at(MONDAY, 22), "99")],
    )

    assert await timesheet_api.sync_punches() == 3

    days = await week(hotel)
    monday = days[MONDAY]
    assert (monday.worked_minutes, monday.scheduled_minutes, monday.deviations) == (480, 480, ())
    assert monday.first_in == at(MONDAY, 8, 55) and monday.calc_version == 1
    # Остальные будни прошли без отметок — ждут решения; выходные — по графику.
    tuesday = days[MONDAY + timedelta(days=1)]
    assert [item.kind for item in tuesday.deviations] == [Kind.NO_PUNCHES]
    assert tuesday.needs_decision
    assert days[MONDAY + timedelta(days=5)].rest_day


async def test_repeated_recalculation_changes_nothing(
    hotel: Hotel, fake_time_clock: TerminalJournal
) -> None:
    await worker(hotel)
    fake_time_clock.publish(hotel.tenant_id, [punch(at(MONDAY, 9)), punch(at(MONDAY, 18))])
    await timesheet_api.sync_punches()
    before = await week(hotel)

    with tenant_context(hotel.tenant_id):
        assert await timesheet_api.recalculate_days(MONDAY, MONDAY + timedelta(days=6)) == 0
    assert await week(hotel) == before


async def test_unmapped_number_waits_and_mapping_counts_its_days(
    hotel: Hotel, fake_time_clock: TerminalJournal
) -> None:
    employee_id = await worker(hotel, number="17")
    fake_time_clock.publish(
        hotel.tenant_id, [punch(at(MONDAY, 9), "42"), punch(at(MONDAY, 18), "42")]
    )
    await timesheet_api.sync_punches()
    assert [item.kind for item in (await week(hotel))[MONDAY].deviations] == [Kind.NO_PUNCHES]

    with tenant_context(hotel.tenant_id):
        await timesheet_api.map_clock_id("42", employee_id, actor_user_id=hotel.member_id)
    assert (await week(hotel))[MONDAY].worked_minutes == 480

    with tenant_context(hotel.tenant_id):
        assert await timesheet_api.unmap_clock_id("42")
    assert (await week(hotel))[MONDAY].worked_minutes == 0


async def test_assignment_recounts_days_from_its_date(
    hotel: Hotel, fake_time_clock: TerminalJournal
) -> None:
    employee_id = await worker(hotel, schedule=False)
    fake_time_clock.publish(hotel.tenant_id, [punch(at(MONDAY, 9)), punch(at(MONDAY, 18))])
    await timesheet_api.sync_punches()
    assert [item.kind for item in (await week(hotel))[MONDAY].deviations] == [Kind.NO_SCHEDULE]

    with tenant_context(hotel.tenant_id):
        nights = await timesheet_api.create_schedule(
            timesheet_api.ScheduleFields(
                name="Ночь через ночь",
                kind=timesheet_api.ScheduleKind.CYCLE,
                days=(timesheet_api.ShiftSpec(start=time(20), end=time(8)), None),
            ),
            actor_user_id=hotel.member_id,
        )
        assignment = await timesheet_api.assign_schedule(
            timesheet_api.AssignmentCreate(
                employee_id=employee_id, schedule_id=nights.id, valid_from=MONDAY
            ),
            actor_user_id=hotel.member_id,
        )
        listed = await timesheet_api.list_assignments(employee_id)
    assert assignment.cycle_start == MONDAY and listed == [assignment]
    monday = (await week(hotel))[MONDAY]
    assert monday.schedule_id == nights.id and monday.scheduled_minutes == 660
    assert Kind.NO_SCHEDULE not in [item.kind for item in monday.deviations]


async def test_sync_pass_settles_shift_without_punches(
    hotel: Hotel, fake_time_clock: TerminalJournal, monkeypatch: pytest.MonkeyPatch
) -> None:
    await worker(hotel)
    friday = MONDAY + timedelta(days=4)
    monkeypatch.setattr(days_module, "utc_now", lambda: at(friday, 17))
    await timesheet_api.sync_punches()
    assert (await week(hotel))[friday].deviations == ()

    monkeypatch.setattr(days_module, "utc_now", lambda: at(friday, 19))
    await timesheet_api.sync_punches()
    assert [item.kind for item in (await week(hotel))[friday].deviations] == [Kind.NO_PUNCHES]


async def test_days_of_other_hotel_are_not_visible(
    hotel: Hotel, other_hotel: Hotel, fake_time_clock: TerminalJournal
) -> None:
    await worker(hotel)
    fake_time_clock.publish(hotel.tenant_id, [punch(at(MONDAY, 9)), punch(at(MONDAY, 18))])
    await timesheet_api.sync_punches()

    assert MONDAY in await week(hotel)
    assert await week(other_hotel) == {}
    with tenant_context(other_hotel.tenant_id):
        assert await timesheet_api.list_schedules() == []


async def test_schedule_shape_and_unknown_ids(hotel: Hotel) -> None:
    with pytest.raises(ValidationError):
        timesheet_api.ScheduleFields(
            name="Шесть дней", kind=timesheet_api.ScheduleKind.WEEKLY, days=(None,) * 6
        )
    with pytest.raises(ValidationError):
        timesheet_api.ShiftSpec(start=time(9), end=time(10), break_minutes=60)
    with tenant_context(hotel.tenant_id):
        created = await timesheet_api.create_schedule(FIVE_DAYS, actor_user_id=hotel.member_id)
        assert await timesheet_api.get_schedule(created.id) == created
        assert created.days[0] == FIVE_DAYS.days[0] and created.days[6] is None
        for call in (
            timesheet_api.get_schedule(hotel.member_id),
            timesheet_api.assign_schedule(
                timesheet_api.AssignmentCreate(
                    employee_id=hotel.member_id, schedule_id=created.id, valid_from=MONDAY
                ),
                actor_user_id=None,
            ),
        ):
            with pytest.raises(AppError) as error:
                await call
            assert error.value.code == timesheet_api.ERR_TIMESHEET_NOT_FOUND
        with pytest.raises(ValueError, match="period"):
            await timesheet_api.list_days(MONDAY, MONDAY + timedelta(days=62))


async def test_balance_warns_about_overtime_and_shows_summarized_period(
    hotel: Hotel, fake_time_clock: TerminalJournal
) -> None:
    # Сутки — 24 часа между приходом и уходом: предел сессии отель поднимает настройкой.
    await configure(hotel, timesheet=TimesheetConfig(max_session_hours=26))
    employee_id = await worker(hotel, schedule=False)
    with tenant_context(hotel.tenant_id):
        summarized = await timesheet_api.create_schedule(
            timesheet_api.ScheduleFields(
                name="Сутки через трое",
                kind=timesheet_api.ScheduleKind.CYCLE,
                accounting=timesheet_api.ScheduleAccounting.SUMMARIZED,
                period_months=3,
                days=(timesheet_api.ShiftSpec(start=time(8), end=time(8), break_minutes=120),)
                + (None,) * 3,
            ),
            actor_user_id=None,
        )
        await timesheet_api.assign_schedule(
            timesheet_api.AssignmentCreate(
                employee_id=employee_id,
                schedule_id=summarized.id,
                valid_from=date(2026, 10, 1),
            ),
            actor_user_id=None,
        )
    fake_time_clock.publish(
        hotel.tenant_id, [punch(at(date(2026, 10, 1), 8)), punch(at(date(2026, 10, 2), 8))]
    )
    await timesheet_api.sync_punches()
    # Признанные сверхурочные ставит исправление (#1477); здесь — прямо в дне.
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(
                update(TimesheetDay)
                .where(TimesheetDay.work_date == date(2026, 10, 1))
                .values(overtime_minutes=150)
            )
        balance = await timesheet_api.employee_balance(employee_id, date(2026, 10, 1))

    assert (balance.overtime.day_minutes, balance.overtime.month_minutes) == (150, 150)
    assert balance.overtime.exceeded == ("day",)
    period = balance.summarized
    assert period is not None
    assert (period.period_start, period.period_end) == (date(2026, 10, 1), date(2026, 12, 31))
    # 92 дня периода, смена каждый четвёртый день — 23 смены по 22 часа.
    assert period.norm_minutes == 23 * 22 * 60
    assert period.norm_to_date_minutes == 22 * 60
    # 1 октября — 14 часов своей доли смены и 150 признанных минут.
    assert (period.worked_minutes, period.difference_minutes) == (840 + 150, 840 + 150 - 1320)


async def test_hotel_holidays_change_day_after_recalculation(
    hotel: Hotel, fake_time_clock: TerminalJournal
) -> None:
    await worker(hotel)
    fake_time_clock.publish(hotel.tenant_id, [punch(at(MONDAY, 9)), punch(at(MONDAY, 18))])
    await timesheet_api.sync_punches()
    await configure(hotel, holidays=(MONDAY,))
    with tenant_context(hotel.tenant_id):
        assert await timesheet_api.recalculate_days(MONDAY, MONDAY) == 1
    monday = (await week(hotel))[MONDAY]
    assert monday.rest_day and monday.holiday_minutes == monday.worked_minutes == 480
