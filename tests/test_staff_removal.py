"""Убрать из отеля, а не с платформы (issue #162, ADR-008 §1, ревизия 23.12.2026).

Два отеля и общий сотрудник — старая учётка с членством в обоих (кодом сегодня не
заводится, только прямым SQL — так и заводится здесь). «Отключить» менеджера и «Стереть
учётку» суперадмина одного отеля не меняют ничего в другом — в обе стороны; последнее
членство гасит учётку целиком — как в пилоте, где у учётки один отель.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import timedelta

import pytest
from sqlalchemy import select

from hospitality.platform.models import (
    MembershipStatus,
    StaffRole,
    Tenant,
    TenantMembership,
    User,
    UserIdentity,
    UserIdentityKind,
    UserStatus,
)
from hospitality.platform.staff_auth import (
    ERR_AUTH_INVALID_CREDENTIALS,
    ERR_AUTH_USER_NOT_FOUND,
    load_staff_context,
    login,
    resolve_staff_session,
)
from hospitality.platform.staff_credentials import hash_password, password_external_id
from hospitality.platform.staff_erasure import erased_members, release_hotel_logins
from hospitality.platform.staff_invites import create_invite, describe_invite
from hospitality.platform.staff_job_titles import set_member_job_title
from hospitality.platform.staff_password_reset import describe_password_reset
from hospitality.platform.staff_superadmin import erase_member, issue_password_reset
from hospitality.platform.staff_team import deactivate_member, list_tenant_members
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context
from tests.test_staff_auth import PASSWORD, _unique_ip, create_staff_user, unique_login
from tests.test_staff_superadmin import create_superadmin


@dataclass(frozen=True)
class Hotel:
    tenant_id: uuid.UUID
    slug: str
    manager_id: uuid.UUID
    shared_login: str


@dataclass(frozen=True)
class TwoHotels:
    shared_id: uuid.UUID
    hotels: tuple[Hotel, Hotel]


async def _tenant(slug: str) -> uuid.UUID:
    async with platform_session_scope() as session:
        tenant = Tenant(slug=slug, name=slug)
        session.add(tenant)
        await session.flush()
        return tenant.id


async def _join(user_id: uuid.UUID, tenant_id: uuid.UUID, staff_login: str) -> None:
    """Второе членство и логин второго отеля той же учётки — прямым SQL."""
    secret_hash = await hash_password(PASSWORD, personal=(), hotel=())
    async with platform_session_scope() as session:
        session.add_all(
            [
                UserIdentity(
                    user_id=user_id,
                    kind=UserIdentityKind.PASSWORD,
                    external_id=password_external_id(tenant_id, staff_login),
                    secret_hash=secret_hash,
                ),
                TenantMembership(user_id=user_id, tenant_id=tenant_id, role_key=StaffRole.SENIOR),
            ]
        )


@pytest.fixture
async def two_hotels(canonical_database: None) -> TwoHotels:
    hotels = []
    for slug in ("hotel-a", "hotel-b"):
        tenant_id = await _tenant(slug)
        manager_id = await create_staff_user(
            unique_login(), tenant_id=tenant_id, role=StaffRole.MANAGER
        )
        hotels.append(Hotel(tenant_id, slug, manager_id, unique_login().upper()))
    first, second = hotels
    shared_id = await create_staff_user(
        first.shared_login, tenant_id=first.tenant_id, role=StaffRole.SENIOR
    )
    await _join(shared_id, second.tenant_id, second.shared_login)
    return TwoHotels(shared_id=shared_id, hotels=(first, second))


def _sides(world: TwoHotels, acting: int) -> tuple[Hotel, Hotel]:
    return world.hotels[acting], world.hotels[1 - acting]


async def _membership(user_id: uuid.UUID, tenant_id: uuid.UUID) -> TenantMembership:
    async with platform_session_scope() as session:
        membership = await session.scalar(
            select(TenantMembership).where(
                TenantMembership.user_id == user_id, TenantMembership.tenant_id == tenant_id
            )
        )
    assert membership is not None
    return membership


async def _user(user_id: uuid.UUID) -> User:
    async with platform_session_scope() as session:
        user = await session.get(User, user_id)
    assert user is not None
    return user


async def _logs_in(hotel: Hotel) -> bool:
    try:
        await login(hotel.tenant_id, hotel.shared_login, PASSWORD, client_ip=_unique_ip())
    except AppError as error:
        assert error.code == ERR_AUTH_INVALID_CREDENTIALS
        return False
    return True


async def _opens(token: str, hotel: Hotel) -> bool:
    active = await resolve_staff_session(token)
    return active is not None and await load_staff_context(active, hotel.slug) is not None


@pytest.mark.parametrize("acting", [0, 1])
async def test_manager_removes_only_from_own_hotel(two_hotels: TwoHotels, acting: int) -> None:
    here, there = _sides(two_hotels, acting)
    shared_id = two_hotels.shared_id
    grant = await login(there.tenant_id, there.shared_login, PASSWORD, client_ip=_unique_ip())
    invite_here = await create_invite(
        here.tenant_id, StaffRole.SENIOR, "Здесь", unique_login(), invited_by=shared_id
    )
    invite_there = await create_invite(
        there.tenant_id, StaffRole.SENIOR, "Там", unique_login(), invited_by=shared_id
    )

    await deactivate_member(shared_id, here.tenant_id, actor_user_id=here.manager_id)

    assert (await _membership(shared_id, here.tenant_id)).status is MembershipStatus.REVOKED
    assert (await _membership(shared_id, there.tenant_id)).status is MembershipStatus.ACTIVE
    assert (await _user(shared_id)).status is UserStatus.ACTIVE
    # Доступ сюда закрыт следующим же запросом, туда — та же сессия и тот же логин.
    assert not await _opens(grant.session_token, here)
    assert await _opens(grant.session_token, there)
    assert not await _logs_in(here)
    assert await _logs_in(there)
    assert await describe_invite(invite_here.invite_token) is None
    assert await describe_invite(invite_there.invite_token) is not None
    listed_here = {m.user_id: m for m in await list_tenant_members(here.tenant_id)}
    listed_there = {m.user_id: m for m in await list_tenant_members(there.tenant_id)}
    assert listed_here[shared_id].membership_status is MembershipStatus.REVOKED
    assert listed_here[shared_id].user_status is UserStatus.ACTIVE
    assert listed_there[shared_id].membership_status is MembershipStatus.ACTIVE


async def test_removal_closes_reset_link_of_this_hotel(two_hotels: TwoHotels) -> None:
    """Ссылка нового пароля суперадмина к логину отеля переживала бы отзыв членства:
    новый пароль открыл бы вход, а сессия — соседний отель."""
    here, _ = _sides(two_hotels, 0)
    admin_id, _ = await create_superadmin(here.tenant_id, unique_login())
    reset = await issue_password_reset(two_hotels.shared_id, here.tenant_id, actor_user_id=admin_id)

    await deactivate_member(two_hotels.shared_id, here.tenant_id, actor_user_id=here.manager_id)

    assert await describe_password_reset(reset.reset_token) is None


async def test_removal_from_the_last_hotel_disables_the_account(two_hotels: TwoHotels) -> None:
    first, second = two_hotels.hotels
    shared_id = two_hotels.shared_id
    grant = await login(second.tenant_id, second.shared_login, PASSWORD, client_ip=_unique_ip())

    await deactivate_member(shared_id, first.tenant_id, actor_user_id=first.manager_id)
    await deactivate_member(shared_id, second.tenant_id, actor_user_id=second.manager_id)

    assert (await _user(shared_id)).status is UserStatus.DEACTIVATED
    assert await resolve_staff_session(grant.session_token) is None


@pytest.mark.parametrize("acting", [0, 1])
async def test_superadmin_erases_only_in_own_hotel(two_hotels: TwoHotels, acting: int) -> None:
    here, there = _sides(two_hotels, acting)
    shared_id = two_hotels.shared_id
    admin_id, _ = await create_superadmin(here.tenant_id, unique_login())
    await set_member_job_title(shared_id, here.tenant_id, "Здесь", actor_user_id=admin_id)
    await set_member_job_title(shared_id, there.tenant_id, "Там", actor_user_id=there.manager_id)
    grant = await login(there.tenant_id, there.shared_login, PASSWORD, client_ip=_unique_ip())

    await erase_member(shared_id, here.tenant_id, actor_user_id=admin_id)

    erased = await _membership(shared_id, here.tenant_id)
    assert erased.status is MembershipStatus.REVOKED
    assert erased.erased_at is not None and erased.job_title is None
    kept = await _membership(shared_id, there.tenant_id)
    assert kept.status is MembershipStatus.ACTIVE and kept.job_title == "Там"
    user = await _user(shared_id)
    assert user.status is UserStatus.ACTIVE and user.erased_at is None
    assert shared_id not in {m.user_id for m in await list_tenant_members(here.tenant_id)}
    assert shared_id in {m.user_id for m in await list_tenant_members(there.tenant_id)}
    assert await _opens(grant.session_token, there)
    assert not await _logs_in(here)
    assert await _logs_in(there)
    with pytest.raises(AppError) as again:
        await erase_member(shared_id, here.tenant_id, actor_user_id=admin_id)
    assert again.value.code == ERR_AUTH_USER_NOT_FOUND


async def test_erase_in_the_last_hotel_erases_the_account(two_hotels: TwoHotels) -> None:
    first, second = two_hotels.hotels
    shared_id = two_hotels.shared_id
    admin_id, _ = await create_superadmin(first.tenant_id, unique_login())
    await deactivate_member(shared_id, second.tenant_id, actor_user_id=second.manager_id)

    await erase_member(shared_id, first.tenant_id, actor_user_id=admin_id)

    user = await _user(shared_id)
    assert user.status is UserStatus.ERASED and user.erased_at is not None


async def test_retention_of_hotel_erase_stays_in_that_hotel(two_hotels: TwoHotels) -> None:
    """Spec 0105 §2.2: срок отеля — от стирания в нём; логин освобождается только его."""
    here, there = _sides(two_hotels, 0)
    shared_id = two_hotels.shared_id
    admin_id, _ = await create_superadmin(here.tenant_id, unique_login())
    await erase_member(shared_id, here.tenant_id, actor_user_id=admin_id)
    later = utc_now() + timedelta(minutes=1)

    assert await erased_members(here.tenant_id, erased_before=later) == [shared_id]
    assert await erased_members(here.tenant_id, erased_before=later - timedelta(days=1)) == []
    assert await erased_members(there.tenant_id, erased_before=later) == []
    with tenant_context(here.tenant_id):
        assert await release_hotel_logins([shared_id]) == 1
        assert await release_hotel_logins([shared_id]) == 0
    with tenant_context(there.tenant_id):
        assert await release_hotel_logins([shared_id]) == 0
    async with platform_session_scope() as session:
        logins = set(
            await session.scalars(
                select(UserIdentity.external_id).where(UserIdentity.user_id == shared_id)
            )
        )
    assert password_external_id(there.tenant_id, there.shared_login) in logins
    assert password_external_id(here.tenant_id, here.shared_login) not in logins
    assert (await _user(shared_id)).display_name == "Test Staff"
    assert await _logs_in(there)
