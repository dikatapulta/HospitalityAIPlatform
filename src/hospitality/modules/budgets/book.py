"""Книга Excel «Бюджеты за год» (spec 0093 §8): «Сводка», «Закупки», «Журнал лимитов» и
«К оплате» на день выгрузки. Лист «Оплаты» — с оплатами из учёта (PR 5 серии).

Книга для чтения, а не файл загрузки в 1С: в записке о закупке нет поставщика, НДС и позиций
(§7), поэтому её отдаёт сам модуль, а не порт бухгалтерии (ADR-029 п. 1). Суммы — числами (их
складывают), всё прочее — текстом: «=…» в словах работника остаётся строкой.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, tzinfo
from decimal import Decimal
from typing import Final

from hospitality.modules.budgets.labels import (
    STATE_LABELS,
    allocation_labels,
    article_label,
    period_label,
)
from hospitality.modules.budgets.schemas import (
    AllocationRead,
    BudgetNumbers,
    PurchaseRead,
    ToPayRow,
)
from hospitality.platform.budget_config import BudgetPeriod
from hospitality.shared.xlsx import Cell, CellStyle, Sheet, build_book

SUMMARY_SHEET: Final = "Сводка"
PURCHASES_SHEET: Final = "Закупки"
LIMITS_SHEET: Final = "Журнал лимитов"
TO_PAY_SHEET: Final = "К оплате"
TITLE: Final = "Бюджеты подразделений, {year}"
COMPOSED: Final = "Составлено {date}. Числа: {scope}."
TO_PAY_NOTE: Final = "Одобрено и не оплачено на {date}. Номер записки впишите в назначение платежа."
SUMMARY_HEADER: Final = ("Подразделение", "Лимит", "Занято", "Оплачено", "Свободно", "%")
PURCHASES_HEADER: Final = (
    "Записка", "Отправлена", "Период", "Подразделение", "Статья", "Что закупаем", "Сумма",
    "Сверх лимита", "Статус",
)  # fmt: skip
LIMITS_HEADER: Final = ("Когда", "Период", "Подразделение", "Что", "Сумма", "Основание", "Кто")
TO_PAY_HEADER: Final = (
    "Записка", "Одобрена", "Подразделение", "Статья", "Что закупаем", "Сумма",
    "Осталось оплатить",
)  # fmt: skip
# Автор строки журнала, чья учётка стёрта или выведена из отеля.
_NOBODY: Final = "—"

_BOLD: Final = CellStyle(bold=True)
_HEAD: Final = CellStyle(bold=True, border=True, center=True, wrap=True)
_TEXT: Final = CellStyle(border=True, wrap=True)
_NUMBER: Final = CellStyle(border=True)
_MONEY: Final = CellStyle(border=True, money=True)


@dataclass(frozen=True)
class YearBook:
    """Что ложится в книгу: строки — в порядке листа, названия — по id. `scope` — за какой
    срок числа «Сводки», `today` — день отеля."""

    hotel: str
    year: int
    today: date
    scope: str
    period: BudgetPeriod
    tz: tzinfo
    numbers: Sequence[BudgetNumbers]
    purchases: Sequence[PurchaseRead]
    journal: Sequence[AllocationRead]
    to_pay: Sequence[ToPayRow]
    departments: Mapping[uuid.UUID, str]
    articles: Mapping[uuid.UUID, str]
    people: Mapping[uuid.UUID, str]

    @property
    def filename(self) -> str:
        """«Бюджеты 2026 на 25.12.2026.xlsx»."""
        return f"Бюджеты {self.year} на {self.today:%d.%m.%Y}.xlsx"

    def day(self, moment: datetime | None) -> str:
        return "" if moment is None else f"{moment.astimezone(self.tz):%d.%m.%Y}"


def render_book(book: YearBook) -> bytes:
    """Четыре листа; те же данные — те же байты."""
    return build_book([_summary(book), _purchases(book), _limits(book), _to_pay(book)])


def _row(*values: str | Decimal | None) -> list[Cell | None]:
    """Строка таблицы: суммы — деньгами, пусто — клетка в рамке без значения."""
    return [
        Cell(value, _MONEY) if isinstance(value, Decimal) else Cell(value or "", _TEXT)
        for value in values
    ]


def _table(
    header: Sequence[str], rows: Iterable[Sequence[Cell | None]]
) -> list[Sequence[Cell | None]]:
    return [[Cell(name, _HEAD) for name in header], *rows]


def _summary(book: YearBook) -> Sheet:
    def line(row: BudgetNumbers) -> list[Cell | None]:
        percent = "" if row.spent_percent is None else Decimal(row.spent_percent)
        name = book.departments[row.department_id]
        cells = _row(name, row.limit, row.committed, row.paid, row.free)
        return [*cells, Cell(percent, _NUMBER)]

    rows: list[Sequence[Cell | None]] = [
        [Cell(book.hotel, _BOLD)],
        [Cell(TITLE.format(year=book.year), _BOLD)],
        [Cell(COMPOSED.format(date=f"{book.today:%d.%m.%Y}", scope=book.scope))],
        [],
        *_table(SUMMARY_HEADER, (line(row) for row in book.numbers)),
    ]
    return Sheet(SUMMARY_SHEET, rows, (32, 18, 18, 18, 18, 8))


def _purchases(book: YearBook) -> Sheet:
    rows = _table(
        PURCHASES_HEADER,
        (
            _row(
                row.memo_number,
                book.day(row.sent_at),
                period_label(row.period_start, book.period) if row.period_start else "",
                book.departments[row.department_id],
                article_label(row.article_id, book.articles),
                row.description,
                row.amount,
                row.over_limit_by,
                STATE_LABELS[row.state],
            )
            for row in book.purchases
        ),
    )
    return Sheet(PURCHASES_SHEET, rows, (16, 13, 18, 26, 22, 44, 16, 16, 24), landscape=True)


def _limits(book: YearBook) -> Sheet:
    what = allocation_labels(book.journal, book.departments)
    rows = _table(
        LIMITS_HEADER,
        (
            _row(
                book.day(row.created_at),
                period_label(row.period_start, book.period),
                book.departments[row.department_id],
                what[row.id],
                row.amount,
                row.reason,
                book.people.get(row.created_by_id, _NOBODY),
            )
            for row in book.journal
        ),
    )
    return Sheet(LIMITS_SHEET, rows, (13, 18, 26, 30, 16, 44, 28), landscape=True)


def _to_pay(book: YearBook) -> Sheet:
    table = _table(
        TO_PAY_HEADER,
        (
            _row(
                row.memo_number,
                book.day(row.approved_at),
                book.departments[row.department_id],
                article_label(row.article_id, book.articles),
                row.description,
                row.amount,
                row.remaining,
            )
            for row in book.to_pay
        ),
    )
    note = [Cell(TO_PAY_NOTE.format(date=f"{book.today:%d.%m.%Y}"))]
    return Sheet(TO_PAY_SHEET, [note, [], *table], (16, 13, 26, 22, 44, 16, 18), landscape=True)
