"""Старая ссылка отеля, где членства уже нет (#1943, spec 0037 §3): свежий вход и
«Обзор» этого отеля ведут на `/staff/` — в свой кабинет или к выбору; членств нет
нигде — прежнее «Нет доступа», без петли; вложенные страницы чужого отеля — 403.
"""

from __future__ import annotations

from httpx import AsyncClient
from sqlalchemy import update

from hospitality.platform.models import MembershipStatus, StaffRole, Tenant, TenantMembership
from hospitality.shared.db import platform_session_scope
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel, submit_login

HOME = f"/staff/{HOTEL_SLUG}"


async def _move_out(hotel: PortalHotel, *other_slugs: str) -> None:
    """Членство в отеле входа отозвано, в каждом из `other_slugs` — активное."""
    async with platform_session_scope() as session:
        for slug in other_slugs:
            tenant = Tenant(slug=slug, name=f"Hotel {slug}")
            session.add(tenant)
            await session.flush()
            session.add(
                TenantMembership(
                    user_id=hotel.user_id, tenant_id=tenant.id, role_key=StaffRole.STAFF
                )
            )
        await session.execute(
            update(TenantMembership)
            .where(
                TenantMembership.user_id == hotel.user_id,
                TenantMembership.tenant_id == hotel.tenant_id,
            )
            .values(status=MembershipStatus.REVOKED)
        )


async def test_one_membership_elsewhere_login_and_home_lead_to_own_cabinet(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _move_out(portal_hotel, "hotel-b")

    login = await submit_login(client, portal_hotel.login)
    assert login.status_code == 303
    assert login.headers["location"] == "/staff/"
    cabinet = await client.get("/staff/")
    assert cabinet.status_code == 303
    assert cabinet.headers["location"] == "/staff/hotel-b"

    home = await client.get(HOME)  # живая сессия, старая закладка
    assert home.status_code == 303
    assert home.headers["location"] == "/staff/"
    # Вложенная страница и JSON-действие чужого отеля — прежние 403.
    assert (await client.get(f"{HOME}/requests")).status_code == 403
    assert (await client.get(f"{HOME}/api/requests/signal")).status_code == 403


async def test_several_memberships_elsewhere_login_goes_to_choice(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _move_out(portal_hotel, "hotel-b", "hotel-c")

    login = await submit_login(client, portal_hotel.login)
    assert login.headers["location"] == "/staff/"
    choice = await client.get("/staff/")
    assert choice.status_code == 200
    assert "Hotel hotel-b" in choice.text and "Hotel hotel-c" in choice.text
    # «Обзор» не уводит: выбор показал бы тот же список, кнопка «В мой кабинет» — на 403.
    home = await client.get(HOME)
    assert home.status_code == 403
    assert 'href="/staff/">В мой кабинет' in home.text


async def test_no_membership_anywhere_stays_forbidden_without_loop(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _move_out(portal_hotel)

    login = await submit_login(client, portal_hotel.login)
    assert login.status_code == 303
    assert login.headers["location"] == HOME
    home = await client.get(HOME)
    assert home.status_code == 403
    assert "Войти в этот отель под другим логином" in home.text


async def test_wrong_role_keeps_forbidden_page(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """«Не та роль»: членство в этом отеле есть — 403 без редиректа, даже при одном
    членстве (ссылка «В мой кабинет» вела бы сюда же)."""
    async with platform_session_scope() as session:
        await session.execute(
            update(TenantMembership)
            .where(TenantMembership.user_id == portal_hotel.user_id)
            .values(role_key=StaffRole.STAFF)
        )
    login = await submit_login(client, portal_hotel.login)
    assert login.headers["location"] != "/staff/"
    forbidden = await client.get(f"{HOME}/team")
    assert forbidden.status_code == 403
    assert (await client.get(HOME)).status_code == 200


async def test_switch_login_form_is_unchanged(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _move_out(portal_hotel, "hotel-b")
    await submit_login(client, portal_hotel.login)
    form = await client.get(f"{HOME}/login?switch=1")
    assert form.status_code == 200
    assert 'name="password"' in form.text
