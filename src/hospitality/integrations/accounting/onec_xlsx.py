"""Адаптер «Excel для 1С»: контрагенты файлом для загрузки в 1С (spec 0052, issue #517).

Упрощённый адаптер `AccountingPort` (FOUNDATION §8 правило 5): с 1С он не
соединяется. Бухгалтер скачивает файл со страницы «Документы для АВР» и
загружает его в 1С обработкой загрузки из табличного документа: колонки
сопоставляются один раз, настройку 1С запоминает. Порядок колонок — как в
карточке контрагента 1С и на странице (spec 0049 §6); номер и даты — в конце,
чтобы бухгалтер видел, к какому проживанию акт, и не сопоставлял их.

Строка без проживания (плательщик раздела «Продажи», spec 0100 §5) — с пустыми номером
и датами.

Тот же адаптер собирает черновик АВР по форме Р-1 (spec 0086 Р-7): Excel —
`act_xlsx.py`, PDF — `act_pdf.py`; табель месяца (spec 0096 §7) — `timesheet_xlsx.py`;
«Данные счёта» и «Строки для акта» продаж (spec 0100 §5) — `sales_xlsx.py`. Этап обмена
у всех направлений — файл (ADR-029 п. 2): `capabilities` других не называет.
Обратно он читает список работников, выгруженный из 1С (spec 0096 §6–7): файл CSV или XLSX
разбирает песочница (`platform/file_sandbox.read_table_isolated`, FOUNDATION §11) — разбор
XLSX не идёт в процессе кабинета; строки в работников раскладывает `employees_table.py`, тем же
путём читаются оплаты поставщикам для «Бюджетов» (spec 0093 §7) — `expenses_table.py`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from datetime import date
from typing import Final

from hospitality.integrations.accounting.act_pdf import render_act_pdf
from hospitality.integrations.accounting.act_xlsx import render_act_xlsx
from hospitality.integrations.accounting.employees_table import employees_from_table
from hospitality.integrations.accounting.expenses_table import expenses_from_table
from hospitality.integrations.accounting.sales_xlsx import (
    render_invoice_request_xlsx,
    render_sale_lines_xlsx,
)
from hospitality.integrations.accounting.timesheet_xlsx import render_timesheet_xlsx
from hospitality.platform.file_sandbox import read_table_isolated
from hospitality.platform.file_table import TableError, TableProblem, TableRow
from hospitality.shared.ports.accounting.budgets import ExpenseSnapshot
from hospitality.shared.ports.accounting.core import (
    AccountingDirection,
    AccountingFileError,
    AccountingFileProblem,
    CounterpartyRow,
    CounterpartyStay,
    ExchangeMode,
    ExportFile,
)
from hospitality.shared.ports.accounting.documents import ActDocument, ActFileFormat
from hospitality.shared.ports.accounting.sales import InvoiceRequest, SaleLines
from hospitality.shared.ports.accounting.timesheet import EmployeeRecord, TimesheetDocument
from hospitality.shared.xlsx import XLSX_CONTENT_TYPE, build_xlsx

TableReader = Callable[[bytes], Awaitable[tuple[TableRow, ...]]]

SHEET_NAME: Final = "Контрагенты"
HEADER: Final = ("Контрагент", "БИН/ИИН", "Адрес", "ИИК", "БИК", "Банк", "Номер", "Заезд", "Выезд")
# Ширина в знаках: название и адрес длинные, коды — по своей длине.
_WIDTHS: Final = (40, 14, 50, 24, 12, 30, 8, 11, 11)
_FILE_ONLY: Final = frozenset({ExchangeMode.FILE})
_PROBLEMS: Final = {
    TableProblem.FORMAT: AccountingFileProblem.FORMAT,
    TableProblem.SIZE: AccountingFileProblem.SIZE,
}


class OneCXlsxAccountingAdapter:
    """Файл .xlsx: строка — контрагент, все ячейки — текст."""

    backend = "onec_xlsx"

    def __init__(self, *, read_table: TableReader = read_table_isolated) -> None:
        self._read_table = read_table

    async def export_counterparties(
        self, rows: Sequence[CounterpartyRow], *, period_from: date, period_to: date
    ) -> ExportFile:
        table = [
            HEADER,
            *(
                (
                    row.company_name,
                    row.bin_iin,
                    row.address,
                    row.iik,
                    row.bik,
                    row.bank_name,
                    *_stay_cells(row.stay),
                )
                for row in rows
            ),
        ]
        return ExportFile(
            filename=f"Контрагенты для 1С {period_from:%d.%m.%Y}–{period_to:%d.%m.%Y}.xlsx",
            content_type=XLSX_CONTENT_TYPE,
            content=build_xlsx(SHEET_NAME, table, widths=_WIDTHS),
        )

    async def render_act(self, act: ActDocument, *, file_format: ActFileFormat) -> ExportFile:
        """Файл черновика АВР из снимка: PDF или Excel формы Р-1 (spec 0086 Р-7).

        PDF собирается десятки миллисекунд (разбор шрифта, раскладка) — в потоке, чтобы
        не держать цикл событий, как хэш пароля в `platform/staff_credentials.py`.
        """
        match file_format:
            case ActFileFormat.PDF:
                return await asyncio.to_thread(render_act_pdf, act)
            case ActFileFormat.XLSX:
                return render_act_xlsx(act)

    async def export_timesheet(self, sheet: TimesheetDocument) -> ExportFile:
        """Табель месяца книгой: «Табель», «Для 1С», «Исправления» (spec 0096 §7)."""
        return render_timesheet_xlsx(sheet)

    async def read_employees(self, data: bytes) -> tuple[EmployeeRecord, ...]:
        """Список работников из выгрузки 1С — CSV или XLSX, первый лист (spec 0096 §7)."""
        return employees_from_table(await self._table(data))

    async def read_expenses(self, data: bytes) -> ExpenseSnapshot:
        """Оплаты поставщикам из выгрузки 1С — CSV или XLSX, первый лист (spec 0093 §7)."""
        return expenses_from_table(await self._table(data))

    async def _table(self, data: bytes) -> tuple[TableRow, ...]:
        """Строки первого листа из песочницы; не разобрано — `AccountingFileError`."""
        try:
            return await self._read_table(data)
        except TableError as error:
            raise AccountingFileError(_PROBLEMS[error.problem], line=error.line) from None

    async def export_invoice_request(self, invoice: InvoiceRequest) -> ExportFile:
        """«Данные счёта» по принятой версии предложения — лист для переноса (spec 0100 §5)."""
        return render_invoice_request_xlsx(invoice)

    async def export_sale_lines(self, sale: SaleLines) -> ExportFile:
        """«Строки для акта» после выезда — лист для переноса (spec 0100 §5)."""
        return render_sale_lines_xlsx(sale)

    def capabilities(self, direction: AccountingDirection) -> frozenset[ExchangeMode]:
        """С 1С адаптер не соединяется: у каждого направления — только файл."""
        return _FILE_ONLY

    async def check(self) -> bool:
        """Внешней системы нет — готов всегда."""
        return True


def _stay_cells(stay: CounterpartyStay | None) -> tuple[str, str, str]:
    """Номер, заезд и выезд; строки без проживания — пустые ячейки (spec 0052 Р-3)."""
    if stay is None:
        return ("", "", "")
    return (stay.room_number, f"{stay.check_in:%d.%m.%Y}", f"{stay.check_out:%d.%m.%Y}")
