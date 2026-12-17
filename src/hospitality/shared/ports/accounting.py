"""Порт бухгалтерии (FOUNDATION §8 — `AccountingPort`, P-3; spec 0052, issue #517).

Канон порта — `shared/ports/file_storage.py`: `typing.Protocol` с async-методами,
адаптеры — `integrations/accounting/` (Fake обязателен, ADR-007), общий набор
контрактных тестов (`tests/test_accounting_port.py`, R-7), адаптер выбирает
только composition root (`app.py`) и кладёт сюда `set_accounting`.

Порт умеет три дела (§8 правило 5 — упрощённый адаптер вместо настоящей
интеграции с 1С): отдать контрагентов файлом, который бухгалтер отеля загрузит в
свою учётную систему (spec 0052), собрать файл черновика АВР по форме Р-1 из
снимка, который подтвердил бухгалтер (spec 0086), и отдать табель месяца файлом
(spec 0096 §7). Формат файла, раскладка и имя — дело адаптера: ядро передаёт
значения и не знает, что за ними.
"""

from __future__ import annotations

import calendar
import enum
from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Protocol

from pydantic import BaseModel, ConfigDict, model_validator


class CounterpartyRow(BaseModel):
    """Контрагент для учётной системы и проживание, к которому он относится.

    Реквизиты — проверенные человеком значения (spec 0049 Р-5), пусто — поле не
    заполнено. Номер и даты — подсказка бухгалтеру, к какому проживанию АВР.
    """

    model_config = ConfigDict(frozen=True)

    company_name: str
    bin_iin: str
    address: str
    iik: str
    bik: str
    bank_name: str
    room_number: str
    check_in: date
    check_out: date


class ExportFile(BaseModel):
    """Файл выгрузки: имя для «Сохранить как», тип и байты."""

    model_config = ConfigDict(frozen=True)

    filename: str
    content_type: str
    content: bytes


class ActParty(BaseModel):
    """Сторона акта формы Р-1: «полное наименование, адрес, данные о средствах связи», ИИН/БИН."""

    model_config = ConfigDict(frozen=True)

    name: str
    bin_iin: str
    address: str
    contact: str = ""


class ActLine(BaseModel):
    """Строка таблицы акта: графы 2, 3, 5–8 формы (графа 4 у услуг отеля пуста)."""

    model_config = ConfigDict(frozen=True)

    service: str
    service_date: str
    unit: str
    quantity: Decimal
    price: Decimal
    cost: Decimal


class ActDocument(BaseModel):
    """Снимок черновика АВР (spec 0086 Р-2): всё, что ляжет в файл, уже посчитано.

    `quantity_total` — количество в «Итого», когда у всех строк одна единица,
    иначе None (Р-3). Адаптер ничего не считает и не округляет.
    """

    model_config = ConfigDict(frozen=True)

    number: str
    composed_on: date
    contract: str
    customer: ActParty
    executor: ActParty
    lines: tuple[ActLine, ...]
    quantity_total: Decimal | None
    total: Decimal


class ActFileFormat(enum.StrEnum):
    """Формат файла черновика АВР (spec 0086 Р-7).

    Порядок — порядок ссылок под строкой акта в кабинете: «PDF», «Excel» (§4).
    """

    PDF = "pdf"
    XLSX = "xlsx"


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
    days: tuple[tuple[TimesheetDayEntry, ...], ...]
    days_worked: int
    hours: Decimal
    night_hours: Decimal
    holiday_hours: Decimal
    overtime_hours: Decimal
    # Дней с кодом отсутствия — по порядку `TimesheetDocument.absence_codes`.
    absence_days: tuple[int, ...]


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
    absence_codes: tuple[str, ...]
    employees: tuple[TimesheetEmployeeRow, ...]
    corrections: tuple[TimesheetCorrectionRow, ...] = ()

    @model_validator(mode="after")
    def _rows_fit_month(self) -> TimesheetDocument:
        if self.month.day != 1:
            raise ValueError("month is the first day of the month")
        days = calendar.monthrange(self.month.year, self.month.month)[1]
        for row in self.employees:
            if len(row.days) != days or len(row.absence_days) != len(self.absence_codes):
                raise ValueError("timesheet row does not fit the month or the absence codes")
        return self


class AccountingNotConfiguredError(RuntimeError):
    """Composition root не положил адаптер — программная ошибка сборки процесса."""


class AccountingPort(Protocol):
    """Учётная система отеля (1С и подобные).

    Контракт (общие тесты — `tests/test_accounting_port.py` и
    `tests/test_accounting_port_acts.py`):
    - `export_counterparties` отдаёт файл: строка заголовка и по строке на
      контрагента в переданном порядке, ничего сверх; пустой список — только
      заголовок;
    - значения — текст как есть: не формула, ведущие нули БИН/ИИН целы;
      управляющие символы, которых не допускает формат, выброшены;
    - имя файла содержит период и кончается расширением формата;
    - `render_act` отдаёт файл акта: номер, дата, обе стороны, строки по порядку
      и суммы — ровно из снимка; имя — «АВР № <номер> от <дата>» и расширение
      формата; тот же снимок — те же байты;
    - `export_timesheet` отдаёт файл табеля месяца (spec 0096 §7): работники по порядку,
      виды времени дня и итоги — ровно из снимка, строка «для 1С» на пару «день — вид
      времени», исправления; табельный номер — текст с ведущими нулями; имя — «Табель
      <месяц> <год>» и расширение формата; тот же снимок — те же байты;
    - `check` — health адаптера (§8 правило 1): `True`, если готов выгружать.
    """

    backend: str

    async def export_counterparties(
        self, rows: Sequence[CounterpartyRow], *, period_from: date, period_to: date
    ) -> ExportFile: ...

    async def render_act(self, act: ActDocument, *, file_format: ActFileFormat) -> ExportFile: ...

    async def export_timesheet(self, sheet: TimesheetDocument) -> ExportFile: ...

    async def check(self) -> bool: ...


_accounting: AccountingPort | None = None


def set_accounting(accounting: AccountingPort) -> None:
    """Положить адаптер процесса. Зовёт только composition root (и тесты)."""
    global _accounting
    _accounting = accounting


def get_accounting() -> AccountingPort:
    """Адаптер процесса; не положен — `AccountingNotConfiguredError`."""
    if _accounting is None:
        raise AccountingNotConfiguredError(
            "accounting is not configured: composition root must call set_accounting()"
        )
    return _accounting


def accounting_or_none() -> AccountingPort | None:
    """То же без исключения — тестам, которые возвращают прежний адаптер."""
    return _accounting
