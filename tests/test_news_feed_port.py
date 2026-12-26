"""Контрактные тесты порта лент новостей (R-7, ADR-007, spec 0100 §7, §12).

Канон — `tests/test_file_storage_port.py`: один набор на ВСЕ адаптеры порта. Порт только
читает ленты, поэтому у адаптера в `ADAPTERS` есть способ «опубликовать новость», убрать её
и выключить источник — у Fake это его методы, у `rss` — сервер лент на `httpx.MockTransport`
(`tests/news_feed_server.py`). `advance` переводит часы адаптера за `MIN_FETCH_INTERVAL`:
`rss` чаще раза в час источник не спрашивает. Новый адаптер — строкой в `ADAPTERS`.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone

import pytest

from hospitality.integrations.news_feed import (
    FakeNewsFeedAdapter,
    RssNewsFeedAdapter,
    build_news_feed,
)
from hospitality.shared.config import Settings
from hospitality.shared.ports.news_feed import (
    MAX_ITEMS,
    NewsBatch,
    NewsFeedPort,
    NewsFeedUnavailableError,
    NewsItem,
    UnknownCursorError,
    normalize_source,
)
from tests.news_feed_server import FeedServer

SOURCE = normalize_source("https://News.Example.kz/rss")
OTHER_SOURCE = normalize_source("https://city.example.kz/feed.xml")


@dataclass(frozen=True)
class Feeds:
    port: NewsFeedPort
    publish: Callable[[NewsItem], None]
    withdraw: Callable[[str, str], None]
    set_available: Callable[[bool], None]
    advance: Callable[[], None]


def _fake() -> Feeds:
    adapter = FakeNewsFeedAdapter()
    return Feeds(adapter, adapter.publish, adapter.withdraw, adapter.set_available, lambda: None)


def _rss() -> Feeds:
    server = FeedServer()
    adapter = RssNewsFeedAdapter(
        transport=server.transport, resolver=server.resolve, clock=server.clock.now
    )
    return Feeds(adapter, server.publish, server.withdraw, server.set_available, server.advance)


ADAPTERS = {"fake": _fake, "rss": _rss}


@pytest.fixture(params=sorted(ADAPTERS))
def feeds(request: pytest.FixtureRequest) -> Feeds:
    return ADAPTERS[request.param]()


def news(number: int, *, source: str = SOURCE, **fields: object) -> NewsItem:
    values: dict[str, object] = {
        "source": source,
        "title": f"Форум {number} в городе",
        "link": f"https://news.example.kz/n/{number}",
        "published_at": datetime(2026, 12, 23, 9, number, tzinfo=UTC),
        "summary": "Съезд участников, нужны номера",
    }
    values.update(fields)
    return NewsItem(**values)  # type: ignore[arg-type]


def links(batch: NewsBatch) -> list[str]:
    return [item.link for item in batch.items]


async def test_first_read_gives_the_feed_and_repeat_gives_the_same_batch(feeds: Feeds) -> None:
    feeds.publish(news(1))
    feeds.publish(news(2))

    first = await feeds.port.fetch_items(SOURCE, cursor=None)
    again = await feeds.port.fetch_items(SOURCE, cursor=None)

    assert links(first) == ["https://news.example.kz/n/2", "https://news.example.kz/n/1"]
    assert first.items[0] == news(2)
    assert again == first


async def test_unchanged_feed_gives_an_empty_batch(feeds: Feeds) -> None:
    feeds.publish(news(1))
    first = await feeds.port.fetch_items(SOURCE, cursor=None)
    same = await feeds.port.fetch_items(SOURCE, cursor=first.cursor)
    feeds.advance()
    later = await feeds.port.fetch_items(SOURCE, cursor=same.cursor)

    assert same.items == ()
    assert later.items == ()


async def test_new_news_arrive_after_the_saved_cursor_within_the_interval(feeds: Feeds) -> None:
    feeds.publish(news(1))
    first = await feeds.port.fetch_items(SOURCE, cursor=None)
    feeds.publish(news(2))
    feeds.advance()

    later = await feeds.port.fetch_items(SOURCE, cursor=first.cursor)
    repeat = await feeds.port.fetch_items(SOURCE, cursor=first.cursor)

    assert "https://news.example.kz/n/2" in links(later)
    assert repeat == later


async def test_withdrawn_news_leave_the_batch(feeds: Feeds) -> None:
    feeds.publish(news(1))
    feeds.publish(news(2))
    first = await feeds.port.fetch_items(SOURCE, cursor=None)
    feeds.withdraw(SOURCE, "https://news.example.kz/n/1")
    feeds.advance()

    later = await feeds.port.fetch_items(SOURCE, cursor=first.cursor)
    assert links(later) == ["https://news.example.kz/n/2"]


async def test_cursors_of_hotels_are_independent(feeds: Feeds) -> None:
    feeds.publish(news(1))
    hotel = await feeds.port.fetch_items(SOURCE, cursor=None)
    await feeds.port.fetch_items(SOURCE, cursor=hotel.cursor)

    other_hotel = await feeds.port.fetch_items(SOURCE, cursor=None)
    assert links(other_hotel) == ["https://news.example.kz/n/1"]


async def test_feeds_do_not_mix(feeds: Feeds) -> None:
    feeds.publish(news(1))
    feeds.publish(news(7, source=OTHER_SOURCE, link="https://city.example.kz/7"))

    batch = await feeds.port.fetch_items(OTHER_SOURCE, cursor=None)
    assert links(batch) == ["https://city.example.kz/7"]
    assert {item.source for item in batch.items} == {OTHER_SOURCE}


async def test_batch_is_capped(feeds: Feeds) -> None:
    for number in range(MAX_ITEMS + 5):
        feeds.publish(news(number % 60, link=f"https://news.example.kz/many/{number}"))

    batch = await feeds.port.fetch_items(SOURCE, cursor=None)
    assert len(batch.items) == MAX_ITEMS
    assert batch.items[0].link == f"https://news.example.kz/many/{MAX_ITEMS + 4}"


async def test_unknown_cursor_is_refused(feeds: Feeds) -> None:
    with pytest.raises(UnknownCursorError):
        await feeds.port.fetch_items(SOURCE, cursor="999")


async def test_source_outside_https_is_refused(feeds: Feeds) -> None:
    for source in ("http://news.example.kz/rss", "ftp://news.example.kz/", "news.example.kz"):
        with pytest.raises(ValueError, match="https"):
            await feeds.port.fetch_items(source, cursor=None)


async def test_unavailable_feed_raises(feeds: Feeds) -> None:
    assert await feeds.port.check() is True
    feeds.set_available(False)

    with pytest.raises(NewsFeedUnavailableError):
        await feeds.port.fetch_items(SOURCE, cursor=None)


def test_item_rejects_naive_time_bad_link_and_raw_source() -> None:
    with pytest.raises(ValueError, match="UTC"):
        news(1, published_at=datetime(2026, 12, 23, 9, 0))  # noqa: DTZ001 — наивное нарочно
    with pytest.raises(ValueError, match="UTC"):
        news(1, published_at=datetime(2026, 12, 23, 9, 0, tzinfo=timezone(timedelta(hours=5))))
    with pytest.raises(ValueError, match="link"):
        news(1, link="javascript:alert(1)")
    with pytest.raises(ValueError, match="normalized"):
        news(1, source="https://News.Example.kz/rss")
    with pytest.raises(ValueError, match="title"):
        news(1, title="  ")
    assert news(1, published_at=None).published_at is None


@pytest.mark.parametrize(
    ("raw", "normalized"),
    [
        ("  https://News.Example.kz  ", "https://news.example.kz/"),
        ("https://news.example.kz:8443/rss?x=1", "https://news.example.kz:8443/rss?x=1"),
        ("https://[2a00:1450::1]/rss", "https://[2a00:1450::1]/rss"),
    ],
)
def test_normalize_source(raw: str, normalized: str) -> None:
    assert normalize_source(raw) == normalized


@pytest.mark.parametrize(
    "raw",
    ["https://user:pw@news.example.kz/", "https://news.example.kz/rss#top", "https:///rss", ""],
)
def test_normalize_source_refuses(raw: str) -> None:
    with pytest.raises(ValueError, match="news source"):
        normalize_source(raw)


async def test_fake_of_the_application_shows_invented_news() -> None:
    """Staging и dev: лента, которую никто не пополнял, не пустая, а повтор — пустая пачка."""
    feeds = build_news_feed(Settings(news_feed_backend="fake"))
    first = await feeds.fetch_items(SOURCE, cursor=None)
    assert len(first.items) == 6 and {item.source for item in first.items} == {SOURCE}
    assert all(item.link.startswith("https://example.com/") for item in first.items)
    dates = [item.published_at for item in first.items if item.published_at is not None]
    assert dates == sorted(dates, reverse=True)
    assert (await feeds.fetch_items(SOURCE, cursor=first.cursor)).items == ()


def test_build_news_feed_follows_the_setting() -> None:
    assert isinstance(build_news_feed(Settings(news_feed_backend="fake")), FakeNewsFeedAdapter)
    assert isinstance(build_news_feed(Settings(news_feed_backend="rss")), RssNewsFeedAdapter)
