"""Направление «табель» порта учётной системы — модуль `timesheet` (ADR-029 п. 1).

Наружу файлом — табель месяца из снимка (spec 0096 §7), внутрь — снимок списка работников
из выгрузки учётной системы (`read_employees`, spec 0096 §6–7); раскладку входного файла
знает только адаптер. Черновик табеля в 1С (`push_timesheet_draft`) — этап 3. Модуль берёт
адаптер `get_timesheet_accounting()` и чужих направлений не импортирует.
"""

from __future__ import annotations

import calendar
import enum
from datetime import date, datetime
from decimal import Decimal
from typing import Final, Protocol

from pydantic import BaseModel, ConfigDict, model_validator

from hospitality.shared.ports.accounting.core import (
    AccountingCore,
    AccountingDirection,
    AdapterSlot,
    ExportFile,
)


class AbsenceKind(enum.StrEnum):
    """Смысл кода дня без часов — по нему адаптер ставит графу итогов (spec 0096 §7).

    Значение — имя поля `TimesheetCodes` отеля, сам код — его настройка. Стажировка — отметка
    дня, а не отсутствие, но считается так же: днями с кодом.
    """

    VACATION = "vacation"
    SICK_LEAVE = "sick_leave"
    BUSINESS_TRIP = "business_trip"
    UNPAID_LEAVE = "unpaid_leave"
    UNEXPLAINED_ABSENCE = "unexplained_absence"
    TRUANCY = "truancy"
    CHILDCARE_LEAVE = "childcare_leave"
    INTERNSHIP = "internship"


class TimesheetDayEntry(BaseModel):
    """Вид времени дня табеля: код по классификатору 1С отеля и часы; у кода без часов —
    выходного, отпуска, больничного — `hours` None."""

    model_config = ConfigDict(frozen=True)

    code: str
    hours: Decimal | None = None


class TimesheetEmployeeRow(BaseModel):
    """Строка табеля: работник, дни месяца по порядку (пусто — нечего писать) и итоги."""

    model_config = ConfigDict(frozen=True)

    personnel_number: str
    full_name: str
    position: str
    department: str
    # Названия графиков, действующих в месяце, по дате назначения; пусто — графика нет.
    schedule: str = ""
    days: tuple[tuple[TimesheetDayEntry, ...], ...]
    days_worked: int
    hours: Decimal
    night_hours: Decimal
    holiday_hours: Decimal
    overtime_hours: Decimal
    # Дней с кодом — по каждому смыслу из `TimesheetDocument.absence_codes`.
    absence_days: dict[AbsenceKind, int]


class TimesheetCorrectionRow(BaseModel):
    """Исправление дня для листа «Исправления»; комментария в файле нет (spec 0096 §7)."""

    model_config = ConfigDict(frozen=True)

    work_date: date
    personnel_number: str
    full_name: str
    change: str
    reason: str
    author: str
    # Местное время отеля.
    made_at: datetime


class TimesheetDocument(BaseModel):
    """Снимок табеля месяца (spec 0096 §7): всё, что ляжет в файл, уже посчитано.

    `month` — первое число месяца, у каждой строки дней ровно столько, сколько в месяце.
    Строки — в порядке листа: по подразделениям, внутри — по ФИО. `closed_on` None —
    месяц не закрыт. Адаптер ничего не считает и не округляет.
    """

    model_config = ConfigDict(frozen=True)

    hotel: str
    month: date
    closed_on: date | None = None
    closed_by: str | None = None
    trial: bool
    # Смысл → код дня отеля; у каждой строки итоги ровно по этим смыслам.
    absence_codes: dict[AbsenceKind, str]
    employees: tuple[TimesheetEmployeeRow, ...]
    corrections: tuple[TimesheetCorrectionRow, ...] = ()

    @model_validator(mode="after")
    def _rows_fit_month(self) -> TimesheetDocument:
        if self.month.day != 1:
            raise ValueError("month is the first day of the month")
        days = calendar.monthrange(self.month.year, self.month.month)[1]
        for row in self.employees:
            if len(row.days) != days or row.absence_days.keys() != self.absence_codes.keys():
                raise ValueError("timesheet row does not fit the month or the absence codes")
        return self


class EmployeeRecord(BaseModel):
    """Работник из выгрузки списка учётной системы (spec 0096 §7): строка снимка.

    `line` — строка файла (с 1): по ней модуль называет строку в отказе, не повторяя её
    содержимого. Пустая должность или подразделение — в файле нет колонки или ячейка пуста.
    Значения — текст ячейки без пробелов по краям; проверку длины и формы делает модуль.
    """

    model_config = ConfigDict(frozen=True)

    line: int
    personnel_number: str
    full_name: str
    position: str = ""
    department: str = ""


class TimesheetAccounting(AccountingCore, Protocol):
    """Учётная система для модуля `timesheet`.

    - `export_timesheet` отдаёт файл табеля месяца (общие тесты —
      `tests/test_accounting_port_timesheet.py`): работники по порядку, виды времени дня
      и итоги — ровно из снимка, строка «для 1С» на пару «день — вид времени», исправления;
      табельный номер — текст с ведущими нулями; имя — «Табель <месяц> <год>» и расширение
      формата; тот же снимок — те же байты;
    - `read_employees` — разбор выгрузки списка работников (общие тесты —
      `tests/test_accounting_port_employees.py`): строки в порядке файла, табельный номер —
      текст с ведущими нулями; строка без табельного номера (заголовок группы, итог)
      пропускается; табельный номер без ФИО — `VALUE`; файл не хранится и ничего
      не записывает; не разобран — `AccountingFileError`.
    """

    async def export_timesheet(self, sheet: TimesheetDocument) -> ExportFile: ...

    async def read_employees(self, data: bytes) -> tuple[EmployeeRecord, ...]: ...


SLOT: Final[AdapterSlot[TimesheetAccounting]] = AdapterSlot(AccountingDirection.TIMESHEET)


def get_timesheet_accounting() -> TimesheetAccounting:
    """Адаптер процесса для направления; не положен — `AccountingNotConfiguredError`."""
    return SLOT.get()
