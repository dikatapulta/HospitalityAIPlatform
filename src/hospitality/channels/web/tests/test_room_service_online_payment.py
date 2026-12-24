"""«Оплатить онлайн» на странице заказа гостя (spec 0112 §5): ссылка провайдера, возврат на
заказ, «Принят» после оплаты, повтор — 010; провайдер лёг — 503 и оплата у двери; без
онлайн-оплаты кнопки нет и маршрут «тёмный»."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Protocol, cast

import pytest
from httpx import ASGITransport, AsyncClient

from hospitality.app import create_app
from hospitality.channels.web.tests.conftest import HOTEL_SLUG, RECEPTION_PHONE, ROOM, WebHotel
from hospitality.modules.payments import api as payments_api
from hospitality.modules.requests import api as requests_api
from hospitality.modules.room_service import api as room_service_api
from hospitality.platform.config import (
    HotelProfile,
    LocalizedText,
    RoomServiceCatalogConfig,
    RoomServiceConfig,
    TenantConfig,
    store_tenant_config,
)
from hospitality.shared.db import platform_session_scope
from hospitality.shared.events import deliver_pending_events, subscribe
from hospitality.shared.ports.payments import payments_or_none
from hospitality.shared.tenancy import tenant_context

BASE = f"/g/{HOTEL_SLUG}/{ROOM}"


@pytest.fixture
async def lagman(web_hotel: WebHotel) -> uuid.UUID:
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            web_hotel.tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
                reception_phone=RECEPTION_PHONE,
                room_service=RoomServiceConfig(
                    enabled=True,
                    catalogs={
                        "restaurant": RoomServiceCatalogConfig(
                            category_key="fnb", service_charge_percent=Decimal("0")
                        )
                    },
                ),
            ),
        )
    with tenant_context(web_hotel.tenant_id):
        await requests_api.create_category(
            requests_api.RequestCategoryCreate(key="fnb", name="F&B")
        )
        section = await room_service_api.create_section(
            room_service_api.RoomServiceCatalog.RESTAURANT,
            room_service_api.SectionWrite(names=LocalizedText(en="Mains")),
        )
        item = await room_service_api.create_item(
            room_service_api.ItemWrite(
                section_id=section.id, names=LocalizedText(en="Lagman"), price_minor=340_000
            )
        )
        await room_service_api.set_accepting(room_service_api.RoomServiceCatalog.RESTAURANT, True)
    return item.id


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="https://test") as c:
        yield c


async def _order(client: AsyncClient, web_hotel: WebHotel, item_id: uuid.UUID) -> str:
    entered = await client.post(f"{BASE}/session", json={"code": web_hotel.access_code})
    assert entered.status_code == 200, entered.text
    created = await client.post(
        f"{BASE}/orders",
        json={
            "catalog": "restaurant",
            "client_order_key": "key-0001",
            "language": "ru",
            "lines": [{"item_id": str(item_id), "quantity": 1}],
            "expected_total_minor": 340_000,
        },
    )
    assert created.status_code == 201, created.text
    return str(created.json()["id"])


class FakePayments(Protocol):
    """Fake-провайдер из фикстуры `fake_payments` — канал не импортирует `integrations`
    и в тестах (контракт import-linter); канон `modules/memos/tests/test_attachments.py`."""

    unavailable: bool


def _app_fake() -> FakePayments:
    adapter = payments_or_none()
    assert adapter is not None and adapter.backend == "fake"
    return cast(FakePayments, adapter)


async def test_guest_pays_online_and_order_is_accepted(
    fake_payments: FakePayments, web_hotel: WebHotel, lagman: uuid.UUID, client: AsyncClient
) -> None:
    order_id = await _order(client, web_hotel, lagman)
    data = (await client.get(f"{BASE}/menu/data")).json()
    pay = await client.post(f"{BASE}/orders/{order_id}/pay")
    url = pay.json()["payment_url"]
    path = url[url.index("/payments/fake/") :]
    paid = await client.post(f"{path}/pay")
    subscribe(payments_api.PaymentSucceeded, room_service_api.on_payment_succeeded)
    await deliver_pending_events()
    order = (await client.get(f"{BASE}/orders/{order_id}")).json()
    again = await client.post(f"{BASE}/orders/{order_id}/pay")

    assert data["online_payment"] is True
    assert pay.status_code == 200
    assert "Заказ в номер #1" in (await client.get(path)).text
    assert paid.headers["location"].endswith(f"/g/{HOTEL_SLUG}/{ROOM}/menu#order={order_id}")
    assert (order["stage"], order["paid_online"]) == ("paid", True)
    assert (again.status_code, again.json()["error"]["code"]) == (409, "ERR-ROOMSERVICE-010")


async def test_provider_down_leaves_door_payment(
    fake_payments: FakePayments, web_hotel: WebHotel, lagman: uuid.UUID, client: AsyncClient
) -> None:
    order_id = await _order(client, web_hotel, lagman)
    _app_fake().unavailable = True
    pay = await client.post(f"{BASE}/orders/{order_id}/pay")
    order = (await client.get(f"{BASE}/orders/{order_id}")).json()
    assert (pay.status_code, pay.json()["error"]["code"]) == (503, "ERR-PAYMENTS-002")
    assert order["stage"] == "sent"


async def test_without_online_payments_no_button_and_dark_route(
    web_hotel: WebHotel, lagman: uuid.UUID, client: AsyncClient
) -> None:
    order_id = await _order(client, web_hotel, lagman)
    data = (await client.get(f"{BASE}/menu/data")).json()
    pay = await client.post(f"{BASE}/orders/{order_id}/pay")
    assert data["online_payment"] is False
    assert (pay.status_code, pay.json()["error"]["code"]) == (404, "ERR-PAYMENTS-001")
