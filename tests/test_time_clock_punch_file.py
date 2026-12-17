"""Адаптер `punch_file`: выгрузка программы подрядчика в отметки (spec 0096 §3, #1479).

Общий контракт порта — `tests/test_time_clock_port.py`; здесь — раскладки выгрузки, которых
там нет: строки названия над заголовком, дата и время порознь, местное время, XLSX, типовые
выгрузки программ ZKTeco и `attlog.dat` с флешки терминала. Образцы выдуманы, без ФИО
(слово основателя 17.12 в #1479): настоящий файл подрядчика сверяется шагом приёмки
`docs/runbooks/timesheet.md`.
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
    PunchColumn,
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


_IN, _OUT, _UNKNOWN = ClockDirection.IN, ClockDirection.OUT, ClockDirection.UNKNOWN


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        pytest.param(
            _rows(
                [
                    "Employee ID",
                    "First Name",
                    "Last Name",
                    "Department",
                    "Punch Time",
                    "Punch State",
                    "Verify Type",
                    "Area Name",
                    "Serial Number",
                    "Device Name",
                    "Upload Time",
                ],
                [
                    "17",
                    "Тест",
                    "Тест",
                    "Хозслужба",
                    "2026-12-01 09:00:00",
                    "Check In",
                    "Face",
                    "Отель",
                    "CQZ7000000001",
                    "Служебный вход",
                    "2026-12-01 09:00:05",
                ],
                [
                    "17",
                    "Тест",
                    "Тест",
                    "Хозслужба",
                    "2026-12-01 18:00:00",
                    "Check Out",
                    "Face",
                    "Отель",
                    "CQZ7000000001",
                    "Служебный вход",
                    "2026-12-01 18:00:04",
                ],
            ),
            [("Служебный вход", _local(9), _IN), ("Служебный вход", _local(18), _OUT)],
            id="zkbiotime-transaction",
        ),
        pytest.param(
            _rows(
                [
                    "emp_code",
                    "punch_time",
                    "punch_state",
                    "verify_type",
                    "terminal_sn",
                    "terminal_alias",
                    "area_alias",
                ],
                ["17", "2026-12-01 09:00:00", "0", "15", "CQZ7000000001", "", "Отель"],
            ),
            [("file", _local(9), _UNKNOWN)],
            id="zkbiotime-api-fields",
        ),
        pytest.param(
            _rows(
                [
                    "Department",
                    "Name",
                    "No.",
                    "Date/Time",
                    "Location ID",
                    "ID Number",
                    "VerifyCode",
                    "Status",
                    "CardNo",
                ],
                [
                    "Хозслужба",
                    "Тест",
                    "17",
                    "01.12.2026 9:00:00",
                    "1",
                    "AB000000",
                    "FP",
                    "C/In",
                    "",
                ],
                [
                    "Хозслужба",
                    "Тест",
                    "17",
                    "01.12.2026 18:00:00",
                    "1",
                    "AB000000",
                    "FP",
                    "C/Out",
                    "",
                ],
            ),
            [("1", _local(9), _IN), ("1", _local(18), _OUT)],
            id="zktime-5-export",
        ),
        pytest.param(
            _rows(
                ["AC-No.", "Name", "Department", "Date", "Time", "State", "Device"],
                ["17", "Тест", "Хозслужба", "2026-12-01", "09:00:00", "Check In", "Вход"],
            ),
            [("Вход", _local(9), _IN)],
            id="zktime-net-export",
        ),
        pytest.param(
            _rows(
                ["ID сотрудника", "Отдел", "Время отметки", "Статус отметки", "Имя устройства"],
                ["17", "Хозслужба", "01.12.2026 09:00:00", "Приход", "Служебный вход"],
                ["17", "Хозслужба", "01.12.2026 18:00:00", "Уход", "Служебный вход"],
            ),
            [("Служебный вход", _local(9), _IN), ("Служебный вход", _local(18), _OUT)],
            id="russian-export",
        ),
        pytest.param(
            _rows(
                ["Номер", "Дата", "Время", "Состояние", "Номер устройства"],
                ["17", "01.12.2026", "09:00", "Вход", "2"],
            ),
            [("2", _local(9), _IN)],
            id="russian-date-and-time",
        ),
    ],
)
def test_zkteco_exports(
    rows: tuple[TableRow, ...], expected: list[tuple[str, datetime, ClockDirection]]
) -> None:
    """Номер — из колонки номера в терминале, а не «ID Number» (удостоверение) и не имени."""
    punches = punches_from_table(rows, _ZONE)
    assert [(p.terminal_key, p.punched_at, p.direction) for p in punches] == expected
    assert {punch.clock_user_id for punch in punches} == {"17"}


@pytest.mark.parametrize(
    ("header", "missing"),
    [
        (["Name", "Department"], (PunchColumn.NUMBER, PunchColumn.TIME)),
        (["Табельный номер", "Время отметки"], (PunchColumn.NUMBER,)),
        (["ID Number", "Date/Time"], (PunchColumn.NUMBER,)),
        (["User ID", "Upload Time", "Device Name"], (PunchColumn.TIME,)),
        (["Сотрудник", "Когда"], (PunchColumn.NUMBER, PunchColumn.TIME)),
    ],
)
def test_unknown_headers_name_the_missing_columns(
    header: list[str], missing: tuple[PunchColumn, ...]
) -> None:
    """Незнакомые заголовки — отказ, называющий колонки, которых нет: по содержимому колонка
    не угадывается (слово основателя 17.12 в #1479)."""
    rows = _rows(["Отчёт об отметках"], header, ["999999", "2026-12-01 09:00:00", "Данияр"])
    with pytest.raises(PunchFileError) as error:
        punches_from_table(rows, _ZONE)
    assert (error.value.problem, error.value.line) == (PunchFileProblem.COLUMNS, None)
    assert error.value.missing == missing
    assert "999999" not in str(error.value)
    assert "Данияр" not in str(error.value)


def test_empty_table_misses_both_columns() -> None:
    with pytest.raises(PunchFileError) as error:
        punches_from_table((), _ZONE)
    assert error.value.missing == (PunchColumn.NUMBER, PunchColumn.TIME)


_ATTLOG = (
    b"        1\t2026-12-01 09:00:00\t1\t0\t1\t0\r\n"
    b"       17\t2026-12-01 09:05:12\t1\t0\t15\t0\r\n"
    b"       17\t2026-12-01 18:01:30\t1\t1\t15\t0\r\n"
)


async def test_attlog_from_usb_through_the_sandbox() -> None:
    """`attlog.dat`: табуляция, без заголовка; коды после времени не читаются — направление
    `unknown`, терминал — `file`."""
    punches = await PunchFileTimeClockAdapter().read_punch_file(_HOTEL, _ATTLOG, zone=_ZONE)
    assert punches == (
        ClockPunch(DEFAULT_TERMINAL, "1", _local(9), ClockDirection.UNKNOWN),
        ClockPunch(DEFAULT_TERMINAL, "17", _local(9, 5, 12), ClockDirection.UNKNOWN),
        ClockPunch(DEFAULT_TERMINAL, "17", _local(18, 1, 30), ClockDirection.UNKNOWN),
    )


def test_attlog_broken_line_is_named() -> None:
    rows = _rows(["17", "2026-12-01 09:00:00", "1", "0"], ["17", "2026-12-01 25:00:00", "1", "1"])
    with pytest.raises(PunchFileError) as error:
        punches_from_table(rows, _ZONE)
    assert (error.value.problem, error.value.line) == (PunchFileProblem.TIME, 2)


@pytest.mark.parametrize(
    "first",
    [
        ["17", "01.12.2026 09:00"],  # не тот вид времени
        ["17", "2026-12-01 09:00:00", "Check In"],  # текст после времени
        ["Иван Петров", "2026-12-01 09:00:00"],  # не номер
        ["17 2026-12-01 09:00:00 1 0"],  # одна ячейка: разделитель не табуляция
    ],
)
def test_headerless_file_that_is_not_attlog_is_refused(first: list[str]) -> None:
    with pytest.raises(PunchFileError) as error:
        punches_from_table(_rows(first), _ZONE)
    assert error.value.problem is PunchFileProblem.COLUMNS
    assert error.value.missing == (PunchColumn.NUMBER, PunchColumn.TIME)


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
