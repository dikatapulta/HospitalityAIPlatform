"""Направление «бюджеты» порта учётной системы — модуль `budgets` (ADR-029 п. 1).

Выгрузки в учёт у бюджетов нет: в записке о закупке нет поставщика, НДС и позиций, файл
собирать не из чего (spec 0093 §7) — бухгалтеру список «К оплате» отдаёт сам модуль. Внутрь —
снимок оплат поставщикам `read_expenses` (PR 5 серии spec 0093 §10): раскладку входного файла
знает только адаптер, модулю приходят строки. На этапе 2 рядом встанет `fetch_expenses`
(ADR-029 п. 2) — сейчас его нет ни у одного адаптера.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Final, Protocol

from pydantic import BaseModel, ConfigDict

from hospitality.shared.ports.accounting.core import (
    AccountingCore,
    AccountingDirection,
    AdapterSlot,
)


class ExpenseRecord(BaseModel):
    """Оплата из выгрузки учётной системы (spec 0093 §7): строка снимка.

    `line` — строка файла (с 1): по ней модуль называет строку в отказе, не повторяя её
    содержимого. `external_id` — номер платёжного документа в учёте, `amount` — сумма со знаком
    (минус — возврат поставщика), не ноль. Подразделение и статья — текстом, как их называет
    учёт; нет колонки или ячейка пуста — пусто. Значения — текст ячейки без пробелов по краям;
    длину проверяет модуль.
    """

    model_config = ConfigDict(frozen=True)

    line: int
    external_id: str
    paid_on: date
    amount: Decimal
    counterparty: str = ""
    purpose: str = ""
    department: str = ""
    article: str = ""


class ExpenseSnapshot(BaseModel):
    """Снимок оплат из одного файла — строки в порядке файла."""

    model_config = ConfigDict(frozen=True)

    rows: tuple[ExpenseRecord, ...]


class BudgetsAccounting(AccountingCore, Protocol):
    """Учётная система для модуля `budgets`.

    - `read_expenses` — разбор выгрузки оплат (общие тесты —
      `tests/test_accounting_port_expenses.py`): строки в порядке файла; строка без номера
      документа (заголовок группы, итог) пропускается; номер без даты или суммы, сумма ноль или
      не число, дата не дата — `VALUE` с номером строки; сумма — `Decimal` с копейками («1 234,50»
      и «1234.5» — 1234.50); колонки подразделения и статьи необязательны; файл не хранится и
      ничего не записывает; не разобран — `AccountingFileError`.
    """

    async def read_expenses(self, data: bytes) -> ExpenseSnapshot: ...


SLOT: Final[AdapterSlot[BudgetsAccounting]] = AdapterSlot(AccountingDirection.BUDGETS)


def get_budgets_accounting() -> BudgetsAccounting:
    """Адаптер процесса для направления; не положен — `AccountingNotConfiguredError`."""
    return SLOT.get()
