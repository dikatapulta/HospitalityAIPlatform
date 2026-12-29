"""Табель месяца файлом (spec 0096 §7, §10 «Excel и сверка»): снимок для порта бухгалтерии —
виды времени дня, итоги, дни с кодом по смыслу, графики месяца, порядок по подразделениям, кто
попадает в месяц, изоляция отелей.

Порт — Fake (`tests/conftest.fake_accounting`): файл — JSON снимка, его и читает тест.
"""

# ruff: noqa: F811

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import update

from hospitality.modules.timesheet import api as timesheet_api
from hospitality.modules.timesheet.export import day_entries, hours, schedule_names
from hospitality.modules.timesheet.models import TimesheetDay
from hospitality.modules.timesheet.tests.conftest import Hotel, TerminalJournal
from hospitality.platform.timesheet_config import TimesheetCodes
from hospitality.shared.db import session_scope
from hospitality.shared.ports.accounting.timesheet import TimesheetAccounting
from hospitality.shared.ports.time_clock import ClockDirection, ClockPunch
from hospitality.shared.tenancy import tenant_context
from tests.conftest import fake_accounting  # noqa: F401  (фикстура для pytest)

ZONE = ZoneInfo("Asia/Almaty")
MONTH = date(2026, 11, 1)
MONDAY = date(2026, 11, 2)
CODES = TimesheetCodes()
FIVE_DAYS = timesheet_api.ScheduleFields(
    name="Пятидневка 9–18",
    kind=timesheet_api.ScheduleKind.WEEKLY,
    days=(timesheet_api.ShiftSpec(start=time(9), end=time(18)),) * 5 + (None, None),
)


def _day(**values: Any) -> TimesheetDay:
    base: dict[str, Any] = {
        "rest_day": False,
        "shift_start": datetime(2026, 11, 2, 4, tzinfo=UTC),
        "worked_minutes": 0,
        "night_minutes": 0,
        "holiday_minutes": 0,
        "overtime_minutes": 0,
        "absence_code": None,
    }
    return TimesheetDay(**(base | values))


def _codes(day: TimesheetDay) -> list[tuple[str, str | None]]:
    return [
        (entry.code, None if entry.hours is None else str(entry.hours))
        for entry in day_entries(day, CODES)
    ]


def test_day_hours_split_so_codes_sum_to_worked() -> None:
    assert _codes(_day(worked_minutes=480)) == [("Я", "8.00")]
    # Смена 18–05: 11 часов, из них 7 ночных — «Я 4 Н 7».
    assert _codes(_day(worked_minutes=660, night_minutes=420)) == [("Я", "4.00"), ("Н", "7.00")]
    # Праздник целиком: ночь — «Н», остальное — «РВ»; «Я» не остаётся.
    assert _codes(_day(worked_minutes=480, night_minutes=120, holiday_minutes=480)) == [
        ("Н", "2.00"),
        ("РВ", "6.00"),
    ]
    assert _codes(_day(worked_minutes=450, overtime_minutes=90)) == [("Я", "7.50"), ("С", "1.50")]


def test_day_without_work_is_absence_or_day_off_or_empty() -> None:
    assert _codes(_day(absence_code="ОТ", rest_day=True, shift_start=None)) == [("ОТ", None)]
    assert _codes(_day(rest_day=True, shift_start=None)) == [("В", None)]
    # Смена по графику, отметок нет: ждёт решения — в клетке пусто, а не «В».
    assert _codes(_day()) == []
    assert _codes(_day(rest_day=True)) == []  # праздник со сменой по графику


def test_hours_are_decimal_to_hundredths() -> None:
    assert [str(hours(m)) for m in (470, 0, 1, 30)] == ["7.83", "0.00", "0.02", "0.50"]


def test_schedule_names_of_the_month() -> None:
    """Действующий на 1-е число и назначенные позже в месяце; повтор подряд — один раз."""
    assigned = [
        (date(2026, 9, 1), "Старый"),
        (date(2026, 10, 15), "Пятидневка"),
        (date(2026, 11, 10), "2/2 день"),
        (date(2026, 11, 20), "2/2 день"),
    ]
    assert schedule_names(assigned, MONTH) == "Пятидневка; 2/2 день"
    assert schedule_names([(MONTH, "Сутки")], MONTH) == "Сутки"
    assert schedule_names([(date(2026, 11, 5), "Сутки")], MONTH) == "Сутки"
    assert schedule_names([], MONTH) == ""


def _punch(day: date, hour: int, number: str) -> ClockPunch:
    return ClockPunch(
        terminal_key="entrance",
        clock_user_id=number,
        punched_at=datetime.combine(day, time(hour), tzinfo=ZONE).astimezone(UTC),
        direction=ClockDirection.UNKNOWN,
    )


async def _employee(
    hotel: Hotel,
    number: str,
    name: str,
    department: str | None,
    *,
    hired_on: date | None = None,
    dismissed_on: date | None = None,
    schedule_id: uuid.UUID | None = None,
) -> uuid.UUID:
    with tenant_context(hotel.tenant_id):
        employee = await timesheet_api.add_employee(
            timesheet_api.EmployeeCreate(
                personnel_number=number,
                full_name=name,
                department=department,
                hired_on=hired_on,
                dismissed_on=dismissed_on,
            )
        )
        await timesheet_api.map_clock_id(number, employee.id, actor_user_id=hotel.member_id)
        if schedule_id is not None:
            await timesheet_api.assign_schedule(
                timesheet_api.AssignmentCreate(
                    employee_id=employee.id, schedule_id=schedule_id, valid_from=MONTH
                ),
                actor_user_id=hotel.member_id,
            )
    return employee.id


async def _export(hotel: Hotel, month: date = MONTH) -> dict[str, Any]:
    with tenant_context(hotel.tenant_id):
        exported = await timesheet_api.export_month(month, actor_user_id=hotel.member_id)
    assert exported.filename == "Табель ноябрь 2026.json"
    payload: dict[str, Any] = json.loads(exported.content)
    return payload


async def test_month_snapshot_rows_days_and_totals(
    hotel: Hotel,
    other_hotel: Hotel,
    fake_time_clock: TerminalJournal,
    fake_accounting: TimesheetAccounting,
) -> None:
    with tenant_context(hotel.tenant_id):
        schedule = await timesheet_api.create_schedule(FIVE_DAYS, actor_user_id=None)
    await _employee(hotel, "007", "Юсупова Алия", "Номерной фонд", schedule_id=schedule.id)
    await _employee(hotel, "002", "Абенова Дина", "Номерной фонд")
    await _employee(hotel, "010", "Бекова Сая", None)
    await _employee(hotel, "011", "Уволена до месяца", "Кухня", dismissed_on=date(2026, 10, 31))
    await _employee(hotel, "012", "Принята после", "Кухня", hired_on=date(2026, 12, 1))
    await _employee(other_hotel, "001", "Чужой отель", "Кухня")
    fake_time_clock.publish(hotel.tenant_id, [_punch(MONDAY, 9, "007"), _punch(MONDAY, 18, "007")])
    await timesheet_api.sync_punches()

    sheet = await _export(hotel)

    assert (sheet["hotel"], sheet["month"], sheet["trial"]) == (
        "timesheet-hotel",
        "2026-11-01",
        True,
    )
    assert (sheet["closed_on"], sheet["corrections"]) == (None, [])
    assert sheet["absence_codes"] == {
        "vacation": "ОТ",
        "sick_leave": "Б",
        "business_trip": "К",
        "unpaid_leave": "А",
        "unexplained_absence": "НН",
        "truancy": "ПР",
        "childcare_leave": "ОЖ",
        "internship": "СТ",
    }
    rows = sheet["employees"]
    # По подразделениям, внутри — по ФИО; без подразделения — в конце.
    assert [(row["department"], row["personnel_number"]) for row in rows] == [
        ("Номерной фонд", "002"),
        ("Номерной фонд", "007"),
        ("", "010"),
    ]
    worker = rows[1]
    assert len(worker["days"]) == 30
    assert worker["days"][MONDAY.day - 1] == [{"code": "Я", "hours": "8.00"}]
    assert worker["days"][MONDAY.day + 4] == [{"code": "В", "hours": None}]  # суббота
    assert worker["days"][0] == [{"code": "В", "hours": None}]  # воскресенье 1-го
    assert (worker["days_worked"], worker["hours"], worker["schedule"]) == (
        1,
        "8.00",
        "Пятидневка 9–18",
    )
    assert set(worker["absence_days"].values()) == {0}
    assert (rows[0]["days"], rows[0]["schedule"]) == ([[] for _ in range(30)], "")
    assert ["2026-11-02", "Я", "8.00"] in [line[1:] for line in sheet["for_1c"]]


async def test_absence_code_counts_by_code(
    hotel: Hotel, fake_time_clock: TerminalJournal, fake_accounting: TimesheetAccounting
) -> None:
    with tenant_context(hotel.tenant_id):
        schedule = await timesheet_api.create_schedule(FIVE_DAYS, actor_user_id=None)
    employee_id = await _employee(hotel, "007", "Юсупова Алия", None, schedule_id=schedule.id)
    # Код отсутствия ставит исправление (#1477) — здесь прямо в день, как в test_days.
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(
                update(TimesheetDay)
                .where(
                    TimesheetDay.employee_id == employee_id,
                    TimesheetDay.work_date.in_([MONDAY, MONDAY + timedelta(days=1)]),
                )
                .values(absence_code="Б")
            )

    row = (await _export(hotel))["employees"][0]
    assert row["days"][MONDAY.day - 1] == [{"code": "Б", "hours": None}]
    assert {kind: count for kind, count in row["absence_days"].items() if count} == {
        "sick_leave": 2
    }
