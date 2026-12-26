"""«Названия из учёта» (spec 0093 §7) — только контролёр: как подразделения и статьи бюджета
названы в выгрузке оплат.

Сопоставление — данные тенанта (NG-7): пара «вид, название» одна; новая пара или правка сразу
ставит подсказку оплатам, ещё ждущим сверки, снятая — убирает её. Решение по оплате подсказка не
меняет: в «Оплачено» строка входит после «Подтвердить» (`reconcile.py`).
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Final

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.budgets.access import BudgetViewer, load_viewer, not_found, wrong_state
from hospitality.modules.budgets.models import (
    BudgetArticle,
    Department,
    ExpenseFact,
    ExpenseNameMap,
    ExpenseState,
    NameMapKind,
)
from hospitality.modules.budgets.schemas import NameMapInput, NameMapRead, NameMaps
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

_SOURCE_COLUMN: Final = {
    NameMapKind.DEPARTMENT: ExpenseFact.source_department,
    NameMapKind.ARTICLE: ExpenseFact.source_article,
}
_TARGET_COLUMN: Final = {
    NameMapKind.DEPARTMENT: ExpenseFact.department_id,
    NameMapKind.ARTICLE: ExpenseFact.article_id,
}


async def controller(session: AsyncSession, staff: StaffContext) -> BudgetViewer:
    viewer = await load_viewer(session, staff)
    viewer.require_controller()
    return viewer


async def require_active(
    session: AsyncSession, model: type[Department] | type[BudgetArticle], row_id: uuid.UUID
) -> None:
    found: Department | BudgetArticle | None = await session.get(model, row_id)
    if found is None:
        raise not_found()
    if not found.is_active:
        raise wrong_state()


async def store_map(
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
        await controller(session, staff)
        model = Department if data.kind is NameMapKind.DEPARTMENT else BudgetArticle
        await require_active(session, model, data.target_id)
        map_id = await store_map(session, staff, data.kind, name, data.target_id)
    return NameMapRead(id=map_id, kind=data.kind, source_name=name, target_id=data.target_id)


async def delete_name_map(staff: StaffContext, map_id: uuid.UUID) -> None:
    """Убрать пару; подсказка, которую она поставила ждущим сверки, снимается."""
    async with session_scope() as session:
        await controller(session, staff)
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
        await controller(session, staff)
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
