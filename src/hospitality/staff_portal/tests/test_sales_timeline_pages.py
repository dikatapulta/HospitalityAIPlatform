"""«История» карточки запроса и объединение дублей в кабинете (spec 0098 §7, Н-4, #1602):
«Записать» звонок с обещанием — строка ленты и задача в «Моих делах»; подсказка дубля и
«Объединить с П-{n}» — второй запрос «Дубль»; «смотрит» ленты не видит и записать не может;
две карточки клиента с одним БИН — подсказка и «Перенести сюда»."""

# ruff: noqa: F811

from __future__ import annotations

from datetime import timedelta
from zoneinfo import ZoneInfo

from httpx import AsyncClient

from hospitality.shared.db import utc_now
from hospitality.staff_portal import sales_timeline
from hospitality.staff_portal.tests.conftest import PortalHotel, submit_login
from hospitality.staff_portal.tests.test_sales_pages import (
    ACCESS,
    API,
    SALES,
    SAME_ORIGIN,
    _hotel,
    _member,
    _post,
    third_client,  # noqa: F401  (фикстура третьего браузера)
)
from tests.conftest import fake_file_storage  # noqa: F401  (ключ шифрования полей)

ABOUT = "Договорились о трансфере из аэропорта"
PROMISE = "Прислать расчёт на 3 номера"


async def test_note_timeline_duplicate_hint_and_merge(
    client: AsyncClient,
    second_client: AsyncClient,
    third_client: AsyncClient,
    portal_hotel: PortalHotel,
    fake_file_storage: object,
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
    today = utc_now().astimezone(ZoneInfo("Asia/Almaty")).date()

    company = {"kind": "company", "name": "ТОО Альфа", "bin_iin": "123456789012"}
    client_id = (await seller.post(f"{API}/clients", json=company, headers=SAME_ORIGIN)).json()[
        "id"
    ]
    inquiry = {
        "department": "rooms",
        "source": "phone",
        "summary": "3 номера",
        "rooms_count": 3,
        "client_id": client_id,
        "check_in": (today + timedelta(days=20)).isoformat(),
        "check_out": (today + timedelta(days=22)).isoformat(),
    }
    first = (await seller.post(f"{API}/inquiries", json=inquiry, headers=SAME_ORIGIN)).json()
    second = (await seller.post(f"{API}/inquiries", json=inquiry, headers=SAME_ORIGIN)).json()

    card = (await seller.get(second["href"])).text
    assert "История" in card and "Записать" in card and sales_timeline.DUPLICATE_HINT in card
    assert "Объединить с П-1" in card

    note = {
        "kind": "call",
        "happened_on": today.isoformat(),
        "happened_time": None,
        "contact_id": None,
        "with_whom": "Секретарь",
        "about": ABOUT,
        "promise": PROMISE,
        "promise_due_on": (today + timedelta(days=1)).isoformat(),
        "promise_due_time": "11:00",
    }
    path = f"{API}/inquiries/{first['id']}/notes"
    assert await _post(seller, path, note) == (200, None)
    assert await _post(viewer, path, note) == (403, "ERR-SALES-006")
    card = (await seller.get(first["href"])).text
    assert ABOUT in card and f"Обещали: {PROMISE}" in card and f"Задача: {PROMISE}" in card
    viewer_card = (await viewer.get(first["href"])).text
    assert "История" not in viewer_card and ABOUT not in viewer_card

    merge = f"{API}/inquiries/{second['id']}/merge"
    assert await _post(seller, merge, {"number": 1}) == (200, None)
    card = (await seller.get(second["href"])).text
    assert "Объединён с П-1" in card and ABOUT in card
    gone = (await seller.get(first["href"])).text
    assert "Дубль" in gone and "Объединить с…" not in gone
    assert await _post(seller, merge, {"number": 999}) == (404, "ERR-SALES-001")


async def test_client_twins_hint_and_merge(
    client: AsyncClient, second_client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    seller_id, seller_login = await _member(portal_hotel.tenant_id, "Продажник Номеров")
    manager, seller = client, second_client
    await submit_login(manager, portal_hotel.login)
    assert (await _post(manager, ACCESS.format(seller_id), {"access": "rooms_member"}))[0] == 200
    await submit_login(seller, seller_login)

    ids = []
    for name in ("ТОО Бета", "Бета ТОО"):
        company = {"kind": "company", "name": name, "bin_iin": "210987654321"}
        created = await seller.post(f"{API}/clients", json=company, headers=SAME_ORIGIN)
        ids.append(created.json()["id"])
    kept, merged = ids
    page = (await seller.get(f"{SALES}/clients/{kept}")).text
    assert sales_timeline.CLIENT_DUPLICATE_HINT in page and "«Бета ТОО» — тот же БИН/ИИН" in page
    assert "Объединить клиентов" in page
    path = f"{API}/clients/{kept}/merge"
    assert await _post(seller, path, {"client_id": merged}) == (200, None)
    assert (await seller.get(f"{SALES}/clients/{merged}")).status_code == 404
    page = (await seller.get(f"{SALES}/clients/{kept}")).text
    assert sales_timeline.CLIENT_DUPLICATE_HINT not in page
