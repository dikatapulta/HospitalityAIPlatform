"""«Для бухгалтерии: листы для 1С» в карточке запроса (spec 0100 §5, #1520): кнопка «Данные счёта
для 1С» по принятой версии и проверенным реквизитам плательщика, скачивание без кэша; «Строки
для акта» до выезда — подсказка и 409; без `transfer_accounting` раздела нет."""

# ruff: noqa: F811

from __future__ import annotations

import uuid

from httpx import AsyncClient

from hospitality.modules.sales import api as sales_api
from hospitality.platform.staff_actions import StaffActor
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import sales_accounting_view as view
from hospitality.staff_portal.tests.conftest import PortalHotel, submit_login
from hospitality.staff_portal.tests.test_sales_pages import (  # noqa: F401  (фикстура)
    ACCESS,
    API,
    SALES,
    SAME_ORIGIN,
    _member,
    _post,
    third_client,
)
from hospitality.staff_portal.tests.test_sales_quote_money_pages import (
    _draft,
    _hotel,
    _quote_id,
)

REQUISITES = sales_api.RequisitesInput(
    legal_address="г. Алматы, пр. Абая, 10",
    iik="KZ86125KZT5004100100",
    bik="HSBKKZKX",
    bank_name="Банк",
)


async def _verified_client(tenant_id: uuid.UUID, head: AsyncClient, head_id: uuid.UUID) -> str:
    """Клиент с реквизитами, проверенными руководителем (`transfer_accounting`): экрана
    реквизитов в кабинете ещё нет — модулем."""
    body = {"kind": "company", "name": "ТОО Арман", "bin_iin": "040140000385"}
    created = await head.post(f"{API}/clients", json=body, headers=SAME_ORIGIN)
    assert created.status_code == 200
    client_id = uuid.UUID(created.json()["id"])
    actor = sales_api.SalesActor(
        staff=StaffActor(user_id=head_id, display_name="Руководитель Номеров"),
        access=sales_api.SalesAccess.from_marks(["rooms:head"]),
    )
    with tenant_context(tenant_id):
        await sales_api.set_client_requisites(actor, client_id, REQUISITES)
        await sales_api.verify_client_requisites(actor, client_id)
    return str(client_id)


async def test_invoice_data_button_and_sale_lines_hint(
    client: AsyncClient,
    second_client: AsyncClient,
    third_client: AsyncClient,
    portal_hotel: PortalHotel,
) -> None:
    manager, seller, head = client, second_client, third_client
    await _hotel(portal_hotel.tenant_id)
    await submit_login(manager, portal_hotel.login)
    people = ((seller, "Продажник", "rooms_member"), (head, "Руководитель Номеров", "rooms_head"))
    ids = []
    for person, name, access in people:
        user_id, login = await _member(portal_hotel.tenant_id, name)
        assert (await _post(manager, ACCESS.format(user_id), {"access": access}))[0] == 200
        await submit_login(person, login)
        ids.append(user_id)
    client_id = await _verified_client(portal_hotel.tenant_id, head, ids[1])
    draft = _draft(12, "25000")
    room = draft["lines"][0]  # type: ignore[index]
    body = {
        "department": "rooms",
        "source": "phone",
        "summary": "Группа на конференцию",
        "client_id": client_id,
        "rooms_count": 12,
        "check_in": room["check_in"],
        "check_out": room["check_out"],
    }
    created = await seller.post(f"{API}/inquiries", json=body, headers=SAME_ORIGIN)
    assert created.status_code == 200
    card_href, path = created.json()["href"], f"{API}/inquiries/{created.json()['id']}"
    assert (await _post(seller, f"{path}/quote", draft))[0] == 200
    card = (await seller.get(card_href)).text
    assert view.TITLE in card and view.INVOICE_HINTS[sales_api.InvoiceProblem.NO_ACCEPTED] in card
    quote_id = _quote_id(card)
    quote = f"{API}/quotes/{quote_id}"
    assert (await _post(seller, f"{quote}/submit", {}))[0] == 200
    assert (await _post(head, f"{quote}/approve", {}))[0] == 200
    assert (await _post(seller, f"{path}/availability", {}))[0] == 200
    assert (await _post(seller, f"{quote}/send", {}))[0] == 200
    answer = {"accepted": True, "basis": "Письмо клиента"}
    assert (await _post(seller, f"{quote}/answer", answer))[0] == 200

    card = (await seller.get(card_href)).text
    invoice_href = f"{SALES}/quotes/{quote_id}/invoice-data"
    assert f'href="{invoice_href}"' in card and view.INVOICE_BUTTON in card
    assert "Строки для акта — после выезда гостей" in card
    assert f"/inquiries/{created.json()['id']}/sale-lines" not in card

    invoice = await seller.get(invoice_href)
    assert invoice.status_code == 200 and invoice.content
    assert invoice.headers["cache-control"] == "no-store"
    assert "attachment" in invoice.headers["content-disposition"]
    early = await head.get(f"{SALES}/inquiries/{created.json()['id']}/sale-lines")
    assert (early.status_code, early.json()["error"]["code"]) == (409, "ERR-SALES-091")

    # Отдел залов запроса номеров не видит: ни раздела, ни файла.
    events = third_client
    user_id, login = await _member(portal_hotel.tenant_id, "Залы")
    assert (await _post(manager, ACCESS.format(user_id), {"access": "events_member"}))[0] == 200
    await submit_login(events, login)
    assert (await events.get(invoice_href)).status_code == 404
