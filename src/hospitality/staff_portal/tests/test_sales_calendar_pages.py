"""Лента календаря «Продаж» в кабинете (spec 0100 §9, #1526): «Подписаться на календарь» на
«Моих делах» отдаёт адрес один раз, лента открывается без входа, отозванная — 404; флаг контура
выключен — ни кнопки, ни ленты; раздел закрыт набором отеля — 404; частое чтение — 429
ERR-SALES-070; токена нет ни в логе, ни на странице."""

from __future__ import annotations

from collections.abc import Iterator
from urllib.parse import urlsplit

import pytest
from httpx import AsyncClient

from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.staff_portal import sales_calendar
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel, submit_login
from hospitality.staff_portal.tests.test_sales_pages import (
    ACCESS,
    API,
    SALES,
    SAME_ORIGIN,
    _hotel,
    _post,
)
from tests.conftest import FakeRateLimitRedis


@pytest.fixture
def calendar_enabled(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Флаг контура на один тест: переменная окружения и сброс кэша настроек."""
    monkeypatch.setenv("ENABLE_SALES_CALENDAR", "true")
    get_settings.cache_clear()
    try:
        yield
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


async def _seller(client: AsyncClient, portal_hotel: PortalHotel) -> None:
    """Менеджер отеля с отметкой руководителя отдела номеров — тот, кто подписывается."""
    await _hotel(portal_hotel.tenant_id)
    await submit_login(client, portal_hotel.login)
    access = ACCESS.format(portal_hotel.user_id)
    assert (await _post(client, access, {"access": "rooms_head"}))[0] == 200


async def _subscribe(client: AsyncClient) -> str:
    response = await client.post(f"{API}/calendar", json={}, headers=SAME_ORIGIN)
    assert response.status_code == 200, response.text
    return str(response.json()["url"])


async def _sections(portal_hotel: PortalHotel, sections: tuple[str, ...] | None) -> None:
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            portal_hotel.tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
                sales_enabled=True,
                cabinet_sections=sections,
            ),
        )


async def test_switched_off_there_is_no_button_and_no_feed(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _seller(client, portal_hotel)
    page = (await client.get(f"{SALES}/tasks")).text
    assert sales_calendar.SUBSCRIBE not in page and sales_calendar.TITLE not in page
    assert await _post(client, f"{API}/calendar", {}) == (404, "ERR-PLATFORM-003")
    assert await _post(client, f"{API}/calendar/revoke", {}) == (404, "ERR-PLATFORM-003")
    assert (await client.get(f"{SALES}/calendar/whatever.ics")).status_code == 404


async def test_subscribe_read_without_login_and_revoke(
    client: AsyncClient,
    second_client: AsyncClient,
    portal_hotel: PortalHotel,
    calendar_enabled: None,
) -> None:
    await _seller(client, portal_hotel)
    page = (await client.get(f"{SALES}/tasks")).text
    assert sales_calendar.HINT in page and sales_calendar.SUBSCRIBE in page

    url = await _subscribe(client)
    base = get_settings().public_base_url.rstrip("/")
    assert url.startswith(f"{base}{SALES}/calendar/") and url.endswith(".ics")
    path = urlsplit(url).path
    token = path.rsplit("/", 1)[1].removesuffix(".ics")

    anonymous = second_client  # программа календаря — без cookie кабинета
    feed = await anonymous.get(path)
    assert feed.status_code == 200
    assert feed.headers["content-type"] == "text/calendar; charset=utf-8"
    assert feed.headers["cache-control"] == "no-store"
    assert feed.text.startswith("BEGIN:VCALENDAR\r\n")

    page = (await client.get(f"{SALES}/tasks")).text
    assert sales_calendar.ISSUED.format(day="сегодня") in page
    assert sales_calendar.REVOKE in page and sales_calendar.RENEW in page
    assert token not in page

    await _sections(portal_hotel, ("requests",))  # набор разделов без «Продаж»
    assert (await anonymous.get(path)).status_code == 404
    await _sections(portal_hotel, None)
    assert (await anonymous.get(path)).status_code == 200
    other_hotel = path.replace(f"/staff/{HOTEL_SLUG}/", "/staff/other-hotel/")
    assert (await anonymous.get(other_hotel)).status_code == 404

    renewed = urlsplit(await _subscribe(client)).path
    assert (await anonymous.get(path)).status_code == 404
    assert (await anonymous.get(renewed)).status_code == 200
    assert await _post(client, f"{API}/calendar/revoke", {}) == (200, None)
    assert (await anonymous.get(renewed)).status_code == 404
    anonymous_subscribe = await anonymous.post(f"{API}/calendar", json={}, headers=SAME_ORIGIN)
    assert anonymous_subscribe.status_code == 401


async def test_frequent_reads_are_limited_and_the_token_is_not_logged(
    client: AsyncClient,
    second_client: AsyncClient,
    portal_hotel: PortalHotel,
    calendar_enabled: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _seller(client, portal_hotel)
    path = urlsplit(await _subscribe(client)).path
    token = path.rsplit("/", 1)[1].removesuffix(".ics")
    shared = FakeRateLimitRedis()
    with pytest.MonkeyPatch.context() as patch:  # один счётчик на все чтения
        patch.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: shared)
        for _ in range(sales_calendar.FEED_READS_PER_HOUR):
            assert (await second_client.get(path)).status_code == 200
        limited = await second_client.get(path)
    assert limited.status_code == 429
    assert limited.json()["error"]["code"] == "ERR-SALES-070"
    assert limited.headers["retry-after"] == "3600"
    assert not any(token in key for key in shared.counters)

    assert "/sales/calendar/***" in caplog.text
    assert token not in caplog.text
