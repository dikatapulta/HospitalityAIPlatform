"""Шаг 5 мастера «Менеджер» (spec 0097 §4 п. 5, §10 «Первый менеджер»).

Приглашение уровня «Менеджер» от оператора — строка, уведомление основателю, ссылка один
раз и одноразово; у отеля с активным менеджером — отказ ERR-AUTH-024 до записи; «Новая
ссылка» гасит прежнюю и не годится для приглашения другого уровня; CSRF-щит каждой формы.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select

from hospitality.platform.config import TenantConfig, store_tenant_config
from hospitality.platform.models import StaffInvite, StaffRole, Tenant, UserIdentity
from hospitality.platform.operator_auth import operator_external_id
from hospitality.platform.staff_invites import accept_invite, create_invite, describe_invite
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.events import OutboxEvent
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel, submit_login
from hospitality.staff_portal.tests.operator_wizard_browser import SAME_ORIGIN, operator_session
from tests.test_onboard_profile_from_config import _FULL
from tests.test_staff_auth import PASSWORD

SLUG = "rassvet"
MANAGER = f"/operator/hotels/{SLUG}/manager"
REISSUE = f"{MANAGER}/reissue"
CLOSED = "У отеля есть менеджер — сотрудников приглашает он, в «Сотрудниках»."
_LINK = re.compile(r'value="(https?://[^"]+/staff/invite/([^"]+))"')


@pytest.fixture
def panel_on() -> Iterator[None]:
    patcher = pytest.MonkeyPatch()
    patcher.setattr(get_settings(), "enable_operator_panel", True)
    yield
    patcher.undo()


async def _connected_hotel(slug: str = SLUG, name: str = "Рассвет") -> uuid.UUID:
    """Подключённый отель без сотрудников: тенант и конфиг."""
    async with platform_session_scope() as session:
        tenant = Tenant(slug=slug, name=name)
        session.add(tenant)
        await session.flush()
        await store_tenant_config(session, tenant.id, TenantConfig.model_validate(_FULL))
        return tenant.id


async def _configure(tenant_id: uuid.UUID) -> None:
    async with platform_session_scope() as session:
        await store_tenant_config(session, tenant_id, TenantConfig.model_validate(_FULL))


async def _operator_id(client: AsyncClient) -> uuid.UUID:
    login = await operator_session(client)
    async with platform_session_scope() as session:
        user_id = await session.scalar(
            select(UserIdentity.user_id).where(
                UserIdentity.external_id == operator_external_id(login)
            )
        )
    assert user_id is not None
    return user_id


async def _invites(tenant_id: uuid.UUID) -> list[StaffInvite]:
    async with platform_session_scope() as session:
        rows = await session.scalars(
            select(StaffInvite)
            .where(StaffInvite.tenant_id == tenant_id)
            .order_by(StaffInvite.created_at)
        )
        return list(rows)


async def _event_kinds(tenant_id: uuid.UUID) -> list[str]:
    async with platform_session_scope() as session:
        rows = await session.scalars(
            select(OutboxEvent).where(
                OutboxEvent.event_name == "staff.superadmin_acted",
                OutboxEvent.tenant_id == tenant_id,
            )
        )
        return [row.payload["kind"] for row in rows]


def _link(page: Response) -> tuple[str, str]:
    match = _LINK.search(page.text)
    assert match is not None, page.text
    return match.group(1), match.group(2)


async def _invite(client: AsyncClient, name: str = "Аружан", login: str = "aruz") -> Response:
    return await client.post(
        MANAGER, data={"invited_name": name, "login": login}, headers=SAME_ORIGIN
    )


async def test_operator_invites_first_manager_once_and_step_closes(
    canonical_database: None, client: AsyncClient, panel_on: None
) -> None:
    tenant_id = await _connected_hotel()
    operator_id = await _operator_id(client)
    page = await client.get(MANAGER)
    assert page.status_code == 200 and "Пригласить менеджера" in page.text

    issued = await _invite(client)

    assert issued.status_code == 200, issued.text
    assert "Логин менеджера — <b>ARUZ</b>" in issued.text and "Поделиться" in issued.text
    url, token = _link(issued)
    assert url.startswith(get_settings().public_base_url.rstrip("/"))
    [invite] = await _invites(tenant_id)
    assert invite.role_key is StaffRole.MANAGER and invite.invited_by == operator_id
    assert await _event_kinds(tenant_id) == ["manager_invite_issued"]
    again = await client.get(MANAGER)
    assert token not in again.text and "ждёт принятия" in again.text  # ссылка — один раз

    await accept_invite(token, password=PASSWORD)

    with pytest.raises(AppError) as reused:
        await accept_invite(token, password=PASSWORD)
    assert reused.value.code == "ERR-AUTH-004"
    closed = await client.get(MANAGER)
    assert CLOSED in closed.text and "Пригласить менеджера" not in closed.text


async def test_hotel_with_active_manager_is_refused_before_any_write(
    portal_hotel: PortalHotel, client: AsyncClient, panel_on: None
) -> None:
    await _configure(portal_hotel.tenant_id)
    await operator_session(client)
    path = f"/operator/hotels/{HOTEL_SLUG}/manager"

    page = await client.get(path)
    refused = await client.post(
        path, data={"invited_name": "Второй", "login": "vtor"}, headers=SAME_ORIGIN
    )

    assert CLOSED in page.text and "Пригласить менеджера" not in page.text
    assert refused.status_code == 409 and CLOSED in refused.text
    assert await _invites(portal_hotel.tenant_id) == []
    assert await _event_kinds(portal_hotel.tenant_id) == []


@pytest.mark.parametrize(
    ("name", "login", "status", "text"),
    [
        ("", "aruz", 422, "Впишите имя менеджера."),
        ("Аружан", "9x", 422, "Логин — латинские буквы и цифры, от 3 до 12 знаков"),
        ("Аружан", "taken", 409, "Логин TAKEN уже занят в отеле — выберите другой."),
    ],
)
async def test_invite_form_refusals_keep_values_and_write_nothing_new(
    canonical_database: None,
    client: AsyncClient,
    panel_on: None,
    name: str,
    login: str,
    status: int,
    text: str,
) -> None:
    tenant_id = await _connected_hotel()
    operator_id = await _operator_id(client)
    await create_invite(tenant_id, StaffRole.STAFF, "Занят", "taken", invited_by=operator_id)

    refused = await _invite(client, name=name, login=login)

    assert refused.status_code == status and text in refused.text
    assert f'value="{login}"' in refused.text
    assert len(await _invites(tenant_id)) == 1


async def test_new_link_replaces_previous_one(
    canonical_database: None, client: AsyncClient, panel_on: None
) -> None:
    tenant_id = await _connected_hotel()
    await _operator_id(client)
    _, first = _link(await _invite(client))
    [invite] = await _invites(tenant_id)

    reissued = await client.post(
        REISSUE, data={"invite_id": str(invite.id), "login": "ARUZ"}, headers=SAME_ORIGIN
    )

    assert reissued.status_code == 200, reissued.text
    _, second = _link(reissued)
    assert second != first
    assert await describe_invite(first) is None and await describe_invite(second) is not None
    assert await _event_kinds(tenant_id) == ["manager_invite_issued", "manager_invite_issued"]


@pytest.mark.parametrize("raw_id", ["staff", "not-a-uuid"])
async def test_new_link_only_for_manager_invite_of_this_hotel(
    canonical_database: None, client: AsyncClient, panel_on: None, raw_id: str
) -> None:
    tenant_id = await _connected_hotel()
    operator_id = await _operator_id(client)
    staff = await create_invite(
        tenant_id, StaffRole.STAFF, "Сотрудник", "staf", invited_by=operator_id
    )
    invite_id = str(staff.invite_id) if raw_id == "staff" else raw_id

    refused = await client.post(REISSUE, data={"invite_id": invite_id}, headers=SAME_ORIGIN)

    assert refused.status_code == 410
    assert "Приглашение уже недействительно — обновите страницу." in refused.text
    assert await describe_invite(staff.invite_token) is not None


@pytest.mark.parametrize("origin", ["https://evil.example", "null"])
async def test_forms_refuse_foreign_origin_before_writing(
    canonical_database: None, client: AsyncClient, panel_on: None, origin: str
) -> None:
    tenant_id = await _connected_hotel()
    operator_id = await _operator_id(client)
    staff = await create_invite(
        tenant_id, StaffRole.MANAGER, "Ждёт", "wait", invited_by=operator_id
    )
    headers = {"origin": origin}

    invited = await client.post(
        MANAGER, data={"invited_name": "Злой", "login": "evil"}, headers=headers
    )
    reissued = await client.post(REISSUE, data={"invite_id": str(staff.invite_id)}, headers=headers)

    assert invited.status_code == 403 and reissued.status_code == 403
    assert len(await _invites(tenant_id)) == 1
    assert await describe_invite(staff.invite_token) is not None


async def test_wizard_connect_leads_to_manager_step(
    canonical_database: None, client: AsyncClient, panel_on: None
) -> None:
    """Плашка «подключён» — на шаге 5; вкладки 1–4 ведут в профиль на свой шаг."""
    await _connected_hotel()
    await operator_session(client)

    page = await client.get(f"{MANAGER}?connected=1")
    profile = await client.get(f"/operator/hotels/{SLUG}/profile?step=3")

    assert "Отель «Рассвет» подключён." in page.text
    assert f'href="/operator/hotels/{SLUG}/profile?step=3"' in page.text
    assert 'aria-current="step">5. Менеджер' in page.text
    assert 'aria-current="step">3. Номера' in profile.text
    assert f'href="{MANAGER}"' in profile.text


async def test_manager_step_needs_operator_and_connected_hotel(
    portal_hotel: PortalHotel, client: AsyncClient, panel_on: None
) -> None:
    """Сессия кабинета — не сессия оператора; отель без конфига — в мастер; чужой код — 404."""
    path = f"/operator/hotels/{HOTEL_SLUG}/manager"
    assert (await submit_login(client, portal_hotel.login)).status_code == 303
    for method, target in (("GET", path), ("POST", path), ("POST", f"{path}/reissue")):
        response = await client.request(method, target, headers=SAME_ORIGIN)
        assert response.status_code == 303 and response.headers["location"] == "/operator/login"

    await operator_session(client)
    unfinished = await client.get(path)
    unknown = await client.get("/operator/hotels/nope/manager")

    assert unfinished.headers["location"] == f"/operator/hotels/new?code={HOTEL_SLUG}"
    assert unknown.status_code == 404
    assert await _invites(portal_hotel.tenant_id) == []
