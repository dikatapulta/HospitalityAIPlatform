"""Доступ к табелю (spec 0096 §8): отметку `keeper`/`viewer` ставит и снимает только суперадмин,
ведущих — не больше `timesheet.max_keepers`, след — в журнале изменений и уведомлением основателю.
Новый пароль сотруднику с доступом выдаёт только суперадмин.

DB-тесты на временной БД (conftest); фикстура отеля — из тестов хранителя архива записок.
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid

from sqlalchemy import update

from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.events import SuperadminActionKind
from hospitality.platform.models import (
    MembershipStatus,
    StaffAction,
    TenantMembership,
    User,
    UserStatus,
)
from hospitality.platform.staff_actions import StaffActor
from hospitality.platform.staff_auth import ERR_AUTH_FORBIDDEN, ERR_AUTH_USER_NOT_FOUND
from hospitality.platform.staff_password_reset import (
    ERR_AUTH_RESET_INVALID,
    accept_password_reset,
)
from hospitality.platform.staff_superadmin import erase_member, issue_password_reset
from hospitality.platform.staff_team import (
    ERR_AUTH_SELF_ACTION,
    ERR_AUTH_SUPERADMIN_TARGET,
    deactivate_member,
    list_tenant_members,
)
from hospitality.platform.staff_timesheet_access import (
    ERR_AUTH_TIMESHEET_KEEPERS_LIMIT,
    set_timesheet_access,
    timesheet_access,
)
from hospitality.platform.timesheet_access import TimesheetAccess
from hospitality.platform.timesheet_config import TimesheetConfig
from hospitality.shared.db import platform_session_scope
from tests.test_staff_memo_archive import (
    LOGIN,
    Team,
    _alerts,
    _code,
    _journal,
    _member,
    _tenant,
    team,  # noqa: F401  (фикстура для pytest)
)
from tests.test_staff_superadmin import create_superadmin

KEEPER = TimesheetAccess.KEEPER
VIEWER = TimesheetAccess.VIEWER


async def _set(team: Team, user_id: uuid.UUID, access: TimesheetAccess | None = KEEPER) -> bool:
    return await set_timesheet_access(user_id, team.tenant_id, access=access, actor=team.superadmin)


async def _configure(team: Team, *, max_keepers: int) -> None:
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            team.tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
                timesheet_enabled=True,
                timesheet=TimesheetConfig(max_keepers=max_keepers),
            ),
        )


async def test_superadmin_sets_changes_and_removes_access_with_trace(team: Team) -> None:
    """Любой уровень; повтор — не операция; каждая смена — строка журнала и уведомление."""
    assert await timesheet_access(team.staff, team.tenant_id) is None

    assert await _set(team, team.staff, VIEWER)
    assert not await _set(team, team.staff, VIEWER)
    assert await timesheet_access(team.staff, team.tenant_id) is VIEWER
    assert await _set(team, team.staff, KEEPER)
    assert await timesheet_access(team.staff, team.tenant_id) is KEEPER
    assert await _set(team, team.staff, None)
    assert not await _set(team, team.staff, None)
    assert await timesheet_access(team.staff, team.tenant_id) is None

    set_row = (StaffAction.TIMESHEET_ACCESS_SET, LOGIN)
    removed_row = (StaffAction.TIMESHEET_ACCESS_REMOVED, LOGIN)
    assert await _journal(team.tenant_id) == [set_row, set_row, removed_row]
    alerts = await _alerts()
    assert [(alert["kind"], alert["target_user_id"], alert["target_role"]) for alert in alerts] == [
        (SuperadminActionKind.TIMESHEET_ACCESS_SET.value, str(team.staff), "staff"),
        (SuperadminActionKind.TIMESHEET_ACCESS_SET.value, str(team.staff), "staff"),
        (SuperadminActionKind.TIMESHEET_ACCESS_REMOVED.value, str(team.staff), "staff"),
    ]
    members = {member.user_id: member for member in await list_tenant_members(team.tenant_id)}
    assert not members[team.staff].timesheet_access


async def test_only_superadmin_sets_the_mark_and_not_for_superadmins(team: Team) -> None:
    """Менеджер не даёт доступ ни себе, ни другому; суперадмин — ни себе, ни второму;
    у суперадмина доступа по умолчанию нет — он настраивает терминалы, а не читает табель."""
    manager = StaffActor(user_id=team.manager, display_name="Менеджер", login="MNGR")
    for target in (team.manager, team.staff):
        refused = set_timesheet_access(target, team.tenant_id, access=KEEPER, actor=manager)
        assert await _code(refused) == ERR_AUTH_FORBIDDEN
    assert await _code(_set(team, team.superadmin.user_id)) == ERR_AUTH_SELF_ACTION
    second_superadmin, _ = await create_superadmin(team.tenant_id, "SUPS")
    assert await _code(_set(team, second_superadmin)) == ERR_AUTH_SUPERADMIN_TARGET
    assert await timesheet_access(team.superadmin.user_id, team.tenant_id) is None
    assert await timesheet_access(team.manager, team.tenant_id) is None
    assert await _journal(team.tenant_id) == []
    assert await _alerts() == []


async def test_keepers_are_limited_viewers_are_not(team: Team) -> None:
    """Предел — из настроек отеля; смотрящие места не занимают; другой отель — свой счёт."""
    await _configure(team, max_keepers=2)
    extra = [await _member(team.tenant_id) for _ in range(2)]
    await _set(team, team.staff)
    await _set(team, team.senior)
    assert await _code(_set(team, team.manager)) == ERR_AUTH_TIMESHEET_KEEPERS_LIMIT
    for user_id in (team.manager, *extra):
        await _set(team, user_id, VIEWER)
    # Смотрящего сделать ведущим нельзя, пока места нет; освободили — можно.
    assert await _code(_set(team, team.manager)) == ERR_AUTH_TIMESHEET_KEEPERS_LIMIT
    assert await timesheet_access(team.manager, team.tenant_id) is VIEWER

    # Отключённый права не имеет и места не занимает; отметку с него снять можно.
    await deactivate_member(team.staff, team.tenant_id, actor_user_id=team.manager)
    assert await timesheet_access(team.staff, team.tenant_id) is None
    await _set(team, team.manager)
    await _set(team, team.staff, None)

    other_tenant = await _tenant("hotel-keepers-b")
    other_staff = await _member(other_tenant)
    await set_timesheet_access(other_staff, other_tenant, access=KEEPER, actor=team.superadmin)
    assert await timesheet_access(other_staff, other_tenant) is KEEPER
    assert await timesheet_access(other_staff, team.tenant_id) is None
    assert await timesheet_access(team.senior, other_tenant) is None


async def test_default_limit_is_five_without_config(team: Team) -> None:
    extra = [await _member(team.tenant_id) for _ in range(3)]
    for user_id in (team.staff, team.senior, *extra[:2], team.manager):
        await _set(team, user_id)
    assert await _code(_set(team, extra[2])) == ERR_AUTH_TIMESHEET_KEEPERS_LIMIT


async def test_disabled_or_foreign_member_gets_no_access(team: Team) -> None:
    await deactivate_member(team.staff, team.tenant_id, actor_user_id=team.manager)
    assert await _code(_set(team, team.staff, VIEWER)) == ERR_AUTH_USER_NOT_FOUND
    foreign = await _member(await _tenant("hotel-keepers-b"))
    assert await _code(_set(team, foreign)) == ERR_AUTH_USER_NOT_FOUND


async def test_erased_revoked_or_disabled_loses_access(team: Team) -> None:
    await _set(team, team.staff)
    await _set(team, team.senior, VIEWER)
    await _set(team, team.manager)
    async with platform_session_scope() as session:
        await session.execute(
            update(TenantMembership)
            .where(TenantMembership.user_id == team.staff)
            .values(status=MembershipStatus.REVOKED)
        )
        await session.execute(
            update(User).where(User.id == team.senior).values(status=UserStatus.DEACTIVATED)
        )
    await erase_member(team.manager, team.tenant_id, actor_user_id=team.superadmin.user_id)
    for user_id in (team.staff, team.senior, team.manager):
        assert await timesheet_access(user_id, team.tenant_id) is None


async def test_unknown_value_is_no_access(team: Team) -> None:
    """Значение, записанное более новым образом, — не доступ, а не падение."""
    async with platform_session_scope() as session:
        await session.execute(
            update(TenantMembership)
            .where(TenantMembership.user_id == team.staff)
            .values(timesheet_access="auditor")
        )
    assert await timesheet_access(team.staff, team.tenant_id) is None


async def _issue(team: Team, actor: uuid.UUID) -> str:
    grant = await issue_password_reset(team.staff, team.tenant_id, actor_user_id=actor)
    return grant.reset_token


async def test_manager_does_not_reset_a_member_with_access(team: Team) -> None:
    """Менеджер, выдавший ссылку, вошёл бы в табель под чужой учёткой: выдаёт суперадмин.
    Выдача доступа гасит ссылку, выданную до неё."""
    token = await _issue(team, team.manager)
    await _set(team, team.staff, VIEWER)
    assert await _code(accept_password_reset(token, password="new-horse-battery-staple")) == (
        ERR_AUTH_RESET_INVALID
    )
    assert await _code(_issue(team, team.manager)) == ERR_AUTH_FORBIDDEN
    assert await _issue(team, team.superadmin.user_id)
    members = {member.user_id: member for member in await list_tenant_members(team.tenant_id)}
    assert members[team.staff].timesheet_access

    await _set(team, team.staff, None)
    assert await _issue(team, team.manager)
