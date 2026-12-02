"""Образец раздела «Продажи» в кабинете (#1259): выключатель, роли, тексты, путь в «Идеи».

`ENABLE_SALES_SAMPLE=false` — страницы нет (404) и пункта меню нет; включён — 200 и пункт
у любого вошедшего. «Предложить идею» сотруднику открыт — под каждым блоком ссылка в
«Новую идею», и поле там открывается с началом сообщения о блоке; закрыт — ссылок нет,
плашка без просьбы. Начало сообщения берётся только из списка блоков. Набор разделов
отеля без образца закрывает и пункт, и адрес.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator

import pytest
from httpx import AsyncClient

from hospitality.platform.cabinet_sections import CabinetSection
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import StaffRole
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.staff_portal import sales_sample
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel, submit_login
from tests.test_staff_auth import create_staff_user, unique_login

HOME = f"/staff/{HOTEL_SLUG}"
SALES = f"{HOME}/sales"
IDEAS = f"{HOME}/ideas"


@pytest.fixture
def sales_sample_enabled(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Включённый выключатель на один тест — канон `test_demo_lost_found`."""
    monkeypatch.setenv("ENABLE_SALES_SAMPLE", "true")
    get_settings.cache_clear()
    try:
        yield
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


async def _hotel(
    tenant_id: uuid.UUID, *, ideas: bool, sections: tuple[str, ...] | None = None
) -> None:
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
                ideas_enabled=ideas,
                cabinet_sections=sections,
            ),
        )


async def _login_staff(client: AsyncClient, hotel: PortalHotel) -> None:
    login = unique_login()
    await create_staff_user(login, tenant_id=hotel.tenant_id, role=StaffRole.STAFF)
    await submit_login(client, login)


def _message_field(page: str) -> str:
    match = re.search(r'<textarea id="mentor-text"[^>]*>(.*?)</textarea>', page, re.S)
    assert match is not None, "no message field"
    return match.group(1)


async def test_switch_off_means_no_page(client: AsyncClient, portal_hotel: PortalHotel) -> None:
    anonymous = await client.get(SALES)
    await submit_login(client, portal_hotel.login)
    signed_in = await client.get(SALES)
    home = await client.get(HOME)

    assert anonymous.status_code == 404
    assert signed_in.status_code == 404
    assert sales_sample.NAV_TITLE not in home.text


async def test_any_staff_sees_page_without_idea_buttons_when_ideas_closed(
    client: AsyncClient, portal_hotel: PortalHotel, sales_sample_enabled: None
) -> None:
    """Рядовой сотрудник без служб: страница и пункт меню есть. «Идеи» у отеля
    выключены — ссылок под блоками нет, плашка — без просьбы о пожеланиях."""
    await _hotel(portal_hotel.tenant_id, ideas=False)
    await _login_staff(client, portal_hotel)

    response = await client.get(SALES)
    home = await client.get(HOME)

    assert response.status_code == 200
    assert f'href="{SALES}"' in home.text
    assert sales_sample.NAV_TITLE in home.text
    page = response.text
    assert re.search(rf'href="{SALES}"[^>]*aria-current="page"', page)
    assert sales_sample.NOTICE in page
    assert sales_sample.NOTICE_ASK not in page
    assert sales_sample.IDEA_BUTTON not in page
    for title in sales_sample.BLOCKS.values():
        assert f">{title}</h2>" in page
    assert sales_sample.DRAFT_CAPTION in page
    assert "/staff/static/sales_sample.css?v=" in page
    # Тексты показаны основателю с условием: слов «демо» и «разработка» на странице нет.
    main = page.split("<main", 1)[1]
    assert "демо" not in main.lower()
    assert "разработ" not in main.lower()


async def test_idea_button_opens_new_idea_with_the_block_named(
    client: AsyncClient, portal_hotel: PortalHotel, sales_sample_enabled: None
) -> None:
    await _hotel(portal_hotel.tenant_id, ideas=True)
    await _login_staff(client, portal_hotel)

    page = (await client.get(SALES)).text

    assert f"{sales_sample.NOTICE} {sales_sample.NOTICE_ASK}" in page
    hrefs = re.findall(rf'href="({IDEAS}\?about=sales-[a-z]+)"', page)
    assert hrefs == [f"{IDEAS}?about=sales-{key}" for key in sales_sample.BLOCKS]
    ideas_page = await client.get(f"{IDEAS}?about=sales-requests")
    assert ideas_page.status_code == 200
    assert _message_field(ideas_page.text) == "Продажи (образец), блок «Заявки»: "


async def test_unknown_about_leaves_the_message_field_empty(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Своё `?about=` в адресе не кладёт в поле сотрудника ничего: текст — только из
    списка блоков. Флаг образца здесь не нужен — «Идеи» живут без него."""
    await _hotel(portal_hotel.tenant_id, ideas=True)
    await _login_staff(client, portal_hotel)

    plain = await client.get(IDEAS)
    foreign = await client.get(f"{IDEAS}?about=sales-<b>hi</b>")

    assert _message_field(plain.text) == ""
    assert _message_field(foreign.text) == ""


async def test_hotel_set_without_the_sample_closes_menu_item_and_address(
    client: AsyncClient, portal_hotel: PortalHotel, sales_sample_enabled: None
) -> None:
    await _hotel(portal_hotel.tenant_id, ideas=True, sections=(CabinetSection.MEMOS.value,))
    await _login_staff(client, portal_hotel)

    response = await client.get(SALES)
    home = await client.get(HOME)

    assert response.status_code == 404
    assert sales_sample.NAV_TITLE not in home.text


@pytest.mark.parametrize(
    ("about", "expected"),
    [
        ("sales-overview", "Продажи (образец), блок «Обзор отдела»: "),
        ("sales-occasions", "Продажи (образец), блок «Поводы для продаж»: "),
        ("overview", None),
        ("sales-", None),
        ("sales-nope", None),
        (None, None),
    ],
)
def test_idea_prefill_only_from_the_block_list(about: str | None, expected: str | None) -> None:
    assert sales_sample.idea_prefill(about) == expected
