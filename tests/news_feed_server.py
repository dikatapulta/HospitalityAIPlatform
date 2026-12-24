"""Сервер лент для тестов адаптера `rss` (spec 0100 §7): `httpx.MockTransport` и резолвер.

Ленты — RSS 2.0 из опубликованных новостей, новые сверху; ETag — отпечаток тела, на
совпавший `If-None-Match` — 304. Ответ на свой адрес задаёт `answers`, адреса хоста —
`addresses` (по умолчанию — один публичный). Каждый запрос ложится в `requests`.
"""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from email.utils import format_datetime
from xml.sax.saxutils import escape

import httpx

from hospitality.shared.ports.news_feed import MIN_FETCH_INTERVAL, NewsItem

PUBLIC_ADDRESS = "1.2.3.4"


class _Body(httpx.AsyncByteStream):
    """Тело кусками, как из сети: адаптер читает сырой поток (`aiter_raw`)."""

    def __init__(self, data: bytes, chunk: int = 64 * 1024) -> None:
        self._data = data
        self._chunk = chunk

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for start in range(0, len(self._data), self._chunk):
            yield self._data[start : start + self._chunk]


def streamed(
    status: int, body: bytes = b"", headers: dict[str, str] | None = None
) -> httpx.Response:
    """Ответ с телом-потоком; `content=` httpx прочёл бы заранее, и поток был бы пуст."""
    return httpx.Response(status, headers=headers or {}, stream=_Body(body))


class Clock:
    def __init__(self) -> None:
        self.current = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self.current


def render_rss(
    items: list[NewsItem], *, build_date: str = "Wed, 23 Dec 2026 08:00:00 +0000"
) -> bytes:
    rows = []
    for item in reversed(items):
        published = (
            f"<pubDate>{format_datetime(item.published_at)}</pubDate>" if item.published_at else ""
        )
        rows.append(
            f"<item><title>{escape(item.title)}</title><link>{escape(item.link)}</link>"
            f"<description>{escape(item.summary)}</description>{published}</item>"
        )
    return (
        '<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel>'
        f"<title>Город</title><lastBuildDate>{build_date}</lastBuildDate>"
        + "".join(rows)
        + "</channel></rss>"
    ).encode()


class FeedServer:
    def __init__(self) -> None:
        self.feeds: dict[str, list[NewsItem]] = {}
        self.available = True
        self.requests: list[httpx.Request] = []
        self.addresses: dict[str, list[str]] = {}
        self.answers: dict[str, Callable[[httpx.Request], httpx.Response]] = {}
        self.clock = Clock()
        self.transport = httpx.MockTransport(self._handle)

    async def resolve(self, host: str, port: int) -> list[str]:
        return self.addresses.get(host, [PUBLIC_ADDRESS])

    def publish(self, item: NewsItem) -> None:
        self.feeds.setdefault(item.source, []).append(item)

    def withdraw(self, source: str, link: str) -> None:
        self.feeds[source] = [item for item in self.feeds.get(source, []) if item.link != link]

    def set_available(self, available: bool) -> None:
        self.available = available

    def advance(self) -> None:
        self.clock.current += MIN_FETCH_INTERVAL

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if not self.available:
            raise httpx.ConnectError("connection refused", request=request)
        url = f"https://{request.headers['host']}{request.url.raw_path.decode()}"
        answer = self.answers.get(url)
        if answer is not None:
            return answer(request)
        body = render_rss(self.feeds.get(url, []))
        etag = f'"{hashlib.sha256(body).hexdigest()[:16]}"'
        if request.headers.get("if-none-match") == etag:
            return streamed(304, headers={"etag": etag})
        return streamed(200, body, {"etag": etag, "content-type": "application/rss+xml"})
