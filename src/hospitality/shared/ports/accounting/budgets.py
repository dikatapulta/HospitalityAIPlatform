"""Направление «бюджеты» порта учётной системы — модуль `budgets` (ADR-029 п. 1).

Выгрузки в учёт у бюджетов нет: в записке о закупке нет поставщика, НДС и позиций, файл
собирать не из чего (spec 0093 §7) — бухгалтеру список «К оплате» отдаёт сам модуль. Внутрь —
снимок оплат поставщикам `read_expenses`: метод добавит задача #1532, раскладку входного
файла знает только адаптер. Пока у направления — только общее ядро.
"""

from __future__ import annotations

from typing import Final, Protocol

from hospitality.shared.ports.accounting.core import (
    AccountingCore,
    AccountingDirection,
    AdapterSlot,
)


class BudgetsAccounting(AccountingCore, Protocol):
    """Учётная система для модуля `budgets`."""


SLOT: Final[AdapterSlot[BudgetsAccounting]] = AdapterSlot(AccountingDirection.BUDGETS)


def get_budgets_accounting() -> BudgetsAccounting:
    """Адаптер процесса для направления; не положен — `AccountingNotConfiguredError`."""
    return SLOT.get()
