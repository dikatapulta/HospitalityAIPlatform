"""Вкладка «Новости города» в кабинете (spec 0100 §7, #1524): кому видна, что на ней написано,
кнопки менеджера, чужой текст экранирован, выключатель.

В корне `tests/`, а не в тестах кабинета: лента здесь — Fake-адаптер (`integrations/`), а тесты
кабинета его импортировать не вправе (контракт import-linter). Отель и клиент — фикстуры
`staff_portal/tests/conftest.py`.
"""

# ruff: noqa: F811

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient, Response

from hospitality.integrations.news_feed import FakeNewsFeedAdapter
from hospitality.modules.sales import api as sales_api
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import StaffRole
from hospitality.platform.sales_config import SalesConfig
from hospitality.platform.staff_sales_access import set_member_sales_access
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.shared.ports.news_feed import (
    NewsFeedPort,
    NewsItem,
    news_feed_or_none,
    set_news_feed,
)
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import sales_news
from hospitality.staff_portal.tests.conftest import (  # noqa: F401  (фикстуры)
    HOTEL_SLUG,
    PortalHotel,
    _fake_rate_limit,
    client,
    portal_hotel,
    submit_login,
)
from tests.test_staff_auth import create_staff_user, unique_login

SALES = f"/staff/{HOTEL_SLUG}/sales"
API = f"/staff/{HOTEL_SLUG}/api/sales/news"
SAME_ORIGIN = {"origin": "https://test"}
FEED = "https://city.example.kz/rss"
EVIL = '<img src=x onerror="alert(1)">'
USEFUL = sales_api.NewsRating(
    useful=True,
    department=sales_api.SalesDepartment.EVENTS,
    why=f"Юбилей банка {EVIL}",
    action="Предложить зал.",
)
USELESS = sales_api.NewsRating(useful=False, why="Это погода.")


@pytest.fixture(autouse=True)
def news_env() -> Iterator[pytest.MonkeyPatch]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ENABLE_SALES_NEWS", "true")
        patch.setenv("LLM_MODEL_SALES", "claude-sonnet-5")
        patch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-never-sent")
        get_settings.cache_clear()
        yield patch
    get_settings.cache_clear()


@pytest.fixture
def feeds() -> Iterator[FakeNewsFeedAdapter]:
    previous: NewsFeedPort | None = news_feed_or_none()
    adapter = FakeNewsFeedAdapter()
    set_news_feed(adapter)
    yield adapter
    if previous is not None:
        set_news_feed(previous)


async def _configure(hotel: PortalHotel, **sales: Any) -> TenantConfig:
    config = TenantConfig(
        profile=HotelProfile(city="Almaty", country_code="KZ"),
        timezone="Asia/Almaty",
        default_language="ru",
        sales_enabled=True,
        sales=SalesConfig.model_validate({"news_sources": [FEED], **sales}),
    )
    async with platform_session_scope() as session:
        await store_tenant_config(session, hotel.tenant_id, config)
    return config


async def _enter(client: AsyncClient, hotel: PortalHotel, *marks: str) -> None:
    login = unique_login()
    user_id = await create_staff_user(
        login, tenant_id=hotel.tenant_id, role=StaffRole.STAFF, display_name="Марина Продажникова"
    )
    await set_member_sales_access(
        user_id,
        hotel.tenant_id,
        sales_api.SalesAccess.from_marks(marks),
        actor_user_id=hotel.user_id,
    )
    client.cookies.clear()
    assert (await submit_login(client, login)).status_code == 303


async def _fill(
    hotel: PortalHotel, feeds: FakeNewsFeedAdapter, *ratings: sales_api.NewsRating
) -> None:
    """Три новости: «Юбилей банка» свежее «Погоды», та свежее «Без оценки»."""
    config = await _configure(hotel)
    for hours, title in ((1, f"Юбилей банка {EVIL}"), (2, "Погода"), (3, "Прочее")):
        feeds.publish(
            NewsItem(
                source=FEED,
                title=title,
                link=f"https://city.example.kz/{hours}?a=1&b=%22x",
                published_at=utc_now() - timedelta(hours=hours),
                summary="Подробности новости",
            )
        )
    with tenant_context(hotel.tenant_id):
        await sales_api.collect_news(config)
        for rating in ratings:
            news = await sales_api.claim_news_to_rate(config)
            assert news is not None
            await sales_api.save_news_rating(news.id, rating)


async def _post(client: AsyncClient, path: str, payload: object = None) -> Response:
    return await client.post(f"{API}/{path}", json=payload or {}, headers=SAME_ORIGIN)


def _ids(page: str) -> list[str]:
    return list(dict.fromkeys(re.findall(r'data-path="/news/([0-9a-f-]{36})/hide"', page)))


async def test_tab_shows_ratings_and_escapes_foreign_text(
    client: AsyncClient, portal_hotel: PortalHotel, feeds: FakeNewsFeedAdapter
) -> None:
    await _fill(portal_hotel, feeds, USEFUL, USELESS)
    await _enter(client, portal_hotel, "rooms:head", "events:member")

    useful = (await client.get(f"{SALES}/news")).text
    assert "Юбилей банка" in useful and "Погода" not in useful
    assert EVIL not in useful and "&lt;img src=x" in useful
    assert sales_news.USEFUL in useful and "Предложить зал." in useful
    assert "city.example.kz ·" in useful and "· Залы" in useful
    assert 'href="https://city.example.kz/1?a=1&amp;b=%22x" target="_blank" rel="noopener' in useful
    assert sales_news.INTRO in useful and sales_news.TRAINING in useful
    # Отдел запроса — тот, который назвала модель.
    assert '<option value="events" selected>' in useful

    everything = (await client.get(f"{SALES}/news?show=all")).text
    assert all(title in everything for title in ("Юбилей банка", "Погода", "Прочее"))
    assert sales_news.NOT_USEFUL in everything and sales_news.UNRATED in everything
    assert "Почему:</strong> Это погода." in everything
    assert (await client.get(f"{SALES}/news?show=что-то")).text.count("Погода") == 0


async def test_buttons_of_the_manager(
    client: AsyncClient, portal_hotel: PortalHotel, feeds: FakeNewsFeedAdapter
) -> None:
    await _fill(portal_hotel, feeds, USELESS, USELESS)
    await _enter(client, portal_hotel, "rooms:member")
    page = (await client.get(f"{SALES}/news?show=all")).text
    assert "Создать запрос" in page and "Поручить менеджеру" not in page
    first, second, third = _ids(page)

    assert (await _post(client, f"{first}/useful")).json() == {"ok": True}
    assert (await _post(client, f"{third}/hide")).json() == {"ok": True}
    page = (await client.get(f"{SALES}/news")).text
    assert _ids(page) == [first] and sales_news.MARKED in page
    assert third not in (await client.get(f"{SALES}/news?show=all")).text

    created = await _post(client, f"{second}/inquiry", {"department": "rooms"})
    href = created.json()["href"]
    card = (await client.get(href)).text
    assert "Погода" in card and "Новости" in card
    page = (await client.get(f"{SALES}/news?show=all")).text
    assert f'<a href="{href}">Запрос П-1</a>' in page
    # Никто не ждёт ответа: клиент отелю не писал.
    assert "ждёт" not in (await client.get(f"{SALES}?show=waiting")).text


async def test_client_and_task_forms_are_filled_from_the_news(
    client: AsyncClient, portal_hotel: PortalHotel, feeds: FakeNewsFeedAdapter
) -> None:
    await _fill(portal_hotel, feeds, USEFUL)
    await _enter(client, portal_hotel, "rooms:head")
    page = (await client.get(f"{SALES}/news")).text
    (news_id,) = _ids(page)
    assert f"{SALES}/clients?news={news_id}" in page and f"{SALES}/tasks?news={news_id}" in page

    clients = (await client.get(f"{SALES}/clients?news={news_id}")).text
    assert 'data-panel="add-client">' in clients
    assert "Новость: Юбилей банка &lt;img" in clients and "https://city.example.kz/1" in clients
    tasks = (await client.get(f"{SALES}/tasks?news={news_id}")).text
    assert "Новость: Юбилей банка &lt;img" in tasks
    assert re.search(r'data-panel="add-task" data-sales-form data-path="/tasks">', tasks)

    # Без новости и с чужим номером — обычные закрытые формы.
    for tail in ("", "?news=", "?news=x", f"?news={uuid.uuid4()}"):
        clients = (await client.get(f"{SALES}/clients{tail}")).text
        tasks = (await client.get(f"{SALES}/tasks{tail}")).text
        assert 'data-panel="add-client" hidden>' in clients and "Новость:" not in clients
        assert 'data-path="/tasks" hidden>' in tasks and "Новость:" not in tasks


async def test_viewer_reads_without_buttons(
    client: AsyncClient, portal_hotel: PortalHotel, feeds: FakeNewsFeedAdapter
) -> None:
    await _fill(portal_hotel, feeds, USEFUL)
    await _enter(client, portal_hotel, "viewer")
    page = (await client.get(f"{SALES}/news")).text
    assert "Юбилей банка" in page and "Создать запрос" not in page and "Скрыть" not in page
    refused = await _post(client, f"{uuid.uuid4()}/hide")
    assert (refused.status_code, refused.json()["error"]["code"]) == (403, "ERR-SALES-006")


async def test_notices(
    client: AsyncClient,
    portal_hotel: PortalHotel,
    feeds: FakeNewsFeedAdapter,
    news_env: pytest.MonkeyPatch,
) -> None:
    await _fill(portal_hotel, feeds)
    config = await _configure(portal_hotel, news_daily_items=0)
    await _enter(client, portal_hotel, "rooms:member")

    async def text(show: sales_api.NewsShow) -> str:
        return (await client.get(f"{SALES}/news?show={show.value}")).text

    assert sales_news.DEFERRED[sales_api.NewsShow.ALL] not in await text(sales_api.NewsShow.ALL)
    with tenant_context(portal_hotel.tenant_id):
        assert await sales_api.claim_news_to_rate(config) is None
    assert sales_news.DEFERRED[sales_api.NewsShow.ALL] in await text(sales_api.NewsShow.ALL)
    assert sales_news.DEFERRED[sales_api.NewsShow.USEFUL] in await text(sales_api.NewsShow.USEFUL)

    news_env.setenv("LLM_MODEL_SALES", "")
    news_env.setenv("NEWS_FEED_BACKEND", "rss")
    get_settings.cache_clear()
    page = await text(sales_api.NewsShow.ALL)
    assert sales_news.RATING_OFF[sales_api.NewsShow.ALL] in page and sales_news.TRAINING not in page

    await _configure(portal_hotel, news_sources=[])
    assert sales_news.NO_FEEDS in await text(sales_api.NewsShow.USEFUL)


async def test_unreadable_feed_is_named(
    client: AsyncClient, portal_hotel: PortalHotel, feeds: FakeNewsFeedAdapter
) -> None:
    config = await _configure(portal_hotel)
    feeds.set_available(False)
    with tenant_context(portal_hotel.tenant_id):
        await sales_api.collect_news(config)
    await _enter(client, portal_hotel, "rooms:member")
    page = (await client.get(f"{SALES}/news")).text
    assert "Лента city.example.kz не читается с" in page


async def test_switch_off_hides_the_tab_and_closes_the_actions(
    client: AsyncClient, portal_hotel: PortalHotel, news_env: pytest.MonkeyPatch
) -> None:
    await _configure(portal_hotel)
    await _enter(client, portal_hotel, "rooms:head")
    assert "Новости города" in (await client.get(SALES)).text
    news_env.setenv("ENABLE_SALES_NEWS", "false")
    get_settings.cache_clear()
    assert "Новости города" not in (await client.get(SALES)).text
    assert (await client.get(f"{SALES}/news")).status_code == 404
    news_id = uuid.uuid4()
    for path, body in (
        (f"{news_id}/hide", {}),
        (f"{news_id}/useful", {}),
        (f"{news_id}/inquiry", {"department": "rooms"}),
    ):
        refused = await _post(client, path, body)
        assert (refused.status_code, refused.json()["error"]["code"]) == (404, "ERR-SALES-001")


async def test_action_without_origin_is_refused(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await _configure(portal_hotel)
    await _enter(client, portal_hotel, "rooms:member")
    refused = await client.post(f"{API}/{uuid.uuid4()}/hide", json={})
    assert (refused.status_code, refused.json()["error"]["code"]) == (403, "ERR-AUTH-009")
