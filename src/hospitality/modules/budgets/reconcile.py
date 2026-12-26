"""«Сверка» и «Названия из учёта» (spec 0093 §7) — только контролёр.

Строки «Сверки»:

- **оплаты без записки** (`open`): «Отнести к подразделению» (`assign_expense`, с отметкой
  «Запомнить» — названия из учёта встают в сопоставление), «Подтвердить» подсказку сопоставления
  (`confirm_expense`), «Это не закупка» (`dismiss_expense`). В «Оплачено» строка входит только
  после решения человека: ошибка сопоставления не уходит в числа молча;
- **одобрено, но не оплачено дольше `UNPAID_AFTER`** — одобренная закупка с остатком к оплате;
- **сумма оплаты отличается от записки** — оплачено больше суммы, или закупка завершена,
  а оплачено меньше, или деньги ушли, а записку потом не одобрили (`released`): в числа
  подразделения такая оплата не входит, поэтому её видит контролёр.

Решение по оплате меняет числа подразделения: оно берёт строку подразделения под блокировку
(тот же порядок, что у загрузки: подразделение, потом строка оплаты) и отмечает пройденные пороги
(§5). Сопоставление — данные тенанта (NG-7): пара «вид, название» одна; новая пара или правка
сразу ставит подсказку оплатам, ещё ждущим сверки.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Final

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.budgets.access import BudgetViewer, load_viewer, not_found, wrong_state
from hospitality.modules.budgets.alerts import record_crossed
from hospitality.modules.budgets.expenses import lock_departments, read_expense
from hospitality.modules.budgets.models import (
    BudgetArticle,
    Department,
    ExpenseFact,
    ExpenseNameMap,
    ExpenseState,
    NameMapKind,
    Purchase,
    PurchaseState,
)
from hospitality.modules.budgets.numbers import ZERO, paid_by_purchase
from hospitality.modules.budgets.periods import hotel_config
from hospitality.modules.budgets.purchases import read_purchase
from hospitality.modules.budgets.schemas import (
    AssignInput,
    ExpenseRead,
    NameMapInput,
    NameMapRead,
    NameMaps,
    PurchaseGap,
    Reconciliation,
)
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

UNPAID_AFTER: Final = timedelta(days=30)
_SOURCE_COLUMN: Final = {
    NameMapKind.DEPARTMENT: ExpenseFact.source_department,
    NameMapKind.ARTICLE: ExpenseFact.source_article,
}
_TARGET_COLUMN: Final = {
    NameMapKind.DEPARTMENT: ExpenseFact.department_id,
    NameMapKind.ARTICLE: ExpenseFact.article_id,
}


async def _controller(session: AsyncSession, staff: StaffContext) -> BudgetViewer:
    viewer = await load_viewer(session, staff)
    viewer.require_controller()
    return viewer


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
        await _controller(session, staff)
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
        return Reconciliation(
            unassigned=tuple(read_expense(row) for row in unassigned),
            approved_unpaid=tuple(unpaid),
            amount_mismatch=tuple(mismatch),
        )


async def _active(
    session: AsyncSession, model: type[Department] | type[BudgetArticle], row_id: uuid.UUID
) -> None:
    found: Department | BudgetArticle | None = await session.get(model, row_id)
    if found is None:
        raise not_found()
    if not found.is_active:
        raise wrong_state()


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
    await _active(session, Department, department_id)
    if article_id is not None:
        await _active(session, BudgetArticle, article_id)
    await lock_departments(session, [department_id])
    row = await session.scalar(
        select(ExpenseFact).where(ExpenseFact.id == expense_id).with_for_update()
    )
    if row is None:
        raise not_found()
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
        await _controller(session, staff)
        row = await _resolve(session, staff, expense_id, data.department_id, data.article_id)
        if data.remember:
            pairs = [(NameMapKind.DEPARTMENT, row.source_department, data.department_id)]
            if data.article_id is not None:
                pairs.append((NameMapKind.ARTICLE, row.source_article, data.article_id))
            for kind, name, target_id in pairs:
                if name:
                    await _store_map(session, staff, kind, name, target_id)
        return read_expense(row)


async def confirm_expense(staff: StaffContext, expense_id: uuid.UUID) -> ExpenseRead:
    """«Подтвердить» подсказку сопоставления; подсказки нет — ERR-BUDGET-002."""
    async with session_scope() as session:
        await _controller(session, staff)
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
        await _controller(session, staff)
        row = await session.scalar(
            select(ExpenseFact).where(ExpenseFact.id == expense_id).with_for_update()
        )
        if row is None:
            raise not_found()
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


async def _store_map(
    session: AsyncSession,
    staff: StaffContext,
    kind: NameMapKind,
    name: str,
    target_id: uuid.UUID,
) -> uuid.UUID:
    """Пара «вид, название» — новая или с новой целью; подсказка оплатам, ждущим сверки."""
    target = (
        {"department_id": target_id, "article_id": None}
        if kind is NameMapKind.DEPARTMENT
        else {"department_id": None, "article_id": target_id}
    )
    stored = await session.execute(
        insert(ExpenseNameMap)
        .values(
            id=uuid.uuid4(),
            tenant_id=current_tenant_id(),
            kind=kind,
            source_name=name,
            created_by_id=staff.user_id,
            created_at=utc_now(),
            **target,
        )
        .on_conflict_do_update(
            index_elements=["tenant_id", "kind", "source_name"],
            set_={**target, "created_by_id": staff.user_id, "created_at": utc_now()},
        )
        .returning(ExpenseNameMap.id)
    )
    map_id = stored.scalar_one()
    await session.execute(
        update(ExpenseFact)
        .where(ExpenseFact.state == ExpenseState.OPEN, _SOURCE_COLUMN[kind] == name)
        .values({_TARGET_COLUMN[kind]: target_id})
    )
    logger.info("budgets.name_mapped", kind=kind.value, target_id=str(target_id))
    return map_id


def _map_target(row: ExpenseNameMap) -> uuid.UUID:
    """Цель пары; у строки она одна — CHECK `one_target`."""
    target = row.department_id if row.kind is NameMapKind.DEPARTMENT else row.article_id
    if target is None:
        raise RuntimeError("expense_name_maps row without target")
    return target


async def set_name_map(staff: StaffContext, data: NameMapInput) -> NameMapRead:
    """Строка «Названий из учёта»: цель — действующее подразделение или статья."""
    name = " ".join(data.source_name.split())
    async with session_scope() as session:
        await _controller(session, staff)
        model = Department if data.kind is NameMapKind.DEPARTMENT else BudgetArticle
        await _active(session, model, data.target_id)
        map_id = await _store_map(session, staff, data.kind, name, data.target_id)
    return NameMapRead(id=map_id, kind=data.kind, source_name=name, target_id=data.target_id)


async def delete_name_map(staff: StaffContext, map_id: uuid.UUID) -> None:
    """Убрать пару; подсказка, которую она поставила ждущим сверки, снимается."""
    async with session_scope() as session:
        await _controller(session, staff)
        row = await session.get(ExpenseNameMap, map_id)
        if row is None:
            raise not_found()
        target_id = _map_target(row)
        await session.execute(delete(ExpenseNameMap).where(ExpenseNameMap.id == map_id))
        await session.execute(
            update(ExpenseFact)
            .where(
                ExpenseFact.state == ExpenseState.OPEN,
                _SOURCE_COLUMN[row.kind] == row.source_name,
                _TARGET_COLUMN[row.kind] == target_id,
            )
            .values({_TARGET_COLUMN[row.kind]: None})
        )
        logger.info("budgets.name_unmapped", kind=row.kind.value)


async def list_name_maps(staff: StaffContext) -> NameMaps:
    """Блок «Названия из учёта»: пары по алфавиту и названия, встреченные в «Сверке» без пары."""
    async with session_scope() as session:
        await _controller(session, staff)
        rows = await session.scalars(
            select(ExpenseNameMap).order_by(ExpenseNameMap.kind, ExpenseNameMap.source_name)
        )
        maps = tuple(
            NameMapRead(
                id=row.id,
                kind=row.kind,
                source_name=row.source_name,
                target_id=_map_target(row),
            )
            for row in rows
        )
        unmapped: dict[NameMapKind, tuple[str, ...]] = {}
        for kind in NameMapKind:
            source = _SOURCE_COLUMN[kind]
            names = await session.scalars(
                select(source)
                .where(
                    ExpenseFact.state == ExpenseState.OPEN,
                    source != "",
                    _TARGET_COLUMN[kind].is_(None),
                )
                .group_by(source)
                .order_by(func.min(ExpenseFact.paid_on), source)
            )
            unmapped[kind] = tuple(names)
        return NameMaps(
            maps=maps,
            unmapped_departments=unmapped[NameMapKind.DEPARTMENT],
            unmapped_articles=unmapped[NameMapKind.ARTICLE],
        )
