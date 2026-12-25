"""Подписи смены в кабинете (spec 0103 §6, §8; #1564): состав — выбор из списка на бланке,
вкладка «Подписи» — «Ждут моей подписи», подпись паролем в своей сессии, «Смена передана»
и отметки у строк подписи. Без флага подписей касса — как была. Имена и банки — выдуманные."""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from typing import Any

from httpx import AsyncClient

from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import StaffRole
from hospitality.shared.db import platform_session_scope
from hospitality.staff_portal.tests.conftest import PortalHotel, submit_login
from hospitality.staff_portal.tests.test_handover_cash import (
    API,
    BANKS,
    PAGE,
    SHIFT,
    _handover_id,
    _post,
)
from hospitality.staff_portal.tests.test_memos_screens import (  # noqa: F401  (фикстура)
    shared_redis,
)
from tests.test_staff_auth import PASSWORD, RECEPTION, create_staff_user, unique_login


async def _configure(tenant_id: uuid.UUID, *, signatures: bool = True) -> None:
    config = TenantConfig.model_validate(
        {
            "profile": HotelProfile(city="Almaty", country_code="KZ"),
            "timezone": "Asia/Almaty",
            "default_language": "ru",
            "shift_handover": {
                "enabled": True,
                "banks": BANKS,
                "signatures_enabled": signatures,
            },
        }
    )
    async with platform_session_scope() as session:
        await store_tenant_config(session, tenant_id, config)


async def _desk(hotel: PortalHotel, name: str) -> tuple[str, uuid.UUID]:
    login = unique_login()
    user_id = await create_staff_user(
        login,
        tenant_id=hotel.tenant_id,
        role=StaffRole.STAFF,
        service_keys=RECEPTION,
        display_name=name,
    )
    return login, user_id


async def _sign(client: AsyncClient, api: str, revision: int, remark: str = "") -> tuple[int, Any]:
    intent = {"intent": {"kind": "sign", "revision": revision, "remark": remark}}
    status, begun = await _post(client, f"{api}/begin", intent)
    assert status == 200, begun
    answer = {**intent, "challenge_id": begun["challenge_id"], "password": PASSWORD}
    return await _post(client, f"{api}/complete", answer)


async def test_desk_declares_roster_and_each_signs_in_own_session(
    client: AsyncClient, portal_hotel: PortalHotel, shared_redis: object
) -> None:
    await _configure(portal_hotel.tenant_id)
    out_login, out_id = await _desk(portal_hotel, "Алия Сдающая")
    in_login, in_id = await _desk(portal_hotel, "Берик Принимающий")
    await submit_login(client, out_login)

    page = (await client.get(PAGE, params=SHIFT)).text
    assert "?tab=signatures" in page
    assert '<select class="hs-input hs-signer" data-field="out.1"' in page
    assert "Берик Принимающий" in page and "Состав смены — внизу бланка" in page
    api = f"{API}/{_handover_id(page)}"
    status, view = await _post(client, f"{api}/fields", {"name": "out.1", "value": str(out_id)})
    assert (status, view["values"]["out.1"]) == (200, str(out_id))
    status, refused = await _post(client, f"{api}/fields", {"name": "in.1", "value": str(out_id)})
    assert (status, refused["error"]["details"][0]["problem"]) == (422, "signer_twice")
    status, refused = await _post(client, f"{api}/freeze")
    assert (status, refused["error"]["details"][0]["problem"]) == (422, "roster")
    await _post(client, f"{api}/fields", {"name": "in.1", "value": str(in_id)})
    assert await _post(client, f"{api}/freeze") == (200, {"status": "frozen"})

    page = (await client.get(PAGE, params=SHIFT)).text
    assert "Подписано на бумаге" not in page
    # До закрытия смены строка бланка без отметки: подписи ещё впереди.
    assert "Алия Сдающая — ждём подписи" in page and "не подписал(а) в программе" not in page
    assert "Ваша подпись ждёт" in page
    tab = (await client.get(PAGE, params={"tab": "signatures"})).text
    assert "Ждут моей подписи" in tab and "Вы сдаёте смену." in tab
    assert "Принять с замечанием" not in tab and "data-memo-confirm" in tab
    assert (await _sign(client, api, 1)) == (200, {"status": "frozen"})
    tab = (await client.get(PAGE, params={"tab": "signatures"})).text
    assert "Сейчас вашей подписи не ждёт ни одна смена." in tab

    client.cookies.clear()
    await submit_login(client, in_login)
    tab = (await client.get(PAGE, params={"tab": "signatures"})).text
    assert "Вы принимаете смену." in tab and "Принять с замечанием" in tab
    # Видел редакцию 2, а под подпись стоит 1 — страница устарела.
    intent = {"intent": {"kind": "sign", "revision": 2, "remark": ""}}
    status, refused = await _post(client, f"{api}/begin", intent)
    assert (status, refused["error"]["code"]) == (409, "ERR-HANDOVER-002")
    assert (await _sign(client, api, 1, "Сейф не пересчитан")) == (200, {"status": "closed"})

    page = (await client.get(PAGE, params=SHIFT)).text
    assert "Смена передана" in page
    assert "✓ принял(а) с замечанием" in page and "«Сейф не пересчитан»" in page
    assert page.count("✓ в программе") == 2 and "не подписал(а) в программе" not in page


async def test_without_signature_flag_cash_closes_on_paper_as_before(
    client: AsyncClient, portal_hotel: PortalHotel, shared_redis: object
) -> None:
    await _configure(portal_hotel.tenant_id, signatures=False)
    login, _ = await _desk(portal_hotel, "Алия Сдающая")
    await submit_login(client, login)
    page = (await client.get(PAGE, params=SHIFT)).text
    assert "tab=signatures" not in page and "hs-signer" not in page
    assert 'data-field="out.1"' in page
    api = f"{API}/{_handover_id(page)}"
    await _post(client, f"{api}/fields", {"name": "out.1", "value": "Алия"})
    await _post(client, f"{api}/freeze")
    page = (await client.get(PAGE, params=SHIFT)).text
    assert "Подписано на бумаге" in page and "в программе" not in page
    assert (await client.get(PAGE, params={"tab": "signatures"})).status_code == 200
    intent = {"intent": {"kind": "sign", "revision": 1, "remark": ""}}
    status, refused = await _post(client, f"{api}/begin", intent)
    assert (status, refused["error"]["code"]) == (404, "ERR-HANDOVER-001")
    assert await _post(client, f"{api}/signed-on-paper") == (200, {"status": "closed"})
