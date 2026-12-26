"""Закупка глазами своей записки (spec 0093 §4, §8): поля черновика, копия «на основе»,
полоса бюджета подписанту и сверка воркера.

Модуль записок отсюда не импортируется (ADR-027 §3): что записка существует, кто её
подписант и чем она закончилась, говорит кабинет. Права здесь — только на бюджет.

«Страховка» (§4): проход воркера берёт незакрытые закупки (`open_purchases`), кабинет
сверяет их со статусами записок, и разошедшуюся закупку правит `settle_purchase` — под
блокировкой записки, поэтому с идущим действием не спорит. Закупку, чью записку удалил срок
хранения, освобождает `release_orphans`: исхода у неё уже не будет.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.budgets.access import load_viewer
from hospitality.modules.budgets.models import BudgetArticle, Department, Purchase, PurchaseState
from hospitality.modules.budgets.numbers import (
    SPENT_STATES,
    ZERO,
    compute_numbers,
    paid_by_purchase,
    purchase_split,
)
from hospitality.modules.budgets.periods import budget_scope, hotel_config
from hospitality.modules.budgets.purchases import (
    OPEN_STATES,
    MemoOutcome,
    create_purchase,
    locked_purchase,
    move_by_outcome,
    read_purchase,
)
from hospitality.modules.budgets.schemas import (
    OpenPurchase,
    PurchaseBudget,
    PurchaseInput,
    PurchaseRead,
)
from hospitality.shared.db import session_scope
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)


async def has_purchase(session: AsyncSession, memo_id: uuid.UUID) -> bool:
    """Есть ли у записки закупка: её текст правит только форма закупки."""
    found = await session.scalar(select(Purchase.id).where(Purchase.memo_id == memo_id))
    return found is not None


async def own_purchase(staff: StaffContext, memo_id: uuid.UUID) -> PurchaseRead | None:
    """Закупка своей записки — форме правки; не закупка или чужая — None."""
    async with session_scope() as session:
        row = await session.scalar(
            select(Purchase).where(Purchase.memo_id == memo_id, Purchase.author_id == staff.user_id)
        )
        return None if row is None else read_purchase(row)


async def copy_purchase(
    session: AsyncSession, staff: StaffContext, source_memo_id: uuid.UUID, memo_id: uuid.UUID
) -> PurchaseRead | None:
    """«Создать новую на основе этой» переносит и поля закупки (§4 п. 4) — новой строкой в
    `draft`; выключенная с тех пор статья не переносится. Не закупка, автор больше не
    распорядитель или подразделение выключено — None: черновик записки остаётся без закупки,
    отправить его «О закупке» не даст кабинет."""
    source = await session.scalar(select(Purchase).where(Purchase.memo_id == source_memo_id))
    if source is None:
        return None
    department = await session.get(Department, source.department_id)
    viewer = await load_viewer(session, staff)
    if department is None or not department.is_active or department.id not in viewer.owned:
        return None
    article = (
        await session.get(BudgetArticle, source.article_id)
        if source.article_id is not None
        else None
    )
    return await create_purchase(
        session,
        staff,
        memo_id,
        PurchaseInput(
            department_id=source.department_id,
            article_id=article.id if article is not None and article.is_active else None,
            amount=source.amount,
            description=read_purchase(source).description,
        ),
    )


async def purchase_budget(
    staff: StaffContext, memo_id: uuid.UUID, *, as_signer: bool
) -> PurchaseBudget | None:
    """Полоса бюджета этой закупки (§6, §8). `as_signer` — кабинет узнал его в листе записки:
    подписант видит полосу и без прав на бюджеты; остальным — по правам на подразделение.
    Период — закупки: её отправили в нём, и лимит занят в нём же."""
    async with session_scope() as session:
        row = await session.scalar(select(Purchase).where(Purchase.memo_id == memo_id))
        if row is None or row.period_start is None:
            return None
        if not as_signer:
            viewer = await load_viewer(session, staff)
            if not viewer.can_view(row.department_id):
                return None
        department = await session.get_one(Department, row.department_id)
        config = await hotel_config(row.tenant_id)
        scope = budget_scope(row.period_start, config.budgets)
        numbers = (await compute_numbers(session, [row.department_id], scope))[row.department_id]
        own = ZERO
        if row.state in SPENT_STATES:
            paid = (await paid_by_purchase(session, [row.id])).get(row.id, ZERO)
            own = sum(purchase_split(row.state, row.amount, paid), ZERO)
        return PurchaseBudget(
            department_name=department.name,
            period_start=row.period_start,
            state=row.state,
            amount=row.amount,
            limit=numbers.limit,
            committed=numbers.committed + numbers.paid - own,
            free=numbers.free + own - row.amount,
        )


async def open_purchases(session: AsyncSession) -> list[OpenPurchase]:
    """Незакрытые закупки отеля — сверке воркера."""
    rows = await session.execute(
        select(Purchase.id, Purchase.memo_id, Purchase.state).where(Purchase.state.in_(OPEN_STATES))
    )
    return [OpenPurchase(id=row_id, memo_id=memo, state=state) for row_id, memo, state in rows]


async def settle_purchase(session: AsyncSession, memo_id: uuid.UUID, outcome: MemoOutcome) -> bool:
    """Довести закупку до исхода её записки. True — расходились; False — пока ждали
    блокировку, действие записки само её перевело."""
    row = await locked_purchase(session, memo_id)
    if row is None:
        return False
    before = row.state
    if not move_by_outcome(row, outcome):
        return False
    await session.flush()
    logger.warning(
        "budgets.purchase_out_of_sync",
        purchase_id=str(row.id),
        state=before.value,
        outcome=outcome.value,
        settled=True,
    )
    return True


async def release_orphans(session: AsyncSession) -> int:
    """Освободить незакрытые закупки без записки (§4): её удалил срок хранения."""
    rows = (
        await session.scalars(
            select(Purchase)
            .where(Purchase.memo_id.is_(None), Purchase.state.in_(OPEN_STATES))
            .with_for_update(skip_locked=True)
        )
    ).all()
    for row in rows:
        if row.state is PurchaseState.PENDING:
            logger.warning(
                "budgets.purchase_out_of_sync",
                purchase_id=str(row.id),
                state=row.state.value,
                outcome="memo_deleted",
                settled=True,
            )
        move_by_outcome(row, MemoOutcome.NOT_APPROVED)
    await session.flush()
    return len(rows)
