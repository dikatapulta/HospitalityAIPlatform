"""Планы менеджеров на месяц (spec 0098 §8, #1514): ставит руководитель с `settings`
(spec 0108 §3), правка — новая строка, в силе последняя. План — данные работника (ПД): в логах
id и месяц, без суммы; читает его руководитель и обзор отдела.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import acting, require, sales_config
from hospitality.modules.sales.schemas import SalesActor
from hospitality.modules.sales.task_models import SalesTarget
from hospitality.modules.sales.task_schemas import TargetRead, TargetSet
from hospitality.platform.sales_access import SalesDepartment, SalesPermission
from hospitality.platform.staff_sales_access import list_member_sales_access
from hospitality.shared.db import session_scope
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)


async def set_target(actor: SalesActor, data: TargetSet) -> TargetRead:
    """«План на месяц»: сотруднику, который ведёт отдел; 0 — плана нет."""
    await sales_config(actor)
    behalf = require(actor, SalesPermission.SETTINGS, data.department)
    access = await list_member_sales_access(current_tenant_id())
    member = access.get(data.user_id)
    if member is None or not member.can_edit(data.department):
        raise AppError(
            code=VALIDATION_ERROR_CODE,
            message="Plan owner does not work in this department",
            status_code=422,
        )
    async with session_scope() as session:
        row = SalesTarget(
            user_id=data.user_id,
            department=data.department,
            month=data.month,
            amount=data.amount,
            created_by_user_id=actor.user_id,
            on_behalf_of_user_id=behalf,
        )
        session.add(row)
        await session.flush()
        read = TargetRead.model_validate(row)
    logger.info(
        "sales.target_set",
        user_id=str(data.user_id),
        month=data.month.isoformat(),
        **acting(actor, data.department),
    )
    return read


async def month_targets(
    session: AsyncSession, department: SalesDepartment, month: date
) -> dict[uuid.UUID, Decimal]:
    """План в силе — последняя строка сотрудника за месяц отдела."""
    rows = await session.execute(
        select(SalesTarget.user_id, SalesTarget.amount)
        .where(SalesTarget.department == department, SalesTarget.month == month)
        .order_by(SalesTarget.created_at, SalesTarget.id)
    )
    return {user_id: amount for user_id, amount in rows}  # позже записанная строка перекрывает


async def list_targets(
    actor: SalesActor, department: SalesDepartment, month: date
) -> dict[uuid.UUID, Decimal]:
    """Планы отдела на месяц для формы «План на месяц» — тому, кто их ставит."""
    await sales_config(actor)
    require(actor, SalesPermission.SETTINGS, department)
    async with session_scope() as session:
        return await month_targets(session, department, month.replace(day=1))
