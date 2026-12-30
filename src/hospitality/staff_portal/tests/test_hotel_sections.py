"""Экран «Разделы отеля» (spec 0087 §6, #1215): только суперадмин, галочки, сохранение.

Правила набора — `tests/test_cabinet_sections.py`, кабинет под набором — `test_sections.py`.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from httpx import AsyncClient, Response
from structlog.testing import capture_logs

from hospitality.platform.cabinet_sections import (
    _REQUIRED_TITLES,
    ERR_SECTION_REQUIRED,
    CabinetSection,
    open_sections,
)
from hospitality.platform.config import (
    HotelProfile,
    TenantConfig,
    load_tenant_config,
    store_tenant_config,
)
from hospitality.platform.models import StaffRole, Tenant
from hospitality.platform.totp import code_at, time_step
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.staff_portal import section_list
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel, submit_login
from hospitality.staff_portal.tests.test_queue import _make_request
from tests.test_staff_auth import PASSWORD, RECEPTION, create_staff_user, unique_login
from tests.test_staff_superadmin import create_superadmin

HOME = f"/staff/{HOTEL_SLUG}"
PAGE = f"{HOME}/sections"
ACTION = f"{HOME}/api/sections"
SAME_ORIGIN = {"origin": "https://test"}
PILOT_SET = ("handover", "memos", "ideas")
MENU_LINK = f'href="{PAGE}"'


@pytest.fixture(autouse=True)
def switches() -> Iterator[pytest.MonkeyPatch]:
    """Выключатели сервера — явные: `.env` разработчика экрана не меняет. Свой MonkeyPatch,
    не общая фикстура — причина в `_fake_rate_limit` кабинета."""
    patcher = pytest.MonkeyPatch()
    for name in ("ENABLE_SERVICE_REQUESTS", "ENABLE_GUEST_DOCUMENTS", "ENABLE_TURNOVER_BOARD"):
        patcher.setenv(name, "false")
    patcher.setenv("ENABLE_HANDOVER_MANUAL", "true")
    get_settings.cache_clear()
    yield patcher
    patcher.undo()
    get_settings.cache_clear()


def _switch_on(switches: pytest.MonkeyPatch, *names: str) -> None:
    for name in names:
        switches.setenv(name, "true")
    get_settings.cache_clear()


async def _hotel(
    tenant_id: uuid.UUID, chosen: tuple[str, ...] | None = PILOT_SET, **fields: Any
) -> None:
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
                memos_enabled=True,
                ideas_enabled=True,
                cabinet_sections=chosen,
                **fields,
            ),
        )


async def _config(tenant_id: uuid.UUID) -> TenantConfig:
    async with platform_session_scope() as session:
        return await load_tenant_config(session, tenant_id)


async def _stored(tenant_id: uuid.UUID) -> tuple[str, ...] | None:
    return (await _config(tenant_id)).cabinet_sections


async def _superadmin(client: AsyncClient, hotel: PortalHotel) -> uuid.UUID:
    staff_login = unique_login()
    user_id, secret = await create_superadmin(hotel.tenant_id, staff_login)
    response = await client.post(
        f"{HOME}/superadmin",
        data={
            "login": staff_login.lower(),
            "password": PASSWORD,
            "code": code_at(secret, time_step(utc_now())),
        },
    )
    assert response.status_code == 303
    return user_id


async def _save(client: AsyncClient, sections: list[str] | None, *, path: str = ACTION) -> Response:
    return await client.post(path, json={"sections": sections}, headers=SAME_ORIGIN)


def _boxes(html: str) -> dict[str, str]:
    """Галочки раздела: ключ → атрибуты после value. «Обзор» и «Сотрудники» — без имени."""
    return dict(re.findall(r'<input type="checkbox" name="section" value="(\w+)"([^>]*)>', html))


def _checked(html: str) -> list[str]:
    """То, что `hotel_sections.js` отправит: отмеченные, несъёмные тоже."""
    return [key for key, attributes in _boxes(html).items() if " checked" in attributes]


def _locked(html: str) -> set[str]:
    return {key for key, attributes in _boxes(html).items() if " disabled" in attributes}


def _group(html: str, title: str) -> str:
    return html.split(f"<legend>{title}</legend>")[1].split("</fieldset>")[0]


# ---------------------------------------------------------------------------
# Права
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("role", "services"),
    [
        (StaffRole.MANAGER, ()),
        (StaffRole.SENIOR, tuple(RECEPTION)),
        (StaffRole.STAFF, tuple(RECEPTION)),
    ],
)
async def test_only_the_superadmin_sees_and_saves(
    client: AsyncClient, portal_hotel: PortalHotel, role: StaffRole, services: tuple[str, ...]
) -> None:
    await _hotel(portal_hotel.tenant_id)
    staff_login = unique_login()
    await create_staff_user(
        staff_login, tenant_id=portal_hotel.tenant_id, role=role, service_keys=services
    )
    await submit_login(client, staff_login)

    assert MENU_LINK not in (await client.get(HOME)).text
    page = await client.get(PAGE)
    assert page.status_code == 403
    assert "data-hotel-sections" not in page.text
    refused = await _save(client, None)
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == "ERR-AUTH-003"
    assert await _stored(portal_hotel.tenant_id) == PILOT_SET


async def test_without_a_session_there_is_no_screen(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)

    page = await client.get(PAGE)

    assert page.status_code == 303
    assert page.headers["location"].split("?")[0].endswith("/login")
    assert (await _save(client, None)).status_code == 401
    assert await _stored(portal_hotel.tenant_id) == PILOT_SET


async def test_superadmin_of_one_hotel_does_not_change_another(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    async with platform_session_scope() as session:
        other = Tenant(slug="other-hotel", name="Other Hotel")
        session.add(other)
        await session.flush()
        other_id = other.id
    await _hotel(other_id)
    await _superadmin(client, portal_hotel)

    assert (await client.get("/staff/other-hotel/sections")).status_code == 403
    refused = await _save(client, None, path="/staff/other-hotel/api/sections")
    assert refused.status_code == 403
    assert await _stored(other_id) == PILOT_SET


@pytest.mark.parametrize(
    ("headers", "status_code"),
    [
        ({}, 403),
        ({"origin": "https://evil.example"}, 403),
        # Простой запрос формы чужого сайта: тело не JSON — до щита не доходит.
        ({"origin": "https://test", "content-type": "text/plain"}, 422),
    ],
)
async def test_another_site_cannot_save(
    client: AsyncClient, portal_hotel: PortalHotel, headers: dict[str, str], status_code: int
) -> None:
    await _hotel(portal_hotel.tenant_id)
    await _superadmin(client, portal_hotel)

    refused = await client.post(
        ACTION,
        content='{"sections": null}',
        headers={"content-type": "application/json"} | headers,
    )

    assert refused.status_code == status_code
    assert await _stored(portal_hotel.tenant_id) == PILOT_SET


# ---------------------------------------------------------------------------
# Экран
# ---------------------------------------------------------------------------


async def test_screen_stays_under_an_empty_set(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Набором экран не скрыть: иначе вернуть разделы было бы нечем."""
    await _hotel(portal_hotel.tenant_id, ())
    await _superadmin(client, portal_hotel)

    page = await client.get(PAGE)

    assert page.status_code == 200
    assert MENU_LINK in page.text
    assert 'aria-current="page"' in page.text.split(MENU_LINK)[1][:40]
    assert _checked(page.text) == []
    assert "Нужен всегда" in page.text
    # «Обзор» и «Сотрудники» — отмечены, не снимаются и в набор не идут.
    assert page.text.count('<input type="checkbox" checked disabled') == 2


async def test_screen_shows_the_set_and_the_switched_off_sections_apart(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    await _superadmin(client, portal_hotel)

    page = (await client.get(PAGE)).text

    assert _checked(page) == ["handover", "ideas", "memos"]
    assert re.search(r"data-show-all>", page)
    assert "data-section-list>" in page
    off = _group(page, "Выключены на сервере")
    assert "Галочка сама их не откроет" in off
    assert {"turnovers", "stats", "mentor", "codex_link", "demo_data"} <= set(_boxes(off))
    assert {"handover", "memos", "requests"} <= set(_boxes(_group(page, "Работа")))
    assert {"knowledge", "chat_look"} <= set(_boxes(_group(page, "Управление")))
    # Каждый раздел назван ровно раз: без «Обзора» и «Сотрудников» — все ключи набора.
    assert len(_boxes(page)) == len(CabinetSection) - 2


async def test_without_a_set_everything_is_checked_and_the_list_is_folded(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id, None)
    await _superadmin(client, portal_hotel)

    page = (await client.get(PAGE)).text

    assert "data-show-all checked>" in page
    assert "data-section-list hidden>" in page
    assert len(_checked(page)) == len(CabinetSection) - 2
    # Меню прежнее, экран — его последний пункт.
    assert f'href="{HOME}/requests"' in page and MENU_LINK in page


async def test_section_held_by_a_feature_is_locked_with_its_reason(
    client: AsyncClient, portal_hotel: PortalHotel, switches: pytest.MonkeyPatch
) -> None:
    """Набор записан мимо правил — галочка стоит: раздел открыт на деле."""
    _switch_on(switches, "ENABLE_SERVICE_REQUESTS", "ENABLE_GUEST_DOCUMENTS")
    await _hotel(portal_hotel.tenant_id, escalation_category_key="reception")
    await _superadmin(client, portal_hotel)

    page = (await client.get(PAGE)).text

    assert _locked(page) == {"requests", "act_requests"}
    assert {"requests", "act_requests"} <= set(_checked(page))
    assert "Нужен: туда приходят заявки гостей" in page
    assert "обращения, где гостю нужен человек" in page
    assert "Нужен: туда приходят документы гостей." in page


async def test_turnover_board_is_removable_only_with_its_writers(
    client: AsyncClient, portal_hotel: PortalHotel, switches: pytest.MonkeyPatch
) -> None:
    """Галочка доски снимается, но отказ решает новый набор — вместе с «Заселением» и
    «Номерами» она уходит, без них остаётся."""
    _switch_on(switches, "ENABLE_TURNOVER_BOARD")
    await _hotel(portal_hotel.tenant_id, None)
    await _superadmin(client, portal_hotel)

    page = (await client.get(PAGE)).text
    refused = await _save(client, ["checkin", "memos"])
    saved = await _save(client, ["memos"])

    assert "turnovers" in _checked(page)
    assert _locked(page) == set()
    assert (
        "Нужен, пока показываются «Заселение» или «Номера»: "
        "туда приходят выезды, которые отмечает стойка." in page
    )
    assert refused.status_code == 409
    assert saved.status_code == 200
    assert await _stored(portal_hotel.tenant_id) == ("memos",)


async def test_open_requests_are_named_before_the_queue_is_hidden(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id, ("requests", "memos"))
    await _make_request(portal_hotel.tenant_id, "полотенца", room_number="305")
    await _superadmin(client, portal_hotel)

    page = (await client.get(PAGE)).text

    assert "Открытых заявок: 1. Скроете раздел — кабинет перестанет о них напоминать." in page
    assert "requests" not in _locked(page)


async def test_hotel_without_a_config_opens_the_screen_and_refuses_to_save(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Онбординг не завершён — страница открывается, сохранять ещё некуда."""
    await _superadmin(client, portal_hotel)

    assert (await client.get(PAGE)).status_code == 200
    assert (await _save(client, ["memos"])).status_code == 409


# ---------------------------------------------------------------------------
# Сохранение
# ---------------------------------------------------------------------------


async def test_saving_changes_the_menu_of_the_staff_and_is_logged(
    client: AsyncClient, second_client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id, None)
    user_id = await _superadmin(client, portal_hotel)
    await submit_login(second_client, portal_hotel.login)
    assert f'href="{HOME}/summary"' in (await second_client.get(HOME)).text

    with capture_logs() as logs:
        saved = await _save(client, ["memos", "handover"])

    assert saved.json() == {"ok": True}
    # Порядок — меню, а не запроса.
    assert await _stored(portal_hotel.tenant_id) == ("handover", "memos")
    [event] = [entry for entry in logs if entry["event"] == "cabinet_sections_updated"]
    assert event["user_id"] == str(user_id)
    assert (event["before"], event["after"]) == (None, ("handover", "memos"))
    menu = (await second_client.get(HOME)).text
    assert f'href="{HOME}/memos"' in menu
    assert f'href="{HOME}/summary"' not in menu
    assert (await second_client.get(f"{HOME}/summary")).status_code == 404
    assert "Сохранено." in (await client.get(f"{PAGE}?saved=1")).text
    assert "Сохранено." not in (await client.get(PAGE)).text


async def test_show_all_removes_the_set(client: AsyncClient, portal_hotel: PortalHotel) -> None:
    await _hotel(portal_hotel.tenant_id)
    await _superadmin(client, portal_hotel)

    assert (await _save(client, None)).status_code == 200
    assert await _stored(portal_hotel.tenant_id) is None


async def test_refusal_names_the_reason_and_writes_nothing(
    client: AsyncClient, portal_hotel: PortalHotel, switches: pytest.MonkeyPatch
) -> None:
    """Страницу открыли до того, как функцию включили: отказ — словами, набор прежний."""
    await _hotel(portal_hotel.tenant_id)
    await _superadmin(client, portal_hotel)
    _switch_on(switches, "ENABLE_SERVICE_REQUESTS")

    refused = await _save(client, ["memos"])

    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == ERR_SECTION_REQUIRED
    assert refused.json()["error"]["message"].startswith("Нельзя скрыть «Очередь заявок»")
    assert await _stored(portal_hotel.tenant_id) == PILOT_SET


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"sections": ["memoes"]},
        {"sections": "memos"},
        {"sections": ["memos"], "tenant_id": str(uuid.uuid4())},
        {"sections": ["memos"] * 100},
    ],
)
async def test_malformed_body_writes_nothing(
    client: AsyncClient, portal_hotel: PortalHotel, body: dict[str, Any]
) -> None:
    """Пустое тело набор не снимает: «все разделы» — только явный `null`."""
    await _hotel(portal_hotel.tenant_id)
    await _superadmin(client, portal_hotel)

    assert (await client.post(ACTION, json=body, headers=SAME_ORIGIN)).status_code == 422
    assert await _stored(portal_hotel.tenant_id) == PILOT_SET


@pytest.mark.parametrize("chosen", [PILOT_SET, (), ("checkin",)])
async def test_saving_the_screen_untouched_changes_nothing_for_the_staff(
    client: AsyncClient,
    portal_hotel: PortalHotel,
    switches: pytest.MonkeyPatch,
    chosen: tuple[str, ...],
) -> None:
    """«Сохранить» без правок: открыто ровно то же, отказа нет — несъёмные галочки уходят
    вместе с набором."""
    _switch_on(
        switches, "ENABLE_SERVICE_REQUESTS", "ENABLE_GUEST_DOCUMENTS", "ENABLE_TURNOVER_BOARD"
    )
    await _hotel(portal_hotel.tenant_id, chosen, escalation_category_key="reception")
    await _superadmin(client, portal_hotel)
    before = open_sections(await _config(portal_hotel.tenant_id))

    saved = await _save(client, _checked((await client.get(PAGE)).text))

    assert saved.status_code == 200
    assert open_sections(await _config(portal_hotel.tenant_id)) == before


# ---------------------------------------------------------------------------
# Список разделов
# ---------------------------------------------------------------------------


def test_refusal_names_sections_as_the_menu_does() -> None:
    """Ядро не импортирует названия кабинета — совпадение держит этот тест."""
    titles = {entry.key: entry.title for entry in section_list.SECTIONS}

    assert {key: titles[key] for key in _REQUIRED_TITLES} == _REQUIRED_TITLES


def test_section_list_is_complete() -> None:
    """У ссылки на другой сайт нет пути, но есть настройка адреса; у страницы — путь."""
    for entry in section_list.SECTIONS:
        if entry.external:
            assert entry.path == ""
            assert isinstance(section_list.external_url(entry.key), str)
        elif entry.key is not CabinetSection.HOME:
            assert entry.path.startswith("/")
