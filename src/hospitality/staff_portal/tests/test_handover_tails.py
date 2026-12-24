"""Вкладка «Хвосты» раздела «Передача смены» (spec 0103 §5, #1562): запись, закрытие с исходом
и подтверждением, красная строка выезда, счётчик у пункта меню, метка в карточке проживания.
Номера, суммы и банки — выдуманные."""

# ruff: noqa: F811

from __future__ import annotations

import re
import uuid
from datetime import timedelta
from typing import Any

from httpx import AsyncClient

from hospitality.modules.guests import api as guests_api
from hospitality.modules.shift_handover import api as handover_api
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import StaffRole
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel, submit_login
from hospitality.staff_portal.tests.test_handover_cash import (  # noqa: F401  (фикстура)
    no_legacy_switches,
)
from hospitality.staff_portal.tests.test_memos_screens import (  # noqa: F401  (фикстура)
    shared_redis,
)
from tests.test_staff_auth import PASSWORD, RECEPTION, create_staff_user, unique_login

HOME = f"/staff/{HOTEL_SLUG}"
PAGE = f"{HOME}/handover"
API = f"{HOME}/api/handover/tails"
ORIGIN = {"origin": "https://test"}


async def _configure(tenant_id: uuid.UUID, *, opera: bool = False) -> None:
    config = TenantConfig.model_validate(
        {
            "profile": HotelProfile(city="Almaty", country_code="KZ"),
            "timezone": "Asia/Almaty",
            "default_language": "ru",
            "pms_source": "opera_report" if opera else "manual",
            "shift_handover": {"enabled": True, "banks": ("Банк Альфа",)},
        }
    )
    async with platform_session_scope() as session:
        await store_tenant_config(session, tenant_id, config)


async def _desk(client: AsyncClient, hotel: PortalHotel) -> None:
    login = unique_login()
    await create_staff_user(
        login, tenant_id=hotel.tenant_id, role=StaffRole.STAFF, service_keys=RECEPTION
    )
    await submit_login(client, login)


async def _post(client: AsyncClient, path: str, body: object = None) -> tuple[int, Any]:
    response = await client.post(path, json=body or {}, headers=ORIGIN)
    return response.status_code, response.json()


def _tail(rooms: str, kind: str, amount: str = "", text: str = "Суть") -> dict[str, str]:
    return {"rooms": rooms, "kind": kind, "amount": amount, "currency": "", "text": text}


async def test_desk_records_and_closes_tails_with_confirmation(
    client: AsyncClient,
    portal_hotel: PortalHotel,
    shared_redis: object,
    no_legacy_switches: None,
) -> None:
    await _configure(portal_hotel.tenant_id)
    await _desk(client, portal_hotel)
    page = (await client.get(PAGE, params={"tab": "tails"})).text
    assert "Новый хвост" in page and "Открытых хвостов нет." in page
    assert "без имени и телефона гостя" in page and "Ценности на хранении" in page
    assert f'href="{PAGE}?tab=tails" aria-current="page"' in page
    assert "Прошлые смены" not in page  # не старший
    # Без `memos.css` закрытое окно «Подтвердите, что это вы» стоит на странице открытым.
    assert "data-memo-confirm" in page and "/staff/static/memos.css?" in page

    status, paid = await _post(client, API, _tail("305", "pay_later", "15000"))
    assert status == 200 and paid["outcome"] is None
    status, refused = await _post(client, API, _tail("306", "deposit", "100") | {"currency": "USD"})
    assert (status, refused["error"]["code"]) == (422, "ERR-HANDOVER-004")
    _, deposit = await _post(client, API, _tail("307", "deposit", "20000"))
    page = (await client.get(PAGE, params={"tab": "tails"})).text
    assert "Итого открыто: 35\u00a0000,00\u00a0KZT" in page
    assert 'data-outcome="written_off"' not in page  # «Списано» — старшему

    assert await _post(client, f"{API}/{paid['id']}/close", {"outcome": "paid"}) == (
        200,
        {"id": paid["id"], "outcome": "paid"},
    )
    status, refused = await _post(client, f"{API}/{deposit['id']}/close", {"outcome": "returned"})
    assert (status, refused["error"]["code"]) == (422, "ERR-HANDOVER-004")
    intent = {"intent": {"kind": "close", "outcome": "returned"}}
    status, begun = await _post(client, f"{API}/{deposit['id']}/begin", intent)
    assert status == 200
    done = await _post(
        client,
        f"{API}/{deposit['id']}/complete",
        {**intent, "challenge_id": begun["challenge_id"], "password": PASSWORD},
    )
    # `status` ждёт окно подтверждения (`memo_confirm.js`): без него страница не перечитается —
    # тот же ответ у сервера-заглушки `test_handover_tails_script.py`.
    assert done == (200, {"id": deposit["id"], "outcome": "returned", "status": "closed"})
    page = (await client.get(PAGE, params={"tab": "tails"})).text
    assert "Закрыты за смену" in page and "Возвращено гостю" in page
    assert "закрыт: Возвращено гостю (подтверждено)" in page
    status, _ = await _post(client, f"{API}/{deposit['id']}/erase-text")
    assert status == 403


async def test_departed_guest_tail_is_red_counted_and_marked_on_the_stay(
    client: AsyncClient,
    portal_hotel: PortalHotel,
    shared_redis: object,  # и тестовый ключ шифрования: суть хвоста — шифртекст
    no_legacy_switches: None,
) -> None:
    await _configure(portal_hotel.tenant_id, opera=True)
    await submit_login(client, portal_hotel.login)  # менеджер
    leaving = utc_now() + timedelta(days=1)
    with tenant_context(portal_hotel.tenant_id):
        stays = [
            await guests_api.check_in(
                guests_api.StayCheckIn(room_number=room, check_out_at=leaving)
            )
            for room in ("601", "602")
        ]
    await _post(client, API, _tail("601", "pay_later", "9000"))
    await _post(client, API, _tail("602", "fine"))
    card = (await client.get(f"{HOME}/checkin", params={"room": "602"})).text
    assert re.search(r'<a class="badge badge-overdue" href="[^"]+\?tab=tails">хвост</a>', card)

    with tenant_context(portal_hotel.tenant_id):
        await guests_api.check_out(stays[0].stay.id)
        await handover_api.on_stay_checked_out(
            guests_api.StayCheckedOut(stay_id=stays[0].stay.id, room_number="601")
        )
    page = (await client.get(PAGE, params={"tab": "tails"})).text
    assert "Гость выехал, хвост не закрыт: 601 — Оплата потом" in page
    assert 'data-outcome="written_off"' in page  # менеджер списывает
    home = (await client.get(HOME)).text
    assert 'aria-label="гость выехал, хвост не закрыт: 1"' in home


async def test_note_written_after_the_erasure_can_be_erased_too(
    client: AsyncClient,
    portal_hotel: PortalHotel,
    shared_redis: object,
    no_legacy_switches: None,
) -> None:
    """Кнопка стирания остаётся, пока в истории есть текст о госте (spec 0103 §8)."""
    await _configure(portal_hotel.tenant_id)
    await submit_login(client, portal_hotel.login)  # менеджер
    _, tail = await _post(client, API, _tail("305", "other"))
    button = 'data-tail-action="erase-text"'
    assert button in (await client.get(PAGE, params={"tab": "tails"})).text
    assert (await _post(client, f"{API}/{tail['id']}/erase-text"))[0] == 200
    assert button not in (await client.get(PAGE, params={"tab": "tails"})).text
    assert (await _post(client, f"{API}/{tail['id']}/notes", {"text": "Звонили"}))[0] == 200
    assert button in (await client.get(PAGE, params={"tab": "tails"})).text
