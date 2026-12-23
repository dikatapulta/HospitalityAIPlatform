"""Убрать сотрудника из одного отеля: отзыв членства, а не учётки (ADR-008 §1, ревизия
23.12.2026, issue #162).

Учётка (`User`) — платформенная, и у старой учётки бывают членства в нескольких отелях
(spec 0037 §3). Действие менеджера или суперадмина отеля A не меняет ничего в отеле B:
«Отключить» (`staff_team.deactivate_member`) и «Стереть учётку»
(`staff_superadmin.erase_member`) гасят членство в A, логин A (хэш пароля), живые ссылки
нового пароля к нему и приглашения, выпущенные учёткой в A. Сессии и ключи подписи
принадлежат учётке и живут: доступ к A закрывает `require_role` следующим же запросом.

Членство в A — последнее действующее: убрать из отеля и значит отключить учётку целиком
(`staff_auth.deactivate_user_in`) — учётке без единого отеля жить незачем, а где у учётки
один отель (весь пилот), поведение прежнее. Решение «целиком или в одном отеле»
принимается под FOR UPDATE строки `users` (`lock_account`): иначе два отеля, убирающие
одного человека разом, увидели бы друг друга и оставили живую учётку без отелей.

Таблицы — платформенные, вне RLS (ADR-008 §6): отель — явным условием в каждом запросе.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.platform.models import (
    MembershipStatus,
    StaffPasswordReset,
    TenantMembership,
    User,
    UserIdentity,
    UserIdentityKind,
)
from hospitality.platform.staff_auth import deactivate_user_in, log_user_deactivated
from hospitality.platform.staff_credentials import parse_password_external_id
from hospitality.platform.staff_invites import revoke_issued_invites
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


class HotelRemoval(BaseModel):
    """Итог «убрать из отеля»: `whole_account` — членство было последним, учётка
    отключена целиком; счётчики — для лога после коммита (`log_hotel_removal`)."""

    whole_account: bool
    counts: dict[str, int]


async def lock_account(session: AsyncSession, user_id: uuid.UUID) -> User | None:
    """Строка `users` под FOR UPDATE — до чтения членств (см. докстринг модуля)."""
    return await session.get(User, user_id, with_for_update=True)


async def keeps_other_hotel(
    session: AsyncSession, user_id: uuid.UUID, tenant_id: uuid.UUID
) -> bool:
    """У учётки есть действующее членство в отеле, кроме этого."""
    found = await session.scalar(
        select(TenantMembership.id)
        .where(
            TenantMembership.user_id == user_id,
            TenantMembership.tenant_id != tenant_id,
            TenantMembership.status == MembershipStatus.ACTIVE,
        )
        .limit(1)
    )
    return found is not None


async def hotel_identity(
    session: AsyncSession, user_id: uuid.UUID, tenant_id: uuid.UUID
) -> tuple[UserIdentity, str] | None:
    """Идентичность-пароль учётки В ЭТОМ отеле и её логин; нет — None."""
    for identity in await session.scalars(
        select(UserIdentity).where(
            UserIdentity.user_id == user_id, UserIdentity.kind == UserIdentityKind.PASSWORD
        )
    ):
        parsed = parse_password_external_id(identity.external_id)
        if parsed is not None and parsed[0] == tenant_id:
            return identity, parsed[1]
    return None


async def expire_live_resets(
    session: AsyncSession, identity_ids: list[uuid.UUID], now: datetime
) -> None:
    """Погасить живые ссылки нового пароля (`expires_at = now`, канон инвайта)."""
    if not identity_ids:
        return
    await session.execute(
        update(StaffPasswordReset)
        .where(
            StaffPasswordReset.identity_id.in_(identity_ids),
            StaffPasswordReset.used_at.is_(None),
            StaffPasswordReset.expires_at > now,
        )
        .values(expires_at=now)
    )


async def _close_hotel_door(
    session: AsyncSession, membership: TenantMembership, now: datetime
) -> dict[str, int]:
    """Членство отозвано, логин этого отеля больше не входит (хэш стёрт, ссылки нового
    пароля к нему погашены — иначе ссылка вернула бы вход, а сессия входа открыла бы и
    соседний отель), приглашения выше «Сотрудника», выпущенные учёткой здесь, отозваны."""
    membership.status = MembershipStatus.REVOKED
    found = await hotel_identity(session, membership.user_id, membership.tenant_id)
    if found is not None:
        identity, _ = found
        identity.secret_hash = None
        await expire_live_resets(session, [identity.id], now)
    return {
        "invites_revoked": await revoke_issued_invites(
            session, membership.user_id, tenant_id=membership.tenant_id
        ),
    }


async def remove_from_hotel(
    session: AsyncSession, membership: TenantMembership, now: datetime
) -> HotelRemoval:
    """«Отключить» в транзакции вызывающего: только этот отель, а последнее членство —
    учётку целиком. Строка `users` — уже под `lock_account`."""
    if not await keeps_other_hotel(session, membership.user_id, membership.tenant_id):
        counts = await deactivate_user_in(session, membership.user_id)
        return HotelRemoval(whole_account=True, counts=counts)
    counts = await _close_hotel_door(session, membership, now)
    return HotelRemoval(whole_account=False, counts=counts)


async def erase_in_hotel(
    session: AsyncSession, membership: TenantMembership, now: datetime
) -> dict[str, int]:
    """«Стереть учётку» у сотрудника, которого держит другой отель: то же, что убрать из
    этого, плюс членство помечено стёртым (`erased_at` — строки нет в «Сотрудниках», срок
    ретеншна отеля — от него, spec 0105 §2.2) и должность стёрта. Учётку, имя и чужие
    членства не трогает; подписки пуша этого отеля и уведомление основателю —
    у вызывающего (`staff_superadmin.erase_member`)."""
    membership.erased_at = now
    membership.job_title = None
    return await _close_hotel_door(session, membership, now)


def log_hotel_removal(
    user_id: uuid.UUID,
    tenant_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    removal: HotelRemoval,
) -> None:
    """Лог после коммита: учётка целиком — прежнее `staff.user_deactivated`, один отель —
    `staff.member_removed` с отелем."""
    if removal.whole_account:
        log_user_deactivated(user_id, actor_user_id, removal.counts)
        return
    logger.info(
        "staff.member_removed",
        user_id=str(user_id),
        tenant_id=str(tenant_id),
        actor_user_id=str(actor_user_id),
        **removal.counts,
    )
