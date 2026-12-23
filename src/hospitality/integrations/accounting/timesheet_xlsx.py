"""Табель месяца книгой Excel: листы «Табель», «Для 1С», «Исправления» (spec 0096 §7, #1478).

Лист «Табель» — форма ручного табеля пилотного отеля (#1597): обязательной формы нет, её задаёт
акт работодателя (ТК РК ст. 79 п. 3). Слева направо — графы формы в её порядке, под числами
месяца — дни недели; правее — чего в форме нет: дни явки, ночные, праздничные, табельный номер.
Графа дней с кодом — по смыслу кода (`AbsenceKind`), сам код — настройка отеля.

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
from hospitality.shared.ports.accounting.core import ExportFile
from hospitality.shared.ports.accounting.timesheet import (
    AbsenceKind,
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
TITLE: Final = "ТАБЕЛЬ учёта рабочего времени"
PERIOD: Final = "Период: {month} {year}"
NOT_CLOSED: Final = "Не закрыт"
CLOSED: Final = "Закрыт {date}, {who}"
TRIAL_MARK: Final = "ПРОБНЫЙ — не для расчёта зарплаты"
NO_DEPARTMENT: Final = "Без подразделения"
PERSON_HEADER: Final = ("№", "ФИО", "Должность", "График работы по штатному расписанию")
WEEKDAYS: Final = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
HOURS_HEADER: Final = ("Итого отработано за месяц, часов", "Отработано сверх нормы, часов")
# Графы дней с кодом — в порядке формы отеля; последние три у части форм есть, у части нет.
ABSENCE_HEADER: Final = {
    AbsenceKind.INTERNSHIP: "Отработано стажировочных дней",
    AbsenceKind.VACATION: "Кол-во дней трудового отпуска",
    AbsenceKind.SICK_LEAVE: "Кол-во дней больничного",
    AbsenceKind.CHILDCARE_LEAVE: "Кол-во дней отпуска по уходу",
    AbsenceKind.BUSINESS_TRIP: "Кол-во дней командировки",
    AbsenceKind.UNPAID_LEAVE: "Кол-во дней отпуска без сохранения",
    AbsenceKind.TRUANCY: "Кол-во дней прогула",
    AbsenceKind.UNEXPLAINED_ABSENCE: "Кол-во дней неявки по невыясненной причине",
}
EXTRA_HEADER: Final = (
    "Отработано дней",
    "Ночных, часов",
    "Выходные и праздники, часов",
    "Табельный номер",
)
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
_PERSON_WIDTHS: Final = (5, 32, 22, 18)
_DAY_WIDTH: Final = 8
_TOTAL_WIDTH: Final = 12
_NUMBER_WIDTH: Final = 14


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
    period = PERIOD.format(month=MONTHS[sheet.month.month - 1], year=sheet.month.year)
    rows: list[Sequence[Cell | None]] = [
        [Cell(sheet.hotel, _BOLD)],
        [Cell(TITLE, _BOLD)],
        [Cell(period, _PLAIN)],
        [Cell(closed, _PLAIN)],
    ]
    if sheet.trial:
        rows.append([Cell(TRIAL_MARK, _BOLD)])
    rows.append([])
    absence = [kind for kind in ABSENCE_HEADER if kind in sheet.absence_codes]
    totals = [*HOURS_HEADER, *(ABSENCE_HEADER[kind] for kind in absence), *EXTRA_HEADER]
    rows.append(
        [
            Cell(text, _HEAD)
            for text in (*PERSON_HEADER, *(str(day) for day in range(1, days + 1)), *totals)
        ]
    )
    weekdays = (WEEKDAYS[sheet.month.replace(day=day).weekday()] for day in range(1, days + 1))
    rows.append(
        [
            *(Cell("", _HEAD) for _ in PERSON_HEADER),
            *(Cell(text, _HEAD) for text in weekdays),
            *(Cell("", _HEAD) for _ in totals),
        ]
    )
    department: str | None = None
    for number, row in enumerate(sheet.employees, start=1):
        if row.department != department:
            department = row.department
            rows.append([Cell(department or NO_DEPARTMENT, _BOLD)])
        rows.append(_person_row(number, row, absence))
    widths = (
        *_PERSON_WIDTHS,
        *(_DAY_WIDTH,) * days,
        *(_TOTAL_WIDTH,) * (len(totals) - 1),
        _NUMBER_WIDTH,
    )
    return Sheet(TIMESHEET_SHEET, rows, widths, landscape=True)


def _person_row(
    number: int, row: TimesheetEmployeeRow, absence: Sequence[AbsenceKind]
) -> list[Cell | None]:
    totals = (
        row.hours,
        row.overtime_hours,
        *(Decimal(row.absence_days[kind]) for kind in absence),
        Decimal(row.days_worked),
        row.night_hours,
        row.holiday_hours,
    )
    return [
        Cell(str(number), _BOX_CENTER),
        Cell(row.full_name, _BOX),
        Cell(row.position, _BOX),
        Cell(row.schedule, _BOX),
        *(Cell(day_text(entries), _BOX_CENTER) for entries in row.days),
        *(Cell(value, _BOX) for value in totals),
        Cell(row.personnel_number, _BOX),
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
