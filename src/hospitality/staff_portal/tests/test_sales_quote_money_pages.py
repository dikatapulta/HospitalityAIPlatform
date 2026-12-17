"""Предложение и деньги «Продаж» в кабинете (spec 0106, spec 0107; #1642): экраны и действия.

Путь группы — черновик, «На утверждение», «Утвердить» руководителем, «Проверено в PMS»,
«Отправить клиенту», ответ клиента, PDF и «Изменить». Путь брони — от предложения до оплаты:
шаг «Оплата получена» без кнопки, веха, поступление, «Отнести» по подсказке, «Подтвердить
оплату» окном пароля — и шаг отмечен сам. Вкладка «Деньги» — очереди, «Не наша оплата»
и кто видит, но не вправе.
"""

# ruff: noqa: F811

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from decimal import Decimal

from httpx import AsyncClient

from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.sales_config import SalesConfig, SalesLetterhead
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.staff_portal import sales_card, sales_money, sales_quotes
from hospitality.staff_portal.sales_views import money
from hospitality.staff_portal.tests.conftest import PortalHotel, submit_login
from hospitality.staff_portal.tests.test_memos_screens import (  # noqa: F401  (фикстура)
    shared_redis,
)
from hospitality.staff_portal.tests.test_sales_pages import (  # noqa: F401  (фикстура)
    ACCESS,
    API,
    SALES,
    SAME_ORIGIN,
    _member,
    _post,
    third_client,
)
from tests.test_staff_auth import PASSWORD

LETTERHEAD = SalesLetterhead(
    name="Отель", address="Алматы, ул. Тестовая, 1", phone="+7 727 000 00 00", email="s@x.kz"
)


async def _hotel(tenant_id: uuid.UUID) -> None:
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
                sales_enabled=True,
                sales=SalesConfig(letterhead=LETTERHEAD),
            ),
        )


async def _team(
    manager: AsyncClient, portal_hotel: PortalHotel, *people: tuple[AsyncClient, str, str]
) -> None:
    """Менеджер отеля ставит отметки, каждый входит своим логином."""
    await _hotel(portal_hotel.tenant_id)
    await submit_login(manager, portal_hotel.login)
    for client, name, access in people:
        user_id, login = await _member(portal_hotel.tenant_id, name)
        assert (await _post(manager, ACCESS.format(user_id), {"access": access}))[0] == 200
        await submit_login(client, login)


async def _inquiry(seller: AsyncClient, rooms: int) -> tuple[str, str]:
    """Запрос рукой: (адрес карточки, адрес действий запроса)."""
    start = utc_now().date() + timedelta(days=30)
    body = {
        "department": "rooms",
        "source": "phone",
        "summary": f"{rooms} номеров на три ночи",
        "rooms_count": rooms,
        "check_in": start.isoformat(),
        "check_out": (start + timedelta(days=3)).isoformat(),
    }
    created = await seller.post(f"{API}/inquiries", json=body, headers=SAME_ORIGIN)
    assert created.status_code == 200
    return created.json()["href"], f"{API}/inquiries/{created.json()['id']}"


def _draft(rooms: int, price: str) -> dict[str, object]:
    start = utc_now().date() + timedelta(days=30)
    line = {
        "kind": "room",
        "room_type": "Стандарт",
        "rooms": rooms,
        "check_in": start.isoformat(),
        "check_out": (start + timedelta(days=3)).isoformat(),
        "price": price,
    }
    return {"lines": [line], "payment_terms": "Предоплата 50 %"}


def _quote_id(page: str) -> str:
    """Id последней версии — из адреса её первой кнопки («На утверждение», «Отправить»)."""
    start = page.index('data-path="/quotes/') + len('data-path="/quotes/')
    return page[start : start + 36]


def _attribute_json(page: str, attribute: str) -> object:
    """JSON из атрибута в одинарных кавычках: data-payload подсказки, data-allocations."""
    start = page.index(f"{attribute}='") + len(attribute) + 2
    return json.loads(page[start : page.index("'", start)])


async def test_group_quote_goes_through_approval_pms_check_and_client_answer(
    client: AsyncClient,
    second_client: AsyncClient,
    third_client: AsyncClient,
    portal_hotel: PortalHotel,
) -> None:
    manager, seller, head = client, second_client, third_client
    await _team(
        manager,
        portal_hotel,
        (seller, "Продажник Групп", "rooms_member"),
        (head, "Руководитель Номеров", "rooms_head"),
    )
    card_href, path = await _inquiry(seller, 12)
    card = (await seller.get(card_href)).text
    assert sales_quotes.NO_QUOTE in card and "Составить предложение" in card

    assert (await _post(seller, f"{path}/quote", _draft(12, "25000")))[0] == 200
    card = (await seller.get(card_href)).text
    assert "Черновик" in card and "На утверждение" in card
    quote_id = _quote_id(card)
    quote = f"{API}/quotes/{quote_id}"

    # Группе без утверждения не уйти; сотрудник своё не утверждает — нет права цены.
    assert await _post(seller, f"{quote}/send", {}) == (409, "ERR-SALES-031")
    assert (await _post(seller, f"{quote}/submit", {}))[0] == 200
    assert sales_quotes.WAITS_APPROVAL in (await seller.get(card_href)).text
    assert await _post(seller, f"{quote}/approve", {}) == (403, "ERR-SALES-006")

    assert "Утвердить" in (await head.get(card_href)).text
    assert (await _post(head, f"{quote}/approve", {"comment": "Цена по сезону"}))[0] == 200

    # Отправка группе — только после «Проверено в PMS».
    assert await _post(seller, f"{quote}/send", {}) == (409, "ERR-SALES-009")
    assert sales_quotes.AVAILABILITY_NONE in (await seller.get(card_href)).text
    assert (await _post(seller, f"{path}/availability", {}))[0] == 200
    assert (await _post(seller, f"{quote}/send", {}))[0] == 200

    pdf = await seller.get(f"{SALES}/quotes/{quote_id}.pdf")
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    assert pdf.headers["cache-control"] == "no-store"

    answer = {"accepted": True, "basis": "Письмо клиента"}
    assert (await _post(seller, f"{quote}/answer", answer))[0] == 200
    card = (await seller.get(card_href)).text
    assert "Принято клиентом" in card and "Клиент согласился — отметил(а)" in card
    assert "Утвердил(а) Руководитель Номеров" in card and "Цена по сезону" in card

    # «Изменить» — версия 2 черновиком, прежняя принятая цела.
    assert (await _post(seller, f"{quote}/revise", {}))[0] == 200
    card = (await seller.get(card_href)).text
    assert "Черновик КП П-" in card and "/2" in card and "Принято клиентом" in card


async def test_booking_payment_is_confirmed_by_a_person_and_marks_the_step(
    client: AsyncClient,
    second_client: AsyncClient,
    portal_hotel: PortalHotel,
    shared_redis: object,  # вызов окна подтверждения живёт между двумя запросами
) -> None:
    manager, seller = client, second_client
    await _team(manager, portal_hotel, (seller, "Продажник Броней", "rooms_member"))
    card_href, path = await _inquiry(seller, 3)
    assert (await _post(seller, f"{path}/quote", _draft(3, "30000")))[0] == 200
    quote = f"{API}/quotes/{_quote_id((await seller.get(card_href)).text)}"
    # Бронь по тарифу без скидки утверждения не ждёт.
    assert (await _post(seller, f"{quote}/send", {}))[0] == 200
    assert (await _post(seller, f"{quote}/answer", {"accepted": True, "basis": "звонок"}))[0] == 200
    for key, value in (("opera_booking", "OP-1"), ("invoice_issued", "СЧ-7")):
        assert (await _post(seller, f"{path}/milestones", {"key": key, "value": value}))[0] == 200

    # Шаг денег — подсказкой, кнопки «Отметить оплату» больше нет.
    card = (await seller.get(card_href)).text
    assert sales_card.BY_MONEY in card and "Отметить оплату" not in card

    due = (utc_now().date() + timedelta(days=5)).isoformat()
    veha = {"kind": "balance", "amount": "270000", "due_date": due, "invoice_number": "СЧ-7"}
    assert (await _post(seller, f"{path}/payments", veha))[0] == 200
    receipt = {
        "inquiry_id": path.rsplit("/", 1)[1],
        "received_on": utc_now().date().isoformat(),
        "amount": "270000",
        "payer_name": "ТОО Альфа",
        "purpose": "Оплата по счёту СЧ-7",
        "basis": "п/п 15",
    }
    assert (await _post(seller, f"{API}/receipts", receipt))[0] == 200
    card = (await seller.get(card_href)).text
    paid_none = sales_money.PAID_OF.format(x=money(Decimal(0)), y=money(Decimal(270000)))
    assert paid_none in card and "Получена информация об оплате" in card
    assert "Подсказка: отнести" in card

    hint = _attribute_json(card[card.index('data-path="/allocations"') :], "data-payload")
    assert isinstance(hint, dict)
    assert (await _post(seller, f"{API}/allocations", hint))[0] == 200
    card = (await seller.get(card_href)).text
    total = money(Decimal(270000))
    assert "ждёт подтверждения" in card and f"· Остаток — {total}" in card
    assert sales_money.CONFIRM_BUTTON.format(sum=total) in card
    awaiting = (await seller.get(f"{SALES}/money?show=awaiting_confirmation")).text
    assert "ТОО Альфа" in awaiting

    # Окно подтверждения: begin → пароль кабинета → оплата подтверждена, шаг отмечен сам.
    allocation_ids = _attribute_json(card, "data-allocations")
    assert isinstance(allocation_ids, list) and len(allocation_ids) == 1
    intent = {"intent": {"kind": "confirm", "allocation_ids": allocation_ids}}
    receipt_api = f"{API}/receipts/{hint['receipt_id']}"
    begun = await seller.post(f"{receipt_api}/begin", json=intent, headers=SAME_ORIGIN)
    assert begun.status_code == 200
    done = await seller.post(
        f"{receipt_api}/complete",
        json={**intent, "challenge_id": begun.json()["challenge_id"], "password": PASSWORD},
        headers=SAME_ORIGIN,
    )
    assert done.status_code == 200 and done.json() == {"status": "confirmed"}
    card = (await seller.get(card_href)).text
    assert sales_money.PAID_OF.format(x=total, y=total) in card
    assert sales_card.BY_MONEY not in card  # «Оплата получена» отмечена, следующий — расчёт
    assert await _post(seller, f"{API}/allocations/{allocation_ids[0]}/remove", {}) == (
        409,
        "ERR-SALES-043",
    )


async def test_money_tab_queues_foreign_receipt_and_rights(
    client: AsyncClient,
    second_client: AsyncClient,
    third_client: AsyncClient,
    portal_hotel: PortalHotel,
) -> None:
    manager, seller, viewer = client, second_client, third_client
    await _team(
        manager,
        portal_hotel,
        (seller, "Продажник Денег", "rooms_member"),
        (viewer, "Смотрящий Денег", "viewer"),
    )
    page = await seller.get(f"{SALES}/money")
    assert page.status_code == 200
    assert sales_money.EMPTY["new"] in page.text and "Задолженность" in page.text
    assert f'href="{SALES}/money"' in (await seller.get(SALES)).text

    receipt = {
        "received_on": utc_now().date().isoformat(),
        "amount": "15000",
        "payer_name": "ИП Неизвестный",
        "basis": "п/п 99",
    }
    assert (await _post(seller, f"{API}/receipts", receipt))[0] == 200
    no_inquiry = (await seller.get(f"{SALES}/money?show=no_inquiry")).text
    assert "ИП Неизвестный" in no_inquiry and sales_money.NO_INQUIRY_HINT in no_inquiry
    start = no_inquiry.index('data-path="/receipts/') + len('data-path="/receipts/')
    receipt_id = no_inquiry[start : start + 36]

    # Смотрящий видит деньги и долги, но не вносит и не решает судьбу поступления.
    seen = await viewer.get(f"{SALES}/money?show=no_inquiry")
    assert seen.status_code == 200 and "ИП Неизвестный" in seen.text
    assert "Не наша оплата" not in seen.text
    assert sales_money.EMPTY["debts"] in (await viewer.get(f"{SALES}/money?show=debts")).text
    assert await _post(viewer, f"{API}/receipts", receipt) == (403, "ERR-SALES-006")

    foreign = {"reason": "Платёж другому отелю"}
    assert (await _post(seller, f"{API}/receipts/{receipt_id}/foreign", foreign))[0] == 200
    assert "ИП Неизвестный" not in (await seller.get(f"{SALES}/money?show=no_inquiry")).text
    # Незнакомый отбор не ломает страницу; чужой — 404.
    assert (await seller.get(f"{SALES}/money?dept=spa&show=nope")).status_code == 200
    assert (await manager.get(f"{SALES}/money")).status_code == 404
