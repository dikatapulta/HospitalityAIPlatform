"""Ссылка нового пароля, отключение и снятие с «Менеджера» — только с паролем того, кто
действует, и со строкой журнала изменений (sec#30, дополнение к #970).

Без пароля и с неверным — ERR-AUTH-017 и ничего не сделано; с паролем — действие
и строка журнала от того, кто действовал. Карточка показывает форму пароля у каждой
из трёх кнопок. Остальные смены уровня пароля по-прежнему не спрашивают —
`test_team_manager_password.py::test_other_levels_need_no_password`.
"""

from __future__ import annotations

import uuid

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from hospitality.modules.requests import api as requests_api
from hospitality.platform import staff_team
from hospitality.platform.models import (
    StaffAction,
    StaffActionLog,
    StaffPasswordReset,
    StaffRole,
    UserStatus,
)
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel, submit_login
from tests.test_staff_auth import PASSWORD, create_staff_user, unique_login

SAME_ORIGIN = {"origin": "https://test"}
TEAM_API = f"/staff/{HOTEL_SLUG}/api/team"
WRONG = "wrong-password!"


@pytest.fixture(autouse=True)
async def _reception(portal_hotel: PortalHotel) -> None:
    with tenant_context(portal_hotel.tenant_id):
        await requests_api.create_category(
            requests_api.RequestCategoryCreate(key="reception", name="Ресепшен")
        )


async def _post(
    client: AsyncClient, path: str, payload: dict[str, object], password: str | None
) -> httpx.Response:
    body = payload if password is None else {**payload, "password": password}
    return await client.post(f"{TEAM_API}{path}", json=body, headers=SAME_ORIGIN)


def _password_refused(response: httpx.Response) -> bool:
    error = response.json().get("error") or {}
    reason = (error.get("details") or [{}])[0].get("reason")
    return response.status_code == 403 and (error.get("code"), reason) == (
        "ERR-AUTH-017",
        "password",
    )


async def _journal(tenant_id: uuid.UUID) -> list[tuple[StaffAction, str | None]]:
    with tenant_context(tenant_id):
        async with session_scope() as session:
            rows = await session.scalars(
                select(StaffActionLog).order_by(StaffActionLog.occurred_at, StaffActionLog.id)
            )
            return [(row.action, row.actor_login) for row in rows]


async def _resets() -> int:
    async with platform_session_scope() as session:
        return int(await session.scalar(select(func.count()).select_from(StaffPasswordReset)) or 0)


async def test_reset_deactivate_and_lowering_need_the_actors_password(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    tenant_id = portal_hotel.tenant_id
    staff = await create_staff_user(
        unique_login(), tenant_id=tenant_id, role=StaffRole.STAFF, service_keys=("reception",)
    )
    manager = await create_staff_user(unique_login(), tenant_id=tenant_id, role=StaffRole.MANAGER)
    lowered: dict[str, object] = {"role_key": "senior", "service_keys": ["reception"]}
    await submit_login(client, portal_hotel.login)

    for password in (None, "", WRONG):
        assert _password_refused(
            await _post(client, f"/members/{staff}/password-reset", {}, password)
        )
        assert _password_refused(await _post(client, f"/members/{staff}/deactivate", {}, password))
        assert _password_refused(
            await _post(client, f"/members/{manager}/access", lowered, password)
        )
    members = {member.user_id: member for member in await staff_team.list_tenant_members(tenant_id)}
    assert members[staff].user_status is UserStatus.ACTIVE
    assert members[manager].role_key is StaffRole.MANAGER
    assert await _resets() == 0
    assert await _journal(tenant_id) == []

    issued = await _post(client, f"/members/{staff}/password-reset", {}, PASSWORD)
    assert issued.status_code == 200 and issued.json()["reset_url"]
    assert (await _post(client, f"/members/{manager}/access", lowered, PASSWORD)).status_code == 200
    assert (await _post(client, f"/members/{staff}/deactivate", {}, PASSWORD)).status_code == 200

    members = {member.user_id: member for member in await staff_team.list_tenant_members(tenant_id)}
    assert members[staff].user_status is UserStatus.DEACTIVATED
    assert members[manager].role_key is StaffRole.SENIOR
    by = portal_hotel.login
    assert await _journal(tenant_id) == [
        (StaffAction.MEMBER_PASSWORD_RESET_ISSUED, by),
        (StaffAction.MANAGER_ROLE_REMOVED, by),
        (StaffAction.MEMBER_DEACTIVATED, by),
    ]
    changes = (await client.get(f"/staff/{HOTEL_SLUG}/changes")).text
    for label in ("Выдана ссылка нового пароля", "Снят менеджер", "Отключён сотрудник"):
        assert label in changes


async def test_card_offers_password_forms(client: AsyncClient, portal_hotel: PortalHotel) -> None:
    tenant_id = portal_hotel.tenant_id
    await create_staff_user(
        unique_login(), tenant_id=tenant_id, role=StaffRole.STAFF, service_keys=("reception",)
    )
    await create_staff_user(unique_login(), tenant_id=tenant_id, role=StaffRole.MANAGER)
    await submit_login(client, portal_hotel.login)

    page = (await client.get(f"/staff/{HOTEL_SLUG}/team")).text
    assert page.count('data-confirm-password="reset-password"') == 1
    assert page.count('data-confirm-password="deactivate"') == 2
    assert 'data-current-role="manager"' in page
    assert "Уровень менеджера меняется только с вашим паролем" in page
