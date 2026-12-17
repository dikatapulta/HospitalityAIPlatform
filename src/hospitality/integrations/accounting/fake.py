"""Fake-адаптер учётной системы (ADR-007): справочник контрагентов в памяти.

Ведёт себя как 1С, в которую выгрузили файл: контрагент заводится по БИН/ИИН
(без него — по названию), повторная выгрузка того же БИН обновляет карточку, а
не плодит вторую. Файл — JSON той же таблицы, что у Excel-адаптера: тестам и
демо его легко прочитать. Черновик АВР (spec 0086) — JSON снимка `ActDocument`
под тем же именем, что у Excel, табель месяца (spec 0096 §7) — JSON снимка
`TimesheetDocument` и строк «для 1С». Список работников «из 1С» (`read_employees`) —
простой CSV UTF-8 с заголовком `EMPLOYEES_HEADER` (ADR-029 §7). Для тестов, CI
и локального запуска.
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Sequence
from datetime import date

from hospitality.integrations.accounting.act_form import act_filename
from hospitality.integrations.accounting.timesheet_xlsx import timesheet_filename
from hospitality.integrations.accounting.xlsx import clean_cell_text
from hospitality.shared.ports.accounting import (
    AccountingFileError,
    AccountingFileProblem,
    ActDocument,
    ActFileFormat,
    CounterpartyRow,
    EmployeeRecord,
    ExportFile,
    TimesheetDocument,
)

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


class FakeAccountingAdapter:
    """`counterparties` — справочник «1С», `exports` — выданные файлы по порядку,
    `acts` — собранные черновики АВР, `timesheets` — выгруженные табели по порядку."""

    backend = "fake"

    def __init__(self) -> None:
        self.counterparties: dict[str, CounterpartyRow] = {}
        self.exports: list[ExportFile] = []
        self.acts: list[ActDocument] = []
        self.timesheets: list[TimesheetDocument] = []

    async def export_counterparties(
        self, rows: Sequence[CounterpartyRow], *, period_from: date, period_to: date
    ) -> ExportFile:
        table = [
            [clean_cell_text(str(value)) for value in row.model_dump(mode="json").values()]
            for row in rows
        ]
        for row in rows:
            self.counterparties[row.bin_iin or row.company_name] = row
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

    async def check(self) -> bool:
        return True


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
