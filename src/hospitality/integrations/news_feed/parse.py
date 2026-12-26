"""Разбор ленты RSS 2.0, RSS 1.0 и Atom в новости порта (spec 0100 §7).

XML чужой, поэтому разбирает его expat с запретами, а не `ElementTree.fromstring`:
`DOCTYPE` с внутренним подмножеством, объявление сущности и внешняя сущность — отказ всей
ленты до разбора дальше. Так нет ни «billion laughs», ни чтения файлов и адресов через
внешние сущности (XXE); лентам это не нужно. `DOCTYPE` без подмножества (старые RSS 0.91)
пропускается: внешний DTD expat не читает.

Заголовок и аннотация — простой текст: разметка снята, сущности HTML раскрыты, пробелы
схлопнуты, длина обрезана по пределам порта. Новость без заголовка или без ссылки на
веб-страницу пропускается, остальные — нет: одна кривая запись ленту не роняет. Дата,
которой не бывает (год 1 или 9999 с поясом), — новость без даты.
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Final
from urllib.parse import urljoin, urlsplit
from xml.etree.ElementTree import Element, TreeBuilder
from xml.parsers import expat

from hospitality.shared.logging import get_logger
from hospitality.shared.ports.news_feed import (
    MAX_ITEMS,
    MAX_LINK_LENGTH,
    MAX_SUMMARY_LENGTH,
    MAX_TITLE_LENGTH,
    NewsFeedUnavailableError,
    NewsItem,
)

logger = get_logger(module=__name__)

_ATOM: Final = "{http://www.w3.org/2005/Atom}"
_RDF: Final = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}"
_RSS1: Final = "{http://purl.org/rss/1.0/}"
_DC_DATE: Final = "{http://purl.org/dc/elements/1.1/}date"
_SPACES: Final = re.compile(r"\s+")


class _ForbiddenMarkupError(Exception):
    """В ленте DTD-подмножество или сущность — разбор остановлен."""


def parse_feed(body: bytes, source: str) -> tuple[NewsItem, ...]:
    """Тело ответа → новости ленты в её порядке, не больше `MAX_ITEMS`."""
    root = parse_xml(body)
    if root.tag == "rss":
        channel = root.find("channel")
        entries = [] if channel is None else channel.findall("item")
        items = [_rss_item(entry, source, "") for entry in entries]
    elif root.tag == f"{_RDF}RDF":
        items = [_rss_item(entry, source, _RSS1) for entry in root.findall(f"{_RSS1}item")]
    elif root.tag == f"{_ATOM}feed":
        items = [_atom_item(entry, source) for entry in root.findall(f"{_ATOM}entry")]
    else:
        raise NewsFeedUnavailableError("answer is not an RSS or Atom feed")
    kept = [item for item in items if item is not None]
    if len(kept) < len(items):
        logger.warning(
            "news_items_skipped",
            host=urlsplit(source).hostname,
            skipped=len(items) - len(kept),
            kept=len(kept),
        )
    return tuple(kept[:MAX_ITEMS])


def parse_xml(body: bytes) -> Element:
    """XML → дерево ElementTree; DTD-подмножество, сущности, не XML — `NewsFeedUnavailableError`."""
    builder = TreeBuilder()
    parser = expat.ParserCreate(namespace_separator="}")
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    parser.buffer_text = True
    parser.StartDoctypeDeclHandler = _refuse_internal_subset
    parser.EntityDeclHandler = _refuse_entity
    parser.UnparsedEntityDeclHandler = _refuse_entity
    parser.ExternalEntityRefHandler = _refuse_external_entity
    parser.StartElementHandler = lambda name, attributes: builder.start(
        _qualified(name), {_qualified(key): value for key, value in attributes.items()}
    )
    parser.EndElementHandler = lambda name: builder.end(_qualified(name))
    parser.CharacterDataHandler = builder.data
    try:
        # Пустая строка перед `<?xml` — частая небрежность живых сайтов; expat её не прощает.
        parser.Parse(body.lstrip(b" \t\r\n"), True)
        return builder.close()
    except _ForbiddenMarkupError as error:
        raise NewsFeedUnavailableError("feed declares a DTD subset or entities") from error
    except (expat.ExpatError, AssertionError, ValueError, LookupError) as error:
        # LookupError — кодировки, названной в заголовке XML, не существует.
        raise NewsFeedUnavailableError("answer is not well-formed XML") from error


def items_digest(items: tuple[NewsItem, ...]) -> str:
    """Отпечаток содержимого ленты: меняется, только когда меняются сами новости."""
    digest = hashlib.sha256()
    for item in items:
        published = item.published_at.isoformat() if item.published_at else ""
        for part in (item.link, item.title, item.summary, published):
            digest.update(part.encode())
            digest.update(b"\x00")
    return digest.hexdigest()[:32]


def plain_text(markup: str, limit: int) -> str:
    """Текст без разметки и сущностей HTML, пробелы схлопнуты, не длиннее `limit`."""
    extractor = _TextExtractor()
    extractor.feed(markup)
    extractor.close()
    text = _SPACES.sub(" ", "".join(extractor.parts)).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _refuse_internal_subset(
    name: str, system_id: str | None, public_id: str | None, has_internal_subset: int
) -> None:
    if has_internal_subset:
        raise _ForbiddenMarkupError


def _refuse_entity(*_: object) -> None:
    raise _ForbiddenMarkupError


def _refuse_external_entity(
    context: str, base: str | None, system_id: str | None, public_id: str | None
) -> int:
    raise _ForbiddenMarkupError


def _qualified(name: str) -> str:
    return "{" + name if "}" in name else name


def _rss_item(entry: Element, source: str, namespace: str) -> NewsItem | None:
    link = entry.findtext(f"{namespace}link") or ""
    if not link.strip() and not namespace:
        guid = entry.find("guid")
        if guid is not None and guid.get("isPermaLink", "true") != "false":
            link = guid.text or ""
    pub_date = entry.findtext("pubDate")
    return _item(
        source,
        title=entry.findtext(f"{namespace}title") or "",
        link=link,
        summary=entry.findtext(f"{namespace}description") or "",
        published=_rfc822(pub_date) if pub_date else _iso(entry.findtext(_DC_DATE)),
    )


def _atom_item(entry: Element, source: str) -> NewsItem | None:
    link = ""
    for candidate in entry.findall(f"{_ATOM}link"):
        if candidate.get("rel", "alternate") == "alternate" and candidate.get("href"):
            link = candidate.get("href", "")
            break
    summary = entry.findtext(f"{_ATOM}summary") or entry.findtext(f"{_ATOM}content") or ""
    published = entry.findtext(f"{_ATOM}published") or entry.findtext(f"{_ATOM}updated")
    return _item(
        source,
        title=entry.findtext(f"{_ATOM}title") or "",
        link=link,
        summary=summary,
        published=_iso(published),
    )


def _item(
    source: str, *, title: str, link: str, summary: str, published: datetime | None
) -> NewsItem | None:
    if not link.strip():
        return None
    try:
        absolute = urljoin(source, link.strip())
        scheme = urlsplit(absolute).scheme
    except ValueError:  # «http://[bad/» — не адрес: без ссылки только эта новость
        return None
    if (
        scheme not in ("http", "https")
        or len(absolute) > MAX_LINK_LENGTH
        or any(char.isspace() for char in absolute)
    ):
        return None
    clean_title = plain_text(title, MAX_TITLE_LENGTH)
    if not clean_title:
        return None
    try:
        return NewsItem(
            source=source,
            title=clean_title,
            link=absolute,
            published_at=published,
            summary=plain_text(summary, MAX_SUMMARY_LENGTH),
        )
    except ValueError:
        return None


def _rfc822(value: str | None) -> datetime | None:
    try:
        return _utc(parsedate_to_datetime((value or "").strip()))
    except (TypeError, ValueError, IndexError, OverflowError):
        return None


def _iso(value: str | None) -> datetime | None:
    try:
        return _utc(datetime.fromisoformat((value or "").strip()))
    except (ValueError, OverflowError):
        return None


def _utc(value: datetime) -> datetime:
    # Время без пояса (RSS «-0000») — UTC: так его определяет RFC 5322 §3.3.
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class _TextExtractor(HTMLParser):
    _HIDDEN: Final = frozenset({"script", "style"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._hidden = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._HIDDEN:
            self._hidden += 1
        elif tag in ("br", "p", "div", "li"):
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._HIDDEN and self._hidden:
            self._hidden -= 1

    def handle_data(self, data: str) -> None:
        if not self._hidden:
            self.parts.append(data)
