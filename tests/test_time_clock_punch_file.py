"""Адаптер `punch_file`: выгрузка программы подрядчика в отметки (spec 0096 §3, #1479).

Общий контракт порта — `tests/test_time_clock_port.py`; здесь — раскладки выгрузки, которых
там нет: строки названия над заголовком, дата и время порознь, местное время, XLSX.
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
)

_ZONE = ZoneInfo("Asia/Almaty")
_HOTEL = uuid.UUID("11111111-2222-3333-4444-555555555555")


def _local(hour: int, minute: int = 0, second: int = 0, day: int = 1) -> datetime:
    """Местное время отеля в UTC — ожидание теста не зависит от версии tzdata."""
    return datetime(2026, 12, day, hour, minute, second, tzinfo=_ZONE).astimezone(UTC)


def _rows(*lines: Sequence[str]) -> tuple[TableRow, ...]:
    return tuple(TableRow(number, tuple(cells)) for number, cells in enumerate(lines, start=1))


def test_title_rows_names_and_repeated_header_are_skipped() -> None:
    rows = _rows(
        ["Отчёт об отметках за 01.12.2026"],
        ["AC-No.", "Name", "Department", "Date", "Time", "State", "Device"],
        ["17", "Айгерим", "Хозяйственная служба", "01.12.2026", "9:00", "C/In", "Вход"],
        ["", "Тревога двери", "", "01.12.2026", "09:05", "", "Вход"],
        ["AC-No.", "Name", "Department", "Date", "Time", "State", "Device"],
        ["17", "Айгерим", "Хозяйственная служба", "01.12.2026", "18:01:30", "C/Out", "Выход"],
    )
    assert punches_from_table(rows, _ZONE) == (
        ClockPunch("Вход", "17", _local(9), ClockDirection.IN),
        ClockPunch("Выход", "17", _local(18, 1, 30), ClockDirection.OUT),
    )


@pytest.mark.parametrize(
    ("header", "cells", "expected"),
    [
        (["Personnel ID", "Punch Time"], ["17", "2026-12-01 09:00:00"], _local(9)),
        (["User ID", "Время"], ["17", "2026-12-01T09:00"], _local(9)),
        (["ID", "Дата и время"], ["17", "01.12.2026 09:00"], _local(9)),
        (["Номер в терминале", "Дата/время"], ["17", "2026/12/01 09:00:15"], _local(9, 0, 15)),
        (["PIN", "Event Time"], ["17", "2026-12-01T09:00:00+06:00"], _local(8)),
        (["Employee ID", "Date", "Time"], ["17", "2026-12-01", "09:00:00"], _local(9)),
        (["Emp ID", "Дата", "Время"], ["17", "01.12.26", "23:59"], _local(23, 59)),
        (["ID", "Date", "Time"], ["17", "", "2026-12-01T09:00:00"], _local(9)),
        (["ID", "Date", "Time"], ["17", "2026-12-01T00:00:00", "09:00:00"], _local(9)),
        (["ID", "Date", "Time"], ["17", "2026-12-01T00:00:00", ""], _local(0)),
    ],
)
def test_time_layouts(header: list[str], cells: list[str], expected: datetime) -> None:
    (punch,) = punches_from_table(_rows(header, cells), _ZONE)
    assert punch.punched_at == expected
    assert (punch.terminal_key, punch.direction) == (DEFAULT_TERMINAL, ClockDirection.UNKNOWN)


@pytest.mark.parametrize(
    "value",
    ["12/01/2026 09:00", "2026-12-01", "09:00", "вчера", "32.12.2026 09:00"],
)
def test_unreadable_time_names_the_line_without_the_row(value: str) -> None:
    rows = _rows(["ID", "Имя", "Время отметки"], ["999999", "Данияр", value])
    with pytest.raises(PunchFileError) as error:
        punches_from_table(rows, _ZONE)
    assert (error.value.problem, error.value.line) == (PunchFileProblem.TIME, 2)
    assert "999999" not in str(error.value)
    assert "Данияр" not in str(error.value)


@pytest.mark.parametrize("day", ["2026-12-01T00:00:00", "01.12.2026"])
@pytest.mark.parametrize("clock", ["25:00", "9ч00"])
def test_unparsed_time_next_to_a_date_is_refused(day: str, clock: str) -> None:
    rows = _rows(["ID", "Date", "Time"], ["17", day, clock])
    with pytest.raises(PunchFileError) as error:
        punches_from_table(rows, _ZONE)
    assert (error.value.problem, error.value.line) == (PunchFileProblem.TIME, 2)


def test_missing_columns_reject_the_whole_file() -> None:
    rows = _rows(["Name", "Department"], ["Айгерим", "Хозяйственная служба"])
    with pytest.raises(PunchFileError) as error:
        punches_from_table(rows, _ZONE)
    assert (error.value.problem, error.value.line) == (PunchFileProblem.COLUMNS, None)


def test_number_that_would_not_fit_is_a_value_error() -> None:
    rows = _rows(["ID", "Time"], ["1" * 25, "2026-12-01 09:00"])
    with pytest.raises(PunchFileError) as error:
        punches_from_table(rows, _ZONE)
    assert (error.value.problem, error.value.line) == (PunchFileProblem.VALUE, 2)


def test_long_terminal_name_is_cut_to_the_column() -> None:
    rows = _rows(["ID", "Time", "Device Name"], ["17", "2026-12-01 09:00", "Служебный вход  " * 4])
    (punch,) = punches_from_table(rows, _ZONE)
    assert len(punch.terminal_key) <= 32
    assert punch.terminal_key.startswith("Служебный вход Служебный")


@pytest.mark.parametrize(
    ("state", "direction"),
    [
        ("Check In", ClockDirection.IN),
        ("check-in", ClockDirection.IN),
        ("Вход", ClockDirection.IN),
        ("Приход", ClockDirection.IN),
        ("Break In", ClockDirection.IN),
        ("Check Out", ClockDirection.OUT),
        ("OT-Out", ClockDirection.OUT),
        ("Уход", ClockDirection.OUT),
        ("0", ClockDirection.UNKNOWN),
        ("Face", ClockDirection.UNKNOWN),
        ("", ClockDirection.UNKNOWN),
    ],
)
def test_direction_values(state: str, direction: ClockDirection) -> None:
    rows = _rows(["ID", "Time", "Punch State"], ["17", "2026-12-01 09:00", state])
    (punch,) = punches_from_table(rows, _ZONE)
    assert punch.direction is direction


async def test_xlsx_export_through_the_sandbox() -> None:
    book = build_xlsx(
        "Отметки",
        [
            ["Отчёт за декабрь"],
            ["Personnel ID", "First Name", "Punch Time", "Punch State", "Device Name"],
            ["17", "Айгерим", "2026-12-01 09:00:00", "Check In", "Служебный вход"],
            ["18", "Данияр", "2026-12-01 21:00:00", "Check Out", "Служебный вход"],
        ],
        widths=[10, 10, 20, 10, 16],
    )
    punches = await PunchFileTimeClockAdapter().read_punch_file(_HOTEL, book, zone=_ZONE)
    assert punches == (
        ClockPunch("Служебный вход", "17", _local(9), ClockDirection.IN),
        ClockPunch("Служебный вход", "18", _local(21), ClockDirection.OUT),
    )


async def test_unreadable_table_is_a_format_error() -> None:
    with pytest.raises(PunchFileError) as error:
        await PunchFileTimeClockAdapter().read_punch_file(_HOTEL, b"PK\x03\x04 broken", zone=_ZONE)
    assert (error.value.problem, error.value.line) == (PunchFileProblem.FORMAT, None)


async def test_cursor_comes_back_as_is() -> None:
    """Отель перешёл на файл с терминала: старый курсор не роняет проход воркера."""
    batch = await PunchFileTimeClockAdapter().fetch_punches(_HOTEL, cursor="500")
    assert (batch.punches, batch.cursor) == ((), "500")
