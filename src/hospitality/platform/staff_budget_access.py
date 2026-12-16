"""Доступ к бюджетам подразделений — отметка на членстве (spec 0093 §6).

Отметку `controller` (до трёх в отеле) и `viewer` ставит суперадмин по приказу отеля, как
хранителя архива записок (`staff_memo_archive`): менеджер назначил бы себя и поднял лимит.
Установка — PR 2 серии (экран суперадмина и журнал); здесь — чтение. Право проверяется по
базе на каждом действии: отключённый и стёртый сотрудник теряет его сразу, хотя отметка на
отозванном членстве остаётся. Уровень (`role_key`) прав на бюджет не даёт.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection

from sqlalchemy import ColumnElement, select

from hospitality.platform.models import (
    BudgetAccess,
    MembershipStatus,
    TenantMembership,
    User,
    UserStatus,
)
from hospitality.shared.db import platform_session_scope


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
