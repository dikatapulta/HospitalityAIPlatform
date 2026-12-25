"""Оператор платформы на сервере — команды `tools/superadmin` (spec 0097 §2).

    python -m hospitality.tools.superadmin create-operator OPER --name "Имя"
    python -m hospitality.tools.superadmin reset-factor OPER --operator
    python -m hospitality.tools.superadmin set-password OPER --operator

Оператор — `User` с `is_platform_admin` без членств, логин платформы
(`UserIdentity(kind=operator)`, `external_id` — сам логин) и тот же второй фактор, что
у суперадмина. Поток — как у суперадмина (spec 0044 §8): QR и запись только после
верного кода; потеря телефона и новый пароль гасят все сессии. Уведомлений команды не
шлют — только лог: outbox тенантный, а у учётки оператора отеля нет; доступ к команде —
ключ SSH к серверу. Логин — PII: в лог не пишется, атрибуция по user_id.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.platform.models import (
    StaffSecondFactor,
    User,
    UserIdentity,
    UserIdentityKind,
    UserStatus,
)
from hospitality.platform.operator_auth import operator_external_id
from hospitality.platform.staff_credentials import hash_password, require_login_format
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.shared.logging import get_logger
from hospitality.tools.superadmin_common import (
    AskCode,
    SuperadminError,
    confirmed_factor,
    revoke_sessions,
)

logger = get_logger(module=__name__)

_OPERATOR_SCOPE = "operator"


def _operator_entry_url() -> str:
    return f"{get_settings().public_base_url.rstrip('/')}/operator/login"


async def _operator_user(session: AsyncSession, login: str) -> uuid.UUID | None:
    """Учётка оператора с этим логином (не стёртая); нет — None."""
    user_id: uuid.UUID | None = await session.scalar(
        select(User.id)
        .join(UserIdentity, UserIdentity.user_id == User.id)
        .where(
            UserIdentity.kind == UserIdentityKind.OPERATOR,
            UserIdentity.external_id == operator_external_id(login),
            User.is_platform_admin.is_(True),
            User.status != UserStatus.ERASED,
        )
    )
    return user_id


async def _find_operator(login: str) -> uuid.UUID:
    async with platform_session_scope() as session:
        user_id = await _operator_user(session, login)
    if user_id is None:
        raise SuperadminError(f"Оператора с логином {login} нет.")
    return user_id


async def _operator_login_taken(session: AsyncSession, login: str) -> bool:
    found = await session.scalar(
        select(UserIdentity.id).where(
            UserIdentity.kind == UserIdentityKind.OPERATOR,
            UserIdentity.external_id == operator_external_id(login),
        )
    )
    return found is not None


async def create_operator(
    login: str, display_name: str, password: str, ask_code: AskCode
) -> list[str]:
    """Завести оператора платформы (spec 0097 §2): User с флагом без членств + логин
    платформы + второй фактор — одной транзакцией, только после верного кода."""
    login = require_login_format(login)
    secret_hash = await hash_password(password, personal=(login, display_name), hotel=())
    async with platform_session_scope() as session:
        taken = await _operator_login_taken(session, login)
    if taken:
        raise SuperadminError(f"Логин оператора {login} уже занят — выберите другой.")
    secret, step = confirmed_factor(login, _OPERATOR_SCOPE, ask_code)
    async with platform_session_scope() as session:
        if await _operator_login_taken(session, login):
            raise SuperadminError(f"Логин оператора {login} заняли, пока шла команда.")
        user = User(display_name=display_name, is_platform_admin=True)
        session.add(user)
        await session.flush()
        session.add_all(
            [
                UserIdentity(
                    user_id=user.id,
                    kind=UserIdentityKind.OPERATOR,
                    external_id=operator_external_id(login),
                    secret_hash=secret_hash,
                ),
                StaffSecondFactor(user_id=user.id, totp_secret=secret, last_used_step=step),
            ]
        )
    logger.info("operator.created_on_server", user_id=str(user.id))
    return [
        f"Оператор «{display_name}» заведён.",
        f"Вход: {_operator_entry_url()} — логин {login}, пароль и код из приложения.",
        "Панель открывается, только когда на контуре ENABLE_OPERATOR_PANEL=true.",
    ]


async def reset_operator_factor(login: str, ask_code: AskCode) -> list[str]:
    """Потеря телефона оператора: новый секрет после верного кода, сессии погашены."""
    login = require_login_format(login)
    user_id = await _find_operator(login)
    secret, step = confirmed_factor(login, _OPERATOR_SCOPE, ask_code)
    async with platform_session_scope() as session:
        factor = await session.get(StaffSecondFactor, user_id, with_for_update=True)
        if factor is None:
            session.add(StaffSecondFactor(user_id=user_id, totp_secret=secret, last_used_step=step))
        else:
            factor.totp_secret = secret
            factor.last_used_step = step
        await revoke_sessions(session, user_id)
    logger.info("operator.factor_reset_on_server", user_id=str(user_id))
    return [
        "Код из приложения заменён: прежний телефон больше не подходит.",
        f"Все сессии оператора закрыты — войдите заново: {_operator_entry_url()}",
    ]


async def set_operator_password(login: str, password: str) -> list[str]:
    """Забытый пароль оператора: новый хэш той же идентичности, сессии погашены."""
    login = require_login_format(login)
    secret_hash = await hash_password(password, personal=(login,), hotel=())
    user_id = await _find_operator(login)
    async with platform_session_scope() as session:
        await session.execute(
            update(UserIdentity)
            .where(
                UserIdentity.kind == UserIdentityKind.OPERATOR,
                UserIdentity.external_id == operator_external_id(login),
            )
            .values(secret_hash=secret_hash)
        )
        await revoke_sessions(session, user_id)
    logger.info("operator.password_set_on_server", user_id=str(user_id))
    return [f"Пароль оператора сменён, сессии закрыты: {_operator_entry_url()}"]
