"""Публичный интерфейс модуля budgets (spec 0093, ADR-027, FOUNDATION §5.2, R-5) —
копия канона `modules/requests/api.py`.

Единственная точка входа в модуль снаружи: кабинет (`staff_portal`, PR 2–4 серии) и
ИИ-инструменты (PR 6) импортируют ТОЛЬКО отсюда — остальные файлы модуля приватны
(контракт 5 import-linter). Здесь нет логики, только контракт. Модуль записок отсюда не
импортируется и сюда не ходит: о ходе записки сообщает кабинет — `reserve_on_send` и
`on_memo_status` в той же транзакции, что действие записки (ADR-027 §3), а пропущенное
доводит сверка воркера — `open_purchases` и `settle_purchase`.
Событий модуль не публикует: о порогах и превышении людей зовёт рассылка воркера —
`pushes_due` и `mark_pushed`. Оплаты из учётной системы файлом — `import_expenses` (разбор —
порт бухгалтерии, ADR-029), их «Сверка» — `reconcile.py`, «Названия из учёта» — `name_maps.py`.
"""

from __future__ import annotations

from hospitality.modules.budgets.access import (
    ERR_BUDGET_EXPENSES_FILE,
    ERR_BUDGET_NOT_FOUND,
    ERR_BUDGET_OVERRUN_NEEDS_CONTROLLER,
    ERR_BUDGET_PAIR_CHECK_FAILED,
    ERR_BUDGET_WRONG_STATE,
    BudgetViewer,
)
from hospitality.modules.budgets.alerts import BudgetPush, mark_pushed, pushes_due
from hospitality.modules.budgets.allocations import add_limit, list_allocations, transfer
from hospitality.modules.budgets.expenses import import_expenses
from hospitality.modules.budgets.export import export_year, export_years
from hospitality.modules.budgets.labels import (
    EXPENSE_LABELS,
    NO_ARTICLE,
    allocation_labels,
    article_label,
    period_label,
    purchase_label,
)
from hospitality.modules.budgets.models import (
    AllocationKind,
    ExpenseState,
    NameMapKind,
    PurchaseState,
)
from hospitality.modules.budgets.name_maps import delete_name_map, list_name_maps, set_name_map
from hospitality.modules.budgets.numbers import (
    department_numbers,
    department_spending,
    list_numbers,
)
from hospitality.modules.budgets.periods import period_start
from hospitality.modules.budgets.purchase_pair import (
    copy_purchase,
    has_purchase,
    open_purchases,
    own_purchase,
    purchase_budget,
    release_orphans,
    settle_purchase,
)
from hospitality.modules.budgets.purchases import (
    MemoOutcome,
    complete_purchase,
    create_purchase,
    get_purchase,
    list_purchases,
    on_memo_status,
    reserve_on_send,
    save_purchase,
    update_purchase,
)
from hospitality.modules.budgets.reconcile import (
    UNPAID_AFTER,
    assign_expense,
    confirm_expense,
    dismiss_expense,
    list_reconciliation,
    reopen_expense,
)
from hospitality.modules.budgets.schemas import (
    MAX_DEPARTMENT_OWNERS,
    AllocationRead,
    ArticleRead,
    ArticleSpending,
    AssignInput,
    BudgetNumbers,
    DepartmentRead,
    ExpenseImportResult,
    ExpenseRead,
    LimitInput,
    NameInput,
    NameMapInput,
    NameMapRead,
    NameMaps,
    OpenPurchase,
    PurchaseBudget,
    PurchaseGap,
    PurchaseInput,
    PurchaseRead,
    PurchaseRow,
    Reconciliation,
    ToPayRow,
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
from hospitality.modules.budgets.to_pay import list_to_pay

__all__ = [
    "ERR_BUDGET_EXPENSES_FILE",
    "ERR_BUDGET_NOT_FOUND",
    "ERR_BUDGET_OVERRUN_NEEDS_CONTROLLER",
    "ERR_BUDGET_PAIR_CHECK_FAILED",
    "ERR_BUDGET_WRONG_STATE",
    "MAX_DEPARTMENT_OWNERS",
    "EXPENSE_LABELS",
    "NO_ARTICLE",
    "UNPAID_AFTER",
    "AllocationKind",
    "AllocationRead",
    "ArticleRead",
    "ArticleSpending",
    "AssignInput",
    "BudgetNumbers",
    "BudgetPush",
    "BudgetViewer",
    "DepartmentRead",
    "ExpenseImportResult",
    "ExpenseRead",
    "ExpenseState",
    "LimitInput",
    "MemoOutcome",
    "NameInput",
    "NameMapInput",
    "NameMapKind",
    "NameMapRead",
    "NameMaps",
    "OpenPurchase",
    "PurchaseBudget",
    "PurchaseGap",
    "PurchaseInput",
    "PurchaseRead",
    "PurchaseRow",
    "PurchaseState",
    "Reconciliation",
    "ToPayRow",
    "TransferInput",
    "add_limit",
    "allocation_labels",
    "article_label",
    "assign_expense",
    "budget_viewer",
    "complete_purchase",
    "confirm_expense",
    "copy_purchase",
    "create_article",
    "create_department",
    "create_purchase",
    "delete_name_map",
    "department_numbers",
    "department_spending",
    "dismiss_expense",
    "export_year",
    "export_years",
    "get_purchase",
    "has_budget_access",
    "has_purchase",
    "import_expenses",
    "list_allocations",
    "list_articles",
    "list_departments",
    "list_name_maps",
    "list_numbers",
    "list_purchases",
    "list_reconciliation",
    "list_to_pay",
    "mark_pushed",
    "on_memo_status",
    "open_purchases",
    "own_purchase",
    "period_label",
    "period_start",
    "purchase_budget",
    "purchase_label",
    "pushes_due",
    "release_orphans",
    "reopen_expense",
    "reserve_on_send",
    "save_purchase",
    "set_department_owners",
    "set_name_map",
    "settle_purchase",
    "transfer",
    "update_article",
    "update_department",
    "update_purchase",
]
