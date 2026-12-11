"""Стрелка «← <раздел>» вложенных страниц кабинета (#1428): в приложении кабинета
(`display: standalone`) на компьютере и iPhone своей «назад» у браузера нет. Каркас рисует
её по шаблону страницы (`shell._NESTED_TEMPLATES`) ссылкой на раздел меню; у верхних
разделов и их вкладок стрелки нет — там меню и нижняя панель.
"""

from __future__ import annotations

import re
from pathlib import Path

from httpx import AsyncClient

from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.shared.db import platform_session_scope
from hospitality.staff_portal import section_list, shell
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel, submit_login

HOME = f"/staff/{HOTEL_SLUG}"
TEMPLATES = Path(shell.__file__).parent / "templates"


def _back(html: str) -> tuple[str, str] | None:
    """Адрес и подпись стрелки; нет стрелки — None. Стрелок больше одной — ошибка."""
    found = re.findall(r'<a class="page-back" href="([^"]+)">.*?<span>([^<]+)</span>', html, re.S)
    assert len(found) <= 1, found
    return found[0] if found else None


def test_every_nested_page_names_a_menu_section() -> None:
    """Вложенный шаблон без раздела меню остался бы без стрелки молча, а раздел-ссылка
    на другой сайт увёл бы из кабинета."""
    sections = {entry.key.value: entry for entry in section_list.SECTIONS}
    for template in shell._NESTED_TEMPLATES:
        assert (TEMPLATES / template).is_file(), template
        key = shell._ACTIVE_BY_TEMPLATE.get(template)
        assert key in sections, template
        assert not sections[key].external, template


async def test_nested_page_leads_back_to_its_section(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await submit_login(client, portal_hotel.login)

    new_request = (await client.get(f"{HOME}/requests/new")).text
    assert _back(new_request) == (f"{HOME}/requests", "Очередь заявок")
    # Стрелка — первая строка страницы, над заголовком.
    assert new_request.index('class="page-back"') < new_request.index("<h1>")

    for top in ("", "/requests", "/team"):
        assert _back((await client.get(HOME + top)).text) is None, top


async def test_memo_pages_lead_back_to_memos(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            portal_hotel.tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
                memos_enabled=True,
            ),
        )
    await submit_login(client, portal_hotel.login)

    for nested in ("/memos/new", "/memos/demands/new", "/memos/explanations/new"):
        page = await client.get(HOME + nested)
        assert page.status_code == 200, nested
        assert _back(page.text) == (f"{HOME}/memos", "Служебные записки"), nested

    # Вкладки раздела — верхний уровень: переходы между ними — сами вкладки.
    for tab in ("waiting", "mine", "templates"):
        assert _back((await client.get(f"{HOME}/memos/{tab}")).text) is None, tab
