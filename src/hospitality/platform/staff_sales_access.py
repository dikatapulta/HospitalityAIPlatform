"""Записать отметку доступа к «Продажам» сотруднику (spec 0098 §9, #1512).

Значение отметки и права по ней — `sales_access.py`; здесь только запись на членство, канон
`staff_memo_stages.py`. Отметка даёт права в разделе, поэтому суперадмину её не ставят: его
учётку из кабинета не меняет никто (spec 0044 §2). Себе менеджер ставить может — отметка не
открывает ничего сверх раздела, а менеджер отеля и так решает, кто в нём работает.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select

from hospitality.platform.models import MembershipStatus, TenantMembership, User, UserStatus
from hospitality.platform.sales_access import SalesAccess, SalesDepartment, SalesPermission
from hospitality.platform.staff_auth import ERR_AUTH_USER_NOT_FOUND
from hospitality.platform.staff_team import ERR_AUTH_SUPERADMIN_TARGET
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


async def load_member_sales_access(user_id: uuid.UUID, tenant_id: uuid.UUID) -> SalesAccess | None:
    """Отметка действующего сотрудника ЭТОГО отеля; None — нет активного членства или учётка
    погашена. Нужна модулю `sales`, чтобы менеджером запроса не стал человек вне отдела."""
    async with platform_session_scope() as session:
        marks = await session.scalar(
            select(TenantMembership.sales_access)
            .join(User, TenantMembership.user_id == User.id)
            .where(
                TenantMembership.user_id == user_id,
                TenantMembership.tenant_id == tenant_id,
                TenantMembership.status == MembershipStatus.ACTIVE,
                User.status == UserStatus.ACTIVE,
            )
        )
    return None if marks is None else SalesAccess.from_marks(marks)


async def list_price_approvers(
    tenant_id: uuid.UUID, department: SalesDepartment
) -> list[uuid.UUID]:
    """Действующие сотрудники ЭТОГО отеля с полномочием «утверждать цену» в отделе по своей
    отметке (spec 0106 §4, spec 0108 §3): модулю `sales` нужно знать, есть ли у автора версии
    второй утверждающий."""
    async with platform_session_scope() as session:
        rows = await session.execute(
            select(TenantMembership.user_id, TenantMembership.sales_access)
            .join(User, TenantMembership.user_id == User.id)
            .where(
                TenantMembership.tenant_id == tenant_id,
                TenantMembership.status == MembershipStatus.ACTIVE,
                User.status == UserStatus.ACTIVE,
            )
        )
        return sorted(
            user_id
            for user_id, marks in rows
            if SalesAccess.from_marks(marks).has(SalesPermission.APPROVE_PRICE, department)
        )


async def list_member_sales_access(tenant_id: uuid.UUID) -> dict[uuid.UUID, SalesAccess]:
    """Отметки действующих сотрудников ЭТОГО отеля. Кого здесь нет — снят, отключён или стёрт:
    модуль `sales` отпускает его запросы в «Без ответственного» (spec 0108 §4)."""
    async with platform_session_scope() as session:
        rows = await session.execute(
            select(TenantMembership.user_id, TenantMembership.sales_access)
            .join(User, TenantMembership.user_id == User.id)
            .where(
                TenantMembership.tenant_id == tenant_id,
                TenantMembership.status == MembershipStatus.ACTIVE,
                User.status == UserStatus.ACTIVE,
            )
        )
        return {user_id: SalesAccess.from_marks(marks) for user_id, marks in rows}


async def set_member_sales_access(
    user_id: uuid.UUID,
    tenant_id: uuid.UUID,
    access: SalesAccess,
    *,
    actor_user_id: uuid.UUID,
) -> None:
    """Записать отметку сотрудника в ЭТОМ отеле целиком; `SalesAccess()` — снять. Идемпотентна;
    действует со следующего запроса сотрудника, как смена уровня. Данные раздела снятие не
    трогает — запросы, которые человек вёл, остаются отделу.

    «Нет такого» и «не в моём отеле» — один ответ ERR-AUTH-008 (канон
    `staff_team._member_not_found`); суперадмин — ERR-AUTH-013."""
    wanted = access.marks()
    async with platform_session_scope() as session:
        row = (
            await session.execute(
                select(TenantMembership, User.is_platform_admin)
                .join(User, TenantMembership.user_id == User.id)
                .where(
                    TenantMembership.user_id == user_id,
                    TenantMembership.tenant_id == tenant_id,
                    TenantMembership.status == MembershipStatus.ACTIVE,
                )
            )
        ).one_or_none()
        if row is None:
            raise AppError(
                code=ERR_AUTH_USER_NOT_FOUND,
                message=f"User {user_id} is not an active member of this hotel",
                status_code=404,
            )
        membership, is_platform_admin = row
        if is_platform_admin:
            raise AppError(
                code=ERR_AUTH_SUPERADMIN_TARGET,
                message="The superadmin account is changed only by a server command",
                status_code=409,
            )
        previous = list(membership.sales_access)
        if previous == wanted:
            return
        membership.sales_access = wanted
    logger.info(
        "staff.member_sales_access_changed",
        user_id=str(user_id),
        tenant_id=str(tenant_id),
        previous_sales_access=previous,
        sales_access=wanted,
        actor_user_id=str(actor_user_id),
    )
