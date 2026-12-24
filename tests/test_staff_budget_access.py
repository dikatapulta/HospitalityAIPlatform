"""Доступ к бюджетам (spec 0093 §6): отметку `controller`/`viewer` ставит и снимает только
суперадмин, контролёров — не больше трёх, след — в журнале изменений и уведомлением основателю.
Новый пароль сотруднику с доступом выдаёт только суперадмин.

DB-тесты на временной БД (conftest); фикстура отеля — из тестов хранителя архива записок,
канон — `test_staff_timesheet_access.py`.
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid

from hospitality.platform.events import SuperadminActionKind
from hospitality.platform.models import BudgetAccess, StaffAction
from hospitality.platform.staff_actions import StaffActor
from hospitality.platform.staff_auth import ERR_AUTH_FORBIDDEN, ERR_AUTH_USER_NOT_FOUND
from hospitality.platform.staff_budget_access import (
    ERR_AUTH_BUDGET_CONTROLLERS_LIMIT,
    MAX_BUDGET_CONTROLLERS,
    budget_access,
    set_budget_access,
)
from hospitality.platform.staff_password_reset import (
    ERR_AUTH_RESET_INVALID,
    accept_password_reset,
)
from hospitality.platform.staff_superadmin import issue_password_reset
from hospitality.platform.staff_team import (
    ERR_AUTH_SELF_ACTION,
    ERR_AUTH_SUPERADMIN_TARGET,
    deactivate_member,
    list_tenant_members,
)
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

CONTROLLER = BudgetAccess.CONTROLLER
VIEWER = BudgetAccess.VIEWER


async def _set(team: Team, user_id: uuid.UUID, access: BudgetAccess | None = CONTROLLER) -> bool:
    return await set_budget_access(user_id, team.tenant_id, access=access, actor=team.superadmin)


async def test_superadmin_sets_changes_and_removes_access_with_trace(team: Team) -> None:
    """Любой уровень; повтор — не операция; каждая смена — строка журнала и уведомление."""
    assert await budget_access(team.staff, team.tenant_id) is None

    assert await _set(team, team.staff, VIEWER)
    assert not await _set(team, team.staff, VIEWER)
    assert await budget_access(team.staff, team.tenant_id) is VIEWER
    assert await _set(team, team.staff, CONTROLLER)
    assert await budget_access(team.staff, team.tenant_id) is CONTROLLER
    assert await _set(team, team.staff, None)
    assert not await _set(team, team.staff, None)
    assert await budget_access(team.staff, team.tenant_id) is None

    set_row = (StaffAction.BUDGET_ACCESS_SET, LOGIN)
    removed_row = (StaffAction.BUDGET_ACCESS_REMOVED, LOGIN)
    assert await _journal(team.tenant_id) == [set_row, set_row, removed_row]
    alerts = await _alerts()
    assert [(alert["kind"], alert["target_user_id"]) for alert in alerts] == [
        (SuperadminActionKind.BUDGET_ACCESS_SET.value, str(team.staff)),
        (SuperadminActionKind.BUDGET_ACCESS_SET.value, str(team.staff)),
        (SuperadminActionKind.BUDGET_ACCESS_REMOVED.value, str(team.staff)),
    ]


async def test_only_superadmin_sets_the_mark_and_not_for_superadmins(team: Team) -> None:
    """Менеджер не даёт доступ ни себе, ни другому — иначе назначил бы себя и поднял лимит;
    суперадмин — ни себе, ни второму суперадмину."""
    manager = StaffActor(user_id=team.manager, display_name="Менеджер", login="MNGR")
    for target in (team.manager, team.staff):
        refused = set_budget_access(target, team.tenant_id, access=CONTROLLER, actor=manager)
        assert await _code(refused) == ERR_AUTH_FORBIDDEN
    assert await _code(_set(team, team.superadmin.user_id)) == ERR_AUTH_SELF_ACTION
    second_superadmin, _ = await create_superadmin(team.tenant_id, "SUPS")
    assert await _code(_set(team, second_superadmin)) == ERR_AUTH_SUPERADMIN_TARGET
    assert await budget_access(team.manager, team.tenant_id) is None
    assert await _journal(team.tenant_id) == []
    assert await _alerts() == []


async def test_controllers_are_limited_viewers_are_not(team: Team) -> None:
    """Контролёров — не больше трёх; наблюдатели места не занимают; отключённый — тоже;
    другой отель — свой счёт."""
    extra = [await _member(team.tenant_id) for _ in range(3)]
    controllers = [team.staff, team.senior, team.manager]
    assert len(controllers) == MAX_BUDGET_CONTROLLERS
    for user_id in controllers:
        await _set(team, user_id)
    assert await _code(_set(team, extra[0])) == ERR_AUTH_BUDGET_CONTROLLERS_LIMIT
    for user_id in extra:
        await _set(team, user_id, VIEWER)
    assert await budget_access(extra[0], team.tenant_id) is VIEWER

    await deactivate_member(team.staff, team.tenant_id, actor_user_id=team.manager)
    assert await budget_access(team.staff, team.tenant_id) is None
    await _set(team, extra[0])
    await _set(team, team.staff, None)

    other_tenant = await _tenant("hotel-budgets-b")
    other_staff = await _member(other_tenant)
    await set_budget_access(other_staff, other_tenant, access=CONTROLLER, actor=team.superadmin)
    assert await budget_access(other_staff, other_tenant) is CONTROLLER
    assert await budget_access(other_staff, team.tenant_id) is None


async def test_disabled_or_foreign_member_gets_no_access(team: Team) -> None:
    await deactivate_member(team.staff, team.tenant_id, actor_user_id=team.manager)
    assert await _code(_set(team, team.staff, VIEWER)) == ERR_AUTH_USER_NOT_FOUND
    foreign = await _member(await _tenant("hotel-budgets-b"))
    assert await _code(_set(team, foreign)) == ERR_AUTH_USER_NOT_FOUND


async def _issue(team: Team, actor: uuid.UUID) -> str:
    grant = await issue_password_reset(team.staff, team.tenant_id, actor_user_id=actor)
    return grant.reset_token


async def test_manager_does_not_reset_a_member_with_access(team: Team) -> None:
    """Менеджер, выдавший ссылку, вошёл бы контролёром под чужой учёткой: выдаёт суперадмин.
    Выдача доступа гасит ссылку, выданную до неё."""
    token = await _issue(team, team.manager)
    await _set(team, team.staff, VIEWER)
    assert await _code(accept_password_reset(token, password="new-horse-battery-staple")) == (
        ERR_AUTH_RESET_INVALID
    )
    assert await _code(_issue(team, team.manager)) == ERR_AUTH_FORBIDDEN
    assert await _issue(team, team.superadmin.user_id)
    members = {member.user_id: member for member in await list_tenant_members(team.tenant_id)}
    assert members[team.staff].budget_access is VIEWER

    await _set(team, team.staff, None)
    assert await _issue(team, team.manager)
