"""Файлы ведущего табель (spec 0096 §3, §8, §10; #1479): загрузка отметок без двойных, сверка
с программой терминалов ничего не пишет, итоги ручного табеля, отказ без содержимого файла,
изоляция отелей. Файл отметок — CSV Fake-адаптера в порту; итоги — через песочницу ядра."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from hospitality.modules.timesheet import api as timesheet_api
from hospitality.modules.timesheet import files
from hospitality.modules.timesheet.manual_totals import manual_totals
from hospitality.modules.timesheet.models import PunchSource, TimesheetPunch
from hospitality.modules.timesheet.tests.conftest import Hotel, TerminalJournal
from hospitality.platform.file_table import TableRow
from hospitality.shared import metrics
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.ports.time_clock import ClockDirection, ClockPunch
from hospitality.shared.tenancy import tenant_context

ZONE = ZoneInfo("Asia/Almaty")
MONDAY = date(2026, 11, 2)
TUESDAY = MONDAY + timedelta(days=1)
FIVE_DAYS = timesheet_api.ScheduleFields(
    name="Пятидневка 9–18",
    kind=timesheet_api.ScheduleKind.WEEKLY,
    days=(timesheet_api.ShiftSpec(start=time(9), end=time(18)),) * 5 + (None, None),
)
Side = timesheet_api.ClockSide


def at(day: date, hour: int, minute: int = 0, second: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute, second), tzinfo=ZONE).astimezone(UTC)


def punch_file(*punches: tuple[str, datetime]) -> bytes:
    """CSV Fake-адаптера: терминал, номер, время ISO 8601 с поясом, направление."""
    lines = ["terminal,clock_user_id,punched_at,direction"]
    lines += [f"door,{number},{moment.isoformat()}," for number, moment in punches]
    return "\n".join(lines).encode()


def journal_punch(number: str, moment: datetime) -> ClockPunch:
    return ClockPunch("entrance", number, moment, ClockDirection.UNKNOWN)


async def employee(hotel: Hotel, number: str) -> uuid.UUID:
    """Работник `T<номер>` с номером в терминале и пятидневкой с прошлой недели."""
    with tenant_context(hotel.tenant_id):
        created = await timesheet_api.add_employee(
            timesheet_api.EmployeeCreate(personnel_number=f"T{number}", full_name="Работник")
        )
        await timesheet_api.map_clock_id(number, created.id, actor_user_id=hotel.member_id)
        schedule = await timesheet_api.create_schedule(FIVE_DAYS, actor_user_id=None)
        await timesheet_api.assign_schedule(
            timesheet_api.AssignmentCreate(
                employee_id=created.id,
                schedule_id=schedule.id,
                valid_from=MONDAY - timedelta(days=7),
            ),
            actor_user_id=hotel.member_id,
        )
    return created.id


async def stored(hotel: Hotel) -> list[tuple[str, datetime, PunchSource]]:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            rows = await session.execute(
                select(
                    TimesheetPunch.clock_user_id, TimesheetPunch.punched_at, TimesheetPunch.source
                ).order_by(TimesheetPunch.punched_at)
            )
            return [(number, moment, source) for number, moment, source in rows]


async def load(hotel: Hotel, data: bytes) -> timesheet_api.PunchFileLoad:
    with tenant_context(hotel.tenant_id):
        return await timesheet_api.load_punch_file(data, actor_user_id=hotel.member_id)


async def test_load_adds_punches_once_and_counts_days(
    hotel: Hotel, fake_time_clock: TerminalJournal
) -> None:
    await employee(hotel, "17")
    data = punch_file(("17", at(MONDAY, 8, 55)), ("17", at(MONDAY, 18, 2)), ("99", at(MONDAY, 22)))
    counter = metrics.timesheet_punches_ingested_total.labels(source="file")
    before = counter._value.get()

    assert await load(hotel, data) == timesheet_api.PunchFileLoad(in_file=3, added=3)
    # Повтор того же файла и файл внахлёст ничего не удваивают.
    assert await load(hotel, data) == timesheet_api.PunchFileLoad(in_file=3, added=0)
    overlap = punch_file(("17", at(MONDAY, 18, 2)), ("17", at(TUESDAY, 9)))
    assert await load(hotel, overlap) == timesheet_api.PunchFileLoad(in_file=2, added=1)

    assert counter._value.get() == before + 4
    assert {source for _, _, source in await stored(hotel)} == {PunchSource.FILE}
    with tenant_context(hotel.tenant_id):
        (monday,) = await timesheet_api.list_days(MONDAY, MONDAY)
    assert (monday.worked_minutes, monday.first_in) == (480, at(MONDAY, 8, 55))


async def test_file_over_the_driver_parameter_limit_is_loaded(
    hotel: Hotel, fake_time_clock: TerminalJournal
) -> None:
    # asyncpg принимает не больше 32 767 параметров, у отметки их 8: одной вставкой — ~4 095.
    count = 32_767 // 8 + 500
    start = at(MONDAY, 0)
    data = punch_file(*(("17", start + timedelta(minutes=minute)) for minute in range(count)))

    assert await load(hotel, data) == timesheet_api.PunchFileLoad(in_file=count, added=count)
    assert len(await stored(hotel)) == count


async def test_unreadable_file_is_refused_without_its_content(
    hotel: Hotel, fake_time_clock: TerminalJournal
) -> None:
    data = punch_file(("17", at(MONDAY, 9))) + b"\ndoor,999999,yesterday,\n"

    with pytest.raises(AppError) as error:
        await load(hotel, data)

    assert (error.value.code, error.value.status_code) == ("ERR-TIMESHEET-005", 422)
    assert error.value.details == [{"problem": "time", "line": 3}]
    assert "999999" not in str(error.value)
    assert await stored(hotel) == []


async def test_clock_reconciliation_counts_and_writes_nothing(
    hotel: Hotel, fake_time_clock: TerminalJournal
) -> None:
    employee_id = await employee(hotel, "17")
    fake_time_clock.publish(
        hotel.tenant_id,
        [
            journal_punch("17", at(MONDAY, 9, 0, 37)),
            journal_punch("42", at(MONDAY, 12)),
            journal_punch("17", at(MONDAY, 18)),
            journal_punch("17", at(TUESDAY, 9)),  # дня нет в файле — не сверяется
        ],
    )
    await timesheet_api.sync_punches()
    before = await stored(hotel)
    # В выгрузке время без секунд.
    data = punch_file(("17", at(MONDAY, 9)), ("17", at(MONDAY, 13)))

    with tenant_context(hotel.tenant_id):
        result = await timesheet_api.reconcile_clock_file(data)

    assert (result.matched, result.program_only, result.ours_only) == (1, 1, 2)
    assert (result.first_day, result.last_day) == (MONDAY, MONDAY)
    assert [
        (item.side, item.clock_user_id, item.punched_at, item.employee_id)
        for item in result.discrepancies
    ] == [
        (Side.OURS_ONLY, "42", at(MONDAY, 12), None),
        (Side.PROGRAM_ONLY, "17", at(MONDAY, 13), employee_id),
        (Side.OURS_ONLY, "17", at(MONDAY, 18), employee_id),
    ]
    assert await stored(hotel) == before


async def test_long_discrepancy_list_is_cut_but_counts_are_full(
    hotel: Hotel, fake_time_clock: TerminalJournal, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(files, "MAX_LISTED_DISCREPANCIES", 2)
    data = punch_file(*(("17", at(MONDAY, hour)) for hour in range(9, 14)))

    with tenant_context(hotel.tenant_id):
        result = await timesheet_api.reconcile_clock_file(data)

    assert (result.matched, result.program_only, result.ours_only) == (0, 5, 0)
    assert [item.punched_at for item in result.discrepancies] == [at(MONDAY, 9), at(MONDAY, 10)]


async def test_reconciliation_does_not_see_other_hotel(
    hotel: Hotel, other_hotel: Hotel, fake_time_clock: TerminalJournal
) -> None:
    await load(other_hotel, punch_file(("17", at(MONDAY, 9))))

    with tenant_context(hotel.tenant_id):
        result = await timesheet_api.reconcile_clock_file(punch_file(("17", at(MONDAY, 9))))

    assert (result.matched, result.program_only, result.ours_only) == (0, 1, 0)


def test_double_punch_within_a_minute_pairs_once() -> None:
    nine = at(MONDAY, 9)
    pairs, program_only, ours_only = files.match_times(
        [nine, nine + timedelta(seconds=30)], [nine + timedelta(seconds=10)]
    )
    assert (pairs, program_only, ours_only) == (1, [nine + timedelta(seconds=30)], [])


async def test_manual_totals_against_days(hotel: Hotel, fake_time_clock: TerminalJournal) -> None:
    first = await employee(hotel, "17")
    second = await employee(hotel, "18")
    await load(
        hotel,
        punch_file(
            ("17", at(MONDAY, 9)),
            ("17", at(MONDAY, 18)),
            ("17", at(TUESDAY, 9)),
            ("17", at(TUESDAY, 18)),
            ("18", at(MONDAY, 9)),
            ("18", at(MONDAY, 18)),
        ),
    )
    totals = "Итоги за ноябрь\nТаб. №;ФИО;Дней;Часов\nT17;Айгерим;2;16\nT99;Данияр;1;8,5\n"

    with tenant_context(hotel.tenant_id):
        rows = await timesheet_api.reconcile_manual_totals(
            totals.encode(), MONDAY, MONDAY + timedelta(days=6)
        )

    assert [
        (
            row.personnel_number,
            row.employee_id,
            row.manual_days,
            row.manual_minutes,
            row.days,
            row.minutes,
            row.differs,
        )
        for row in rows
    ] == [
        ("T17", first, 2, 960, 2, 960, False),
        ("T18", second, None, None, 1, 480, True),
        ("T99", None, 1, 510, 0, 0, True),
    ]


async def test_manual_totals_period_is_bounded(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id), pytest.raises(ValueError):
        await timesheet_api.reconcile_manual_totals(b"", MONDAY, MONDAY - timedelta(days=1))


def _table(*rows: list[str]) -> tuple[TableRow, ...]:
    return tuple(TableRow(line, tuple(cells)) for line, cells in enumerate(rows, start=1))


@pytest.mark.parametrize(
    ("hours", "minutes"),
    [("176", 10560), ("176,5", 10590), ("176.25", 10575), ("176:30", 10590), ("", 0)],
)
def test_manual_hours_formats(hours: str, minutes: int) -> None:
    rows = _table(["Табельный номер", "Дни", "Часы"], ["T17", "22", hours])
    assert manual_totals(rows) == {"T17": (22, minutes)}


@pytest.mark.parametrize(
    ("rows", "problem", "line"),
    [
        (_table(["ФИО", "Дней"], ["Айгерим", "2"]), "columns", None),
        (_table(["Таб. №", "Дней", "Часов"], ["T17", "2", "много"]), "value", 2),
        (_table(["Таб. №", "Дней", "Часов"], ["T17", "2,5", "16"]), "value", 2),
        (_table(["Таб. №", "Дней", "Часов"], ["T17", "2", "16"], ["T17", "1", "8"]), "value", 3),
        (_table(["Таб. №", "Дней", "Часов"], ["T17", "2", "16:75"]), "value", 2),
    ],
    ids=["no-number-column", "hours-text", "fractional-days", "duplicate", "bad-minutes"],
)
def test_manual_file_problems_name_the_line(
    rows: tuple[TableRow, ...], problem: str, line: int | None
) -> None:
    with pytest.raises(AppError) as error:
        manual_totals(rows)
    assert error.value.code == "ERR-TIMESHEET-005"
    assert error.value.details == [{"problem": problem, "line": line}]
