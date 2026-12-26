"""Оплаты из выгрузки 1С (spec 0093 §7; ADR-029 §1–2, «снимок внутрь»).

Образца выгрузки бухгалтерии пока нет (вопрос отелю в #1532), поэтому колонки ищутся по
заголовку, а не по месту — как у списка работников (`employees_table.py`): номер документа, дата,
сумма, контрагент, назначение платежа и необязательные подразделение и статья — по спискам
названий ниже, как их пишет 1С в журнале «Списание с расчётного счёта» и в отчётах, и на
английском. Строка заголовка — первая из `HEADER_SEARCH_ROWS`, где нашлись номер, дата и сумма:
строки названия отчёта над ней пропускаются, повтор заголовка на странице — тоже. Образец придёт —
его названия встают в списки строкой (вторая раскладка адаптера, ADR-029 §2), а не кодом модуля.

- Строка без номера — заголовок группы, итог, подпись: пропускается.
- Номер без даты или суммы, сумма ноль или не число, дата не дата — отказ `value` с номером строки.
- Сумма — «1 234,50», «1234.5», «-300» (возврат поставщика); дата — «25.12.2026», «2026-12-25»,
  с временем или без. Число из XLSX приходит из песочницы текстом («1234.5»), дата — ISO.
- Прочие колонки (БИН, счёт, валюта) не читаются: их названий в списках нет.

Разбор суммы и даты (`parse_amount`, `parse_day`) общий с Fake: файл Fake — тот же CSV, только
с колонками по именам полей.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Final

from hospitality.platform.file_table import TableRow
from hospitality.shared.ports.accounting.budgets import ExpenseRecord, ExpenseSnapshot
from hospitality.shared.ports.accounting.core import AccountingFileError, AccountingFileProblem

HEADER_SEARCH_ROWS: Final = 20
# NUMERIC(14,2) у модуля: сумма по модулю меньше триллиона.
MAX_AMOUNT: Final = Decimal(10) ** 12
CENTS: Final = Decimal("0.01")

# Названия колонок после `_key`. Порядок — приоритет: первое найденное побеждает.
NUMBER_HEADERS: Final = (
    "номер документа",
    "номер платежного поручения",
    "номер платежа",
    "номер п п",
    "номер",
    "document number",
    "payment number",
    "number",
)
DATE_HEADERS: Final = (
    "дата платежа",
    "дата оплаты",
    "дата документа",
    "дата",
    "payment date",
    "date",
)
AMOUNT_HEADERS: Final = (
    "сумма платежа",
    "сумма документа",
    "сумма",
    "списание",
    "расход",
    "amount",
)
COUNTERPARTY_HEADERS: Final = ("контрагент", "получатель", "поставщик", "counterparty", "payee")
PURPOSE_HEADERS: Final = ("назначение платежа", "назначение", "purpose", "payment purpose")
DEPARTMENT_HEADERS: Final = ("подразделение", "подразделение затрат", "служба", "department")
ARTICLE_HEADERS: Final = (
    "статья затрат",
    "статья ддс",
    "статья движения денежных средств",
    "статья расходов",
    "статья",
    "expense item",
    "article",
)

_NOT_WORD = re.compile(r"[^0-9a-zа-я]+")
_SPACES = re.compile(r"[\s\u00a0\u202f']+")
_DOTTED = re.compile(r"(\d{1,2})\.(\d{1,2})\.(\d{4})")


def _key(cell: str) -> str:
    """«Номер п/п» → «номер п п»: регистр, «ё» и знаки не различаются."""
    return " ".join(_NOT_WORD.sub(" ", cell.lower().replace("ё", "е")).split())


def _find(header: Sequence[str], names: Sequence[str]) -> int | None:
    for name in names:
        if name in header:
            return header.index(name)
    return None


def parse_amount(text: str) -> Decimal | None:
    """Сумма ячейки с копейками; не число, ноль или больше `MAX_AMOUNT` — None.

    Пробелы, неразрывные пробелы и апостроф — разделители тысяч. Есть и запятая, и точка —
    десятичная та, что правее; одна запятая — десятичная.
    """
    raw = _SPACES.sub("", text)
    if "," in raw and "." in raw:
        thousands = "," if raw.rfind(",") < raw.rfind(".") else "."
        raw = raw.replace(thousands, "").replace(",", ".")
    else:
        raw = raw.replace(",", ".")
    try:
        value = Decimal(raw)
        if not value.is_finite():
            return None
        # «1e30» — число, но в копейках не помещается в точность Decimal: тоже InvalidOperation.
        value = value.quantize(CENTS, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return None
    if value == 0 or abs(value) >= MAX_AMOUNT:
        return None
    return value


def parse_day(text: str) -> date | None:
    """День из «25.12.2026», «25.12.2026 0:00:00», «2026-12-25» и ISO со временем; иначе None."""
    head = text.strip().split(" ")[0].split("T")[0]
    dotted = _DOTTED.fullmatch(head)
    try:
        if dotted:
            day, month, year = (int(part) for part in dotted.groups())
            return date(year, month, day)
        return datetime.strptime(head, "%Y-%m-%d").date()  # noqa: DTZ007 — день без времени
    except ValueError:
        return None


def expense_record(
    line: int,
    external_id: str,
    paid_on: str,
    amount: str,
    *,
    counterparty: str = "",
    purpose: str = "",
    department: str = "",
    article: str = "",
) -> ExpenseRecord:
    """Строка снимка из текстов ячеек; дата или сумма не подходят — `value` с номером строки."""
    day = parse_day(paid_on)
    money = parse_amount(amount)
    if day is None or money is None:
        raise AccountingFileError(AccountingFileProblem.VALUE, line=line)
    return ExpenseRecord(
        line=line,
        external_id=external_id,
        paid_on=day,
        amount=money,
        counterparty=counterparty,
        purpose=purpose,
        department=department,
        article=article,
    )


class _Layout:
    """Где в строке какая колонка."""

    def __init__(self, row: TableRow) -> None:
        self.header = tuple(_key(cell) for cell in row.cells)
        self.line = row.line
        self.number = _find(self.header, NUMBER_HEADERS)
        self.day = _find(self.header, DATE_HEADERS)
        self.amount = _find(self.header, AMOUNT_HEADERS)
        self.counterparty = _find(self.header, COUNTERPARTY_HEADERS)
        self.purpose = _find(self.header, PURPOSE_HEADERS)
        self.department = _find(self.header, DEPARTMENT_HEADERS)
        self.article = _find(self.header, ARTICLE_HEADERS)

    @property
    def complete(self) -> bool:
        return None not in (self.number, self.day, self.amount)


def expenses_from_table(rows: Sequence[TableRow]) -> ExpenseSnapshot:
    """Оплаты из строк таблицы; не разобрано — `AccountingFileError` с номером строки."""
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
    records: list[ExpenseRecord] = []
    for row in rows:
        if row.line <= layout.line or tuple(map(_key, row.cells)) == layout.header:
            continue
        number = _cell(row, layout.number)
        if not number:
            continue
        records.append(
            expense_record(
                row.line,
                number,
                _cell(row, layout.day),
                _cell(row, layout.amount),
                counterparty=_cell(row, layout.counterparty),
                purpose=_cell(row, layout.purpose),
                department=_cell(row, layout.department),
                article=_cell(row, layout.article),
            )
        )
    return ExpenseSnapshot(rows=tuple(records))


def _cell(row: TableRow, index: int | None) -> str:
    if index is None or index >= len(row.cells):
        return ""
    return " ".join(row.cells[index].split())
