"""Экран «Касса» раздела «Передача смены» при флаге отеля (spec 0103 §4, #1561).

Флаг включён — тот же адрес отдаёт бланк модуля: поля ввода без формул, ячейки и проверки
считает сервер; «Зафиксировать», «Подписано на бумаге», исправление после закрытия паролем,
«Прошлые смены». Флаг выключен — прежний ручной бланк до буквы. Банки — выдуманные.
"""

# ruff: noqa: F811

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from httpx import AsyncClient

from hospitality.platform.cabinet_sections import CabinetSection
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import StaffRole
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.staff_portal import section_list
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel, submit_login
from hospitality.staff_portal.tests.test_memos_screens import (  # noqa: F401  (фикстура)
    shared_redis,
)
from tests.test_staff_auth import PASSWORD, RECEPTION, create_staff_user, unique_login

HOME = f"/staff/{HOTEL_SLUG}"
PAGE = f"{HOME}/handover"
API = f"{HOME}/api/handover"
SHIFT = {"date": "2026-12-01", "shift": "day"}
ORIGIN = {"origin": "https://test"}
NBSP = "\u00a0"
BANKS = ("Банк Альфа", "Банк Бета")


async def _configure(tenant_id: uuid.UUID, *, enabled: bool = True) -> None:
    config = TenantConfig.model_validate(
        {
            "profile": HotelProfile(city="Almaty", country_code="KZ"),
            "timezone": "Asia/Almaty",
            "default_language": "ru",
            "shift_handover": {"enabled": enabled, "banks": BANKS},
        }
    )
    async with platform_session_scope() as session:
        await store_tenant_config(session, tenant_id, config)


async def _sign_in(
    client: AsyncClient, hotel: PortalHotel, role: StaffRole, services: tuple[str, ...] = RECEPTION
) -> None:
    login = unique_login()
    await create_staff_user(login, tenant_id=hotel.tenant_id, role=role, service_keys=services)
    await submit_login(client, login)


async def _post(client: AsyncClient, path: str, body: object = None) -> tuple[int, Any]:
    response = await client.post(path, json=body or {}, headers=ORIGIN)
    return response.status_code, response.json()


def _handover_id(page: str) -> str:
    match = re.search(r'data-handover-cash data-id="([0-9a-f-]{36})"', page)
    assert match is not None
    return match.group(1)


@pytest.fixture
def no_legacy_switches(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("ENABLE_HANDOVER_MANUAL", "false")
    monkeypatch.setenv("ENABLE_DEMO_HANDOVER", "false")
    get_settings.cache_clear()
    yield
    monkeypatch.undo()
    get_settings.cache_clear()


async def test_cash_screen_is_counted_by_the_server_and_closes_on_paper(
    client: AsyncClient,
    portal_hotel: PortalHotel,
    shared_redis: object,
    no_legacy_switches: None,
) -> None:
    await _configure(portal_hotel.tenant_id)
    await _sign_in(client, portal_hotel, StaffRole.STAFF)

    response = await client.get(PAGE, params=SHIFT)
    assert response.status_code == 200
    page = response.text
    handover_id = _handover_id(page)
    assert "Касса смены: впишите суммы" in page and "Дневная, 01.12.2026" in page
    assert "Черновик · редакция 1" in page and "ЧЕРНОВИК — не подписывать" in page
    assert 'data-field="terminal.Банк Альфа"' in page and "Терминал — с 00:00" in page
    assert "data-calc" not in page and "data-in=" not in page  # формул на странице нет
    assert "Прошлые смены" not in page and "Передана на бумаге" not in page  # не старший
    home = (await client.get(HOME)).text
    assert f'href="{PAGE}"' in home

    api = f"{API}/{handover_id}"
    status, view = await _post(
        client, f"{api}/fields", {"name": "terminal.Банк Альфа", "value": "100+37,5"}
    )
    assert status == 200
    assert view["values"]["terminal.Банк Альфа"] == "137,50"
    assert view["cells"]["card_total"] == f"137,50{NBSP}тг"
    status, refused = await _post(
        client, f"{api}/fields", {"name": "terminal.Банк Дельта", "value": "1"}
    )
    assert (status, refused["error"]["code"]) == (422, "ERR-HANDOVER-003")

    await _post(client, f"{api}/fields", {"name": "kind", "value": "mismatch"})
    await _post(client, f"{api}/fields", {"name": "pms.Банк Альфа", "value": "150"})
    status, view = await _post(client, f"{api}/fields", {"name": "refund_card", "value": "12,5"})
    assert view["checks"]["card"] == {"ok": True, "text": "✓ сходится с учётом возврата"}
    await _post(client, f"{api}/fields", {"name": "x_cash", "value": "1000"})
    status, view = await _post(client, f"{api}/fields", {"name": "count.500", "value": "1"})
    assert view["cells"]["sum.500"] == "500"
    assert view["checks"]["cash"]["text"] == f"✗ недостача −500,00{NBSP}тг к X-отчёту"

    assert await _post(client, f"{api}/freeze") == (200, {"status": "frozen"})
    page = (await client.get(PAGE, params=SHIFT)).text
    assert "Зафиксирована" in page and "· код " in page and "ЧЕРНОВИК" not in page
    assert "Подписано на бумаге" in page and 'data-action="reopen"' in page
    assert "readonly" in page and 'data-kind="match"' not in page
    status, refused = await _post(client, f"{api}/fields", {"name": "coins", "value": "1"})
    assert (status, refused["error"]["code"]) == (409, "ERR-HANDOVER-002")
    assert await _post(client, f"{api}/signed-on-paper") == (200, {"status": "closed"})
    status, refused = await _post(
        client, f"{API}/paper", {"shift_date": "2026-12-01", "shift_key": "night"}
    )
    assert (status, refused["error"]["code"]) == (403, "ERR-HANDOVER-005")


async def test_manager_corrects_a_closed_shift_with_password_and_sees_the_mark(
    client: AsyncClient, portal_hotel: PortalHotel, shared_redis: object
) -> None:
    await _configure(portal_hotel.tenant_id)
    await submit_login(client, portal_hotel.login)  # менеджер
    page = (await client.get(PAGE, params=SHIFT)).text
    assert "Прошлые смены" in page and "Передана на бумаге" in page
    api = f"{API}/{_handover_id(page)}"
    await _post(client, f"{api}/fields", {"name": "terminal.Банк Бета", "value": "10"})
    await _post(client, f"{api}/freeze")
    await _post(client, f"{api}/signed-on-paper")
    page = (await client.get(PAGE, params=SHIFT)).text
    assert 'data-action="correct"' in page and "data-memo-confirm" in page

    intent = {"intent": {"kind": "correct", "reason": "Сумма Бета с чека другая"}}
    status, begun = await _post(client, f"{api}/begin", intent)
    assert status == 200
    done = await _post(
        client,
        f"{api}/complete",
        {**intent, "challenge_id": begun["challenge_id"], "password": PASSWORD},
    )
    assert done == (200, {"status": "closed"})
    page = (await client.get(PAGE, params=SHIFT)).text
    assert "Исправление после закрытия — черновик редакции 2" in page
    assert "Причина исправления: Сумма Бета с чека другая" in page
    assert 'data-action="freeze"' in page
    await _post(client, f"{api}/fields", {"name": "terminal.Банк Бета", "value": "12"})
    await _post(client, f"{api}/freeze")

    history = (await client.get(PAGE, params={"tab": "history"})).text
    assert "01.12.2026" in history and "исправлено после закрытия" in history


async def test_open_correction_is_read_only_for_the_desk(
    client: AsyncClient, portal_hotel: PortalHotel, shared_redis: object
) -> None:
    await _configure(portal_hotel.tenant_id)
    await submit_login(client, portal_hotel.login)  # менеджер
    api = f"{API}/{_handover_id((await client.get(PAGE, params=SHIFT)).text)}"
    await _post(client, f"{api}/freeze")
    await _post(client, f"{api}/signed-on-paper")
    intent = {"intent": {"kind": "correct", "reason": "Сумма с чека другая"}}
    _, begun = await _post(client, f"{api}/begin", intent)
    answer = {**intent, "challenge_id": begun["challenge_id"], "password": PASSWORD}
    assert (await _post(client, f"{api}/complete", answer))[0] == 200

    client.cookies.clear()
    await _sign_in(client, portal_hotel, StaffRole.STAFF)
    page = (await client.get(PAGE, params=SHIFT)).text
    assert "Исправление после закрытия — черновик редакции 2" in page
    assert 'data-action="freeze"' not in page and "data-kind=" not in page and "readonly" in page
    for path, body in (("fields", {"name": "coins", "value": "1"}), ("freeze", {})):
        status, refused = await _post(client, f"{api}/{path}", body)
        assert (status, refused["error"]["code"]) == (403, "ERR-HANDOVER-005")


async def test_desk_returns_to_the_previous_shift_from_the_current_one(
    client: AsyncClient, portal_hotel: PortalHotel, shared_redis: object, no_legacy_switches: None
) -> None:
    """В 08:05 ночной черновик дописывает и рядовой сотрудник; с прошлой смены дальше назад
    ссылки нет — иначе пролистывание плодит пустые черновики."""
    await _configure(portal_hotel.tenant_id)
    await _sign_in(client, portal_hotel, StaffRole.STAFF)
    page = (await client.get(PAGE)).text
    link = re.search(r'Прошлая смена: <a href="([^"]+)">', page)
    assert link is not None
    before = await client.get(link.group(1).replace("&amp;", "&"))
    assert before.status_code == 200
    assert "Черновик · редакция 1" in before.text and "Прошлая смена" not in before.text
    assert _handover_id(before.text) != _handover_id(page)


async def test_flag_off_keeps_the_manual_blank_and_unknown_address_without_switches(
    client: AsyncClient, portal_hotel: PortalHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _configure(portal_hotel.tenant_id, enabled=False)
    await submit_login(client, portal_hotel.login)
    monkeypatch.setenv("ENABLE_HANDOVER_MANUAL", "true")
    get_settings.cache_clear()
    try:
        page = (await client.get(PAGE)).text
        assert "data-handover-manual-only" in page and "data-handover-cash" not in page
        monkeypatch.setenv("ENABLE_HANDOVER_MANUAL", "false")
        get_settings.cache_clear()
        assert (await client.get(PAGE)).status_code == 404
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


async def test_cash_is_for_reception_and_managers(
    client: AsyncClient, portal_hotel: PortalHotel, shared_redis: object, no_legacy_switches: None
) -> None:
    await _configure(portal_hotel.tenant_id)
    await _sign_in(client, portal_hotel, StaffRole.STAFF, services=("housekeeping",))
    assert (await client.get(PAGE)).status_code == 403


def test_module_hotel_section_is_not_marked_demo(monkeypatch: pytest.MonkeyPatch) -> None:
    """На staging демо-выключатель включён, но у отеля с флагом модуля раздел — не демо:
    ни в меню, ни на экране «Разделы отеля»."""
    monkeypatch.setenv("ENABLE_DEMO_HANDOVER", "true")
    get_settings.cache_clear()
    try:
        entry = next(e for e in section_list.SECTIONS if e.key is CabinetSection.HANDOVER)
        module = TenantConfig.model_validate(
            {
                "profile": HotelProfile(city="Almaty", country_code="KZ"),
                "timezone": "Asia/Almaty",
                "default_language": "ru",
                "shift_handover": {"enabled": True, "banks": BANKS},
            }
        )
        assert section_list.is_demo(entry)
        assert not section_list.is_demo(entry, module)
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
