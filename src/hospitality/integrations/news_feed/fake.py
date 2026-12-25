"""Fake-адаптер лент новостей (ADR-007, spec 0100 §7): ленты в памяти процесса.

Обычный адаптер порта `NewsFeedPort`: тот же контракт и те же контрактные тесты, что у `rss`.
Ленту пополняет `publish` (тесты, dev, показ), убирает старое `withdraw` — как живая лента,
которая показывает только последние новости. Курсор — номер версии ленты строкой: версия
растёт с каждой правкой; курсор текущей версии — пустая пачка.

Сеть не трогает: новое видно сразу, недоступность ленты задаёт `set_available(False)`.
Память у каждого процесса своя. `samples` — чем заполнить ленту, которую спросили впервые:
приложение кладёт сюда выдуманные новости (`samples.py`), иначе вкладка на staging пуста.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from hospitality.shared.ports.news_feed import (
    MAX_ITEMS,
    NewsBatch,
    NewsFeedUnavailableError,
    NewsItem,
    UnknownCursorError,
    normalize_source,
)


class FakeNewsFeedAdapter:
    backend = "fake"

    def __init__(self, *, samples: Callable[[str], Iterable[NewsItem]] | None = None) -> None:
        self._samples = samples
        self._feeds: dict[str, list[NewsItem]] = {}
        self._versions: dict[str, int] = {}
        self._available = True

    async def fetch_items(self, source: str, *, cursor: str | None) -> NewsBatch:
        feed = normalize_source(source)
        if self._samples is not None and feed not in self._feeds:
            for item in self._samples(feed):
                self.publish(item)
        version = self._versions.get(feed, 0)
        seen = _version(cursor, version)
        if not self._available:
            raise NewsFeedUnavailableError("unreachable")
        if seen == version:
            return NewsBatch(items=(), cursor=str(version))
        items = self._feeds.get(feed, [])[-MAX_ITEMS:]
        return NewsBatch(items=tuple(reversed(items)), cursor=str(version))

    async def check(self) -> bool:
        return self._available

    def publish(self, item: NewsItem) -> None:
        """Новость в ленту `item.source`; ленты в списке — новые сверху."""
        self._feeds.setdefault(item.source, []).append(item)
        self._versions[item.source] = self._versions.get(item.source, 0) + 1

    def withdraw(self, source: str, link: str) -> None:
        """Убрать новость из ленты, как живая лента убирает старое."""
        feed = normalize_source(source)
        self._feeds[feed] = [item for item in self._feeds.get(feed, []) if item.link != link]
        self._versions[feed] = self._versions.get(feed, 0) + 1

    def set_available(self, available: bool) -> None:
        self._available = available


def _version(cursor: str | None, current: int) -> int | None:
    if cursor is None:
        return None
    if not cursor.isascii() or not cursor.isdigit() or int(cursor) > current:
        raise UnknownCursorError("cursor was not issued by the fake news feed for this source")
    return int(cursor)
