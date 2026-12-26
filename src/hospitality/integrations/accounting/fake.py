"""Fake-адаптер учётной системы (ADR-007, ADR-029 п. 7): одна «1С» в памяти на все направления.

Ведёт себя как 1С, в которую выгрузили файл: контрагент заводится по БИН/ИИН
(без него — по названию), повторная выгрузка того же БИН обновляет карточку, а
не плодит вторую, — общая для документов и продаж: плательщик, выгруженный продажами,
и гость с реквизитами из «Документов для АВР» — одна карточка. Файл — JSON той же
таблицы, что у Excel-адаптера: тестам и демо его легко прочитать. Черновик АВР
(spec 0086) — JSON снимка `ActDocument` под тем же именем, что у Excel, табель месяца
(spec 0096 §7) — JSON снимка `TimesheetDocument` и строк «для 1С», «Данные счёта» и
«Строки для акта» (spec 0100 §5) — JSON снимка. Список работников «из 1С»
(`read_employees`) — простой CSV UTF-8 с заголовком `EMPLOYEES_HEADER` (ADR-029 §7), оплаты
«из 1С» (`read_expenses`, spec 0093 §7) — CSV с колонками по именам полей `EXPENSES_HEADER`,
подразделение и статья необязательны. Этап обмена — файл у каждого направления, как у
Excel-адаптера. Для тестов, CI и локального запуска.
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Sequence
from datetime import date
from typing import Any

from hospitality.integrations.accounting.act_form import act_filename
from hospitality.integrations.accounting.expenses_table import expense_record
from hospitality.integrations.accounting.sales_xlsx import invoice_filename, sale_lines_filename
from hospitality.integrations.accounting.timesheet_xlsx import timesheet_filename
from hospitality.shared.ports.accounting.budgets import ExpenseSnapshot
from hospitality.shared.ports.accounting.core import (
    AccountingDirection,
    AccountingFileError,
    AccountingFileProblem,
    CounterpartyRequisites,
    CounterpartyRow,
    ExchangeMode,
    ExportFile,
)
from hospitality.shared.ports.accounting.documents import ActDocument, ActFileFormat
from hospitality.shared.ports.accounting.sales import InvoiceRequest, SaleLines
from hospitality.shared.ports.accounting.timesheet import EmployeeRecord, TimesheetDocument
from hospitality.shared.xlsx import clean_cell_text

FIELDS = (
    "company_name",
    "bin_iin",
    "address",
    "iik",
    "bik",
    "bank_name",
    "room_number",
    "check_in",
    "check_out",
)
EMPLOYEES_HEADER = ("personnel_number", "full_name", "position", "department")
EXPENSES_HEADER = (
    "external_id", "paid_on", "amount", "counterparty", "purpose", "department", "article",
)  # fmt: skip
# Без них файл оплат не разобрать; подразделение и статья — необязательны (spec 0093 §7).
_EXPENSES_REQUIRED = frozenset(EXPENSES_HEADER[:5])


class FakeAccountingAdapter:
    """`counterparties` — справочник «1С», `exports` — выданные файлы контрагентов по порядку,
    `acts` — собранные черновики АВР, `timesheets` — выгруженные табели, `invoices` —
    «Данные счёта», `sale_lines` — «Строки для акта», все — по порядку."""

    backend = "fake"

    def __init__(self) -> None:
        self.counterparties: dict[str, CounterpartyRequisites] = {}
        self.exports: list[ExportFile] = []
        self.acts: list[ActDocument] = []
        self.timesheets: list[TimesheetDocument] = []
        self.invoices: list[InvoiceRequest] = []
        self.sale_lines: list[SaleLines] = []

    async def export_counterparties(
        self, rows: Sequence[CounterpartyRow], *, period_from: date, period_to: date
    ) -> ExportFile:
        table = [[clean_cell_text(value) for value in _counterparty_cells(row)] for row in rows]
        for row in rows:
            key = row.bin_iin or row.company_name
            self.counterparties[key] = CounterpartyRequisites.model_validate(
                row.model_dump(exclude={"stay"})
            )
        exported = ExportFile(
            filename=f"counterparties-{period_from.isoformat()}-{period_to.isoformat()}.json",
            content_type="application/json",
            content=json.dumps({"header": FIELDS, "rows": table}, ensure_ascii=False).encode(),
        )
        self.exports.append(exported)
        return exported

    async def render_act(self, act: ActDocument, *, file_format: ActFileFormat) -> ExportFile:
        """JSON снимка; формат пишется в файл — тест видит, какой просили."""
        self.acts.append(act)
        payload = {"format": file_format.value, **act.model_dump(mode="json")}
        return ExportFile(
            filename=act_filename(act, "json"),
            content_type="application/json",
            content=json.dumps(payload, ensure_ascii=False, sort_keys=True).encode(),
        )

    async def export_timesheet(self, sheet: TimesheetDocument) -> ExportFile:
        """JSON снимка и строки «для 1С»: [табельный номер, дата, код, часы] на пару
        «день — вид времени», как у листа Excel."""
        self.timesheets.append(sheet)
        onec = [
            [
                row.personnel_number,
                sheet.month.replace(day=offset + 1).isoformat(),
                entry.code,
                None if entry.hours is None else str(entry.hours),
            ]
            for row in sheet.employees
            for offset, entries in enumerate(row.days)
            for entry in entries
        ]
        payload = {**sheet.model_dump(mode="json"), "for_1c": onec}
        return ExportFile(
            filename=timesheet_filename(sheet, "json"),
            content_type="application/json",
            content=json.dumps(payload, ensure_ascii=False, sort_keys=True).encode(),
        )

    async def read_employees(self, data: bytes) -> tuple[EmployeeRecord, ...]:
        return parse_employees_csv(data)

    async def read_expenses(self, data: bytes) -> ExpenseSnapshot:
        return parse_expenses_csv(data)

    async def export_invoice_request(self, invoice: InvoiceRequest) -> ExportFile:
        """JSON снимка под тем же именем, что у Excel."""
        self.invoices.append(invoice)
        return _snapshot_file(invoice_filename(invoice, "json"), invoice.model_dump(mode="json"))

    async def export_sale_lines(self, sale: SaleLines) -> ExportFile:
        """JSON снимка под тем же именем, что у Excel."""
        self.sale_lines.append(sale)
        return _snapshot_file(sale_lines_filename(sale, "json"), sale.model_dump(mode="json"))

    def capabilities(self, direction: AccountingDirection) -> frozenset[ExchangeMode]:
        return frozenset({ExchangeMode.FILE})

    async def check(self) -> bool:
        return True


def _counterparty_cells(row: CounterpartyRow) -> tuple[str, ...]:
    """Колонки `FIELDS`; у строки без проживания номер и даты пусты."""
    stay = row.stay
    return (
        row.company_name,
        row.bin_iin,
        row.address,
        row.iik,
        row.bik,
        row.bank_name,
        stay.room_number if stay else "",
        stay.check_in.isoformat() if stay else "",
        stay.check_out.isoformat() if stay else "",
    )


def _snapshot_file(filename: str, payload: dict[str, Any]) -> ExportFile:
    return ExportFile(
        filename=filename,
        content_type="application/json",
        content=json.dumps(payload, ensure_ascii=False, sort_keys=True).encode(),
    )


def parse_employees_csv(data: bytes) -> tuple[EmployeeRecord, ...]:
    """CSV Fake: строго `EMPLOYEES_HEADER`; ошибка — номер строки без её содержимого."""
    try:
        rows = list(csv.reader(io.StringIO(data.decode("utf-8-sig"))))
    except (UnicodeDecodeError, csv.Error):
        raise AccountingFileError(AccountingFileProblem.FORMAT) from None
    if not rows or tuple(cell.strip() for cell in rows[0]) != EMPLOYEES_HEADER:
        raise AccountingFileError(AccountingFileProblem.COLUMNS, line=1)
    records: list[EmployeeRecord] = []
    for line, row in enumerate(rows[1:], start=2):
        cells = [cell.strip() for cell in row] + [""] * len(EMPLOYEES_HEADER)
        number, full_name, position, department = cells[: len(EMPLOYEES_HEADER)]
        if not number:
            continue
        if not full_name:
            raise AccountingFileError(AccountingFileProblem.VALUE, line=line)
        records.append(
            EmployeeRecord(
                line=line,
                personnel_number=number,
                full_name=full_name,
                position=position,
                department=department,
            )
        )
    return tuple(records)


def parse_expenses_csv(data: bytes) -> ExpenseSnapshot:
    """CSV Fake: колонки — имена `EXPENSES_HEADER` в любом порядке, первые пять обязательны;
    ошибка — номер строки без её содержимого."""
    try:
        rows = list(csv.reader(io.StringIO(data.decode("utf-8-sig"))))
    except (UnicodeDecodeError, csv.Error):
        raise AccountingFileError(AccountingFileProblem.FORMAT) from None
    header = tuple(cell.strip() for cell in rows[0]) if rows else ()
    if not set(header) >= _EXPENSES_REQUIRED:
        raise AccountingFileError(AccountingFileProblem.COLUMNS, line=1)
    where = {name: header.index(name) for name in EXPENSES_HEADER if name in header}
    records = []
    for line, row in enumerate(rows[1:], start=2):
        cells = {
            name: row[index].strip() if index < len(row) else "" for name, index in where.items()
        }
        if not cells["external_id"]:
            continue
        records.append(
            expense_record(
                line,
                cells["external_id"],
                cells["paid_on"],
                cells["amount"],
                counterparty=cells["counterparty"],
                purpose=cells["purpose"],
                department=cells.get("department", ""),
                article=cells.get("article", ""),
            )
        )
    return ExpenseSnapshot(rows=tuple(records))
