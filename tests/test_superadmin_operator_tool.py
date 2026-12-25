"""Команды оператора платформы (spec 0097 §2): `create-operator`, `reset-factor --operator`,
`set-password --operator` — поток суперадмина без членств и без outbox.

«Приложение на телефоне» — функции `tests/test_superadmin_tool.py`.
"""

from __future__ import annotations

import pytest
from sqlalchemy import func, select

from hospitality.platform.models import (
    StaffSecondFactor,
    TenantMembership,
    User,
    UserIdentity,
    UserIdentityKind,
)
from hospitality.platform.operator_auth import operator_login, resolve_operator
from hospitality.platform.totp import code_at, time_step
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.events import OutboxEvent
from hospitality.tools.superadmin import main
from hospitality.tools.superadmin_common import SuperadminError
from hospitality.tools.superadmin_operator import (
    create_operator,
    reset_operator_factor,
    set_operator_password,
)
from tests.test_operator_auth import _counting_rate_limit  # noqa: F401  (фикстура)
from tests.test_staff_auth import PASSWORD, unique_login
from tests.test_superadmin_tool import phone, shown_secrets, shown_steps, wrong_phone

NEW_PASSWORD = "new-horse-battery-staple"


async def _operator_row(login: str) -> tuple[User, StaffSecondFactor | None]:
    async with platform_session_scope() as session:
        user = await session.scalar(
            select(User)
            .join(UserIdentity, UserIdentity.user_id == User.id)
            .where(
                UserIdentity.kind == UserIdentityKind.OPERATOR, UserIdentity.external_id == login
            )
        )
        assert user is not None
        return user, await session.get(StaffSecondFactor, user.id)


async def _login_with_fresh_step(login: str, secret: str, password: str = PASSWORD) -> str:
    """Вход следующим шагом кода: шаг подтверждения команды уже израсходован."""
    async with platform_session_scope() as session:
        factor = await session.scalar(select(StaffSecondFactor))
        assert factor is not None
        factor.last_used_step = time_step(utc_now()) - 2
    grant = await operator_login(
        login, password, code_at(secret, time_step(utc_now())), client_ip="ip-cli-operator"
    )
    return grant.session_token


async def test_create_operator_writes_account_without_memberships(
    canonical_database: None,
) -> None:
    login = unique_login()

    lines = await create_operator(login.lower(), "Оператор", PASSWORD, phone)

    assert any("/operator/login" in line for line in lines)
    user, factor = await _operator_row(login)
    assert user.is_platform_admin is True
    assert factor is not None and factor.totp_secret == shown_secrets[-1]
    assert factor.last_used_step == shown_steps[-1]
    async with platform_session_scope() as session:
        assert await session.scalar(select(func.count()).select_from(TenantMembership)) == 0
        assert await session.scalar(select(OutboxEvent)) is None  # только лог
    assert await resolve_operator(await _login_with_fresh_step(login, shown_secrets[-1]))


async def test_create_operator_with_wrong_code_writes_nothing(canonical_database: None) -> None:
    with pytest.raises(SuperadminError, match="ничего не записано"):
        await create_operator(unique_login(), "Оператор", PASSWORD, wrong_phone)
    async with platform_session_scope() as session:
        assert await session.scalar(select(User)) is None


async def test_create_operator_refuses_taken_login(canonical_database: None) -> None:
    login = unique_login()
    await create_operator(login, "Оператор", PASSWORD, phone)
    with pytest.raises(SuperadminError, match="уже занят"):
        await create_operator(login, "Другой", PASSWORD, phone)


async def test_reset_factor_and_set_password_kill_sessions(canonical_database: None) -> None:
    login = unique_login()
    await create_operator(login, "Оператор", PASSWORD, phone)
    old_secret = shown_secrets[-1]
    token = await _login_with_fresh_step(login, old_secret)

    await reset_operator_factor(login, phone)

    assert await resolve_operator(token) is None
    _, factor = await _operator_row(login)
    assert factor is not None and factor.totp_secret == shown_secrets[-1] != old_secret
    token = await _login_with_fresh_step(login, shown_secrets[-1])

    await set_operator_password(login, NEW_PASSWORD)

    assert await resolve_operator(token) is None
    with pytest.raises(AppError):
        await _login_with_fresh_step(login, shown_secrets[-1])
    assert await resolve_operator(
        await _login_with_fresh_step(login, shown_secrets[-1], NEW_PASSWORD)
    )


async def test_operator_commands_refuse_unknown_login(canonical_database: None) -> None:
    with pytest.raises(SuperadminError, match="Оператора с логином"):
        await reset_operator_factor(unique_login(), phone)
    with pytest.raises(SuperadminError, match="Оператора с логином"):
        await set_operator_password(unique_login(), NEW_PASSWORD)


def test_cli_refuses_operator_with_tenant_slug(capsys: pytest.CaptureFixture[str]) -> None:
    """`--operator` и `--tenant-slug` вместе — ошибка разбора, а не молчаливый выбор."""
    with pytest.raises(SystemExit):
        main(["set-password", "OPER", "--operator", "--tenant-slug", "hotel"])
    assert "not allowed with argument" in capsys.readouterr().err
