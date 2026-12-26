"""Порт лент новостей города (spec 0100 §7, ADR-030, ADR-007).

Канон порта — `shared/ports/file_storage.py`: `typing.Protocol` здесь, адаптеры —
`integrations/news_feed/` (Fake обязателен), общий контрактный набор тестов
(`tests/test_news_feed_port.py`), адаптер в порт кладёт только composition root
(`set_news_feed`), выбор — `NEWS_FEED_BACKEND`.

Источник — адрес ленты RSS или Atom из конфига отеля (`sales.news_sources`, выбирает отдел).
Лента публичная и общая для всех отелей, поэтому порт не знает тенанта: состояние чтения
у каждого отеля своё — курсор, который ядро хранит и возвращает, но не читает.

От ленты берутся заголовок, ссылка, время и аннотация; полный текст статьи не скачивается.
Всё это — чужой текст: недоверенный ввод для модели и экрана (spec 0100 §7). Элемент и пачка
проверяют себя при создании: адаптер не отдаст ядру наивное время, ссылку не на веб-страницу
или текст длиннее колонки.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, Protocol
from urllib.parse import urlsplit

# Источник спрашивается не чаще раза в час (spec 0100 §7): новое в ленте ядро видит
# не позже чем через этот срок. Fake отдаёт новое сразу — «не чаще» он не нарушает.
MIN_FETCH_INTERVAL: Final = timedelta(hours=1)

MAX_SOURCE_LENGTH: Final = 2048
MAX_LINK_LENGTH: Final = 2048
MAX_TITLE_LENGTH: Final = 500
MAX_SUMMARY_LENGTH: Final = 1000
MAX_ITEMS: Final = 100
MAX_CURSOR_LENGTH: Final = 1024


def normalize_source(value: str) -> str:
    """Адрес ленты — `https://хост/путь` без пробелов по краям, без пароля в адресе и без
    `#…`; иначе `ValueError`. Только https: лента идёт к модели и на экран отдела, и в
    дороге её не подменят (founder-review 2026-12-23-pr1736-news-feed.md)."""
    source = value.strip()
    if not source or len(source) > MAX_SOURCE_LENGTH or any(char.isspace() for char in source):
        raise ValueError(f"news source must be 1..{MAX_SOURCE_LENGTH} characters without spaces")
    try:
        parts = urlsplit(source)
        port = parts.port
    except ValueError as error:
        raise ValueError("news source is not a valid URL") from error
    if parts.scheme.lower() != "https" or not parts.hostname:
        raise ValueError("news source must be an https:// URL with a host")
    if parts.username is not None or parts.password is not None:
        raise ValueError("news source must not carry a user or password")
    if parts.fragment or source.endswith("#"):
        raise ValueError("news source must not carry a #fragment")
    netloc = parts.hostname + (f":{port}" if port is not None else "")
    if ":" in parts.hostname:
        netloc = f"[{parts.hostname}]" + (f":{port}" if port is not None else "")
    query = f"?{parts.query}" if parts.query else ""
    return f"https://{netloc}{parts.path or '/'}{query}"


def _require_web_link(value: str) -> None:
    parts = urlsplit(value)
    if (
        not value
        or len(value) > MAX_LINK_LENGTH
        or parts.scheme not in ("http", "https")
        or not parts.netloc
        or any(char.isspace() for char in value)
    ):
        raise ValueError(f"link must be an http(s) URL of 1..{MAX_LINK_LENGTH} characters")


@dataclass(frozen=True)
class NewsItem:
    """Новость ленты: источник, заголовок, ссылка на статью, время публикации (UTC или
    `None` — лента его не дала) и аннотация — простой текст без разметки."""

    source: str
    title: str
    link: str
    published_at: datetime | None
    summary: str = ""

    def __post_init__(self) -> None:
        if normalize_source(self.source) != self.source:
            raise ValueError("source must be a normalized news source (normalize_source)")
        if not self.title.strip() or len(self.title) > MAX_TITLE_LENGTH:
            raise ValueError(f"title must be 1..{MAX_TITLE_LENGTH} characters")
        _require_web_link(self.link)
        if len(self.summary) > MAX_SUMMARY_LENGTH:
            raise ValueError(f"summary: at most {MAX_SUMMARY_LENGTH} characters")
        if self.published_at is not None and self.published_at.utcoffset() != timedelta(0):
            raise ValueError("published_at must be an aware UTC datetime")


@dataclass(frozen=True)
class NewsBatch:
    """Новости ленты и курсор, с которым спросить в следующий раз.

    Лента изменилась после курсора — в пачке всё, что она показывает сейчас (не больше
    `MAX_ITEMS`), и уже виденное тоже: повтор гасит ядро по ссылке. Не изменилась — пачка
    пустая. Курсор — непрозрачная строка адаптера.
    """

    items: tuple[NewsItem, ...]
    cursor: str | None

    def __post_init__(self) -> None:
        if len(self.items) > MAX_ITEMS:
            raise ValueError(f"at most {MAX_ITEMS} items in a batch")
        if self.cursor is not None and not 0 < len(self.cursor) <= MAX_CURSOR_LENGTH:
            raise ValueError(f"cursor must be 1..{MAX_CURSOR_LENGTH} characters")


class UnknownCursorError(ValueError):
    """Курсор не этого адаптера или не этой ленты. Ядро читает ленту с начала (`None`):
    повторы новостей гасит уникальность ссылки (P-8)."""


class NewsFeedUnavailableError(RuntimeError):
    """Ленту не прочли: источник не отвечает, ответ не лента, больше предела или источник
    недавно отказал. Пачки нет; текст — класс причины, без содержимого ленты."""


class ForbiddenNewsSourceError(NewsFeedUnavailableError):
    """Источник ведёт во внутреннюю сеть или с https: адрес из конфига отеля, его
    перенаправление или имя хоста указывает на адрес не из интернета. Запроса к нему нет;
    чинит отдел — адресом ленты в настройках."""


class NewsFeedNotConfiguredError(RuntimeError):
    """Composition root не положил адаптер — программная ошибка сборки процесса."""


class NewsFeedPort(Protocol):
    """Ленты новостей.

    Контракт (общие тесты — `tests/test_news_feed_port.py`):
    - `fetch_items(source, cursor=…)` — пачка ленты `normalize_source(source)` после курсора
      (`None` — с начала) и новый курсор. Повтор с тем же курсором — та же пачка (P-8);
      лента не изменилась — пустая пачка; новое в ленте видно не позже `MIN_FETCH_INTERVAL`;
    - курсор, которого адаптер не выдавал, — `UnknownCursorError` (`rss` узнаёт и курсор
      чужой ленты); адрес не по `normalize_source` — `ValueError`;
    - лента не прочитана — `NewsFeedUnavailableError`, источник во внутренней сети —
      `ForbiddenNewsSourceError`; чтение ленту не меняет;
    - курсоры независимы: пачка по курсору одного отеля не зависит от того, читал ли ленту
      другой;
    - `check` — health адаптера (§8 правило 1): `True`, если адаптер готов читать.
    """

    backend: str

    async def fetch_items(self, source: str, *, cursor: str | None) -> NewsBatch: ...

    async def check(self) -> bool: ...


_news_feed: NewsFeedPort | None = None


def set_news_feed(news_feed: NewsFeedPort) -> None:
    """Положить адаптер процесса. Зовёт только composition root (и тесты)."""
    global _news_feed
    _news_feed = news_feed


def get_news_feed() -> NewsFeedPort:
    """Адаптер процесса; не положен — `NewsFeedNotConfiguredError`."""
    if _news_feed is None:
        raise NewsFeedNotConfiguredError(
            "news feed is not configured: composition root must call set_news_feed()"
        )
    return _news_feed


def news_feed_or_none() -> NewsFeedPort | None:
    """То же без исключения — для тестов, возвращающих прежний адаптер на место."""
    return _news_feed
