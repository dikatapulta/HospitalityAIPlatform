"""Публичный интерфейс модуля budgets (spec 0093, ADR-027, FOUNDATION §5.2, R-5) —
копия канона `modules/requests/api.py`.

Единственная точка входа в модуль снаружи: кабинет (`staff_portal`, PR 2–4 серии) и
ИИ-инструменты (PR 6) импортируют ТОЛЬКО отсюда — остальные файлы модуля приватны
(контракт 5 import-linter). Здесь нет логики, только контракт. Модуль записок отсюда не
импортируется и сюда не ходит: о ходе записки сообщает кабинет — `reserve_on_send` и
`on_memo_status` в той же транзакции, что действие записки (ADR-027 §3).
Событий модуль пока не публикует: предупреждения о порогах — PR 4.
"""

from __future__ import annotations

from hospitality.modules.budgets.access import (
    ERR_BUDGET_NOT_FOUND,
    ERR_BUDGET_OVERRUN_NEEDS_CONTROLLER,
    ERR_BUDGET_WRONG_STATE,
    BudgetViewer,
)
from hospitality.modules.budgets.allocations import add_limit, list_allocations, transfer
from hospitality.modules.budgets.models import AllocationKind, PurchaseState
from hospitality.modules.budgets.numbers import department_numbers, list_numbers
from hospitality.modules.budgets.periods import period_start
from hospitality.modules.budgets.purchases import (
    MemoOutcome,
    complete_purchase,
    create_purchase,
    get_purchase,
    list_purchases,
    on_memo_status,
    reserve_on_send,
    update_purchase,
)
from hospitality.modules.budgets.schemas import (
    MAX_DEPARTMENT_OWNERS,
    AllocationRead,
    ArticleRead,
    BudgetNumbers,
    DepartmentRead,
    LimitInput,
    NameInput,
    PurchaseInput,
    PurchaseRead,
    TransferInput,
)
from hospitality.modules.budgets.service import (
    budget_viewer,
    create_article,
    create_department,
    has_budget_access,
    list_articles,
    list_departments,
    set_department_owners,
    update_article,
    update_department,
)

__all__ = [
    "ERR_BUDGET_NOT_FOUND",
    "ERR_BUDGET_OVERRUN_NEEDS_CONTROLLER",
    "ERR_BUDGET_WRONG_STATE",
    "MAX_DEPARTMENT_OWNERS",
    "AllocationKind",
    "AllocationRead",
    "ArticleRead",
    "BudgetNumbers",
    "BudgetViewer",
    "DepartmentRead",
    "LimitInput",
    "MemoOutcome",
    "NameInput",
    "PurchaseInput",
    "PurchaseRead",
    "PurchaseState",
    "TransferInput",
    "add_limit",
    "budget_viewer",
    "complete_purchase",
    "create_article",
    "create_department",
    "create_purchase",
    "department_numbers",
    "get_purchase",
    "has_budget_access",
    "list_allocations",
    "list_articles",
    "list_departments",
    "list_numbers",
    "list_purchases",
    "on_memo_status",
    "period_start",
    "reserve_on_send",
    "set_department_owners",
    "transfer",
    "update_article",
    "update_department",
    "update_purchase",
]
