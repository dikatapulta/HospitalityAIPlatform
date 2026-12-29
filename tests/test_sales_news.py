"""Новости города (spec 0100 §7, #1524): чтение лент, срок хранения, очередь на оценку, список и
действия менеджера, изоляция отелей, выключатель.

В корне `tests/`, а не в тестах модуля: лента здесь — Fake-адаптер (`integrations/`), а тесты
модуля его импортировать не вправе (контракт import-linter). Отель — фикстура модуля
(`modules/sales/tests/conftest.py`).
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select, update

from hospitality.integrations.news_feed import FakeNewsFeedAdapter
from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.models import SalesInquiry
from hospitality.modules.sales.news_ingest import NEWS_RETENTION_DAYS, delete_old_news
from hospitality.modules.sales.news_models import SalesNewsFeed, SalesNewsItem
from hospitality.modules.sales.tests.conftest import (  # noqa: F401  (фикстуры)
    Hotel,
    configure,
    hotel,
    make_hotel,
)
from hospitality.platform.config import TenantConfig
from hospitality.platform.sales_config import SalesConfig
from hospitality.shared.config import get_settings
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.ports.news_feed import NewsItem, news_feed_or_none, set_news_feed
from hospitality.shared.tenancy import tenant_context

FEED = "https://city.example.kz/rss"
OTHER_FEED = "https://biz.example.kz/rss"
ALL = sales_api.NewsShow.ALL
USEFUL = sales_api.NewsShow.USEFUL
ROOMS = sales_api.SalesDepartment.ROOMS
EVENTS = sales_api.SalesDepartment.EVENTS
GOOD = sales_api.NewsRating(
    useful=True, department=EVENTS, why="Форум на 600 человек.", action="Найти организатора."
)
BAD = sales_api.NewsRating(useful=False, department=EVENTS, why="Это погода.", action="Ничего.")


@pytest.fixture
def feeds() -> Iterator[FakeNewsFeedAdapter]:
    """Включённые новости и пустая Fake-лента в порту; после теста — прежнее."""
    previous = news_feed_or_none()
    adapter = FakeNewsFeedAdapter()
    set_news_feed(adapter)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ENABLE_SALES_NEWS", "true")
        get_settings.cache_clear()
        yield adapter
    get_settings.cache_clear()
    if previous is not None:
        set_news_feed(previous)


def item(name: str, *, hours_ago: float | None = 1, source: str = FEED, **fields: Any) -> NewsItem:
    published = utc_now() - timedelta(hours=hours_ago) if hours_ago is not None else None
    return NewsItem(
        source=source,
        title=fields.get("title", f"Новость {name}"),
        link=fields.get("link", f"https://city.example.kz/{name}"),
        published_at=published,
        summary=fields.get("summary", ""),
    )


async def news_config(hotel: Hotel, **sales: Any) -> TenantConfig:
    return await configure(hotel.tenant_id, **{"news_sources": [FEED], **sales})


async def titles(actor: sales_api.SalesActor, show: sales_api.NewsShow = ALL) -> list[str]:
    return [read.title for read in (await sales_api.list_news(actor, show)).items]


async def shift(model: Any, **values: Any) -> None:
    async with session_scope() as session:
        await session.execute(update(model).values(**values))


async def code(call: Any) -> str:
    with pytest.raises(AppError) as caught:
        await call
    return caught.value.code


async def rate_all(config: TenantConfig, *ratings: sales_api.NewsRating) -> list[str]:
    """Оценить очередь по порядку; вернуть заголовки в порядке выдачи."""
    given = []
    for rating in ratings:
        news = await sales_api.claim_news_to_rate(config)
        assert news is not None
        given.append(news.title)
        await sales_api.save_news_rating(news.id, rating)
    return given


async def test_feed_is_read_once_and_repeats_are_dropped(
    hotel: Hotel, feeds: FakeNewsFeedAdapter
) -> None:
    config = await news_config(hotel)
    feeds.publish(item("a", hours_ago=5))
    feeds.publish(item("b", hours_ago=1))
    with tenant_context(hotel.tenant_id):
        assert await sales_api.collect_news(config) == 2
        feeds.publish(item("c", hours_ago=None))
        # Срок ленты не вышел — её не спрашивают.
        assert await sales_api.collect_news(config) == 0
        await shift(SalesNewsFeed, checked_at=utc_now() - timedelta(hours=4))
        # Лента отдала все три, две уже известны по ссылке.
        assert await sales_api.collect_news(config) == 1
        assert await titles(hotel.viewer) == ["Новость c", "Новость b", "Новость a"]


async def test_same_link_in_two_feeds_is_one_news(hotel: Hotel, feeds: FakeNewsFeedAdapter) -> None:
    config = await news_config(hotel, news_sources=[FEED, OTHER_FEED])
    feeds.publish(item("a"))
    feeds.publish(item("a", source=OTHER_FEED))
    with tenant_context(hotel.tenant_id):
        assert await sales_api.collect_news(config) == 1


async def test_old_and_future_dates(hotel: Hotel, feeds: FakeNewsFeedAdapter) -> None:
    config = await news_config(hotel)
    feeds.publish(item("old", hours_ago=24 * (NEWS_RETENTION_DAYS + 1)))
    feeds.publish(item("future", hours_ago=-48))
    with tenant_context(hotel.tenant_id):
        assert await sales_api.collect_news(config) == 1
        (read,) = (await sales_api.list_news(hotel.rooms, ALL)).items
        assert (read.title, read.published_at) == ("Новость future", None)


async def test_retention_deletes_news_but_keeps_the_inquiry(
    hotel: Hotel, feeds: FakeNewsFeedAdapter
) -> None:
    config = await news_config(hotel)
    feeds.publish(item("a"))
    with tenant_context(hotel.tenant_id):
        await sales_api.collect_news(config)
        (read,) = (await sales_api.list_news(hotel.rooms, ALL)).items
        inquiry_id = await sales_api.create_inquiry_from_news(
            hotel.rooms, read.id, sales_api.NewsInquiry(department=ROOMS)
        )
        now = utc_now()
        await shift(SalesNewsItem, created_at=now - timedelta(days=NEWS_RETENTION_DAYS, hours=-1))
        assert await delete_old_news(now) == 0
        await shift(SalesNewsItem, created_at=now - timedelta(days=NEWS_RETENTION_DAYS, hours=1))
        retention = await sales_api.enforce_sales_retention(now)
        assert retention.news_deleted == 1
        assert await titles(hotel.rooms) == []
        assert (await sales_api.get_inquiry(hotel.rooms, inquiry_id)).summary == "Новость a"


async def test_failed_feed_is_named_and_does_not_stop_others(
    hotel: Hotel, feeds: FakeNewsFeedAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = await news_config(hotel, news_sources=[OTHER_FEED, FEED])
    feeds.publish(item("a"))
    original = feeds.fetch_items

    async def broken(source: str, *, cursor: str | None) -> Any:
        if source == OTHER_FEED:
            raise RuntimeError("не класс порта: адаптер ошибся")
        return await original(source, cursor=cursor)

    monkeypatch.setattr(feeds, "fetch_items", broken)
    with tenant_context(hotel.tenant_id):
        assert await sales_api.collect_news(config) == 1
        first = (await sales_api.list_news(hotel.rooms, ALL)).failures
        assert [failure.host for failure in first] == ["biz.example.kz"]
        # Повтор — через час, а не через срок ленты; время первого отказа прежнее.
        await shift(SalesNewsFeed, checked_at=utc_now() - timedelta(minutes=61))
        await sales_api.collect_news(config)
        assert (await sales_api.list_news(hotel.rooms, ALL)).failures == first

        monkeypatch.setattr(feeds, "fetch_items", original)
        await shift(SalesNewsFeed, checked_at=utc_now() - timedelta(minutes=61))
        await sales_api.collect_news(config)
        assert (await sales_api.list_news(hotel.rooms, ALL)).failures == []


async def test_unknown_cursor_reads_from_the_start_and_removed_feed_is_forgotten(
    hotel: Hotel, feeds: FakeNewsFeedAdapter
) -> None:
    config = await news_config(hotel)
    feeds.publish(item("a"))
    with tenant_context(hotel.tenant_id):
        await sales_api.collect_news(config)
        await shift(SalesNewsFeed, cursor="999", checked_at=utc_now() - timedelta(hours=5))
        feeds.publish(item("b"))
        assert await sales_api.collect_news(config) == 1

        config = await news_config(hotel, news_sources=[OTHER_FEED])
        await sales_api.collect_news(config)
        async with session_scope() as session:
            assert list(await session.scalars(select(SalesNewsFeed.source))) == [OTHER_FEED]
        assert len(await titles(hotel.rooms)) == 2


async def test_rating_queue_order_limit_and_deferred_notice(
    hotel: Hotel, feeds: FakeNewsFeedAdapter
) -> None:
    config = await news_config(hotel, news_daily_items=2)
    for name, hours in (("old", 9), ("fresh", 1), ("middle", 5)):
        feeds.publish(item(name, hours_ago=hours))
    with tenant_context(hotel.tenant_id):
        await sales_api.collect_news(config)
        assert await rate_all(config, GOOD, BAD) == ["Новость fresh", "Новость middle"]
        assert not (await sales_api.list_news(hotel.rooms, ALL)).rating_deferred

        # Предел дня: третья новость показана без оценки, вкладка это говорит.
        assert await sales_api.claim_news_to_rate(config) is None
        listed = await sales_api.list_news(hotel.rooms, ALL)
        assert listed.rating_deferred
        assert (listed.useful_count, listed.all_count, listed.unrated_count) == (1, 3, 1)

        fresh, middle, old = listed.items
        assert (fresh.useful, fresh.department, fresh.action) == (True, EVENTS, GOOD.action)
        # У новости «не для продаж» отдела и совета нет, даже если модель их прислала.
        assert (middle.useful, middle.why, middle.department, middle.action) == (
            False,
            BAD.why,
            None,
            None,
        )
        assert old.useful is None

        # Новый день отеля — предел снова свободен, и плашки больше нет.
        yesterday = utc_now() - timedelta(days=1)
        async with session_scope() as session:
            await session.execute(
                update(SalesNewsItem)
                .where(SalesNewsItem.rating_started_at.is_not(None))
                .values(rating_started_at=yesterday)
            )
        await shift(SalesNewsItem, rating_deferred_at=yesterday)
        assert not (await sales_api.list_news(hotel.rooms, ALL)).rating_deferred
        assert await rate_all(config, GOOD) == ["Новость old"]


async def test_rating_claims(hotel: Hotel, feeds: FakeNewsFeedAdapter) -> None:
    """Отданная модели новость второй раз не отдаётся; снятая отметка возвращает её; скрытая и
    давно увиденная в очередь не идут."""
    config = await news_config(hotel)
    feeds.publish(item("a"))
    with tenant_context(hotel.tenant_id):
        await sales_api.collect_news(config)
        news = await sales_api.claim_news_to_rate(config)
        assert news is not None
        assert await sales_api.claim_news_to_rate(config) is None
        await sales_api.release_news_claim(news.id)
        assert await sales_api.claim_news_to_rate(config) == news
        await sales_api.release_news_claim(news.id)

        await shift(SalesNewsItem, created_at=utc_now() - timedelta(days=2, minutes=1))
        assert await sales_api.claim_news_to_rate(config) is None
        await shift(SalesNewsItem, created_at=utc_now())
        await sales_api.hide_news(hotel.rooms, news.id)
        assert await sales_api.claim_news_to_rate(config) is None


async def test_manager_marks_and_hides(hotel: Hotel, feeds: FakeNewsFeedAdapter) -> None:
    config = await news_config(hotel)
    feeds.publish(item("a", hours_ago=2))
    feeds.publish(item("b", hours_ago=1))
    with tenant_context(hotel.tenant_id):
        await sales_api.collect_news(config)
        await rate_all(config, BAD, BAD)
        assert await titles(hotel.rooms, USEFUL) == []
        b, a = (await sales_api.list_news(hotel.rooms, ALL)).items
        # Слово менеджера важнее вердикта модели; повтор ничего не меняет.
        await sales_api.mark_news_useful(hotel.events, a.id)
        await sales_api.mark_news_useful(hotel.rooms, a.id)
        async with session_scope() as session:
            row = await session.get_one(SalesNewsItem, a.id)
            assert row.marked_useful_by_user_id == hotel.events.user_id
        assert await titles(hotel.rooms, USEFUL) == ["Новость a"]

        await sales_api.hide_news(hotel.rooms, b.id)
        await sales_api.hide_news(hotel.rooms, b.id)
        assert await titles(hotel.rooms_head) == ["Новость a"]
        assert await code(sales_api.get_news(hotel.rooms, b.id)) == "ERR-SALES-001"
        assert await code(sales_api.mark_news_useful(hotel.rooms, b.id)) == "ERR-SALES-001"
        # Лента показывает её снова — скрытая не возвращается.
        await shift(SalesNewsFeed, cursor=None, checked_at=utc_now() - timedelta(hours=5))
        assert await sales_api.collect_news(config) == 0
        assert await titles(hotel.rooms) == ["Новость a"]


async def test_inquiry_from_news_is_created_once(hotel: Hotel, feeds: FakeNewsFeedAdapter) -> None:
    config = await news_config(hotel)
    feeds.publish(item("a", title="  Форум логистов " + "я" * 480))
    with tenant_context(hotel.tenant_id):
        await sales_api.collect_news(config)
        (read,) = (await sales_api.list_news(hotel.rooms, ALL)).items
        to_rooms = sales_api.NewsInquiry(department=ROOMS)
        inquiry_id = await sales_api.create_inquiry_from_news(hotel.rooms, read.id, to_rooms)
        again = await sales_api.create_inquiry_from_news(hotel.rooms_head, read.id, to_rooms)
        assert again == inquiry_id
        async with session_scope() as session:
            assert await session.scalar(select(func.count()).select_from(SalesInquiry)) == 1

        inquiry = await sales_api.get_inquiry(hotel.rooms, inquiry_id)
        assert inquiry.source is sales_api.InquirySource.NEWS
        assert inquiry.manager_user_id == hotel.rooms.user_id
        assert inquiry.summary == read.title.strip()
        # Клиент ничего не писал: нормы первого ответа у запроса нет, задачи тоже.
        assert not inquiry.awaits_first_reply
        await sales_api.run_task_rules()
        assert await sales_api.list_subject_tasks(hotel.rooms, inquiry_id=inquiry_id) == []

        # Залы видят номер запроса, но не его карточку, и второй запрос не заводят.
        (seen,) = (await sales_api.list_news(hotel.events, ALL)).items
        assert (seen.inquiry_id, seen.inquiry_number) == (None, inquiry.number)
        to_events = sales_api.NewsInquiry(department=EVENTS)
        assert await code(sales_api.create_inquiry_from_news(hotel.events, read.id, to_events)) == (
            "ERR-SALES-002"
        )


async def test_rights_and_isolation(hotel: Hotel, feeds: FakeNewsFeedAdapter) -> None:
    config = await news_config(hotel)
    feeds.publish(item("a"))
    other = await make_hotel("hotel-sales-other", news_sources=[FEED])
    with tenant_context(hotel.tenant_id):
        await sales_api.collect_news(config)
        (read,) = (await sales_api.list_news(hotel.accountant, ALL)).items
        assert await code(sales_api.list_news(hotel.nobody, ALL)) == "ERR-SALES-001"
        for actor in (hotel.viewer, hotel.accountant):
            assert await code(sales_api.hide_news(actor, read.id)) == "ERR-SALES-006"
            assert await code(sales_api.mark_news_useful(actor, read.id)) == "ERR-SALES-006"
        to_events = sales_api.NewsInquiry(department=EVENTS)
        assert await code(sales_api.create_inquiry_from_news(hotel.rooms, read.id, to_events)) == (
            "ERR-SALES-001"
        )
    with tenant_context(other.tenant_id):
        assert await titles(other.rooms) == []
        assert await code(sales_api.hide_news(other.rooms, read.id)) == "ERR-SALES-001"
        assert await code(sales_api.get_news(other.rooms, read.id)) == "ERR-SALES-001"


async def test_hotels_of_the_pass_and_switch(hotel: Hotel, feeds: FakeNewsFeedAdapter) -> None:
    await news_config(hotel)
    quiet = await make_hotel("hotel-without-feeds")
    closed = await make_hotel("hotel-closed")
    await configure(closed.tenant_id, sales_enabled=False, news_sources=[FEED])
    assert [tenant_id for tenant_id, _ in await sales_api.list_news_hotels()] == [hotel.tenant_id]
    assert quiet.tenant_id != hotel.tenant_id
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ENABLE_SALES_NEWS", "false")
        get_settings.cache_clear()
        assert await sales_api.list_news_hotels() == []
        with tenant_context(hotel.tenant_id):
            for call in (
                sales_api.list_news(hotel.rooms, ALL),
                sales_api.hide_news(hotel.rooms, uuid.uuid4()),
                sales_api.get_news(hotel.rooms, uuid.uuid4()),
            ):
                assert await code(call) == "ERR-SALES-001"
    get_settings.cache_clear()


def test_config_sources() -> None:
    config = SalesConfig.model_validate({"news_sources": [" https://City.example.kz "]})
    assert config.news_sources == ("https://city.example.kz/",)
    for sources in (
        ["http://city.example.kz/rss"],
        [FEED, FEED],
        [f"https://city.example.kz/{n}" for n in range(21)],
    ):
        with pytest.raises(ValidationError):
            SalesConfig.model_validate({"news_sources": sources})
