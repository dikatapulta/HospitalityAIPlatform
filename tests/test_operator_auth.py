"""Оператор платформы (spec 0097 §2, §10): вход с кодом, проверка сессии, выход.

DB-тесты на временной БД (conftest); бюджет попыток — на `FakeRateLimitRedis`
(один на тест — счётчик копится). Учётку оператора тест заводит так же, как команда
`tools/superadmin create-operator`: флаг, логин платформы, второй фактор, без членств.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import timedelta

import pytest
from prometheus_client import REGISTRY
from sqlalchemy import select, update

from hospitality.platform.models import (
    StaffRole,
    StaffSecondFactor,
    StaffSession,
    Tenant,
    User,
    UserIdentity,
    UserIdentityKind,
    UserStatus,
)
from hospitality.platform.operator_auth import (
    operator_external_id,
    operator_login,
    operator_logout,
    resolve_operator,
)
from hospitality.platform.staff_auth import ERR_AUTH_INVALID_CREDENTIALS, login
from hospitality.platform.staff_credentials import (
    ERR_AUTH_LOGIN_RATE_LIMITED,
    hash_password,
    operator_account_ref,
    password_external_id,
)
from hospitality.platform.staff_superadmin import hash_token
from hospitality.platform.totp import code_at, generate_secret, time_step
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.events import OutboxEvent
from tests.conftest import FakeRateLimitRedis
from tests.test_staff_auth import PASSWORD, create_staff_user, spent_scopes, unique_login
from tests.test_staff_superadmin import create_superadmin


@pytest.fixture(autouse=True)
def _counting_rate_limit() -> Iterator[FakeRateLimitRedis]:
    """Свой MonkeyPatch, не общая фикстура (довод — `test_staff_superadmin.py`)."""
    patcher = pytest.MonkeyPatch()
    fake_redis = FakeRateLimitRedis()
    patcher.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: fake_redis)
    yield fake_redis
    patcher.undo()


@pytest.fixture
async def tenant(canonical_database: None) -> Tenant:
    async with platform_session_scope() as session:
        row = Tenant(slug="hotel-o", name="Hotel O")
        session.add(row)
        await session.flush()
        return row


async def create_operator(operator: str, *, secret: str | None = None) -> tuple[uuid.UUID, str]:
    """Оператор так, как его заводит команда: (user_id, секрет кода из приложения)."""
    secret = secret or generate_secret()
    secret_hash = await hash_password(PASSWORD, personal=(), hotel=())
    async with platform_session_scope() as session:
        user = User(display_name="Оператор", is_platform_admin=True)
        session.add(user)
        await session.flush()
        session.add_all(
            [
                UserIdentity(
                    user_id=user.id,
                    kind=UserIdentityKind.OPERATOR,
                    external_id=operator_external_id(operator),
                    secret_hash=secret_hash,
                ),
                StaffSecondFactor(user_id=user.id, totp_secret=secret),
            ]
        )
        return user.id, secret


def current_code(secret: str) -> str:
    return code_at(secret, time_step(utc_now()))


def wrong_code(secret: str) -> str:
    return str((int(current_code(secret)) + 1) % 1_000_000).zfill(6)


def _ip() -> str:
    return f"ip-{uuid.uuid4().hex[:8]}"


def login_count(outcome: str) -> float:
    value = REGISTRY.get_sample_value("operator_logins_total", {"outcome": outcome})
    return value or 0.0


async def test_login_creates_hour_session_and_counts(canonical_database: None) -> None:
    operator = unique_login()
    user_id, secret = await create_operator(operator)
    step = time_step(utc_now())  # один шаг на тест — граница 30 с не краснит сверку (#1037)
    before = login_count("ok")

    grant = await operator_login(operator.lower(), PASSWORD, code_at(secret, step), client_ip=_ip())

    assert grant.user_id == user_id
    resolved = await resolve_operator(grant.session_token)
    assert resolved is not None and resolved.user_id == user_id
    async with platform_session_scope() as session:
        staff_session = await session.scalar(
            select(StaffSession).where(StaffSession.user_id == user_id)
        )
        factor = await session.get(StaffSecondFactor, user_id)
        outbox = await session.scalar(select(OutboxEvent))
    assert staff_session is not None and staff_session.remembered is True
    ttl = staff_session.expires_at - staff_session.created_at
    assert timedelta(minutes=59) < ttl <= timedelta(minutes=60)
    assert factor is not None and factor.last_used_step == step
    assert outbox is None  # у входа оператора отеля нет — уведомление идёт алертером
    assert login_count("ok") == before + 1


@pytest.mark.parametrize(
    "case",
    [
        "bad_password",
        "unknown_login",
        "replayed_code",
        "no_factor",
        "disabled",
        "superadmin",
        "hotel_staff",
    ],
)
async def test_every_rejection_is_one_answer(
    tenant: Tenant, case: str, _counting_rate_limit: FakeRateLimitRedis
) -> None:
    operator = unique_login()
    user_id, secret = await create_operator(operator)
    attempt_login, password, code = operator, PASSWORD, current_code(secret)
    if case == "bad_password":
        password = "wrong-password-123"
    elif case == "unknown_login":
        attempt_login = unique_login()
    elif case == "replayed_code":
        await operator_login(operator, PASSWORD, code, client_ip=_ip())
    elif case == "no_factor":
        async with platform_session_scope() as session:
            factor = await session.get(StaffSecondFactor, user_id)
            await session.delete(factor)
    elif case == "disabled":
        async with platform_session_scope() as session:
            await session.execute(
                update(User).where(User.id == user_id).values(status=UserStatus.DEACTIVATED)
            )
    elif case == "superadmin":
        # Суперадмин отеля с верным паролем и кодом — не оператор: у него логин отеля.
        attempt_login = unique_login()
        _, superadmin_secret = await create_superadmin(tenant.id, attempt_login)
        code = current_code(superadmin_secret)
    else:
        attempt_login = unique_login()
        await create_staff_user(attempt_login, tenant_id=tenant.id, role=StaffRole.MANAGER)
    # Повтор кода при верном пароле — тоже «пароль верный, код нет» (канон суперадмина).
    outcome = "bad_code" if case == "replayed_code" else "rejected"
    outcome_before = login_count(outcome)

    with pytest.raises(AppError) as error:
        await operator_login(attempt_login, password, code, client_ip=_ip())

    assert error.value.code == ERR_AUTH_INVALID_CREDENTIALS
    assert error.value.message == "Invalid login, password or code"
    assert login_count(outcome) == outcome_before + 1
    expected = {"staff_login_account", "staff_login_ip_flood"}
    if case not in ("unknown_login", "superadmin", "hotel_staff"):
        expected.add("staff_login_ip")
    assert spent_scopes(_counting_rate_limit) == expected


async def test_right_password_wrong_code_counts_bad_code(canonical_database: None) -> None:
    operator = unique_login()
    _, secret = await create_operator(operator)
    before = login_count("bad_code")

    with pytest.raises(AppError) as error:
        await operator_login(operator, PASSWORD, wrong_code(secret), client_ip=_ip())

    assert error.value.code == ERR_AUTH_INVALID_CREDENTIALS
    assert login_count("bad_code") == before + 1
    async with platform_session_scope() as session:
        assert await session.scalar(select(StaffSession)) is None


async def test_budget_counts_operator_account_platform_wide(
    canonical_database: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ключ учётки — логин платформы: неудачи с разных адресов копятся в одном бюджете."""
    monkeypatch.setenv("STAFF_LOGIN_RATE_LIMIT_ATTEMPTS", "2")
    get_settings.cache_clear()
    try:
        operator = unique_login()
        _, secret = await create_operator(operator)
        for _ in range(2):
            with pytest.raises(AppError) as error:
                await operator_login(operator, "wrong-password-123", "000000", client_ip=_ip())
            assert error.value.code == ERR_AUTH_INVALID_CREDENTIALS
        with pytest.raises(AppError) as limited:
            await operator_login(operator, PASSWORD, current_code(secret), client_ip=_ip())
        assert limited.value.code == ERR_AUTH_LOGIN_RATE_LIMITED
    finally:
        get_settings.cache_clear()


def test_operator_account_key_differs_from_hotel_login_key() -> None:
    """Тот же логин в отеле и на платформе — два разных бюджета учётки."""
    assert operator_account_ref("OPER") != password_external_id(uuid.UUID(int=0), "OPER")


async def test_resolve_refuses_sessions_that_are_not_operators(tenant: Tenant) -> None:
    """Сессия сотрудника отеля и суперадмина — тоже строки `staff_sessions`."""
    staff_login = unique_login()
    await create_staff_user(staff_login, tenant_id=tenant.id, role=StaffRole.MANAGER)
    staff_grant = await login(tenant.id, staff_login, PASSWORD, client_ip=_ip())
    superadmin_login_name = unique_login()
    superadmin_id, _ = await create_superadmin(tenant.id, superadmin_login_name)
    async with platform_session_scope() as session:
        session.add(
            StaffSession(
                user_id=superadmin_id,
                token_hash=hash_token("superadmin-token"),
                expires_at=utc_now() + timedelta(minutes=30),
                remembered=True,
            )
        )

    assert await resolve_operator("") is None
    assert await resolve_operator("no-such-token") is None
    assert await resolve_operator(staff_grant.session_token) is None
    assert await resolve_operator("superadmin-token") is None


async def test_resolve_refuses_disabled_operator_and_logout(canonical_database: None) -> None:
    operator = unique_login()
    user_id, secret = await create_operator(operator)
    grant = await operator_login(operator, PASSWORD, current_code(secret), client_ip=_ip())
    assert await resolve_operator(grant.session_token) is not None

    async with platform_session_scope() as session:
        await session.execute(
            update(User).where(User.id == user_id).values(is_platform_admin=False)
        )
    assert await resolve_operator(grant.session_token) is None

    async with platform_session_scope() as session:
        await session.execute(update(User).where(User.id == user_id).values(is_platform_admin=True))
    assert await resolve_operator(grant.session_token) is not None
    await operator_logout(grant.session_token)
    await operator_logout(grant.session_token)  # идемпотентно
    assert await resolve_operator(grant.session_token) is None


async def test_operator_cannot_use_hotel_door(tenant: Tenant) -> None:
    """Логин оператора не логин отеля: обычная дверь его не знает."""
    operator = unique_login()
    await create_operator(operator)
    with pytest.raises(AppError) as error:
        await login(tenant.id, operator, PASSWORD, client_ip=_ip())
    assert error.value.code == ERR_AUTH_INVALID_CREDENTIALS
