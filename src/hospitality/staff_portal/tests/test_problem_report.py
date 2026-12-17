"""«Сообщить о проблеме» — экран (spec 0097 §2–§3, §6).

Без выключателя `ENABLE_STAFF_PROBLEM_REPORT` ссылки нет и форма — 404. С ним ссылка в подвале
несёт шаблон своей страницы; форма без JS пишет строку без автора и только известный кабинету
шаблон; пустое, длинное, чужой источник и залп — отказ без строки. Список видит только суперадмин.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta

import pytest
from httpx import AsyncClient

from hospitality.platform.models import StaffRole
from hospitality.platform.staff_problem_reports import TEXT_MAX_CHARS, list_reports
from hospitality.shared.config import get_settings
from hospitality.shared.db import utc_now
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import problem
from hospitality.staff_portal.rendering import SUPPORT_EMAIL
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel, submit_login
from hospitality.staff_portal.tests.test_superadmin_pages import _superadmin_session
from tests.conftest import FakeRateLimitRedis
from tests.test_staff_auth import create_staff_user, unique_login

HOME = f"/staff/{HOTEL_SLUG}"
FORM = f"{HOME}/problem"
REPORTS = f"{HOME}/problem/reports"
SAME_ORIGIN = {"origin": "https://test"}


def hotel_foot(template: str) -> str:
    return (
        f'<footer class="page-foot">Что-то не работает? <a href="{FORM}?from={template}">'
        "Сообщить о проблеме</a> или напишите в поддержку кабинета:\n"
        f'  <a href="mailto:{SUPPORT_EMAIL}">{SUPPORT_EMAIL}</a></footer>'
    )


@pytest.fixture
def problem_report_enabled(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Включённый выключатель на один тест: переменная окружения и сброс кэша настроек."""
    monkeypatch.setenv("ENABLE_STAFF_PROBLEM_REPORT", "true")
    get_settings.cache_clear()
    try:
        yield
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


async def _reports(portal_hotel: PortalHotel) -> list[tuple[str, str]]:
    with tenant_context(portal_hotel.tenant_id):
        rows = await list_reports(created_after=utc_now() - timedelta(hours=1), limit=100)
    return [(row.text, row.page) for row in rows]


async def test_switched_off_there_is_no_link_and_no_form(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await submit_login(client, portal_hotel.login)

    home = (await client.get(HOME)).text
    assert "Сообщить о проблеме" not in home and f"mailto:{SUPPORT_EMAIL}" in home
    assert (await client.get(FORM)).status_code == 404
    sent = await client.post(FORM, data={"text": "сбой", "page": "home"}, headers=SAME_ORIGIN)
    assert sent.status_code == 404
    assert await _reports(portal_hotel) == []


async def test_footer_link_names_the_page_it_was_on(
    client: AsyncClient, portal_hotel: PortalHotel, problem_report_enabled: None
) -> None:
    await submit_login(client, portal_hotel.login)

    assert hotel_foot("home") in (await client.get(HOME)).text
    assert hotel_foot("team") in (await client.get(f"{HOME}/team")).text
    form = await client.get(f"{FORM}?from=team")
    assert form.status_code == 200
    assert 'name="page" value="team"' in form.text
    # На самой форме ссылки на неё нет — только почта.
    assert "?from=" not in form.text and f"mailto:{SUPPORT_EMAIL}" in form.text


async def test_report_is_stored_without_the_author(
    client: AsyncClient, portal_hotel: PortalHotel, problem_report_enabled: None
) -> None:
    await submit_login(client, portal_hotel.login)

    sent = await client.post(
        FORM, data={"text": "  не открывается заявка  ", "page": "queue"}, headers=SAME_ORIGIN
    )
    assert sent.status_code == 303
    assert sent.headers["location"] == f"{FORM}?sent=1"
    # Чужое имя страницы, адрес с запросом и пустое поле — «экран неизвестен».
    for page in ("no-such-page", "/staff/demo-hotel/queue?q=305", ""):
        await client.post(FORM, data={"text": "ещё", "page": page}, headers=SAME_ORIGIN)

    assert sorted(await _reports(portal_hotel)) == sorted(
        [("не открывается заявка", "queue"), ("ещё", ""), ("ещё", ""), ("ещё", "")]
    )
    thanks = await client.get(f"{FORM}?sent=1")
    assert problem.SENT in thanks.text and 'name="text"' not in thanks.text


async def test_empty_long_foreign_and_anonymous_are_refused(
    client: AsyncClient,
    second_client: AsyncClient,
    portal_hotel: PortalHotel,
    problem_report_enabled: None,
) -> None:
    await submit_login(client, portal_hotel.login)

    empty = await client.post(FORM, data={"text": "   ", "page": "home"}, headers=SAME_ORIGIN)
    long_text = "я" * (TEXT_MAX_CHARS + 1)
    long = await client.post(FORM, data={"text": long_text, "page": "home"}, headers=SAME_ORIGIN)
    foreign = await client.post(
        FORM, data={"text": "текст", "page": "home"}, headers={"origin": "https://evil.example"}
    )
    anonymous = await second_client.post(FORM, data={"text": "текст"}, headers=SAME_ORIGIN)

    assert empty.status_code == 422 and problem.ERROR_EMPTY in empty.text
    assert long.status_code == 422
    assert f"Не длиннее {TEXT_MAX_CHARS} знаков — сейчас {TEXT_MAX_CHARS + 1}." in long.text
    assert long_text in long.text  # введённое не пропадает
    assert foreign.status_code == 403
    assert anonymous.status_code == 303
    assert await _reports(portal_hotel) == []


async def test_daily_limit_of_an_employee(
    client: AsyncClient, portal_hotel: PortalHotel, problem_report_enabled: None
) -> None:
    fake = FakeRateLimitRedis()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: fake)
        await submit_login(client, portal_hotel.login)
        for _ in range(problem.DAILY_LIMIT):
            response = await client.post(FORM, data={"text": "сбой"}, headers=SAME_ORIGIN)
            assert response.status_code == 303
        over = await client.post(FORM, data={"text": "сбой"}, headers=SAME_ORIGIN)

    assert over.status_code == 429
    assert f"На сегодня сообщений уже {problem.DAILY_LIMIT}." in over.text
    assert len(await _reports(portal_hotel)) == problem.DAILY_LIMIT


async def test_reports_are_seen_by_the_superadmin_only(
    client: AsyncClient,
    second_client: AsyncClient,
    portal_hotel: PortalHotel,
    problem_report_enabled: None,
) -> None:
    employee_login = unique_login()
    await create_staff_user(employee_login, tenant_id=portal_hotel.tenant_id, role=StaffRole.STAFF)
    await submit_login(client, employee_login)
    await client.post(
        FORM, data={"text": "на телефоне не грузится", "page": "memo_list"}, headers=SAME_ORIGIN
    )

    assert (await client.get(REPORTS)).status_code == 404
    await submit_login(second_client, portal_hotel.login)
    assert (await second_client.get(REPORTS)).status_code == 404
    sections = await second_client.get(f"{HOME}/sections")
    assert REPORTS not in sections.text  # менеджеру «Разделы отеля» закрыты

    await _superadmin_session(client, portal_hotel)
    page = await client.get(REPORTS)
    assert page.status_code == 200
    assert "на телефоне не грузится" in page.text and "memo_list" in page.text
    assert problem.REPORTS_TITLE in page.text and "90 дней" in page.text
    assert f'href="{REPORTS}"' in (await client.get(f"{HOME}/sections")).text
