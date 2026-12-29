"""Список работников из выгрузки 1С (spec 0096 §6–7; ADR-029 §1–2, «снимок внутрь»).

Образца выгрузки бухгалтерии пока нет (#1477), поэтому колонки ищутся по заголовку, а не по
месту — как у выгрузки программы терминалов (`integrations/time_clock/punch_table.py`):
табельный номер, ФИО (или фамилия, имя, отчество порознь), должность, подразделение — по
спискам названий ниже, как их пишет 1С в «Вывести список» и в отчётах по сотрудникам, и на
английском. Строка заголовка — первая из `HEADER_SEARCH_ROWS`, где нашлись табельный номер
и ФИО: строки названия отчёта над ней пропускаются, повтор заголовка на странице — тоже.
Образец бухгалтерии придёт — его названия встают в списки строкой (вторая раскладка
адаптера, ADR-029 §2), а не кодом модуля.

- Строка без табельного номера — заголовок группы, итог, подпись: пропускается.
- Табельный номер без ФИО — отказ `value` с номером строки.
- Табельный номер — текст ячейки как есть: «0000-00012» и «00012» целы; ячейка-число
  с форматом ведущих нулей читается числом («12») — в 1С номер текстовый, такого не бывает.
- Прочие колонки (даты, ИИН, оклад) не читаются: их названий в списках нет, и значение
  такой колонки не попадает ни в работника, ни в ошибку.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Final

from hospitality.platform.file_table import TableRow
from hospitality.shared.ports.accounting.core import AccountingFileError, AccountingFileProblem
from hospitality.shared.ports.accounting.timesheet import EmployeeRecord

HEADER_SEARCH_ROWS: Final = 20

# Названия колонок после `_key`. Порядок — приоритет: первое найденное побеждает.
NUMBER_HEADERS: Final = (
    "табельный номер",
    "таб номер",
    "номер табельный",
    "табельный",
    "таб",
    "personnel number",
    "employee number",
)
FULL_NAME_HEADERS: Final = (
    "фио",
    "ф и о",
    "фамилия имя отчество",
    "сотрудник",
    "работник",
    "физическое лицо",
    "наименование",
    "full name",
    "employee name",
    "employee",
    "name",
)
SURNAME_HEADERS: Final = ("фамилия", "last name", "surname")
GIVEN_NAME_HEADERS: Final = ("имя", "first name")
PATRONYMIC_HEADERS: Final = ("отчество", "middle name", "patronymic")
POSITION_HEADERS: Final = ("должность", "занимаемая должность", "position", "job title")
DEPARTMENT_HEADERS: Final = ("подразделение", "отдел", "служба", "department")

_NOT_WORD = re.compile(r"[^0-9a-zа-я]+")


def _key(cell: str) -> str:
    """«Таб. №» → «таб», «Ф.И.О.» → «ф и о»: регистр, «ё» и знаки не различаются."""
    return " ".join(_NOT_WORD.sub(" ", cell.lower().replace("ё", "е")).split())


def _find(header: Sequence[str], names: Sequence[str]) -> int | None:
    for name in names:
        if name in header:
            return header.index(name)
    return None


class _Layout:
    """Где в строке какая колонка; ФИО — одной колонкой или фамилия, имя, отчество порознь."""

    def __init__(self, row: TableRow) -> None:
        self.header = tuple(_key(cell) for cell in row.cells)
        self.line = row.line
        self.number = _find(self.header, NUMBER_HEADERS)
        self.full_name = _find(self.header, FULL_NAME_HEADERS)
        self.name_parts = tuple(
            index
            for index in (
                _find(self.header, SURNAME_HEADERS),
                _find(self.header, GIVEN_NAME_HEADERS),
                _find(self.header, PATRONYMIC_HEADERS),
            )
            if index is not None
        )
        self.position = _find(self.header, POSITION_HEADERS)
        self.department = _find(self.header, DEPARTMENT_HEADERS)

    @property
    def complete(self) -> bool:
        return self.number is not None and (self.full_name is not None or len(self.name_parts) > 1)


def employees_from_table(rows: Sequence[TableRow]) -> tuple[EmployeeRecord, ...]:
    """Работники из строк таблицы; не разобрано — `AccountingFileError` с номером строки."""
    layout = next(
        (
            candidate
            for candidate in (_Layout(row) for row in rows[:HEADER_SEARCH_ROWS])
            if candidate.complete
        ),
        None,
    )
    if layout is None:
        raise AccountingFileError(AccountingFileProblem.COLUMNS)
    records: list[EmployeeRecord] = []
    for row in rows:
        if row.line <= layout.line or tuple(map(_key, row.cells)) == layout.header:
            continue
        number = _cell(row, layout.number)
        if not number:
            continue
        full_name = _full_name(row, layout)
        if not full_name:
            raise AccountingFileError(AccountingFileProblem.VALUE, line=row.line)
        records.append(
            EmployeeRecord(
                line=row.line,
                personnel_number=number,
                full_name=full_name,
                position=_cell(row, layout.position),
                department=_cell(row, layout.department),
            )
        )
    return tuple(records)


def _cell(row: TableRow, index: int | None) -> str:
    if index is None or index >= len(row.cells):
        return ""
    return " ".join(row.cells[index].split())


def _full_name(row: TableRow, layout: _Layout) -> str:
    if layout.full_name is not None:
        return _cell(row, layout.full_name)
    return " ".join(part for part in (_cell(row, index) for index in layout.name_parts) if part)
