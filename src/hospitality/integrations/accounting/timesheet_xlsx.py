"""Табель месяца книгой Excel: листы «Табель», «Для 1С», «Исправления» (spec 0096 §7, #1478).

Раскладка — умолчание до образца бухгалтерии отеля: обязательной формы табеля нет, форму
задаёт акт работодателя (ТК РК ст. 79 п. 3), и образец ляжет второй раскладкой адаптера.

Значения — ровно из снимка `TimesheetDocument`: адаптер ничего не считает. Часы и итоги —
числа, табельный номер и всё прочее — текст: ведущие нули целы, «=…» не формула. Клетка дня
«Табеля» — виды времени подряд («Я 4 Н 7»), лист «Для 1С» — те же виды по строке на пару
«день — вид времени»: колонки бухгалтерия сопоставляет в обработке загрузки один раз.
"""

from __future__ import annotations

import calendar
from collections.abc import Sequence
from decimal import Decimal
from typing import Final

from hospitality.integrations.accounting.xlsx import (
    XLSX_CONTENT_TYPE,
    Cell,
    CellStyle,
    Sheet,
    build_book,
)
from hospitality.shared.ports.accounting import (
    ExportFile,
    TimesheetDayEntry,
    TimesheetDocument,
    TimesheetEmployeeRow,
)

MONTHS: Final = (
    "январь",
    "февраль",
    "март",
    "апрель",
    "май",
    "июнь",
    "июль",
    "август",
    "сентябрь",
    "октябрь",
    "ноябрь",
    "декабрь",
)
TIMESHEET_SHEET: Final = "Табель"
ONEC_SHEET: Final = "Для 1С"
CORRECTIONS_SHEET: Final = "Исправления"
TITLE: Final = "Табель учёта рабочего времени за {month} {year}"
NOT_CLOSED: Final = "Не закрыт"
CLOSED: Final = "Закрыт {date}, {who}"
TRIAL_MARK: Final = "ПРОБНЫЙ — не для расчёта зарплаты"
NO_DEPARTMENT: Final = "Без подразделения"
PERSON_HEADER: Final = ("№", "Табельный номер", "ФИО", "Должность", "Подразделение")
TOTALS_HEADER: Final = ("Дней явки", "Часов", "Ночных", "Выходные и праздники", "Сверхурочно")
ABSENCE_HEADER: Final = "{code}, дней"
ONEC_HEADER: Final = ("Табельный номер", "ФИО", "Дата", "Код", "Часы")
CORRECTIONS_HEADER: Final = (
    "День",
    "Табельный номер",
    "ФИО",
    "Что изменено",
    "Причина",
    "Кто исправил",
    "Когда",
)

_PLAIN: Final = CellStyle()
_BOLD: Final = CellStyle(bold=True)
_HEAD: Final = CellStyle(bold=True, border=True, center=True, wrap=True)
_BOX: Final = CellStyle(border=True)
_BOX_CENTER: Final = CellStyle(border=True, center=True)
_PERSON_WIDTHS: Final = (5, 11, 32, 22, 20)
_DAY_WIDTH: Final = 8
_TOTAL_WIDTH: Final = 10


def timesheet_filename(sheet: TimesheetDocument, extension: str) -> str:
    """«Табель декабрь 2026.xlsx» — одно имя у всех адаптеров."""
    return f"Табель {MONTHS[sheet.month.month - 1]} {sheet.month.year}.{extension}"


def render_timesheet_xlsx(sheet: TimesheetDocument) -> ExportFile:
    """Книга из трёх листов: тот же снимок — те же байты."""
    return ExportFile(
        filename=timesheet_filename(sheet, "xlsx"),
        content_type=XLSX_CONTENT_TYPE,
        content=build_book([_timesheet(sheet), _for_onec(sheet), _corrections(sheet)]),
    )


def day_text(entries: Sequence[TimesheetDayEntry]) -> str:
    """«Я 8», «Я 4 Н 7», «В»: код и часы через пробел, дробь — запятой."""
    return " ".join(
        entry.code if entry.hours is None else f"{entry.code} {_hours_text(entry.hours)}"
        for entry in entries
    )


def _timesheet(sheet: TimesheetDocument) -> Sheet:
    days = calendar.monthrange(sheet.month.year, sheet.month.month)[1]
    closed = (
        CLOSED.format(date=f"{sheet.closed_on:%d.%m.%Y}", who=sheet.closed_by or "")
        if sheet.closed_on is not None
        else NOT_CLOSED
    )
    title = TITLE.format(month=MONTHS[sheet.month.month - 1], year=sheet.month.year)
    rows: list[Sequence[Cell | None]] = [
        [Cell(sheet.hotel, _BOLD)],
        [Cell(title, _BOLD)],
        [Cell(closed, _PLAIN)],
    ]
    if sheet.trial:
        rows.append([Cell(TRIAL_MARK, _BOLD)])
    rows.append([])
    header = [
        *PERSON_HEADER,
        *(str(day) for day in range(1, days + 1)),
        *TOTALS_HEADER,
        *(ABSENCE_HEADER.format(code=code) for code in sheet.absence_codes),
    ]
    rows.append([Cell(text, _HEAD) for text in header])
    department: str | None = None
    for number, row in enumerate(sheet.employees, start=1):
        if row.department != department:
            department = row.department
            rows.append([Cell(department or NO_DEPARTMENT, _BOLD)])
        rows.append(_person_row(number, row))
    widths = (
        *_PERSON_WIDTHS,
        *(_DAY_WIDTH,) * days,
        *(_TOTAL_WIDTH,) * (len(TOTALS_HEADER) + len(sheet.absence_codes)),
    )
    return Sheet(TIMESHEET_SHEET, rows, widths, landscape=True)


def _person_row(number: int, row: TimesheetEmployeeRow) -> list[Cell | None]:
    totals = (
        Decimal(row.days_worked),
        row.hours,
        row.night_hours,
        row.holiday_hours,
        row.overtime_hours,
        *(Decimal(count) for count in row.absence_days),
    )
    return [
        Cell(str(number), _BOX_CENTER),
        Cell(row.personnel_number, _BOX),
        Cell(row.full_name, _BOX),
        Cell(row.position, _BOX),
        Cell(row.department, _BOX),
        *(Cell(day_text(entries), _BOX_CENTER) for entries in row.days),
        *(Cell(value, _BOX) for value in totals),
    ]


def _for_onec(sheet: TimesheetDocument) -> Sheet:
    rows: list[Sequence[Cell | None]] = [[Cell(text, _BOLD) for text in ONEC_HEADER]]
    for row in sheet.employees:
        for offset, entries in enumerate(row.days):
            day = sheet.month.replace(day=offset + 1)
            for entry in entries:
                rows.append(
                    [
                        Cell(row.personnel_number),
                        Cell(row.full_name),
                        Cell(f"{day:%d.%m.%Y}"),
                        Cell(entry.code),
                        Cell(entry.hours) if entry.hours is not None else None,
                    ]
                )
    return Sheet(ONEC_SHEET, rows, (16, 36, 12, 8, 8))


def _corrections(sheet: TimesheetDocument) -> Sheet:
    rows: list[Sequence[Cell | None]] = [[Cell(text, _BOLD) for text in CORRECTIONS_HEADER]]
    rows.extend(
        [
            Cell(f"{item.work_date:%d.%m.%Y}"),
            Cell(item.personnel_number),
            Cell(item.full_name),
            Cell(item.change, CellStyle(wrap=True)),
            Cell(item.reason, CellStyle(wrap=True)),
            Cell(item.author),
            Cell(f"{item.made_at:%d.%m.%Y %H:%M}"),
        ]
        for item in sheet.corrections
    )
    return Sheet(CORRECTIONS_SHEET, rows, (12, 16, 32, 40, 36, 28, 17))


def _hours_text(hours: Decimal) -> str:
    text = format(hours, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text.replace(".", ",")
