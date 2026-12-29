"""Слова бюджетов, общие у экранов кабинета и книги Excel (spec 0093 §8): период, статус
закупки, строка журнала лимитов, как учтена оплата. Один факт — один текст: файл говорит то же,
что экран."""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import date
from decimal import Decimal
from typing import Final

from hospitality.modules.budgets.models import AllocationKind, ExpenseState, PurchaseState
from hospitality.modules.budgets.schemas import AllocationRead
from hospitality.platform.budget_config import BudgetPeriod

_MONTHS: Final = (
    "январь", "февраль", "март", "апрель", "май", "июнь",
    "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь",
)  # fmt: skip
_QUARTERS: Final = ("I", "II", "III", "IV")

STATE_LABELS: Final = {
    PurchaseState.DRAFT: "Черновик",
    PurchaseState.PENDING: "На подписи",
    # «Оплачена частично» и «Оплачена» — по оплатам из учёта: `purchase_label`.
    PurchaseState.APPROVED: "Одобрена — ждёт оплаты",
    PurchaseState.RELEASED: "Не одобрена",
    PurchaseState.CLOSED: "Завершена",
}
PAID_PART: Final = "Оплачена частично"
PAID_FULL: Final = "Оплачена"
KIND_LABELS: Final = {AllocationKind.LIMIT: "Лимит", AllocationKind.TRANSFER: "Перенос"}
EXPENSE_LABELS: Final = {
    ExpenseState.PURCHASE: "По записке",
    ExpenseState.OPEN: "Ждёт сверки",
    ExpenseState.DEPARTMENT: "Отнесена к подразделению",
    ExpenseState.NOT_PURCHASE: "Не закупка",
}
NO_ARTICLE: Final = "Без статьи"


def purchase_label(state: PurchaseState, amount: Decimal, paid: Decimal) -> str:
    """Статус закупки словами (§8): одобренная и завершённая — по сумме привязанных оплат.
    Завершённая вручную без полной оплаты — «Завершена»: оплат в программе может и не быть."""
    if state in (PurchaseState.APPROVED, PurchaseState.CLOSED) and paid >= amount:
        return PAID_FULL
    if state is PurchaseState.APPROVED and paid > 0:
        return PAID_PART
    return STATE_LABELS[state]


def period_label(start: date, period: BudgetPeriod) -> str:
    """«декабрь 2026», «IV квартал 2026», «2026 год»."""
    if period is BudgetPeriod.YEAR:
        return f"{start.year} год"
    if period is BudgetPeriod.QUARTER:
        return f"{_QUARTERS[(start.month - 1) // 3]} квартал {start.year}"
    return f"{_MONTHS[start.month - 1]} {start.year}"


def article_label(article_id: uuid.UUID | None, articles: Mapping[uuid.UUID, str]) -> str:
    return NO_ARTICLE if article_id is None else articles.get(article_id, NO_ARTICLE)


def allocation_labels(
    rows: Iterable[AllocationRead], departments: Mapping[uuid.UUID, str]
) -> dict[uuid.UUID, str]:
    """Что за строка журнала — по id: «Лимит», а у переноса — откуда или куда. `rows` — обе
    половины пары; второго подразделения не видно — просто «Перенос»."""
    pairs: dict[uuid.UUID, list[AllocationRead]] = defaultdict(list)
    listed = list(rows)
    for row in listed:
        if row.transfer_id is not None:
            pairs[row.transfer_id].append(row)
    result: dict[uuid.UUID, str] = {}
    for row in listed:
        label = KIND_LABELS[row.kind]
        if row.transfer_id is not None:
            other = next((item for item in pairs[row.transfer_id] if item.id != row.id), None)
            if other is not None and other.department_id in departments:
                direction = "в" if row.amount < 0 else "из"
                label = f"Перенос {direction} «{departments[other.department_id]}»"
        result[row.id] = label
    return result
