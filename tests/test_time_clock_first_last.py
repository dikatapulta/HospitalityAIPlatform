"""Отчёт ZKBioTime «First & Last» в отметки (#1597, spec 0096 §3).

Раскладка — с настоящего файла пилотного отеля: ячейка A1 «First & Last», строка 2 —
заголовок, строка — работник за день, первая и последняя отметка дня. Образцы выдуманы:
без ФИО, номера — не ИИН (щит публичности ИИН ловит).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from hospitality.integrations.accounting.xlsx import build_xlsx
from hospitality.integrations.time_clock import PunchFileTimeClockAdapter
from hospitality.integrations.time_clock.punch_table import DEFAULT_TERMINAL, punches_from_table
from hospitality.platform.file_table import TableRow
from hospitality.shared.ports.time_clock import (
    ClockDirection,
    ClockPunch,
    PunchFileError,
    PunchFileProblem,
    PunchWindow,
)

_ZONE = ZoneInfo("Asia/Almaty")
_HOTEL = uuid.UUID("11111111-2222-3333-4444-555555555555")
_HEADER = (
    "Employee ID",
    "First Name",
    "Last Name",
    "Nick Name",
    "Department",
    "Position Code",
    "Position",
    "Date",
    "Weekday",
    "First Punch",
    "Last Punch",
    "Total Time",
)
_DAY_WORKER = "000000000017"
_NIGHT_WORKER = "000000000018"


def _local(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=_ZONE).astimezone(UTC)


def _punch(number: str, day: int, hour: int, minute: int = 0) -> ClockPunch:
    return ClockPunch(DEFAULT_TERMINAL, number, _local(day, hour, minute), ClockDirection.UNKNOWN)


def _row(number: str, day: str, first: str, last: str) -> list[str]:
    return [number, "Имя", "Фамилия", "", "Отдел", "", "Должность", day, "Mon", first, last, ""]


def _rows(*lines: Sequence[str]) -> tuple[TableRow, ...]:
    return tuple(TableRow(number, tuple(cells)) for number, cells in enumerate(lines, start=1))


def test_day_row_gives_first_and_last_punch() -> None:
    """Две отметки дня, направление `unknown`; имя, отдел и «Total Time» не читаются."""
    rows = _rows(
        ["First & Last"],
        _HEADER,
        _row(_DAY_WORKER, "2026-11-02", "08:55", "18:02"),
        _row(_DAY_WORKER, "2026-11-03", "09:01", "09:01"),
        _row(_DAY_WORKER, "2026-11-04", "", ""),
    )
    assert punches_from_table(rows, _ZONE) == (
        _punch(_DAY_WORKER, 2, 8, 55),
        _punch(_DAY_WORKER, 2, 18, 2),
        _punch(_DAY_WORKER, 3, 9, 1),
    )


def test_night_shift_keeps_both_punches_of_the_day() -> None:
    """Ночная смена 20–08: первая отметка дня — уход прошлой смены, последняя — приход новой.
    Обе остаются отметками; пару им по времени ставит расчёт дня (spec 0096 §5)."""
    rows = _rows(
        _HEADER,
        _row(_NIGHT_WORKER, "2026-11-02", "19:58", "19:58"),
        _row(_NIGHT_WORKER, "2026-11-03", "08:03", "19:55"),
        _row(_NIGHT_WORKER, "2026-11-04", "08:01", "08:01"),
    )
    assert punches_from_table(rows, _ZONE) == (
        _punch(_NIGHT_WORKER, 2, 19, 58),
        _punch(_NIGHT_WORKER, 3, 8, 3),
        _punch(_NIGHT_WORKER, 3, 19, 55),
        _punch(_NIGHT_WORKER, 4, 8, 1),
    )


@pytest.mark.parametrize(
    ("header", "cells"),
    [
        (
            ["ID сотрудника", "Дата", "Первая отметка", "Последняя отметка"],
            ["17", "02.11.2026", "08:55", "18:02"],
        ),
        (
            ["Employee ID", "First Punch", "Last Punch"],
            ["17", "2026-11-02 08:55", "2026-11-02 18:02"],
        ),
        (
            ["Employee ID", "Date", "First Punch", "Last Punch"],
            ["17", "2026-11-02T00:00:00", "08:55:00", "18:02:00"],
        ),
    ],
)
def test_other_spellings_of_the_report(header: list[str], cells: list[str]) -> None:
    """Русские названия, полные дата и время в ячейке, ячейки XLSX «дата» и «время»."""
    assert punches_from_table(_rows(header, cells), _ZONE) == (
        _punch("17", 2, 8, 55),
        _punch("17", 2, 18, 2),
    )


@pytest.mark.parametrize(("first", "last"), [("8:55", "25:00"), ("—", "18:02")])
def test_unreadable_punch_names_the_line(first: str, last: str) -> None:
    rows = _rows(
        _HEADER, _row("17", "2026-11-02", "08:00", "17:00"), _row("17", "2026-11-03", first, last)
    )
    with pytest.raises(PunchFileError) as error:
        punches_from_table(rows, _ZONE)
    assert (error.value.problem, error.value.line) == (PunchFileProblem.TIME, 3)


def test_last_punch_outside_the_window_is_refused() -> None:
    window = PunchWindow(earliest=_local(1, 0), latest=_local(2, 12))
    rows = _rows(_HEADER, _row("17", "2026-11-02", "08:55", "18:02"))
    with pytest.raises(PunchFileError) as error:
        punches_from_table(rows, _ZONE, window)
    assert (error.value.problem, error.value.line) == (PunchFileProblem.TIME, 2)


async def test_xlsx_report_through_the_sandbox() -> None:
    book = build_xlsx(
        "First & Last",
        [["First & Last"], list(_HEADER), _row("17", "2026-11-02", "08:55", "18:02")],
        widths=[12] * len(_HEADER),
    )
    punches = await PunchFileTimeClockAdapter().read_punch_file(_HOTEL, book, zone=_ZONE)
    assert punches == (_punch("17", 2, 8, 55), _punch("17", 2, 18, 2))
