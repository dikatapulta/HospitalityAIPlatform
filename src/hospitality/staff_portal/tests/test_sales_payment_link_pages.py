"""Ссылка на оплату в кабинете (spec 0100 §6, #1528): карточка запроса, вкладка «Деньги» и
действия по HTTP — выпустить, заплатить на странице Fake, отнести, подтвердить, вернуть."""

# ruff: noqa: F811

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlsplit

import pytest
from httpx import ASGITransport, AsyncClient

from hospitality.app import create_app
from hospitality.integrations.payments import FakePaymentAdapter
from hospitality.modules.payments import api as payments_api
from hospitality.modules.sales import api as sales_api
from hospitality.shared.config import get_settings
from hospitality.shared.db import utc_now
from hospitality.shared.events import deliver_pending_events, subscribe
from hospitality.shared.ports.payments import payments_or_none
from hospitality.staff_portal import sales_payment_links as texts
from hospitality.staff_portal.sales_views import money
from hospitality.staff_portal.tests.conftest import PortalHotel
from hospitality.staff_portal.tests.test_memos_screens import (  # noqa: F401  (фикстура)
    shared_redis,
)
from hospitality.staff_portal.tests.test_sales_pages import (  # noqa: F401  (фикстура)
    API,
    SALES,
    SAME_ORIGIN,
    _post,
    third_client,
)
from hospitality.staff_portal.tests.test_sales_quote_money_pages import (
    _attribute_json,
    _inquiry,
    _team,
)
from tests.conftest import fake_payments  # noqa: F401
from tests.test_staff_auth import PASSWORD


@pytest.fixture
async def links(
    fake_payments: FakePaymentAdapter,
    client: AsyncClient,
    second_client: AsyncClient,
    third_client: AsyncClient,
) -> AsyncIterator[AsyncClient]:
    """Включённые ссылки и клиент отдела продаж в браузере — без входа в кабинет. Его
    приложение собирается последним: в порте процесса — Fake, чья страница «Тестовая оплата»
    у него смонтирована (у браузеров кабинета приложения свои, порт — один)."""
    subscribe(payments_api.PaymentSucceeded, sales_api.receipt_on_link_payment)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ENABLE_SALES_PAYMENT_LINKS", "true")
        get_settings.cache_clear()
        transport = ASGITransport(app=create_app())
        async with AsyncClient(transport=transport, base_url="http://test") as payer:
            yield payer
    get_settings.cache_clear()


async def _card_with_payment(seller: AsyncClient, amount: str = "270000") -> tuple[str, str, str]:
    """Запрос с вехой предоплаты: (карточка, адрес действий запроса, id вехи)."""
    card_href, path = await _inquiry(seller, 3)
    due = (utc_now().date() + timedelta(days=5)).isoformat()
    veha = {"kind": "prepayment", "amount": amount, "due_date": due, "invoice_number": None}
    assert (await _post(seller, f"{path}/payments", veha))[0] == 200
    card = (await seller.get(card_href)).text
    found = re.search(r'data-path="/payments/([0-9a-f-]{36})/link"', card)
    assert found is not None and f">{texts.ISSUE}</button>" in card
    return card_href, path, found.group(1)


def _link_url(card: str) -> str:
    found = re.search(r'value="([^"]+)" data-copy-source', card)
    assert found is not None
    return found.group(1)


async def test_link_from_card_to_confirmed_payment_and_refund(
    links: AsyncClient,
    client: AsyncClient,
    second_client: AsyncClient,
    portal_hotel: PortalHotel,
    shared_redis: object,
) -> None:
    manager, seller, payer = client, second_client, links
    await _team(manager, portal_hotel, (seller, "Продажник Ссылок", "rooms_member"))
    card_href, _, payment_id = await _card_with_payment(seller)
    assert (await _post(seller, f"{API}/payments/{payment_id}/link", {}))[0] == 200
    card = (await seller.get(card_href)).text
    total = money(Decimal(270000))
    assert re.search(rf"Ссылка на оплату {total} · действует до [^<]+, 23:59", card)
    assert texts.SEND_HINT in card and texts.TRAINING in card
    assert f"/payments/{payment_id}/link" not in card  # живая ссылка есть — второй кнопки нет

    # Клиент открывает ссылку, платит и попадает на страницу «Спасибо».
    page = urlsplit(_link_url(card)).path
    assert "Предоплата по запросу П-" in (await payer.get(page)).text
    paid = await payer.post(f"{page}/pay")
    assert (paid.status_code, urlsplit(paid.headers["location"]).path) == (303, "/payments/return")
    assert (await payer.get("/payments/return")).status_code == 200
    await deliver_pending_events()

    # Оплата — поступление от провайдера: относит и подтверждает человек.
    card = (await seller.get(card_href)).text
    assert f"Клиент заплатил по ссылке {total}" in card
    assert "от платёжного провайдера" in card and "Получена информация об оплате" in card
    assert "клиент заплатил по ссылке этой вехи" in card
    assert "платёжный провайдер" in card  # автор строки «Истории»
    assert "Предоплата</strong> · Оплачено 0" in card
    hint = _attribute_json(card[card.index('data-path="/allocations"') :], "data-payload")
    assert isinstance(hint, dict)
    assert (await _post(seller, f"{API}/allocations", hint))[0] == 200

    # «Вернуть клиенту»: сумма и записка, окно подтверждения паролем.
    receipt = f"{API}/receipts/{hint['receipt_id']}"
    card = (await seller.get(card_href)).text
    assert "Вернуть клиенту" in card and texts.REFUND_LIMIT.format(sum=total) in card
    tab = (await seller.get(f"{SALES}/money?show=awaiting_confirmation")).text
    assert "Вернуть клиенту" in tab
    no_memo = {"intent": {"kind": "refund", "amount": "20000", "memo_number": ""}}
    assert (await _post(seller, f"{receipt}/begin", no_memo))[0] == 422
    intent = {"intent": {"kind": "refund", "amount": "20000", "memo_number": "СЗ-3"}}
    begun = await seller.post(f"{receipt}/begin", json=intent, headers=SAME_ORIGIN)
    assert begun.status_code == 200
    done = await seller.post(
        f"{receipt}/complete",
        json={**intent, "challenge_id": begun.json()["challenge_id"], "password": PASSWORD},
        headers=SAME_ORIGIN,
    )
    assert (done.status_code, done.json()) == (200, {"status": "refunded"})
    card = (await seller.get(card_href)).text
    assert f"К возврату {money(Decimal(20000))} · возвращено {money(Decimal(20000))}" in card
    assert "записка № СЗ-3" in card and "возврат клиенту" in card


async def test_provider_refusal_shows_retry_and_viewer_has_no_buttons(
    links: AsyncClient,
    client: AsyncClient,
    second_client: AsyncClient,
    third_client: AsyncClient,
    portal_hotel: PortalHotel,
    shared_redis: object,
) -> None:
    manager, seller, viewer = client, second_client, third_client
    await _team(
        manager,
        portal_hotel,
        (seller, "Продажник Возврата", "rooms_member"),
        (viewer, "Смотрящий Ссылок", "viewer"),
    )
    card_href, _, payment_id = await _card_with_payment(seller, "50000")
    assert await _post(viewer, f"{API}/payments/{payment_id}/link", {}) == (403, "ERR-SALES-006")
    assert (await _post(seller, f"{API}/payments/{payment_id}/link", {}))[0] == 200
    page = urlsplit(_link_url((await seller.get(card_href)).text)).path
    await links.post(f"{page}/pay")
    await deliver_pending_events()

    seen = (await viewer.get(card_href)).text
    assert "Клиент заплатил по ссылке" in seen and "Вернуть клиенту" not in seen
    card = (await seller.get(card_href)).text
    found = re.search(r'data-sales-refund data-receipt="([0-9a-f-]{36})"', card)
    assert found is not None
    receipt = f"{API}/receipts/{found.group(1)}"
    intent = {"intent": {"kind": "refund", "amount": "50000", "memo_number": "СЗ-4"}}
    begun = await seller.post(f"{receipt}/begin", json=intent, headers=SAME_ORIGIN)
    provider = payments_or_none()
    assert isinstance(provider, FakePaymentAdapter)
    provider.unavailable = True
    refused = await seller.post(
        f"{receipt}/complete",
        json={**intent, "challenge_id": begun.json()["challenge_id"], "password": PASSWORD},
        headers=SAME_ORIGIN,
    )
    provider.unavailable = False
    assert (refused.status_code, refused.json()) == (200, {"status": "not_refunded"})
    card = (await seller.get(card_href)).text
    assert texts.REFUND_PENDING.format(sum=money(Decimal(50000))) in card
    assert "data-sales-refund-retry" in card and "data-sales-refund data-receipt" not in card


async def test_revoke_states_and_closed_inquiry(
    links: AsyncClient,
    client: AsyncClient,
    second_client: AsyncClient,
    portal_hotel: PortalHotel,
) -> None:
    manager, seller = client, second_client
    await _team(manager, portal_hotel, (seller, "Продажник Отзыва", "rooms_member"))
    card_href, path, payment_id = await _card_with_payment(seller)
    assert (await _post(seller, f"{API}/payments/{payment_id}/link", {}))[0] == 200
    card = (await seller.get(card_href)).text
    found = re.search(r'data-path="/payment-links/([0-9a-f-]{36})/revoke"', card)
    assert found is not None
    assert (await _post(seller, f"{API}/payment-links/{found.group(1)}/revoke", {}))[0] == 200
    card = (await seller.get(card_href)).text
    assert "отозвана" in card and f">{texts.ISSUE_AGAIN}</button>" in card
    assert await _post(seller, f"{API}/payment-links/{uuid.uuid4()}/revoke", {}) == (
        404,
        "ERR-SALES-001",
    )

    # Провайдер молчит, запрос ушёл в «Отказ»: карточка предупреждает и даёт отозвать снова.
    assert (await _post(seller, f"{API}/payments/{payment_id}/link", {}))[0] == 200
    provider = payments_or_none()
    assert isinstance(provider, FakePaymentAdapter)
    provider.unavailable = True
    lost = {"status": "lost", "lost_reason": "price"}
    assert (await _post(seller, f"{path}/status", lost))[0] == 200
    provider.unavailable = False
    card = (await seller.get(card_href)).text
    assert "Отозвать ссылку не удалось" in card and "data-copy-source" not in card
    assert "/revoke" in card and f">{texts.ISSUE_AGAIN}</button>" not in card


async def test_without_switch_card_has_no_link_button(
    client: AsyncClient, second_client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    manager, seller = client, second_client
    await _team(manager, portal_hotel, (seller, "Продажник Без Ссылок", "rooms_member"))
    card_href, path = await _inquiry(seller, 3)
    due = (utc_now().date() + timedelta(days=5)).isoformat()
    veha = {"kind": "prepayment", "amount": "1000", "due_date": due, "invoice_number": None}
    assert (await _post(seller, f"{path}/payments", veha))[0] == 200
    card = (await seller.get(card_href)).text
    assert "Вехи оплаты" in card and texts.ISSUE not in card
    assert await _post(seller, f"{API}/payments/{uuid.uuid4()}/link", {}) == (404, "ERR-SALES-001")
