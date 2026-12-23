"""Контракт `AccountingPort.export_timesheet` — табель месяца файлом (R-7, ADR-007, spec 0096 §7).

Канон — `tests/test_accounting_port.py`: один набор на ВСЕ адаптеры, у каждого свой
«читатель» файла. Контракт: строки «для 1С» — по одной на пару «день — вид времени», ровно
из снимка; табельный номер с ведущими нулями цел; имя «Табель <месяц> <год>»; тот же снимок —
те же байты. Ниже — раскладка Excel: шапка, пометка пробного месяца, графы формы ручного
табеля отеля (#1597) и дни недели, клетки дня, итоги числами, группы по подразделениям,
исправления, формул нет; лист «Табель» принимает обратно «Сверка с ручным табелем».
"""

from __future__ import annotations

import io
import json
import zipfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from xml.etree import ElementTree

import pytest
from pydantic import ValidationError

from hospitality.integrations.accounting import FakeAccountingAdapter, OneCXlsxAccountingAdapter
from hospitality.integrations.accounting.timesheet_xlsx import (
    CORRECTIONS_SHEET,
    NOT_CLOSED,
    ONEC_HEADER,
    ONEC_SHEET,
    TIMESHEET_SHEET,
    TRIAL_MARK,
)
from hospitality.integrations.accounting.xlsx import XLSX_CONTENT_TYPE
from hospitality.modules.timesheet.manual_totals import ManualLine, manual_totals
from hospitality.platform.file_table import read_table
from hospitality.shared.ports.accounting.port import AccountingPort
from hospitality.shared.ports.accounting.timesheet import (
    AbsenceKind,
    TimesheetCorrectionRow,
    TimesheetDayEntry,
    TimesheetDocument,
    TimesheetEmployeeRow,
)

_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
MONTH = date(2026, 2, 1)  # 28 дней
ABSENCE = {AbsenceKind.VACATION: "ОТ", AbsenceKind.SICK_LEAVE: "Б"}
Onec = tuple[str, str, str, Decimal | None]


def _days(**marks: tuple[TimesheetDayEntry, ...]) -> tuple[tuple[TimesheetDayEntry, ...], ...]:
    """Дни февраля: `d3=(…)` — виды времени 3-го числа, остальные пусты."""
    return tuple(marks.get(f"d{day}", ()) for day in range(1, 29))


def _row(
    number: str, name: str, department: str, **marks: tuple[TimesheetDayEntry, ...]
) -> TimesheetEmployeeRow:
    return TimesheetEmployeeRow(
        personnel_number=number,
        full_name=name,
        position="Горничная",
        department=department,
        days=_days(**marks),
        days_worked=2,
        hours=Decimal("19"),
        night_hours=Decimal("7"),
        holiday_hours=Decimal("0"),
        overtime_hours=Decimal("1.5"),
        absence_days={AbsenceKind.VACATION: 1, AbsenceKind.SICK_LEAVE: 0},
        schedule="2/2 день" if department else "",
    )


def _sheet(*, trial: bool = True, corrections: bool = False) -> TimesheetDocument:
    return TimesheetDocument(
        hotel="Отель «Тест»",
        month=MONTH,
        trial=trial,
        absence_codes=ABSENCE,
        employees=(
            _row(
                "007",
                "Аманова Айгерим",
                "Номерной фонд",
                d2=(TimesheetDayEntry(code="Я", hours=Decimal("8")),),
                d3=(
                    TimesheetDayEntry(code="Я", hours=Decimal("4")),
                    TimesheetDayEntry(code="Н", hours=Decimal("7")),
                ),
                d4=(TimesheetDayEntry(code="В"),),
                d5=(TimesheetDayEntry(code="ОТ"),),
            ),
            _row("=1+1", "=HYPERLINK(1)", "Номерной фонд", d6=(TimesheetDayEntry(code="В"),)),
            _row("12", "Бекова Дана", "", d9=(TimesheetDayEntry(code="Я", hours=Decimal("7.5")),)),
        ),
        corrections=(
            (
                TimesheetCorrectionRow(
                    work_date=date(2026, 2, 3),
                    personnel_number="007",
                    full_name="Аманова Айгерим",
                    change="Уход 08:00",
                    reason="Забыл(а) отметиться",
                    author="Сериков Ерлан",
                    made_at=datetime(2026, 2, 4, 9, 15, tzinfo=UTC),
                ),
            )
            if corrections
            else ()
        ),
    )


EXPECTED_ONEC: list[Onec] = [
    ("007", "2026-02-02", "Я", Decimal("8")),
    ("007", "2026-02-03", "Я", Decimal("4")),
    ("007", "2026-02-03", "Н", Decimal("7")),
    ("007", "2026-02-04", "В", None),
    ("007", "2026-02-05", "ОТ", None),
    ("=1+1", "2026-02-06", "В", None),
    ("12", "2026-02-09", "Я", Decimal("7.5")),
]


def read_book(content: bytes) -> dict[str, dict[str, str | Decimal]]:
    """Ячейки каждого листа по адресу: текст — из общей таблицы строк, число — числом."""
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        shared = [
            "".join(text.text or "" for text in item.iter(f"{_MAIN}t"))
            for item in ElementTree.fromstring(archive.read("xl/sharedStrings.xml"))
        ]
        workbook = ElementTree.fromstring(archive.read("xl/workbook.xml"))
        book: dict[str, dict[str, str | Decimal]] = {}
        for sheet in workbook.iter(f"{_MAIN}sheet"):
            number = sheet.get(f"{_REL}id", "").removeprefix("rId")
            xml = ElementTree.fromstring(archive.read(f"xl/worksheets/sheet{number}.xml"))
            assert not list(xml.iter(f"{_MAIN}f")), "формул в книге нет"
            cells: dict[str, str | Decimal] = {}
            for cell in xml.iter(f"{_MAIN}c"):
                raw = cell.findtext(f"{_MAIN}v", "")
                is_text = cell.get("t") == "s"
                cells[cell.get("r", "")] = shared[int(raw)] if is_text else Decimal(raw)
            book[sheet.get("name", "")] = cells
    return book


def _rows(
    cells: dict[str, str | Decimal], columns: Sequence[str]
) -> list[list[str | Decimal | None]]:
    numbers = sorted({int("".join(c for c in ref if c.isdigit())) for ref in cells})
    return [[cells.get(f"{column}{n}") for column in columns] for n in numbers]


def _xlsx_onec(content: bytes) -> list[Onec]:
    table = _rows(read_book(content)[ONEC_SHEET], "ABCDE")
    assert table[0] == list(ONEC_HEADER)
    found: list[Onec] = []
    for number, _name, day, code, hours in table[1:]:
        assert isinstance(number, str) and isinstance(day, str) and isinstance(code, str)
        assert hours is None or isinstance(hours, Decimal)
        day_number, month, year = day.split(".")
        found.append((number, f"{year}-{month}-{day_number}", code, hours))
    return found


def _json_onec(content: bytes) -> list[Onec]:
    return [
        (number, day, code, None if hours is None else Decimal(hours))
        for number, day, code, hours in json.loads(content)["for_1c"]
    ]


@dataclass(frozen=True)
class Case:
    make: Callable[[], AccountingPort]
    onec: Callable[[bytes], list[Onec]]
    extension: str


CASES = {
    "onec_xlsx": Case(OneCXlsxAccountingAdapter, _xlsx_onec, ".xlsx"),
    "fake": Case(FakeAccountingAdapter, _json_onec, ".json"),
}


@pytest.fixture(params=list(CASES))
def case(request: pytest.FixtureRequest) -> Case:
    return CASES[request.param]


async def test_onec_rows_are_exactly_the_snapshot_entries(case: Case) -> None:
    exported = await case.make().export_timesheet(_sheet())
    assert case.onec(exported.content) == EXPECTED_ONEC


async def test_filename_names_month_and_year(case: Case) -> None:
    exported = await case.make().export_timesheet(_sheet())
    assert exported.filename == f"Табель февраль 2026{case.extension}"


async def test_same_snapshot_same_bytes(case: Case) -> None:
    adapter = case.make()
    first = await adapter.export_timesheet(_sheet(corrections=True))
    second = await adapter.export_timesheet(_sheet(corrections=True))
    assert first.content == second.content


def test_snapshot_rows_must_fit_the_month() -> None:
    row = _row("1", "А", "")
    with pytest.raises(ValidationError):
        TimesheetDocument(
            hotel="Отель",
            month=date(2026, 3, 1),  # 31 день, а у строки 28
            trial=False,
            absence_codes=ABSENCE,
            employees=(row,),
        )
    with pytest.raises(ValidationError):
        TimesheetDocument(
            hotel="Отель",
            month=MONTH,
            trial=False,
            absence_codes={AbsenceKind.VACATION: "ОТ"},
            employees=(row,),
        )


async def test_fake_keeps_exported_snapshots() -> None:
    fake = FakeAccountingAdapter()
    sheet = _sheet()
    await fake.export_timesheet(sheet)
    assert fake.timesheets == [sheet]


# --- Раскладка Excel -------------------------------------------------------------------


async def _book(sheet: TimesheetDocument) -> dict[str, dict[str, str | Decimal]]:
    exported = await OneCXlsxAccountingAdapter().export_timesheet(sheet)
    assert exported.content_type == XLSX_CONTENT_TYPE
    return read_book(exported.content)


async def test_xlsx_sheets_in_order() -> None:
    exported = await OneCXlsxAccountingAdapter().export_timesheet(_sheet())
    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        workbook = ElementTree.fromstring(archive.read("xl/workbook.xml"))
    names = [sheet.get("name") for sheet in workbook.iter(f"{_MAIN}sheet")]
    assert names == [TIMESHEET_SHEET, ONEC_SHEET, CORRECTIONS_SHEET]


async def test_xlsx_header_marks_trial_and_open_month() -> None:
    cells = (await _book(_sheet(trial=True)))[TIMESHEET_SHEET]
    assert cells["A1"] == "Отель «Тест»"
    assert cells["A2"] == "ТАБЕЛЬ учёта рабочего времени"
    assert cells["A3"] == "Период: февраль 2026"
    assert cells["A4"] == NOT_CLOSED
    assert cells["A5"] == TRIAL_MARK
    plain = (await _book(_sheet(trial=False)))[TIMESHEET_SHEET]
    assert TRIAL_MARK not in plain.values()


async def test_xlsx_closed_month_names_date_and_who() -> None:
    sheet = _sheet().model_copy(
        update={"closed_on": date(2026, 3, 2), "closed_by": "Сериков Ерлан"}
    )
    cells = (await _book(sheet))[TIMESHEET_SHEET]
    assert cells["A4"] == "Закрыт 02.03.2026, Сериков Ерлан"


async def test_xlsx_timesheet_follows_the_hotel_form() -> None:
    """Графы формы ручного табеля отеля в её порядке, дни недели под числами, правее — то,
    чего в форме нет; строки по подразделениям (#1597)."""
    table = _rows((await _book(_sheet(trial=False)))[TIMESHEET_SHEET], _columns(4 + 28 + 2 + 2 + 4))
    header, weekdays = table[4], table[5]
    assert header[:5] == ["№", "ФИО", "Должность", "График работы по штатному расписанию", "1"]
    assert header[31] == "28"
    assert header[32:] == [
        "Итого отработано за месяц, часов",
        "Отработано сверх нормы, часов",
        "Кол-во дней трудового отпуска",
        "Кол-во дней больничного",
        "Отработано дней",
        "Ночных, часов",
        "Выходные и праздники, часов",
        "Табельный номер",
    ]
    # 1 февраля 2026 — воскресенье.
    assert weekdays[4:11] == ["вс", "пн", "вт", "ср", "чт", "пт", "сб"]
    assert table[6][0] == "Номерной фонд"
    first = table[7]
    assert first[:4] == ["1", "Аманова Айгерим", "Горничная", "2/2 день"]
    assert first[4] == ""
    assert first[5:9] == ["Я 8", "Я 4 Н 7", "В", "ОТ"]
    assert first[32:] == [
        Decimal(19),
        Decimal("1.5"),
        Decimal(1),
        Decimal(0),
        Decimal(2),
        Decimal(7),
        Decimal(0),
        "007",
    ]
    assert (table[8][1], table[8][-1]) == ("=HYPERLINK(1)", "=1+1")  # текст, а не формула
    assert table[9][0] == "Без подразделения"
    assert table[10][:4] == ["3", "Бекова Дана", "Горничная", ""]
    assert table[10][4 + 8] == "Я 7,5"
    assert table[10][-1] == "12"


async def test_xlsx_day_code_columns_in_the_hotel_form_order() -> None:
    every = {kind: kind.value.upper() for kind in AbsenceKind}
    row = _row("1", "Аманова Айгерим", "").model_copy(
        update={"absence_days": {kind: 0 for kind in AbsenceKind}}
    )
    sheet = _sheet().model_copy(update={"absence_codes": every, "employees": (row,)})
    header = _rows((await _book(sheet))[TIMESHEET_SHEET], _columns(4 + 28 + 2 + 8 + 4))[5]
    assert header[34:42] == [
        "Отработано стажировочных дней",
        "Кол-во дней трудового отпуска",
        "Кол-во дней больничного",
        "Кол-во дней отпуска по уходу",
        "Кол-во дней командировки",
        "Кол-во дней отпуска без сохранения",
        "Кол-во дней прогула",
        "Кол-во дней неявки по невыясненной причине",
    ]


async def test_timesheet_sheet_reads_back_in_manual_reconciliation() -> None:
    """Выгруженный «Табель» — годный файл «Сверки с ручным табелем»: по табельному номеру,
    часы — «Итого отработано за месяц», дни — «Отработано дней»."""
    exported = await OneCXlsxAccountingAdapter().export_timesheet(_sheet())
    totals = manual_totals(read_table(exported.content))
    assert not totals.by_name
    assert {number: (line.days, line.minutes) for number, line in totals.lines.items()} == {
        "007": (2, 19 * 60),
        "=1+1": (2, 19 * 60),
        "12": (2, 19 * 60),
    }
    assert all(isinstance(line, ManualLine) for line in totals.lines.values())


async def test_xlsx_corrections_sheet_without_comments() -> None:
    table = _rows((await _book(_sheet(corrections=True)))[CORRECTIONS_SHEET], "ABCDEFGH")
    assert table[0][:7] == [
        "День",
        "Табельный номер",
        "ФИО",
        "Что изменено",
        "Причина",
        "Кто исправил",
        "Когда",
    ]
    assert table[1] == [
        "03.02.2026",
        "007",
        "Аманова Айгерим",
        "Уход 08:00",
        "Забыл(а) отметиться",
        "Сериков Ерлан",
        "04.02.2026 09:15",
        None,
    ]
    empty = _rows((await _book(_sheet()))[CORRECTIONS_SHEET], "ABCDEFG")
    assert len(empty) == 1  # только заголовок


def _columns(count: int) -> list[str]:
    letters = []
    for index in range(count):
        name, index = "", index + 1
        while index:
            index, rest = divmod(index - 1, 26)
            name = chr(ord("A") + rest) + name
        letters.append(name)
    return letters
