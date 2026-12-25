"""Числа подразделения на сегодня (spec 0093 §3) — считаются, а не хранятся (ADR-027 §2).

- лимит — сумма строк журнала лимитов в охвате;
- обязательства — суммы закупок охвата в `pending` и `approved`: занято с отправки записки;
- оплачено — суммы завершённых закупок охвата (`closed`): оплат из учётной системы ещё нет
  (PR 5 серии), и «Закупка завершена» — слово человека, что она куплена и оплачена. Вернуть
  её сумму в «Свободно» значило бы показать потраченное свободным;
- свободно = лимит − обязательства − оплачено; израсходовано = (обязательства + оплачено) / лимит.

Период закупки — по дню отеля в момент отправки (`purchases.period_start`).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.budgets.access import load_viewer, not_found
from hospitality.modules.budgets.models import (
    BudgetAllocation,
    Department,
    Purchase,
    PurchaseState,
)
from hospitality.modules.budgets.periods import BudgetScope, budget_scope, hotel_config, hotel_today
from hospitality.modules.budgets.schemas import BudgetNumbers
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
    committed: dict[uuid.UUID, Decimal] = {}
    closed: dict[uuid.UUID, Decimal] = {}
    is_closed = Purchase.state == PurchaseState.CLOSED
    for department_id, finished, total in await session.execute(
        select(Purchase.department_id, is_closed, func.sum(Purchase.amount))
        .where(
            Purchase.department_id.in_(ids),
            Purchase.state.in_(SPENT_STATES),
            Purchase.period_start.between(scope.first, scope.current),
        )
        .group_by(Purchase.department_id, is_closed)
    ):
        (closed if finished else committed)[department_id] = total
    result: dict[uuid.UUID, BudgetNumbers] = {}
    for department_id in ids:
        limit = limits.get(department_id) or ZERO
        busy = committed.get(department_id) or ZERO
        paid = closed.get(department_id) or ZERO
        result[department_id] = BudgetNumbers(
            department_id=department_id,
            period_start=scope.current,
            scope_start=scope.first,
            limit=limit,
            committed=busy,
            paid=paid,
            free=limit - busy - paid,
            spent_percent=spent_percent(limit, busy + paid),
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
