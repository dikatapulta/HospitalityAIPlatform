"""Публичный интерфейс модуля billing (spec 0097 §3, FOUNDATION §5.2, R-5) — копия канона
`modules/requests/api.py`.

Единственная точка входа в модуль снаружи: команда оператора (`tools/billing.py`) и сборщик
счётчиков (`tools/billing_usage.py`) импортируют ТОЛЬКО отсюда — остальные файлы модуля
приватны (контракт import-linter). Здесь нет логики, только контракт. Событий модуль не
публикует: подписчиков нет.
"""

from __future__ import annotations

from hospitality.modules.billing.export import statement_csv
from hospitality.modules.billing.models import StatementMarkKind
from hospitality.modules.billing.periods import (
    ERR_BILLING_MONTH_REFUSED,
    ERR_BILLING_NO_PLAN,
    ERR_BILLING_STATEMENT_REFUSED,
    MonthWindow,
    month_start,
    month_window,
)
from hospitality.modules.billing.plans import add_plan, list_plans, plan_for_month
from hospitality.modules.billing.schemas import (
    NOTE_MAX_CHARS,
    BillingPlanCreate,
    BillingPlanRead,
    StatementLine,
    StatementMarkRead,
    StatementRead,
    UsageCounts,
)
from hospitality.modules.billing.statements import (
    compose_statement,
    current_statement,
    list_statements,
    mark_statement,
)

__all__ = [
    "ERR_BILLING_MONTH_REFUSED",
    "ERR_BILLING_NO_PLAN",
    "ERR_BILLING_STATEMENT_REFUSED",
    "NOTE_MAX_CHARS",
    "BillingPlanCreate",
    "BillingPlanRead",
    "MonthWindow",
    "StatementLine",
    "StatementMarkKind",
    "StatementMarkRead",
    "StatementRead",
    "UsageCounts",
    "add_plan",
    "compose_statement",
    "current_statement",
    "list_plans",
    "list_statements",
    "mark_statement",
    "month_start",
    "month_window",
    "plan_for_month",
    "statement_csv",
]
