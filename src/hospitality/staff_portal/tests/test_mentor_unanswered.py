"""«Наставник» → «Без ответа» (spec 0110 §3.3 п. 3, §4, §11; #1613): вопрос «Спросить» без
статьи сотрудник видит постоянным текстом, а менеджер — строкой вкладки без имени.

Помощники и фикстуры — из `test_mentor.py` (канон этого раздела).
"""

# ruff: noqa: F811

from __future__ import annotations

from hospitality.ai.mentor.ask import NO_RULE_TEXT
from hospitality.ai.mentor.tests.conftest import providers
from hospitality.platform.models import StaffRole
from hospitality.staff_portal import mentor_unanswered
from hospitality.staff_portal.tests.conftest import PortalHotel, submit_login
from hospitality.staff_portal.tests.test_mentor import (  # noqa: F401  (фикстура-реимпорт)
    PAGE,
    Portal,
    _events,
    _hotel,
    _login,
    _mentor_models,
    _post,
    portal,
)

TAB = f"{PAGE}/unanswered"


async def test_unanswered_tab_is_manager_only(portal: Portal, portal_hotel: PortalHotel) -> None:
    await _hotel(portal_hotel.tenant_id)
    for role in (StaffRole.STAFF, StaffRole.SENIOR):
        portal.client.cookies.clear()
        await _login(portal.client, portal_hotel, role)
        assert (await portal.client.get(TAB)).status_code == 403
        assert f'href="{TAB}"' not in (await portal.client.get(PAGE)).text

    portal.client.cookies.clear()
    await submit_login(portal.client, portal_hotel.login)
    page = (await portal.client.get(TAB)).text
    assert mentor_unanswered.UNANSWERED_EMPTY in page
    assert f'href="{TAB}"' in (await portal.client.get(PAGE)).text


async def test_question_without_article_reaches_the_tab_without_a_name(
    portal: Portal, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    portal.answer_with(providers(answer="Счёт подают за пять минут — так принято везде."))
    await _login(portal.client, portal_hotel, StaffRole.STAFF, name="Әсел Ахметова")
    events = _events(
        (await _post(portal.client, "/ask", {"message": "За сколько минут подать счёт?"})).text
    )
    assert events == [("done", {"answer": NO_RULE_TEXT, "sources": []})]
    chat = (await portal.client.get(PAGE)).text
    assert NO_RULE_TEXT in chat and "так принято везде" not in chat  # и после перезагрузки

    portal.client.cookies.clear()
    await submit_login(portal.client, portal_hotel.login)
    page = (await portal.client.get(TAB)).text
    assert "За сколько минут подать счёт?" in page
    assert "Ахметова" not in page
