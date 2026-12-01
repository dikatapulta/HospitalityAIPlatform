"""Новый пароль хранителя архива — только от суперадмина (spec 0088 §3).

Ссылку нового пароля видит первым тот, кто её выдал: менеджер, задавший по ней пароль
хранителя, вошёл бы им и скачал чужие записки. Закрыты все дороги к ссылке: выданная
после назначения, выданная до него, выданная в соседнем отеле и выданная одновременно
с назначением (чередование — по `pg_locks`).
"""

# ruff: noqa: F811

from __future__ import annotations

import asyncio

from sqlalchemy import select, update

from hospitality.platform.models import MembershipStatus, StaffRole, TenantMembership, User
from hospitality.platform.staff_auth import ERR_AUTH_FORBIDDEN
from hospitality.platform.staff_memo_archive import set_memo_archive_keeper
from hospitality.platform.staff_password_reset import (
    ERR_AUTH_RESET_INVALID,
    accept_password_reset,
)
from hospitality.platform.staff_superadmin import issue_password_reset
from hospitality.platform.staff_team import change_member_access
from hospitality.shared.db import platform_session_scope
from tests.test_staff_memo_archive import (
    Team,
    _code,
    _member,
    _set,
    _tenant,
    _wait_until_a_backend_blocks,
    team,  # noqa: F401  (фикстура для pytest)
)

NEW_PASSWORD = "new-horse-battery-staple"


async def _issue(team: Team, *, actor: object = None) -> str:
    grant = await issue_password_reset(
        team.staff,
        team.tenant_id,
        actor_user_id=actor or team.manager,  # type: ignore[arg-type]
    )
    return grant.reset_token


async def test_manager_does_not_reset_a_keeper(team: Team) -> None:
    """Уровень хранителя любой: понижение или повышение менеджером двери не открывает."""
    await _set(team, team.staff)
    assert await _code(_issue(team)) == ERR_AUTH_FORBIDDEN
    for role, services in ((StaffRole.SENIOR, ["reception"]), (StaffRole.STAFF, ["reception"])):
        await change_member_access(
            team.staff, team.tenant_id, role, service_keys=services, actor_user_id=team.manager
        )
        assert await _code(_issue(team)) == ERR_AUTH_FORBIDDEN
    assert await _issue(team, actor=team.superadmin.user_id)

    await _set(team, team.staff, keeper=False)
    assert await _issue(team)


async def test_appointment_kills_links_issued_before_it(team: Team) -> None:
    token = await _issue(team)
    await _set(team, team.staff)
    assert await _code(accept_password_reset(token, password=NEW_PASSWORD)) == (
        ERR_AUTH_RESET_INVALID
    )


async def test_manager_of_another_hotel_does_not_reset_a_keeper(team: Team) -> None:
    """Новый пароль открывает учётку, а не членство: ссылка соседнего отеля — та же дверь."""
    other_tenant = await _tenant("hotel-keepers-b")
    other_manager = await _member(other_tenant, StaffRole.MANAGER)
    async with platform_session_scope() as session:
        session.add(
            TenantMembership(user_id=team.staff, tenant_id=other_tenant, role_key=StaffRole.STAFF)
        )
    await _set(team, team.staff)
    refused = issue_password_reset(team.staff, other_tenant, actor_user_id=other_manager)
    assert await _code(refused) == ERR_AUTH_FORBIDDEN

    # Отметка отозванного членства права не даёт и сброс не держит.
    async with platform_session_scope() as session:
        await session.execute(
            update(TenantMembership)
            .where(
                TenantMembership.user_id == team.staff,
                TenantMembership.tenant_id == team.tenant_id,
            )
            .values(status=MembershipStatus.REVOKED)
        )
    allowed = issue_password_reset(team.staff, other_tenant, actor_user_id=other_manager)
    # Логина в соседнем отеле у человека нет — отказ уже другой, не по отметке.
    assert await _code(allowed) == "ERR-AUTH-008"


async def test_reset_waiting_for_the_appointment_sees_the_mark(team: Team) -> None:
    """Менеджер жмёт «Сбросить пароль» во время назначения: ждёт строку учётки и читает
    отметку после неё, а не прочитанную до ожидания."""
    async with platform_session_scope() as session:
        await session.execute(select(User.id).where(User.id == team.staff).with_for_update())
        waiting = asyncio.create_task(_issue(team))
        assert await _wait_until_a_backend_blocks()
        await session.execute(
            update(TenantMembership)
            .where(TenantMembership.user_id == team.staff)
            .values(memo_archive_keeper=True)
        )
    assert await _code(waiting) == ERR_AUTH_FORBIDDEN


async def test_repeat_is_not_a_change(team: Team) -> None:
    """Повтор возвращает False — пуша о смене не будет."""
    for keeper, expected in ((True, True), (True, False), (False, True), (False, False)):
        changed = await set_memo_archive_keeper(
            team.staff, team.tenant_id, keeper=keeper, actor=team.superadmin
        )
        assert changed is expected
