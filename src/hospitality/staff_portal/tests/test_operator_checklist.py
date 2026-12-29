"""Чек-лист «До первого гостя» и лист QR панели оператора (spec 0097 §6, §10 «Чек-лист»).

Каждый пункт в обоих состояниях — на `build_checklist` без БД; страница — по живым
данным: имён сотрудников и текстов справочника в ответе нет, подсчёт по отелю A не видит
сотрудников и служб отеля B, «Отели» показывают «Готово N из M», лист QR — QR чата
каждого номера.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Any

import pytest
from httpx import AsyncClient

from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import TenantConfig, store_tenant_config
from hospitality.platform.models import (
    MembershipStatus,
    StaffRole,
    Tenant,
    TenantMembership,
    User,
    UserStatus,
)
from hospitality.platform.operator_hotels import staff_by_service
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import checkin
from hospitality.staff_portal.operator_checklist import (
    ChecklistLink,
    ManagerState,
    build_checklist,
)
from hospitality.staff_portal.tests.operator_wizard_browser import operator_session
from tests.test_onboard_profile_from_config import _FULL

SLUG = "rassvet"
HOTEL = f"/operator/hotels/{SLUG}"
_NOW = datetime(2026, 12, 25, tzinfo=UTC)
_BARE: dict[str, Any] = {
    "profile": {"city": "Astana", "country_code": "KZ"},
    "timezone": "Asia/Almaty",
    "default_language": "ru",
}


@pytest.fixture
def panel_on() -> Iterator[None]:
    patcher = pytest.MonkeyPatch()
    patcher.setattr(get_settings(), "enable_operator_panel", True)
    yield
    patcher.undo()


def _categories(*pairs: tuple[str, str]) -> list[requests_api.RequestCategoryRead]:
    return [
        requests_api.RequestCategoryRead(
            id=uuid.uuid4(), key=key, name=name, created_at=_NOW, updated_at=_NOW
        )
        for key, name in pairs
    ]


_SERVICES = _categories(("reception", "Ресепшен"), ("repair", "Ремонт"))


# --- пункты без БД ---------------------------------------------------------------


def test_ready_hotel_has_every_item_done() -> None:
    config = TenantConfig.model_validate(
        {**_FULL, "escalation_telegram_only": False, "hotel_rooms": [{"number": "101"}]}
    )

    checklist = build_checklist(
        config, _SERVICES, staff={"reception": 2, "repair": 1}, manager=ManagerState.ACTIVE
    )

    assert checklist.done_count == len(checklist.items) == 8
    details = {item.title: item.detail for item in checklist.items}
    assert details["Куда идёт гость, которому нужен человек"] == "служба «Ресепшен»"
    assert details["Менеджер"] == "вошёл"
    assert details["Справочник"] == "заполнено 1 тема, заполняет менеджер отеля"
    assert details["Номера"] == "1"
    [qr] = [item for item in checklist.items if item.title == "QR в номерах"]
    assert qr.link is ChecklistLink.ROOM_QR and qr.link_text == "Лист QR на все номера"
    [staff] = [item for item in checklist.items if item.title == "Сотрудники по службам"]
    assert [(row.name, row.count) for row in staff.services] == [("Ресепшен", 2), ("Ремонт", 1)]
    assert staff.by_manager


def test_bare_hotel_has_every_item_open() -> None:
    config = TenantConfig.model_validate(_BARE)

    checklist = build_checklist(
        config, _SERVICES, staff={"reception": 1}, manager=ManagerState.NONE
    )

    assert checklist.done_count == 0
    items = {item.title: item for item in checklist.items}
    assert items["Профиль"].detail.startswith("телефон ресепшена не задан")
    assert items["Профиль"].step == 4
    assert items["Куда идёт гость, которому нужен человек"].detail == "не выбрано"
    assert items["Собственник данных гостей"].detail == "не задан: согласие гостя неполное"
    assert items["Менеджер"].detail == "нет"
    assert items["Менеджер"].link is ChecklistLink.MANAGER
    assert [row.count for row in items["Сотрудники по службам"].services] == [1, 0]
    assert items["Справочник"].detail.startswith("не заполнен")
    assert items["Номера"].detail == "не заданы" and items["Номера"].step == 3
    assert items["QR в номерах"].link is None


def test_waiting_invite_and_telegram_only() -> None:
    config = TenantConfig.model_validate({**_BARE, "escalation_telegram_only": True})

    checklist = build_checklist(config, _SERVICES, staff={}, manager=ManagerState.INVITED)

    items = {item.title: item for item in checklist.items}
    assert items["Менеджер"].detail == "приглашение ждёт" and not items["Менеджер"].done
    escalation = items["Куда идёт гость, которому нужен человек"]
    assert escalation.done and escalation.detail == "Только в Telegram"


def test_expired_fact_is_not_counted() -> None:
    expired = {"topic": "Бассейн", "answer": "Закрыт", "valid_until": date(2020, 1, 1)}
    config = TenantConfig.model_validate({**_BARE, "hotel_facts": [expired]})

    checklist = build_checklist(config, _SERVICES, staff={}, manager=ManagerState.NONE)

    [facts] = [item for item in checklist.items if item.title == "Справочник"]
    assert not facts.done


# --- страница по живым данным ------------------------------------------------------


async def _hotel(slug: str, name: str, config: dict[str, Any]) -> uuid.UUID:
    async with platform_session_scope() as session:
        tenant = Tenant(slug=slug, name=name)
        session.add(tenant)
        await session.flush()
        await store_tenant_config(session, tenant.id, TenantConfig.model_validate(config))
        tenant_id = tenant.id
    with tenant_context(tenant_id):
        for key, title in (("reception", "Ресепшен"), ("repair", "Ремонт")):
            await requests_api.create_category(
                requests_api.RequestCategoryCreate(key=key, name=title)
            )
    return tenant_id


async def _member(
    tenant_id: uuid.UUID,
    name: str,
    *,
    role: StaffRole = StaffRole.STAFF,
    keys: tuple[str, ...] = (),
    status: MembershipStatus = MembershipStatus.ACTIVE,
    user_status: UserStatus = UserStatus.ACTIVE,
) -> None:
    async with platform_session_scope() as session:
        user = User(display_name=name, status=user_status)
        session.add(user)
        await session.flush()
        session.add(
            TenantMembership(
                user_id=user.id,
                tenant_id=tenant_id,
                role_key=role,
                service_keys=list(keys),
                status=status,
            )
        )


_READY = {
    **_FULL,
    "escalation_telegram_only": False,
    "hotel_facts": [{"topic": "Wi-Fi", "answer": "Сеть Секретная-сеть-отеля"}],
    "hotel_rooms": [{"number": "101"}, {"number": "2/A"}],
}


async def test_page_counts_live_data_without_names_or_fact_texts(
    canonical_database: None, client: AsyncClient, panel_on: None
) -> None:
    tenant_id = await _hotel(SLUG, "Рассвет", _READY)
    await _member(tenant_id, "Аружан Менеджерова", role=StaffRole.MANAGER)
    await _member(tenant_id, "Ерлан Ресепшенов", keys=("reception",))
    await _member(
        tenant_id, "Отозванный Ремонтов", keys=("repair",), status=MembershipStatus.REVOKED
    )
    await _member(
        tenant_id, "Отключённый Ремонтов", keys=("repair",), user_status=UserStatus.DEACTIVATED
    )
    # Отель B: те же ключи служб, свои люди — в подсчёт A не попадают.
    other = await _hotel("zakat", "Закат", _READY)
    await _member(other, "Чужой Ремонтов", keys=("repair", "reception"))
    await operator_session(client)

    page = await client.get(HOTEL)

    assert page.status_code == 200, page.text
    assert "До первого гостя · Готово 7 из 8" in page.text
    assert 'Ресепшен: <span class="num">1</span>' in page.text
    assert "Ремонт: нет никого — заявки увидит только менеджер" in page.text
    assert "вошёл" in page.text and "заполнено 1 тема" in page.text
    assert f'href="{HOTEL}/qr"' in page.text and f'href="{HOTEL}/profile?step=3"' in page.text
    for secret in ("Менеджерова", "Ресепшенов", "Ремонтов", "Секретная-сеть-отеля", "Wi-Fi"):
        assert secret not in page.text
    assert await staff_by_service(tenant_id) == {"reception": 1}

    hotels = await client.get("/operator")
    assert "Готово 7 из 8" in hotels.text and f'href="{HOTEL}"' in hotels.text


async def test_room_qr_sheet_has_qr_of_every_room(
    canonical_database: None, client: AsyncClient, panel_on: None
) -> None:
    await _hotel(SLUG, "Рассвет", _READY)
    await operator_session(client)

    sheet = await client.get(f"{HOTEL}/qr")

    assert sheet.status_code == 200, sheet.text
    assert 'Номеров: <span class="num">2</span>' in sheet.text
    assert sheet.text.count('class="slip"') == 2
    assert '<p class="slip-room num">2/A</p>' in sheet.text
    expected = checkin.qr_svg(checkin.room_chat_url(SLUG, "2/A"))
    assert expected in sheet.text
    assert "data-print-slips" in sheet.text


async def test_room_qr_sheet_without_rooms_points_to_rooms_step(
    canonical_database: None, client: AsyncClient, panel_on: None
) -> None:
    await _hotel(SLUG, "Рассвет", _BARE)
    await operator_session(client)

    sheet = await client.get(f"{HOTEL}/qr")

    assert sheet.status_code == 200
    assert "Номеров нет" in sheet.text and "data-print-slips" not in sheet.text
    assert f'href="{HOTEL}/profile?step=3"' in sheet.text
    page = await client.get(HOTEL)
    assert "Готово 0 из 8" in page.text


async def test_unknown_unconnected_and_anonymous(
    canonical_database: None, client: AsyncClient, panel_on: None
) -> None:
    assert (await client.get(HOTEL)).headers["location"] == "/operator/login"
    async with platform_session_scope() as session:
        session.add(Tenant(slug="half", name="Недоделанный"))
    await operator_session(client)

    assert (await client.get("/operator/hotels/nope")).status_code == 404
    assert (await client.get("/operator/hotels/nope/qr")).status_code == 404
    for path in ("/operator/hotels/half", "/operator/hotels/half/qr"):
        response = await client.get(path)
        assert response.status_code == 303
        assert response.headers["location"] == "/operator/hotels/new?code=half"
    # Мастер остаётся мастером: `new` — не код отеля.
    assert "Подключить отель" in (await client.get("/operator/hotels/new")).text
