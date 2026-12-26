"""«Сверка» (spec 0093 §7) — только контролёр.

Строки «Сверки»:

- **оплаты без записки** (`open`): «Отнести к подразделению» (`assign_expense`, с отметкой
  «Запомнить» — названия из учёта встают в сопоставление), «Подтвердить» подсказку сопоставления
  (`confirm_expense`), «Это не закупка» (`dismiss_expense`). В «Оплачено» строка входит только
  после решения человека: ошибка сопоставления не уходит в числа молча. Решение отменяется —
  «Вернуть в сверку» (`reopen_expense`), последние `RESOLVED_SHOWN` видны на вкладке;
- **одобрено, но не оплачено дольше `UNPAID_AFTER`** — одобренная закупка с остатком к оплате;
- **сумма оплаты отличается от записки** — оплачено больше суммы, или закупка завершена,
  а оплачено меньше, или деньги ушли, а записку потом не одобрили (`released`): в числа
  подразделения такая оплата не входит, поэтому её видит контролёр.

Решение по оплате меняет числа подразделения: оно берёт строку подразделения под блокировку
(тот же порядок, что у загрузки: подразделение, потом строка оплаты) и отмечает пройденные пороги
(§5). «Названия из учёта» — `name_maps.py`.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.budgets.access import not_found, wrong_state
from hospitality.modules.budgets.alerts import record_crossed
from hospitality.modules.budgets.expenses import lock_departments, name_maps, read_expense
from hospitality.modules.budgets.models import (
    BudgetArticle,
    Department,
    ExpenseFact,
    ExpenseState,
    NameMapKind,
    Purchase,
    PurchaseState,
)
from hospitality.modules.budgets.name_maps import controller, require_active, store_map
from hospitality.modules.budgets.numbers import ZERO, paid_by_purchase
from hospitality.modules.budgets.periods import hotel_config
from hospitality.modules.budgets.purchases import read_purchase
from hospitality.modules.budgets.schemas import (
    AssignInput,
    ExpenseRead,
    PurchaseGap,
    Reconciliation,
)
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

UNPAID_AFTER: Final = timedelta(days=30)
RESOLVED_SHOWN: Final = 50
_RESOLVED: Final = (ExpenseState.DEPARTMENT, ExpenseState.NOT_PURCHASE)


def _gap(row: Purchase, paid: Decimal) -> PurchaseGap:
    read = read_purchase(row)
    return PurchaseGap(
        purchase_id=row.id,
        memo_number=row.memo_number,
        department_id=row.department_id,
        article_id=row.article_id,
        description=read.description,
        state=row.state,
        amount=row.amount,
        paid=paid,
        approved_at=row.approved_at,
    )


def _mismatch(state: PurchaseState, amount: Decimal, paid: Decimal) -> bool:
    """Оплачено не столько, сколько в записке. Недоплата одобренной — ещё не расхождение (она в
    «К оплате»); у «Не одобренной» расхождение — любые деньги: их привязали, пока она была
    на подписи."""
    if state is PurchaseState.RELEASED:
        return paid != 0
    return paid > amount or (state is PurchaseState.CLOSED and paid < amount)


async def list_reconciliation(staff: StaffContext) -> Reconciliation:
    """Вкладка «Сверка»: старые сверху."""
    cutoff = utc_now() - UNPAID_AFTER
    async with session_scope() as session:
        await controller(session, staff)
        unassigned = await session.scalars(
            select(ExpenseFact)
            .where(ExpenseFact.state == ExpenseState.OPEN)
            .order_by(ExpenseFact.paid_on, ExpenseFact.created_at, ExpenseFact.id)
        )
        paid_ids = select(ExpenseFact.purchase_id).where(ExpenseFact.state == ExpenseState.PURCHASE)
        purchases = (
            await session.scalars(
                select(Purchase)
                .where(
                    ((Purchase.state == PurchaseState.APPROVED) & (Purchase.approved_at < cutoff))
                    | Purchase.id.in_(paid_ids)
                )
                .order_by(Purchase.approved_at, Purchase.sent_at, Purchase.id)
            )
        ).all()
        paid = await paid_by_purchase(session, [row.id for row in purchases])
        unpaid = [
            _gap(row, paid.get(row.id, ZERO))
            for row in purchases
            if row.state is PurchaseState.APPROVED
            and row.approved_at is not None
            and row.approved_at < cutoff
            and paid.get(row.id, ZERO) < row.amount
        ]
        mismatch = [
            _gap(row, paid[row.id])
            for row in purchases
            if row.id in paid and _mismatch(row.state, row.amount, paid[row.id])
        ]
        resolved = await session.scalars(
            select(ExpenseFact)
            .where(ExpenseFact.state.in_(_RESOLVED))
            .order_by(ExpenseFact.resolved_at.desc(), ExpenseFact.id)
            .limit(RESOLVED_SHOWN)
        )
        return Reconciliation(
            unassigned=tuple(read_expense(row) for row in unassigned),
            approved_unpaid=tuple(unpaid),
            amount_mismatch=tuple(mismatch),
            resolved=tuple(read_expense(row) for row in resolved),
        )


async def _locked_expense(session: AsyncSession, expense_id: uuid.UUID) -> ExpenseFact:
    """Строка оплаты под блокировкой — заново из базы: пока её ждали, решение по ней мог
    принять другой контролёр, а прочитанная раньше в этой сессии строка об этом не знает."""
    row = await session.scalar(
        select(ExpenseFact)
        .where(ExpenseFact.id == expense_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise not_found()
    return row


async def _resolve(
    session: AsyncSession,
    staff: StaffContext,
    expense_id: uuid.UUID,
    department_id: uuid.UUID,
    article_id: uuid.UUID | None,
    *,
    suggested: bool = False,
) -> ExpenseFact:
    """Оплату `open` — к подразделению: блокировка подразделения, затем строки оплаты.
    `suggested` — «Подтвердить»: подсказка, пока ждали блокировку, не должна была смениться."""
    await require_active(session, Department, department_id)
    if article_id is not None:
        await require_active(session, BudgetArticle, article_id)
    await lock_departments(session, [department_id])
    row = await _locked_expense(session, expense_id)
    if row.state is not ExpenseState.OPEN:
        raise wrong_state()
    if suggested and (row.department_id, row.article_id) != (department_id, article_id):
        raise wrong_state()
    row.state = ExpenseState.DEPARTMENT
    row.department_id = department_id
    row.article_id = article_id
    row.resolved_by_id = staff.user_id
    row.resolved_at = utc_now()
    await session.flush()
    await record_crossed(session, [department_id], await hotel_config(staff.tenant_id))
    logger.info(
        "budgets.expense_assigned", expense_id=str(row.id), department_id=str(department_id)
    )
    return row


async def assign_expense(
    staff: StaffContext, expense_id: uuid.UUID, data: AssignInput
) -> ExpenseRead:
    """«Отнести к подразделению»; «Запомнить» — названия из учёта этой строки в сопоставление."""
    async with session_scope() as session:
        await controller(session, staff)
        row = await _resolve(session, staff, expense_id, data.department_id, data.article_id)
        if data.remember:
            pairs = [(NameMapKind.DEPARTMENT, row.source_department, data.department_id)]
            if data.article_id is not None:
                pairs.append((NameMapKind.ARTICLE, row.source_article, data.article_id))
            for kind, name, target_id in pairs:
                if name:
                    await store_map(session, staff, kind, name, target_id)
        return read_expense(row)


async def confirm_expense(staff: StaffContext, expense_id: uuid.UUID) -> ExpenseRead:
    """«Подтвердить» подсказку сопоставления; подсказки нет — ERR-BUDGET-002."""
    async with session_scope() as session:
        await controller(session, staff)
        found = await session.get(ExpenseFact, expense_id)
        if found is None:
            raise not_found()
        if found.state is not ExpenseState.OPEN or found.department_id is None:
            raise wrong_state()
        return read_expense(
            await _resolve(
                session, staff, expense_id, found.department_id, found.article_id, suggested=True
            )
        )


async def dismiss_expense(staff: StaffContext, expense_id: uuid.UUID) -> ExpenseRead:
    """«Это не закупка»: строка уходит из «Сверки», в числа не входит."""
    async with session_scope() as session:
        await controller(session, staff)
        row = await _locked_expense(session, expense_id)
        if row.state is not ExpenseState.OPEN:
            raise wrong_state()
        row.state = ExpenseState.NOT_PURCHASE
        row.department_id = None
        row.article_id = None
        row.resolved_by_id = staff.user_id
        row.resolved_at = utc_now()
        await session.flush()
        logger.info("budgets.expense_dismissed", expense_id=str(row.id))
        return read_expense(row)


async def reopen_expense(staff: StaffContext, expense_id: uuid.UUID) -> ExpenseRead:
    """«Вернуть в сверку»: решение контролёра по оплате снято, строка снова ждёт — с подсказкой
    нынешнего сопоставления. Отнесённая уходит из «Оплачено» подразделения, поэтому блокировка
    и пороги (возврат поставщика с минусом расход увеличит) — как у решения."""
    async with session_scope() as session:
        await controller(session, staff)
        found = await session.get(ExpenseFact, expense_id)
        if found is None:
            raise not_found()
        before = found.state, found.department_id
        counted = found.department_id if found.state is ExpenseState.DEPARTMENT else None
        if counted is not None:
            await lock_departments(session, [counted])
        row = await _locked_expense(session, expense_id)
        if row.state not in _RESOLVED or (row.state, row.department_id) != before:
            raise wrong_state()
        maps = await name_maps(session)
        row.state = ExpenseState.OPEN
        row.department_id = maps[NameMapKind.DEPARTMENT].get(row.source_department)
        row.article_id = maps[NameMapKind.ARTICLE].get(row.source_article)
        row.resolved_by_id = None
        row.resolved_at = None
        await session.flush()
        if counted is not None:
            await record_crossed(session, [counted], await hotel_config(staff.tenant_id))
        logger.info("budgets.expense_reopened", expense_id=str(row.id))
        return read_expense(row)
