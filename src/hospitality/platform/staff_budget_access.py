"""Доступ к бюджетам подразделений — отметка на членстве (spec 0093 §6).

Отметку `controller` (до трёх в отеле, ERR-AUTH-023) и `viewer` ставит суперадмин по приказу
отеля, как доступ к табелю (канон `staff_timesheet_access.py`): менеджер назначил бы себя и
поднял лимит. Себе суперадмин её не ставит (ERR-AUTH-011), другому суперадмину тоже
(ERR-AUTH-013). Счёт контролёров — под блокировкой строки отеля, иначе два назначения разом
дали бы четвёртого. Отметка гасит живые ссылки нового пароля сотрудника, а новую ему выдаёт
только суперадмин (`staff_superadmin._holds_guarded_access`): иначе менеджер, выдавший
ссылку, вошёл бы контролёром. Каждая смена — строка журнала изменений (spec 0041) и
`SuperadminActed` основателю в той же транзакции.

Право проверяется по базе на каждом действии: отключённый и стёртый сотрудник теряет его
сразу, хотя отметка на отозванном членстве остаётся. Уровень (`role_key`) прав на бюджет не
даёт. В логах — id, без имён и логинов.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from typing import Final

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.platform.events import SuperadminActed, SuperadminActionKind
from hospitality.platform.models import (
    BudgetAccess,
    MembershipStatus,
    StaffAction,
    Tenant,
    TenantMembership,
    User,
    UserStatus,
)
from hospitality.platform.staff_actions import StaffActionRecord, StaffActor, record_staff_action
from hospitality.platform.staff_auth import ERR_AUTH_USER_NOT_FOUND
from hospitality.platform.staff_superadmin import (
    expire_member_resets,
    load_member_target,
    require_active_superadmin,
)
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.events import publish
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import tenant_context

logger = get_logger(module=__name__)

# Код каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_AUTH_BUDGET_CONTROLLERS_LIMIT: Final = "ERR-AUTH-023"
# Контролёров бюджета в отеле не больше (spec 0093 §6): каждый поднимает любой лимит.
MAX_BUDGET_CONTROLLERS: Final = 3


def _active_member(tenant_id: uuid.UUID) -> tuple[ColumnElement[bool], ...]:
    return (
        TenantMembership.tenant_id == tenant_id,
        TenantMembership.status == MembershipStatus.ACTIVE,
        User.status == UserStatus.ACTIVE,
    )


async def budget_access(user_id: uuid.UUID, tenant_id: uuid.UUID) -> BudgetAccess | None:
    """Отметка действующего сотрудника этого отеля; нет членства или отметки — None."""
    async with platform_session_scope() as session:
        return await session.scalar(
            select(TenantMembership.budget_access)
            .join(User, TenantMembership.user_id == User.id)
            .where(TenantMembership.user_id == user_id, *_active_member(tenant_id))
        )


async def active_member_ids(
    tenant_id: uuid.UUID, user_ids: Collection[uuid.UUID]
) -> frozenset[uuid.UUID]:
    """Кто из этих учёток — действующий сотрудник отеля: распорядителем ставят только его."""
    if not user_ids:
        return frozenset()
    async with platform_session_scope() as session:
        found = await session.scalars(
            select(TenantMembership.user_id)
            .join(User, TenantMembership.user_id == User.id)
            .where(TenantMembership.user_id.in_(set(user_ids)), *_active_member(tenant_id))
        )
        return frozenset(found)


async def active_controller_ids(
    tenant_id: uuid.UUID, user_ids: Collection[uuid.UUID]
) -> frozenset[uuid.UUID]:
    """Кто из этих учёток — действующий контролёр бюджета отеля (подпись превышения, §4)."""
    if not user_ids:
        return frozenset()
    async with platform_session_scope() as session:
        found = await session.scalars(
            select(TenantMembership.user_id)
            .join(User, TenantMembership.user_id == User.id)
            .where(
                TenantMembership.user_id.in_(set(user_ids)),
                TenantMembership.budget_access == BudgetAccess.CONTROLLER,
                *_active_member(tenant_id),
            )
        )
        return frozenset(found)


async def hotel_controller_ids(tenant_id: uuid.UUID) -> frozenset[uuid.UUID]:
    """Все действующие контролёры бюджета отеля — кого зовут пороги и превышение (§5)."""
    async with platform_session_scope() as session:
        found = await session.scalars(
            select(TenantMembership.user_id)
            .join(User, TenantMembership.user_id == User.id)
            .where(
                TenantMembership.budget_access == BudgetAccess.CONTROLLER,
                *_active_member(tenant_id),
            )
        )
        return frozenset(found)


async def set_budget_access(
    user_id: uuid.UUID,
    tenant_id: uuid.UUID,
    *,
    access: BudgetAccess | None,
    actor: StaffActor,
) -> bool:
    """Поставить, сменить или снять (`None`) отметку доступа к бюджетам (spec 0093 §6).

    `actor` — суперадмин (иначе ERR-AUTH-003). Ставят действующему сотруднику любого уровня;
    снять можно и с отключённого. Идемпотентна: то же самое — не операция (False)."""
    with tenant_context(tenant_id):
        async with session_scope() as session:
            await require_active_superadmin(session, actor.user_id)
            await session.execute(
                select(Tenant.id).where(Tenant.id == tenant_id).with_for_update(key_share=True)
            )
            user, membership = await load_member_target(session, user_id, tenant_id, actor.user_id)
            before = membership.budget_access
            if before is access:
                return False
            if access is not None:
                _require_active(user, membership)
                if access is BudgetAccess.CONTROLLER:
                    await _require_controller_place(session, tenant_id)
                if before is None:
                    await expire_member_resets(session, user_id)
            membership.budget_access = access
            granted = access is not None
            record_staff_action(
                session,
                actor,
                StaffActionRecord(
                    action=StaffAction.BUDGET_ACCESS_SET
                    if granted
                    else StaffAction.BUDGET_ACCESS_REMOVED
                ),
            )
            await publish(
                session,
                SuperadminActed(
                    kind=SuperadminActionKind.BUDGET_ACCESS_SET
                    if granted
                    else SuperadminActionKind.BUDGET_ACCESS_REMOVED,
                    occurred_at=utc_now(),
                    actor_user_id=actor.user_id,
                    target_user_id=user_id,
                    target_role=membership.role_key,
                ),
            )
    logger.info(
        "staff.budget_access_changed",
        user_id=str(user_id),
        tenant_id=str(tenant_id),
        access=access.value if access is not None else None,
        actor_user_id=str(actor.user_id),
    )
    return True


def _require_active(user: User, membership: TenantMembership) -> None:
    if user.status is not UserStatus.ACTIVE or membership.status is not MembershipStatus.ACTIVE:
        raise AppError(
            code=ERR_AUTH_USER_NOT_FOUND,
            message=f"User {user.id} is not an active member of this hotel",
            status_code=404,
        )


async def _require_controller_place(session: AsyncSession, tenant_id: uuid.UUID) -> None:
    controllers = await session.scalar(
        select(func.count())
        .select_from(TenantMembership)
        .join(User, TenantMembership.user_id == User.id)
        .where(
            TenantMembership.budget_access == BudgetAccess.CONTROLLER,
            *_active_member(tenant_id),
        )
    )
    if (controllers or 0) >= MAX_BUDGET_CONTROLLERS:
        raise AppError(
            code=ERR_AUTH_BUDGET_CONTROLLERS_LIMIT,
            message=f"The hotel already has {MAX_BUDGET_CONTROLLERS} budget controllers",
            status_code=409,
        )
