"""«Продажи» в кабинете (spec 0098 §4, §7, §9; #1513): кто видит раздел, кто ставит отметку,
и путь менеджера — клиент, контакт, запрос рукой, карточка, статус, «Без ответственного».

Раздел открывает только отметка `sales_access` на членстве: менеджер отеля без неё — 404, он
ставит её другим в «Сотрудниках». Смотрящий видит без кнопок и получает 403 на действие.
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient

from hospitality.app import create_app
from hospitality.modules.sales import api as sales_api
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import StaffRole
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.staff_portal import sales, sales_views
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel, submit_login
from tests.test_staff_auth import create_staff_user, unique_login

HOME = f"/staff/{HOTEL_SLUG}"
SALES = f"{HOME}/sales"
API = f"{HOME}/api/sales"
ACCESS = f"{HOME}/api/team/members/{{}}/sales-access"
SAME_ORIGIN = {"origin": "https://test"}


@pytest.fixture
async def third_client() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="https://test") as c:
        yield c


async def _hotel(tenant_id: uuid.UUID, *, enabled: bool = True) -> None:
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
                sales_enabled=enabled,
            ),
        )


async def _member(tenant_id: uuid.UUID, name: str) -> tuple[uuid.UUID, str]:
    login = unique_login()
    user_id = await create_staff_user(
        login, tenant_id=tenant_id, role=StaffRole.STAFF, display_name=name
    )
    return user_id, login


async def _post(client: AsyncClient, path: str, payload: object) -> tuple[int, str | None]:
    response = await client.post(path, json=payload, headers=SAME_ORIGIN)
    error = response.json().get("error") if response.status_code >= 400 else None
    return response.status_code, error["code"] if error else None


async def test_only_the_mark_opens_the_section_and_the_hotel_manager_sets_it(
    client: AsyncClient,
    second_client: AsyncClient,
    portal_hotel: PortalHotel,
) -> None:
    await _hotel(portal_hotel.tenant_id)
    seller_id, seller_login = await _member(portal_hotel.tenant_id, "Продажник Номеров")
    manager, seller = client, second_client
    await submit_login(manager, portal_hotel.login)
    await submit_login(seller, seller_login)

    # Уровень прав не даёт: менеджер отеля без отметки раздела не видит.
    assert (await manager.get(SALES)).status_code == 404
    assert f'href="{SALES}"' not in (await manager.get(HOME)).text
    assert (await seller.get(SALES)).status_code == 404

    rooms_member = sales.TEAM_ACCESS["rooms_member"][0]
    assert rooms_member in (await manager.get(f"{HOME}/team")).text
    assert await _post(seller, ACCESS.format(seller_id), {"access": "rooms_member"}) == (
        403,
        "ERR-AUTH-003",
    )
    assert await _post(manager, ACCESS.format(seller_id), {"access": "boss"}) == (
        422,
        "ERR-PLATFORM-002",
    )
    assert (await _post(manager, ACCESS.format(seller_id), {"access": "rooms_member"}))[0] == 200
    assert rooms_member in (await manager.get(f"{HOME}/team")).text

    page = await seller.get(SALES)
    assert page.status_code == 200
    assert "Добавить запрос" in page.text and sales.TRAINING_NOTICE in page.text
    assert sales_views.EMPTY_INQUIRIES in page.text
    assert f'href="{SALES}"' in (await seller.get(HOME)).text

    # Себе — тоже: единственный менеджер отеля бывает и руководителем отдела.
    self_grant = {"access": "rooms_head"}
    assert (await _post(manager, ACCESS.format(portal_hotel.user_id), self_grant))[0] == 200
    assert (await manager.get(SALES)).status_code == 200

    # Выключенный раздел — 404 всем; дать доступ нельзя, снять можно.
    await _hotel(portal_hotel.tenant_id, enabled=False)
    assert (await seller.get(SALES)).status_code == 404
    assert (await _post(manager, ACCESS.format(seller_id), {"access": "viewer"}))[0] == 404
    assert (await _post(manager, ACCESS.format(seller_id), {"access": ""}))[0] == 200
    await _hotel(portal_hotel.tenant_id)
    assert (await seller.get(SALES)).status_code == 404


async def test_manager_adds_client_and_inquiry_and_moves_it_along(
    client: AsyncClient,
    second_client: AsyncClient,
    third_client: AsyncClient,
    portal_hotel: PortalHotel,
) -> None:
    await _hotel(portal_hotel.tenant_id)
    seller_id, seller_login = await _member(portal_hotel.tenant_id, "Продажник Номеров")
    viewer_id, viewer_login = await _member(portal_hotel.tenant_id, "Смотрящий Отдела")
    manager, seller, viewer = client, second_client, third_client
    await submit_login(manager, portal_hotel.login)
    for user_id, key in ((seller_id, "rooms_member"), (viewer_id, "viewer")):
        assert (await _post(manager, ACCESS.format(user_id), {"access": key}))[0] == 200
    await submit_login(seller, seller_login)
    await submit_login(viewer, viewer_login)

    company = {"kind": "company", "name": "ТОО Альфа", "bin_iin": "123456789012"}
    created = await seller.post(f"{API}/clients", json=company, headers=SAME_ORIGIN)
    assert created.status_code == 200
    client_href = created.json()["href"]
    client_id = created.json()["id"]
    contact = {"full_name": "Айгерим Сапарова", "phone": "+7 701 000 00 00"}
    assert (await _post(seller, f"{API}/clients/{client_id}/contacts", contact))[0] == 200
    clients_page = (await seller.get(f"{SALES}/clients?q=альфа")).text
    assert "ТОО Альфа" in clients_page and "123456789012" in clients_page

    inquiry = {
        "department": "rooms",
        "source": "phone",
        "summary": "3 номера на выходные, приедут партнёры",
        "client_id": client_id,
        "rooms_count": 3,
    }
    created = await seller.post(f"{API}/inquiries", json=inquiry, headers=SAME_ORIGIN)
    assert created.status_code == 200
    card_href = created.json()["href"]
    inquiry_path = f"{API}/inquiries/{created.json()['id']}"
    card = (await seller.get(card_href)).text
    assert "Шаги" in card and "ТОО Альфа" in card and "Взять себе" not in card

    # Принявший запрос рукой его и ведёт — запрос в «Моих».
    mine = (await seller.get(f"{SALES}?show=mine")).text
    assert "3 номера на выходные" in mine

    assert (await _post(seller, f"{inquiry_path}/status", {"status": "in_work"}))[0] == 200
    assert await _post(seller, f"{inquiry_path}/status", {"status": "transferred"}) == (
        409,
        "ERR-SALES-002",
    )
    update = {"summary": "4 номера на выходные", "rooms_count": 4}
    assert (await _post(seller, inquiry_path, update))[0] == 200

    # Своё — в «Без ответственного», оттуда — «Взять себе».
    assert (await _post(seller, f"{inquiry_path}/manager", {"manager_user_id": None}))[0] == 200
    unassigned = (await seller.get(f"{SALES}?show=unassigned")).text
    assert "4 номера на выходные" in unassigned
    assert "Взять себе" in (await seller.get(card_href)).text
    assert (await _post(seller, f"{inquiry_path}/take", {}))[0] == 200

    # Смотрящий видит карточки без кнопок, действие — 403.
    seen = (await viewer.get(card_href)).text
    assert "4 номера на выходные" in seen and "Изменить" not in seen
    assert await _post(viewer, f"{inquiry_path}/status", {"status": "waiting_client"}) == (
        403,
        "ERR-SALES-006",
    )
    history = (await viewer.get(client_href)).text
    assert "Айгерим Сапарова" in history and "заказчик" in history

    # Незнакомое значение отбора не ломает страницу; чужой запрос — 404.
    assert (await seller.get(f"{SALES}?show=nope&source=fax")).status_code == 200
    assert (await seller.get(f"{SALES}/inquiries/{uuid.uuid4()}")).status_code == 404


async def test_failed_take_after_add_still_returns_the_card(
    client: AsyncClient,
    second_client: AsyncClient,
    portal_hotel: PortalHotel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """«Добавить запрос» — запись и «Взять себе» двумя шагами: сбой второго не отдаёт форме
    ошибку, иначе повторная отправка заводит второй «П-…» (docs/later, PR #1639)."""
    await _hotel(portal_hotel.tenant_id)
    seller_id, seller_login = await _member(portal_hotel.tenant_id, "Продажник Номеров")
    await submit_login(client, portal_hotel.login)
    assert (await _post(client, ACCESS.format(seller_id), {"access": "rooms_member"}))[0] == 200
    await submit_login(second_client, seller_login)

    async def taken_meanwhile(*_: object) -> None:
        raise AppError(code="ERR-SALES-002", message="The inquiry changed hands", status_code=409)

    monkeypatch.setattr(sales_api, "take_inquiry", taken_meanwhile)
    inquiry = {"department": "rooms", "source": "phone", "summary": "Номер на ночь"}
    created = await second_client.post(f"{API}/inquiries", json=inquiry, headers=SAME_ORIGIN)
    assert created.status_code == 200
    assert created.json()["href"].endswith(created.json()["id"])
    unassigned = (await second_client.get(f"{SALES}?show=unassigned")).text
    assert unassigned.count("Номер на ночь") == 1
