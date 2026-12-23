"""Дверь целиком — `AccountingPort` и место адаптера процесса (ADR-029 п. 1).

Учётная система у отеля одна — один адаптер, один Fake. `set_accounting` кладёт его во все
четыре направления разом; модуль берёт своё направление (`get_<направление>_accounting()`),
а этот файл видят только composition root, адаптеры и контрактные тесты (контракт
import-linter «Accounting directions»).
"""

from __future__ import annotations

from typing import Protocol

from hospitality.shared.ports.accounting import budgets, documents, sales, timesheet
from hospitality.shared.ports.accounting.budgets import BudgetsAccounting
from hospitality.shared.ports.accounting.documents import DocumentsAccounting
from hospitality.shared.ports.accounting.sales import SalesAccounting
from hospitality.shared.ports.accounting.timesheet import TimesheetAccounting


class AccountingPort(
    DocumentsAccounting, TimesheetAccounting, BudgetsAccounting, SalesAccounting, Protocol
):
    """Учётная система отеля (1С и подобные): все направления. Контракты — у протоколов
    направлений и ядра (`core.AccountingCore`, `core.CounterpartiesExport`)."""


_accounting: AccountingPort | None = None


def set_accounting(accounting: AccountingPort) -> None:
    """Положить адаптер процесса во все направления. Зовёт только composition root (и тесты)."""
    global _accounting
    _accounting = accounting
    documents.SLOT.put(accounting)
    timesheet.SLOT.put(accounting)
    budgets.SLOT.put(accounting)
    sales.SLOT.put(accounting)


def accounting_or_none() -> AccountingPort | None:
    """Положенный адаптер или None — тестам, которые возвращают прежний адаптер."""
    return _accounting
