"""«К оплате» (spec 0093 §7): одобренные закупки, оплаченные не полностью, — бухгалтерии.

Бухгалтер вписывает номер записки в назначение платежа: по нему оплата вернётся к закупке
(`expenses.py`). «Осталось» — сумма минус привязанные оплаты; оплаченная полностью закрывается
сама при загрузке, завершённую убирает «Закупка завершена». Период не важен: долг прошлого
месяца — тоже долг.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.budgets.access import BudgetViewer, load_viewer
from hospitality.modules.budgets.models import Purchase, PurchaseState
from hospitality.modules.budgets.numbers import ZERO, paid_by_purchase
from hospitality.modules.budgets.purchases import read_purchase
from hospitality.modules.budgets.schemas import ToPayRow
from hospitality.shared.db import session_scope

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext


async def load_to_pay(session: AsyncSession, viewer: BudgetViewer) -> list[ToPayRow]:
    """Строки видимых подразделений, давно одобренные сверху."""
    rows = [
        row
        for row in await session.scalars(
            select(Purchase)
            .where(Purchase.state == PurchaseState.APPROVED)
            .order_by(Purchase.approved_at, Purchase.created_at, Purchase.id)
        )
        if viewer.can_view(row.department_id)
    ]
    paid = await paid_by_purchase(session, [row.id for row in rows])
    return [
        ToPayRow(
            purchase_id=row.id,
            memo_number=row.memo_number,
            approved_at=row.approved_at or row.updated_at,
            department_id=row.department_id,
            article_id=row.article_id,
            description=read_purchase(row).description,
            amount=row.amount,
            remaining=row.amount - paid.get(row.id, ZERO),
        )
        for row in rows
        if row.amount - paid.get(row.id, ZERO) > 0
    ]


async def list_to_pay(staff: StaffContext) -> list[ToPayRow]:
    """«К оплате» сотруднику: контролёру и наблюдателю — весь отель, распорядителю — своё."""
    async with session_scope() as session:
        return await load_to_pay(session, await load_viewer(session, staff))
