"""Адаптер `rss` (spec 0100 §7, #1524): предел «раз в час», условные запросы и защита от
чужого сервера — внутренние адреса, перенаправления, размер и сжатие. Общий контракт —
`tests/test_news_feed_port.py`."""

from __future__ import annotations

import gzip
import ipaddress
import tracemalloc
import zlib
from datetime import timedelta

import httpx
import pytest
from structlog.testing import capture_logs

from hospitality.integrations.news_feed.fetch import MAX_BODY_BYTES, USER_AGENT, is_public_address
from hospitality.integrations.news_feed.rss import RssNewsFeedAdapter
from hospitality.shared.ports.news_feed import (
    ForbiddenNewsSourceError,
    NewsFeedUnavailableError,
    UnknownCursorError,
)
from tests.news_feed_server import PUBLIC_ADDRESS, FeedServer, render_rss, streamed
from tests.test_news_feed_port import OTHER_SOURCE, SOURCE, news


@pytest.fixture
def server() -> FeedServer:
    server = FeedServer()
    server.publish(news(1))
    return server


def adapter(server: FeedServer) -> RssNewsFeedAdapter:
    return RssNewsFeedAdapter(
        transport=server.transport, resolver=server.resolve, clock=server.clock.now
    )


async def test_request_goes_to_the_checked_address_with_host_and_sni(server: FeedServer) -> None:
    await adapter(server).fetch_items(SOURCE, cursor=None)

    (request,) = server.requests
    assert request.url.host == PUBLIC_ADDRESS
    assert request.headers["host"] == "news.example.kz"
    assert request.extensions["sni_hostname"] == "news.example.kz"
    assert request.headers["user-agent"] == USER_AGENT
    assert request.headers["accept-encoding"] == "gzip"


async def test_source_is_asked_at_most_once_an_hour(server: FeedServer) -> None:
    feeds = adapter(server)
    first = await feeds.fetch_items(SOURCE, cursor=None)
    await feeds.fetch_items(SOURCE, cursor=first.cursor)
    await feeds.fetch_items(SOURCE, cursor=None)  # другой отель, та же лента
    server.clock.current += timedelta(minutes=59)
    await feeds.fetch_items(SOURCE, cursor=first.cursor)
    assert len(server.requests) == 1

    server.clock.current += timedelta(minutes=1)
    await feeds.fetch_items(SOURCE, cursor=first.cursor)
    assert len(server.requests) == 2


async def test_second_request_is_conditional_and_304_gives_an_empty_batch(
    server: FeedServer,
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.headers.get("if-modified-since") == "Wed, 23 Dec 2026 08:00:00 GMT":
            return streamed(304)
        return streamed(
            200, render_rss([news(1)]), {"last-modified": "Wed, 23 Dec 2026 08:00:00 GMT"}
        )

    server.answers[SOURCE] = answer
    feeds = adapter(server)
    first = await feeds.fetch_items(SOURCE, cursor=None)
    server.advance()
    later = await feeds.fetch_items(SOURCE, cursor=first.cursor)

    assert len(first.items) == 1
    assert later.items == ()
    assert "if-modified-since" not in server.requests[0].headers
    assert len(server.requests) == 2


async def test_recent_cursor_after_restart_asks_nothing(server: FeedServer) -> None:
    first = await adapter(server).fetch_items(SOURCE, cursor=None)
    server.clock.current += timedelta(minutes=30)

    restarted = await adapter(server).fetch_items(SOURCE, cursor=first.cursor)
    assert restarted.items == ()
    assert restarted.cursor == first.cursor
    assert len(server.requests) == 1


async def test_only_build_date_changed_gives_no_batch(server: FeedServer) -> None:
    stamps = iter(["Wed, 23 Dec 2026 08:00:00 +0000", "Wed, 23 Dec 2026 09:00:00 +0000"])
    server.answers[SOURCE] = lambda _: streamed(200, render_rss([news(1)], build_date=next(stamps)))
    feeds = adapter(server)
    first = await feeds.fetch_items(SOURCE, cursor=None)
    server.advance()

    assert (await feeds.fetch_items(SOURCE, cursor=first.cursor)).items == ()
    assert len(server.requests) == 2


async def test_failed_source_is_not_asked_again_within_the_hour(server: FeedServer) -> None:
    server.answers[SOURCE] = lambda _: streamed(503)
    feeds = adapter(server)
    with pytest.raises(NewsFeedUnavailableError, match="status 503"):
        await feeds.fetch_items(SOURCE, cursor=None)
    with pytest.raises(NewsFeedUnavailableError, match="paused"):
        await feeds.fetch_items(SOURCE, cursor=None)
    assert len(server.requests) == 1

    del server.answers[SOURCE]
    server.advance()
    assert len((await feeds.fetch_items(SOURCE, cursor=None)).items) == 1


async def test_cursor_of_another_feed_is_refused(server: FeedServer) -> None:
    first = await adapter(server).fetch_items(SOURCE, cursor=None)
    with pytest.raises(UnknownCursorError, match="another feed"):
        await adapter(server).fetch_items(OTHER_SOURCE, cursor=first.cursor)
    with pytest.raises(UnknownCursorError):
        await adapter(server).fetch_items(SOURCE, cursor="rss1.bm90LWpzb24=")


@pytest.mark.parametrize(
    "addresses",
    [
        ["127.0.0.1"],
        ["10.0.0.5"],
        ["169.254.169.254"],
        ["100.64.0.1"],
        ["::1"],
        ["fc00::1"],
        ["fe80::1%eth0"],
        ["::ffff:10.0.0.1"],
        ["64:ff9b::a00:1"],
        [PUBLIC_ADDRESS, "192.168.1.10"],
        ["not-an-address"],
    ],
)
async def test_internal_addresses_are_refused_without_a_request(
    server: FeedServer, addresses: list[str]
) -> None:
    server.addresses["news.example.kz"] = addresses
    with pytest.raises(ForbiddenNewsSourceError):
        await adapter(server).fetch_items(SOURCE, cursor=None)
    assert server.requests == []


@pytest.mark.parametrize("source", ["https://127.0.0.1/rss", "https://[::1]:8443/rss"])
async def test_internal_ip_literal_is_refused(server: FeedServer, source: str) -> None:
    with pytest.raises(ForbiddenNewsSourceError):
        await adapter(server).fetch_items(source, cursor=None)
    assert server.requests == []


async def test_redirect_is_followed_and_checked_again(server: FeedServer) -> None:
    server.answers[SOURCE] = lambda _: streamed(301, headers={"location": "/rss2"})
    server.feeds["https://news.example.kz/rss2"] = [news(5)]

    batch = await adapter(server).fetch_items(SOURCE, cursor=None)
    assert [item.link for item in batch.items] == ["https://news.example.kz/n/5"]
    assert batch.items[0].source == SOURCE


@pytest.mark.parametrize(
    ("location", "error"),
    [
        ("http://news.example.kz/rss", ForbiddenNewsSourceError),
        ("https://intranet.example.kz/rss", ForbiddenNewsSourceError),
        ("https://user:pw@news.example.kz/rss", ForbiddenNewsSourceError),
        ("https://news.example.kz/rss", NewsFeedUnavailableError),  # петля: больше трёх
        ("", NewsFeedUnavailableError),
    ],
)
async def test_bad_redirects_are_refused(
    server: FeedServer, location: str, error: type[Exception]
) -> None:
    server.addresses["intranet.example.kz"] = ["10.1.2.3"]
    server.answers[SOURCE] = lambda _: streamed(302, headers={"location": location})

    with pytest.raises(error):
        await adapter(server).fetch_items(SOURCE, cursor=None)
    assert all(request.url.host == PUBLIC_ADDRESS for request in server.requests)
    assert len(server.requests) <= 4


async def test_gzip_answer_is_read(server: FeedServer) -> None:
    body = gzip.compress(render_rss([news(3)]))
    server.answers[SOURCE] = lambda _: streamed(200, body, {"content-encoding": "gzip"})
    batch = await adapter(server).fetch_items(SOURCE, cursor=None)
    assert [item.link for item in batch.items] == ["https://news.example.kz/n/3"]


async def test_gzip_bomb_is_cut_without_inflating_memory(server: FeedServer) -> None:
    packer = zlib.compressobj(wbits=31)  # gzip
    block = b"\0" * (1024 * 1024)
    bomb = b"".join(packer.compress(block) for _ in range(64)) + packer.flush()
    server.answers[SOURCE] = lambda _: streamed(200, bomb, {"content-encoding": "gzip"})

    tracemalloc.start()
    try:
        with pytest.raises(NewsFeedUnavailableError, match="larger"):
            await adapter(server).fetch_items(SOURCE, cursor=None)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    # 64 МБ нулей в одном куске сети: без предела распаковки пик — десятки мегабайт.
    assert peak < 8 * MAX_BODY_BYTES


@pytest.mark.parametrize(
    ("body", "headers", "reason"),
    [
        (b"x" * (MAX_BODY_BYTES + 1), {}, "larger"),
        (b"", {"content-length": str(MAX_BODY_BYTES + 1)}, "larger"),
        (gzip.compress(b"\0" * (MAX_BODY_BYTES * 4)), {"content-encoding": "gzip"}, "larger"),
        (b"not gzip", {"content-encoding": "gzip"}, "gzip"),
        (b"<rss/>", {"content-encoding": "br"}, "encoding"),
    ],
    ids=["body", "content-length", "gzip-bomb", "broken-gzip", "brotli"],
)
async def test_oversized_or_strange_answers_are_refused(
    server: FeedServer, body: bytes, headers: dict[str, str], reason: str
) -> None:
    server.answers[SOURCE] = lambda _: streamed(200, body, headers)
    with pytest.raises(NewsFeedUnavailableError, match=reason):
        await adapter(server).fetch_items(SOURCE, cursor=None)


async def test_unanswered_304_and_missing_page_are_unavailable(server: FeedServer) -> None:
    server.answers[SOURCE] = lambda _: streamed(304)
    with pytest.raises(NewsFeedUnavailableError, match="status 304"):
        await adapter(server).fetch_items(SOURCE, cursor=None)
    server.answers[OTHER_SOURCE] = lambda _: streamed(404)
    with pytest.raises(NewsFeedUnavailableError, match="status 404"):
        await adapter(server).fetch_items(OTHER_SOURCE, cursor=None)


async def test_host_that_is_not_idna_is_unavailable(server: FeedServer) -> None:
    with pytest.raises(NewsFeedUnavailableError, match="valid address"):
        await adapter(server).fetch_items("https://☃.kz/rss", cursor=None)
    assert server.requests == []


async def test_unresolvable_host_is_unavailable(server: FeedServer) -> None:
    async def fail(host: str, port: int) -> list[str]:
        raise OSError("name not known")

    feeds = RssNewsFeedAdapter(transport=server.transport, resolver=fail, clock=server.clock.now)
    with pytest.raises(NewsFeedUnavailableError, match="resolve"):
        await feeds.fetch_items(SOURCE, cursor=None)


@pytest.mark.parametrize(
    ("address", "public"),
    [
        ("1.2.3.4", True),
        ("2a00:1450:4001::1", True),
        ("0.0.0.0", False),
        (0xE0000001, False),  # групповой IPv4 числом: `is_global` его пропускает
        ("198.18.0.1", False),
        ("::7f00:1", False),
        ("fec0::1", False),
        ("ff0e::1", False),
        ("2002:7f00:1::", False),
        ("2001:0:4136:e378:8000:63bf:3fff:fdd2", False),
    ],
)
def test_is_public_address(address: str | int, public: bool) -> None:
    assert is_public_address(ipaddress.ip_address(address)) is public


@pytest.mark.parametrize("host", ["a..kz", "x" * 64 + ".kz"])
async def test_host_the_resolver_cannot_encode_is_unavailable(
    server: FeedServer, host: str
) -> None:
    """Системный резолвер отвечает на такое имя `UnicodeError`, а не `OSError`."""

    async def fail(name: str, port: int) -> list[str]:
        name.encode("idna")
        raise AssertionError("имя обязано не пройти кодирование")

    feeds = RssNewsFeedAdapter(transport=server.transport, resolver=fail, clock=server.clock.now)
    with pytest.raises(NewsFeedUnavailableError):
        await feeds.fetch_items(f"https://{host}/rss", cursor=None)
    # Перенаправление на такое имя — тот же отказ, и он запомнен: ленту час не спрашивают.
    server.answers[SOURCE] = lambda _: streamed(302, headers={"location": f"https://{host}/"})
    redirected = adapter(server)

    async def resolve(name: str, port: int) -> list[str]:
        name.encode("idna")
        return [PUBLIC_ADDRESS]

    redirected._resolver = resolve
    with capture_logs() as logs:
        with pytest.raises(NewsFeedUnavailableError):
            await redirected.fetch_items(SOURCE, cursor=None)
        with pytest.raises(NewsFeedUnavailableError, match="paused"):
            await redirected.fetch_items(SOURCE, cursor=None)
    assert [log["host"] for log in logs if log["event"] == "news_feed_unavailable"] == [
        "news.example.kz"
    ]
    assert len(server.requests) == 1
