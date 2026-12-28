"""Числа подразделения на сегодня (spec 0093 §3) — считаются, а не хранятся (ADR-027 §2).

- лимит — сумма строк журнала лимитов в охвате;
- обязательства — по закупкам охвата в `pending` и `approved`: сумма минус привязанные к ней
  оплаты, не меньше нуля: занято с отправки записки, оплата переводит занятое в оплаченное;
- оплачено — оплаты из учёта: привязанные к закупке — в периоде закупки, отнесённые контролёром
  к подразделению (`department`) — по своей дате; у завершённой закупки (`closed`) — не меньше
  её суммы. «Закупка завершена» — слово человека, что куплено и оплачено: оплат может не быть в
  программе вовсе (отель их не загружает или платил наличными), а вернуть недостающее в
  «Свободно» значило бы показать потраченное свободным. Оплачено больше суммы — в расход идёт
  оплаченное (`purchase_split`);
- свободно = лимит − обязательства − оплачено; израсходовано = (обязательства + оплачено) / лимит.

Период закупки — по дню отеля в момент отправки (`purchases.period_start`). Оплата «Ждёт сверки»
и «Это не закупка» в числа не входит.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import Subquery, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.budgets.access import load_viewer, not_found
from hospitality.modules.budgets.models import (
    BudgetAllocation,
    Department,
    ExpenseFact,
    ExpenseState,
    Purchase,
    PurchaseState,
)
from hospitality.modules.budgets.periods import BudgetScope, budget_scope, hotel_config, hotel_today
from hospitality.modules.budgets.schemas import ArticleSpending, BudgetNumbers
from hospitality.shared.db import session_scope

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

ZERO = Decimal("0.00")
COMMITTED_STATES = (PurchaseState.PENDING, PurchaseState.APPROVED)
# Держат лимит: обязательства и завершённые.
SPENT_STATES = (*COMMITTED_STATES, PurchaseState.CLOSED)


def spent_percent(limit: Decimal, spent: Decimal) -> int | None:
    """Целый процент вниз; лимита нет или он не больше нуля — None."""
    if limit <= 0:
        return None
    return int((spent * 100) // limit)


def purchase_split(state: PurchaseState, amount: Decimal, paid: Decimal) -> tuple[Decimal, Decimal]:
    """(занято, оплачено) одной закупки в `SPENT_STATES` по сумме привязанных оплат `paid`.
    Недоплата открытой — занята, завершённой — оплачена (слово человека); переплата — оплачена."""
    gap = min(amount, max(amount - paid, ZERO))
    if state is PurchaseState.CLOSED:
        return ZERO, paid + gap
    return gap, paid


def _paid_by_purchase() -> Subquery:
    return (
        select(ExpenseFact.purchase_id, func.sum(ExpenseFact.amount).label("paid"))
        .where(ExpenseFact.state == ExpenseState.PURCHASE)
        .group_by(ExpenseFact.purchase_id)
        .subquery()
    )


async def paid_by_purchase(
    session: AsyncSession, purchase_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, Decimal]:
    """Сумма привязанных оплат по закупкам; без оплат закупки в словаре нет."""
    if not purchase_ids:
        return {}
    rows = await session.execute(
        select(ExpenseFact.purchase_id, func.sum(ExpenseFact.amount))
        .where(
            ExpenseFact.state == ExpenseState.PURCHASE,
            ExpenseFact.purchase_id.in_(set(purchase_ids)),
        )
        .group_by(ExpenseFact.purchase_id)
    )
    return {purchase_id: total for purchase_id, total in rows if purchase_id is not None}


@dataclass(frozen=True)
class _Spent:
    """Трата охвата: закупка или оплаты, отнесённые к подразделению и статье."""

    department_id: uuid.UUID
    article_id: uuid.UUID | None
    committed: Decimal
    paid: Decimal


async def _spent_rows(
    session: AsyncSession, ids: Collection[uuid.UUID], scope: BudgetScope
) -> list[_Spent]:
    """Все траты подразделений в охвате (§3). Из них и числа, и «Куда ушли деньги»: суммы
    на экране сходятся, потому что считаются из одних строк."""
    bound = _paid_by_purchase()
    rows: list[_Spent] = []
    for department_id, article_id, state, amount, on_it in await session.execute(
        select(
            Purchase.department_id,
            Purchase.article_id,
            Purchase.state,
            Purchase.amount,
            func.coalesce(bound.c.paid, ZERO),
        )
        .outerjoin(bound, bound.c.purchase_id == Purchase.id)
        .where(
            Purchase.department_id.in_(ids),
            Purchase.state.in_(SPENT_STATES),
            Purchase.period_start.between(scope.first, scope.current),
        )
    ):
        rows.append(_Spent(department_id, article_id, *purchase_split(state, amount, on_it)))
    for paid_department_id, paid_article_id, total in await session.execute(
        select(ExpenseFact.department_id, ExpenseFact.article_id, func.sum(ExpenseFact.amount))
        .where(
            ExpenseFact.state == ExpenseState.DEPARTMENT,
            ExpenseFact.department_id.in_(ids),
            ExpenseFact.paid_on.between(scope.first, scope.last_day),
        )
        .group_by(ExpenseFact.department_id, ExpenseFact.article_id)
    ):
        if paid_department_id is not None:
            rows.append(_Spent(paid_department_id, paid_article_id, ZERO, total))
    return rows


async def compute_numbers(
    session: AsyncSession, department_ids: Collection[uuid.UUID], scope: BudgetScope
) -> dict[uuid.UUID, BudgetNumbers]:
    """Числа подразделений в сессии вызывающего — отправка закупки считает их под блокировкой."""
    if not department_ids:
        return {}
    ids = set(department_ids)
    limits = {
        department_id: total
        for department_id, total in await session.execute(
            select(BudgetAllocation.department_id, func.sum(BudgetAllocation.amount))
            .where(
                BudgetAllocation.department_id.in_(ids),
                BudgetAllocation.period_start.between(scope.first, scope.current),
            )
            .group_by(BudgetAllocation.department_id)
        )
    }
    committed: dict[uuid.UUID, Decimal] = defaultdict(lambda: ZERO)
    paid: dict[uuid.UUID, Decimal] = defaultdict(lambda: ZERO)
    for row in await _spent_rows(session, ids, scope):
        committed[row.department_id] += row.committed
        paid[row.department_id] += row.paid
    result: dict[uuid.UUID, BudgetNumbers] = {}
    for department_id in ids:
        limit = limits.get(department_id) or ZERO
        busy, spent = committed[department_id], paid[department_id]
        result[department_id] = BudgetNumbers(
            department_id=department_id,
            period_start=scope.current,
            scope_start=scope.first,
            limit=limit,
            committed=busy,
            paid=spent,
            free=limit - busy - spent,
            spent_percent=spent_percent(limit, busy + spent),
            limit_set=department_id in limits,
        )
    return result


async def _current_scope(staff: StaffContext) -> BudgetScope:
    config = await hotel_config(staff.tenant_id)
    return budget_scope(hotel_today(config), config.budgets)


async def department_numbers(staff: StaffContext, department_id: uuid.UUID) -> BudgetNumbers:
    """Числа одного подразделения; не видит его — ERR-BUDGET-001."""
    scope = await _current_scope(staff)
    async with session_scope() as session:
        viewer = await load_viewer(session, staff)
        viewer.require_view(department_id)
        if await session.get(Department, department_id) is None:
            raise not_found()
        return (await compute_numbers(session, [department_id], scope))[department_id]


async def department_spending(
    staff: StaffContext, department_id: uuid.UUID
) -> list[ArticleSpending]:
    """«Куда ушли деньги» (§8): занятое и оплаченное подразделения в охвате чисел по статьям,
    крупные сверху. Оплата без записки, отнесённая к статье, — в этой статье (§7)."""
    scope = await _current_scope(staff)
    async with session_scope() as session:
        (await load_viewer(session, staff)).require_view(department_id)
        totals: dict[uuid.UUID | None, Decimal] = defaultdict(lambda: ZERO)
        for row in await _spent_rows(session, [department_id], scope):
            totals[row.article_id] += row.committed + row.paid
    return [
        ArticleSpending(article_id=article_id, amount=amount)
        for article_id, amount in sorted(totals.items(), key=lambda item: -item[1])
        if amount != 0
    ]


async def list_numbers(staff: StaffContext) -> list[BudgetNumbers]:
    """Сводка (§8): действующие подразделения, которые сотрудник видит, — по убыванию
    процента, без лимита — в конце."""
    scope = await _current_scope(staff)
    async with session_scope() as session:
        viewer = await load_viewer(session, staff)
        ids = (
            await session.scalars(select(Department.id).where(Department.is_active.is_(True)))
        ).all()
        visible = [department_id for department_id in ids if viewer.can_view(department_id)]
        numbers = await compute_numbers(session, visible, scope)
    return by_spent(numbers.values())


def by_spent(rows: Iterable[BudgetNumbers]) -> list[BudgetNumbers]:
    """Порядок «Сводки»: по убыванию процента, без лимита — в конце."""
    return sorted(rows, key=lambda row: (row.spent_percent is None, -(row.spent_percent or 0)))
