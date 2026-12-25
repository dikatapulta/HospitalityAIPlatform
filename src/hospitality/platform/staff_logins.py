"""Входы персонала отеля в кабинет за окно времени — число «пульса пользы» (spec 0035 §8.1).

Вход — новая сессия кабинета (`staff_sessions`): её рождает вход по логину и паролю
(`staff_auth.login`), продление и разблокировка — нет. Сессия принадлежит User,
а не отелю (ADR-008 §1), поэтому отель находится по членству; суперадмин не персонал
отеля и в счёт не идёт, хотя членство в демо-отеле у него может быть.

Здесь же — действующие учётки персонала отеля: счётчик ведомости подписки (spec 0097 §2.1), и
кто из сотрудников сам действовал в кабинете с заданного времени (spec 0114 §8).

Таблицы — платформенные, вне RLS (ADR-008 §6): тенант задаёт аргумент, а не контекст.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from datetime import datetime
from typing import NamedTuple

from sqlalchemy import distinct, func, select

from hospitality.platform.models import (
    MembershipStatus,
    StaffSession,
    TenantMembership,
    User,
    UserStatus,
)
from hospitality.shared.db import platform_session_scope


class StaffLogins(NamedTuple):
    """Входы за окно: сколько раз и сколько разных сотрудников."""

    logins: int
    people: int


async def count_staff_logins(
    tenant_id: uuid.UUID, *, created_after: datetime, created_before: datetime
) -> StaffLogins:
    """Входы сотрудников отеля в полуоткрытом окне `[created_after, created_before)`.

    Границы — от вызывающего (канон `count_escalations`): сутки отеля считает тот, кто
    показывает число. Членство не фильтруется по статусу: отключённый сегодня вошёл
    вчера, и вход был.
    """
    async with platform_session_scope() as session:
        row = (
            await session.execute(
                select(func.count(StaffSession.id), func.count(distinct(StaffSession.user_id)))
                .join(TenantMembership, TenantMembership.user_id == StaffSession.user_id)
                .join(User, User.id == StaffSession.user_id)
                .where(
                    TenantMembership.tenant_id == tenant_id,
                    User.is_platform_admin.is_(False),
                    StaffSession.created_at >= created_after,
                    StaffSession.created_at < created_before,
                )
            )
        ).one()
    return StaffLogins(logins=int(row[0]), people=int(row[1]))


async def staff_acted_since(user_ids: Collection[uuid.UUID], since: datetime) -> set[uuid.UUID]:
    """Кто из этих сотрудников с `since` сам входил или действовал в кабинете (spec 0114 §8).

    Отметка — `staff_sessions.last_acted_at`: опрос оставленной открытой вкладки её не двигает.
    Закрытая сессия считается: вышел в обед — утром на работе был.
    """
    if not user_ids:
        return set()
    async with platform_session_scope() as session:
        rows = await session.scalars(
            select(StaffSession.user_id)
            .where(StaffSession.user_id.in_(user_ids), StaffSession.last_acted_at >= since)
            .distinct()
        )
        return set(rows)


async def count_active_staff_accounts(tenant_id: uuid.UUID) -> int:
    """Действующие учётки персонала отеля сейчас (spec 0097 §2.1).

    Учётка действует, пока действуют и членство в отеле, и сама личность: отключённый
    сотрудник (ADR-008 §1) в счёт не идёт. Суперадмин — не персонал отеля (канон
    `count_staff_logins`). Истории членств нет, поэтому число — на момент вызова:
    ведомость составляют после конца месяца и замораживают его снимком.
    """
    async with platform_session_scope() as session:
        total = await session.scalar(
            select(func.count(TenantMembership.id))
            .join(User, User.id == TenantMembership.user_id)
            .where(
                TenantMembership.tenant_id == tenant_id,
                TenantMembership.status == MembershipStatus.ACTIVE,
                User.status == UserStatus.ACTIVE,
                User.is_platform_admin.is_(False),
            )
        )
    return int(total or 0)
