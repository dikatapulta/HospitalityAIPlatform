"""Журнал лимитов (spec 0093 §3, §4 п. 1, §9) — только вставка.

Контролёр задаёт лимит подразделению на период строкой журнала; ошибку исправляет новая
строка с обратным знаком — правки и удаления у журнала нет ни здесь, ни в `api.py`. Перенос
между подразделениями — пара строк `transfer` с общим `transfer_id` и основанием: в сумме ноль.
Дата периода приводится к его первому дню по виду периода отеля. Основание — шифртекст.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.budgets.access import load_viewer, not_found, wrong_state
from hospitality.modules.budgets.models import AllocationKind, BudgetAllocation, Department
from hospitality.modules.budgets.periods import hotel_config, period_start
from hospitality.modules.budgets.schemas import AllocationRead, LimitInput, TransferInput
from hospitality.platform.field_encryption import decrypt_field, encrypt_field, field_aad
from hospitality.shared.db import session_scope
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from datetime import date
    from decimal import Decimal

    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

_TABLE = "budget_allocations"
_REASON = "reason_ciphertext"


async def _active_department(session: AsyncSession, department_id: uuid.UUID) -> Department:
    department = await session.get(Department, department_id)
    if department is None:
        raise not_found()
    if not department.is_active:
        raise wrong_state()
    return department


def _row(
    staff: StaffContext,
    department_id: uuid.UUID,
    period: date,
    amount: Decimal,
    reason: str,
    transfer_id: uuid.UUID | None = None,
) -> BudgetAllocation:
    row_id = uuid.uuid4()
    return BudgetAllocation(
        id=row_id,
        department_id=department_id,
        period_start=period,
        amount=amount,
        kind=AllocationKind.TRANSFER if transfer_id else AllocationKind.LIMIT,
        transfer_id=transfer_id,
        reason_ciphertext=encrypt_field(
            reason, field_aad(staff.tenant_id, _TABLE, row_id, _REASON)
        ),
        created_by_id=staff.user_id,
    )


def _read(row: BudgetAllocation) -> AllocationRead:
    return AllocationRead(
        id=row.id,
        department_id=row.department_id,
        period_start=row.period_start,
        amount=row.amount,
        kind=row.kind,
        transfer_id=row.transfer_id,
        reason=decrypt_field(
            row.reason_ciphertext, field_aad(row.tenant_id, _TABLE, row.id, _REASON)
        ),
        created_by_id=row.created_by_id,
        created_at=row.created_at,
    )


async def add_limit(staff: StaffContext, data: LimitInput) -> AllocationRead:
    """«Задать лимит» (§8): строка журнала подразделению на период."""
    config = await hotel_config(staff.tenant_id)
    period = period_start(data.period, config.budgets.period)
    async with session_scope() as session:
        (await load_viewer(session, staff)).require_controller()
        await _active_department(session, data.department_id)
        row = _row(staff, data.department_id, period, data.amount, data.reason)
        session.add(row)
        await session.flush()
        await session.refresh(row)
        logger.info(
            "budgets.limit_added", allocation_id=str(row.id), department_id=str(row.department_id)
        )
        return _read(row)


async def transfer(
    staff: StaffContext, data: TransferInput
) -> tuple[AllocationRead, AllocationRead]:
    """«Перенести между подразделениями» (§9): минус у одного, плюс у другого, одним
    `transfer_id`. Свободного остатка у отдающего код не требует — решает контролёр (P-9)."""
    if data.from_department_id == data.to_department_id:
        raise AppError(
            code=VALIDATION_ERROR_CODE,
            message="Переносят между разными подразделениями.",
            status_code=422,
        )
    config = await hotel_config(staff.tenant_id)
    period = period_start(data.period, config.budgets.period)
    transfer_id = uuid.uuid4()
    async with session_scope() as session:
        (await load_viewer(session, staff)).require_controller()
        await _active_department(session, data.from_department_id)
        await _active_department(session, data.to_department_id)
        given = _row(staff, data.from_department_id, period, -data.amount, data.reason, transfer_id)
        taken = _row(staff, data.to_department_id, period, data.amount, data.reason, transfer_id)
        session.add_all([given, taken])
        await session.flush()
        await session.refresh(given)
        await session.refresh(taken)
        logger.info(
            "budgets.transfer_added",
            transfer_id=str(transfer_id),
            from_department_id=str(data.from_department_id),
            to_department_id=str(data.to_department_id),
        )
        return _read(given), _read(taken)


async def list_allocations(
    staff: StaffContext, *, department_id: uuid.UUID | None = None
) -> list[AllocationRead]:
    """Журнал лимитов видимых подразделений, новые сверху (§8: «История — в журнале»)."""
    async with session_scope() as session:
        viewer = await load_viewer(session, staff)
        if department_id is not None:
            viewer.require_view(department_id)
        query = select(BudgetAllocation).order_by(
            BudgetAllocation.created_at.desc(), BudgetAllocation.amount
        )
        if department_id is not None:
            query = query.where(BudgetAllocation.department_id == department_id)
        rows = (await session.scalars(query)).all()
        return [_read(row) for row in rows if viewer.can_view(row.department_id)]
