"""Хранитель архива служебных записок (spec 0088 §3): ставит и снимает только суперадмин,
не больше двух на отель, след — в журнале изменений и уведомлением основателю. Суперадмин
отеля — хранитель по умолчанию, без отметки и вне предела двух (#1358). Флаг допсоглашения
№ 1 поднимает предел до пяти (#1396).

DB-тесты на временной БД (conftest); гонка двух назначений — чередованием по `pg_locks`.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass

import pytest
from sqlalchemy import select, text, update

from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.events import SuperadminActionKind
from hospitality.platform.models import (
    MembershipStatus,
    StaffAction,
    StaffActionLog,
    StaffRole,
    Tenant,
    TenantMembership,
    User,
    UserStatus,
)
from hospitality.platform.staff_actions import StaffActor
from hospitality.platform.staff_auth import ERR_AUTH_FORBIDDEN, ERR_AUTH_USER_NOT_FOUND
from hospitality.platform.staff_memo_archive import (
    ERR_AUTH_ARCHIVE_KEEPERS_LIMIT,
    MemoArchiveAccess,
    memo_archive_access,
    set_memo_archive_keeper,
    superadmin_ids,
)
from hospitality.platform.staff_superadmin import erase_member
from hospitality.platform.staff_team import (
    ERR_AUTH_SELF_ACTION,
    ERR_AUTH_SUPERADMIN_TARGET,
    deactivate_member,
    list_tenant_members,
)
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.events import OutboxEvent
from hospitality.shared.tenancy import tenant_context
from tests.test_staff_auth import create_staff_user, unique_login
from tests.test_staff_superadmin import create_superadmin

LOGIN = "SUPR"


@dataclass(frozen=True)
class Team:
    tenant_id: uuid.UUID
    superadmin: StaffActor
    manager: uuid.UUID
    senior: uuid.UUID
    staff: uuid.UUID


async def _tenant(slug: str) -> uuid.UUID:
    async with platform_session_scope() as session:
        row = Tenant(slug=slug, name=slug)
        session.add(row)
        await session.flush()
        return row.id


async def _member(tenant_id: uuid.UUID, role: StaffRole = StaffRole.STAFF) -> uuid.UUID:
    return await create_staff_user(unique_login(), tenant_id=tenant_id, role=role)


@pytest.fixture
async def team(canonical_database: None) -> Team:
    tenant_id = await _tenant("hotel-keepers")
    superadmin_id, _ = await create_superadmin(tenant_id, LOGIN)
    return Team(
        tenant_id=tenant_id,
        superadmin=StaffActor(user_id=superadmin_id, display_name="Основатель", login=LOGIN),
        manager=await _member(tenant_id, StaffRole.MANAGER),
        senior=await _member(tenant_id, StaffRole.SENIOR),
        staff=await _member(tenant_id),
    )


async def _set(team: Team, user_id: uuid.UUID, *, keeper: bool = True) -> None:
    await set_memo_archive_keeper(user_id, team.tenant_id, keeper=keeper, actor=team.superadmin)


async def _code(call: object) -> str:
    with pytest.raises(AppError) as error:
        await call  # type: ignore[misc]
    return error.value.code


async def _is_keeper(user_id: uuid.UUID, tenant_id: uuid.UUID) -> bool:
    return await memo_archive_access(user_id, tenant_id) is MemoArchiveAccess.KEEPER


async def _keepers(team: Team) -> set[uuid.UUID]:
    members = await list_tenant_members(team.tenant_id)
    return {member.user_id for member in members if member.memo_archive_keeper}


async def _journal(tenant_id: uuid.UUID) -> list[tuple[StaffAction, str | None]]:
    with tenant_context(tenant_id):
        async with session_scope() as session:
            rows = await session.scalars(
                select(StaffActionLog).order_by(StaffActionLog.occurred_at, StaffActionLog.id)
            )
            return [(row.action, row.actor_login) for row in rows]


async def _alerts() -> list[dict[str, object]]:
    async with platform_session_scope() as session:
        rows = await session.scalars(
            select(OutboxEvent)
            .where(OutboxEvent.event_name == "staff.superadmin_acted")
            .order_by(OutboxEvent.occurred_at)
        )
        return [row.payload for row in rows]


async def test_superadmin_sets_and_removes_keeper_with_trace(team: Team) -> None:
    """Любой уровень; повтор — не операция; каждая смена — строка журнала и уведомление."""
    assert not await _is_keeper(team.staff, team.tenant_id)

    await _set(team, team.staff)
    await _set(team, team.staff)
    assert await _is_keeper(team.staff, team.tenant_id)
    assert await _keepers(team) == {team.staff}
    await _set(team, team.manager)
    assert await _keepers(team) == {team.staff, team.manager}
    await _set(team, team.staff, keeper=False)
    assert not await _is_keeper(team.staff, team.tenant_id)

    set_row = (StaffAction.MEMO_ARCHIVE_KEEPER_SET, LOGIN)
    removed_row = (StaffAction.MEMO_ARCHIVE_KEEPER_REMOVED, LOGIN)
    assert await _journal(team.tenant_id) == [set_row, set_row, removed_row]
    alerts = await _alerts()
    assert [(alert["kind"], alert["target_user_id"], alert["target_role"]) for alert in alerts] == [
        (SuperadminActionKind.MEMO_ARCHIVE_KEEPER_SET.value, str(team.staff), "staff"),
        (SuperadminActionKind.MEMO_ARCHIVE_KEEPER_SET.value, str(team.manager), "manager"),
        (SuperadminActionKind.MEMO_ARCHIVE_KEEPER_REMOVED.value, str(team.staff), "staff"),
    ]
    assert {alert["actor_user_id"] for alert in alerts} == {str(team.superadmin.user_id)}


async def test_only_superadmin_sets_the_mark(team: Team) -> None:
    """Менеджер не назначает ни себя, ни другого; суперадмин — ни себя, ни второго."""
    manager = StaffActor(user_id=team.manager, display_name="Менеджер", login="MNGR")
    for target in (team.manager, team.staff):
        refused = set_memo_archive_keeper(target, team.tenant_id, keeper=True, actor=manager)
        assert await _code(refused) == ERR_AUTH_FORBIDDEN
    assert await _code(_set(team, team.superadmin.user_id)) == ERR_AUTH_SELF_ACTION
    second_superadmin, _ = await create_superadmin(team.tenant_id, "SUPS")
    assert await _code(_set(team, second_superadmin)) == ERR_AUTH_SUPERADMIN_TARGET
    assert await _keepers(team) == set()
    assert await _journal(team.tenant_id) == []
    assert await _alerts() == []


async def test_third_keeper_is_refused_until_a_place_is_free(team: Team) -> None:
    await _set(team, team.staff)
    await _set(team, team.senior)
    assert await _code(_set(team, team.manager)) == ERR_AUTH_ARCHIVE_KEEPERS_LIMIT
    assert await _keepers(team) == {team.staff, team.senior}

    # Отключённый права не имеет и места не занимает; отметку с него снять можно.
    await deactivate_member(team.staff, team.tenant_id, actor_user_id=team.manager)
    assert not await _is_keeper(team.staff, team.tenant_id)
    await _set(team, team.manager)
    await _set(team, team.staff, keeper=False)
    assert await _keepers(team) == {team.senior, team.manager}

    # Хранители другого отеля здесь места не занимают.
    other_tenant = await _tenant("hotel-keepers-b")
    other_staff = await _member(other_tenant)
    await set_memo_archive_keeper(other_staff, other_tenant, keeper=True, actor=team.superadmin)
    assert await _is_keeper(other_staff, other_tenant)
    assert not await _is_keeper(other_staff, team.tenant_id)
    assert not await _is_keeper(team.senior, other_tenant)


async def test_addendum_flag_raises_the_limit_to_five(team: Team) -> None:
    """Допсоглашение № 1 (#1396): флаг отеля — пять хранителей, без него — два."""

    async def configure(*, extended: bool) -> None:
        async with platform_session_scope() as session:
            await store_tenant_config(
                session,
                team.tenant_id,
                TenantConfig(
                    profile=HotelProfile(city="Almaty", country_code="KZ"),
                    timezone="Asia/Almaty",
                    default_language="ru",
                    memos_enabled=True,
                    memo_archive_selection_enabled=extended,
                ),
            )

    extra = [await _member(team.tenant_id) for _ in range(3)]
    await configure(extended=False)
    await _set(team, team.staff)
    await _set(team, team.senior)
    assert await _code(_set(team, team.manager)) == ERR_AUTH_ARCHIVE_KEEPERS_LIMIT

    await configure(extended=True)
    for user_id in (team.manager, *extra[:2]):
        await _set(team, user_id)
    assert await _code(_set(team, extra[2])) == ERR_AUTH_ARCHIVE_KEEPERS_LIMIT
    assert await _keepers(team) == {team.staff, team.senior, team.manager, *extra[:2]}

    # Флаг сняли — назначенные остаются, нового сверх двух нет, снять можно.
    await configure(extended=False)
    assert await _is_keeper(extra[0], team.tenant_id)
    await _set(team, extra[0], keeper=False)
    assert await _code(_set(team, extra[0])) == ERR_AUTH_ARCHIVE_KEEPERS_LIMIT


async def test_disabled_or_foreign_member_is_not_appointed(team: Team) -> None:
    await deactivate_member(team.staff, team.tenant_id, actor_user_id=team.manager)
    assert await _code(_set(team, team.staff)) == ERR_AUTH_USER_NOT_FOUND
    foreign = await _member(await _tenant("hotel-keepers-b"))
    assert await _code(_set(team, foreign)) == ERR_AUTH_USER_NOT_FOUND
    assert await _keepers(team) == set()


async def test_erased_keeper_loses_the_right(team: Team) -> None:
    await _set(team, team.staff)
    await erase_member(team.staff, team.tenant_id, actor_user_id=team.superadmin.user_id)
    assert not await _is_keeper(team.staff, team.tenant_id)


async def test_revoked_membership_or_disabled_account_alone_loses_the_right(team: Team) -> None:
    """Вывели из отеля при живой учётке или погасили учётку при живом членстве."""
    await _set(team, team.staff)
    await _set(team, team.senior)
    async with platform_session_scope() as session:
        await session.execute(
            update(TenantMembership)
            .where(TenantMembership.user_id == team.staff)
            .values(status=MembershipStatus.REVOKED)
        )
        await session.execute(
            update(User).where(User.id == team.senior).values(status=UserStatus.DEACTIVATED)
        )
    assert not await _is_keeper(team.staff, team.tenant_id)
    assert not await _is_keeper(team.senior, team.tenant_id)


async def test_superadmin_is_a_keeper_by_default_outside_the_limit(team: Team) -> None:
    """Суперадмин отеля — хранитель без отметки (#1358); места из двух он не занимает, а
    отметка, поставленная ему мимо кода, ничего не меняет."""
    superadmin = team.superadmin.user_id
    assert await memo_archive_access(superadmin, team.tenant_id) is MemoArchiveAccess.SUPERADMIN
    assert await memo_archive_access(team.manager, team.tenant_id) is None
    await _set(team, team.staff)
    await _set(team, team.senior)
    assert await _code(_set(team, team.manager)) == ERR_AUTH_ARCHIVE_KEEPERS_LIMIT
    async with platform_session_scope() as session:
        await session.execute(
            update(TenantMembership)
            .where(TenantMembership.user_id == superadmin)
            .values(memo_archive_keeper=True)
        )
    await _set(team, team.staff, keeper=False)
    await _set(team, team.manager)  # отметка суперадмина места не заняла
    assert await _keepers(team) == {team.senior, team.manager, superadmin}
    assert await memo_archive_access(superadmin, team.tenant_id) is MemoArchiveAccess.SUPERADMIN
    assert await superadmin_ids([superadmin, team.manager, team.senior]) == {superadmin}
    assert await superadmin_ids([]) == frozenset()


async def test_superadmin_of_another_hotel_or_gone_has_no_archive(team: Team) -> None:
    """Право суперадмина — членством в этом отеле: чужой отель, отозванное членство и
    погашенная учётка — None."""
    other_tenant = await _tenant("hotel-keepers-b")
    other_superadmin, _ = await create_superadmin(other_tenant, "SUPB")
    assert await memo_archive_access(other_superadmin, team.tenant_id) is None
    assert await memo_archive_access(team.superadmin.user_id, other_tenant) is None
    async with platform_session_scope() as session:
        await session.execute(
            update(TenantMembership)
            .where(TenantMembership.user_id == other_superadmin)
            .values(status=MembershipStatus.REVOKED)
        )
        await session.execute(
            update(User)
            .where(User.id == team.superadmin.user_id)
            .values(status=UserStatus.DEACTIVATED)
        )
    assert await memo_archive_access(other_superadmin, other_tenant) is None
    assert await memo_archive_access(team.superadmin.user_id, team.tenant_id) is None


async def _wait_until_a_backend_blocks(*, timeout_seconds: float = 5.0) -> bool:
    """Канон `tests/test_tenant_config.py`: дождаться соединения, вставшего на блокировку."""
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    while asyncio.get_running_loop().time() < deadline:
        async with platform_session_scope() as session:
            blocked = await session.scalar(
                text(
                    "SELECT count(*) FROM pg_locks lock_row "
                    "JOIN pg_stat_activity backend ON backend.pid = lock_row.pid "
                    "WHERE NOT lock_row.granted AND backend.datname = current_database()"
                )
            )
        if blocked:
            return True
        await asyncio.sleep(0.05)
    return False


async def test_two_appointments_at_once_never_make_a_third_keeper(team: Team) -> None:
    """Второе назначение ждёт строку отеля и считает хранителей заново."""
    await _set(team, team.staff)
    async with platform_session_scope() as session:
        await session.execute(
            select(Tenant.id).where(Tenant.id == team.tenant_id).with_for_update(key_share=True)
        )
        waiting = asyncio.create_task(_set(team, team.manager))
        assert await _wait_until_a_backend_blocks()
        await session.execute(
            update(TenantMembership)
            .where(TenantMembership.user_id == team.senior)
            .values(memo_archive_keeper=True)
        )
    assert await _code(waiting) == ERR_AUTH_ARCHIVE_KEEPERS_LIMIT
    assert await _keepers(team) == {team.staff, team.senior}
