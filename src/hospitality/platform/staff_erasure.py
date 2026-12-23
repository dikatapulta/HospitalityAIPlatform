"""Обезличивание стёртой учётки — доля ядра (spec 0105, issue #964).

Ядро владеет учётками, логинами, членствами, журналом изменений и приглашениями; снимки имён
в таблицах модулей обнуляют сами модули (`clear_erased_staff_names` их `api.py`). Порядок и
сроки — проход `channels/common/retention_staff.py`. Имён и логинов в логах нет — только
`user_id` и счётчики (PII_REGISTRY).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from datetime import datetime
from typing import Any, Final, NamedTuple, cast

from sqlalchemy import and_, exists, or_, select, update
from sqlalchemy.engine import CursorResult

from hospitality.platform.models import (
    MembershipStatus,
    StaffActionLog,
    StaffInvite,
    TenantMembership,
    User,
    UserIdentity,
    UserIdentityKind,
    UserStatus,
)
from hospitality.platform.staff_credentials import (
    parse_password_external_id,
    released_password_external_id,
)
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

# Имя обезличенной учётки — то же, что кабинет пишет ушедшему (`memos_people.GONE_NAME`).
FORMER_STAFF_NAME: Final = "Бывший сотрудник"

# Логин, ещё не заменённый строкой вне формата (`released_password_external_id`).
_FORMATTED_LOGIN = ~UserIdentity.external_id.contains(":~")


class PendingAccount(NamedTuple):
    """Стёртая учётка, у которой ещё есть имя или логин (§2.3)."""

    user_id: uuid.UUID
    erased_at: datetime
    tenant_ids: tuple[uuid.UUID, ...]
    active_somewhere: bool


async def erased_members(tenant_id: uuid.UUID, *, erased_before: datetime) -> list[uuid.UUID]:
    """Стёртые раньше `erased_before` учётки с членством в отеле (любого статуса, §2.2) и
    стёртые раньше него только в этом отеле (`tenant_memberships.erased_at`, #162)."""
    async with platform_session_scope() as session:
        rows = await session.scalars(
            select(User.id)
            .join(TenantMembership, TenantMembership.user_id == User.id)
            .where(
                TenantMembership.tenant_id == tenant_id,
                or_(
                    and_(User.status == UserStatus.ERASED, User.erased_at < erased_before),
                    TenantMembership.erased_at < erased_before,
                ),
            )
            .order_by(User.id)
        )
        return list(rows)


async def release_hotel_logins(user_ids: Collection[uuid.UUID]) -> int:
    """Логин этого отеля у учёток, стёртых только в нём (#162), — строкой вне формата, как у
    шага учётки (§2.3); вернуть число. Имя учётки не трогает: его держит другой отель, а
    логин этого на листе записки не стоит. Стёртые целиком ждут шага учётки.

    Под `tenant_context` вызывающего; таблицы без RLS — отель явным условием."""
    tenant_id = current_tenant_id()
    erased_here = select(TenantMembership.user_id).where(
        TenantMembership.tenant_id == tenant_id,
        TenantMembership.user_id.in_(user_ids),
        TenantMembership.erased_at.is_not(None),
    )
    released = 0
    async with platform_session_scope() as session:
        for identity in await session.scalars(
            select(UserIdentity).where(
                UserIdentity.user_id.in_(erased_here),
                UserIdentity.kind == UserIdentityKind.PASSWORD,
                _FORMATTED_LOGIN,
            )
        ):
            parsed = parse_password_external_id(identity.external_id)
            if parsed is None or parsed[0] != tenant_id:
                continue
            identity.external_id = released_password_external_id(tenant_id, identity.user_id)
            released += 1
    if released:
        logger.info("erased_hotel_logins_released", released=released)
    return released


async def _rowcount(statement: Any) -> int:
    async with session_scope() as session:
        return cast("CursorResult[Any]", await session.execute(statement)).rowcount or 0


async def clear_erased_staff_records(user_ids: Collection[uuid.UUID]) -> int:
    """Журнал изменений и приглашения текущего отеля (§2.2); вернуть число строк.

    Под `tenant_context` вызывающего. `staff_invites` — без RLS (исключение P-4, как
    членство), поэтому отель — явным условием. Идемпотентна: трогает только непустое."""
    tenant_id = current_tenant_id()
    cleared = await _rowcount(
        update(StaffActionLog)
        .where(StaffActionLog.actor_user_id.in_(user_ids), StaffActionLog.actor_login.is_not(None))
        .values(actor_login=None)
    )
    cleared += await _rowcount(
        update(StaffActionLog)
        .where(
            StaffActionLog.subject_user_id.in_(user_ids),
            or_(
                StaffActionLog.subject_name.is_not(None),
                StaffActionLog.subject_name_to.is_not(None),
            ),
        )
        .values(subject_name=None, subject_name_to=None)
    )
    cleared += await _rowcount(
        update(StaffInvite)
        .where(
            StaffInvite.tenant_id == tenant_id,
            StaffInvite.accepted_user_id.in_(user_ids),
            or_(StaffInvite.invited_name != FORMER_STAFF_NAME, StaffInvite.login.is_not(None)),
        )
        .values(invited_name=FORMER_STAFF_NAME, login=None)
    )
    if cleared:
        logger.info("erased_staff_records_cleared", cleared=cleared)
    return cleared


async def pending_accounts() -> list[PendingAccount]:
    """Стёртые учётки с именем или логином в формате и их отели (§2.3)."""
    unreleased_login = exists().where(
        UserIdentity.user_id == User.id,
        UserIdentity.kind == UserIdentityKind.PASSWORD,
        _FORMATTED_LOGIN,
    )
    async with platform_session_scope() as session:
        users = (
            await session.execute(
                select(User.id, User.erased_at)
                .where(
                    User.status == UserStatus.ERASED,
                    User.erased_at.is_not(None),
                    User.is_platform_admin.is_(False),
                    or_(User.display_name != FORMER_STAFF_NAME, unreleased_login),
                )
                .order_by(User.id)
            )
        ).all()
        memberships = (
            await session.execute(
                select(
                    TenantMembership.user_id, TenantMembership.tenant_id, TenantMembership.status
                )
                .where(TenantMembership.user_id.in_([user_id for user_id, _ in users]))
                .order_by(TenantMembership.tenant_id)
            )
        ).all()
    accounts = []
    for user_id, erased_at in users:
        if erased_at is None:  # отобраны `is_not(None)` — для типов
            continue
        own = [
            (tenant_id, status) for member, tenant_id, status in memberships if member == user_id
        ]
        accounts.append(
            PendingAccount(
                user_id=user_id,
                erased_at=erased_at,
                tenant_ids=tuple(tenant_id for tenant_id, _ in own),
                active_somewhere=any(status is MembershipStatus.ACTIVE for _, status in own),
            )
        )
    return accounts


async def anonymize_accounts(user_ids: Collection[uuid.UUID]) -> int:
    """Имя учётки — «Бывший сотрудник», логины — строкой вне формата (§2.3); вернуть число
    учёток, где что-то сменилось. Только стёртые и не суперадмин — второй рубеж к отбору."""
    changed: set[uuid.UUID] = set()
    async with platform_session_scope() as session:
        renamed = await session.scalars(
            update(User)
            .where(
                User.id.in_(user_ids),
                User.status == UserStatus.ERASED,
                User.is_platform_admin.is_(False),
                User.display_name != FORMER_STAFF_NAME,
            )
            .values(display_name=FORMER_STAFF_NAME)
            .returning(User.id)
        )
        changed.update(renamed)
        identities = await session.scalars(
            select(UserIdentity)
            .join(User, User.id == UserIdentity.user_id)
            .where(
                UserIdentity.user_id.in_(user_ids),
                UserIdentity.kind == UserIdentityKind.PASSWORD,
                User.status == UserStatus.ERASED,
                User.is_platform_admin.is_(False),
                _FORMATTED_LOGIN,
            )
        )
        for identity in identities:
            parsed = parse_password_external_id(identity.external_id)
            if parsed is None:
                continue
            identity.external_id = released_password_external_id(parsed[0], identity.user_id)
            changed.add(identity.user_id)
    if changed:
        logger.info(
            "erased_accounts_anonymized", user_ids=sorted(str(user_id) for user_id in changed)
        )
    return len(changed)
