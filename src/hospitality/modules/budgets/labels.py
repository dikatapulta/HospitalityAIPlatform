"""Слова бюджетов, общие у экранов кабинета и книги Excel (spec 0093 §8): период, статус
закупки, строка журнала лимитов. Один факт — один текст: файл говорит то же, что экран."""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import date
from typing import Final

from hospitality.modules.budgets.models import AllocationKind, PurchaseState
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
    # «Оплачена частично» и «Оплачена» — с оплатами из учётной системы (PR 5).
    PurchaseState.APPROVED: "Одобрена — ждёт оплаты",
    PurchaseState.RELEASED: "Не одобрена",
    PurchaseState.CLOSED: "Завершена",
}
KIND_LABELS: Final = {AllocationKind.LIMIT: "Лимит", AllocationKind.TRANSFER: "Перенос"}
NO_ARTICLE: Final = "Без статьи"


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
