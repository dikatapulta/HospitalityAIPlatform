"""Оператор платформы: вход, проверка сессии на каждом запросе, выход (spec 0097 §2).

Оператор — `User` с `is_platform_admin` **без членств** и способом входа
`UserIdentity(kind=operator)`: `external_id` — логин формата spec 0037 §2, уникальный
на платформе (ADR-008 §1, ревизия 16.12.2026). Заводит учётку только команда на
сервере (`tools/superadmin create-operator`). В кабинет отеля оператор не входит:
членства нет, а сессия кабинета отеля и сессия оператора — разные cookie.

- `operator_login` — дверь `/operator/login`: логин, пароль и код из приложения одним
  ответом ERR-AUTH-001, argon2 считается всегда; бюджет попыток — три ключа
  `staff_credentials`, у ключа учётки вместо отеля — платформа. Сессия — строка
  `staff_sessions` на `STAFF_SUPERADMIN_SESSION_TTL_MINUTES`, как у суперадмина.
- `resolve_operator` / `require_operator` — проверка на КАЖДОМ запросе: сессия жива,
  `users.status = active` (`staff_auth.resolve_staff_session`), флаг, идентичность
  `operator`. Сессия суперадмина и сотрудника отеля здесь не годится.
- `operator_logout` — гасит сессию; идемпотентно.

Уведомление основателю о входе — не outbox (он тенантный, а у входа оператора отеля
нет), а счётчик `operator_logins_total{outcome}` и линия алертера ERR-OPS-027
(`tools/alerter_operator_login.py`). Логин — PII: в логи не пишется (правило 2
PII_REGISTRY), атрибуция по `user_id`.
"""

from __future__ import annotations

import secrets
import uuid
from datetime import datetime, timedelta
from typing import Final

from fastapi import Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.platform import staff_auth
from hospitality.platform.models import (
    StaffSecondFactor,
    StaffSession,
    User,
    UserIdentity,
    UserIdentityKind,
    UserStatus,
)
from hospitality.platform.staff_auth import (
    ERR_AUTH_INVALID_CREDENTIALS,
    ERR_AUTH_SESSION_INVALID,
)
from hospitality.platform.staff_credentials import (
    TIMING_EQUALIZER_HASH,
    require_login_format,
    reserve_operator_login_attempt,
    verify_password,
)
from hospitality.platform.staff_superadmin import hash_token
from hospitality.platform.totp import matching_step
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.hash_slots import HashKind, hash_slot
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_operator_login

logger = get_logger(module=__name__)

# Cookie сессии оператора (spec 0097 §2): своя, с `path=/operator` — сессия кабинета
# отеля в том же браузере не гаснет и в `/operator/…` не уходит.
OPERATOR_SESSION_COOKIE: Final = "operator_session"
OPERATOR_COOKIE_PATH: Final = "/operator"


class OperatorSessionGrant(BaseModel):
    """Итог входа оператора; `session_token` показывается один раз (в БД — хэш)."""

    session_token: str
    user_id: uuid.UUID


class OperatorContext(BaseModel):
    """Живая сессия оператора — личность без отеля."""

    session_id: uuid.UUID
    user_id: uuid.UUID
    display_name: str


def operator_external_id(login: str) -> str:
    """`external_id` идентичности `kind=operator` — сам логин (нормализованный)."""
    return login


async def operator_login(
    login: str, password: str, code: str, *, client_ip: str
) -> OperatorSessionGrant:
    """Вход оператора: логин платформы + пароль + код из приложения (spec 0097 §2).

    Любой отказ — один ERR-AUTH-001 (нет логина, неверный пароль, не оператор или
    отключён, нет второго фактора, неверный или повторный код); каждый списывает
    попытку с бюджета. Принятый код запоминает свой шаг — повтор того же кода на
    входе не подойдёт. Счётчик: `ok`, `bad_code` (пароль верный, код — нет: пароль
    знает кто-то без телефона) и `rejected`.

    Место argon2 — до резерва попытки и до транзакции, как у остальных дверей (#1765):
    не дождался — ERR-PLATFORM-015, пароль не проверялся, бюджет цел."""
    operator_login_name = require_login_format(login)
    async with hash_slot(HashKind.ARGON2):
        return await _operator_login_in_slot(
            operator_login_name, password, code, client_ip=client_ip
        )


async def _operator_login_in_slot(
    operator_login_name: str, password: str, code: str, *, client_ip: str
) -> OperatorSessionGrant:
    """Тело `operator_login` под занятым местом argon2."""
    attempt = await reserve_operator_login_attempt(operator_login_name, client_ip)
    token = secrets.token_urlsafe(32)
    now = utc_now()
    user_id: uuid.UUID | None = None
    session_id: uuid.UUID | None = None
    reason = "unknown_login"
    async with platform_session_scope() as session:
        row = (
            await session.execute(
                select(UserIdentity, User)
                .join(User, UserIdentity.user_id == User.id)
                .where(
                    UserIdentity.kind == UserIdentityKind.OPERATOR,
                    UserIdentity.external_id == operator_external_id(operator_login_name),
                )
            )
        ).one_or_none()
        if row is None or row[0].secret_hash is None:
            await verify_password(password, TIMING_EQUALIZER_HASH)
        else:
            identity, user = row
            user_id = user.id
            reason = await _second_step(
                session, identity, user, password=password, code=code, now=now
            )
            if not reason:
                ttl = timedelta(minutes=get_settings().staff_superadmin_session_ttl_minutes)
                # Простой — как у запомненной: предел сессии и так час (канон суперадмина).
                staff_session = StaffSession(
                    user_id=user.id,
                    token_hash=hash_token(token),
                    expires_at=now + ttl,
                    remembered=True,
                )
                session.add(staff_session)
                await session.flush()
                session_id = staff_session.id
    if user_id is None or session_id is None:
        logger.warning(
            "operator.login",
            outcome="rejected",
            reason=reason,
            user_id=str(user_id) if user_id is not None else None,
        )
        await attempt.failed(known_login=user_id is not None)
        record_operator_login("bad_code" if reason == "bad_code" else "rejected")
        raise AppError(
            code=ERR_AUTH_INVALID_CREDENTIALS,
            message="Invalid login, password or code",
            status_code=401,
        )
    await attempt.proved()
    logger.info("operator.login", outcome="ok", user_id=str(user_id), session_id=str(session_id))
    record_operator_login("ok")
    return OperatorSessionGrant(session_token=token, user_id=user_id)


async def _second_step(
    session: AsyncSession,
    identity: UserIdentity,
    user: User,
    *,
    password: str,
    code: str,
    now: datetime,
) -> str:
    """Пароль, флаг и код найденной учётки; пустая строка — вход разрешён, иначе
    причина отказа для лога (канон `staff_superadmin._second_step` без outbox)."""
    if not await verify_password(password, identity.secret_hash or TIMING_EQUALIZER_HASH):
        return "bad_password"
    if not user.is_platform_admin or user.status is not UserStatus.ACTIVE:
        return "not_operator"
    factor = await session.get(StaffSecondFactor, user.id, with_for_update=True)
    if factor is None:
        return "no_second_factor"
    step = matching_step(factor.totp_secret, code, now=now, last_used_step=factor.last_used_step)
    if step is None:
        return "bad_code"
    factor.last_used_step = step
    return ""


async def resolve_operator(token: str) -> OperatorContext | None:
    """Сессия оператора НА КАЖДОМ запросе; любой невалидный исход — None.

    Срок, отзыв и `users.status = active` проверяет `resolve_staff_session` (канон
    кабинета), здесь — флаг и идентичность `operator`: сессия суперадмина отеля и
    сотрудника — тоже строки `staff_sessions`, и без этой проверки годились бы."""
    if not token:
        return None
    active = await staff_auth.resolve_staff_session(token)
    if active is None or not active.is_platform_admin:
        return None
    async with platform_session_scope() as session:
        identity_id = await session.scalar(
            select(UserIdentity.id).where(
                UserIdentity.user_id == active.user_id,
                UserIdentity.kind == UserIdentityKind.OPERATOR,
            )
        )
    if identity_id is None:
        return None
    return OperatorContext(
        session_id=active.session_id, user_id=active.user_id, display_name=active.display_name
    )


async def require_operator(request: Request) -> OperatorContext:
    """FastAPI-зависимость панели оператора: нет живой сессии оператора — 401
    ERR-AUTH-002 (страница превращает его в переход на вход)."""
    operator = await resolve_operator(request.cookies.get(OPERATOR_SESSION_COOKIE, ""))
    if operator is None:
        raise AppError(
            code=ERR_AUTH_SESSION_INVALID,
            message="Operator session is missing or expired",
            status_code=401,
        )
    return operator


async def operator_logout(token: str) -> None:
    """Погасить сессию оператора по токену; идемпотентно (канон `staff_auth.logout`)."""
    if token:
        await staff_auth.logout(token)
