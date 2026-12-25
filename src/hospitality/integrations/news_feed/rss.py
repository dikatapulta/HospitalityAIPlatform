"""Адаптер лент RSS и Atom (spec 0100 §7, #1524).

Источник спрашивается не чаще раза в `MIN_FETCH_INTERVAL` — и удачно, и с отказом:
- в процессе — копия последнего ответа на каждый источник: отели с одной и той же лентой и
  повтор с тем же курсором в течение часа получают её, а не новый запрос;
- в курсоре — когда отель последний раз видел ленту: после перезапуска процесса курсор
  моложе часа даёт пустую пачку без запроса.

Запрос к источнику, чья копия уже есть, — с условием «изменилась ли» (`If-None-Match`,
`If-Modified-Since` по валидаторам копии): 304 — копия свежая. Без копии (первый запрос
процесса) — обычный GET: ответ нужен целиком, чтобы копия появилась. Изменилась ли лента для
отеля, решает отпечаток новостей в курсоре (`items_digest`), а не байты ответа: лента,
у которой поменялось только время сборки, пачку не повторяет. Безопасность скачивания —
`fetch.py`, разбор — `parse.py`.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Final
from urllib.parse import urlsplit

import httpx

from hospitality.integrations.news_feed.fetch import Resolver, fetch_feed, resolve_host
from hospitality.integrations.news_feed.parse import items_digest, parse_feed
from hospitality.shared.db import utc_now
from hospitality.shared.logging import get_logger
from hospitality.shared.ports.news_feed import (
    MIN_FETCH_INTERVAL,
    NewsBatch,
    NewsFeedUnavailableError,
    NewsItem,
    UnknownCursorError,
    normalize_source,
)

logger = get_logger(module=__name__)

_CURSOR_PREFIX: Final = "rss1."
# Копия живёт сутки: воркер спрашивает ленту раз в несколько часов, и с копией его запрос
# остаётся условным. Двадцать лент по сотне новостей — несколько мегабайт.
_KEEP_COPY: Final = timedelta(days=1)
# Валидатор длиннее — не хранится: заголовок запроса не должен расти по воле источника.
_MAX_VALIDATOR_LENGTH: Final = 256


@dataclass(frozen=True)
class _Seen:
    """Что знает курсор: чья лента, когда отель её видел и отпечаток её новостей."""

    feed_digest: str
    checked_at: datetime
    items_digest: str


@dataclass(frozen=True)
class _Copy:
    """Последний ответ источника в процессе и его валидаторы."""

    checked_at: datetime
    items: tuple[NewsItem, ...]
    items_digest: str
    etag: str | None
    last_modified: str | None


@dataclass(frozen=True)
class _Failure:
    at: datetime
    error: NewsFeedUnavailableError


class RssNewsFeedAdapter:
    backend = "rss"

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        resolver: Resolver = resolve_host,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._transport = transport
        self._resolver = resolver
        self._clock = clock
        self._copies: dict[str, _Copy] = {}
        self._failures: dict[str, _Failure] = {}
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def fetch_items(self, source: str, *, cursor: str | None) -> NewsBatch:
        feed = normalize_source(source)
        seen = _decode(cursor, feed)
        async with self._locks[feed]:
            now = self._clock()
            self._forget_old(now)
            copy = self._copies.get(feed)
            if copy is None or not _within(copy.checked_at, now, MIN_FETCH_INTERVAL):
                if seen is not None and _within(seen.checked_at, now, MIN_FETCH_INTERVAL):
                    return NewsBatch(items=(), cursor=cursor)
                copy = await self._refresh(feed, now, copy)
            changed = seen is None or seen.items_digest != copy.items_digest
            next_cursor = _encode(_Seen(_feed_digest(feed), copy.checked_at, copy.items_digest))
            return NewsBatch(items=copy.items if changed else (), cursor=next_cursor)

    async def check(self) -> bool:
        # Общего сервера у адаптера нет: доступность каждой ленты видна по `fetch_items`.
        return True

    async def _refresh(self, feed: str, now: datetime, copy: _Copy | None) -> _Copy:
        failure = self._failures.get(feed)
        if failure is not None and _within(failure.at, now, MIN_FETCH_INTERVAL):
            raise type(failure.error)(f"paused after a failed request: {failure.error}")
        try:
            answer = await fetch_feed(
                feed,
                etag=copy.etag if copy else None,
                last_modified=copy.last_modified if copy else None,
                resolver=self._resolver,
                transport=self._transport,
            )
            if answer.not_modified and copy is not None:
                fresh = replace(
                    copy,
                    checked_at=now,
                    etag=_validator(answer.etag) or copy.etag,
                    last_modified=_validator(answer.last_modified) or copy.last_modified,
                )
            else:
                items = parse_feed(answer.body, feed)
                fresh = _Copy(
                    now,
                    items,
                    items_digest(items),
                    _validator(answer.etag),
                    _validator(answer.last_modified),
                )
        except NewsFeedUnavailableError as error:
            self._failures[feed] = _Failure(now, error)
            logger.warning(
                "news_feed_unavailable",
                host=urlsplit(feed).hostname,
                reason=str(error),
                kind=type(error).__name__,
            )
            raise
        self._failures.pop(feed, None)
        self._copies[feed] = fresh
        return fresh

    def _forget_old(self, now: datetime) -> None:
        for feed in [
            f for f, copy in self._copies.items() if not _within(copy.checked_at, now, _KEEP_COPY)
        ]:
            del self._copies[feed]
        for feed in [
            f for f, old in self._failures.items() if not _within(old.at, now, MIN_FETCH_INTERVAL)
        ]:
            del self._failures[feed]


def _within(moment: datetime, now: datetime, period: timedelta) -> bool:
    # Время из будущего (часы перевели назад) — не «недавно»: иначе ленту не спросили бы никогда.
    return moment <= now < moment + period


def _validator(value: str | None) -> str | None:
    return value if value and len(value) <= _MAX_VALIDATOR_LENGTH and value.isascii() else None


def _feed_digest(feed: str) -> str:
    return hashlib.sha256(feed.encode()).hexdigest()[:16]


def _encode(seen: _Seen) -> str:
    payload = {"f": seen.feed_digest, "t": seen.checked_at.isoformat(), "d": seen.items_digest}
    raw = json.dumps(payload, separators=(",", ":")).encode()
    return _CURSOR_PREFIX + base64.urlsafe_b64encode(raw).decode()


def _decode(cursor: str | None, feed: str) -> _Seen | None:
    if cursor is None:
        return None
    try:
        if not cursor.startswith(_CURSOR_PREFIX):
            raise ValueError("unknown cursor prefix")
        payload = json.loads(base64.urlsafe_b64decode(cursor.removeprefix(_CURSOR_PREFIX)))
        seen = _Seen(
            feed_digest=str(payload["f"]),
            checked_at=datetime.fromisoformat(str(payload["t"])),
            items_digest=str(payload["d"]),
        )
    except (ValueError, KeyError, TypeError, binascii.Error) as error:
        raise UnknownCursorError("cursor was not issued by the rss news feed") from error
    if seen.checked_at.utcoffset() is None:
        raise UnknownCursorError("cursor was not issued by the rss news feed")
    if seen.feed_digest != _feed_digest(feed):
        raise UnknownCursorError("cursor was issued for another feed")
    return seen
