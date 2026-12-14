"""Ссылка нового пароля: показ и принятие (spec 0044 §4) — анонимная дверь.

Ссылку выдаёт суперадмин или менеджер отеля (`staff_superadmin.issue_password_reset`,
#944), открывает сотрудник без сессии — по образцу приглашения (`staff_invites`): токен в пути,
в БД SHA-256, неизвестная, истёкшая, использованная, заменённая ссылка и
ссылка отключённого или стёртого сотрудника неразличимы — один ERR-AUTH-014.

Принятие — одна транзакция в сессии отеля: новый argon2-хэш ТОЙ ЖЕ идентичности,
все сессии и ключи подписи сотрудника погашены, подписки пуша в этом отеле удалены
(ключ и телефон мог привязать знавший старый пароль — аудит #949, В2-5, #1136; свой
телефон сотрудник привязывает заново, подписку пуша кабинет восстановит сам при
входе), ссылка погашена.
Логин, членство, роль и история не меняются. Ссылка FOR UPDATE — два
одновременных принятия сериализуются,
второе видит `used_at`. Суперадмину ссылку не выдают (ERR-AUTH-013), а если
строка всё же есть — принятие её не примет: пароль суперадмина задаётся
только командой на сервере.

Ссылка жива, только пока выдавший вправе выдать её и сейчас
(`staff_superadmin.reset_issuer_entitled`, sec#21): ссылка менеджера, ушедшего
с уровня или отключённого, и ссылка на того, кто с тех пор стал менеджером,
неразличимы с истёкшей — тот же ERR-AUTH-014.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.platform import staff_push
from hospitality.platform.models import (
    StaffPasswordReset,
    StaffSession,
    Tenant,
    User,
    UserIdentity,
    UserIdentityKind,
    UserStatus,
)
from hospitality.platform.staff_credentials import (
    hash_password,
    parse_password_external_id,
    password_external_id,
)
from hospitality.platform.staff_passkeys import PasskeyRevokeReason, revoke_user_passkeys
from hospitality.platform.staff_password_policy import load_hotel_words
from hospitality.platform.staff_superadmin import hash_token, reset_issuer_entitled
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id, tenant_context

logger = get_logger(module=__name__)

# Код каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_AUTH_RESET_INVALID = "ERR-AUTH-014"


class PasswordResetInvitation(BaseModel):
    """Что видит держатель ссылки: кто он, в каком отеле и под каким логином."""

    display_name: str
    login: str
    tenant_id: uuid.UUID
    tenant_name: str
    tenant_slug: str


class PasswordResetResult(BaseModel):
    """Итог принятия — для автовхода каноническим `staff_auth.login`."""

    user_id: uuid.UUID
    tenant_id: uuid.UUID
    tenant_slug: str
    login: str


def _invalid_reset() -> AppError:
    return AppError(
        code=ERR_AUTH_RESET_INVALID,
        message="Password reset link is invalid, expired or already used — ask for a new one",
        status_code=410,
    )


async def describe_password_reset(token: str) -> PasswordResetInvitation | None:
    """Кто и куда задаёт пароль — для страницы ссылки; невалидная — None."""
    async with platform_session_scope() as session:
        row = (
            await session.execute(
                select(StaffPasswordReset, UserIdentity, User)
                .join(UserIdentity, StaffPasswordReset.identity_id == UserIdentity.id)
                .join(User, UserIdentity.user_id == User.id)
                .where(StaffPasswordReset.token_hash == hash_token(token))
            )
        ).one_or_none()
        if row is None:
            return None
        reset, identity, user = row
        parsed = parse_password_external_id(identity.external_id)
        if (
            not _usable(reset, user)
            or parsed is None
            or not await reset_issuer_entitled(session, reset, user.id, parsed[0])
        ):
            return None
        tenant = await session.get(Tenant, parsed[0])
    if tenant is None:
        return None
    return PasswordResetInvitation(
        display_name=user.display_name,
        login=parsed[1],
        tenant_id=tenant.id,
        tenant_name=tenant.name,
        tenant_slug=tenant.slug,
    )


def _usable(reset: StaffPasswordReset, user: User) -> bool:
    """Ссылка жива: не использована, не истекла и не погашена, сотрудник
    активен и не суперадмин. Время — после чтения строки (при принятии — после
    FOR UPDATE, довод `staff_invites._pending`): гашение, закоммиченное до
    снимка, не проскочит."""
    return (
        reset.used_at is None
        and reset.expires_at > utc_now()
        and user.status is UserStatus.ACTIVE
        and not user.is_platform_admin
    )


async def accept_password_reset(token: str, *, password: str) -> PasswordResetResult:
    """Задать новый пароль по ссылке (spec 0044 §4). Политику пароля
    (ERR-AUTH-007, ERR-AUTH-016) проверяет `hash_password` по логину и имени
    из той же ссылки, что показана её держателю (`describe_password_reset`), и по
    словам её отеля (`load_hotel_words`, #967); argon2 — до блокировки ссылки,
    чтобы не держать её десятки миллисекунд.
    Ссылку FOR UPDATE проверяет заново — в сессии её отеля: подписки пуша —
    тенантная таблица (P-4)."""
    invitation = await describe_password_reset(token)
    if invitation is None:
        raise _invalid_reset()
    secret_hash = await hash_password(
        password,
        personal=(invitation.login, invitation.display_name),
        hotel=await load_hotel_words(invitation.tenant_slug),
    )
    with tenant_context(invitation.tenant_id):
        async with session_scope() as session:
            result, revoked_keys, push_deleted = await _accept_locked(session, token, secret_hash)
    logger.info(
        "staff.password_reset_accepted",
        user_id=str(result.user_id),
        tenant_id=str(result.tenant_id),
        revoked_passkeys=revoked_keys,
        push_subscriptions_deleted=push_deleted,
    )
    return result


async def _accept_locked(
    session: AsyncSession, token: str, secret_hash: str
) -> tuple[PasswordResetResult, int, int]:
    """Транзакция принятия: (итог, погашено ключей подписи, удалено подписок пуша)."""
    reset = await session.scalar(
        select(StaffPasswordReset)
        .where(StaffPasswordReset.token_hash == hash_token(token))
        .with_for_update()
    )
    identity = await session.get(UserIdentity, reset.identity_id) if reset else None
    user = await session.get(User, identity.user_id) if identity else None
    parsed = parse_password_external_id(identity.external_id) if identity else None
    tenant = await session.get(Tenant, parsed[0]) if parsed else None
    if (
        reset is None
        or identity is None
        or user is None
        or parsed is None
        or tenant is None
        or tenant.id != current_tenant_id()
        or not _usable(reset, user)
    ):
        raise _invalid_reset()
    if not await reset_issuer_entitled(session, reset, user.id, tenant.id):
        logger.warning(
            "staff.password_reset_refused",
            user_id=str(user.id),
            tenant_id=str(tenant.id),
            reason="issuer_not_entitled",
        )
        raise _invalid_reset()
    now = utc_now()
    identity.secret_hash = secret_hash
    reset.used_at = now
    await session.execute(
        update(StaffSession)
        .where(StaffSession.user_id == user.id, StaffSession.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    revoked_keys = await revoke_user_passkeys(session, user.id, PasskeyRevokeReason.PASSWORD_RESET)
    push_deleted = await staff_push.delete_member_subscriptions(session, user.id)
    result = PasswordResetResult(
        user_id=user.id, tenant_id=tenant.id, tenant_slug=tenant.slug, login=parsed[1]
    )
    return result, revoked_keys, push_deleted


async def password_set_by_link_at(
    user_id: uuid.UUID, tenant_id: uuid.UUID, staff_login: str
) -> datetime | None:
    """Когда нынешний пароль учётки в этом отеле задан по ссылке нового пароля;
    None — задан при принятии приглашения. Ссылку выдаёт не сам сотрудник, и
    задать по ней пароль мог тот, кто её держал, — поэтому подпись паролем
    несёт это время (spec 0077 §4, #944)."""
    async with platform_session_scope() as session:
        return await session.scalar(
            select(func.max(StaffPasswordReset.used_at))
            .join(UserIdentity, StaffPasswordReset.identity_id == UserIdentity.id)
            .where(
                UserIdentity.user_id == user_id,
                UserIdentity.kind == UserIdentityKind.PASSWORD,
                UserIdentity.external_id == password_external_id(tenant_id, staff_login),
            )
        )
