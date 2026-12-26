"""Вебхук провайдера и страница «Тестовая оплата» по HTTP (spec 0112 §4, §2) — канон
`modules/requests/tests/test_http_api.py`: настоящий composition root поверх ASGI.

Адаптер кладёт `create_app()` по выключателю из `fake_payments`; тест берёт его из порта.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import cast

import pytest
from httpx import ASGITransport, AsyncClient

from hospitality.app import create_app
from hospitality.modules.payments import api as payments_api
from hospitality.modules.payments.return_page import RETURN_TEXTS
from hospitality.modules.payments.tests.conftest import FakePayments, order_payment
from hospitality.shared.ports.payments import payments_or_none
from hospitality.shared.tenancy import tenant_context

Hotels = tuple[uuid.UUID, uuid.UUID]


@pytest.fixture
async def client(hotels: Hotels) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as c:
        yield c


def _app_fake() -> FakePayments:
    adapter = payments_or_none()
    assert adapter is not None and adapter.backend == "fake"
    return cast(FakePayments, adapter)


async def _paid_notification(hotel: uuid.UUID) -> tuple[uuid.UUID, bytes, dict[str, str]]:
    fake = _app_fake()
    with tenant_context(hotel):
        start = order_payment()
        link = await payments_api.start_payment(start)
    provider_id = fake.provider_id_for(link.payment_id)
    assert provider_id is not None
    signed = fake.pay(provider_id)
    return start.reference_id, signed.body, signed.headers


async def test_return_page_promises_nothing_about_the_payment(
    fake_payments: FakePayments, client: AsyncClient
) -> None:
    page = await client.get("/payments/return?status=paid")
    assert page.status_code == 200
    for lang, title, _ in RETURN_TEXTS:
        assert f'lang="{lang}"' in page.text and title in page.text
    assert "Если вы оплатили" in page.text and "status" not in page.text


async def test_webhook_records_once(
    fake_payments: FakePayments, hotels: Hotels, client: AsyncClient
) -> None:
    reference_id, body, headers = await _paid_notification(hotels[0])
    first = await client.post("/payments/notifications/hotel-a", content=body, headers=headers)
    again = await client.post("/payments/notifications/hotel-a", content=body, headers=headers)
    assert (first.status_code, first.json()) == (200, {"recorded": True})
    assert (again.status_code, again.json()) == (200, {"recorded": False})
    with tenant_context(hotels[0]):
        [read] = await payments_api.list_payments(
            payments_api.PaymentPurpose.ROOM_SERVICE_ORDER, reference_id
        )
    assert read.status is payments_api.PaymentStatus.PAID


async def test_webhook_refuses_bad_signature_wrong_hotel_and_unknown_slug(
    fake_payments: FakePayments, hotels: Hotels, client: AsyncClient
) -> None:
    _, body, headers = await _paid_notification(hotels[0])
    bad = await client.post(
        "/payments/notifications/hotel-a", content=body, headers={"x-fake-signature": "0" * 64}
    )
    other = await client.post("/payments/notifications/hotel-b", content=body, headers=headers)
    unknown = await client.post("/payments/notifications/nowhere", content=body, headers=headers)
    assert (bad.status_code, bad.json()["error"]["code"]) == (403, "ERR-PAYMENTS-004")
    assert (other.status_code, other.json()["error"]["code"]) == (404, "ERR-PAYMENTS-005")
    assert (unknown.status_code, unknown.json()["error"]["code"]) == (404, "ERR-PAYMENTS-005")


async def test_webhook_is_dark_without_online_payments(hotels: Hotels, client: AsyncClient) -> None:
    response = await client.post("/payments/notifications/hotel-a", content=b"{}")
    assert (response.status_code, response.json()["error"]["code"]) == (404, "ERR-PAYMENTS-001")
    assert (await client.get("/payments/fake/fake-x")).status_code == 404


async def test_fake_page_pays_and_returns_guest(
    fake_payments: FakePayments, hotels: Hotels, client: AsyncClient
) -> None:
    with tenant_context(hotels[0]):
        start = order_payment()
        link = await payments_api.start_payment(start)
    path = link.payment_url.removeprefix("http://localhost:8000")
    page = await client.get(path)
    assert page.status_code == 200
    assert "Тестовая оплата" in page.text
    assert "5\u00a0720\u00a0₸" in page.text
    paid = await client.post(f"{path}/pay")
    assert (paid.status_code, paid.headers["location"]) == (303, start.return_url)
    again = await client.post(f"{path}/pay")  # второе нажатие — просто назад к заказу
    assert again.status_code == 303
    with tenant_context(hotels[0]):
        [read] = await payments_api.list_payments(start.purpose, start.reference_id)
    assert read.status is payments_api.PaymentStatus.PAID
    assert "Платёж: paid" in (await client.get(path)).text
